/**
 * 用安裝好的 Vman 對真的網站跑一輪對話（要在有喇叭與麥克風的 Windows 上跑，會發出聲音）：
 *
 *   VMAN_SESSION_TOKEN=<測試帳號的短期權杖> node real-site.mjs <程式> <網站> <提問錄音.wav> <截圖資料夾>
 *
 * 不要用系統管理員身分執行：WebView2 會不理下面設定除錯埠的環境變數。
 * 第一段用錄音當麥克風，結果可重複；第二段用真的麥克風與喇叭。
 */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdirSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

import { chromium } from "playwright-core";

const [exe, site, recording, shots] = process.argv.slice(2);
const token = process.env.VMAN_SESSION_TOKEN;
assert.ok(exe && site && recording && shots && token, "參數或 VMAN_SESSION_TOKEN 沒給齊");
mkdirSync(shots, { recursive: true });

const DEBUG_PORT = 39222;
// 沒有 Windows 時可以拿一般 Chrome 先驗這支腳本。
const plainChrome = /chrome/i.test(exe);
const chromeProfile = plainChrome ? mkdtempSync(join(tmpdir(), "vman-real-")) : "";
let app;
let browser;
let page;
let failures = 0;

async function launch(flags) {
  const debug = [`--remote-debugging-port=${DEBUG_PORT}`, ...flags];
  app = plainChrome
    ? spawn(exe, [...debug, `--user-data-dir=${chromeProfile}`, "--no-first-run", "--headless=new",
      "--use-fake-ui-for-media-stream", "--autoplay-policy=no-user-gesture-required", site])
    : spawn(exe, [], { env: { ...process.env, WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: debug.join(" ") } });
  for (let i = 0; !page; i += 1) {
    await sleep(500);
    try {
      browser = await chromium.connectOverCDP(`http://127.0.0.1:${DEBUG_PORT}`);
      page = browser.contexts()[0].pages().find((candidate) => /^http/.test(candidate.url()));
    } catch (error) {
      if (i > 40) throw error;
    }
  }
  // 記下網頁實際排進播放的聲音長度。
  await page.addInitScript(() => {
    window.heardSeconds = 0;
    const start = AudioBufferSourceNode.prototype.start;
    AudioBufferSourceNode.prototype.start = function (...args) {
      window.heardSeconds += this.buffer?.duration ?? 0;
      return start.apply(this, args);
    };
  });
}

async function quit() {
  await browser.close().catch(() => {});
  app.kill();
  page = undefined;
  await sleep(2500);
}

async function step(name, run) {
  try {
    const detail = await run();
    console.log(`ok   ${name}${detail ? `：${detail}` : ""}`);
  } catch (error) {
    failures += 1;
    await page?.screenshot({ path: join(shots, `failure-${failures}.png`) }).catch(() => {});
    console.log(`FAIL ${name}：${String(error.message).split("\n")[0]}`);
  }
}
const shot = (name) => page.screenshot({ path: join(shots, `${name}.png`) });

async function openSite() {
  if (!plainChrome && new URL(page.url()).hostname === "tauri.localhost") {
    await page.locator("#settings, #connecting").locator("visible=true").first().waitFor();
    if (await page.locator("#settings").isVisible()) {
      await page.fill("#server", site);
      await page.click("button[type=submit]");
    }
  }
  for (let i = 0; new URL(page.url()).host !== new URL(site).host; i += 1) {
    if (i > 100) throw new Error(`停在 ${page.url()}`);
    await sleep(300);
  }
  await page.waitForLoadState("domcontentloaded");
}

async function ready() {
  await page.reload();
  await page.locator(".chat-input-bar input:enabled").waitFor({ timeout: 40_000 });
  await page.waitForFunction(() => window.characterVideo?.currentTime > 0 || document.querySelector("canvas[data-mouth-engine=v2]"), null, { timeout: 40_000 });
  await sleep(2000);
}

/** 嘴巴那塊畫面每格平均變了多少；說話時要明顯比待機大。位置以測試帳號預設的人物（0616）為準。 */
const motion = (milliseconds) => page.evaluate(async (duration) => {
  const source = document.querySelector("canvas.avatar-display:not(.avatar-display--off)");
  const small = Object.assign(document.createElement("canvas"), { width: 96, height: 96 });
  const context = small.getContext("2d", { willReadFrequently: true });
  let previous;
  let total = 0;
  let frames = 0;
  const end = performance.now() + duration;
  while (performance.now() < end) {
    await new Promise(requestAnimationFrame);
    frames += 1;
    if (frames % 3) continue;
    context.drawImage(source, source.width * 0.43, source.height * 0.27, source.width * 0.14, source.height * 0.07, 0, 0, 96, 96);
    const pixels = context.getImageData(0, 0, 96, 96).data;
    if (previous) {
      let difference = 0;
      for (let i = 0; i < pixels.length; i += 4) difference += Math.abs(pixels[i] - previous[i]);
      total += difference / (96 * 96);
    }
    previous = pixels;
  }
  return { fps: Math.round(frames / (duration / 1000)), motion: total / Math.max(1, frames / 3) };
}, milliseconds);

const answers = () => page.locator(".chat-msg.ai:not(.thinking)").count();

