import { MotionSegmentPlayer, waitForDecodedFrame } from '../../../shared/avatar/motion/motion-controller.js'
import { MotionVideoCache } from '../../../shared/avatar/motion/video-cache.js'
import {
  HAND_RAISED,
  HAND_RELEASE,
  HAND_RELEASE_DONE,
  HAND_RELEASE_HOLD_RATE,
  HAND_RELEASE_RATE,
  MOTION_SEGMENTS,
  handReleaseStep,
  validateAvatarMotionManifest,
  type AvatarMotionState,
  type HandReleaseStep,
} from './avatarMotionProfile'

/** 放手段最多佔用的時間；逾時就直接切到說話，不讓聲音一直等。 */
const HAND_RELEASE_TIMEOUT_MS = 1500
const FADE_MS = 180
// 放手段開頭與托腮姿勢幾乎相同，手接著就快速移動；淡化太久反而會疊出兩隻手。
const HAND_RELEASE_FADE_MS = 80

const cancelled = () => new DOMException('取消', 'AbortError')

interface SessionOptions {
  baseUrl: string
  signal: AbortSignal
  bypassCache?: boolean
  applyData: (payload: Uint8Array, url: string) => void
  onChange: (state: AvatarMotionState) => void
  onUpdate: () => void
}

/** Owns decoders and canvas observation, while the existing WASM instance owns all mouth rendering. */
export class AvatarMotionSession {
  private readonly abort = new AbortController()
  private readonly initialVideo: HTMLVideoElement
  private player: MotionSegmentPlayer | null = null
  private cache: MotionVideoCache | null = null
  private blobUrl: string | null = null
  private disposed = false
  private desired: AvatarMotionState = 'idle'
  private pending: Promise<boolean> | null = null
  private releasing: AbortController | null = null
  private loopTimer: ReturnType<typeof setTimeout> | undefined
  private transition: ((state: string) => Promise<boolean>) | null = null
  private restoreDraw: (() => void) | null = null
  private frames = 0
  private renderedVideo: CanvasImageSource | null = null
  private frozen = false
  private held: HTMLCanvasElement | null = null
  private canvas: HTMLCanvasElement | null = null
  private incoming: { video: HTMLVideoElement, state: string, lease?: object, decoded?: boolean } | null = null
  private activeVideo: HTMLVideoElement
  private readonly errors: string[] = []
  private readonly externalAbort = () => this.dispose()

  constructor(private readonly options: SessionOptions) {
    const video = window.characterVideo
    if (!video) throw new Error('角色播放器尚未初始化')
    this.initialVideo = video
    this.activeVideo = video
    options.signal.addEventListener('abort', this.externalAbort, { once: true })
  }

  private assertActive(): void {
    if (this.disposed || this.options.signal.aborted) throw cancelled()
  }

