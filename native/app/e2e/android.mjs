/**
 * 在 Android 模擬器上驗證 App：node android.mjs <x86_64 的 APK> <截圖資料夾>
 * 真的麥克風、喇叭、嘴型與效能要在實機上試。
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

import { _android } from "playwright-core";

import { SITE, site } from "./fake-site.mjs";

const [apk, shots] = process.argv.slice(2);
const APP = "com.createintelligens.vman";
const DEVTOOLS_PORT = 39223;
const STEP_MS = 180_000;
mkdirSync(shots, { recursive: true });

const adb = (...args) => execFileSync("adb", args, { maxBuffer: 64 * 1024 * 1024, timeout: 120_000 });
const shot = (name) => writeFileSync(join(shots, `${name}.png`), adb("exec-out", "screencap", "-p"));

let device;
let page;
const within = (promise, ms, what) => Promise.race([
  promise,
  sleep(ms, null, { ref: false }).then(() => { throw new Error(`${what}沒有在 ${ms / 1000} 秒內做完`); }),
]);
/**
 * 等網頁真的開了網址。App 剛啟動、網頁的行程還沒起來就接上去，會收到「網頁當掉」的假訊號，
 * Playwright 從此一直等，重接也沒用。
 */
async function pageOpened() {
  for (const end = Date.now() + 60_000; Date.now() < end; await sleep(500)) {
    try {
      const pid = adb("shell", "pidof", APP).toString().trim();
      adb("forward", `tcp:${DEVTOOLS_PORT}`, `localabstract:webview_devtools_remote_${pid}`);
      const targets = await (await fetch(`http://127.0.0.1:${DEVTOOLS_PORT}/json`, { signal: AbortSignal.timeout(3000) })).json();
      if (targets.some((target) => target.url.startsWith("http"))) return;
    } catch {
      // App 還沒起來。
    }
  }
  throw new Error("App 開了 60 秒還沒有網頁");
}
async function launch() {
  // 重開前的連線會一直給舊畫面，每次都重新連。
  await device?.close();
  adb("shell", "am", "force-stop", APP);
  adb("shell", "monkey", "-p", APP, "-c", "android.intent.category.LAUNCHER", "1");
  await pageOpened();
  [device] = await _android.devices();
  const view = await device.webView({ pkg: APP }, { timeout: 60_000 });
  page = await view.page();
}
async function at(matches, timeout = 40_000) {
  for (const end = Date.now() + timeout; Date.now() < end; await sleep(200)) {
    if (matches(new URL(page.url()))) return;
  }
  throw new Error(`等了 ${timeout / 1000} 秒還沒到，停在 ${page.url()}`);
}
const onSite = (timeout) => at((url) => url.origin === SITE, timeout);
const onShell = (timeout) => at((url) => url.hostname === "tauri.localhost", timeout);
async function step(name, run) {
  try {
    // 要自己設時限，不然卡住時整個工作會等到逾時，連紀錄都看不到。
    await within(run(), STEP_MS, "這一步");
    console.log(`ok   ${name}`);
  } catch (error) {
    shot("failure");
    console.error(adb("logcat", "-d", "-t", "200", "*:W").toString().split("\n").filter((line) => /vman|chromium|AndroidRuntime|RustStdout/i.test(line)).join("\n"));
    console.error(`FAIL ${name} (at ${page?.url()})`);
    throw error;
  }
}

