import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const bundleUrl = new URL("../dist/openvman-avatar-sdk.js", import.meta.url);

/**
 * Mirrors the public-contract harness, adding chat/speech stubs so the
 * conversation path can be exercised without a backend.
 */
async function loadSdk({
  chatBody = { reply: "你好，我是 openVman。" },
  chatHeaders = {},
  chatStatus = 200,
  deferChat = false,
  greetingBody = { language: "en", text: "Hello, I am your guide.", voice: "en-voice-1" },
  greetingStatus = 200,
  // 依序給每次 greet 的回應，用完才退回 greetingBody。
  greetingQueue = [],
  manualStream = false,
  speechDelayMs = 0,
  speechStatus = 200,
  // 串流合成（/api/v1/tts/stream）的狀態；404/405 讓 SDK 退回整句的 /v1/audio/speech。
  speechStreamStatus = speechStatus,
  // 刻意切在奇數 byte，確認跨包的樣本會接起來。
  speechStreamChunks = [[0, 16, 0], [32, 0, 64, 0, 16]],
  streamEvents,
  streamStatus = chatStatus,
  withCryptoUuid = true,
  audioBlocked = false,
  // 播放不會自己結束，測試用 releasePlayback() 放行，用來確認合成不必等播完。
  holdPlayback = false,
  // createMicrophone() 給的麥克風；transcribe 是 /api/v1/trial/speech 的回應。
  microphone,
  transcribe = () => Response.json({ text: "你們有哪些服務" }),
} = {}) {
  const source = await readFile(bundleUrl, "utf8");
  const script = { src: "https://avatar.example/static/sdk/openvman-avatar-sdk.js" };
  const elements = new Map();
  const requests = [];
  const runtimeCalls = {
    clearAudio: 0,
    pushedAudio: 0,
    pushedBytes: 0,
    sourceStarted: 0,
    sourceStopped: 0,
    speakerOutput: 0,
    silentOutput: 0,
    audioContexts: 0,
    offlineDecodes: 0,
  };
  let finishChat;
  let stream = null;
  const heldSources = [];
  let audioContext;
  let context;
  const createElement = (tagName) => {
    const listeners = new Map();
    const element = {
      children: [],
      className: "",
      dataset: {},
      parent: null,
      addEventListener(type, handler) {
        const handlers = listeners.get(type) ?? new Set();
        handlers.add(handler);
        listeners.set(type, handlers);
      },
      removeEventListener(type, handler) {
        listeners.get(type)?.delete(handler);
      },
      dispatchEvent(event) {
        for (const handler of listeners.get(event.type) ?? []) handler(event);
        return !event.defaultPrevented;
      },
      style: { setProperty() {} },
      append(...children) {
        for (const child of children) {
          child.parent = this;
          this.children.push(child);
          if (child.tagName === "script") {
            const videoListeners = new Map();
            context.window.characterVideo = {
              addEventListener(type, handler) {
                const handlers = videoListeners.get(type) ?? new Set();
                handlers.add(handler);
                videoListeners.set(type, handlers);
              },
              error: null,
              load() {
                queueMicrotask(() => {
                  this.readyState = 3;
                  for (const handler of videoListeners.get("canplay") ?? []) {
                    handler();
                  }
                });
              },
              play: async () => {},
              readyState: 0,
              remove() {},
              removeEventListener(type, handler) {
                videoListeners.get(type)?.delete(handler);
              },
            };
            context.window.createQtAppInstance = async () => ({
              HEAPU8: new Uint8Array(16384),
              _clearAudio() {
                runtimeCalls.clearAudio += 1;
              },
              _free() {},
              _malloc: () => 0,
              _processSecret() {},
              _setAudioBuffer(_pointer, length) {
                runtimeCalls.pushedAudio += 1;
                runtimeCalls.pushedBytes += length;
              },
              stringToUTF8() {},
            });
            queueMicrotask(() => child.onload());
          }
        }
      },
      remove() {
        for (const child of [...this.children]) child.remove();
        if (this.id) elements.delete(this.id);
        if (this.parent) {
          this.parent.children = this.parent.children.filter(
            (child) => child !== this,
          );
        }
      },
      tagName,
    };
    if (tagName === "canvas") {
      element.getContext = () => ({
        globalAlpha: 1,
        clearRect() {},
        drawImage() {},
      });
    }
    Object.defineProperty(element, "id", {
      get() {
        return this._id ?? "";
      },
      set(value) {
        this._id = value;
        elements.set(value, this);
      },
    });
    return element;
  };
  const body = createElement("body");
  const head = createElement("head");
  const makeHeaders = (values) => ({
    get: (name) => {
      const key = Object.keys(values).find(
        (candidate) => candidate.toLowerCase() === name.toLowerCase(),
      );
      return key ? values[key] : null;
    },
  });
  context = {
    AbortController,
    HTMLMediaElement: { HAVE_CURRENT_DATA: 2 },
    TextDecoder,
    TextEncoder,
    Blob,
    URL,
    URLSearchParams,
    Uint8Array,
    console,
    document: {
      addEventListener() {},
      removeEventListener() {},
      body,
      currentScript: script,
      createElement,
      getElementById: (id) => elements.get(id) ?? null,
      head,
    },
    fetch: async (url, options) => {
      requests.push({ options, url });
      if (String(url).includes("/api/v1/personas/greeting")) {
        return {
          headers: makeHeaders({}),
          json: async () => (greetingQueue.length ? greetingQueue.shift() : greetingBody),
          ok: greetingStatus === 200,
          status: greetingStatus,
        };
      }
      if (String(url).endsWith("/api/v1/trial/speech")) return transcribe(options);
      if (String(url).endsWith("/api/v1/chat/stream")) {
        const respond = () => {
          if (streamStatus !== 200) {
            return {
              headers: makeHeaders(chatHeaders),
              ok: false,
              status: streamStatus,
            };
          }
          stream = createSseStream(options.signal);
          if (!manualStream) {
            for (const item of streamEvents ?? defaultStreamEvents(chatBody)) {
              stream.push(item.event, item.data);
            }
            stream.end();
          }
          return {
            body: stream.body,
            headers: makeHeaders({}),
            ok: true,
            status: 200,
          };
        };
        if (!deferChat) return respond();
        return new Promise((resolve) => {
          finishChat = () => resolve(respond());
        });
      }
      if (String(url).endsWith("/api/v1/chat")) {
        const respond = () => ({
          arrayBuffer: async () => new TextEncoder().encode("{}").buffer,
        blob: async () => new Blob([new TextEncoder().encode("{}")]),
          headers: makeHeaders(chatHeaders),
          json: async () => chatBody,
          ok: chatStatus === 200,
          status: chatStatus,
        });
        if (!deferChat) return respond();
        return new Promise((resolve) => {
          finishChat = () => resolve(respond());
        });
      }
      if (String(url).endsWith("/api/v1/tts/stream")) {
        if (speechDelayMs) {
          await new Promise((resolve) => setTimeout(resolve, speechDelayMs));
        }
        const pending = speechStreamChunks.map((bytes) => new Uint8Array(bytes));
        return {
          body: {
            getReader: () => ({
              cancel: async () => {},
              read: async () => {
                if (options.signal?.aborted) {
                  throw new Error("The operation was aborted.");
                }
                const value = pending.shift();
                return value ? { done: false, value } : { done: true, value: undefined };
              },
            }),
          },
          headers: makeHeaders({}),
          ok: speechStreamStatus === 200,
          status: speechStreamStatus,
        };
      }
      if (String(url).endsWith("/v1/audio/speech")) {
        if (speechDelayMs) {
          await new Promise((resolve) => setTimeout(resolve, speechDelayMs));
        }
        return {
          arrayBuffer: async () => new ArrayBuffer(32),
          headers: makeHeaders({}),
          ok: speechStatus === 200,
          status: speechStatus,
        };
      }
      if (String(url).endsWith("/characters")) {
        return {
          headers: makeHeaders({}),
          json: async () => ({ characters: [] }),
          ok: true,
          status: 200,
        };
      }
      return {
        arrayBuffer: async () => new TextEncoder().encode("{}").buffer,
        blob: async () => new Blob([new TextEncoder().encode("{}")]),
        headers: makeHeaders({}),
        ok: true,
        status: 200,
      };
    },
    queueMicrotask,
    performance: { now: () => performance.now() },
    window: { clearTimeout, setTimeout, clearInterval() {}, setInterval() { return 0; } },
  };
  Object.assign(context, microphone?.globals ?? { navigator: {} });
  if (withCryptoUuid) {
    context.crypto = { randomUUID: () => globalThis.crypto.randomUUID() };
  }
  context.window.AudioContext = class {
    constructor() {
      runtimeCalls.audioContexts += 1;
      audioContext = this;
      this.currentTime = 0;
      this.destination = { kind: "destination" };
      // 沒被使用者點過的視窗：AudioContext 停在 suspended，resume 也沒用。
      this.state = audioBlocked ? "suspended" : "running";
    }
    async close() {}
    createBuffer(_channels, length, sampleRate) {
      return {
        copyToChannel() {},
        getChannelData: () => new Float32Array(length),
        length,
        numberOfChannels: 1,
        sampleRate,
      };
    }
    createBufferSource() {
      const source = {
        connect(target) {
          if (target?.kind === "mute") runtimeCalls.silentOutput += 1;
          if (target?.kind === "destination") runtimeCalls.speakerOutput += 1;
        },
        onended: null,
        start() {
          runtimeCalls.sourceStarted += 1;
          if (holdPlayback) heldSources.push(source);
          else queueMicrotask(() => source.onended?.());
        },
        stop() {
          runtimeCalls.sourceStopped += 1;
        },
      };
      return source;
    }
    createGain() {
      return { connect() {}, gain: { value: 1 }, kind: "mute" };
    }
    async decodeAudioData() {
      return {
        getChannelData: () => new Float32Array([0, 0.5, -0.5, 0]),
        length: 4,
        numberOfChannels: 1,
        sampleRate: 16000,
      };
    }
    async resume() {
      if (!audioBlocked) this.state = "running";
    }
  };
  context.window.OfflineAudioContext = class {
    async decodeAudioData() {
      runtimeCalls.offlineDecodes += 1;
      return {
        getChannelData: () => new Float32Array([0, 0.5, -0.5, 0]),
        length: 4,
        numberOfChannels: 1,
        sampleRate: 16000,
      };
    }
  };
  context.globalThis = context;
  vm.runInNewContext(source, context);
  return {
    audioContext: () => audioContext,
    document: context.document,
    finishChat: () => finishChat?.(),
    releasePlayback: () => {
      for (const source of heldSources.splice(0)) source.onended?.();
    },
    requests,
    stream: () => stream,
    runtimeCalls,
    sdk: context.window.OpenVmanAvatar,
  };
}

