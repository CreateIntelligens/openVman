import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const source = await readFile(new URL("../dist/openvman-avatar-sdk.js", import.meta.url), "utf8");
const origin = "https://avatar.example";
const setting = { mouth_engine: "v2", has_render_data: true };
const options = { characterId: "demo", embedKey: "test-key", engines: ["v2"] };

function page({ lookup = () => Response.json({ engines: { demo: setting } }), missing, storage, startError, loadError, serve } = {}) {
  const requests = [];
  const calls = [];
  const canvases = [];
  const original = {
    pause() { calls.push("pause"); },
    removeAttribute(name) { calls.push("clear " + name); },
    load() { calls.push("load"); },
    remove() {},
  };
  const window = {
    characterVideo: original,
    setTimeout: (fn, ms) => setTimeout(fn, ms === 2000 ? 10 : ms),
    clearTimeout, setInterval() {}, clearInterval() {},
  };
  const elements = new Map();
  const document = Object.assign(new EventTarget(), {
    currentScript: { src: origin + "/static/sdk/openvman-avatar-sdk.js" },
    head: { append() {} }, body: { append() {} },
    createElement: () => ({
      style: { setProperty() {} }, dataset: {}, children: [],
      remove() { for (const child of this.children) elements.delete(child.id); },
      append(...children) {
        this.children.push(...children);
        for (const child of children) elements.set(child.id, child);
      },
    }),
    getElementById: (id) => elements.get(id),
  });
  const engine = {
    video: new EventTarget(), subscribe() {},
    gnm: false,
    get visibleVideo() { return this.gnm ? null : this.video; },
    async loadGnmCharacter(base, assets) {
      if (loadError) throw loadError;
      this.gnm = true;
      calls.push(["gnm", base, ...assets.payload]);
    },
    async loadCharacter(base, assets) { if (loadError) throw loadError; calls.push([base, ...assets.payload, assets.videoUrl.startsWith("blob:")]); },
    async prepare() {},
    speaking: false, bufferedSeconds: 0,
    audioContext: {
      state: "running",
      decodeAudioData: async () => ({
        numberOfChannels: 1, length: 2, sampleRate: 16000,
        getChannelData: () => Float32Array.of(1, -1),
      }),
    },
    async appendPcm(chunk) { calls.push([...chunk]); },
    async finishAudio() { calls.push("finish"); },
    stop() { calls.push("stop"); },
    dispose() { calls.push("dispose"); },
  };
  // Redirect only the external import. Run the built IIFE with no SDK AudioContext available.
  vm.runInNewContext(source.replace(/\bimport\s*\(/g, "importModule("), {
    console: { warn() {} }, window, document, URL, URLSearchParams, Blob, Response, AbortController, performance, caches: storage,
    async importModule(url) {
      assert.equal(url, origin + "/static/sdk/engine/core/index.mjs");
      return { AvatarEngine: { create(config) {
        assert.equal(config.runtimeBaseUrl, origin + "/static/sdk/engine/");
        if (startError) throw startError;
        calls.push(config.audioOutput);
        canvases.push([config.canvas?.id, config.gnmCanvas?.id]);
        return engine;
      } } };
    },
    async fetch(url, init) {
      requests.push({ url, init });
      if (url.includes("/personas/greeting?")) return Response.json({ text: "Hello" });
      if (url.endsWith("/tts/stream")) return new Response(Uint8Array.of(1, 0, 2, 0));
      if (url.endsWith("/mouth-engines")) return lookup(init.signal);
      if (serve && url.includes("cdn.example")) return serve(url, init);
      if (serve && url.includes("/static/characters/")) return serve(url, init);
      if (url.includes("/runtime/") || url.endsWith("combined_data.json.gz")
        || (missing && url.endsWith("render_data.json.gz"))) return new Response(null, { status: 404 });
      return new Response(Uint8Array.of(31, 139), { headers: { "last-modified": "today" } });
    },
  });
  return { sdk: window.OpenVmanAvatar, requests, calls, canvases, original, window, engine };
}

test("v2 owns the video, decoded audio and PCM, and never fetches legacy assets", async () => {
  const { sdk, requests, calls, original, window } = page();
  const avatar = await sdk.init(options);
  assert.equal(window.characterVideo, original);
  assert.deepEqual(requests.map(r => r.url), [
    origin + "/api/v1/public/avatar/mouth-engines",
    origin + "/static/characters/demo/render_data.json.gz",
    origin + "/static/characters/demo/01.webm",
  ]);
  // Only the settings lookup carries the key; a public character's files never use it up.
  assert.deepEqual(requests.map(r => r.init.headers?.["X-Embed-Key"]), [options.embedKey, undefined, undefined]);
  assert.deepEqual(calls, ["speaker", "pause", "clear src", "load",
    [origin + "/static/characters/demo", 31, 139, true]]);
  await avatar.playAudio(new Blob(["wav"]));
  assert.deepEqual(calls.slice(-3), ["stop", [32767, -32768], "finish"]);
  await avatar.pushPcm(Int16Array.of(5));
  await avatar.pushPcm(Int16Array.of(6));
  await new Promise(resolve => setTimeout(resolve, 350));
  assert.deepEqual(calls.slice(-3), [[5], [6], "finish"]);
  await avatar.pushPcm(Int16Array.of(7));
  avatar.interrupt();
  assert.equal(calls.at(-1), "stop");
  avatar.destroy();
  assert.equal(calls.at(-1), "dispose");
});

const cacheStorage = () => {
  const files = new Map();
  return { files, open: async () => ({
    match: async key => files.get(key)?.clone(),
    put: async (key, value) => files.set(key, value),
    delete: async key => files.delete(key),
    keys: async () => [],
  }) };
};
const settle = () => new Promise(resolve => setTimeout(resolve, 20));
const needsKey = (_url, init) => init.headers?.["X-Embed-Key"]
  ? new Response(Uint8Array.of(31, 139), { headers: { "last-modified": "today" } })
  : new Response(null, { status: 404 });

test("v2 caches both files of a project character and revalidates with the key", async () => {
  const storage = cacheStorage();
  const first = await page({ storage, serve: needsKey }).sdk.init(options);
  assert.equal(first.assetsFromCache, false);
  await settle();
  first.destroy();
  assert.ok([...storage.files.keys()].some(key => key.includes("/01.webm?openvman-cache=v2%3Akey%3A")));
  const again = page({ storage, serve: needsKey });
  const second = await again.sdk.init(options);
  assert.equal(second.assetsFromCache, true);
  const keyed = again.requests.slice(1).filter(r => r.init.headers);
  assert.equal(keyed.length, 2);
  assert.ok(keyed.every(r => r.init.cache === "no-cache" && r.init.headers["X-Embed-Key"] === options.embedKey));
  second.destroy();
});

for (const [who, serve] of [["public", undefined], ["project", needsKey]]) {
  test(`a stored v2 copy of a ${who} character still shows while the server is down`, async () => {
    const storage = cacheStorage();
    const first = await page({ storage, serve }).sdk.init(options);
    await settle();
    first.destroy();
    const down = () => new Response(null, { status: 503 });
    const offline = page({ storage, lookup: down, serve: down });
    const second = await offline.sdk.init(options);
    assert.equal(second.assetsFromCache, true);
    assert.ok(!offline.requests.some(r => r.url.includes("/runtime/")));
    second.destroy();
  });
}

test("a clear answer of original wins over a stored v2 copy", async () => {
  const storage = cacheStorage();
  const first = await page({ storage }).sdk.init(options);
  await settle();
  first.destroy();
  const { sdk, requests, calls } = page({ storage, lookup: () => Response.json({ engines: {} }) });
  await assert.rejects(sdk.init(options), { code: "RESOURCE_LOAD_FAILED" });
  assert.ok(requests.some(r => r.url.endsWith("combined_data.json.gz")));
  assert.deepEqual(calls, []);
});

test("a host that blocks the engine does not download the v2 files on every visit", async () => {
  const storage = cacheStorage();
  const startError = new Error("Refused to create a worker");
  await assert.rejects(page({ storage, startError }).sdk.init(options));
  await settle();
  assert.ok([...storage.files.keys()].some(key => key.includes("/render_data.json.gz?openvman-cache=v2")));
});

test("a character the engine cannot show falls back to the original on a fresh canvas", async () => {
  const { sdk, requests, calls } = page({ loadError: new Error("DecompressionStream is not defined") });
  // The fake page has no original runtime, so init still ends in its download error.
  await assert.rejects(sdk.init(options), { code: "RESOURCE_LOAD_FAILED" });
  assert.equal(calls.at(-1), "dispose");
  assert.ok(requests.some(r => r.url.endsWith("/static/sdk/runtime/OpenVmanAvatarRuntime.js")));
  // The runtime never started, so the page may try again.
  await assert.rejects(sdk.init(options), { code: "RESOURCE_LOAD_FAILED" });
});

test("custom asset origins never receive the key", async () => {
  const { sdk, requests, calls } = page();
  const avatar = await sdk.init({ ...options, assetsBaseUrl: "https://cdn.example/" });
  assert.equal(calls[0], "speaker");
  assert.ok(requests.slice(1).every(r => !r.init.headers));
  avatar.destroy();
});

for (const [reason, config] of Object.entries({
  original: { lookup: () => Response.json({ engines: { demo: { ...setting, mouth_engine: "original" } } }) },
  absent: { lookup: () => Response.json({ engines: {} }) },
  denied: { lookup: () => new Response(null, { status: 403 }) },
  invalid: { lookup: () => new Response("invalid") },
  timeout: { lookup: signal => new Promise((_, reject) => signal.addEventListener("abort", reject)) },
  noSidecar: { lookup: () => Response.json({ engines: { demo: { ...setting, has_render_data: false } } }) },
  removedSidecar: { missing: true },
  silent: { init: { audioOutput: "silent" } },
  noSimd: { startError: new Error("Init error: This browser does not support WebAssembly SIMD"), sidecar: true },
  engineBlocked: { startError: new Error("Refused to create a worker"), sidecar: true },
})) {
  test("legacy fallback: " + reason, async () => {
    const { sdk, requests, calls } = page(config);
    // Deliberately stop at the legacy downloads. Its startup has separate tests.
    await assert.rejects(sdk.init({ ...options, ...config.init }), { code: "RESOURCE_LOAD_FAILED" });
    assert.ok(requests.some(r => r.url.endsWith("/static/sdk/runtime/OpenVmanAvatarRuntime.js")));
    assert.ok(requests.some(r => r.url.endsWith("/static/characters/demo/combined_data.json.gz")));
    assert.equal(requests.some(r => r.url.endsWith("render_data.json.gz")), !!(config.missing || config.sidecar));
    assert.deepEqual(calls, []);
  });
}

// The character is set to the new engine throughout: only the site decides whether it is used.
for (const [site, engines] of [["says nothing", undefined], ["lists none", []], ["lists only an engine this SDK does not know", ["later"]]]) {
  test(`a site that ${site} keeps the original engine and never asks for the setting`, async () => {
    for (const mouth_engine of ["v2", "gnm"]) {
      const { sdk, requests, calls } = page({ lookup: () => Response.json({ engines: { demo: { ...setting, mouth_engine, has_gnm_data: true } } }) });
      const { engines: _, ...plain } = options;
      // Deliberately stop at the legacy downloads. Its startup has separate tests.
      await assert.rejects(sdk.init(engines ? { ...plain, engines } : plain), { code: "RESOURCE_LOAD_FAILED" });
      assert.ok(requests.some(r => r.url.endsWith("/static/characters/demo/combined_data.json.gz")));
      assert.ok(!requests.some(r => /mouth-engines|render_data|sdk\/engine/.test(r.url)));
      assert.deepEqual(calls, []);
    }
  });
}

test("a site that turned v2 off does not fall back to its stored v2 copy", async () => {
  const storage = cacheStorage();
  const first = await page({ storage }).sdk.init(options);
  await settle();
  first.destroy();
  const down = () => new Response(null, { status: 503 });
  const { sdk, calls } = page({ storage, lookup: down, serve: down });
  await assert.rejects(sdk.init({ ...options, engines: undefined }), { code: "RESOURCE_LOAD_FAILED" });
  assert.deepEqual(calls, []);
});

test("an engine the site did not ask for is not used, whatever the character is set to", async () => {
  const { sdk, calls } = page({ lookup: () => Response.json({ engines: { demo: { ...setting, mouth_engine: "gnm" } } }) });
  await assert.rejects(sdk.init(options), { code: "RESOURCE_LOAD_FAILED" });
  assert.deepEqual(calls, []);
});

const gnmSetting = { mouth_engine: "gnm", has_render_data: true, has_gnm_data: true };
const gnmLookup = () => Response.json({ engines: { demo: gnmSetting } });
const both = { ...options, engines: ["gnm", "v2"] };

test("gnm draws on the page's canvas from one file and has no video to wait for", async () => {
  const { sdk, requests, calls, canvases } = page({ lookup: gnmLookup });
  const avatar = await sdk.init({ ...options, engines: ["gnm"] });
  assert.deepEqual(requests.map(r => r.url), [
    origin + "/api/v1/public/avatar/mouth-engines",
    origin + "/static/characters/demo/gnm_face.vman.gz",
  ]);
  assert.deepEqual(calls, ["speaker", "pause", "clear src", "load", ["gnm", origin + "/static/characters/demo", 31, 139]]);
  // The canvas on the page becomes WebGL, so the engine's 2D canvas must be another one.
  assert.deepEqual(canvases, [[undefined, "canvas_video"]]);
  assert.equal(avatar.videoAwaitingGesture, false);
  await avatar.pushPcm(Int16Array.of(5));
  assert.deepEqual(calls.at(-1), [5]);
  avatar.destroy();
  assert.equal(calls.at(-1), "dispose");
});

test("v2 still draws on the page's canvas", async () => {
  const { sdk, canvases } = page();
  (await sdk.init(both)).destroy();
  assert.deepEqual(canvases, [["canvas_video", undefined]]);
});

for (const [why, engines, config] of [
  ["the site only turned v2 on", ["v2"], { lookup: gnmLookup }],
  ["the site only turned gnm on but the character is v2", ["gnm"], {}],
  ["the photo character's file is missing", ["gnm"], { lookup: () => Response.json({ engines: { demo: { ...gnmSetting, has_gnm_data: false } } }) }],
  ["the browser cannot draw it", ["gnm"], { lookup: gnmLookup, loadError: new Error("WebGL is gone") }],
  ["the output is silent", ["gnm"], { lookup: gnmLookup, silent: true }],
]) {
  test(`the original shows when ${why}`, async () => {
    const { sdk, requests, calls } = page(config);
    // Deliberately stop at the legacy downloads. Its startup has separate tests.
    await assert.rejects(sdk.init({ ...options, engines, ...(config.silent && { audioOutput: "silent" }) }), { code: "RESOURCE_LOAD_FAILED" });
    assert.ok(requests.some(r => r.url.endsWith("/static/characters/demo/combined_data.json.gz")));
    assert.ok(!calls.some(call => call[0] === "gnm"));
  });
}

for (const then of [["gnm", "v2"], ["gnm"]]) test(`a stored gnm copy shows while the server is down, and not the v2 used before (${then})`, async () => {
  const storage = cacheStorage(), down = () => new Response(null, { status: 503 });
  // v2 at first, then an administrator chose gnm; the site may have listed only that one at the time.
  for (const [lookup, engines] of [[undefined, both.engines], [gnmLookup, then]]) {
    const avatar = await page({ storage, ...(lookup && { lookup }) }).sdk.init({ ...both, engines });
    await settle();
    avatar.destroy();
  }
  const offline = page({ storage, lookup: down, serve: down });
  const avatar = await offline.sdk.init(both);
  assert.equal(avatar.assetsFromCache, true);
  assert.equal(offline.calls.at(-1)[0], "gnm");
  avatar.destroy();
});

test("engines must be a list of names, and belongs to the settings of a running avatar", async () => {
  for (const engines of ["v2", [2], null]) {
    await assert.rejects(page().sdk.init({ ...options, engines }), { code: "INVALID_OPTIONS" });
  }
  const { sdk } = page();
  const avatar = await sdk.init(options);
  assert.equal(await sdk.init({ ...options, engines: ["v2", "v2"] }), avatar);
  await assert.rejects(sdk.init({ ...options, engines: [] }), { code: "INSTANCE_EXISTS" });
  avatar.destroy();
});

test("a streamed greeting resolves only when engine playback finishes", async () => {
  const { sdk, engine, calls } = page();
  const avatar = await sdk.init({ ...options, language: "en" });
  let finish;
  engine.finishAudio = () => new Promise(resolve => { finish = resolve; });
  let done = false;
  const greeting = avatar.greet().then(() => { done = true; });
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls.at(-1), [1, 2]);
  assert.equal(done, false);
  finish();
  await greeting;
  assert.equal(done, true);
  avatar.destroy();
});

