/**
 * The video that is on screen, whichever mouth engine draws it.
 *
 * The original runtime's script reads the global `window.characterVideo` itself, so
 * that global must always stay the original runtime's own element: pointing it at
 * the v2 engine's video makes the vendor loop draw (or throw on) a video
 * it has no data for. Code that only needs "the visible video" (autoplay prompts,
 * stall recovery, diagnostics) asks here instead.
 */
// undefined: the original runtime is on screen. null: a character without a video (gnm) is, so nothing may
// wait for one to play or ask for a tap to start it.
let engineVideo: HTMLVideoElement | null | undefined

export function setEngineVideo(video: HTMLVideoElement | null | undefined): void {
  engineVideo = video
}

export function activeAvatarVideo(): HTMLVideoElement | undefined {
  return engineVideo === undefined ? globalThis.window?.characterVideo : engineVideo ?? undefined
}
