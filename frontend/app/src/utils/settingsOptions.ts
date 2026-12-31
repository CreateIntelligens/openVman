import { ASR_ENGINE_LABELS } from "@shared/speech";
import type { AvatarBackgroundId } from "../types/avatarBackground";

export interface SelectOption {
  value: string;
  label: string;
  in_project_scope?: boolean;
  disabled?: boolean;
}

export const OFFLINE_OPTION_SUFFIX = "（離線）";
export const OFFLINE_ENGINE_NOTICE = "這個引擎目前離線，暫時改用備援。";

export interface CharacterItem {
  id: string;
  name: string;
  in_project_scope?: boolean;
}

export interface BackgroundItem {
  background_id: string;
  label: string;
  url: string;
  in_project_scope?: boolean;
}

export const LEGACY_2D_CHARACTER_PREFIX = "matesx:";

export function toOpenVmanCharacterValue(charId: string): string {
  return `${LEGACY_2D_CHARACTER_PREFIX}${charId}`;
}

export function parseOpenVmanCharacterValue(value: string): string {
  return value.startsWith(LEGACY_2D_CHARACTER_PREFIX)
    ? value.slice(LEGACY_2D_CHARACTER_PREFIX.length)
    : value;
}

/** 專案範圍內（黑字）排前面、範圍外（紅字）往後；同組內維持原本順序。 */
export function scopeFirst<T extends { in_project_scope?: boolean }>(items: T[]): T[] {
  return [
    ...items.filter((item) => item.in_project_scope !== false),
    ...items.filter((item) => item.in_project_scope === false),
  ];
}

// 只有編號、沒取名字的人物（000～007 這類範例人物）。
const UNNAMED_CHARACTER = /^\d+$/;

export function buildCharacterOptions(characters: CharacterItem[]): SelectOption[] {
  const named = characters.filter((c) => !UNNAMED_CHARACTER.test(c.name.trim()));
  const unnamed = characters.filter((c) => UNNAMED_CHARACTER.test(c.name.trim()));
  const toOption = (c: CharacterItem): SelectOption => ({
    value: toOpenVmanCharacterValue(c.id),
    label: c.name,
    in_project_scope: c.in_project_scope,
  });
  // 有名字的人物在前（範圍內優先），編號範例人物一律放最後，不搶版面。
  return [
    ...scopeFirst(named).map(toOption),
    ...scopeFirst(unnamed).map(toOption),
  ];
}

export function buildTtsProviderOptions(
  ttsProviders: Array<{
    id: string;
    name: string;
    available?: boolean;
    in_project_scope?: boolean;
  }>,
): SelectOption[] {
  return scopeFirst(ttsProviders.map((p) => {
    const offline = p.available === false;
    return {
      value: p.id,
      label: offline ? `${p.name}${OFFLINE_OPTION_SUFFIX}` : p.name,
      in_project_scope: p.in_project_scope,
      ...(offline ? { disabled: true } : {}),
    };
  }));
}

export function buildAsrProviderOptions(
  asrEngines: Array<{
    id: string;
    label: string;
    in_project_scope?: boolean;
    offline?: boolean;
  }>,
  currentProvider?: string,
  offlineIds: ReadonlyArray<string> = [],
): SelectOption[] {
  const offlineSet = new Set(offlineIds);
  const options = scopeFirst(asrEngines.map((e) => {
    const offline = e.offline === true || offlineSet.has(e.id);
    return {
      value: e.id,
      label: offline ? `${e.label}${OFFLINE_OPTION_SUFFIX}` : e.label,
      in_project_scope: e.in_project_scope,
      ...(offline ? { disabled: true } : {}),
    };
  }));
  if (!currentProvider || options.some((o) => o.value === currentProvider)) {
    return options;
  }
  const currentOffline = offlineSet.has(currentProvider);
  const baseLabel = ASR_ENGINE_LABELS[currentProvider] ?? currentProvider;
  return [
    {
      value: currentProvider,
      label: currentOffline ? `${baseLabel}${OFFLINE_OPTION_SUFFIX}` : baseLabel,
      ...(currentOffline ? { disabled: true } : {}),
    },
    ...options,
  ];
}

export function isSelectedOptionOffline(
  options: ReadonlyArray<Pick<SelectOption, "value" | "disabled">>,
  value: string,
): boolean {
  return Boolean(value && options.some((o) => o.value === value && o.disabled === true));
}

export function buildTtsVoiceOptions(
  activeProvider?: {
    voices: string[];
    voice_items?: Array<{ id: string; label?: string; in_project_scope?: boolean }>;
    in_project_scope?: boolean;
    default_voice?: string;
  },
): SelectOption[] {
  if (!activeProvider) return [];
  const voiceItemMap = new Map<string, boolean>();
  if (activeProvider.voice_items) {
    for (const item of activeProvider.voice_items) {
      if (item.in_project_scope !== undefined) {
        voiceItemMap.set(item.id, item.in_project_scope);
      }
    }
  }
  const labels = new Map(
    (activeProvider.voice_items ?? []).map((item) => [item.id, item.label]),
  );
  // 引擎的預設聲音排第一：選單有二、三十個時，不必在中間找。
  const isDefault = (voice: string) => voice === activeProvider.default_voice;
  const voices = [
    ...activeProvider.voices.filter(isDefault),
    ...activeProvider.voices.filter((voice) => !isDefault(voice)),
  ];
  return scopeFirst(voices.map((v) => ({
    value: v,
    label: labels.get(v) || v,
    in_project_scope: voiceItemMap.has(v) ? voiceItemMap.get(v) : activeProvider.in_project_scope,
  })));
}

export interface BackgroundOption {
  id: AvatarBackgroundId;
  label: string;
  url: string;
  swatchUrl?: string;
  in_project_scope?: boolean;
}

export function buildBackgroundOptions(
  builtIn: ReadonlyArray<{ id: AvatarBackgroundId; label: string; url: string }>,
  uploaded: BackgroundItem[],
): BackgroundOption[] {
  return [
    ...builtIn,
    ...scopeFirst(uploaded).map((bg) => ({
      id: `uploaded:${bg.background_id}` as AvatarBackgroundId,
      label: bg.label,
      url: bg.url,
      swatchUrl: bg.url,
      in_project_scope: bg.in_project_scope,
    })),
  ];
}
