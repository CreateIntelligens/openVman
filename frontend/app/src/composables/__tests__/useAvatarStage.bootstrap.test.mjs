import assert from "node:assert/strict";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

import { build } from "esbuild";

const __dirname = dirname(fileURLToPath(import.meta.url));

// 舞台只透過這個模組碰 WASM；換成假的才能在 node 裡跑真正的啟動流程。
const fakeModules = {
  name: "fake-runtime",
  setup(builder) {
    builder.onResolve({ filter: /\/useOpenVmanAvatarRuntime$/ }, (args) => ({
      path: args.path, namespace: "fake",
    }));
    builder.onLoad({ filter: /.*/, namespace: "fake" }, () => ({
      contents: "export const useOpenVmanAvatarRuntime = () => globalThis.__fakeWasm;",
      loader: "js",
    }));
  },
};

const { outputFiles } = await build({
  stdin: {
    contents: `export { useAvatarStage } from "../useAvatarStage";
      export { useSettingsStore } from "../../stores/useSettingsStore";
      export { AvatarLoadError } from "../avatarLoadFailure";
      export { createRenderer, reactive, ref } from "vue";`,
    resolveDir: __dirname,
    loader: "ts",
  },
  bundle: true, write: false, platform: "node", format: "esm", logLevel: "error",
  // 舞台的相依鏈會帶到語音模組；VAD 只在瀏覽器動態載入，測試用不到。
  external: ["@ricky0123/vad-web"],
  plugins: [fakeModules],
});
const { useAvatarStage, useSettingsStore, AvatarLoadError, createRenderer, reactive, ref } = await import(
  `data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString("base64")}`
);

const flush = () => new Promise((resolvePromise) => setImmediate(resolvePromise));

function deferred() {
  let resolvePromise;
  const promise = new Promise((resolveInner) => {
    resolvePromise = resolveInner;
  });
  return { promise, resolve: resolvePromise };
}

function createFakeWasm({ initFailures = 0, loadFailures = [] } = {}) {
  let failuresLeft = initFailures;
  const wasm = {
    isReady: ref(false),
    isLoading: ref(false),
    error: ref(null),
    currentCharId: ref(null),
    currentProjectId: ref(""),
    loads: [],
    cacheReloads: [],
    initCalls: 0,
    async initWasm() {
      wasm.initCalls += 1;
      if (failuresLeft > 0) {
        failuresLeft -= 1;
        throw new Error("vendor runtime failed");
      }
      wasm.isReady.value = true;
    },
    async loadCharacter(charId, _assetsBase, projectId = "", options) {
      wasm.loads.push(charId);
      wasm.cacheReloads.push(options.bypassCache);
      const failure = loadFailures.shift();
      if (failure) throw new AvatarLoadError(failure, "load failed", new TypeError("Failed to fetch"));
      wasm.currentCharId.value = charId;
      wasm.currentProjectId.value = projectId;
    },
    clearAudio() {},
    resetSpeaking() {},
    disposeMotion() {},
  };
  return wasm;
}

function createStage(wasm, settings = reactive({
  projectId: "", characterId: "",
  backgroundId: "dark", backgroundUrl: "", backgroundFit: "cover",
})) {
  globalThis.__fakeWasm = wasm;
  const catalogLoads = [];
  const characters = ref([{ id: "0713" }, { id: "1014" }]);
  const bootstrap = {
    avatarCatalog: {
      error: ref(null),
      async load(projectId) {
        catalogLoads.push(projectId);
      },
    },
    characters,
    // 專案確定後挑專案預設 1014；專案還沒回來時只能挑帳號預設 0713。
    pickPreferredCharacterId: (projectId) => (projectId ? "1014" : "0713"),
    preferSaved: (_saved, _isValid, fallback) => fallback,
    accountDefault: (_key, fallback) => fallback,
    addSelectionNotice() {},
    stageBackgroundFitStyle: () => ({}),
    PREFERRED_CHARACTER_ID: "0713",
  };
  const stage = useAvatarStage(settings, bootstrap);
  return { stage, settings, catalogLoads };
}