function defaultStreamEvents(chatBody) {
  return [
    { data: { index: 0, text: chatBody.reply }, event: "sentence" },
    { data: chatBody, event: "done" },
  ];
}

/** A text/event-stream body the test can feed one event at a time. */
function createSseStream(signal) {
  const encoder = new TextEncoder();
  const chunks = [];
  let ended = false;
  let waiting = null;
  let failure = null;
  const wake = () => {
    const next = waiting;
    waiting = null;
    next?.();
  };
  signal?.addEventListener("abort", () => {
    failure = new Error("The operation was aborted.");
    wake();
  });
  const reader = {
    async cancel() {
      ended = true;
      wake();
    },
    async read() {
      for (;;) {
        if (failure) throw failure;
        if (chunks.length) return { done: false, value: chunks.shift() };
        if (ended) return { done: true, value: undefined };
        await new Promise((resolve) => {
          waiting = resolve;
        });
      }
    },
  };
  return {
    body: { getReader: () => reader },
    end() {
      ended = true;
      wake();
    },
    push(event, data) {
      chunks.push(
        encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`),
      );
      wake();
    },
  };
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

const streamRequests = (requests) =>
  requests.filter(({ url }) => String(url).endsWith("/api/v1/chat/stream"));
const wholeChatRequests = (requests) =>
  requests.filter(({ url }) => String(url).endsWith("/api/v1/chat"));
const chatRequests = (requests) =>
  [...streamRequests(requests), ...wholeChatRequests(requests)];
const speechRequests = (requests) =>
  requests.filter(({ url }) =>
    String(url).endsWith("/v1/audio/speech") || String(url).endsWith("/api/v1/tts/stream"));
const wholeSpeechRequests = (requests) =>
  requests.filter(({ url }) => String(url).endsWith("/v1/audio/speech"));
// 串流合成送 text，整句合成送 input。
const speechText = ({ options }) => {
  const body = JSON.parse(options.body);
  return body.text ?? body.input;
};

const greetingRequests = (requests) =>
  requests.filter(({ url }) => String(url).includes("/api/v1/personas/greeting"));

test("a legacy host makes no chat or speech request", async () => {
  const { requests, sdk } = await loadSdk();
  const avatar = await sdk.init({ characterId: "000" });

  await avatar.playAudio(new ArrayBuffer(16));

  assert.equal(chatRequests(requests).length, 0);
  assert.equal(speechRequests(requests).length, 0);
  assert.equal(typeof avatar.ask, "function");
});

test("conversation options take part in the instance signature", async () => {
  const { sdk } = await loadSdk();
  const first = await sdk.init({ characterId: "000", projectId: "alpha" });

  assert.equal(
    await sdk.init({ characterId: "000", projectId: "alpha" }),
    first,
  );
  await assert.rejects(
    sdk.init({ characterId: "000", projectId: "beta" }),
    (error) => error.code === "INSTANCE_EXISTS",
  );
  await assert.rejects(
    sdk.init({ characterId: "000", projectId: "alpha", embedKey: "ovk_x" }),
    (error) => error.code === "INSTANCE_EXISTS",
  );
});

test("a keyed host sends X-Embed-Key without credentials and speaks the reply", async () => {
  const { requests, runtimeCalls, sdk } = await loadSdk();
  const avatar = await sdk.init({
    characterId: "000",
    embedKey: "ovk_demo",
    personaId: "guide",
    projectId: "alpha",
    tts: { provider: "voxcpm", voice: "zh-female", language: "nan" },
  });
  const replies = [];
  const replyEvents = [];
  avatar.on("reply", (event) => {
    replies.push(event.text);
    replyEvents.push(event);
  });

  const reply = await avatar.ask("你好");

  assert.equal(reply, "你好，我是 openVman。");
  assert.deepEqual(replies, ["你好，我是 openVman。"]);

  const [chat] = chatRequests(requests);
  assert.equal(chat.options.method, "POST");
  assert.equal(chat.options.headers["X-Embed-Key"], "ovk_demo");
  assert.equal(chat.options.credentials, "omit");
  const chatPayload = JSON.parse(chat.options.body);
  assert.equal(chatPayload.message, "你好");
  assert.equal(chatPayload.project_id, "alpha");
  assert.equal(chatPayload.persona_id, "guide");
  assert.equal(typeof chatPayload.session_id, "string");

  const [speech] = speechRequests(requests);
  assert.equal(speech.options.headers["X-Embed-Key"], "ovk_demo");
  assert.equal(speech.options.credentials, "omit");
  assert.ok(String(speech.url).endsWith("/api/v1/tts/stream"));
  assert.deepEqual(JSON.parse(speech.options.body), {
    provider: "voxcpm",
    voice: "zh-female",
    project_id: "alpha",
    language: "nan",
    format: "pcm16k",
    text: "你好，我是 openVman。",
  });
  assert.equal(wholeSpeechRequests(requests).length, 0);

  assert.ok(runtimeCalls.pushedAudio > 0);
  assert.ok(runtimeCalls.sourceStarted > 0);
});

test("a same-origin session host sends credentials and no embed key", async () => {
  const { requests, sdk } = await loadSdk();
  const avatar = await sdk.init({ characterId: "000", projectId: "alpha" });

  await avatar.ask("你好");

  for (const request of [...chatRequests(requests), ...speechRequests(requests)]) {
    assert.equal(request.options.credentials, "include");
    assert.equal("X-Embed-Key" in request.options.headers, false);
  }
  // 未設定的選項不應出現在 payload 中。
  const chatPayload = JSON.parse(chatRequests(requests)[0].options.body);
  assert.equal("persona_id" in chatPayload, false);
  assert.deepEqual(JSON.parse(speechRequests(requests)[0].options.body), {
    // 沒有 embed key 綁專案，語音請求要自己帶專案。
    project_id: "alpha",
    format: "pcm16k",
    text: "你好，我是 openVman。",
  });
});

test("every turn on one instance reuses the same session id", async () => {
  const { requests, sdk } = await loadSdk();
  const avatar = await sdk.init({ characterId: "000" });

  await avatar.ask("第一句");
  await avatar.ask("第二句");
  await avatar.ask("第三句");

  const sessionIds = chatRequests(requests).map(
    ({ options }) => JSON.parse(options.body).session_id,
  );
  assert.equal(sessionIds.length, 3);
  assert.equal(new Set(sessionIds).size, 1);
  assert.ok(sessionIds[0]);
});

test("a session id is still created without crypto.randomUUID", async () => {
  const { requests, sdk } = await loadSdk({ withCryptoUuid: false });
  const avatar = await sdk.init({ characterId: "000" });

  await avatar.ask("你好");

  const { session_id: sessionId } = JSON.parse(
    chatRequests(requests)[0].options.body,
  );
  assert.equal(typeof sessionId, "string");
  assert.ok(sessionId.length > 0);
});

test("a new ask interrupts playback still running from the previous turn", async () => {
  const { finishChat, runtimeCalls, sdk } = await loadSdk({ deferChat: true });
  const avatar = await sdk.init({ characterId: "000" });
  const first = avatar.ask("第一句");
  finishChat();
  await first;

  const clearedBefore = runtimeCalls.clearAudio;
  const second = avatar.ask("第二句");
  // interrupt 必須在送出新一輪 chat 之前就發生。
  assert.ok(runtimeCalls.clearAudio > clearedBefore);
  finishChat();
  await second;
});

test("a rejected key fails with UNAUTHORIZED and never requests speech", async () => {
  const { requests, sdk } = await loadSdk({ chatStatus: 401 });
  const avatar = await sdk.init({ characterId: "000", embedKey: "ovk_revoked" });
  const errors = [];
  avatar.on("error", (event) => errors.push(event));

  await assert.rejects(
    avatar.ask("你好"),
    (error) => error.code === "UNAUTHORIZED",
  );

  assert.equal(speechRequests(requests).length, 0);
  assert.deepEqual(errors.map(({ code }) => code), ["UNAUTHORIZED"]);
});

test("a forbidden request also maps to UNAUTHORIZED", async () => {
  const { sdk } = await loadSdk({ chatStatus: 403 });
  const avatar = await sdk.init({ characterId: "000", embedKey: "ovk_demo" });

  await assert.rejects(
    avatar.ask("你好"),
    (error) => error.code === "UNAUTHORIZED",
  );
});

test("an exhausted quota fails with RATE_LIMITED and Retry-After seconds", async () => {
  const { sdk } = await loadSdk({
    chatHeaders: { "Retry-After": "30" },
    chatStatus: 429,
  });
  const avatar = await sdk.init({ characterId: "000", embedKey: "ovk_demo" });
  const errors = [];
  avatar.on("error", (event) => errors.push(event));

  await assert.rejects(
    avatar.ask("你好"),
    (error) => error.code === "RATE_LIMITED" && error.retryAfterSeconds === 30,
  );

  assert.equal(errors[0].code, "RATE_LIMITED");
  assert.equal(errors[0].retryAfterSeconds, 30);
});

test("a 429 without Retry-After omits retryAfterSeconds", async () => {
  const { sdk } = await loadSdk({ chatStatus: 429 });
  const avatar = await sdk.init({ characterId: "000" });

  await assert.rejects(
    avatar.ask("你好"),
    (error) =>
      error.code === "RATE_LIMITED" && error.retryAfterSeconds === undefined,
  );
});

test("other chat failures report CHAT_FAILED", async () => {
  const { sdk } = await loadSdk({ chatStatus: 502 });
  const avatar = await sdk.init({ characterId: "000" });

  await assert.rejects(
    avatar.ask("你好"),
    (error) => error.code === "CHAT_FAILED",
  );
});

test("speech failures report SPEECH_FAILED after the reply event", async () => {
  const { sdk } = await loadSdk({ speechStatus: 502 });
  const avatar = await sdk.init({ characterId: "000" });
  const replies = [];
  const errors = [];
  avatar.on("reply", (event) => replies.push(event.text));
  avatar.on("error", (event) => errors.push(event.code));

  await assert.rejects(
    avatar.ask("你好"),
    (error) => error.code === "SPEECH_FAILED",
  );

  assert.deepEqual(replies, ["你好，我是 openVman。"]);
  assert.deepEqual(errors, ["SPEECH_FAILED"]);
});

test("a silent instance drives lip sync without asking the browser for audio", async () => {
  // 沒被點過的視窗也要能對嘴：silent 模式完全不建立 AudioContext。
  const { runtimeCalls, sdk } = await loadSdk({ audioBlocked: true });
  const avatar = await sdk.init({ audioLeadMs: 0, audioOutput: "silent", characterId: "000" });
  const speaking = [];
  avatar.on("speaking", (event) => speaking.push(event.state));

  const reply = await avatar.ask("你好");
  await avatar.pushPcm(new Int16Array(1600));
  await new Promise((resolve) => setTimeout(resolve, 150));

  assert.equal(reply, "你好，我是 openVman。");
  assert.ok(runtimeCalls.pushedAudio > 0);
  // 串流 PCM 不用解碼；靜音模式也不能為了解碼去建 AudioContext。
  assert.equal(runtimeCalls.audioContexts, 0);
  assert.equal(runtimeCalls.speakerOutput, 0);
  assert.deepEqual(speaking, ["start", "stop", "start", "stop"]);
});

test("a speaker instance still reports a blocked browser", async () => {
  const { sdk } = await loadSdk({ audioBlocked: true });
  const avatar = await sdk.init({ characterId: "000" });

  await assert.rejects(
    avatar.pushPcm(new Int16Array(1600)),
    (error) => error.code === "AUTOPLAY_BLOCKED",
  );
});

test("ask streams sentences but speaks the whole reply once after done", async () => {
  const { requests, sdk, stream } = await loadSdk({ manualStream: true });
  const avatar = await sdk.init({ characterId: "000", embedKey: "ovk_demo" });
  const sentences = [];
  const replies = [];
  avatar.on("sentence", (event) => sentences.push([event.index, event.text]));
  avatar.on("reply", (event) => replies.push(event.text));

  const pending = avatar.ask("你好");
  await flush();
  const [chat] = streamRequests(requests);
  assert.equal(chat.options.headers["X-Embed-Key"], "ovk_demo");
  assert.equal(chat.options.credentials, "omit");
  assert.equal(JSON.parse(chat.options.body).message, "你好");

  stream().push("sentence", { index: 0, text: "第一句。" });
  await flush();
  // 句子先派送給字幕，聲音要等 done。
  assert.deepEqual(sentences, [[0, "第一句。"]]);
  assert.equal(speechRequests(requests).length, 0);

  stream().push("sentence", { index: 1, text: "第二句。" });
  stream().push("done", { reply: "第一句。第二句。" });
  stream().end();

  assert.equal(await pending, "第一句。第二句。");
  assert.deepEqual(sentences, [[0, "第一句。"], [1, "第二句。"]]);
  assert.deepEqual(replies, ["第一句。第二句。"]);
  assert.deepEqual(speechRequests(requests).map(speechText), ["第一句。第二句。"]);
  assert.equal(wholeChatRequests(requests).length, 0);
});

test("the final reply is spoken, not the streamed sentences", async () => {
  // 模型中途改寫時，已送出的句子不在 done.reply 裡，不能念出來。
  const { requests, sdk } = await loadSdk({
    streamEvents: [
      { data: { index: 0, text: "先寫的。" }, event: "sentence" },
      { data: { index: 1, text: "收回的。" }, event: "sentence" },
      { data: { reply: "最後的回答。" }, event: "done" },
    ],
  });
  const avatar = await sdk.init({ characterId: "000" });

  assert.equal(await avatar.ask("你好"), "最後的回答。");
  assert.deepEqual(speechRequests(requests).map(speechText), ["最後的回答。"]);
});

test("a stream without sentences still speaks the final reply", async () => {
  const { requests, sdk } = await loadSdk({
    streamEvents: [{ data: { reply: "只有完整回答。" }, event: "done" }],
  });
  const avatar = await sdk.init({ characterId: "000" });

  assert.equal(await avatar.ask("你好"), "只有完整回答。");
  assert.deepEqual(
    speechRequests(requests).map(speechText),
    ["只有完整回答。"],
  );
});

test("a missing stream route falls back to /chat for the rest of the instance", async () => {
  const { requests, sdk } = await loadSdk({ streamStatus: 404 });
  const avatar = await sdk.init({ characterId: "000" });

  assert.equal(await avatar.ask("第一句"), "你好，我是 openVman。");
  assert.equal(await avatar.ask("第二句"), "你好，我是 openVman。");

  assert.equal(streamRequests(requests).length, 1);
  assert.equal(wholeChatRequests(requests).length, 2);
  const sessionIds = chatRequests(requests).map(
    ({ options }) => JSON.parse(options.body).session_id,
  );
  assert.equal(new Set(sessionIds).size, 1);
});

test("a 404 from both routes is a chat failure and keeps trying the stream", async () => {
  const { requests, sdk } = await loadSdk({ chatStatus: 404 });
  const avatar = await sdk.init({ characterId: "000" });

  await assert.rejects(avatar.ask("一"), (error) => error.code === "CHAT_FAILED");
  await assert.rejects(avatar.ask("二"), (error) => error.code === "CHAT_FAILED");

  assert.equal(streamRequests(requests).length, 2);
});

for (const [status, detail, code, retryAfterSeconds] of [
  [429, { retry_after_ms: 3000 }, "RATE_LIMITED", 3],
  [403, "forbidden", "UNAUTHORIZED", undefined],
  [502, { error_code: "LLM_OVERLOAD", retry_after_ms: 3000 }, "CHAT_FAILED", undefined],
]) {
  test(`a stream error event with status ${status} maps to ${code}`, async () => {
    const { requests, sdk } = await loadSdk({
      streamEvents: [{ data: { detail, status }, event: "error" }],
    });
    const avatar = await sdk.init({ characterId: "000" });
    const replies = [];
    avatar.on("reply", (event) => replies.push(event.text));

    await assert.rejects(
      avatar.ask("你好"),
      (error) =>
        error.code === code && error.retryAfterSeconds === retryAfterSeconds,
    );
    assert.deepEqual(replies, []);
    assert.equal(speechRequests(requests).length, 0);
  });
}

test("a stream that ends without done fails with CHAT_FAILED", async () => {
  const { sdk } = await loadSdk({
    streamEvents: [{ data: { index: 0, text: "說到一半" }, event: "sentence" }],
  });
  const avatar = await sdk.init({ characterId: "000" });

  await assert.rejects(avatar.ask("你好"), (error) => error.code === "CHAT_FAILED");
});

test("interrupt mid-stream aborts the stream and requests no more speech", async () => {
  const { requests, sdk, stream } = await loadSdk({ manualStream: true });
  const avatar = await sdk.init({ characterId: "000" });
  const replies = [];
  avatar.on("reply", (event) => replies.push(event.text));

  const pending = avatar.ask("你好");
  await flush();
  stream().push("sentence", { index: 0, text: "第一句。" });
  await flush();
  const speechBefore = speechRequests(requests).length;

  avatar.interrupt();
  stream().push("sentence", { index: 1, text: "第二句。" });
  stream().push("done", { reply: "第一句。第二句。" });

  // 中斷時回傳已經收到的部分，不派送 reply。
  assert.equal(await pending, "第一句。");
  await flush();
  assert.equal(streamRequests(requests)[0].options.signal.aborted, true);
  assert.equal(speechRequests(requests).length, speechBefore);
  assert.deepEqual(replies, []);
});

test("a new ask aborts the previous stream", async () => {
  const { requests, sdk, stream } = await loadSdk({ manualStream: true });
  const avatar = await sdk.init({ characterId: "000" });

  const first = avatar.ask("第一題");
  await flush();
  const firstStream = stream();
  firstStream.push("sentence", { index: 0, text: "舊的。" });
  await flush();

  const second = avatar.ask("第二題");
  assert.equal(await first, "舊的。");
  await flush();
  stream().push("sentence", { index: 0, text: "新的。" });
  stream().push("done", { reply: "新的。" });
  stream().end();
  assert.equal(await second, "新的。");

  assert.equal(streamRequests(requests)[0].options.signal.aborted, true);
  assert.equal(streamRequests(requests).length, 2);
});

test("a speech failure mid-stream still reports the reply before SPEECH_FAILED", async () => {
  const { sdk } = await loadSdk({ speechStatus: 502 });
  const avatar = await sdk.init({ characterId: "000" });
  const events = [];
  avatar.on("reply", () => events.push("reply"));
  avatar.on("error", (event) => events.push(event.code));

  await assert.rejects(avatar.ask("你好"), (error) => error.code === "SPEECH_FAILED");
  assert.deepEqual(events, ["reply", "SPEECH_FAILED"]);
});

test("pushPcm holds the start of an utterance so the mouth model sees enough audio", async () => {
  const { runtimeCalls, sdk } = await loadSdk({ audioBlocked: true });
  const avatar = await sdk.init({ audioOutput: "silent", characterId: "000" });
  const speaking = [];
  avatar.on("speaking", (event) => speaking.push(event.state));
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  // 照播放速度每 100 ms 一包。
  await avatar.pushPcm(new Int16Array(1600));
  assert.equal(runtimeCalls.pushedAudio, 0, "first chunk is held for the lead");
  assert.deepEqual(speaking, []);
  await wait(100);
  await avatar.pushPcm(new Int16Array(1600));
  assert.equal(runtimeCalls.pushedAudio, 0);
  await wait(80);
  // 150 ms 到：兩包一起送進 runtime、開始播，這時才算開始說話。
  assert.equal(runtimeCalls.pushedAudio, 2);
  assert.deepEqual(speaking, ["start"]);

  // 播完後的小空檔不結束說話、不清嘴型緩衝。
  await wait(220);
  const cleared = runtimeCalls.clearAudio;
  await avatar.pushPcm(new Int16Array(1600));
  assert.equal(runtimeCalls.pushedAudio, 3, "mid-utterance chunks play at once");
  assert.equal(runtimeCalls.clearAudio, cleared);
  assert.deepEqual(speaking, ["start"]);

  await wait(500);
  assert.deepEqual(speaking, ["start", "stop"]);
});

test("a longer reply holds the start of its audio longer", async () => {
  // 起播緩衝依回答長度：77 個中文字約 19 秒，開播前先收著約 0.77 秒；短回答照預設 150 ms。
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const longReply = "永".repeat(77);
  const { runtimeCalls, sdk } = await loadSdk({
    audioBlocked: true,
    streamEvents: [{ data: { reply: longReply }, event: "done" }],
  });
  const avatar = await sdk.init({ audioOutput: "silent", characterId: "000" });

  const pending = avatar.ask("長一點的問題");
  await wait(400);
  assert.equal(runtimeCalls.pushedAudio, 0, "a long reply is still being held at 400 ms");
  await wait(600);
  assert.ok(runtimeCalls.pushedAudio > 0, "it plays once the proportional lead has passed");
  assert.equal(await pending, longReply);
});

test("audioLeadMs 0 also turns the proportional lead off", async () => {
  const { runtimeCalls, sdk } = await loadSdk({
    audioBlocked: true,
    streamEvents: [{ data: { reply: "永".repeat(77) }, event: "done" }],
  });
  const avatar = await sdk.init({ audioLeadMs: 0, audioOutput: "silent", characterId: "000" });

  const pending = avatar.ask("長一點的問題");
  await new Promise((resolve) => setTimeout(resolve, 100));
  assert.ok(runtimeCalls.pushedAudio > 0);
  await pending;
});

test("audioLeadMs 0 keeps playing chunks as soon as they arrive", async () => {
  const { runtimeCalls, sdk } = await loadSdk({ audioBlocked: true });
  const avatar = await sdk.init({ audioLeadMs: 0, audioOutput: "silent", characterId: "000" });

  await avatar.pushPcm(new Int16Array(1600));

  assert.equal(runtimeCalls.pushedAudio, 1);
});

test("an invalid audioLeadMs is rejected at init", async () => {
  const { sdk } = await loadSdk();
  await assert.rejects(
    sdk.init({ audioLeadMs: -1, characterId: "000" }),
    (error) => error.code === "INVALID_OPTIONS",
  );
});


test("streamed speech keeps samples split across network chunks", async () => {
  const { runtimeCalls, sdk } = await loadSdk();
  const avatar = await sdk.init({ audioLeadMs: 0, characterId: "000" });

  await avatar.ask("你好");

  // 測資兩包 3 + 5 bytes，共 4 個樣本；奇數 byte 沒接起來就只剩 6 bytes。
  assert.equal(runtimeCalls.pushedBytes, 8);
});

test("ask resolves only after the reply has been heard", async () => {
  const { releasePlayback, requests, sdk, stream } = await loadSdk({
    holdPlayback: true,
    manualStream: true,
  });
  const avatar = await sdk.init({ audioLeadMs: 0, characterId: "000" });
  let settled = false;

  const pending = avatar.ask("數數").then((reply) => {
    settled = true;
    return reply;
  });
  await flush();
  stream().push("sentence", { index: 0, text: "一。" });
  stream().push("sentence", { index: 1, text: "二。" });
  stream().push("done", { reply: "一。二。" });
  stream().end();
  await flush();

  assert.deepEqual(speechRequests(requests).map(speechText), ["一。二。"]);
  assert.equal(settled, false, "ask waits until the reply has been heard");

  releasePlayback();
  assert.equal(await pending, "一。二。");
});

test("a deployment without streamed speech falls back to whole-sentence speech", async () => {
  const { requests, sdk } = await loadSdk({ speechStreamStatus: 404 });
  const avatar = await sdk.init({ characterId: "000", projectId: "alpha" });

  assert.equal(await avatar.ask("第一句"), "你好，我是 openVman。");
  assert.equal(await avatar.ask("第二句"), "你好，我是 openVman。");

  const streamed = speechRequests(requests).filter(
    ({ url }) => String(url).endsWith("/api/v1/tts/stream"),
  );
  assert.equal(streamed.length, 1, "the missing route is not retried");
  assert.deepEqual(wholeSpeechRequests(requests).map(speechText), [
    "你好，我是 openVman。",
    "你好，我是 openVman。",
  ]);
});


test("the reply event names the session and trace so the host can match backend logs", async () => {
  const { requests, sdk } = await loadSdk({
    streamEvents: [
      { data: { index: 0, text: "你好。" }, event: "sentence" },
      { data: { reply: "你好。", trace_id: "trace-123" }, event: "done" },
    ],
  });
  const avatar = await sdk.init({ characterId: "000" });
  const events = [];
  avatar.on("reply", (event) => events.push(event));

  await avatar.ask("你好");

  const sessionId = JSON.parse(chatRequests(requests)[0].options.body).session_id;
  assert.equal(events.length, 1);
  assert.equal(events[0].traceId, "trace-123");
  assert.equal(events[0].sessionId, sessionId);
  assert.ok(sessionId);
});

test("ask sends language when it is set and omits it otherwise", async () => {
  const locked = await loadSdk();
  const lockedAvatar = await locked.sdk.init({ characterId: "000", language: "en" });
  await lockedAvatar.ask("你好");
  assert.equal(JSON.parse(chatRequests(locked.requests)[0].options.body).language, "en");

  const plain = await loadSdk();
  const plainAvatar = await plain.sdk.init({ characterId: "000" });
  await plainAvatar.ask("你好");
  assert.equal("language" in JSON.parse(chatRequests(plain.requests)[0].options.body), false);
});

test("language takes part in the instance signature", async () => {
  const { sdk } = await loadSdk();
  await sdk.init({ characterId: "000", language: "en" });
  await assert.rejects(
    sdk.init({ characterId: "000", language: "es" }),
    (error) => error.code === "INSTANCE_EXISTS",
  );
});

test("greet plays the greeting with the response voice and later replies keep that voice", async () => {
  const { requests, runtimeCalls, sdk } = await loadSdk();
  const avatar = await sdk.init({
    characterId: "000",
    embedKey: "ovk_demo",
    language: "en",
    personaId: "guide",
    projectId: "alpha",
  });
  const sentences = [];
  const replies = [];
  avatar.on("sentence", (event) => sentences.push(event.text));
  avatar.on("reply", (event) => replies.push(event.text));

  await avatar.greet();

  const [greeting] = greetingRequests(requests);
  assert.equal(greeting.options.method, "GET");
  assert.equal(greeting.options.headers["X-Embed-Key"], "ovk_demo");
  assert.equal("body" in greeting.options, false);
  const url = new URL(String(greeting.url));
  assert.equal(url.pathname, "/api/v1/personas/greeting");
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    language: "en", persona_id: "guide", project_id: "alpha",
  });
  assert.deepEqual(sentences, ["Hello, I am your guide."]);
  assert.deepEqual(replies, ["Hello, I am your guide."]);
  assert.equal(chatRequests(requests).length, 0);
  assert.deepEqual(speechRequests(requests).map(speechText), ["Hello, I am your guide."]);
  assert.equal(JSON.parse(speechRequests(requests)[0].options.body).voice, "en-voice-1");
  assert.ok(runtimeCalls.pushedAudio > 0);

  await avatar.ask("hi");
  assert.equal(JSON.parse(speechRequests(requests)[1].options.body).voice, "en-voice-1");
});

test("an explicit tts.voice wins over the greeting voice", async () => {
  const { requests, sdk } = await loadSdk();
  const avatar = await sdk.init({
    characterId: "000", language: "en", tts: { voice: "mine" },
  });

  await avatar.greet();
  await avatar.ask("hi");

  for (const request of speechRequests(requests)) {
    assert.equal(JSON.parse(request.options.body).voice, "mine");
  }
});

test("a greeting without a voice leaves the voice unset", async () => {
  const { requests, sdk } = await loadSdk({
    greetingBody: { language: "en", text: "Hello.", voice: null },
  });
  const avatar = await sdk.init({ characterId: "000", language: "en" });

  await avatar.greet();

  assert.equal("voice" in JSON.parse(speechRequests(requests)[0].options.body), false);
});

test("a later greeting without a voice clears the earlier greeting voice", async () => {
  const { requests, sdk } = await loadSdk({
    greetingQueue: [
      { language: "en", text: "Hello.", voice: "en-voice-1" },
      { language: "en", text: "Hi again.", voice: null },
    ],
  });
  const avatar = await sdk.init({ characterId: "000", language: "en" });

  await avatar.greet();
  await avatar.greet();
  await avatar.ask("hi");

  const bodies = speechRequests(requests).map((request) => JSON.parse(request.options.body));
  assert.equal(bodies[0].voice, "en-voice-1");
  assert.equal("voice" in bodies[1], false);
  assert.equal("voice" in bodies[2], false);
});

test("a missing greeting plays nothing, does not throw and warns once", async () => {
  const { requests, sdk } = await loadSdk({ greetingStatus: 404 });
  const avatar = await sdk.init({ characterId: "000", language: "en" });
  const warnings = [];
  const original = console.warn;
  console.warn = (...args) => warnings.push(args);
  try {
    await avatar.greet();
    await avatar.greet();
  } finally {
    console.warn = original;
  }

  assert.equal(greetingRequests(requests).length, 2);
  assert.equal(speechRequests(requests).length, 0);
  assert.equal(warnings.length, 1);
});

test("greet without a language fails clearly and requests nothing", async () => {
  const { requests, sdk } = await loadSdk();
  const avatar = await sdk.init({ characterId: "000" });

  await assert.rejects(avatar.greet(), (error) => error.code === "INVALID_OPTIONS");
  assert.equal(greetingRequests(requests).length, 0);
});

test("a rejected greeting request maps to UNAUTHORIZED", async () => {
  const { sdk } = await loadSdk({ greetingStatus: 401 });
  const avatar = await sdk.init({ characterId: "000", language: "en" });

  await assert.rejects(avatar.greet(), (error) => error.code === "UNAUTHORIZED");
});

// ── 語音輸入 ──────────────────────────────────────────────

function createMicrophone({
  clip = "voice", denied, held = false, silentStop = false, webm = false,
} = {}) {
  const tracks = [];
  const pending = [];
  const recorders = [];
  const open = () => {
    const track = { live: true, stop() { this.live = false; } };
    tracks.push(track);
    return { getTracks: () => [track] };
  };
  class MediaRecorder {
    static isTypeSupported = (type) => webm && type.startsWith("audio/webm");
    constructor(_stream, { mimeType }) {
      this.state = "inactive";
      this.mimeType = mimeType ?? "audio/mp4";
      recorders.push(this);
    }
    start() { this.state = "recording"; }
    stop() {
      this.state = "inactive";
      if (silentStop) return;
      queueMicrotask(() => {
        this.ondataavailable({ data: new Blob(clip ? [clip] : []) });
        this.onstop();
      });
    }
  }
  return {
    allow: () => pending.splice(0).forEach((resolve) => resolve(open())),
    globals: {
      FormData,
      MediaRecorder,
      navigator: { mediaDevices: { getUserMedia: async () => {
        if (denied) throw Object.assign(new Error("denied"), { name: denied });
        return held ? new Promise((resolve) => pending.push(resolve)) : open();
      } } },
    },
    recorders,
    tracks,
  };
}

async function listeningAvatar(options = {}) {
  const page = await loadSdk(options);
  const avatar = await page.sdk.init({ characterId: "000", embedKey: "ovk_trial" });
  const states = [];
  const errors = [];
  avatar.on("listening", ({ state }) => states.push(state));
  avatar.on("error", ({ code }) => errors.push(code));
  return { avatar, errors, page, states };
}

test("listen() records until stopListening() and resolves with the text", async () => {
  const microphone = createMicrophone();
  const sent = [];
  const { avatar, page, states } = await listeningAvatar({
    microphone,
    transcribe: (options) => {
      // 上傳時麥克風要已經關掉。
      sent.push({ ...options, live: microphone.tracks[0].live });
      return Response.json({ text: "你們有哪些服務" });
    },
  });
  const heard = avatar.listen();
  await flush();
  assert.equal(avatar.listening, true);
  // 喇叭在點擊當下就啟用，不等到 ask()。
  assert.equal(page.runtimeCalls.audioContexts, 1);
  avatar.stopListening();
  avatar.stopListening();
  assert.equal(await heard, "你們有哪些服務");
  assert.deepEqual(states, ["recording", "transcribing", "stop"]);
  assert.equal(avatar.listening, false);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].live, false);
  assert.equal(sent[0].credentials, "omit");
  assert.equal(sent[0].headers["X-Embed-Key"], "ovk_trial");
  assert.equal(sent[0].body.get("file").name, "speech.mp4");
  assert.ok(!page.requests.some(({ url }) => String(url).includes("ovk_trial")));
});

test("listen() stops by itself at maxSeconds", async () => {
  const { avatar } = await listeningAvatar({ microphone: createMicrophone() });
  assert.equal(await avatar.listen({ maxSeconds: 0.02 }), "你們有哪些服務");
});

test("listen() cuts off the answer being spoken", async () => {
  const { avatar, page } = await listeningAvatar({
    holdPlayback: true, microphone: createMicrophone(),
  });
  void avatar.playAudio(new ArrayBuffer(8));
  await flush();
  const heard = avatar.listen();
  assert.equal(page.runtimeCalls.sourceStopped, 1);
  avatar.cancelListening();
  assert.equal(await heard, "");
});

test("letting go before the microphone opens cancels and never leaves it on", async () => {
  const microphone = createMicrophone({ held: true });
  const { avatar, errors, page, states } = await listeningAvatar({ microphone });
  const heard = avatar.listen();
  await flush();
  avatar.stopListening();
  assert.equal(await heard, "");
  microphone.allow();
  await flush();
  assert.deepEqual(microphone.tracks.map(({ live }) => live), [false]);
  assert.equal(microphone.recorders.length, 0);
  assert.deepEqual([states, errors], [["stop"], []]);
  assert.ok(!page.requests.some(({ url }) => String(url).endsWith("/speech")));
});

test("cancelling in the same moment the microphone opens still turns it off", async () => {
  // 差幾個 microtask 都要關得掉，逐一試過。
  for (let delay = 0; delay < 8; delay += 1) {
    const microphone = createMicrophone({ held: true });
    const { avatar } = await listeningAvatar({ microphone });
    const heard = avatar.listen();
    await flush();
    microphone.allow();
    for (let step = 0; step < delay; step += 1) await null;
    avatar.cancelListening();
    assert.equal(await heard, "");
    await flush();
    assert.deepEqual(microphone.tracks.map(({ live }) => live), [false], `delay ${delay}`);
  }
});

test("cancelling while recording or uploading drops the turn", async () => {
  const microphone = createMicrophone();
  let signal;
  const { avatar, errors } = await listeningAvatar({
    microphone,
    transcribe: (options) => new Promise((_resolve, reject) => {
      signal = options.signal;
      signal.addEventListener("abort", () => reject(new Error("aborted")));
    }),
  });
  let heard = avatar.listen();
  await flush();
  avatar.cancelListening();
  assert.equal(await heard, "");
  assert.equal(microphone.tracks[0].live, false);
  heard = avatar.listen();
  await flush();
  avatar.stopListening();
  await flush();
  avatar.destroy();
  assert.equal(await heard, "");
  assert.equal(signal.aborted, true);
  assert.equal(microphone.tracks[1].live, false);
  assert.deepEqual(errors, []);
});

test("listen() reports what went wrong in words the page can show", async () => {
  const refuse = (status, body, headers) => () => Response.json(body, { headers, status });
  for (const [options, code, message] of [
    [{ microphone: createMicrophone({ denied: "NotAllowedError" }) }, "MICROPHONE_BLOCKED", /權限/],
    [{ microphone: createMicrophone({ denied: "NotFoundError" }) }, "MICROPHONE_UNAVAILABLE", /麥克風/],
    [{}, "MICROPHONE_UNAVAILABLE", /不能錄音/],
    [{ microphone: createMicrophone({ clip: "" }) }, "NO_SPEECH", /沒有錄到/],
    [{ transcribe: refuse(422, { code: "NO_SPEECH", detail: "沒有聽清楚" }) }, "NO_SPEECH", /沒有聽清楚/],
    [{ transcribe: refuse(410, { code: "TRIAL_EXPIRED", detail: "已經結束" }) }, "UNAUTHORIZED", /已經結束/],
    [{ transcribe: refuse(503, { code: "SPEECH_UNAVAILABLE", detail: "暫時" }) }, "LISTEN_FAILED", /暫時/],
    [{ transcribe: () => new Response("<html>", { status: 502 }) }, "LISTEN_FAILED", /改用打字/],
    [{ transcribe: () => Promise.reject(new Error("offline")) }, "LISTEN_FAILED", /改用打字/],
  ]) {
    const microphone = "microphone" in options || !options.transcribe
      ? options.microphone : createMicrophone();
    const { avatar, errors, states } = await listeningAvatar({ ...options, microphone });
    const heard = avatar.listen({ maxSeconds: 0.01 });
    await assert.rejects(heard, (error) => error.code === code && message.test(error.message));
    assert.deepEqual(errors, [code]);
    assert.equal(states.at(-1), "stop");
    assert.equal(avatar.listening, false);
    assert.ok(!microphone?.tracks.some(({ live }) => live));
  }
});

test("a used-up speech limit carries the wait", async () => {
  const { avatar } = await listeningAvatar({
    microphone: createMicrophone(),
    transcribe: () => Response.json(
      { code: "SPEECH_LIMIT_REACHED", detail: "今天的語音次數已經用完，請改用打字。" },
      { headers: { "Retry-After": "120" }, status: 429 },
    ),
  });
  await assert.rejects(avatar.listen({ maxSeconds: 0.01 }), (error) =>
    error.code === "RATE_LIMITED" && error.retryAfterSeconds === 120 && /打字/.test(error.message));
});

test("listen() needs an embed key and a sane limit", async () => {
  const page = await loadSdk({ microphone: createMicrophone() });
  const avatar = await page.sdk.init({ characterId: "000" });
  await assert.rejects(avatar.listen(), ({ code }) => code === "INVALID_OPTIONS");
  const trial = await listeningAvatar({ microphone: createMicrophone() });
  for (const maxSeconds of [0, -1, NaN, 121]) {
    await assert.rejects(
      trial.avatar.listen({ maxSeconds }), ({ code }) => code === "INVALID_OPTIONS",
    );
  }
});

test("the avatar speaking cancels the recording", async () => {
  for (const speak of [
    (avatar) => avatar.ask("打字"),
    (avatar) => avatar.playAudio(new ArrayBuffer(8)),
    (avatar) => avatar.pushPcm(new Int16Array(4)),
  ]) {
    const microphone = createMicrophone();
    const { avatar, page } = await listeningAvatar({ microphone });
    const heard = avatar.listen();
    await flush();
    await speak(avatar);
    assert.equal(await heard, "");
    assert.equal(microphone.tracks[0].live, false);
    assert.ok(!page.requests.some(({ url }) => String(url).endsWith("/trial/speech")));
  }
});

test("listen() after destroy() never opens the microphone", async () => {
  const microphone = createMicrophone();
  const { avatar } = await listeningAvatar({ microphone });
  avatar.destroy();
  await assert.rejects(avatar.listen(), ({ code }) => code === "RUNTIME_DISPOSED");
  assert.equal(microphone.tracks.length, 0);
});

test("a recorder that never reports its end does not leave the microphone on", async () => {
  const microphone = createMicrophone({ silentStop: true });
  const { avatar } = await listeningAvatar({ microphone });
  const heard = avatar.listen();
  await flush();
  avatar.stopListening();
  await assert.rejects(heard, ({ code }) => code === "MICROPHONE_UNAVAILABLE");
  assert.equal(microphone.tracks[0].live, false);
  assert.equal(avatar.listening, false);
});

test("webm is recorded wherever the browser can (iOS 26 cuts mp4 short)", async () => {
  for (const [webm, name] of [[true, "speech.webm"], [false, "speech.mp4"]]) {
    let sent;
    const { avatar } = await listeningAvatar({
      microphone: createMicrophone({ webm }),
      transcribe: (options) => {
        sent = options.body.get("file").name;
        return Response.json({ text: "好" });
      },
    });
    await avatar.listen({ maxSeconds: 0.01 });
    assert.equal(sent, name);
  }
});

test("a speaker the microphone left suspended is reported, not waited on forever", async () => {
  const stuck = async (useMicrophone) => {
    const { avatar, page } = await listeningAvatar({ microphone: createMicrophone() });
    if (useMicrophone) await avatar.listen({ maxSeconds: 0.01 });
    else await avatar.playAudio(new ArrayBuffer(8));
    Object.assign(page.audioContext(), { resume: () => new Promise(() => {}), state: "suspended" });
    const playing = avatar.playAudio(new ArrayBuffer(8)).then(() => "played", ({ code }) => code);
    return Promise.race([playing, new Promise((done) => setTimeout(done, 1300, "waiting"))]);
  };
  // 沒用過麥克風的嵌入頁照舊等使用者第一次點擊。
  assert.deepEqual(await Promise.all([stuck(true), stuck(false)]), ["AUTOPLAY_BLOCKED", "waiting"]);
});