  async start(): Promise<void> {
    try {
      this.assertActive()
      const signal = this.abort.signal
      const [manifest, data, video] = await Promise.all([
        this.fetch('manifest.json').then((response) => response.json()),
        this.fetch('combined_data.json.gz').then((response) => response.arrayBuffer()),
        this.fetch('01.webm').then((response) => response.blob()),
      ])
      this.assertActive()
      validateAvatarMotionManifest(manifest)
      this.installObserver()
      this.freezeFrame()
      this.initialVideo.pause()
      this.blobUrl = URL.createObjectURL(video)
      await this.loadVideo(this.initialVideo, this.blobUrl)
      this.assertActive()
      if (this.initialVideo.videoWidth !== 1080 || this.initialVideo.videoHeight !== 1920
        || this.initialVideo.duration < 31.99 || this.initialVideo.duration > 32.2) {
        throw new Error('HCIOT 動作影片尺寸或長度不符')
      }
      this.options.applyData(new Uint8Array(data), `${this.options.baseUrl}/combined_data.json.gz`)
      this.assertActive()
      // Speaking uses the same idle entry decoder, keeping the pool bounded and useful.
      const cacheSegments = { ...MOTION_SEGMENTS }
      delete (cacheSegments as Partial<typeof cacheSegments>).speaking
      const deviceMemory = (navigator as Navigator & { deviceMemory?: number }).deviceMemory
      const cache = new MotionVideoCache(this.initialVideo, cacheSegments, {
        maxEntries: deviceMemory !== undefined && deviceMemory <= 4 ? 2 : 3,
        createVideo: async (source) => {
          this.assertActive()
          const standby = document.createElement('video')
          standby.hidden = true
          document.body.appendChild(standby)
          try {
            await this.loadVideo(standby, source)
            this.assertActive()
            return standby
          } catch (error) {
            standby.pause()
            standby.removeAttribute('src')
            standby.load()
            standby.remove()
            throw error
          }
        },
      })
      this.cache = cache
      try { await cache.warm() }
      catch (error) {
        cache.dispose({ keepActive: true })
        this.cache = null
        this.assertActive()
        this.recordError(error)
      }
      this.assertActive()
      const cacheState = (state: string) => state === 'speaking' ? 'idle' : state
      this.player = new MotionSegmentPlayer(this.initialVideo, MOTION_SEGMENTS, {
        reuseContinuousSegment: true,
        beforeSeek: () => {
          // Keep the outgoing animation moving during a cache miss. Only the
          // single-decoder fallback must hide its own seek immediately.
          if (!this.cache) this.freezeFrame()
          this.options.onUpdate()
        },
        ...(this.cache ? {
          acquireVideo: (state: string, requestSignal: AbortSignal) => {
            // 思考要循環而播放器還停在放手起點：拿回同一格，不要擠掉說話要用的播放器。
            if (state === 'thinking') this.reparkStandby(HAND_RELEASE, 'thinking')
            return this.cache!.acquire(cacheState(state), requestSignal)
          },
          // Only remember the standby here; it starts playing next while WASM keeps
          // drawing the outgoing motion, and is swapped in once it has a frame.
          activateVideo: (selected: HTMLVideoElement, state: string, lease?: object) => {
            this.assertActive()
            this.incoming = { video: selected, state: cacheState(state), lease }
          },
        } : {}),
        afterSeek: async (state, requestSignal, selected) => {
          const segment = MOTION_SEGMENTS[state as keyof typeof MOTION_SEGMENTS]
          const incoming = this.incoming?.video === selected ? this.incoming : null
          if (incoming) {
            // 新播放器在背景解出畫面前，舊動作照常播放、不凍結；
            // 凍結只留給「切換來源到 WASM 畫出新畫面」這一小段。
            try { incoming.decoded = await this.waitForIncomingFrame(selected, requestSignal, segment) }
            catch (error) {
              if (this.incoming === incoming) this.incoming = null
              void this.cache?.release(selected, incoming.lease!)?.catch(() => {})
              throw error
            }
            this.assertActive()
            this.incoming = null
            // 換畫面的時間依機器快慢而異；放手段先近乎停住，免得淡化時疊到已經放下的手。
            if (state === HAND_RELEASE) selected.playbackRate = HAND_RELEASE_HOLD_RATE
            this.freezeFrame()
            this.cache!.activate(selected, incoming.state, {
              deferRefill: true,
              // 思考片的待命播放器輪流停在放手起點與循環起點，不必多開一個解碼器。
              ...(state === 'thinking' ? { refillAs: HAND_RELEASE } : {}),
              ...(state === HAND_RELEASE ? { refillAs: 'thinking' } : {}),
            })
            window.characterVideo = selected
            this.activeVideo = selected
            // 舊動作已播到片段結尾才切的，還沒確認新畫面已解碼，這裡補等。
            if (!incoming.decoded) await waitForDecodedFrame(selected, requestSignal, segment)
          } else {
            // play()/seeked and a draw of the right element do not prove that
            // its decoded surface has advanced to the requested segment yet.
            await waitForDecodedFrame(selected, requestSignal, segment)
          }
          await this.waitForRenderedFrame(selected, requestSignal)
          await this.revealFrame(requestSignal, state === HAND_RELEASE ? HAND_RELEASE_FADE_MS : FADE_MS)
          void this.cache?.refill()?.then(
            () => { if (!this.disposed) this.options.onUpdate() },
            // 回填被下一個動作改派是正常流程，不算錯誤。
            (error) => { if (!this.disposed && error?.name !== 'AbortError') this.recordError(error) },
          )
        },
        onChange: (state) => {
          if (state === HAND_RELEASE) return this.options.onUpdate()
          clearTimeout(this.loopTimer)
          if (state === 'thinking') this.prepareLoopAfterRelease()
          else this.reparkStandby(HAND_RELEASE, 'thinking')
          this.desired = state as AvatarMotionState
          this.options.onChange(this.desired)
          this.options.onUpdate()
        },
        onError: (error) => this.recordError(error),
      })
      // The controller also requests loops and one-shot completion itself. Track those
      // promises too, so a speech gate cannot bypass an in-flight automatic transition.
      const transition = this.player.setState.bind(this.player)
      this.transition = transition
      this.player.setState = (state, reason) => {
        this.desired = state as AvatarMotionState
        const pending = transition(state, reason).catch((error) => {
          if (!this.disposed) this.recordError(error)
          return false
        }).finally(() => {
          if (this.pending !== pending) return
          this.pending = null
          if (!this.disposed) this.options.onUpdate()
        })
        this.pending = pending
        return pending
      }
      if (!await this.player.setState('idle') || signal.aborted) throw cancelled()
    } catch (error) {
      this.dispose()
      throw error
    }
  }

