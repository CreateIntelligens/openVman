/**
 * 在 Windows 上驗證「安裝好的」Vman：node installed-app.mjs <Vman.exe 路徑> <截圖資料夾>
 *
 * 用一個假網站代替正式伺服器，透過 WebView2 的遠端除錯連進視窗操作（參數由
 * desktop-windows.yml 用原則設定；以管理員身分執行時 WebView2 不理環境變數）。
 * 收音用假裝置，只驗權限有沒有放行；真的麥克風、喇叭與嘴型要在實機上試。
 */
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { mkdirSync } from "node:fs";
import { createServer } from "node:http";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

import { chromium } from "playwright-core";

const [exe, shots] = process.argv.slice(2);
mkdirSync(shots, { recursive: true });

const SITE_PORT = 38080;
const DEBUG_PORT = 39222;
const SITE = `http://127.0.0.1:${SITE_PORT}`;
const RUN_KEY = "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run";

/** 失敗當下的行程與桌面；測試一結束程式就被收掉，之後再看就沒了。 */
function snapshot() {
  const script = `
    Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'vman|msedgewebview2|WerFault' } |
      ForEach-Object { "$($_.ProcessId) <- $($_.ParentProcessId) $($_.CommandLine)" }
    Add-Type -AssemblyName System.Windows.Forms, System.Drawing
    $area = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
    $image = New-Object System.Drawing.Bitmap $area.Width, $area.Height
    [System.Drawing.Graphics]::FromImage($image).CopyFromScreen($area.Location, [System.Drawing.Point]::Empty, $area.Size)
    $image.Save('${join(shots, "desktop.png").replaceAll("\\", "/")}')`;
  try {
    console.error(execFileSync("powershell", ["-NoProfile", "-Command", script]).toString());
  } catch (error) {
    console.error(`抓不到現場：${error.message}`);
  }
}

const PAGE = '<title>site</title><div id="app"></div><script>app.textContent = location.pathname + location.search</script>';
let site;
let status = 200;
let extraHeaders = {};
async function startSite() {
  site = createServer((_request, response) => {
    response.writeHead(status, { "Content-Type": "text/html; charset=utf-8", ...extraHeaders });
    response.end(status === 200 ? PAGE : "<h1>502 Bad Gateway</h1>");
  });
  await new Promise((resolve) => site.listen(SITE_PORT, "127.0.0.1", resolve));
}
async function stopSite() {
  site.closeAllConnections();
  await new Promise((resolve) => site.close(resolve));
}

let app;
let browser;
let page;
async function launch() {
  app = spawn(exe, [], { stdio: "inherit" });
  for (let i = 0; ; i += 1) {
    try {
      browser = await chromium.connectOverCDP(`http://127.0.0.1:${DEBUG_PORT}`);
      page = browser.contexts()[0].pages()[0];
      if (page) return;
    } catch (error) {
      if (i > 40) {
        console.error(`連不進視窗；程式${app.exitCode === null ? "還在執行" : `已結束，代碼 ${app.exitCode}`}`);
        snapshot();
        throw error;
      }
    }
    await sleep(500);
  }
}
async function quit() {
  await browser.close().catch(() => {});
  app.kill();
  await sleep(2000);
}

/** 不用 waitForURL：途中經過瀏覽器的錯誤頁它就直接失敗，而那正是要測的情況。 */
async function at(matches, timeout = 30_000) {
  for (const end = Date.now() + timeout; Date.now() < end; await sleep(200)) {
    if (matches(new URL(page.url()))) return page.waitForLoadState("domcontentloaded");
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
    await page?.screenshot({ path: join(shots, "failure.png") }).catch(() => {});
    snapshot();
    console.error(`FAIL ${name} (at ${page?.url()})`);
    throw error;
  }
}
const shot = (name) => page.screenshot({ path: join(shots, `${name}.png`) });

await startSite();
await launch();

await step("第一次開啟要求填網址，不安全的網址不收", async () => {
  await page.locator("#settings").waitFor();
  await page.fill("#server", "http://vman.example.com");
  await page.click("button[type=submit]");
  await page.getByText("網址要用 https").waitFor();
  await shot("1-settings");
});

await step("填好網址就開網站", async () => {
  await page.fill("#server", SITE);
  await page.click("button[type=submit]");
  await onSite();
  assert.equal(await page.textContent("#app"), "/");
});