async function hearAnswer(before, askedAt) {
  await page.waitForFunction((count) => document.querySelectorAll(".chat-msg.ai:not(.thinking)").length > count, before, { timeout: 60_000 });
  await page.waitForFunction(() => window.heardSeconds > 0.3, null, { timeout: 30_000 });
  return ((Date.now() - askedAt) / 1000).toFixed(1);
}
const finished = () => page.locator('.chat-input-bar:not([data-action="stop"])').waitFor({ timeout: 90_000 });

console.log("== 第一段：用錄音當麥克風");
await launch(["--use-fake-device-for-media-stream", `--use-file-for-fake-audio-capture=${resolve(recording)}%noloop`]);
await step("開得了真的網站", async () => { await openSite(); await shot("1-login"); return new URL(page.url()).pathname; });
await step("登入後人物與輸入列就緒", async () => {
  await browser.contexts()[0].addCookies([{ name: "openvman_session", value: token, url: site, expires: Date.now() / 1000 + 900 }]);
  await ready();
  await shot("2-ready");
});
await step("打字問一題，有文字、有聲音、嘴會動", async () => {
  const idle = await motion(2500);
  const before = await answers();
  await page.fill(".chat-input-bar input", "請介紹你們公司");
  const askedAt = Date.now();
  await page.press(".chat-input-bar input", "Enter");
  const seconds = await hearAnswer(before, askedAt);
  await sleep(600);
  const talking = await motion(2500);
  await shot("3-talking");
  await finished();
  const heard = await page.evaluate(() => window.heardSeconds);
  assert.ok(heard > 1.5, `只播了 ${heard} 秒`);
  assert.ok(talking.motion > idle.motion * 1.3, `說話 ${talking.motion.toFixed(2)}，待機 ${idle.motion.toFixed(2)}`);
  return `${seconds} 秒開口，播 ${heard.toFixed(1)} 秒，每秒 ${talking.fps} 格，畫面變化 待機 ${idle.motion.toFixed(2)}／說話 ${talking.motion.toFixed(2)}`;
});
await step("用說的問一題", async () => {
  await ready();
  const before = await answers();
  const askedAt = Date.now();
  await page.click(".asr-btn");
  await page.locator(".chat-msg.user").first().waitFor({ timeout: 45_000 });
  const heard = (await page.locator(".chat-msg.user .chat-text").first().textContent()).trim();
  await hearAnswer(before, askedAt);
  await shot("4-voice");
  if (await page.locator(".asr-btn--active").count()) await page.click(".asr-btn").catch(() => {});
  return `聽成「${heard}」`;
});
if (!plainChrome) await step("網站的全螢幕按鈕有效", async () => {
  await page.locator("#control-menu").getByLabel("全螢幕", { exact: true }).click();
  await sleep(1500);
  const full = await page.evaluate(() => [Boolean(document.fullscreenElement), innerHeight, screen.height]);
  await shot("5-fullscreen");
  await page.evaluate(() => document.exitFullscreen().catch(() => {}));
  assert.ok(full[0] && full[1] >= full[2] - 1, `fullscreen=${full}`);
});
await quit();

console.log("== 第二段：真的麥克風與喇叭");
await launch([]);
await step("重開後不用再登入", async () => {
  await openSite();
  await page.locator(".chat-input-bar input:enabled").waitFor({ timeout: 40_000 });
});
await step("真的麥克風收得到聲音，也聽得到喇叭", async () => {
  await ready();
  await page.evaluate(async () => {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false },
    });
    const context = new AudioContext();
    const meter = context.createAnalyser();
    context.createMediaStreamSource(stream).connect(meter);
    const samples = new Float32Array(meter.fftSize);
    window.microphone = stream.getAudioTracks()[0].label;
    window.loudness = async (duration) => {
      const levels = [];
      for (const end = performance.now() + duration; performance.now() < end;) {
        await new Promise((next) => setTimeout(next, 50));
        meter.getFloatTimeDomainData(samples);
        levels.push(Math.sqrt(samples.reduce((sum, value) => sum + value * value, 0) / samples.length));
      }
      return levels.sort((a, b) => a - b)[Math.floor(levels.length * 0.75)];
    };
  });
  const quiet = await page.evaluate(() => window.loudness(2500));
  const before = await answers();
  await page.fill(".chat-input-bar input", "請用三句話介紹你們的產品");
  const askedAt = Date.now();
  await page.press(".chat-input-bar input", "Enter");
  await hearAnswer(before, askedAt);
  await sleep(500);
  const speaking = await page.evaluate(() => window.loudness(3000));
  const label = await page.evaluate(() => window.microphone);
  await finished();
  const detail = `${label}，安靜 ${quiet.toExponential(1)}，虛擬人說話時 ${speaking.toExponential(1)}`;
  assert.ok(speaking > 0, `麥克風完全沒有訊號（${detail}）`);
  assert.ok(speaking > quiet * 1.5, `麥克風開得起來，但沒聽到喇叭，可能是靜音或用耳機（${detail}）`);
  return detail;
});
await quit();
console.log(failures ? `\n${failures} 項沒過` : "\n全部通過");
process.exitCode = failures ? 1 : 0;
