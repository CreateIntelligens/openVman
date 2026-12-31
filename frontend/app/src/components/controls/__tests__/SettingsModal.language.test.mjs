import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const __dirname = dirname(fileURLToPath(import.meta.url));
const read = (p) => readFileSync(resolve(__dirname, p), "utf8");
const modal = read("../SettingsModal.vue");

// 2026-12-31 使用者回報：「可以使用的語言」和「回答語言」擺在一起，看不出差別。
test("the answer language is a basic setting; what the microphone listens for sits with speech recognition", () => {
  const answered = modal.indexOf(">用哪種語言回答<");
  const advanced = modal.indexOf('class="settings-advanced"');
  const recognition = modal.indexOf(">語音辨識<");
  const listens = modal.indexOf(">麥克風要聽哪些語言<");
  assert.ok(answered > 0 && answered < advanced && advanced < recognition && recognition < listens);
  assert.match(modal, /\{ value: '', label: '跟著提問的語言' \}/);
  assert.doesNotMatch(modal, />可以使用的語言<|>回答語言<|label: '不指定'/);
});

test("the spoken languages wait for 套用 like every other field", () => {
  assert.match(modal, /v-model="draftSpokenLanguages"/);
  assert.match(modal, /if \(isSpokenLanguagesDirty\.value\) \{\s*emit\('languageRoutesChange', draftSpokenLanguages\.value\)/);
  assert.match(read("../../../App.vue"), /@language-routes-change="languageRoutes\.setActive"/);
});

test("a saved language the project does not offer stays visible, and clearing it does not hide the field", () => {
  assert.match(modal, /saved && !projectLanguages\.value\.includes\(saved\) \? \[\.\.\.projectLanguages\.value, saved\]/);
  assert.match(modal, /showAnswerLanguage = computed\(\(\) =>\s*projectLanguages\.value\.length > 1 \|\| Boolean\(props\.lockedLanguage\)/);
});

test("changing only the language still applies and reconnects, and a URL language locks the select", () => {
  assert.match(modal, /if \(draftLockedLanguage\.value !== \(props\.lockedLanguage \?\? ''\)\) \{\s*emit\('lockedLanguageChange'/);
  assert.match(modal, /draftLockedLanguage\.value !== \(props\.lockedLanguage \?\? ''\) \|\|/);
  assert.match(modal, /:disabled="disabled \|\| Boolean\(urlLockedLanguage\)"/);
});

test("lockedLanguage is a persisted preference with its own key", () => {
  const store = read("../../../stores/useSettingsStore.ts");
  assert.match(store, /lockedLanguage: normalizeReplyLanguage\(readPref\(STORAGE_KEYS\.LOCKED_LANGUAGE, ""\)\)/);
  assert.match(store, /lockedLanguage: STORAGE_KEYS\.LOCKED_LANGUAGE/);
  assert.match(read("../../../composables/useAvatarSettings.ts"), /saveSettings\(\{ lockedLanguage: normalizeReplyLanguage\(language\) \}\)/);
});

test("chat requests and the greeting read the language with URL priority", () => {
  const conversation = read("../../../composables/useAvatarConversation.ts");
  assert.match(conversation, /language: \(\) => activeLockedLanguage\(settings\.lockedLanguage\)/);
  assert.match(read("../../../App.vue"), /activeLockedLanguage\(settings\.lockedLanguage\)/);
});

test("the reply bubble shows the QA source link only for http(s) urls, in a new tab", () => {
  const panel = read("../../chat/ChatMessageList.vue");
  assert.match(panel, /v-if="safeHttpUrl\(msg\.url\)"/);
  assert.match(panel, /:href="safeHttpUrl\(msg\.url\) \|\| undefined"\s+target="_blank"\s+rel="noopener noreferrer"\s*>\s*開啟相關連結/);
});
