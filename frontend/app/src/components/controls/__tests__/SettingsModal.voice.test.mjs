import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const modal = readFileSync(
  resolve(dirname(fileURLToPath(import.meta.url)), "../SettingsModal.vue"), "utf8",
);

// 2026-12-31 使用者回報：換引擎在最底下收合的「進階設定」，聲音卻在上面，選起來很不順。
test("the voice engine sits right before the voice it decides, outside the advanced section", () => {
  const engine = modal.indexOf('aria-label="語音引擎"');
  const voice = modal.indexOf('aria-label="聲音"');
  const advanced = modal.indexOf('class="settings-advanced"');
  assert.ok(engine > 0 && engine < voice && voice < advanced);
  assert.equal(modal.split('aria-label="語音引擎"').length, 2);
});

test("an account with a single engine only sees the voice", () => {
  assert.match(modal, /showEnginePicker = computed\(\(\) => props\.ttsProviders\.length > 1\)/);
  assert.match(modal, /v-if="showEnginePicker" class="field-card"/);
});