test("interrupt during backpressure drops the remaining decoded chunks and EOS", async () => {
  const { sdk, engine, calls } = page();
  const avatar = await sdk.init(options);
  engine.audioContext.decodeAudioData = async () => ({
    numberOfChannels: 1, length: 8000, sampleRate: 16000,
    getChannelData: () => new Float32Array(8000),
  });
  let release;
  engine.appendPcm = chunk => new Promise(resolve => {
    calls.push(chunk.length);
    release = resolve;
  });
  const playing = avatar.playAudio(new ArrayBuffer(1));
  await new Promise(resolve => setImmediate(resolve));
  avatar.interrupt();
  release();
  await playing;
  assert.deepEqual(calls.slice(-2), [4096, "stop"]);
  avatar.destroy();
});

test("a pause between chunks does not end speech that is still buffered", async () => {
  const { sdk, engine, calls } = page();
  const avatar = await sdk.init(options);
  await avatar.pushPcm(Int16Array.of(1));
  Object.assign(engine, { speaking: true, bufferedSeconds: 2 });
  await new Promise(resolve => setTimeout(resolve, 450));
  assert.equal(calls.at(-1)[0], 1);
  await avatar.pushPcm(Int16Array.of(2));
  assert.deepEqual(calls.slice(-2), [[1], [2]]);
  engine.bufferedSeconds = 0.2;
  await new Promise(resolve => setTimeout(resolve, 400));
  assert.equal(calls.at(-1), "finish");
  avatar.destroy();
});

