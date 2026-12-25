const { invoke } = window.__TAURI__.core;
const $ = (id) => document.getElementById(id);

const RETRY_FIRST_MS = 2000;
const RETRY_MAX_MS = 15000;
const PROBE_TIMEOUT_MS = 10000;
// 試連失敗這麼多次、但連接埠其實有開，就直接開網站看看。
const BLOCKED_PROBES = 3;

let attempt = 0;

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

async function connectUntilReady(server) {
  const current = ++attempt;
  $("settings").hidden = true;
  $("connecting").hidden = false;
  $("connecting-status").textContent = new URL(server).host;
  for (let wait = RETRY_FIRST_MS, failed = 0; ; wait = Math.min(wait * 1.5, RETRY_MAX_MS)) {
    let ready = await reachable(server);
    if (!ready) {
      failed += 1;
      ready = failed % BLOCKED_PROBES === 0 && await invoke("port_open");
    }
    if (current !== attempt) return;
    if (ready) return invoke("connect");
    $("connecting-status").textContent = `連不上 ${new URL(server).host}，會自動再試。請確認網路與網址。`;
    await new Promise((resolve) => setTimeout(resolve, wait));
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

async function start() {
  const settings = await invoke("get_settings");
  if (!settings.server || location.hash === "#settings") showSettings(settings);
  else await connectUntilReady(settings.server);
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
    $("settings-error").textContent = String(error);
  } finally {
    button.disabled = false;
  }
});
$("open-settings").addEventListener("click", async () => showSettings(await invoke("get_settings")));
addEventListener("hashchange", start);
start();
