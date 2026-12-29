// @vitest-environment node
import { expect, it } from 'vitest'

import { renderOgCard } from '@/lib/og'

// The endpoint tests mock this module: only a real render proves the font files exist and satori reads them.
it('renders a PNG card with the bundled fonts', async () => {
  const png = await renderOgCard({
    displayName: 'domain-modeling',
    score: 92,
    tier: 'green',
    footer: 'saferskills.ai',
  })
  expect(png.subarray(1, 4).toString()).toBe('PNG')
})
