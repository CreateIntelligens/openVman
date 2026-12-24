# Avatar SDK

在本目錄執行 `pnpm install`、`pnpm test`，會先檢查型別並建置 `dist/openvman-avatar-sdk.js`，再執行測試。使用方式和宿主網站的 CORS、CSP 設定見[嵌入指南](../../docs/guides/avatar-embed/README.md)。

每頁初始化一次。預設使用 `runtime.ts` 與 `audio.ts`，不查詢人物設定。`init()` 的 `engines` 有寫 `v2` 時，`avatarAssets.ts` 才向 SDK 來源的 `GET /api/v1/public/avatar/mouth-engines` 讀取人物設定，傳入的嵌入金鑰只送到 SDK 來源。人物也設定為 `v2` 且有 `render_data.json.gz` 時，改由 `engineRuntime.ts` 載入 v2。影片和嘴型資料一起快取，音訊只交給引擎播放。v2 啟動失敗或載不起人物時退回原版，`audioOutput: "silent"` 一律走原版。

部署時 Avatar 前台建置會執行 `frontend/app/scripts/prepare-avatar-engine.mjs`。Admin nginx 把 `/static/sdk/engine/` 轉送至前台的 `/avatar-engine/`，保留模組的相對路徑。SDK 僅引用共用引擎的型別，執行時按需匯入 `core/index.mjs`。Worker 以 Blob 啟動，宿主須允許 `worker-src blob:`。
