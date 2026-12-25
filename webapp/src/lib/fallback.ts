/**
 * Live-data primitives.
 *
 * Every displayed metric comes from a live API call. When there is no live value
 * the page hides the element: a placeholder figure is never shown in its place.
 * See `.claude/rules/frontend-patterns.md` § Live data on a prerendered page.
 */

/**
 * Scalar with a true fallback: use the live value when it clears the floor, else
 * `fallback`. Only for a figure the build already knows, such as the rule count
 * generated from `rubric/`. Never pass an invented number.
 */
export function pickCount(
  live: number | null | undefined,
  fallback: number,
  minCount: number
): number {
  return typeof live === 'number' && live >= minCount ? live : fallback
}

/**
 * Error-safe fetch → `null`. Lets the caller hide what has no live value
 * instead of scattering `.catch(() => [])` at each call site
 * (which would conflate "fetch failed" with "live but empty").
 */
export async function fetchOrNull<T>(fn: () => Promise<T>): Promise<T | null> {
  try {
    return await fn()
  } catch {
    return null
  }
}

/**
 * `fetchOrNull` with a deadline, for optional page data. SSR awaits everything
 * before sending a byte, so a slow optional widget would otherwise hold the page.
 */
export async function fetchOrNullWithin<T>(fn: () => Promise<T>, ms: number): Promise<T | null> {
  let timer: ReturnType<typeof setTimeout> | undefined
  const deadline = new Promise<null>((resolve) => {
    timer = setTimeout(() => resolve(null), ms)
  })
  try {
    return await Promise.race([fetchOrNull(fn), deadline])
  } finally {
    clearTimeout(timer)
  }
}

/** How long SSR waits for optional widgets such as stats and facets. */
export const OPTIONAL_FETCH_TIMEOUT_MS = 3000
