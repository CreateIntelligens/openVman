import assert from "node:assert/strict"
import { fileURLToPath } from "node:url"
import { test } from "node:test"

import { build } from "esbuild"

const { outputFiles } = await build({
  entryPoints: [fileURLToPath(new URL("../loadtest.ts", import.meta.url))],
  bundle: true,
  write: false,
  platform: "node",
  format: "esm",
})
const { buildOpenBody, formatRemaining, joinLoadtest, openLoadtest } = await import(
  `data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString("base64")}`
)

const joinError = { kind: "error", message: "無法加入壓測，請稍後再試。" }

test("join maps each response and network errors to a result", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => new Response(null))
  for (const [status, expected] of [
    [200, { kind: "joined" }],
    [404, { kind: "closed" }],
    [409, { kind: "signed-in-elsewhere" }],
    [500, joinError],
  ]) {
    fetch.mock.mockImplementationOnce(async () => new Response(null, { status }))
    assert.deepEqual(await joinLoadtest(), expected)
  }
  fetch.mock.mockImplementationOnce(async () => { throw new TypeError("offline") })
  assert.deepEqual(await joinLoadtest(), joinError)
})

test("join sends JSON and only replaces a session when requested", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => new Response(null))
  await joinLoadtest()
  await joinLoadtest(true)
  const [normal, replace] = fetch.mock.calls.map((call) => call.arguments)
  assert.deepEqual(normal, ["/api/v1/loadtest/join", {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  }])
  assert.equal(replace[1].body, '{"replace_existing":true}')
})

test("the host API exposes status and backend detail on failure", async (t) => {
  for (const [status, detail] of [
    [403, "資源不在授權範圍"],
    [422, [{ msg: "Field required" }]],
  ]) {
    const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ detail }, { status }))
    await assert.rejects(
      openLoadtest({ project_id: "project", voice_provider: "tts", voice_id: "voice" }),
      { status, detail },
    )
    fetch.mock.restore()
  }
})

test("remaining time is formatted as minutes and seconds, plus hours when needed", () => {
  for (const [seconds, expected] of [
    [0, "00:00"], [65, "01:05"], [3600, "1:00:00"], [3725, "1:02:05"], [-4, "00:00"],
  ]) {
    assert.equal(formatRemaining(seconds), expected)
  }
})

const form = {
  project_id: " project ",
  voice_provider: " tts ",
  voice_id: " voice ",
  character_id: " character ",
  mascot_id: " mascot ",
  background_id: " background ",
  duration_minutes: 120,
}

test("opening requires a character or mascot", () => {
  assert.throws(
    () => buildOpenBody({ ...form, character_id: "", mascot_id: " " }),
    /人物或小助理至少選一個/,
  )
})

test("opening trims identifiers and clamps whole minutes", () => {
  assert.deepEqual(buildOpenBody({ ...form, duration_minutes: 120.7 }), {
    project_id: "project",
    voice_provider: "tts",
    voice_id: "voice",
    character_id: "character",
    mascot_id: "mascot",
    background_id: "background",
    duration_minutes: 120,
  })
  assert.equal(buildOpenBody({ ...form, duration_minutes: 5 }).duration_minutes, 10)
  assert.equal(buildOpenBody({ ...form, duration_minutes: 900 }).duration_minutes, 720)
})
