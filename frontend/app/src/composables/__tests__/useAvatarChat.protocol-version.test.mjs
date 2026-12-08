import assert from "node:assert/strict";
import { test } from "node:test";

import { loadAvatarChat } from "./helpers/avatarChatModule.mjs";

const { useAvatarChat } = await loadAvatarChat("const apiFetch = (...args) => fetch(...args);");

function liveChat(t, options = {}) {
  const originalWebSocket = globalThis.WebSocket;
  const originalWindow = globalThis.window;
  globalThis.window = { location: { protocol: "http:", host: "test" } };
  class FakeSocket {
    static OPEN = 1;
    static created = 0;
    readyState = 1;
    sent = [];
    closed = false;
    constructor() { FakeSocket.last = this; FakeSocket.created += 1; }
    send(text) { this.sent.push(JSON.parse(text)); }
    close() { this.closed = true; }
    receive(data) { this.onmessage({ data: JSON.stringify(data) }); }
  }
  globalThis.WebSocket = FakeSocket;
  const chat = useAvatarChat({ mode: "live", wsUrlBuilder: () => "ws://test", ...options });
  t.after(() => { chat.disconnect(); globalThis.WebSocket = originalWebSocket; globalThis.window = originalWindow; });
  return { chat, FakeSocket };
}

test("client_init advertises the protocol version", async (t) => {
  const { chat, FakeSocket } = liveChat(t);
  const connecting = chat.connect();
  FakeSocket.last.onopen();
  assert.equal(FakeSocket.last.sent[0].protocol_version, "1.0.0");
  FakeSocket.last.receive({ event: "server_init_ack", session_id: "s1", status: "ok", server_version: "1.0.0" });
  await connecting;
  assert.equal(chat.sessionId.value, "s1");
});

test("a version_mismatch ack stops with an error instead of reconnecting", async (t) => {
  const errors = [];
  const { chat, FakeSocket } = liveChat(t, { onServerError: (code, message) => errors.push([code, message]) });
  const connecting = chat.connect();
  const socket = FakeSocket.last;
  socket.onopen();
  socket.receive({
    event: "server_init_ack", session_id: "s1", status: "version_mismatch",
    server_version: "2.0.0", message: "reload the client",
  });
  await assert.rejects(connecting);
  assert.equal(chat.state.value, "ERROR");
  assert.equal(chat.sessionId.value, null);
  assert.deepEqual(errors, [["PROTOCOL_VERSION_MISMATCH", "reload the client"]]);
  assert.equal(socket.closed, true);
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(FakeSocket.created, 1, "must not reconnect after a version mismatch");
});
