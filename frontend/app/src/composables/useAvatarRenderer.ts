/**
 * Chooses the mouth engine per character. Every character uses the original
 * runtime unless an admin switched it to the v2 engine and it has
 * the engine's render data; motion-profile characters always stay original.
 *
 * The returned object has the original runtime's shape, so stage and
 * conversation code does not change. While every character is original, each
 * call goes straight to the original runtime and the v2 engine is
 * never loaded.
 */
import { computed, ref } from "vue";

import { setEngineVideo } from "./activeAvatarVideo";
import { hasAvatarMotionProfile } from "./avatarMotionProfile";
import { useAvatarEngineRuntime, type EngineAudio } from "./useAvatarEngineRuntime";
import type { useOpenVmanAvatarRuntime } from "./useOpenVmanAvatarRuntime";

export type MouthEngine = "original" | "v2";

type OriginalRuntime = ReturnType<typeof useOpenVmanAvatarRuntime>;
type LoadOptions = Parameters<OriginalRuntime["loadCharacter"]>[3];

export function useAvatarRenderer(
  original: OriginalRuntime,
  engineFor: (charId: string) => MouthEngine = () => "original",
) {
  const v2 = useAvatarEngineRuntime();
  const active = ref<MouthEngine>("original");
  const isV2 = () => active.value === "v2";
  function showOriginal(): void {
    if (!isV2()) return;
    v2.suspend();
    setEngineVideo(null);
    active.value = "original";
  }

  function chooseEngine(charId: string, projectId?: string): MouthEngine {
    if (hasAvatarMotionProfile(charId, projectId)) return "original";
    return engineFor(charId) === "v2" ? "v2" : "original";
  }

  async function loadCharacter(
    charId: string,
    assetsBase?: string,
    projectId?: string,
    options?: LoadOptions,
  ): Promise<void> {
    const next = chooseEngine(charId, projectId ?? undefined);
    if (next === "original") {
      showOriginal();
      return original.loadCharacter(charId, assetsBase, projectId, options);
    }
    if (!isV2()) {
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
      active.value = "v2";
    }
    try {
      await v2.loadCharacter(charId, projectId, {
        onPlaybackBlocked: options?.onPlaybackBlocked,
      });
    } catch (error) {
      // Only the newest load rejects, so no other character is waiting for the engine.
      // Same as the SDK: a browser that cannot run it still gets the original.
      console.warn("[avatar] The v2 engine could not show this character; using the original.", error);
      showOriginal();
      return original.loadCharacter(charId, assetsBase, projectId, options);
    }
    const video = v2.video();
    // window.characterVideo stays the original runtime's own element; see activeAvatarVideo.
    if (isV2()) setEngineVideo(video);
  }

  return {
    ...original,
    activeEngine: computed(() => active.value),
    isReady: computed(() => (isV2() ? v2.isReady.value : original.isReady.value)),
    isLoading: computed(() => (isV2() ? v2.isLoading.value : original.isLoading.value)),
    error: computed(() => (isV2() ? v2.error.value : original.error.value)),
    currentCharId: computed(() => (isV2() ? v2.currentCharId.value : original.currentCharId.value)),
    currentProjectId: computed(() => (
      isV2() ? v2.currentProjectId.value : original.currentProjectId.value
    )),
    loadCharacter,
    pushAudio: (pcm: Int16Array) => {
      if (!isV2()) original.pushAudio(pcm);
    },
    clearAudio: () => (isV2() ? v2.engineAudio.clearAudio() : original.clearAudio()),
    /** The v2 engine's audio owner, or null while the original runtime is active. */
    engineAudio: (): EngineAudio | null => (isV2() ? v2.engineAudio : null),
    // The original runtime's draw counter stops while it is hidden; that is not a stall.
    vendorDrawCount: () => (isV2() ? null : original.vendorDrawCount()),
  };
}
