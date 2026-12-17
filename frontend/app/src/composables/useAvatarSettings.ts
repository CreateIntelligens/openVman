import { watch, type Ref } from "vue";
import { saveSettings, type useSettingsStore } from "../stores/useSettingsStore";
import { normalizeLockedLanguage } from "../types/lockedLanguage";
import type { ReplyMode } from "../types/replyMode";
import type { useAvatarBootstrap } from "./useAvatarBootstrap";
export function useAvatarSettings(
  settings: ReturnType<typeof useSettingsStore>,
  bootstrap: ReturnType<typeof useAvatarBootstrap>,
  showSettings: Ref<boolean>,
  syncStageCharacter?: () => void,
  refreshAsrPreferences?: () => Promise<void>,
) {
  const { fetchPersonas, fetchBackgrounds } = bootstrap;
  // 引擎與聲音是一組，一律成對存：只存一半，另一個分頁存的另一半會跟它拼成
  // 不合法的組合，下次開啟就退回預設。
  function handleTtsChange(engine: string): void {
    if (!engine) return;
    saveSettings({ ttsProvider: engine, ttsVoice: settings.ttsVoice });
  }

  function handleTtsVoiceChange(voice: string): void {
    if (!settings.ttsProvider) return;
    saveSettings({ ttsProvider: settings.ttsProvider, ttsVoice: voice });
  }

  // 回傳 Promise：後台交接要等新專案的人物、背景清單載完才能接著選人物。
  async function handleProjectChange(projectId: string): Promise<void> {
    if (!projectId) return;
    saveSettings({ projectId });
    if (bootstrap.switchProject) {
      // 換專案會依新專案重挑人物，只改設定值的話舞台還是上一個專案的人物。
      await bootstrap.switchProject(projectId);
      syncStageCharacter?.();
    }
  }

  function handlePersonaChange(personaId: string): void {
    if (!personaId) return;
    saveSettings({ personaId });
  }

  function handleVoiceModeChange(mode: 'live' | 'text'): void {
    saveSettings({ voiceMode: mode });
  }

  function handleReplyModeChange(mode: ReplyMode): void {
    saveSettings({ replyMode: mode });
  }
  function handleLockedLanguageChange(language: string): void {
    saveSettings({ lockedLanguage: normalizeLockedLanguage(language) });
  }
  watch(showSettings, (open) => {
    void fetchPersonas(settings.projectId, { syncSelected: true });
    void fetchBackgrounds();
    if (open) {
      void bootstrap.refreshTtsProviders?.();
      void refreshAsrPreferences?.();
    }
  });

  return { handleTtsChange, handleTtsVoiceChange, handleProjectChange, handlePersonaChange, handleVoiceModeChange, handleReplyModeChange, handleLockedLanguageChange };
}
