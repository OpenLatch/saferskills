/** Shared number formatting for display metrics. `null` (no live value) is empty. */

/** Thousands-separated integer string, e.g. `1234` → `"1,234"`. */
export function formatCount(n: number | null): string {
  return n === null ? '' : n.toLocaleString('en-US')
}

/** Latency in ms → compact seconds string, e.g. `30000` → `"30s"`, `1200` → `"1.2s"`. */
export function formatSeconds(ms: number | null): string {
  if (ms === null) return ''
  const s = ms / 1000
  const rounded = s >= 10 ? Math.round(s) : Math.round(s * 10) / 10
  return `${rounded}s`
}
