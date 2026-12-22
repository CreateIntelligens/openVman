# 人物嘴型引擎切換（原版／實驗）

狀態：Draft。

## 目標

把 `experiment/avatar-source-decoupling` 的自產嘴型引擎以「實驗」選項併入，原版引擎維持預設且行為不變。使用者 2026-12-11 決定：切換放在每個人物；只要不影響原本就可以。PM 尚未看過兩者差異，本分支做到可展示為止，不自行合併 dev／main，也不替正式站人物產生 v2 素材。

## 設計

| 層 | 原版（預設） | 實驗 |
|---|---|---|
| 產製 | `combined_data.json.gz`（v1）照舊，後台轉換工作完全不變 | 手動從人物的 `01.webm` 追蹤出 `render_data.json.gz`（`openvman.render.v2`）；追蹤約與整個轉換一樣久，所以不放進預設工作 |
| Backend | 角色資料與路由不變 | `meta.json` 加 `mouth_engine`（`original`／`experimental`，缺省為 `original`）；新增 `GET /api/v1/avatar/mouth-engines` 回各人物的 `has_render_data`、`mouth_engine`（既有端點的路徑、請求與回應格式一個欄位都不動，由 `test_existing_responses_keep_their_original_fields` 守住）；沒有 sidecar 時拒絕設成 `experimental`；sidecar 走與 `combined_data` 相同的受保護靜態路由 |
| 前台 Vue | 舊 runtime、`#canvas_video`、`PcmScheduler` 照舊 | 人物設成實驗且有 sidecar 時，動態載入共用引擎，畫在另一個 canvas；這段對話的 PCM 交給引擎自己排程 |
| Admin | — | 角色列表加嘴型引擎選單，沒有 sidecar 時停用；「試用」走 Vue，自動套用 |
| SDK（嵌入客戶網頁） | 照舊 | 初始化時查詢公開嘴型端點，依人物按需載入 v2，由引擎播放 PCM |

舊人物要用實驗引擎，必須先從自己的 `01.webm` 產生 sidecar（產製 CLI 提供只產 sidecar 的指令），不重寫影片或 `combined_data`。

## 「不影響原本」的驗證

- 原版 runtime、v1 產製與既有測試檔對 `origin/main` 只有新增、沒有修改；main 既有測試不改一行就通過。
- 同一支影片經 main 與本分支產製，`01.webm` 逐格解碼相同、解密後的 v1 資料相同。
- dev 環境開關關閉時，網路紀錄沒有任何引擎資源請求。

## 不在本階段

- 替正式站人物產生 sidecar、切換任何正式人物。
- 手機與 kiosk 實機量測。

## 進度（2026-12-11）

已在 `feat/avatar-engine-toggle`（從 main 開的 worktree）完成實作，尚未 commit、尚未進 dev。

已驗證：

- main 既有測試不改一行全過：Backend avatar 96、產製 50、前台 547、Admin avatar 元件；新增測試 Backend 17、產製 2、前台 6、Admin 3、共用引擎 87。
- 同一支影片（local_05）分別用 main 與本分支的產製程式跑：影片逐格解碼完全相同，`combined_data` 解密後（除每次隨機的 uid）完全相同；`01.webm` 檔頭只差隨機 segment ID，main 自己跑兩次也一樣。加 `--render-data` 時另外產出 250 格的 `render_data.json.gz`，多花約 2 分鐘（同一支 10 秒影片的原本轉換約 1.5 分鐘）；最長 60 秒的來源接倒放可到 3000 格，會超過 30 分鐘的工作時限，所以預設工作不產生。
- 前台建置後實驗引擎是獨立的延遲載入程式塊，主程式只在有人物切到實驗時才 `import()` 它。

尚未做：

- dev 環境端到端（開關關閉時無引擎請求、切到實驗後實際對話出聲與嘴型、切回原版）。依流程要先 squash 進 dev 才能跑。
- 手機與 kiosk 實機。
