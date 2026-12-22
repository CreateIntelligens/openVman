/**
 * Chooses the mouth engine per character. Every character uses the original
 * runtime unless an admin switched it to the experimental engine and it has
 * the engine's render data; motion-profile characters always stay original.
 *
 * The returned object has the original runtime's shape, so stage and
 * conversation code does not change. While every character is original, each
 * call goes straight to the original runtime and the experimental engine is
 * never loaded.
 */
import { computed, ref } from "vue";

import { setEngineVideo } from "./activeAvatarVideo";
import { hasAvatarMotionProfile } from "./avatarMotionProfile";
import { useAvatarEngineRuntime, type EngineAudio } from "./useAvatarEngineRuntime";
import type { useOpenVmanAvatarRuntime } from "./useOpenVmanAvatarRuntime";

export type MouthEngine = "original" | "experimental";

type OriginalRuntime = ReturnType<typeof useOpenVmanAvatarRuntime>;
type LoadOptions = Parameters<OriginalRuntime["loadCharacter"]>[3];

export function useAvatarRenderer(
  original: OriginalRuntime,
  engineFor: (charId: string) => MouthEngine = () => "original",
) {
  const experimental = useAvatarEngineRuntime();
  const active = ref<MouthEngine>("original");
  const isExperimental = () => active.value === "experimental";
  function showOriginal(): void {
    if (!isExperimental()) return;
    experimental.suspend();
    setEngineVideo(null);
    active.value = "original";
  }

  function chooseEngine(charId: string, projectId?: string): MouthEngine {
    if (hasAvatarMotionProfile(charId, projectId)) return "original";
    return engineFor(charId) === "experimental" ? "experimental" : "original";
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
    if (!isExperimental()) {
      original.clearAudio();
      original.resetSpeaking();
      original.disposeMotion();
      // The original runtime's script keeps drawing and running inference for as long as its
      // video has a source, even paused (measured: the experimental engine's saving is lost
      // with it). An element without a source idles that loop; loadCharacter sets it again.
      const originalVideo = window.characterVideo;
      if (originalVideo) {
        originalVideo.pause();
        originalVideo.removeAttribute("src");
        originalVideo.load();
      }
      active.value = "experimental";
    }
    try {
      await experimental.loadCharacter(charId, projectId, {
        onPlaybackBlocked: options?.onPlaybackBlocked,
      });
    } catch (error) {
      // Only the newest load rejects, so no other character is waiting for the engine.
      // Same as the SDK: a browser that cannot run it still gets the original.
      console.warn("[avatar] The experimental engine could not show this character; using the original.", error);
      showOriginal();
      return original.loadCharacter(charId, assetsBase, projectId, options);
    }
    const video = experimental.video();
    // window.characterVideo stays the original runtime's own element; see activeAvatarVideo.
    if (isExperimental()) setEngineVideo(video);
  }

  return {
    ...original,
    activeEngine: computed(() => active.value),
    isReady: computed(() => (isExperimental() ? experimental.isReady.value : original.isReady.value)),
    isLoading: computed(() => (isExperimental() ? experimental.isLoading.value : original.isLoading.value)),
    error: computed(() => (isExperimental() ? experimental.error.value : original.error.value)),
    currentCharId: computed(() => (isExperimental() ? experimental.currentCharId.value : original.currentCharId.value)),
    currentProjectId: computed(() => (
      isExperimental() ? experimental.currentProjectId.value : original.currentProjectId.value
    )),
    loadCharacter,
    pushAudio: (pcm: Int16Array) => {
      if (!isExperimental()) original.pushAudio(pcm);
    },
    clearAudio: () => (isExperimental() ? experimental.engineAudio.clearAudio() : original.clearAudio()),
    /** The experimental engine's audio owner, or null while the original runtime is active. */
    engineAudio: (): EngineAudio | null => (isExperimental() ? experimental.engineAudio : null),
    // The original runtime's draw counter stops while it is hidden; that is not a stall.
    vendorDrawCount: () => (isExperimental() ? null : original.vendorDrawCount()),
  };
}