  private async fetch(name: string): Promise<Response> {
    const bypassCache = this.options.bypassCache
    const query = bypassCache && name === '01.webm' ? `?r=${Date.now()}` : ''
    const response = await fetch(`${this.options.baseUrl}/${name}${query}`, {
      signal: this.abort.signal,
      ...(bypassCache ? { cache: 'reload' } : {}),
    })
    if (!response.ok) throw new Error(`HCIOT 素材 ${name} HTTP ${response.status}`)
    return response
  }

  private loadVideo(video: HTMLVideoElement, source: string): Promise<void> {
    const signal = this.abort.signal
    this.assertActive()
    video.muted = true
    video.playsInline = true
    video.loop = false
    video.preload = 'auto'
    return new Promise((resolve, reject) => {
      const finish = (error?: unknown) => {
        clearTimeout(timer)
        video.removeEventListener('loadeddata', loaded)
        video.removeEventListener('error', failed)
        signal.removeEventListener('abort', aborted)
        error ? reject(error) : resolve()
      }
      const loaded = () => finish()
      const failed = () => finish(new Error('HCIOT 動作影片無法解碼'))
      const aborted = () => finish(cancelled())
      const timer = setTimeout(() => finish(new Error('HCIOT 動作影片載入逾時')), 15000)
      video.addEventListener('loadeddata', loaded)
      video.addEventListener('error', failed)
      signal.addEventListener('abort', aborted, { once: true })
      video.src = source
      video.load()
      // iOS 關掉「自動播放影片預覽」時，沒有手勢 load() 不會開始，也沒有任何事件；正常情況
      // 呼叫後 networkState 就不是 EMPTY（0）。不等 15 秒，馬上退回一般人物，由它請使用者點一下。
      if (video.networkState === 0) finish(new Error('HCIOT 動作影片要使用者點擊後才能載入'))
    })
  }

  private installObserver(): void {
    this.canvas = document.getElementById('canvas_video') as HTMLCanvasElement | null
    this.held = document.getElementById('avatar-motion-held') as HTMLCanvasElement | null
    const context = this.canvas?.getContext('2d')
    if (!context || !this.held) throw new Error('HCIOT 動作舞台尚未準備')
    Object.assign(this.held.style, {
      objectFit: 'contain', width: '100%', height: '100%', pointerEvents: 'none',
    })
    const original = context.drawImage
    const session = this
    const observed = function (source: CanvasImageSource, ...args: number[]) {
      Reflect.apply(original, context, [source, ...args])
      if (source === window.characterVideo) {
        session.frames += 1
        session.renderedVideo = source
      }
    } as typeof context.drawImage
    context.drawImage = observed
    this.restoreDraw = () => {
      if (context.drawImage === observed) context.drawImage = original
    }
  }