test("a failed chunk is closed off so the next speech can start", async () => {
  const { sdk, engine, calls } = page();
  const avatar = await sdk.init(options);
  engine.appendPcm = async () => { throw new Error("worker failed"); };
  await assert.rejects(avatar.pushPcm(Int16Array.of(1)), { code: "AUDIO_PLAYBACK_FAILED" });
  await new Promise(resolve => setTimeout(resolve, 350));
  assert.equal(calls.at(-1), "finish");
  avatar.destroy();
});

test("blocked audio keeps the public AUTOPLAY_BLOCKED code", async () => {
  const { sdk, engine } = page();
  const avatar = await sdk.init(options);
  engine.audioContext.state = "suspended";
  engine.prepare = async () => { throw new Error("needs a tap"); };
  const codes = [];
  avatar.on("error", event => codes.push(event.code));
  await assert.rejects(avatar.pushPcm(Int16Array.of(1)), { code: "AUTOPLAY_BLOCKED" });
  await assert.rejects(avatar.playAudio(new ArrayBuffer(2)), { code: "AUTOPLAY_BLOCKED" });
  assert.deepEqual(codes, ["AUTOPLAY_BLOCKED", "AUTOPLAY_BLOCKED"]);
  avatar.destroy();
});

const originalOnly = () => Response.json({ engines: {} });
const file = () => new Response(Uint8Array.of(31, 139), { headers: { "last-modified": "today" } });
const characterRequests = (requests) => requests
  .filter(r => r.url.includes("/static/characters/"))
  .map(r => [r.url.split("/").at(-1), r.init.headers?.["X-Embed-Key"]]);
