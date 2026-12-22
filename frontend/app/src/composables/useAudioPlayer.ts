/**
 * useAudioPlayer — Vue 3 composable for PCM audio playback + WASM lip-sync feeding.
 *
 * Accepts raw PCM chunks (16 kHz, mono, 16-bit LE — either binary or base64),
 * schedules them for gapless playback via AudioContext, and simultaneously
 * forwards each chunk to the avatar WASM runtime for real-time lip-sync.
 */
import { ref, readonly, onUnmounted } from 'vue'
import { PcmScheduler } from '@shared/speech'
import type { EngineAudio } from './useAvatarEngineRuntime'

interface AudioPlayerOptions {
       /**
        * The experimental mouth engine's audio owner while it is on screen, else null.
        * It plays the PCM it animates, so the generic scheduler steps aside.
        */
       engineAudio?: () => EngineAudio | null
       /** Callback to push PCM to WASM lip-sync engine */
       onPcmChunk?: (pcm: Int16Array) => void
       /** Called with the current output volume while audio is playing */
       onPlaybackVolume?: (volume: number) => void
       /** Called when the entire queued audio finishes playing */
       onPlaybackEnd?: () => void
       /** Called when the first source in a playback queue is scheduled */
       onPlaybackStart?: () => void
       /** Called when playback is stopped before the queue drains naturally */
       onPlaybackReset?: () => void
       /** Called when the audio queue drains (last scheduled chunk has played) */
       onQueueEmpty?: () => void
       /** Called when a chunk is dropped due to a decode/scheduling error */
       onChunkDropped?: (reason: string) => void
}

export function useAudioPlayer(options: AudioPlayerOptions = {}) {
       const isPlaying = ref(false)

       const scheduler = new PcmScheduler({
              sampleRate: 16000,
              onPcmChunk: options.onPcmChunk,
              onPlaybackVolume: options.onPlaybackVolume,
              onPlaybackStart: () => {
                     isPlaying.value = true
                     options.onPlaybackStart?.()
              },
              onPlaybackEnd: () => {
                     isPlaying.value = false
                     options.onPlaybackEnd?.()
              },
              onPlaybackReset: () => {
                     isPlaying.value = false
                     options.onPlaybackReset?.()
              },
              onQueueEmpty: () => {
                     isPlaying.value = false
                     options.onQueueEmpty?.()
              },
              onChunkDropped: options.onChunkDropped,
       })

       const engineAudio = options.engineAudio ?? (() => null)
       const enginePlayback = createEnginePlayback(options, isPlaying)

       async function playChunk(data: ArrayBuffer | string): Promise<void> {
              const engine = engineAudio()
              if (engine) return enginePlayback.playChunk(engine, data)
              await scheduler.playChunk(data)
              isPlaying.value = scheduler.isPlaying
       }

       function stopAll(): void {
              enginePlayback.stop(engineAudio())
              scheduler.stopAll()
              isPlaying.value = false
       }

       function resetSchedule(): void {
              enginePlayback.stop(engineAudio())
              scheduler.resetSchedule()
       }

       function flush(): void {
              enginePlayback.stop(engineAudio())
              scheduler.flush()
              isPlaying.value = false
       }

       async function resumeContext(force = false): Promise<void> {
              const engine = engineAudio()
              if (engine) return engine.prepareAudio()
              await scheduler.resumeContext(force)
       }

       function rebuildContext(): AudioContext {
              isPlaying.value = false
              const engine = engineAudio()
              // The engine's context cannot be replaced; resuming it is the recovery.
              if (engine) return engine.audioContext()
              return scheduler.rebuildContext()
       }

       onUnmounted(() => {
              enginePlayback.dispose()
              scheduler.dispose()
       })

       return {
              isPlaying: readonly(isPlaying),
              playChunk,
              stopAll,
              resetSchedule,
              flush,
              resumeContext,
              clock: () => engineAudio()?.audioContext().currentTime ?? scheduler.clock,
              contextState: () => engineAudio()?.audioContext().state ?? scheduler.contextState,
              rebuildContext,
       }
}

const ENGINE_ACTIVE_STATES = new Set(['buffering', 'playing', 'rebuffering', 'draining'])
// Reply audio arrives in bursts; this long a silence means the reply is complete.
const ENGINE_FINISH_AFTER_MS = 180
// Ending the stream makes the engine play out all it holds before it takes the next
// chunk, so a pause must not end a reply that still has audio buffered. The engine
// withholds its last ~160 ms until the end, hence a threshold above that.
const ENGINE_FINISH_BELOW_SECONDS = 0.3
const ENGINE_FINISH_POLL_MS = 50

/** Map the experimental engine's playback states onto this player's callbacks. */
function createEnginePlayback(options: AudioPlayerOptions, isPlaying: { value: boolean }) {
       let subscribed: { engine: EngineAudio; unsubscribe: () => void } | null = null
       let started = false
       let generation = 0
       let finishTimer: ReturnType<typeof setTimeout> | null = null

       function cancelFinish(): void {
              if (finishTimer !== null) clearTimeout(finishTimer)
              finishTimer = null
       }

       function follow(engine: EngineAudio): void {
              if (subscribed?.engine === engine) return
              subscribed?.unsubscribe()
              subscribed = {
                     engine,
                     unsubscribe: engine.subscribePlayback((state) => {
                            isPlaying.value = ENGINE_ACTIVE_STATES.has(state)
                            if (state === 'playing' && !started) {
                                   started = true
                                   options.onPlaybackStart?.()
                            }
                            if ((state === 'ready' || state === 'error') && started) {
                                   started = false
                                   options.onPlaybackEnd?.()
                                   options.onQueueEmpty?.()
                            }
                     }),
              }
       }

       async function playChunk(engine: EngineAudio, data: ArrayBuffer | string): Promise<void> {
              follow(engine)
              const revision = generation
              cancelFinish()
              const pcm = typeof data === 'string'
                     ? new Int16Array(Uint8Array.from(atob(data), (c) => c.charCodeAt(0)).buffer)
                     : new Int16Array(data.slice(0))
              try {
                     await engine.pushAudio(pcm)
              } catch (error) {
                     if (revision !== generation) return
                     options.onChunkDropped?.(String(error))
                     throw error
              }
              if (revision !== generation) return
              finishWhenDrained(engine, revision, ENGINE_FINISH_AFTER_MS)
       }

       function finishWhenDrained(engine: EngineAudio, revision: number, delayMs: number): void {
              cancelFinish()
              finishTimer = setTimeout(() => {
                     finishTimer = null
                     if (revision !== generation) return
                     if (started && engine.bufferedSeconds() > ENGINE_FINISH_BELOW_SECONDS) {
                            finishWhenDrained(engine, revision, ENGINE_FINISH_POLL_MS)
                            return
                     }
                     void engine.finishAudio().catch((error) => {
                            if (revision === generation) options.onChunkDropped?.(String(error))
                     })
              }, delayMs)
       }

       function stop(engine: EngineAudio | null): void {
              generation++
              cancelFinish()
              const wasStarted = started
              started = false
              if (!engine) return
              engine.clearAudio()
              if (wasStarted) options.onPlaybackReset?.()
       }

       return {
              playChunk,
              stop,
              dispose(): void {
                     generation++
                     cancelFinish()
                     subscribed?.unsubscribe()
                     subscribed = null
              },
       }
}