  private freezeFrame(): void {
    if (!this.held || !this.canvas) return
    const context = this.held.getContext('2d')
    if (this.frozen && context) {
      // An interrupted fade must hold the composite the user actually saw,
      // rather than flashing back to the fully opaque earlier pose.
      context.globalCompositeOperation = 'destination-in'
      context.globalAlpha = Number(this.held.style.opacity)
      context.fillRect(0, 0, this.held.width, this.held.height)
      context.globalAlpha = 1
      context.globalCompositeOperation = 'destination-over'
      context.drawImage(this.canvas, 0, 0)
      context.globalCompositeOperation = 'source-over'
    } else {
      this.held.width = this.canvas.width
      this.held.height = this.canvas.height
      context?.drawImage(this.canvas, 0, 0)
    }
    this.frozen = true
    this.held.style.opacity = '1'
  }

  /**
   * Resolves true once the standby shows a frame of its segment, or false as soon as
   * the outgoing motion reaches its own segment end (a loop or one-shot completion
   * starts there), so the old clip never plays into the next segment's frames.
   */
  private async waitForIncomingFrame(
    video: HTMLVideoElement, signal: AbortSignal, segment: { start: number, end: number },
  ): Promise<boolean> {
    const outgoing = window.characterVideo
    const ending = this.player ? MOTION_SEGMENTS[this.player.state as keyof typeof MOTION_SEGMENTS] : null
    const local = new AbortController()
    const stop = () => local.abort()
    signal.addEventListener('abort', stop, { once: true })
    try {
      return await Promise.race([
        waitForDecodedFrame(video, local.signal, segment).then(() => true),
        this.animate(local.signal, () => !ending || !outgoing || outgoing.paused
          || outgoing.currentTime >= ending.end - 0.12).then(() => false),
      ])
    } finally {
      signal.removeEventListener('abort', stop)
      local.abort()
    }
  }

  private waitForRenderedFrame(video: HTMLVideoElement, signal: AbortSignal): Promise<void> {
    const first = this.frames, started = performance.now()
    return this.animate(signal, () => {
      if (performance.now() - started > 4000) throw new Error('HCIOT 對嘴引擎沒有呈現新畫面')
      return this.frames > first && this.renderedVideo === video
    })
  }

  private async revealFrame(signal: AbortSignal, duration: number): Promise<void> {
    const started = performance.now()
    await this.animate(signal, () => {
      const progress = Math.min(1, (performance.now() - started) / duration)
      const fade = progress * progress * (3 - 2 * progress)
      if (this.held) this.held.style.opacity = String(1 - fade)
      return progress === 1
    })
    this.frozen = false
  }

  private animate(signal: AbortSignal, tick: () => boolean): Promise<void> {
    return new Promise((resolve, reject) => {
      let frame = 0
      const finish = (error?: unknown) => {
        cancelAnimationFrame(frame)
        signal.removeEventListener('abort', aborted)
        error ? reject(error) : resolve()
      }
      const aborted = () => finish(cancelled())
      const next = () => {
        try {
          this.assertActive()
          if (signal.aborted) return aborted()
          if (tick()) return finish()
          frame = requestAnimationFrame(next)
        } catch (error) { finish(error) }
      }
      signal.addEventListener('abort', aborted, { once: true })
      next()
    })
  }

  setState(state: AvatarMotionState, force = false): Promise<boolean> {
    if (this.disposed || !this.player) return Promise.resolve(false)
    if (!force && this.desired === state) {
      if (this.pending) return this.pending
      if (!this.player.transitioning && this.player.state === state) return Promise.resolve(true)
    }
    this.releasing?.abort()
    this.releasing = null
    const step = state === 'speaking' ? this.nextHandStep() : null
    if (!step) return this.player.setState(state)
    this.desired = state
    const pending = this.lowerHandThenSpeak(step).finally(() => {
      if (this.pending === pending) this.pending = null
    })
    this.pending = pending
    return pending
  }

  private nextHandStep(): HandReleaseStep | null {
    if (!this.player || this.player.transitioning || this.player.state !== 'thinking') return null
    // 背景分頁不會更新畫面，放手只會讓聲音白等。
    if (document.visibilityState === 'hidden') return null
    const step = handReleaseStep(this.activeVideo.currentTime)
    // 沒有備好放手段（待命播放器建立失敗、還在跳轉）就照原本的淡化切換。
    return step !== 'lowering' && !this.cache?.ready(HAND_RELEASE) ? null : step
  }

