import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";

const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const modal = read("../SettingsModal.vue");

test("the mouth engine is offered right after the character, only to accounts that may choose", () => {
  const character = modal.indexOf('aria-label="人物"');
  const engine = modal.indexOf('aria-label="嘴型"');
  const voice = modal.indexOf('aria-label="語音引擎"');
  assert.ok(character > 0 && character < engine && engine < voice);
  assert.match(modal, /v-if="mouthEngineChoices" class="field-card"/);
});

test("choosing v2 for a character without v2 data says what will be shown", () => {
  const [, body] = modal.match(/const mouthEngineHint = computed\(\(\) =>\s*([\s\S]*?)\n\)\n/);
  const hint = (value, choices) => new Function("draftMouthEngine", "mouthEngineChoices", `return ${body}`)(
    { value }, { value: choices },
  );
  assert.equal(hint("v2", ["original", "v2"]), "");
  assert.match(hint("v2", ["original"]), /沒有 v2 素材/);
  assert.equal(hint("", ["original"]), "");
});

test("v2 is listed only for characters that have it, or while it is the saved choice", () => {
  const [, body] = modal.match(/const mouthEngineOptions = computed\(\(\) => ([\s\S]*?)\)\n(?=\/\/|const)/);
  const values = (value, choices) => new Function("draftMouthEngine", "mouthEngineChoices", `return ${body}`)(
    { value }, { value: choices },
  ).map((option) => option.value);
  assert.deepEqual(values("", ["original", "v2"]), ["", "original", "v2"]);
  assert.deepEqual(values("", ["original"]), ["", "original"]);
  assert.deepEqual(values("v2", ["original"]), ["", "original", "v2"]);
});

test("a character with its own motions is never offered an engine", () => {
  assert.match(
    read("../../../composables/useAvatarBootstrap.ts"),
    /mouth_engine_choices: hasAvatarMotionProfile\(c\.char_id, settings\.projectId\)\s*\? undefined/,
  );
});

test("the engine choice is sent before the character, whose load reads it", () => {
  assert.ok(modal.indexOf("emit('mouthEngineChange'") < modal.indexOf("emit('charChange'"));
});
