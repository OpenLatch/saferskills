#!/usr/bin/env node
// Bridge between GitHub code scanning and the weekly dependency routine.
//
// The routine runs in a cloud session that can neither read code-scanning
// alerts nor dismiss one. `.github/workflows/security-alerts.yml` runs this
// script with the workflow token instead:
//   validate          check the dismissals file (no network)
//   sync-and-report   apply it (dismiss what it lists, reopen what it dropped), then
//     <out.json>      write the open alerts, grouped, small enough for a check run
//
// A dismissal is an entry of `.routines/security-dismissals.json`, so it lands
// by pull request with its evidence and is undone by reverting that PR.

const fs = require('node:fs')

const FILE = '.routines/security-dismissals.json'
const REASONS = ['false positive', "won't fix", 'used in tests']
const MARK = '[routine] '
const COMMENT_MAX = 280 // GitHub's limit on dismissed_comment
const TEXT_MAX = 65000 // a check run's text holds 65,535 characters

/** Returns the list of problems in a parsed dismissals file; empty when valid. */
function problems(entries) {
  if (!Array.isArray(entries)) return ['the file must hold a JSON array']
  const out = []
  const seen = new Set()
  entries.forEach((e, i) => {
    const at = `entry ${i}`
    if (!Number.isInteger(e?.number) || e.number < 1)
      out.push(`${at}: number must be an alert number`)
    if (seen.has(e?.number)) out.push(`${at}: alert ${e.number} is listed twice`)
    seen.add(e?.number)
    for (const key of ['tool', 'rule', 'path', 'evidence']) {
      if (typeof e?.[key] !== 'string' || !e[key].trim()) out.push(`${at}: ${key} is required`)
    }
    if (!REASONS.includes(e?.reason)) out.push(`${at}: reason must be one of ${REASONS.join(', ')}`)
    if (typeof e?.evidence === 'string' && MARK.length + e.evidence.length > COMMENT_MAX) {
      out.push(`${at}: evidence is over ${COMMENT_MAX - MARK.length} characters`)
    }
  })
  return out
}

const pathOf = (a) => a.most_recent_instance?.location?.path ?? ''

/** What to change so GitHub matches the file. An entry that no longer describes its alert changes nothing. */
function plan(entries, alerts) {
  const byNumber = new Map(alerts.map((a) => [a.number, a]))
  const listed = new Set(entries.map((e) => e.number))
  const dismiss = []
  const mismatched = []
  for (const e of entries) {
    const a = byNumber.get(e.number)
    if (a?.state !== 'open') continue
    if (a.tool.name === e.tool && a.rule.id === e.rule && pathOf(a) === e.path) dismiss.push(e)
    else mismatched.push(e.number)
  }
  // Only alerts this script dismissed: a person's dismissal is never undone.
  const reopen = alerts
    .filter(
      (a) =>
        a.state === 'dismissed' && a.dismissed_comment?.startsWith(MARK) && !listed.has(a.number)
    )
    .map((a) => a.number)
  return { dismiss, reopen, mismatched }
}

/** One group per thing to fix: a package upgrade for Trivy, else a rule in a file. */
function group(alerts) {
  const groups = new Map()
  for (const a of alerts) {
    const inst = a.most_recent_instance ?? {}
    const message = (inst.message?.text ?? '').replace(/\s+/g, ' ')
    const pkg = message.match(
      /Package: (\S+) Installed Version: (\S+) .*?Fixed Version: ([^[]*?) ?Link:/
    )
    const what = pkg ? { package: pkg[1], installed: pkg[2] } : { rule: a.rule.id }
    const base = { tool: a.tool.name, category: inst.category ?? '', ...what, path: pathOf(a) }
    const key = JSON.stringify(base)
    if (!groups.has(key))
      groups.set(key, { ...base, severities: {}, alerts: [], fixed: [], lines: [], message: '' })
    const g = groups.get(key)
    const severity = a.rule.security_severity_level ?? a.rule.severity ?? 'none'
    g.severities[severity] = (g.severities[severity] ?? 0) + 1
    g.alerts.push(a.number)
    if (pkg) {
      if (pkg[3] && !g.fixed.includes(pkg[3])) g.fixed.push(pkg[3])
    } else {
      g.lines.push(inst.location?.start_line ?? 0)
      g.message ||= message.slice(0, 300)
    }
  }
  const rank = (g) => ['critical', 'high', 'medium', 'low'].findIndex((s) => g.severities[s]) >>> 0
  return [...groups.values()].sort((x, y) => rank(x) - rank(y))
}

/** Worst first; drops the tail rather than overflow, and says how much it dropped. */
function report(alerts, sync) {
  const groups = group(alerts)
  let keep = groups.length
  for (;;) {
    const body = {
      open: alerts.length,
      truncated: groups.length - keep,
      sync,
      groups: groups.slice(0, keep),
    }
    const text = JSON.stringify(body)
    if (Buffer.byteLength(text) <= TEXT_MAX || keep === 0) return text
    keep = Math.floor(keep * 0.8)
  }
}

async function api(path, init = {}) {
  const res = await fetch(`https://api.github.com/repos/${process.env.GITHUB_REPOSITORY}/${path}`, {
    ...init,
    headers: {
      authorization: `Bearer ${process.env.GH_TOKEN}`,
      accept: 'application/vnd.github+json',
    },
  })
  if (!res.ok)
    throw new Error(`${init.method ?? 'GET'} ${path}: HTTP ${res.status} ${await res.text()}`)
  return res.json()
}

async function list(state) {
  const all = []
  for (let page = 1; ; page++) {
    const batch = await api(`code-scanning/alerts?state=${state}&per_page=100&page=${page}`)
    all.push(...batch)
    if (batch.length < 100) return all
  }
}

const patch = (number, body) =>
  api(`code-scanning/alerts/${number}`, { method: 'PATCH', body: JSON.stringify(body) })

async function main([command, out]) {
  const entries = fs.existsSync(FILE) ? JSON.parse(fs.readFileSync(FILE, 'utf8')) : []
  const bad = problems(entries)
  if (bad.length) throw new Error(`${FILE}\n${bad.join('\n')}`)
  if (command === 'validate') return console.log(`${FILE}: ${entries.length} entries, valid`)
  if (command !== 'sync-and-report') throw new Error(`unknown command: ${command}`)

  const todo = plan(entries, [...(await list('open')), ...(await list('dismissed'))])
  for (const e of todo.dismiss) {
    await patch(e.number, {
      state: 'dismissed',
      dismissed_reason: e.reason,
      dismissed_comment: MARK + e.evidence,
    })
  }
  for (const number of todo.reopen) await patch(number, { state: 'open' })
  const sync = {
    dismissed: todo.dismiss.map((e) => e.number),
    reopened: todo.reopen,
    mismatched: todo.mismatched,
  }
  fs.writeFileSync(out, report(await list('open'), sync))
  console.log(JSON.stringify(sync))
}

module.exports = { problems, plan, group, report, MARK }

if (require.main === module) {
  main(process.argv.slice(2)).catch((err) => {
    console.error(err.message)
    process.exit(1)
  })
}
