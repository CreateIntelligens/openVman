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
mkdirSync(shots, { recursive: true });

const adb = (...args) => execFileSync("adb", args, { maxBuffer: 64 * 1024 * 1024 });
const shot = (name) => writeFileSync(join(shots, `${name}.png`), adb("exec-out", "screencap", "-p"));

let device;
let page;
async function launch() {
  adb("shell", "am", "force-stop", APP);
  adb("shell", "monkey", "-p", APP, "-c", "android.intent.category.LAUNCHER", "1");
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
    await run();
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
[device] = await _android.devices();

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
await step("沒有點過畫面也能出聲", async () => {
  assert.equal(await page.evaluate(async () => {
    const context = new AudioContext();
    await Promise.race([context.resume(), new Promise((resolve) => setTimeout(resolve, 2000))]);
    return context.state;
  }), "running");
});
await step("離不開設定的網站", async () => {
  await page.evaluate(() => { location.href = "https://example.com/"; });
  await sleep(2000);
  assert.ok(page.url().startsWith(SITE), page.url());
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
  await launch();
  await page.click("#open-settings", { timeout: 10_000 });
  await page.locator("#settings").waitFor();
  assert.equal(await page.inputValue("#server"), `${SITE}/`);
  await launch();
  await onSite();
});

await device.close();
await site.stop();
