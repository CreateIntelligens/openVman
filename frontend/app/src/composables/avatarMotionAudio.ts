export function resolveAvatarMotionIntent(input: {
  playing: boolean; preparing: boolean; thinking: boolean; ttsPending: boolean;
}): 'idle' | 'thinking' | 'speaking' {
  if (input.playing || input.preparing) return 'speaking'
  return input.thinking || input.ttsPending ? 'thinking' : 'idle'
}

/**
 * Keep initial PCM behind the visual handoff and the start lead; cancellation
 * drops stale chunks. Audio and mouth are released together, so holding the
 * start never puts the mouth ahead of the sound.
 */
export function createAvatarMotionAudioGate<T>(options: {
  enabled: () => boolean
  playing: () => boolean
  prepare: () => Promise<unknown>
  play: (data: T) => Promise<void>
  onPreparing: (pending: boolean) => void
  onError: (error: unknown) => void
  /** How long to hold the start of speech, in ms; read once when speech starts. */
  lead?: () => number
}) {
  let generation = 0
  let pending = 0
  let preparation: Promise<unknown> | null = null
  return {
    async play(data: T): Promise<void> {
      const revision = generation
      const starting = !options.playing()
      if (starting && !preparation) {
        const handoff = options.enabled()
        const leadMs = options.lead?.() ?? 0
        if (handoff || leadMs > 0) {
          const current = Promise.all([
            handoff ? options.prepare().catch(options.onError) : null,
            leadMs > 0 ? new Promise((resolve) => setTimeout(resolve, leadMs)) : null,
          ]).finally(() => {
            if (preparation === current) preparation = null
          })
          preparation = current
        }
      }
      const held = starting ? preparation : null
      if (held) {
        pending += 1
        options.onPreparing(true)
      }
      try {
        if (held) await held
        if (revision === generation) await options.play(data)
      } finally {
        if (held && revision === generation) {
          pending -= 1
          options.onPreparing(pending > 0)
        }
      }
    },
    cancel(): void {
      generation += 1
      pending = 0
      preparation = null
      options.onPreparing(false)
    },
  }
}
