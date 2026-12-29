import type { MotionSegment } from '../../../shared/avatar/motion/motion-controller.js'

export type AvatarMotionState = 'idle' | 'thinking' | 'speaking' | 'greeting' | 'bye'
export type AvatarMotionGesture = 'greeting' | 'bye'

// 創造智能醫院與它的 dev 鏡像（2026-12-02 元復醫院、AWS-dev 併入創造智能醫院後刪除）。
export const HCIOT_MOTION_PROJECT_IDS: readonly string[] = [
  'proj-b85afb8bb6',
  'dev-4609506c90',
]
export const HCIOT_MOTION_CHARACTER_ID = 'hciot-motion'
export const HCIOT_MOTION_VERSION = 'hciot-v1'
export const HCIOT_MOTION_SEGMENTS: Record<AvatarMotionState, MotionSegment> = {
  idle: { start: 0, end: 8 },
  thinking: { start: 8, end: 16 },
  speaking: { start: 0, end: 8 },
  greeting: { start: 16, end: 24, loop: false, next: 'idle' },
  bye: { start: 24, end: 32, loop: false, next: 'idle' },
}

/** 內部過渡段：思考片裡手從下巴放下來的那一段，不是可以指定的動作狀態。 */
export const HAND_RELEASE = 'hand-release'
const FPS = 25
const THINKING_START = HCIOT_MOTION_SEGMENTS.thinking.start
// 思考片內的影格編號，由逐格量測雙手、雙肩、鼻尖與說話起點的距離得出；換素材要重量。
const RAISING_FIRST_FRAME = 40
const CHIN_FIRST_FRAME = 49
const RELEASE_FIRST_FRAME = 112
const RELEASE_LAST_FRAME = 132
/** 開始準備說話片的時刻：比手放到定位早兩格，背景解碼完剛好接上。 */
export const HAND_RELEASE_DONE = THINKING_START + (RELEASE_LAST_FRAME - 2) / FPS
/** 抬手途中先抬到下巴再放下；不能提早換片，前兩格的手離下巴還有一大段，畫布又比影片慢一格。 */
export const HAND_RAISED = THINKING_START + (CHIN_FIRST_FRAME + 1) / FPS
export const HAND_RELEASE_RATE = 2
/** 換畫面與淡化期間的速度；暫停會讓對嘴引擎停止繪製，所以只放慢。 */
export const HAND_RELEASE_HOLD_RATE = 0.25
export const MOTION_SEGMENTS: Record<AvatarMotionState | typeof HAND_RELEASE, MotionSegment> = {
  ...HCIOT_MOTION_SEGMENTS,
  [HAND_RELEASE]: {
    start: THINKING_START + RELEASE_FIRST_FRAME / FPS,
    end: HCIOT_MOTION_SEGMENTS.thinking.end, loop: false, next: 'speaking',
  },
}

export type HandReleaseStep = 'raising' | 'chin' | 'lowering'

/**
 * 思考片播到這個時刻要開口時，手該怎麼放：
 * raising＝正在抬手，抬到下巴再放；chin＝停在下巴，跳到放手段；
 * lowering＝正在放下，原片播完就好；null＝已在腰前，可直接接。
 */
export function handReleaseStep(time: number): HandReleaseStep | null {
  const frame = Math.floor((time - THINKING_START) * FPS + 1e-6)
  if (frame >= RAISING_FIRST_FRAME && frame < CHIN_FIRST_FRAME) return 'raising'
  if (frame >= CHIN_FIRST_FRAME && frame < RELEASE_FIRST_FRAME) return 'chin'
  return frame >= RELEASE_FIRST_FRAME && frame < RELEASE_LAST_FRAME ? 'lowering' : null
}

export function hasAvatarMotionProfile(characterId: string, projectId?: string): boolean {
  return characterId === HCIOT_MOTION_CHARACTER_ID
    && Boolean(projectId && HCIOT_MOTION_PROJECT_IDS.includes(projectId))
}

export function validateAvatarMotionManifest(value: unknown): void {
  const manifest = value as {
    id?: string; fps?: number; frameCount?: number; width?: number; height?: number;
    segments?: Record<string, { start?: number; end?: number }>;
  } | null
  if (manifest?.id !== HCIOT_MOTION_VERSION || manifest.fps !== 25
    || manifest.frameCount !== 800 || manifest.width !== 1080 || manifest.height !== 1920) {
    throw new Error('HCIOT 動作素材版本或影片規格不符')
  }
  for (const state of ['idle', 'thinking', 'greeting', 'bye'] as const) {
    const actual = manifest.segments?.[state], expected = HCIOT_MOTION_SEGMENTS[state]
    if (actual?.start !== expected.start || actual?.end !== expected.end) {
      throw new Error(`HCIOT 動作素材 ${state} 時間軸不符`)
    }
  }
}
