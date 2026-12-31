import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import ts from "typescript";

const __dirname = dirname(fileURLToPath(import.meta.url));
const read = (rel) => readFileSync(resolve(__dirname, rel), "utf8");

function transpile(rel, replacements = []) {
  let source = read(rel);
  for (const [pattern, replacement] of replacements) {
    source = source.replace(pattern, replacement);
  }
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ESNext },
  });
  return import(
    `data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`
  );
}

const optionsMod = await transpile("../settingsOptions.ts", [
  [
    /import\s*\{\s*ASR_ENGINE_LABELS\s*\}\s*from\s*['"]@shared\/speech['"];?/,
    "const ASR_ENGINE_LABELS = { breeze: 'Breeze-ASR-26', r2t2: 'Confucius4-R2T2', 'r2t2-live': 'Confucius4-R2T2 串流' };",
  ],
]);

const selectionMod = await transpile("../../../../shared/speech/tts/selection.ts");

test("buildAsrProviderOptions marks offline engines disabled with （離線） label", () => {
  const options = optionsMod.buildAsrProviderOptions(
    [
      { id: "breeze", label: "Breeze-ASR-26" },
      { id: "r2t2", label: "Confucius4-R2T2" },
    ],
    "r2t2-live",
    ["r2t2", "r2t2-live"],
  );

  assert.deepEqual(options, [
    { value: "r2t2-live", label: "Confucius4-R2T2 串流（離線）", disabled: true },
    { value: "breeze", label: "Breeze-ASR-26", in_project_scope: undefined },
    { value: "r2t2", label: "Confucius4-R2T2（離線）", in_project_scope: undefined, disabled: true },
  ]);
});

test("buildTtsProviderOptions marks available=false providers disabled with （離線） label", () => {
  const options = optionsMod.buildTtsProviderOptions([
    { id: "auto", name: "自動", available: true },
    { id: "voxcpm", name: "VoxCPM", available: false },
    { id: "edge-tts", name: "Edge TTS" },
  ]);

  assert.deepEqual(options, [
    { value: "auto", label: "自動", in_project_scope: undefined },
    { value: "voxcpm", label: "VoxCPM（離線）", in_project_scope: undefined, disabled: true },
    { value: "edge-tts", label: "Edge TTS", in_project_scope: undefined },
  ]);
});

test("selected offline engine shows fallback hint without changing saved preference", () => {
  const ttsOptions = optionsMod.buildTtsProviderOptions([
    { id: "voxcpm", name: "VoxCPM", available: false },
    { id: "edge-tts", name: "Edge TTS", available: true },
  ]);
  const asrOptions = optionsMod.buildAsrProviderOptions(
    [
      { id: "r2t2", label: "Confucius4-R2T2" },
      { id: "breeze", label: "Breeze-ASR-26" },
    ],
    "r2t2",
    ["r2t2"],
  );

  assert.equal(optionsMod.isSelectedOptionOffline(ttsOptions, "voxcpm"), true);
  assert.equal(optionsMod.isSelectedOptionOffline(ttsOptions, "edge-tts"), false);
  assert.equal(optionsMod.isSelectedOptionOffline(asrOptions, "r2t2"), true);
  assert.equal(optionsMod.isSelectedOptionOffline(asrOptions, "breeze"), false);

  // resolveTtsVoiceSelection 保留使用者已存但暫時離線的引擎，不擅自覆寫偏好。
  const resolved = selectionMod.resolveTtsVoiceSelection({
    availableProviders: [
      { id: "voxcpm", name: "VoxCPM", available: false, voices: ["v1"] },
      { id: "edge-tts", name: "Edge TTS", available: true, voices: ["e1"] },
    ],
    savedProvider: "voxcpm",
    savedVoice: "v1",
  });
  assert.equal(resolved.provider, "voxcpm");
  assert.equal(resolved.voice, "v1");
  assert.equal(resolved.changed, false);

  const modalSource = read("../../components/controls/SettingsModal.vue");
  assert.match(modalSource, /v-if="selectedTtsOffline"[\s\S]{0,120}OFFLINE_ENGINE_NOTICE/);
  assert.match(modalSource, /v-if="selectedAsrOffline"[\s\S]{0,120}OFFLINE_ENGINE_NOTICE/);
  assert.equal(optionsMod.OFFLINE_ENGINE_NOTICE, "這個引擎目前離線，暫時改用備援。");
});

test("opening settings refreshes TTS and ASR availability once without polling", () => {
  const settingsSource = read("../../composables/useAvatarSettings.ts");
  assert.match(settingsSource, /if \(open\) \{\s*void bootstrap\.refreshTtsProviders\?\.\(\);\s*void refreshAsrPreferences\?\.\(\);\s*\}/);
  assert.doesNotMatch(settingsSource, /setInterval/);

  const bootstrapSource = read("../../composables/useAvatarBootstrap.ts");
  const refreshBlock = bootstrapSource.slice(
    bootstrapSource.indexOf("async function refreshTtsProviders()"),
    bootstrapSource.indexOf("async function fetchBackgrounds()"),
  );
  // 重新整理可用狀態時不修改 settings.ttsProvider / settings.ttsVoice。
  assert.doesNotMatch(refreshBlock, /settings\.ttsProvider\s*=/);
  assert.doesNotMatch(refreshBlock, /settings\.ttsVoice\s*=/);
});

test("the engine's default voice comes first, but never ahead of the project's own voices", () => {
  const voices = (scope) => optionsMod.buildTtsVoiceOptions({
    voices: ["Achernar", "Charon", "Kore"], default_voice: "Kore",
    voice_items: ["Achernar", "Charon", "Kore"].map((id) => ({ id, in_project_scope: scope(id) })),
  }).map((option) => option.value);

  assert.deepEqual(voices(() => true), ["Kore", "Achernar", "Charon"]);
  assert.deepEqual(voices((id) => id !== "Kore"), ["Achernar", "Charon", "Kore"]);
});