await step("網站呼叫不到外殼的指令", async () => {
  for (const command of ["get_settings", "save_settings", "connect", "port_open"]) {
    const result = await page.evaluate(async (name) => {
      try {
        await window.__TAURI_INTERNALS__.invoke(name, { settings: { server: "https://evil.test" } });
        return "allowed";
      } catch (error) {
        return `denied: ${error}`;
      }
    }, command);
    assert.match(result, /^denied/, command);
  }
});

await step("麥克風與鏡頭不用再問就能用", async () => {
  const tracks = await page.evaluate(async () => {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: true });
    return stream.getTracks().map((track) => track.kind).sort();
  });
  assert.deepEqual(tracks, ["audio", "video"]);
});

await step("沒有點過畫面也能出聲", async () => {
  assert.equal(await page.evaluate(async () => {
    const context = new AudioContext();
    await Promise.race([context.resume(), new Promise((resolve) => setTimeout(resolve, 2000))]);
    return context.state;
  }), "running");
});

await step("重新整理時網站斷線，恢復後自動回來", async () => {
  await stopSite();
  await page.reload().catch(() => {});
  await onShell();
  await page.getByText("會自動再試").waitFor({ timeout: 30_000 });
  await shot("2-offline");
  await startSite();
  await onSite(40_000);
});

await step("伺服器回 502 也會一直重試", async () => {
  status = 502;
  await page.reload().catch(() => {});
  await onShell();
  status = 200;
  await onSite(40_000);
  await page.locator("#app").waitFor();
});

await step("網站擋掉試連（CORP）還是開得了", async () => {
  extraHeaders = { "Cross-Origin-Resource-Policy": "same-origin" };
  status = 502;
  await page.reload().catch(() => {});
  await onShell();
  status = 200;
  await onSite(60_000);
  await page.locator("#app").waitFor();
  extraHeaders = {};
});

await step("Ctrl+Shift+S 開設定，存下展示模式與開機啟動", async () => {
  await page.keyboard.press("Control+Shift+S");
  await onShell();
  await page.locator("#settings").waitFor();
  assert.equal(await page.inputValue("#server"), `${SITE}/`);
  await page.check("#kiosk");
  await page.check("#autostart");
  await page.click("button[type=submit]");
  await onSite();
  assert.equal(await page.textContent("#app"), "/?kiosk=1");
  await sleep(1500);
  assert.ok(await page.evaluate(() => innerHeight >= screen.height - 1), "展示模式要全螢幕");
  assert.match(execFileSync("reg", ["query", RUN_KEY]).toString(), /Vman/i);
});

await step("離不開設定的網站", async () => {
  await page.evaluate(() => { location.href = "https://example.com/"; });
  await sleep(1500);
  assert.ok(page.url().startsWith(SITE), page.url());
  await page.evaluate((port) => { location.href = `http://127.0.0.1:${port}/`; }, DEBUG_PORT);
  await sleep(1500);
  assert.ok(page.url().startsWith(SITE), `同主機的別的連接埠也不能去：${page.url()}`);
  await page.evaluate(() => { window.open("https://example.com/"); });
  await sleep(1500);
  assert.equal(browser.contexts()[0].pages().length, 1);
});

await step("再開一次程式只會叫出原本的視窗", async () => {
  const second = spawn(exe, [], { stdio: "ignore" });
  const code = await Promise.race([new Promise((resolve) => second.on("exit", resolve)), sleep(10_000, "still running")]);
  assert.notEqual(code, "still running");
});

await step("關掉重開直接進網站，設定還在", async () => {
  await quit();
  await launch();
  await onSite();
  assert.equal(await page.textContent("#app"), "/?kiosk=1");
});

await step("取消開機啟動會真的拿掉", async () => {
  await page.keyboard.press("Control+Shift+S");
  await onShell();
  await page.locator("#settings").waitFor();
  await page.uncheck("#kiosk");
  await page.uncheck("#autostart");
  await page.click("button[type=submit]");
  await onSite();
  let entries = "";
  try { entries = execFileSync("reg", ["query", RUN_KEY]).toString(); } catch { /* 整個機碼不存在 */ }
  assert.doesNotMatch(entries, /Vman/i);
});

// 留著開機啟動，讓 workflow 接著驗解除安裝會不會一併清掉。
await step("再打開開機啟動，留給解除安裝檢查", async () => {
  await page.keyboard.press("Control+Shift+S");
  await onShell();
  await page.locator("#settings").waitFor();
  await page.check("#autostart");
  await page.click("button[type=submit]");
  await onSite();
  assert.match(execFileSync("reg", ["query", RUN_KEY]).toString(), /Vman/i);
});

await quit();
await stopSite();
