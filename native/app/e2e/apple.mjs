/**
 * 在 Mac 或 iPhone 模擬器上驗證裝好的 App：node apple.mjs [模擬器 UDID]
 * WKWebView 不能遠端操作，所以由假網站的頁面自己檢查、再回報。
 * 只給 CI 用：會強制結束這台機器上所有 WebKit 網頁行程，也會開系統瀏覽器。
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, unlinkSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { homedir } from "node:os";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

const id = "com.createintelligens.vman";
const phone = process.argv[2];
const platform = phone ? "iOS" : "macOS";
const sim = (...args) => execFileSync("xcrun", ["simctl", ...args], { encoding: "utf8" }).trim();
const home = phone ? sim("get_app_container", phone, id, "data") : homedir();
const dir = join(home, "Library/Application Support", id);
const settings = join(dir, "settings.json");
const shots = join(process.env.RUNNER_TEMP, "shots");
const port = 38080;
const host = "127.0.0.1";
const commands = ["get_settings", "save_settings", "connect", "port_open"];

// 試連只會下載 HTML。收到這頁的回報才算真的導覽到 502。
const gateway = `<!doctype html><h1>502 Bad Gateway</h1>
<script>fetch("/gateway", {method:"POST"})</script>`;

async function checkPage() {
  const post = (path, data) => fetch(path, { method: "POST", body: JSON.stringify(data) });
  const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  try {
    const todo = await (await post("/loaded", location.search)).text();
    if (todo === "link") {
      document.body.insertAdjacentHTML("beforeend", '<a id="outside" target="_blank" href="/outside">outside</a>');
      document.getElementById("outside").click();
    }
    if (todo !== "checks") return;
    const denied = [];
    for (const name of ["get_settings", "save_settings", "connect", "port_open"]) {
      const settings = { server: location.origin, kiosk: true, autostart: false };
      await window.__TAURI_INTERNALS__.invoke(name, { settings }).then(
        () => { throw new Error(name + " allowed"); },
        () => denied.push(name),
      );
    }
    await post("/denied", denied);
    const audio = new AudioContext();
    await Promise.race([audio.resume(), pause(4000)]);
    await post("/audio", audio.state);
    await audio.close();
    const original = location.href;
    location.href = "https://example.com/";
    await pause(3500);
    await post("/stayed", location.href === original);
  } catch (error) {
    await post("/error", String(error));
  }
}

const page = `<!doctype html><div id="app">Vman</div><script>(${checkPage})()</script>`;
const start = () => (phone ? sim("launch", phone, id) : execFileSync("open", ["/Applications/Vman.app"]));
const quit = () => (phone ? sim("terminate", phone, id) : execFileSync("pkill", ["-x", "vman-app"]));
const save = (kiosk, flag) => writeFileSync(settings, JSON.stringify({ server: `http://${host}:${port}/`, kiosk, autostart: false }), { flag });
/** 跟系統記憶體不足時一樣，把網頁的行程收掉。 */
const dropPage = () => execFileSync("pkill", ["-9", "-f", "com.apple.WebKit.WebContent"]);
/** 展示模式不開外部連結，要關掉才測得到。 */
async function reopenWithoutKiosk() {
  quit();
  await sleep(2000);
  save(false, "w");
  start();
}

// 路徑、預期內容、名稱、回給網頁的下一步、收到之後要做的事。
const checks = [
  ["/gateway", undefined, "e offline startup recovered"],
  ["/loaded", "?kiosk=1", "f recovered from 502", "checks"],
  ["/denied", commands, "b denied " + commands.join(", ")],
  ["/audio", "running", "c AudioContext running without gesture"],
  ["/stayed", true, "d external navigation blocked", "", dropPage],
  ["/loaded", "?kiosk=1", "g came back after the web process was killed", "", reopenWithoutKiosk],
  ["/loaded", "", "h opened without kiosk", "link"],
  ["/outside", undefined, "i new-tab link opened in the system browser"],
];
const { promise, resolve, reject } = Promise.withResolvers();
let index = 0;
const site = createServer(async (req, res) => {
  try {
    console.log(platform, req.method, req.url);
    if (req.method === "GET" && ["/", "/?kiosk=1"].includes(req.url)) {
      res.writeHead(index ? 200 : 502, { "Content-Type": "text/html", "Cache-Control": "no-store" });
      res.end(index ? page : gateway);
      return;
    }
    const outside = req.method === "GET" && req.url === "/outside" && checks[index]?.[0] === "/outside";
    if (req.method !== "POST" && !outside) return res.writeHead(404).end();
    let body = "";
    for await (const chunk of req) body += chunk;
    const [path, expected, label, todo, then] = checks[index];
    assert.equal(req.url, path, `expected ${path}, received ${req.url} ${body}`);
    assert.deepEqual(body ? JSON.parse(body) : undefined, expected);
    console.log(platform, "ok", label);
    if (index === 1) console.log(platform, "ok a automatic navigation with kiosk=1");
    res.writeHead(200).end(todo);
    if (++index === checks.length) return resolve();
    watch();
    await then?.();
  } catch (error) {
    if (!res.headersSent) res.writeHead(400).end();
    reject(error);
  }
});

mkdirSync(shots, { recursive: true });
mkdirSync(dir, { recursive: true });
save(true, "wx");
let timer;
function watch() {
  clearTimeout(timer);
  timer = setTimeout(() => reject(new Error("Timeout waiting for " + checks[index][2])), 90000);
}
try {
  start();
  await sleep(10000);
  site.on("error", reject);
  site.listen(port, host);
  watch();
  await promise;
} catch (error) {
  const file = join(shots, platform + "-failure.png");
  try {
    if (phone) sim("io", phone, "screenshot", file);
    else execFileSync("screencapture", ["-x", file]);
  } catch (captureError) {
    console.error(captureError);
  }
  throw error;
} finally {
  clearTimeout(timer);
  site.close();
  site.closeAllConnections();
  unlinkSync(settings);
  quit();
}
