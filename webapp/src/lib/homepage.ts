/**
 * Homepage view-model: live data only.
 *
 * Fetches every homepage data source in parallel (each error-safe via
 * `fetchOrNull`) and returns one view-model. A figure with no live value is
 * `null` and a list with no live rows is empty; the page hides those elements.
 * The same function runs at build time (in `index.astro` frontmatter, usually
 * with no API) and on the client (in the `HomepageLive` island, which reveals
 * each element once its live value arrives).
 */

import { listCatalogItems } from '@/lib/api/items'
import { listRecentSubmissionScans, type ScanReportSummary, type ScanTier } from '@/lib/api/scans'
import { fetchPlatformStats, type PlatformStats } from '@/lib/api/stats'
import { fetchOrNull, pickCount } from '@/lib/fallback'

export type PopularChip = {
  slug: string
  name: string
  score: number
  tier: ScanTier
  href: string
}

/** Scan cards in the feeds mosaic. The section shows only when all are live. */
export const RECENT_CARDS = 6
/** Chips in the hero search card. */
export const POPULAR_CHIPS = 4

export interface HomepageData {
  catalogTotal: number | null
  registriesCount: number | null
  githubStars: number | null
  medianScore: number | null
  p95LatencyMs: number | null
  avgLatencyMs: number | null
  ruleCount: number
  recent: ScanReportSummary[]
  popular: PopularChip[]
}

/** Map catalog items (most-installed, scored) to Popular search chips. */
async function fetchPopularChips(): Promise<PopularChip[] | null> {
  const res = await listCatalogItems({ sort: 'most_installed', limit: 6 })
  return res.data
    .filter((i) => typeof i.latest_scan_score === 'number' && i.latest_scan_tier != null)
    .map((i) => ({
      slug: i.slug,
      name: i.display_name,
      score: i.latest_scan_score as number,
      tier: (i.latest_scan_tier ?? 'green') as PopularChip['tier'],
      href: `/items/${i.slug}`,
    }))
}

export interface HomepageFallbackOpts {
  /** Build-time rule count from the generated methodology (the SSOT). */
  ruleCountFallback: number
}

export async function getHomepageData(opts: HomepageFallbackOpts): Promise<HomepageData> {
  const [stats, recent, popular] = await Promise.all([
    fetchOrNull<PlatformStats>(fetchPlatformStats),
    fetchOrNull(() => listRecentSubmissionScans({ limit: RECENT_CARDS })),
    fetchOrNull(fetchPopularChips),
  ])

  return {
    catalogTotal: stats?.catalog_total ?? null,
    registriesCount: stats?.registries_count ?? null,
    githubStars: stats?.github_stars ?? null,
    medianScore: stats?.median_score ?? null,
    p95LatencyMs: stats?.p95_latency_ms ?? null,
    avgLatencyMs: stats?.avg_latency_ms ?? null,
    // The fallback is the build-time methodology count (same SSOT), so live and
    // fallback never disagree.
    ruleCount: pickCount(stats?.rule_count, opts.ruleCountFallback, 1),
    recent: (recent ?? []).slice(0, RECENT_CARDS),
    popular: (popular ?? []).slice(0, POPULAR_CHIPS),
  }
}
