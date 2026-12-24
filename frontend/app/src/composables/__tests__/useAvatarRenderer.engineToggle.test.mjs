import assert from "node:assert/strict";
import { dirname } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

import { build } from "esbuild";

const __dirname = dirname(fileURLToPath(import.meta.url));

// The v2 engine needs a browser; a fake stands in so the switching logic runs in node.
const fakeModules = {
  name: "fake-engine",
  setup(builder) {
    builder.onResolve({ filter: /\/useAvatarEngineRuntime$/ }, (args) => ({ path: args.path, namespace: "fake" }));
    builder.onResolve({ filter: /^@shared\/speech$/ }, (args) => ({ path: args.path, namespace: "fake" }));
    builder.onLoad({ filter: /useAvatarEngineRuntime$/, namespace: "fake" }, () => ({
      contents: "export const useAvatarEngineRuntime = () => globalThis.__fakeEngine;",
      loader: "js",
    }));
    builder.onLoad({ filter: /speech$/, namespace: "fake" }, () => ({
      contents: "export class PcmScheduler { constructor(o) { globalThis.__scheduler = this; this.calls = []; this.clock = 1; this.contextState = 'running'; }"
        + " async playChunk(d) { this.calls.push(['play', d]); } stopAll() { this.calls.push(['stop']); }"
        + " resetSchedule() {} flush() {} async resumeContext() { this.calls.push(['resume']); } rebuildContext() {} dispose() {} }",
      loader: "js",
    }));
  },
};

const { outputFiles } = await build({
  stdin: {
    contents: `export { useAvatarRenderer } from "../useAvatarRenderer";
      export { useAudioPlayer } from "../useAudioPlayer";
      export { HCIOT_MOTION_PROJECT_IDS } from "../avatarMotionProfile";
      export { activeAvatarVideo } from "../activeAvatarVideo";
      export { ref, computed } from "vue";`,
    resolveDir: __dirname,
    loader: "ts",
  },
  bundle: true, write: false, platform: "node", format: "esm", logLevel: "error",
  plugins: [fakeModules],
});
const { useAvatarRenderer, useAudioPlayer, HCIOT_MOTION_PROJECT_IDS, activeAvatarVideo, ref } = await import(
  `data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString("base64")}`
);

function fakeOriginal() {
  const calls = [];
  return {
    calls,
    isReady: ref(true), isLoading: ref(false), error: ref(null),
    currentCharId: ref(null), currentProjectId: ref(null),
    motionEnabled: ref(false), motionState: ref(null), motionSnapshot: ref({}),
    vendorDrawCount: () => 7,
    async loadCharacter(charId) { calls.push(["load", charId]); this.currentCharId.value = charId; },
    pushAudio: (pcm) => calls.push(["push", pcm.length]),
    clearAudio: () => calls.push(["clear"]),
    resetSpeaking: () => calls.push(["reset"]),
    disposeMotion: () => calls.push(["disposeMotion"]),
  };
}

function fakeEngine() {
  const listeners = new Set();
  const video = { paused: false, pause() { this.paused = true; } };
  const engine = {
    calls: [],
    isReady: ref(true), isLoading: ref(false), error: ref(null),
    currentCharId: ref(null), currentProjectId: ref(null),
    async loadCharacter(charId, _projectId, { engine: kind }) { engine.calls.push(["load", charId, kind]); engine.currentCharId.value = charId; engine.shown = kind; },
    suspend: () => engine.calls.push(["suspend"]),
    video: () => (engine.shown === "gnm" ? null : video),
    emit: (state) => { for (const listener of listeners) listener(state); },
    engineAudio: {
      pushAudio: async (pcm) => { engine.calls.push(["push", pcm.length]); },
      finishAudio: async () => { engine.calls.push(["finish"]); },
      prepareAudio: async () => { engine.calls.push(["prepare"]); },
      clearAudio: () => engine.calls.push(["clearAudio"]),
      subscribePlayback: (listener) => { listeners.add(listener); return () => listeners.delete(listener); },
      audioContext: () => ({ currentTime: 42, state: "running" }),
      bufferedSeconds: () => engine.buffered ?? 0,
    },
  };
  return engine;
}

