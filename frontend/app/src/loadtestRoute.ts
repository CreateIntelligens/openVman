/**
 * 壓測時暫時開放給同事：掃印好的 QR 進 /loadtest，開的是同一個官方前台，只是不經登入、藏掉測試用不到的東西。
 * /loadtest/host 是主持人的開關頁，要用管理員帳號登入。經公開網域的 /openvman 子路徑時前面多一段 /openvman。
 * 規劃見 docs/plans/loadtest.md。
 */
const PUBLIC_PREFIX = "/openvman"

export function publicPrefix(pathname: string): string {
  return pathname === PUBLIC_PREFIX || pathname.startsWith(`${PUBLIC_PREFIX}/`)
    ? PUBLIC_PREFIX
    : ""
}

function withoutPublicPrefix(pathname: string): string {
  const path = pathname.slice(publicPrefix(pathname).length)
  return path.length > 1 && path.endsWith("/") ? path.slice(0, -1) : path
}

export function isLoadtestPath(pathname: string): boolean {
  return withoutPublicPrefix(pathname) === "/loadtest"
}

export function isLoadtestHostPath(pathname: string): boolean {
  return withoutPublicPrefix(pathname) === "/loadtest/host"
}
