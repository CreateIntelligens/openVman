import { describe, expect, it } from 'vitest'
import {
  SPEECH_START_LEAD_MAX_MS,
  estimatedSpeechSeconds,
  speechStartLeadMs,
} from './speechStartLead'

const chinese = (n: number) => '永'.repeat(n)

describe('speechStartLeadMs', () => {
  it('grows with the reply length', () => {
    const short = speechStartLeadMs(chinese(40), 150)
    const long = speechStartLeadMs(chinese(77), 150)
    expect(short).toBe(400)
    expect(long).toBe(770)
    expect(long).toBeGreaterThan(short)
  })

  it('never goes below the minimum, so a short reply still gets the usual lead', () => {
    expect(speechStartLeadMs(chinese(10), 150)).toBe(150)
    expect(speechStartLeadMs('', 150)).toBe(150)
  })

  it('caps very long replies so the first sound is not held too long', () => {
    expect(speechStartLeadMs(chinese(2000), 150)).toBe(SPEECH_START_LEAD_MAX_MS)
  })

  it('keeps a host minimum larger than the cap', () => {
    expect(speechStartLeadMs(chinese(2000), 1200)).toBe(1200)
  })

  it('counts English by words and Chinese by characters', () => {
    expect(estimatedSpeechSeconds('營業時間是九點')).toBeCloseTo(7 / 4)
    expect(estimatedSpeechSeconds('Opening hours are 9 to 5.')).toBeCloseTo(6 / 2.5)
    expect(estimatedSpeechSeconds('EUS 型號')).toBeCloseTo(2 / 4 + 1 / 2.5)
  })
})
