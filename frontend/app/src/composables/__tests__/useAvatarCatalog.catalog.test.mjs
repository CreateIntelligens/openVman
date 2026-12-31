import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import ts from "typescript";

const __dirname = dirname(fileURLToPath(import.meta.url));
const source = readFileSync(
  resolve(__dirname, "../useAvatarCatalogCore.ts"),
  "utf8",
);
const compiled = ts.transpileModule(source, {
  compilerOptions: {
    module: ts.ModuleKind.ES2022,
    target: ts.ScriptTarget.ES2022,
  },
}).outputText;

const moduleUrl = `data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`;
const { DEFAULT_AVATAR_CATALOG_ENDPOINT, parseAvatarCatalog, fetchErrorMessage, createLatestRequestGuard } =
  await import(moduleUrl);

test("the catalog defaults to the backend avatar endpoint", () => {
  assert.equal(DEFAULT_AVATAR_CATALOG_ENDPOINT, "/api/v1/avatar");
});

test("parseAvatarCatalog extracts the characters array", () => {
  const chars = parseAvatarCatalog({
    characters: [
      { char_id: "008", label: "008", has_video: true, has_data: true, size_bytes: 1, updated_at: "x" },
      { char_id: "009", label: "009", has_video: true, has_data: true, size_bytes: 2, updated_at: "y" },
    ],
  });
  assert.equal(chars.length, 2);
  assert.deepEqual(chars.map((c) => c.char_id), ["008", "009"]);
});

test("parseAvatarCatalog returns [] when the characters field is missing", () => {
  assert.deepEqual(parseAvatarCatalog({}), []);
  assert.deepEqual(parseAvatarCatalog(null), []);
  assert.deepEqual(parseAvatarCatalog({ characters: "nope" }), []);
});

test("parseAvatarCatalog drops entries without a char_id", () => {
  const chars = parseAvatarCatalog({
    characters: [
      { char_id: "008", label: "008" },
      { label: "missing id" },
      { char_id: "", label: "blank id" },
    ],
  });
  assert.deepEqual(chars.map((c) => c.char_id), ["008"]);
});

test("parseAvatarCatalog fills sensible defaults for partial entries", () => {
  const [c] = parseAvatarCatalog({ characters: [{ char_id: "008" }] });
  assert.equal(c.char_id, "008");
  assert.equal(c.label, "008"); // falls back to char_id
  assert.equal(c.has_video, false);
  assert.equal(c.has_data, false);
  assert.equal(c.size_bytes, 0);
  assert.equal(c.updated_at, "");
});

test("fetchErrorMessage describes an HTTP status failure", () => {
  assert.match(fetchErrorMessage({ status: 500 }), /500/);
});

test("fetchErrorMessage describes a thrown network error", () => {
  assert.match(fetchErrorMessage(new Error("boom")), /boom/);
});

test("only the newest overlapping catalog request may apply its result", () => {
  // 開機時「不帶專案」的請求先發、較晚回來，不可蓋掉帶專案的清單。
  const guard = createLatestRequestGuard();
  const withoutProject = guard.start();
  const withProject = guard.start();
  assert.equal(guard.isLatest(withoutProject), false);
  assert.equal(guard.isLatest(withProject), true);
});

test("applyMouthEngines marks only characters switched to v2 with render data", async () => {
  const { applyMouthEngines } = await import("../useAvatarCatalogCore.ts");
  const list = parseAvatarCatalog({ characters: [{ char_id: "a" }, { char_id: "b" }, { char_id: "c" }] });
  const marked = applyMouthEngines(list, {
    engines: {
      a: { mouth_engine: "v2", has_render_data: true },
      b: { mouth_engine: "v2", has_render_data: false },
      c: { mouth_engine: "original", has_render_data: true },
    },
  });
  assert.deepEqual(marked.map((c) => c.mouth_engine), ["v2", undefined, undefined]);
  assert.deepEqual(applyMouthEngines(list, null).map((c) => c.mouth_engine), [undefined, undefined, undefined]);
});

test("an account's own engine counts only where the backend offers it", async () => {
  const { applyMouthEngines, mouthEngineFor } = await import("../useAvatarCatalogCore.ts");
  const list = parseAvatarCatalog({ characters: [{ char_id: "both" }, { char_id: "old" }, { char_id: "locked" }] });
  const [both, old, locked] = applyMouthEngines(list, {
    engines: {
      both: { mouth_engine: "original", has_render_data: true, choices: ["original", "v2", "gnm"] },
      old: { mouth_engine: "original", has_render_data: false, choices: ["original"] },
      locked: { mouth_engine: "v2", has_render_data: true },
    },
  });
  assert.deepEqual(both.mouth_engine_choices, ["original", "v2"]);
  assert.equal(mouthEngineFor(both, "v2"), "v2");
  assert.equal(mouthEngineFor(both, ""), "original");
  assert.equal(mouthEngineFor(old, "v2"), "original");
  // 沒有權限的帳號：瀏覽器裡留著以前選的值也不算數，照管理員設的。
  assert.equal(mouthEngineFor(locked, "original"), "v2");
  assert.equal(mouthEngineFor(undefined, "v2"), "original");
});

test("the catalog list body alone never switches a character to the v2 engine", () => {
  const list = parseAvatarCatalog({ characters: [{ char_id: "a", mouth_engine: "v2" }] });
  assert.equal(list[0].mouth_engine, undefined);
});

const { withinMs } = await import(moduleUrl);

test("the character list does not wait for engine settings that never arrive", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const waiting = withinMs(new Promise(() => {}), 2000);
  t.mock.timers.tick(2000);
  assert.equal(await waiting, null);
  assert.equal(await withinMs(Promise.reject(new Error("offline")), 2000), null);
  assert.equal(await withinMs(Promise.resolve("settings"), 2000), "settings");
});

test("applyMouthEngines marks gnm only with its own data", async () => {
  const { applyMouthEngines } = await import("../useAvatarCatalogCore.ts");
  const list = parseAvatarCatalog({ characters: ["a", "b", "c"].map((char_id) => ({ char_id })) });
  const marked = applyMouthEngines(list, { engines: {
    a: { mouth_engine: "gnm", has_gnm_data: true, has_render_data: false },
    b: { mouth_engine: "gnm", has_gnm_data: false, has_render_data: true },
    c: { mouth_engine: "later", has_gnm_data: true, has_render_data: true },
  } });
  assert.deepEqual(marked.map((c) => c.mouth_engine), ["gnm", undefined, undefined]);
});