function setup(engines = {}) {
  const engine = fakeEngine();
  globalThis.__fakeEngine = engine;
  const originalVideo = {
    paused: false, src: "blob:original", loads: 0,
    pause() { this.paused = true; },
    removeAttribute(name) { if (name === "src") this.src = ""; },
    load() { this.loads += 1; },
  };
  globalThis.window = { characterVideo: originalVideo };
  const original = fakeOriginal();
  const renderer = useAvatarRenderer(original, (charId) => engines[charId] ?? "original");
  return { renderer, original, engine, originalVideo };
}

test("characters stay on the original runtime unless switched", async () => {
  const { renderer, original, engine } = setup();
  await renderer.loadCharacter("plain", undefined, "p1", {});
  assert.deepEqual(original.calls, [["load", "plain"]]);
  assert.deepEqual(engine.calls, []);
  assert.equal(renderer.activeEngine.value, "original");
  assert.equal(renderer.engineAudio(), null);
  assert.equal(renderer.vendorDrawCount(), 7);
  renderer.pushAudio(new Int16Array(4));
  assert.deepEqual(original.calls.at(-1), ["push", 4]);
});

test("a v2 character runs on the engine and the original pauses", async () => {
  const { renderer, original, engine, originalVideo } = setup({ hero: "v2" });
  await renderer.loadCharacter("hero", undefined, "p1", {});
  assert.equal(renderer.activeEngine.value, "v2");
  assert.deepEqual(engine.calls, [["load", "hero", "v2"]]);
  assert.ok(originalVideo.paused, "the hidden original video stops decoding");
  assert.equal(originalVideo.src, "", "an original video without a source idles the vendor loop");
  assert.ok(originalVideo.loads > 0);
  assert.equal(globalThis.window.characterVideo, originalVideo, "the vendor script's own element is never repointed");
  assert.equal(activeAvatarVideo(), engine.video(), "autoplay follows the visible video");
  assert.equal(renderer.currentCharId.value, "hero");
  assert.equal(renderer.vendorDrawCount(), null, "a hidden original is not a stall");
  assert.ok(renderer.engineAudio());
  renderer.pushAudio(new Int16Array(4));
  assert.ok(!original.calls.some(([name]) => name === "push"), "the original gets no reply audio");
});

test("switching back hands the screen to the original video again", async () => {
  const { renderer, original, engine, originalVideo } = setup({ hero: "v2" });
  await renderer.loadCharacter("hero", undefined, "p1", {});
  let videoAtLoad;
  original.loadCharacter = async (charId) => { videoAtLoad = globalThis.window.characterVideo; original.calls.push(["load", charId]); };
  await renderer.loadCharacter("plain", undefined, "p1", {});
  assert.equal(videoAtLoad, originalVideo);
  assert.equal(activeAvatarVideo(), originalVideo, "the visible video is the original's again");
  assert.deepEqual(engine.calls.at(-1), ["suspend"]);
  assert.equal(renderer.activeEngine.value, "original");
});

for (const reason of ["Refused to create a worker", "Init error: This browser does not support WebAssembly SIMD"]) {
  test(`the original runtime takes over after ${reason}`, async (t) => {
    t.mock.method(console, "warn", () => {});
    const { renderer, original, engine, originalVideo } = setup({ hero: "v2" });
    engine.loadCharacter = async () => { throw new Error(reason); };
    await renderer.loadCharacter("hero", undefined, "p1", {});
    assert.equal(renderer.activeEngine.value, "original");
    assert.deepEqual(original.calls.at(-1), ["load", "hero"]);
    assert.deepEqual(engine.calls, [["suspend"]]);
    assert.equal(activeAvatarVideo(), originalVideo);
    assert.equal(renderer.engineAudio(), null, "replies are heard through the original again");
  });
}

test("a gnm character has no video to wait for, and going back brings the original's", async () => {
  const { renderer, engine, originalVideo } = setup({ photo: "gnm" });
  await renderer.loadCharacter("photo", undefined, "p1", {});
  assert.equal(renderer.activeEngine.value, "gnm");
  assert.deepEqual(engine.calls, [["load", "photo", "gnm"]]);
  assert.ok(originalVideo.paused);
  assert.equal(activeAvatarVideo(), undefined, "the paused original must not ask for a tap");
  assert.ok(renderer.engineAudio());
  await renderer.loadCharacter("plain", undefined, "p1", {});
  assert.equal(activeAvatarVideo(), originalVideo);
  assert.deepEqual(engine.calls.at(-1), ["suspend"]);
});