test("the stage waits for the project before picking and loading a character", async () => {
  // 開場兩件事同時跑：舞台先用不分專案的清單載了帳號預設 0713，專案回來後設定值
  // 改成專案預設，卻沒有人重新載入，舞台與選單對不上。
  const wasm = createFakeWasm();
  const { stage, settings, catalogLoads } = createStage(wasm);
  const project = deferred();

  const booting = stage.bootstrapRenderer(project.promise);
  await flush();
  assert.deepEqual(wasm.loads, [], "專案決定前不能載入人物");

  settings.projectId = "aws-dev";
  project.resolve();
  await booting;

  assert.deepEqual(wasm.loads, ["1014"]);
  assert.deepEqual(catalogLoads, ["aws-dev"]);
  assert.equal(stage.rendererBootstrapState.value, "ready");
});

test("a transient startup failure retries by itself instead of needing a reload", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const wasm = createFakeWasm({ initFailures: 1 });
  const { stage } = createStage(wasm);

  const booting = stage.bootstrapRenderer(Promise.resolve());
  await flush();
  assert.equal(wasm.initCalls, 1);
  assert.equal(stage.rendererBootstrapState.value, "loading");
  assert.equal(stage.fatalError.value, null, "重試期間不顯示錯誤畫面");

  t.mock.timers.tick(2000);
  await booting;

  assert.equal(wasm.initCalls, 2);
  assert.deepEqual(wasm.loads, ["0713"]);
  assert.equal(stage.rendererBootstrapState.value, "ready");
  assert.equal(stage.fatalError.value, null);
});

test("when the engine never starts the page reloads once, then shows the error", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  t.mock.method(globalThis, "fetch", async () => new Response(null, { status: 200 }));
  const storage = new Map();
  let reloads = 0;
  const previousWindow = globalThis.window;
  globalThis.window = {
    location: { reload: () => { reloads += 1; } },
    sessionStorage: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
    },
  };
  t.after(() => {
    globalThis.window = previousWindow;
  });

  async function exhaust(stage) {
    const booting = stage.bootstrapRenderer();
    for (const delay of [2000, 4000, 8000]) {
      await flush();
      t.mock.timers.tick(delay);
    }
    await booting;
  }

  const first = createStage(createFakeWasm({ initFailures: 99 }));
  await exhaust(first.stage);
  assert.equal(reloads, 1);
  assert.equal(first.stage.fatalError.value, null);

  // 重新載入後還是失敗：不能無限重新整理，改顯示錯誤讓使用者按重試。
  const second = createStage(createFakeWasm({ initFailures: 99 }));
  await exhaust(second.stage);
  assert.equal(reloads, 1);
  assert.equal(second.stage.fatalError.value?.code, "AVATAR_RENDERER");
});

test("retry uses the immediately preceding failure to decide whether to reload cached assets", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const storage = new Map();
  const previousWindow = globalThis.window;
  globalThis.window = { sessionStorage: {
    getItem: (key) => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: (key) => storage.delete(key),
  } };
  t.after(() => { globalThis.window = previousWindow; });
  const telemetry = [];
  const baseTime = Date.now() + 60_000;
  let wallTime = baseTime;
  t.mock.method(Date, "now", () => wallTime);
  t.mock.method(globalThis, "fetch", async (path, options) => {
    assert.equal(path, "/api/v1/metrics/client-event");
    assert.equal(options.keepalive, true);
    telemetry.push(JSON.parse(options.body));
    return new Response(null, { status: 204 });
  });
  const wasm = createFakeWasm({ loadFailures: ["character_data", "unknown", "unknown", "character_data"] });
  const { stage, settings } = createStage(wasm);
  settings.projectId = "demo";
  const booting = stage.bootstrapRenderer();
  for (const delay of [2000, 4000, 8000]) {
    await flush();
    wallTime += delay;
    t.mock.timers.tick(delay);
  }
  await booting;
  assert.deepEqual(wasm.cacheReloads, [false, true, false, false]);
  assert.equal(storage.get("openvman.avatar.load_failures"), "4");
  assert.match(stage.fatalError.value.message, /\n也請確認網路連線正常。$/);
  assert.ok(telemetry.some((event) => event.event === "load_failed" && event.failure_type === "character_data"));
  assert.ok(telemetry.some((event) => event.event === "load_retry" && event.attempt === 1));

  wallTime += 10_000;
  await stage.bootstrapRenderer(undefined, true);
  assert.deepEqual(wasm.cacheReloads, [false, true, false, false, true]);
  assert.equal(storage.has("openvman.avatar.load_failures"), false);
  assert.equal(telemetry.at(-1).event, "load_retry");
  assert.equal(telemetry.at(-1).failure_type, "character_data");
  assert.equal(telemetry.at(-1).project_id, "demo");
});

