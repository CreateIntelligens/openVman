const { invoke } = window.__TAURI__.core;
const $ = (id) => document.getElementById(id);

const RETRY_FIRST_MS = 2000;
const RETRY_MAX_MS = 15000;
const PROBE_TIMEOUT_MS = 10000;
// 試連失敗這麼多次、但連接埠其實有開，就直接開網站看看。
const BLOCKED_PROBES = 3;

// 手機沒有快速鍵，開啟時停一下，才有機會按「設定」改網址。
const MOBILE_PAUSE_MS = 2000;
// 導覽送出後還留在這頁，就是沒開成（Safari 核心不會跳錯誤頁）。
const NAVIGATION_MS = 15000;

// 網站剛剛開得到卻是壞的（例如 502），隔這麼久再試，畫面才不會一直來回閃。
const LOST_PAUSE_MS = 10000;

const pause = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

let attempt = 0;
let mobile = false;

/**
 * 用瀏覽器自己的網路試連：代理、憑證都跟真的開網站時一樣。看不到內容，只看連不連得上。
 * 網站若加上 Cross-Origin-Resource-Policy，這種試連會被擋，但網站照樣開得了，所以失敗不能當定論。
 */
async function reachable(server) {
  try {
    await fetch(server, { mode: "no-cors", cache: "no-store", signal: AbortSignal.timeout(PROBE_TIMEOUT_MS) });
    return true;
  } catch {
    return false;
  }
}

async function connectUntilReady(server, lost) {
  const current = ++attempt;
  $("settings").hidden = true;
  $("connecting").hidden = false;
  const { host } = new URL(server);
  $("connecting-status").textContent = lost ? `${host} 暫時打不開，會自動再試。` : host;
  if (lost) await pause(LOST_PAUSE_MS);
  else if (mobile) await pause(MOBILE_PAUSE_MS);
  if (current !== attempt) return;
  for (let wait = RETRY_FIRST_MS, failed = 0; ; wait = Math.min(wait * 1.5, RETRY_MAX_MS)) {
    let ready = await reachable(server);
    if (!ready) {
      failed += 1;
      ready = failed % BLOCKED_PROBES === 0 && await invoke("port_open");
    }
    if (current !== attempt) return;
    if (ready) {
      await invoke("connect");
      await pause(NAVIGATION_MS);
      if (current !== attempt) return;
    }
    $("connecting-status").textContent = `連不上 ${host}，會自動再試。請確認網路與網址。`;
    await pause(wait);
    if (current !== attempt) return;
  }
}

function showSettings(settings) {
  attempt += 1;
  $("connecting").hidden = true;
  $("settings").hidden = false;
  $("settings-error").textContent = "";
  $("server").value = settings.server;
  $("kiosk").checked = settings.kiosk;
  $("autostart").checked = settings.autostart;
  $("server").focus();
}

function showError(error) {
  $("settings-error").textContent = String(error);
}

async function start() {
  const { settings, mobile: onPhone } = await invoke("get_settings");
  mobile = onPhone;
  document.body.classList.toggle("mobile", mobile);
  if (!settings.server || location.hash === "#settings") showSettings(settings);
  else {
    connectUntilReady(settings.server, location.hash === "#lost").catch((error) => {
      // 錯誤訊息在設定頁上，停在連線頁會看不到。
      showSettings(settings);
      showError(error);
    });
  }
}

$("settings").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  $("settings-error").textContent = "";
  try {
    await invoke("save_settings", {
      settings: {
        server: $("server").value,
        kiosk: $("kiosk").checked,
        autostart: $("autostart").checked,
      },
    });
    history.replaceState(null, "", location.pathname);
    await start();
  } catch (error) {
    showError(error);
  } finally {
    button.disabled = false;
  }
});
$("open-settings").addEventListener("click", async () => showSettings((await invoke("get_settings")).settings));
addEventListener("hashchange", start);
start();