// 測試環境跑不了原版 runtime（一律 404，init 會失敗）；這裡只看人物素材是怎麼要的。
const load = async (sdk, extra = {}) => {
  await assert.rejects(sdk.init({ ...options, ...extra }));
  await new Promise(resolve => setTimeout(resolve, 50));
};

test("the original engine presents the key only after a character file was refused", async () => {
  const serve = (_url, init) => !init.headers?.["X-Embed-Key"]
    ? new Response(null, { status: 404 }) : file();
  const { sdk, requests } = page({ lookup: originalOnly, serve });
  await load(sdk);
  assert.deepEqual(characterRequests(requests), [
    ["combined_data.json.gz", undefined],
    ["combined_data.json.gz", "test-key"],
    ["01.webm", "test-key"],
  ]);
  assert.ok(requests.filter(r => r.url.includes("/runtime/")).every(r => !r.init.headers));
});

test("public characters are still loaded without the key", async () => {
  const { sdk, requests } = page({ lookup: originalOnly, serve: file });
  await load(sdk);
  assert.deepEqual(characterRequests(requests), [
    ["combined_data.json.gz", undefined], ["01.webm", undefined],
  ]);
});

test("a refused file on a custom asset origin never triggers a retry with the key", async () => {
  const serve = () => new Response(null, { status: 403 });
  const { sdk, requests } = page({ lookup: originalOnly, serve });
  await load(sdk, { assetsBaseUrl: "https://cdn.example/" });
  const asked = requests.filter(r => r.url.includes("cdn.example"));
  assert.equal(asked.length, 1);
  assert.ok(!asked[0].init.headers);
});