test("switching project loads the character the new project picked", async () => {
  const wasm = createFakeWasm();
  const { stage, settings } = createStage(wasm);
  await stage.bootstrapRenderer(Promise.resolve());
  assert.deepEqual(wasm.loads, ["0713"]);

  stage.syncCharacter();
  assert.deepEqual(wasm.loads, ["0713"], "同一個人物不重複載入");

  settings.characterId = "1014";
  stage.syncCharacter();
  assert.deepEqual(wasm.loads, ["0713", "1014"]);
});

test("changing the character and the mouth engine together loads once, with the new engine saved", async () => {
  const wasm = createFakeWasm();
  const settings = Object.assign(useSettingsStore(), { projectId: "", characterId: "", mouthEngine: "" });
  const { stage } = createStage(wasm, settings);
  await stage.bootstrapRenderer(Promise.resolve());
  const enginesAtLoad = [];
  const load = wasm.loadCharacter;
  wasm.loadCharacter = (...args) => (enginesAtLoad.push(settings.mouthEngine), load(...args));

  // 設定視窗一次套用兩項時送出的順序。
  await Promise.all([stage.handleMouthEngineChange("v2"), stage.handleCharChange("1014")]);
  assert.deepEqual(wasm.loads, ["0713", "1014"]);
  assert.deepEqual(enginesAtLoad, ["v2"]);

  await stage.handleMouthEngineChange("original");
  assert.deepEqual(wasm.loads, ["0713", "1014", "1014"], "只換嘴型時，同一個人物重新載入");
  assert.deepEqual(enginesAtLoad, ["v2", "original"]);
});

test("the same character is reloaded when its project motion scope changes", async () => {
  const wasm = createFakeWasm();
  const { stage, settings } = createStage(wasm);
  settings.projectId = "hospital-a";
  await stage.bootstrapRenderer(Promise.resolve());
  const character = wasm.currentCharId.value;
  settings.projectId = "hospital-b";
  stage.syncCharacter();
  assert.deepEqual(wasm.loads, [character, character]);
  assert.equal(wasm.currentProjectId.value, "hospital-b");
});

function fakePage(t) {
  const storage = new Map();
  const page = { reloads: 0, storage, online: true };
  t.mock.method(globalThis, "fetch", async () => {
    if (!page.online) throw new TypeError("Failed to fetch");
    return new Response(null, { status: 200 });
  });
  const previousWindow = globalThis.window;
  globalThis.window = {
    location: { reload: () => { page.reloads += 1; } },
    sessionStorage: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
  };
  t.after(() => { globalThis.window = previousWindow; });
  return page;
}

test("an engine without WebGL reloads the page at once instead of retrying or stopping", async (t) => {
  // 登入過期後在同一頁重新登入：引擎啟動了卻沒有畫布，之後每次載入都失敗，
  // 畫面停在英文錯誤等人重新整理（2026-12-29）。
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const page = fakePage(t);
  const wasm = createFakeWasm({ loadFailures: ["engine"] });
  await createStage(wasm).stage.bootstrapRenderer();
  assert.equal(wasm.loads.length, 1);
  assert.equal(page.reloads, 1);
});

test("an engine still broken after the reload explains itself and tries again later", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const page = fakePage(t);
  await createStage(createFakeWasm({ loadFailures: ["engine"] })).stage.bootstrapRenderer();
  const { stage } = createStage(createFakeWasm({ loadFailures: ["engine"] }));
  await stage.bootstrapRenderer();
  assert.equal(page.reloads, 1, "不能無限重新整理");
  assert.match(stage.fatalError.value.message, /稍後會自動再試/);
  t.mock.timers.tick(5 * 60 * 1000 - 1);
  assert.equal(page.reloads, 1);
  t.mock.timers.tick(1);
  await flush();
  assert.equal(page.reloads, 2);
});

test("pressing retry on a broken engine reloads the page right away", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const page = fakePage(t);
  await createStage(createFakeWasm({ loadFailures: ["engine"] })).stage.bootstrapRenderer();
  const { stage } = createStage(createFakeWasm({ loadFailures: ["engine"] }));
  await stage.bootstrapRenderer();
  await stage.bootstrapRenderer(undefined, true);
  assert.equal(page.reloads, 2);
  t.mock.timers.tick(5 * 60 * 1000);
  assert.equal(page.reloads, 2, "舊的計時器要取消");
});

