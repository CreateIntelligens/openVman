import { computed, ref } from "vue";
import { useAuth } from "./useAuth";

/**
 * 訪客模式（展示機台）：藏起設定與登出，避免來賓改到專案、角色或引擎把機台弄壞。
 *
 * 三種進入方式，任一成立就是訪客模式：
 * - 帳號在後台被勾成「展示機台」：用這個帳號登入一律是訪客模式，關不掉。
 * - 這台裝置在控制列按「展示模式」：記在 localStorage，關掉瀏覽器重開還在，
 *   展示機台常整台重開，只記在分頁裡會掉。
 * - 網址帶 ?kiosk=1，給固定開同一個網址的機台用：只在網址還帶著時生效，不記住，
 *   看網址就知道是不是展示模式。2026-12-14 以前 ?kiosk=1 會寫進 localStorage，
 *   那些舊紀錄照樣生效（現場機台可能靠它），解鎖一次才清掉。?kiosk=0 清掉紀錄。
 *
 * 現場人員長按標題 3 秒、輸入這個帳號的密碼：裝置上開的訪客模式直接結束，
 * 網址上的 ?kiosk=1 一併拿掉，網址與畫面才一致；帳號固定的關不掉，只暫時叫出
 * 設定與登出，重新整理又藏起來。
 * 整頁共用一份狀態：設定鈕在 App、登出鈕在 Root，解鎖要兩邊一起生效。
 */

const STORAGE_KEY = "openvman.kiosk";
export const UNLOCK_HOLD_MS = 3000;

/** 網址上的 kiosk 參數：true／false，沒帶就是 null。 */
export function urlKioskParam(search: string): boolean | null {
  const value = new URLSearchParams(search).get("kiosk");
  return value === null ? null : value !== "0" && value !== "false";
}

export function readKioskFlag(search: string, stored: string | null): boolean {
  return urlKioskParam(search) ?? stored === "1";
}

/** 結束展示模式時把網址上的 kiosk 參數拿掉，重新整理才不會又回去。 */
export function urlWithoutKiosk(href: string): string | null {
  const url = new URL(href);
  if (!url.searchParams.has("kiosk")) return null;
  url.searchParams.delete("kiosk");
  return url.toString();
}

function dropKioskFromUrl(): void {
  try {
    const next = urlWithoutKiosk(window.location.href);
    if (next) window.history.replaceState(window.history.state, "", next);
  } catch {
    // 拿不掉只是重新整理後會再回到展示模式，不影響這次解鎖。
  }
}

function storedFlag(): string | null {
  try {
    return localStorage.getItem(STORAGE_KEY);
  } catch {
    return null;
  }
}

function rememberFlag(kiosk: boolean): void {
  try {
    if (kiosk) localStorage.setItem(STORAGE_KEY, "1");
    else localStorage.removeItem(STORAGE_KEY);
  } catch {
    // 私密視窗等情況存不了：只影響重開後要不要再設定一次。
  }
}

function createVisitorMode() {
  const { account } = useAuth();
  const deviceKiosk = ref(readKioskFlag(window.location.search, storedFlag()));
  if (urlKioskParam(window.location.search) === false) rememberFlag(false);
  const accountKiosk = computed(() => Boolean(account.value?.kiosk));
  const kiosk = computed(() => accountKiosk.value || deviceKiosk.value);
  const loadtest = computed(() => Boolean(account.value?.loadtest));
  const unlocked = ref(false);

  /** 設定視窗顯示哪一種：可以開啟，或帳號固定（不能從這台關）；解鎖對話框也靠它決定說明文字。 */
  const kioskSource = computed<"off" | "device" | "account">(() => {
    if (accountKiosk.value) return "account";
    return deviceKiosk.value ? "device" : "off";
  });

  function unlock(): void {
    if (loadtest.value) return;
    if (accountKiosk.value) {
      unlocked.value = true;
      return;
    }
    deviceKiosk.value = false;
    rememberFlag(false);
    dropKioskFromUrl();
  }

  function enterDeviceKiosk(): void {
    deviceKiosk.value = true;
    rememberFlag(true);
    unlocked.value = false;
  }

  const settingsVisible = computed(() => !loadtest.value && (!kiosk.value || unlocked.value));

  return { kiosk, loadtest, kioskSource, settingsVisible, unlock, enterDeviceKiosk };
}

let shared: ReturnType<typeof createVisitorMode> | null = null;

export function useVisitorMode() {
  shared ??= createVisitorMode();
  return shared;
}
