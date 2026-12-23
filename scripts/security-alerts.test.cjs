const assert = require('node:assert/strict')
const { test } = require('node:test')
const { problems, plan, group, report, MARK } = require('./security-alerts.cjs')

const alert = (number, over = {}) => ({
  number,
  state: 'open',
  tool: { name: 'CodeQL' },
  rule: { id: 'rust/x', security_severity_level: 'critical' },
  most_recent_instance: {
    category: 'c',
    location: { path: 'a.rs', start_line: 3 },
    message: { text: 'why' },
  },
  ...over,
})
const entry = (number, over = {}) => ({
  number,
  tool: 'CodeQL',
  rule: 'rust/x',
  path: 'a.rs',
  reason: 'false positive',
  evidence: 'a.rs:3 seeds a display name',
  ...over,
})

test('a valid entry passes; a missing proof, a bad reason, a duplicate and a long proof do not', () => {
  assert.deepEqual(problems([entry(1)]), [])
  assert.equal(problems([entry(1, { evidence: ' ' })]).length, 1)
  assert.equal(problems([entry(1, { reason: 'tolerable' })]).length, 1)
  assert.equal(problems([entry(1), entry(1)]).length, 1)
  assert.equal(problems([entry(1, { evidence: 'x'.repeat(271) })]).length, 1)
  assert.equal(problems({}).length, 1)
})

test('dismisses only an open alert that still matches its entry', () => {
  const moved = entry(2, { path: 'b.rs' })
  const p = plan([entry(1), moved, entry(9)], [alert(1), alert(2)])
  assert.deepEqual([p.dismiss.map((e) => e.number), p.mismatched, p.reopen], [[1], [2], []])
})

test('reopens what it dismissed once the entry is gone, never what a person dismissed', () => {
  const ours = alert(1, { state: 'dismissed', dismissed_comment: `${MARK}proof` })
  const theirs = alert(2, { state: 'dismissed', dismissed_comment: 'accepted by Luc' })
  assert.deepEqual(plan([], [ours, theirs]).reopen, [1])
  assert.deepEqual(plan([entry(1)], [ours, theirs]).reopen, [])
})

test('groups Trivy alerts by package and the others by rule and file, worst first', () => {
  const trivy = (n, cve, fixed) =>
    alert(n, {
      tool: { name: 'Trivy' },
      rule: { id: cve, security_severity_level: 'high' },
      most_recent_instance: {
        category: 'trivy-api',
        location: { path: 'tar/package.json' },
        message: {
          text: `Package: tar\nInstalled Version: 7.5.22\nVulnerability ${cve}\nSeverity: HIGH\nFixed Version: ${fixed}\nLink: [x](y)`,
        },
      },
    })
  const g = group([
    trivy(5, 'CVE-1', '8.0.0'),
    trivy(6, 'CVE-2', '7.5.30, 8.0.1'),
    alert(1),
    alert(2),
  ])
  assert.equal(g.length, 2)
  assert.deepEqual(g[0].alerts, [1, 2])
  assert.deepEqual(
    [g[1].package, g[1].alerts, g[1].fixed],
    ['tar', [5, 6], ['8.0.0', '7.5.30, 8.0.1']]
  )
})

test('a report over the check run limit drops its tail and counts it', () => {
  const many = Array.from({ length: 900 }, (_, i) =>
    alert(i + 1, {
      most_recent_instance: { location: { path: `f${i}.rs` }, message: { text: 'm'.repeat(300) } },
    })
  )
  const text = report(many, {})
  const r = JSON.parse(text)
  assert.ok(Buffer.byteLength(text) <= 65000)
  assert.equal(r.open, 900)
  assert.equal(r.truncated + r.groups.length, 900)
})
