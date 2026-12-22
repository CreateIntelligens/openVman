import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const source = await readFile(new URL("../dist/openvman-avatar-sdk.js", import.meta.url), "utf8");
const origin = "https://avatar.example";
const setting = { mouth_engine: "experimental", has_render_data: true };
const options = { characterId: "demo", embedKey: "test-key" };

function page({ lookup = () => Response.json({ engines: { demo: setting } }), missing, storage, startError, serve } = {}) {
  const requests = [];
  const calls = [];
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
      style: { setProperty() {} }, dataset: {}, remove() {},
      append(...children) { for (const child of children) elements.set(child.id, child); },
    }),
    getElementById: (id) => elements.get(id),
  });
  const engine = {
    video: new EventTarget(), subscribe() {},
    loadCharacter(base, assets) { calls.push([base, ...assets.payload, assets.videoUrl.startsWith("blob:")]); },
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
  return { sdk: window.OpenVmanAvatar, requests, calls, original, window, engine };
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
  assert.ok(requests.every(r => r.init.headers["X-Embed-Key"] === options.embedKey));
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

test("v2 caches both files and revalidates with the key", async () => {
  const files = new Map();
  const storage = { open: async () => ({
    match: async key => files.get(key)?.clone(),
    put: async (key, value) => files.set(key, value),
    keys: async () => [],
  }) };
  const first = await page({ storage }).sdk.init(options);
  assert.equal(first.assetsFromCache, false);
  await new Promise(resolve => setImmediate(resolve));
  first.destroy();
  assert.ok([...files.keys()].some(key => key.includes("/01.webm?openvman-cache=v2%3A")));
  const again = page({ storage });
  const second = await again.sdk.init(options);
  assert.equal(second.assetsFromCache, true);
  assert.ok(again.requests.slice(1).every(r =>
    r.init.cache === "no-cache" && r.init.headers["X-Embed-Key"] === options.embedKey));
  second.destroy();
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
