/**
 * Chooses the mouth engine per character. Every character uses the original
 * runtime unless an admin switched it to v2 or gnm and it has that engine's
 * data; motion-profile characters always stay original.
 *
 * v2 and gnm are drawn by one shared engine (useAvatarEngineRuntime), each on
 * its own canvas. The returned object has the original runtime's shape, so
 * stage and conversation code does not change. While every character is
 * original, each call goes straight to the original runtime and the shared
 * engine is never loaded.
 */
import { computed, ref } from "vue";

import { setEngineVideo } from "./activeAvatarVideo";
import { hasAvatarMotionProfile } from "./avatarMotionProfile";
import { useAvatarEngineRuntime, type EngineAudio, type SharedEngine } from "./useAvatarEngineRuntime";
import type { useOpenVmanAvatarRuntime } from "./useOpenVmanAvatarRuntime";

export type MouthEngine = "original" | SharedEngine;

type OriginalRuntime = ReturnType<typeof useOpenVmanAvatarRuntime>;
type LoadOptions = Parameters<OriginalRuntime["loadCharacter"]>[3];

export function useAvatarRenderer(
  original: OriginalRuntime,
  engineFor: (charId: string) => MouthEngine = () => "original",
) {
  const shared = useAvatarEngineRuntime();
  const active = ref<MouthEngine>("original");
  let latestLoad = 0;
  const onShared = () => active.value !== "original";
  function showOriginal(): void {
    if (!onShared()) return;
    shared.suspend();
    setEngineVideo(undefined);
    active.value = "original";
  }

  function chooseEngine(charId: string, projectId?: string): MouthEngine {
    return hasAvatarMotionProfile(charId, projectId) ? "original" : engineFor(charId);
  }

  async function loadCharacter(
    charId: string,
    assetsBase?: string,
    projectId?: string,
    options?: LoadOptions,
  ): Promise<void> {
    const load = ++latestLoad;
    const next = chooseEngine(charId, projectId ?? undefined);
    if (next === "original") {
      showOriginal();
      return original.loadCharacter(charId, assetsBase, projectId, options);
    }
    if (!onShared()) {
      original.clearAudio();
      original.resetSpeaking();
      original.disposeMotion();
      // The original runtime's script keeps drawing and running inference for as long as its
      // video has a source, even paused (measured: the v2 engine's saving is lost
      // with it). An element without a source idles that loop; loadCharacter sets it again.
      const originalVideo = window.characterVideo;
      if (originalVideo) {
        originalVideo.pause();
        originalVideo.removeAttribute("src");
        originalVideo.load();
      }
      active.value = next;
    }
    try {
      await shared.loadCharacter(charId, projectId, {
        engine: next,
        onPlaybackBlocked: options?.onPlaybackBlocked,
      });
    } catch (error) {
      // Only the newest load rejects, so no other character is waiting for the engine.
      // Same as the SDK: a browser that cannot run it still gets the original.
      console.warn(`[avatar] The ${next} engine could not show this character; using the original.`, error);
      showOriginal();
      return original.loadCharacter(charId, assetsBase, projectId, options);
    }
    // A load that was overtaken resolves too; the newer one decides what is on screen.
    if (load !== latestLoad) return;
    // Between v2 and gnm the canvas changes only now, so the character before stays visible until then.
    active.value = next;
    // window.characterVideo stays the original runtime's own element; see activeAvatarVideo.
    setEngineVideo(shared.video());
  }

  return {
    ...original,
    activeEngine: computed(() => active.value),
    isReady: computed(() => (onShared() ? shared.isReady.value : original.isReady.value)),
    isLoading: computed(() => (onShared() ? shared.isLoading.value : original.isLoading.value)),
    error: computed(() => (onShared() ? shared.error.value : original.error.value)),
    currentCharId: computed(() => (onShared() ? shared.currentCharId.value : original.currentCharId.value)),
    currentProjectId: computed(() => (
      onShared() ? shared.currentProjectId.value : original.currentProjectId.value
    )),
    loadCharacter,
    pushAudio: (pcm: Int16Array) => {
      if (!onShared()) original.pushAudio(pcm);
    },
    clearAudio: () => (onShared() ? shared.engineAudio.clearAudio() : original.clearAudio()),
    /** The shared engine's audio owner, or null while the original runtime is active. */
    engineAudio: (): EngineAudio | null => (onShared() ? shared.engineAudio : null),
    // The original runtime's draw counter stops while it is hidden; that is not a stall.
    vendorDrawCount: () => (onShared() ? null : original.vendorDrawCount()),
  };
}
