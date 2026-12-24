import { loadAvatarChat } from './helpers/avatarChatModule.mjs';
import assert from "node:assert/strict";
import { test } from "node:test";

const { useAvatarChat } = await loadAvatarChat("const apiFetch = (...args) => fetch(...args);");
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

async function harness(t) {
  const requests = [], replies = [], errors = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = (url, init) => new Promise((resolve, reject) => {
    requests.push({ url, init, body: JSON.parse(init.body), resolve, reject });
  });
  t.after(() => { globalThis.fetch = originalFetch; });
  const chat = useAvatarChat({
    mode: "text",
    onUtteranceComplete: (text) => replies.push(text),
    onServerError: (...args) => errors.push(args),
  });
  await chat.connect();
  const reply = (index, text = "回答") => {
    const { body } = requests[index];
    requests[index].resolve({ ok: true, json: async () => ({
      reply: text, requires_accept: true,
      turn_id: body.turn_id, turn_revision: body.turn_revision,
    }) });
  };
  return { chat, requests, replies, errors, reply };
}

test("a picked question shows as picked while the request keeps its topic", async (t) => {
  const { chat, requests } = await harness(t);
  chat.sendMessage("型錄 Q&A 型號的 C 代表什麼？", "qa.csv", undefined, null, "型號的 C 代表什麼？");
  await tick();
  assert.equal(chat.messages.value[0].text, "型號的 C 代表什麼？");
  assert.match(JSON.stringify(requests[0].body), /型錄 Q&A 型號的 C 代表什麼？/);
});

test("only the newest complete answer is acknowledged and played", async (t) => {
  const { chat, requests, replies, reply } = await harness(t);
  chat.sendMessage("第一句");
  chat.sendMessage("第二句");
  assert.equal(requests[0].body.turn_id, requests[1].body.turn_id);
  assert.equal(requests[1].body.turn_revision, 2);
  reply(0, "舊回答"); await tick();
  assert.equal(requests.length, 2, "discarded replies must never acknowledge");
  reply(1, "合併回答"); await tick();
  assert.equal(requests[2].url, "/api/v1/chat/accept");
  assert.equal(requests[2].body.turn_revision, 2);
  assert.deepEqual(replies, []);
  requests[2].resolve({ ok: true }); await tick();
  assert.deepEqual(replies, ["合併回答"]);
});

test("response headers do not close the merge window before the body arrives", async (t) => {
  const { chat, requests } = await harness(t);
  let resolveBody;
  chat.sendMessage("第一句");
  requests[0].resolve({ ok: true, json: () => new Promise((resolve) => { resolveBody = resolve; }) });
  await tick();
  assert.equal(chat.mergesWithPending(), true);
  chat.sendMessage("第二句");
  resolveBody({ reply: "舊回答", requires_accept: true }); await tick();
  assert.equal(requests.length, 2);
  assert.equal(requests[1].body.message, "第一句\n第二句");
});

test("the next turn waits until the accepted previous turn is persisted", async (t) => {
  const { chat, requests, replies, reply } = await harness(t);
  chat.sendMessage("第一句");
  reply(0); await tick();
  assert.equal(chat.mergesWithPending(), false);
  chat.sendMessage("下一輪"); await tick();
  assert.equal(requests.length, 2, "next generation must await acknowledgement");
  requests[1].resolve({ ok: true }); await tick();
  assert.equal(requests.length, 3);
  assert.equal(requests[2].body.message, "下一輪");
  assert.notEqual(requests[2].body.turn_id, requests[0].body.turn_id);
  assert.deepEqual(replies, [], "superseded playback must stay stopped");
});

test("stopping an unreceived answer never acknowledges it", async (t) => {
  const { chat, requests, replies, reply } = await harness(t);
  chat.sendMessage("第一句");
  chat.interrupt();
  reply(0); await tick();
  assert.equal(requests.length, 1);
  assert.deepEqual(replies, []);
});

test("a late non-abort failure cannot put a newer request into ERROR", async (t) => {
  const { chat, requests, errors } = await harness(t);
  chat.sendMessage("第一句");
  chat.sendMessage("第二句");
  requests[0].reject(new Error("old connection failed")); await tick();
  assert.equal(chat.state.value, "THINKING");
  assert.deepEqual(errors, []);
});

test("lost acknowledgement is retried once with exactly the same turn", async (t) => {
  const { chat, requests, replies, reply } = await harness(t);
  chat.sendMessage("第一句"); reply(0); await tick();
  requests[1].reject(new TypeError("network failed")); await tick();
  assert.deepEqual(requests[1].body, requests[2].body);
  requests[2].resolve({ ok: true }); await tick();
  assert.deepEqual(replies, ["回答"]);
});

test("a rejected acknowledgement is surfaced and never played", async (t) => {
  const { chat, requests, replies, errors, reply } = await harness(t);
  chat.sendMessage("第一句"); reply(0); await tick();
  requests[1].resolve({ ok: false, status: 409 }); await tick();
  assert.equal(requests.length, 2);
  assert.equal(chat.state.value, "ERROR");
  assert.deepEqual(replies, []);
  assert.equal(errors[0][0], "BRAIN_ERROR");
});
