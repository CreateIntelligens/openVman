/**
 * 網路搜尋暫停（2026-12-04）：原本的 2md 端點結果太差已撤掉，Brain 沒設端點就不提供工具。
 * 換到好用的搜尋服務、在 Brain 設好 URL2MD_BASE_URLS 後，改回 true 就會重新顯示「可用網路搜尋」。
 * 帳號與金鑰原本存的權限值不受影響。
 */
export const WEB_SEARCH_AVAILABLE = false;

/**
 * 知識庫「貼網址匯入」暫停（2026-12-04）：抓網頁走的也是撤掉的 2md 端點（CRAWLER_PROVIDER_URL）。
 * 換好服務並設定後改回 true。
 */
export const URL_IMPORT_AVAILABLE = false;
