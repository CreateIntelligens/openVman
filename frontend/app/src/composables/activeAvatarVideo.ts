/**
 * The video that is on screen, whichever mouth engine draws it.
 *
 * The original runtime's script reads the global `window.characterVideo` itself, so
 * that global must always stay the original runtime's own element: pointing it at
 * the experimental engine's video makes the vendor loop draw (or throw on) a video
 * it has no data for. Code that only needs "the visible video" (autoplay prompts,
 * stall recovery, diagnostics) asks here instead.
 */
let engineVideo: HTMLVideoElement | null = null

export function setEngineVideo(video: HTMLVideoElement | null): void {
  engineVideo = video
}

export function activeAvatarVideo(): HTMLVideoElement | undefined {
  return engineVideo ?? globalThis.window?.characterVideo
}
