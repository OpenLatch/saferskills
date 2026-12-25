import { render, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import HomepageLive from '@/components/homepage/HomepageLive'
import type { HomepageData } from '@/lib/homepage'

const EMPTY: HomepageData = {
  catalogTotal: null,
  registriesCount: null,
  githubStars: null,
  medianScore: null,
  p95LatencyMs: null,
  avgLatencyMs: null,
  ruleCount: 55,
  recent: [],
  popular: [],
}

const getHomepageData = vi.hoisted(() => vi.fn())
vi.mock('@/lib/homepage', async (original) => ({
  ...(await original<typeof import('@/lib/homepage')>()),
  getHomepageData,
}))

const chip = '<a class="p1-chip" hidden><span class="nm"></span><span class="sc"></span></a>'

describe('HomepageLive', () => {
  beforeEach(() => {
    document.body.innerHTML = `
      <ul>
        <li id="total" data-live-when hidden><b data-live-stat="catalog_total"></b></li>
        <li id="median" data-live-when hidden><b data-live-stat="median"></b></li>
      </ul>
      <div id="popular" data-live-popular hidden>${chip}${chip}</div>
      <div id="recent" data-live-recent hidden></div>`
  })
  afterEach(() => {
    document.body.innerHTML = ''
    vi.clearAllMocks()
  })

  const el = (id: string) => document.getElementById(id) as HTMLElement

  it('keeps everything hidden with no live data', async () => {
    getHomepageData.mockResolvedValue(EMPTY)
    render(<HomepageLive initial={EMPTY} />)
    await waitFor(() => expect(getHomepageData).toHaveBeenCalled())
    await Promise.resolve()
    for (const id of ['total', 'median', 'popular', 'recent']) expect(el(id).hidden).toBe(true)
  })

  it('reveals only what has a live value', async () => {
    getHomepageData.mockResolvedValue({
      ...EMPTY,
      catalogTotal: 1234,
      popular: [{ slug: 'a--b', name: 'b', score: 90, tier: 'green', href: '/items/a--b' }],
    })
    render(<HomepageLive initial={EMPTY} />)
    await waitFor(() => expect(el('total').hidden).toBe(false))
    expect(el('total').textContent).toBe('1,234')
    expect(el('median').hidden).toBe(true)
    expect(el('popular').hidden).toBe(false)
    const chips = document.querySelectorAll<HTMLAnchorElement>('.p1-chip')
    expect(chips[0]?.hidden).toBe(false)
    expect(chips[0]?.getAttribute('href')).toBe('/items/a--b')
    expect(chips[1]?.hidden).toBe(true)
    // Fewer than a full set of recent scans: the band stays hidden.
    expect(el('recent').hidden).toBe(true)
  })
})