test("the error screen clears itself once a later automatic attempt succeeds", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const page = fakePage(t);
  const wasm = createFakeWasm({ loadFailures: ["character_data", "character_data", "character_data", "character_data"] });
  const { stage } = createStage(wasm);
  const booting = stage.bootstrapRenderer();
  for (const delay of [2000, 4000, 8000]) {
    await flush();
    t.mock.timers.tick(delay);
  }
  await booting;
  assert.equal(stage.fatalError.value.code, "AVATAR_RENDERER");
  t.mock.timers.tick(60 * 1000);
  await flush();
  assert.equal(stage.fatalError.value, null);
  assert.equal(stage.rendererBootstrapState.value, "ready");
  assert.equal(page.reloads, 0);
});

test("a stage that already left the page does not start the engine", async () => {
  // 登入過期時舊舞台先卸載，它還在等專案資料的開場流程晚一步才輪到。
  const wasm = createFakeWasm();
  let stage;
  const app = createRenderer({
    createElement: () => ({}), createText: () => ({}), createComment: () => ({}), insert() {}, remove() {},
    patchProp() {}, setText() {}, setElementText() {}, parentNode: () => null, nextSibling: () => null,
  }).createApp({
    setup() {
      stage = createStage(wasm).stage;
      return () => null;
    },
  });
  app.mount({});
  app.unmount();
  await stage.bootstrapRenderer(Promise.resolve());
  assert.equal(wasm.initCalls, 0);
});

test("a stage replaced while the engine starts does not load a character over the new one", async () => {
  const wasm = createFakeWasm();
  const engine = deferred();
  const init = wasm.initWasm;
  wasm.initWasm = async () => { await engine.promise; await init(); };
  const { stage } = createStage(wasm);
  const stale = stage.bootstrapRenderer(Promise.resolve());
  const current = stage.bootstrapRenderer(Promise.resolve());
  engine.resolve();
  await Promise.all([stale, current]);
  assert.deepEqual(wasm.loads, ["0713"]);
});

test("a broken engine waits for the network before it reloads the page", async (t) => {
  // 展示機台斷網時重新載入，頁面會變成瀏覽器的錯誤畫面，網路恢復也不會自己回來。
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const page = fakePage(t);
  page.online = false;
  const { stage } = createStage(createFakeWasm({ loadFailures: ["engine"] }));
  await stage.bootstrapRenderer();
  assert.equal(page.reloads, 0);
  assert.equal(stage.fatalError.value.code, "AVATAR_RENDERER");
  t.mock.timers.tick(5 * 60 * 1000);
  await flush();
  assert.equal(page.reloads, 0, "還是斷線就繼續等");
  page.online = true;
  t.mock.timers.tick(60 * 1000);
  await flush();
  assert.equal(page.reloads, 1);
});

test("an engine script that failed to download is retried on the same page", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const page = fakePage(t);
  page.online = false;
  const wasm = createFakeWasm({ initFailures: 4 });
  const { stage } = createStage(wasm);
  const booting = stage.bootstrapRenderer();
  for (const delay of [2000, 4000, 8000]) {
    await flush();
    t.mock.timers.tick(delay);
  }
  await booting;
  assert.equal(page.reloads, 0);
  page.online = true;
  t.mock.timers.tick(60 * 1000);
  await flush();
  assert.equal(stage.rendererBootstrapState.value, "ready");
  assert.equal(stage.fatalError.value, null);
  assert.equal(page.reloads, 0);
});

test("a server that never answers counts as unreachable instead of blocking recovery", async (t) => {
  const page = fakePage(t);
  t.mock.method(globalThis, "fetch", (_url, { method, signal } = {}) => method === "HEAD"
    ? new Promise((_resolve, reject) => signal.addEventListener("abort", () => reject(signal.reason)))
    : Promise.resolve(new Response(null, { status: 204 })));
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { stage } = createStage(createFakeWasm({ loadFailures: ["engine"] }));
  const booting = stage.bootstrapRenderer();
  await flush();
  assert.equal(stage.fatalError.value, null);
  t.mock.timers.tick(5000);
  await booting;
  assert.equal(stage.fatalError.value.code, "AVATAR_RENDERER");
  assert.equal(page.reloads, 0);
});

test("a browser without AbortSignal.timeout still reloads a broken engine by itself", async (t) => {
  const page = fakePage(t);
  const original = AbortSignal.timeout;
  AbortSignal.timeout = undefined;
  t.after(() => { AbortSignal.timeout = original; });
  await createStage(createFakeWasm({ loadFailures: ["engine"] })).stage.bootstrapRenderer();
  assert.equal(page.reloads, 1);
});
