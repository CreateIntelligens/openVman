import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import ts from "typescript";

const __dirname = dirname(fileURLToPath(import.meta.url));
const { outputText } = ts.transpileModule(
  readFileSync(resolve(__dirname, "../loadtestRoute.ts"), "utf8"),
  { compilerOptions: { module: ts.ModuleKind.ESNext } },
);
const { isLoadtestPath, isLoadtestHostPath, publicPrefix } = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`
);
const root = readFileSync(resolve(__dirname, "../Root.vue"), "utf8");

test("only /openvman and its child paths use the public prefix", () => {
  assert.equal(publicPrefix("/loadtest"), "");
  assert.equal(publicPrefix("/openvman/loadtest"), "/openvman");
  assert.equal(publicPrefix("/openvman"), "/openvman");
  assert.equal(publicPrefix("/openvmanx/a"), "");
});

test("the printed QR path is recognised with and without the public prefix", () => {
  for (const path of ["/loadtest", "/loadtest/", "/openvman/loadtest", "/openvman/loadtest/"]) {
    assert.equal(isLoadtestPath(path), true, path);
  }
  for (const path of ["/", "/login", "/loadtest/host", "/loadtest/x", "/openvman", "/loadtests"]) {
    assert.equal(isLoadtestPath(path), false, path);
  }
});

test("the host page has its own path", () => {
  for (const path of ["/loadtest/host", "/openvman/loadtest/host", "/loadtest/host/"]) {
    assert.equal(isLoadtestHostPath(path), true, path);
  }
  for (const path of ["/loadtest", "/host", "/loadtest/hosts"]) {
    assert.equal(isLoadtestHostPath(path), false, path);
  }
});

test("the load test page skips the login bootstrap; the host page does not", () => {
  // bootstrap 失敗會把網址改成 /login，掃 QR 的人就進不來了。
  assert.match(root, /if \(!loadtest\) void auth\.bootstrap\(\)/);
  assert.match(root, /<LoadtestScreen v-if="loadtest" \/>/);
  // 主持人頁排在登入與權限檢查之後，只有 admin／root 看得到。
  assert.ok(root.indexOf('v-else-if="loadtestHost"') > root.indexOf("<LoginScreen"));
  assert.match(root, /\["admin", "root"\]\.includes\(auth\.account\.value\?\.role/);
});

test("an expired load test account sees the ended screen before the login screen", () => {
  assert.match(root, /if \(account\?\.loadtest\) wasLoadtest\.value = true/);
  const ended = root.indexOf('<LoadtestScreen v-else-if="wasLoadtest && !auth.account.value" ended />');
  assert.ok(ended >= 0 && ended < root.indexOf("<LoginScreen"));
});

test("the host confirms a close inline", () => {
  const host = readFileSync(resolve(__dirname, "../components/loadtest/LoadtestHost.vue"), "utf8");
  assert.doesNotMatch(host, /window\.confirm\s*\(/);
  assert.match(host, /v-if="confirmingClose">關閉後所有人的連線會中斷，這場壓測的對話會被刪除。/);
  assert.match(host, /@click="removeConversations\('close'\)">\s*確定關閉/);
});
