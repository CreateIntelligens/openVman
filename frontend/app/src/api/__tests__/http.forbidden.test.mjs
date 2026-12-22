import assert from "node:assert/strict"
import { fileURLToPath } from "node:url"
import { test } from "node:test"

import { build } from "esbuild"

const { outputFiles } = await build({
  entryPoints: [fileURLToPath(new URL("../http.ts", import.meta.url))],
  bundle: true,
  write: false,
  platform: "node",
  format: "esm",
})
const { apiFetch, setForbiddenHandler } = await import(
  `data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString("base64")}`
)

test("a refused engine lookup never turns the page into the no-access screen", async (t) => {
  t.mock.method(globalThis, "fetch", async () => new Response(null, { status: 403 }))
  let forbidden = 0
  setForbiddenHandler(() => { forbidden += 1 })
  await apiFetch("/api/v1/avatar/mouth-engines?project_id=test")
  assert.equal(forbidden, 0)
  await apiFetch("/api/v1/avatar?project_id=test")
  assert.equal(forbidden, 1)
})
