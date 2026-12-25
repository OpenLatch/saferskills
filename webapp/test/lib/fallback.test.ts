import { describe, expect, it } from 'vitest'
import { fetchOrNull, pickCount } from '../../src/lib/fallback'
import { formatCount, formatSeconds } from '../../src/lib/format'

describe('pickCount', () => {
  it('uses live at or above the floor', () => {
    expect(pickCount(60, 55, 1)).toBe(60)
    expect(pickCount(1, 55, 1)).toBe(1)
  })

  it('falls back below the floor and on null / undefined', () => {
    expect(pickCount(0, 55, 1)).toBe(55)
    expect(pickCount(null, 55, 1)).toBe(55)
    expect(pickCount(undefined, 55, 1)).toBe(55)
  })
})

describe('fetchOrNull', () => {
  it('returns the value on success', async () => {
    expect(await fetchOrNull(async () => 7)).toBe(7)
  })

  it('returns null when the fn throws', async () => {
    expect(
      await fetchOrNull(async () => {
        throw new Error('boom')
      })
    ).toBeNull()
  })
})

describe('formatCount', () => {
  it('thousands-separates', () => {
    expect(formatCount(1234)).toBe('1,234')
    expect(formatCount(47)).toBe('47')
  })

  it('is empty with no live value', () => {
    expect(formatCount(null)).toBe('')
    expect(formatSeconds(null)).toBe('')
  })
})