test("between v2 and gnm the character before stays visible until the next one is there", async () => {
  const { renderer, engine } = setup({ hero: "v2", photo: "gnm" });
  await renderer.loadCharacter("hero", undefined, "p1", {});
  const load = engine.loadCharacter;
  let ready;
  engine.loadCharacter = async (...args) => { await new Promise((resolve) => { ready = resolve; }); return load(...args); };
  const switching = renderer.loadCharacter("photo", undefined, "p1", {});
  assert.equal(renderer.activeEngine.value, "v2");
  ready();
  await switching;
  assert.equal(renderer.activeEngine.value, "gnm");
  assert.ok(!engine.calls.some(([name]) => name === "suspend"), "the sound keeps running");
});

test("a load that was overtaken does not decide what is on screen", async () => {
  const { renderer, engine } = setup({ hero: "v2", photo: "gnm" });
  await renderer.loadCharacter("hero", undefined, "p1", {});
  const load = engine.loadCharacter, waiting = [];
  engine.loadCharacter = async (...args) => { await new Promise((resolve) => waiting.push(resolve)); return load(...args); };
  const late = renderer.loadCharacter("photo", undefined, "p1", {});
  const newest = renderer.loadCharacter("hero", undefined, "p1", {});
  waiting[1]();
  await newest;
  engine.loadCharacter = load;
  waiting[0]();
  await late;
  assert.equal(renderer.activeEngine.value, "v2");
});

test("motion-profile characters always use the original runtime", async () => {
  const { renderer, engine } = setup({ "hciot-motion": "v2" });
  await renderer.loadCharacter("hciot-motion", undefined, HCIOT_MOTION_PROJECT_IDS[0], {});
  assert.deepEqual(engine.calls, []);
});

test("the audio player hands reply audio to the engine only while it is active", async () => {
  let engineAudio = null;
  const events = [];
  const engine = fakeEngine();
  const player = useAudioPlayer({
    engineAudio: () => engineAudio,
    onPlaybackStart: () => events.push("start"),
    onPlaybackEnd: () => events.push("end"),
    onPlaybackReset: () => events.push("reset"),
    onQueueEmpty: () => events.push("empty"),
  });
  const scheduler = globalThis.__scheduler;
  await player.playChunk(new Int16Array(8).buffer);
  assert.deepEqual(scheduler.calls, [["play", scheduler.calls[0][1]]]);
  assert.equal(player.clock(), 1);

  engineAudio = engine.engineAudio;
  await player.playChunk(new Int16Array(8).buffer);
  assert.deepEqual(engine.calls, [["push", 8]]);
  assert.equal(scheduler.calls.length, 1, "the generic scheduler steps aside");
  assert.equal(player.clock(), 42);
  engine.emit("playing");
  assert.equal(player.isPlaying.value, true);
  engine.emit("ready");
  assert.deepEqual(events, ["start", "end", "empty"]);

  await player.playChunk(new Int16Array(8).buffer);
  engine.emit("playing");
  player.stopAll();
  assert.deepEqual(engine.calls.at(-1), ["clearAudio"]);
  assert.equal(events.at(-1), "reset");
  await player.resumeContext();
  assert.deepEqual(engine.calls.at(-1), ["prepare"]);
});

test("the engine is told the reply ended after a short silence", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const engine = fakeEngine();
  const player = useAudioPlayer({ engineAudio: () => engine.engineAudio });
  await player.playChunk(new Int16Array(8).buffer);
  t.mock.timers.tick(100);
  await player.playChunk(new Int16Array(8).buffer);
  t.mock.timers.tick(100);
  assert.ok(!engine.calls.some(([name]) => name === "finish"), "a gap inside the reply is not the end");
  t.mock.timers.tick(200);
  assert.deepEqual(engine.calls.at(-1), ["finish"]);
});

test("a pause does not end a reply the engine still has audio for", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const engine = fakeEngine();
  const player = useAudioPlayer({ engineAudio: () => engine.engineAudio });
  await player.playChunk(new Int16Array(8).buffer);
  engine.emit("playing");
  engine.buffered = 2;
  t.mock.timers.tick(1000);
  assert.ok(!engine.calls.some(([name]) => name === "finish"));
  engine.buffered = 0.2;
  t.mock.timers.tick(50);
  assert.deepEqual(engine.calls.at(-1), ["finish"]);
});