for (const [route, config, init] of [
  ["silent output", {}, { audioOutput: "silent" }],
  ["an engine that cannot start", { startError: new Error("Refused to create a worker") }, {}],
]) {
  test(`${route}: the original engine still reaches a project character with the key`, async () => {
    const serve = (_url, request) => !request.headers?.["X-Embed-Key"]
      ? new Response(null, { status: 404 }) : file();
    const { sdk, requests } = page({ ...config, serve });
    await load(sdk, init);
    assert.ok(characterRequests(requests).some(
      ([name, key]) => name === "combined_data.json.gz" && key === "test-key",
    ));
  });
}

test("a video iOS will not load before a tap is kept and handed to the original engine", async () => {
  const storage = cacheStorage();
  const loadError = Object.assign(new Error("needs a tap"), { name: "VideoNeedsGestureError" });
  const { sdk, requests } = page({ storage, loadError });
  await assert.rejects(sdk.init(options));
  await settle();
  assert.ok([...storage.files.keys()].some(key => key.includes("/01.webm?openvman-cache=v2")));
  assert.ok(requests.some(r => r.url.endsWith("combined_data.json.gz")));
});

test("v2 reports audio the microphone left interrupted instead of waiting forever", async () => {
  const { sdk, engine } = page();
  const avatar = await sdk.init(options);
  engine.audioContext.state = "interrupted";
  engine.prepare = () => new Promise(() => {});
  await assert.rejects(avatar.pushPcm(Int16Array.of(1)), ({ code }) => code === "AUTOPLAY_BLOCKED");
  engine.prepare = async () => { engine.audioContext.state = "running"; };
  await avatar.pushPcm(Int16Array.of(1));
});
