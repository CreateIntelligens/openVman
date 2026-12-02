/**
 * 會戰進場頁（同事掃 QR 進來）：印好的 QR 固定指向這個網址，不經登入頁。
 * 經公開網域的 /openvman 子路徑時前面多一段 /openvman。規劃見 docs/plans/loadtest-battle.md。
 */
const LOADTEST_PATHS = new Set(["/loadtest", "/loadtest/", "/openvman/loadtest", "/openvman/loadtest/"])

export function isLoadtestPath(pathname: string): boolean {
  return LOADTEST_PATHS.has(pathname)
}
