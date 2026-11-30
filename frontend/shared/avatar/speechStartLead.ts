/**
 * 起播緩衝依回答長度：整段回答到齊才合成，字數已知，先估音長，再取一定比例當開播前要先收著的音訊。
 *
 * 為什麼按比例：TTS 送音是一陣一陣的，平均比播放快也可能某一刻見底；送音速度接近即時時，
 * 音訊越長，中途越容易見底。短回答幾乎不多等，長回答多收一點再開播。
 */

/** 開播前先收著的時間占預估音長的比例。 */
export const SPEECH_START_LEAD_RATIO = 0.04
/** 再長的回答最多也只多等這麼久，免得第一聲拖太晚。 */
export const SPEECH_START_LEAD_MAX_MS = 800

// 實測（Gemini、VoxCPM、Edge）中文約每秒 4 字。
const CJK_CHARS_PER_SECOND = 4
const LATIN_WORDS_PER_SECOND = 2.5
const CJK = /[㐀-鿿豈-﫿]/g
const LATIN_WORD = /[A-Za-z0-9]+(?:['.-][A-Za-z0-9]+)*/g

/** Rough speaking time of a reply, in seconds. */
export function estimatedSpeechSeconds(text: string): number {
  const cjk = text.match(CJK)?.length ?? 0
  const words = text.replace(CJK, ' ').match(LATIN_WORD)?.length ?? 0
  return cjk / CJK_CHARS_PER_SECOND + words / LATIN_WORDS_PER_SECOND
}

/**
 * How long to hold the start of this reply's audio before playing, in ms:
 * a share of its estimated length, at least `minMs` and at most
 * `SPEECH_START_LEAD_MAX_MS` (or `minMs` when that is larger).
 */
export function speechStartLeadMs(text: string, minMs: number): number {
  const proportional = estimatedSpeechSeconds(text) * 1000 * SPEECH_START_LEAD_RATIO
  const ceiling = Math.max(SPEECH_START_LEAD_MAX_MS, minMs)
  return Math.round(Math.min(ceiling, Math.max(minMs, proportional)))
}
