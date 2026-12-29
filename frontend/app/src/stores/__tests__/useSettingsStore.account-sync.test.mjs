import assert from "node:assert/strict";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";

import { build } from "esbuild";

const __dirname = dirname(fileURLToPath(import.meta.url));
const appRoot = resolve(__dirname, "../../..");
const { outputFiles } = await build({
  entryPoints: [resolve(__dirname, "../useSettingsStore.ts")],
  bundle: true, write: false, platform: "node", format: "esm", logLevel: "error",
  alias: {
    "@shared": resolve(appRoot, "../shared"),
    vue: resolve(appRoot, "node_modules/vue/dist/vue.runtime.esm-bundler.js"),
  },
  define: { "import.meta.env": "{}", __VUE_OPTIONS_API__: "false", __VUE_PROD_DEVTOOLS__: "false", __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: "false", "process.env.NODE_ENV": '"production"' },
  external: ["@ricky0123/vad-web"],
});
const source = Buffer.from(outputFiles[0].text).toString("base64");

let serial = 0;
/** 每個測試一份全新的 store，後端的回應由測試決定何時回來。 */
async function setup() {
  const data = new Map();
  globalThis.window = {
    localStorage: {
      getItem: (k) => data.get(k) ?? null, setItem: (k, v) => data.set(k, String(v)), removeItem: (k) => data.delete(k),
    },
    location: { search: "", pathname: "/" }, dispatchEvent: () => true, addEventListener: () => {},
  };
  globalThis.localStorage = globalThis.window.localStorage;
  const puts = [];
  globalThis.fetch = (_url, init = {}) => {
    if ((init.method ?? "GET") !== "PUT") return Promise.resolve(new Response(JSON.stringify({ values: { projectId: "p1" } }), { status: 200 }));
    return new Promise((done) => puts.push({ values: JSON.parse(init.body).values, reply: () => done(new Response("{}", { status: 200 })) }));
  };
  const store = await import(`data:text/javascript;base64,${source}#${serial++}`);
  store.bindSettingsToAccount("user-1");
  await store.settingsReady();
  return { store, puts };
}
const settle = () => new Promise((done) => setTimeout(done, 5));

test("applying an engine and its voice together sends one matching pair", async () => {
  const { store, puts } = await setup();
  store.saveSettings({ ttsProvider: "cosyvoice", ttsVoice: "voxcpm-old" });
  store.saveSettings({ ttsProvider: "cosyvoice", ttsVoice: "young-female-02" });
  await settle();
  assert.equal(puts.length, 1);
  assert.deepEqual(puts[0].values, { ttsProvider: "cosyvoice", ttsVoice: "young-female-02" });
});

test("a later change waits for the earlier one, so the last choice wins", async () => {
  const { store, puts } = await setup();
  store.saveSettings({ ttsVoice: "first" });
  await settle();
  store.saveSettings({ ttsVoice: "second" });
  store.saveSettings({ ttsVoice: "third" });
  await settle();
  assert.equal(puts.length, 1, "nothing else is sent while the first is on its way");
  puts[0].reply();
  await settle();
  assert.deepEqual(puts.map((p) => p.values.ttsVoice), ["first", "third"]);
});

test("settings waiting when the account changes are not saved to the next account", async () => {
  const { store, puts } = await setup();
  store.saveSettings({ ttsVoice: "first" });
  await settle();
  store.saveSettings({ ttsVoice: "second" });
  store.bindSettingsToAccount("user-2");
  puts[0].reply();
  await settle();
  assert.equal(puts.length, 1);
});