await site.start();
adb("install", "-r", apk);
adb("reverse", "tcp:38080", "tcp:38080");
adb("shell", "pm", "grant", APP, "android.permission.RECORD_AUDIO");
adb("shell", "pm", "grant", APP, "android.permission.CAMERA");
await step("第一次開啟要求填網址，只顯示手機用得到的選項", async () => {
  await launch();
  await page.locator("#settings").waitFor();
  assert.equal(await page.locator("#autostart").isVisible(), false);
  assert.equal(await page.locator(".mobile-only").isVisible(), true);
  shot("android-1-settings");
});
await step("填好網址就開網站，展示模式帶 kiosk=1", async () => {
  await page.fill("#server", SITE);
  await page.check("#kiosk");
  await page.click("button[type=submit]");
  await onSite();
  assert.equal(await page.textContent("#app"), "/?kiosk=1");
});
await step("沒有點過畫面也能出聲", async () => {
  assert.equal(await page.evaluate(() => window.soundWithoutTap), "running");
});
await step("系統列不蓋住網頁，鍵盤彈出時網頁會讓位", async () => {
  const [, width, height] = adb("shell", "wm", "size").toString().match(/(\d+)x(\d+)/).map(Number);
  const visible = () => page.evaluate(() => [innerWidth * devicePixelRatio, innerHeight * devicePixelRatio]);
  const [pageWidth, pageHeight] = await visible();
  assert.ok(Math.abs(pageWidth - width) < 4, `寬 ${pageWidth}／${width}`);
  assert.ok(pageHeight < height - 60, `網頁高 ${pageHeight}，螢幕高 ${height}，沒有讓出系統列`);
  shot("android-3-site");
  // 要真的點到輸入框，系統才會叫出鍵盤。輸入框佔大半個畫面，點正中間一定點得到，不必換算系統列的高度。
  await page.evaluate(() => { document.body.insertAdjacentHTML("beforeend", '<textarea id="typing" style="position:fixed;inset:20% 0 0;width:100%;height:80%;box-sizing:border-box"></textarea>'); });
  const tapInput = () => adb("shell", "input", "tap", String(Math.round(width / 2)), String(Math.round(height / 2)));
  // 剛開機的模擬器很忙：第一次叫出鍵盤要好幾秒，點擊也可能被系統的視窗吃掉，沒點到就再點。
  let typing = pageHeight;
  for (const end = Date.now() + 40_000; Date.now() < end && typing >= pageHeight - 300; await sleep(1000)) {
    if (await page.evaluate(() => document.activeElement.id !== "typing")) tapInput();
    [, typing] = await visible();
  }
  shot("android-4-keyboard");
  if (typing >= pageHeight - 300) {
    const focus = await page.evaluate(() => document.activeElement.id);
    const windows = adb("shell", "dumpsys", "window").toString().match(/mCurrentFocus=.*|imeInputTarget.*|mInputShown=.*/g);
    throw new Error(`鍵盤彈出後網頁高還是 ${typing}（原本 ${pageHeight}），點到的是「${focus}」，視窗 ${windows}`);
  }
  adb("shell", "input", "keyevent", "4");
  await sleep(1000);
});
await step("網站呼叫不到外殼的指令", async () => {
  for (const command of ["get_settings", "save_settings", "connect", "port_open"]) {
    const result = await page.evaluate((name) => window.__TAURI_INTERNALS__.invoke(name, { settings: {} })
      .then(() => "allowed", (error) => `denied: ${error}`), command);
    assert.match(result, /^denied/, command);
  }
});
await step("給過權限後，麥克風直接能用", async () => {
  assert.equal(await page.evaluate(async () => {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    return stream.getAudioTracks().length;
  }), 1);
});
await step("離不開設定的網站", async () => {
  await page.evaluate(() => { location.href = "https://example.com/"; });
  await sleep(2000);
  assert.ok(page.url().startsWith(SITE), page.url());
});
await step("新分頁的連結不會把 App 換成那一頁", async () => {
  await page.evaluate(() => {
    document.body.insertAdjacentHTML("beforeend", '<a id="outside" target="_blank" href="/other">other</a>');
    document.getElementById("outside").click();
  });
  await sleep(2000);
  assert.equal(page.url(), `${SITE}/?kiosk=1`);
  await page.evaluate(() => { window.open("/?kiosk=1&same", "_self"); });
  await at((url) => url.search === "?kiosk=1&same");
});
await step("網站斷線後重新整理，恢復會自動回來", async () => {
  await site.stop();
  await page.reload().catch(() => {});
  await onShell();
  await page.getByText("會自動再試").waitFor({ timeout: 40_000 });
  shot("android-2-offline");
  await site.start();
  await onSite(60_000);
});
await step("關掉重開直接進網站；開啟時可以按設定改網址", async () => {
  // 測試工具連上時那兩秒可能已經過了，先關掉網站讓它停在連線頁。
  await site.stop();
  await launch();
  await page.click("#open-settings", { timeout: 10_000 });
  await page.locator("#settings").waitFor();
  assert.equal(await page.inputValue("#server"), `${SITE}/`);
  await site.start();
  await launch();
  await onSite();
});

// 裝置的連線會讓程式一直不結束，測完就直接離開。
process.exit(0);