  /** 先讓手真的放下來再接說話；被新的切換取代時回傳 false。 */
  private async lowerHandThenSpeak(step: HandReleaseStep): Promise<boolean> {
    const abort = new AbortController()
    this.releasing = abort
    const timer = setTimeout(() => abort.abort(), HAND_RELEASE_TIMEOUT_MS)
    const stopped = new Promise<boolean>((resolve) => {
      abort.signal.addEventListener('abort', () => resolve(false), { once: true })
    })
    const thinking = this.activeVideo
    let video: HTMLVideoElement | null = null
    try {
      if (step === 'raising') {
        thinking.playbackRate = HAND_RELEASE_RATE
        await this.animate(abort.signal, () => thinking.paused || thinking.currentTime >= HAND_RAISED)
      }
      const lowering = step === 'lowering'
        || await Promise.race([this.transition!(HAND_RELEASE), stopped])
      if (lowering && !abort.signal.aborted) {
        const lowered = this.activeVideo
        video = lowered
        lowered.playbackRate = HAND_RELEASE_RATE
        await this.animate(abort.signal, () => lowered.paused || lowered.currentTime >= HAND_RELEASE_DONE)
      }
    } catch (error) {
      if (!abort.signal.aborted && !this.disposed) this.recordError(error)
    } finally {
      clearTimeout(timer)
    }
    try {
      if (this.disposed || !this.player || this.releasing !== abort) return false
      this.releasing = null
      // 逾時的時候放手段可能剛換上來、還在放慢，也要記得恢復。
      video ??= this.activeVideo
      return await this.player.setState('speaking')
    } finally {
      // 說話片在背景解碼時手還在放，換過去才恢復速度；中途取消也走這裡。
      for (const used of [thinking, video, this.activeVideo, this.player?.video]) {
        if (used) used.playbackRate = 1
      }
    }
  }

  /** 過了放手時刻就用不到放手段，趁思考片播完前把待命播放器移回循環起點。 */
  private prepareLoopAfterRelease(): void {
    const remaining = Math.max(0, HAND_RELEASE_DONE - this.activeVideo.currentTime)
    this.loopTimer = setTimeout(() => {
      if (this.disposed || this.player?.state !== 'thinking' || this.releasing) return
      if (this.activeVideo.currentTime < HAND_RELEASE_DONE) return this.prepareLoopAfterRelease()
      this.reparkStandby(HAND_RELEASE, 'thinking')
    }, remaining * 1000 + 50)
  }

  private reparkStandby(from: string, to: string): void {
    // 背景準備失敗時，下次切換會重新準備，這裡只要讓畫面更新快取狀態。
    void this.cache?.repark(from, to)?.catch(() => {}).then(() => {
      if (!this.disposed) this.options.onUpdate()
    })
  }

  private recordError(error: unknown): void {
    this.errors.push(error instanceof Error ? error.message : String(error))
    if (this.errors.length > 30) this.errors.shift()
    this.options.onUpdate()
  }

  snapshot() {
    return {
      state: this.player?.state ?? null,
      transitioning: this.player?.transitioning ?? false,
      loops: this.player?.loops ?? 0,
      transitions: [...(this.player?.transitions ?? [])],
      cache: this.cache?.snapshot() ?? null,
      errors: [...this.errors, ...(this.player?.errors ?? [])],
    }
  }

  dispose(): void {
    if (this.disposed) return
    this.disposed = true
    this.options.signal.removeEventListener('abort', this.externalAbort)
    this.abort.abort()
    this.releasing?.abort()
    clearTimeout(this.loopTimer)
    this.player?.dispose()
    // The global decoder is reused by the next ordinary character load.
    this.cache?.dispose({ keepActive: true })
    this.cache = null
    this.restoreDraw?.()
    this.restoreDraw = null
    if (this.held) this.held.style.opacity = '0'
    // The standby may already be playing mid-handoff; WASM still draws activeVideo.
    for (const video of new Set([this.activeVideo, this.player?.video ?? this.activeVideo])) video.pause()
    this.activeVideo.loop = false
    if (this.blobUrl) URL.revokeObjectURL(this.blobUrl)
    this.blobUrl = null
  }
}
