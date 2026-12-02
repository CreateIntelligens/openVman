# 壓測頁搬回 openVman：會戰模式

狀態：Draft（2026-12-02）

## 目標

把 arwin-avatar-kiosk `loadtest` 分支的壓測頁搬回 openVman，改打 openVman 自己的接口（`/api/v1/chat/stream`、`/api/v1/tts/stream`、`/api/v1/ws`、`/api/v1/asr/stream`），回答兩件事：

1. 伺服器端：Backend、Brain、TTS 在 N 台同時用時的出聲時間與斷音（優先）。
2. 前台端：一台電腦能開幾個虛擬人、對嘴延遲多少（沿用 arwin `play.html` 的做法）。

「會戰」是偶爾辦一次的集體測試：管理員在後台打開，同事掃事先印好的 QR 直接進來，不用登入；測完管理員關掉。

## 進場（第一期）

照 arwin 上次的模式：一個固定網址，管理員測的時候打開、測完關掉，掃了直接進虛擬人畫面，不用登入。

- QR 內容固定為 `https://<公開網域>/openvman/loadtest`，已先產生（2026-12-02），不含任何秘密：repo 是公開的，網址本身不保密。
- 安全靠開關：會戰預設關閉，關著時頁面只顯示「目前沒有進行中的會戰」；開著時任何人掃了都能進，只能用測試專案、只能問答與回報。
- 前台 nginx 要加 `location = /loadtest`（同 `/login`，回 `index.html`），否則這個網址是 404。印出去之前在正式站實測一次。

| 路徑 | 誰用 | 用途 |
|---|---|---|
| `/admin/loadtest` | 管理員 | 會戰開關、選測試專案、顯示 QR、加入人數 |
| `/loadtest` | 同事掃 QR | 呼叫 join，拿到本場 cookie 後在同一頁開始問答 |
| `POST /api/v1/loadtest/join` | 前台 | 會戰開著才核發本場 cookie；列入 middleware 的公開路徑 |
| `GET/POST /api/v1/loadtest/battle` | 管理員 | 讀取狀態、開始（帶 project_id）、結束 |
| `POST /api/v1/loadtest/report` | `/loadtest` 頁 | fps、出聲→嘴動、收到→出聲等 |

實作要點：

- 開始會戰時建一批臨時帳號（一批固定 5 個，只授權測試專案），當下就 `activate`，join 只簽 token、不寫 auth DB（一百支手機同時掃不會變成一百個寫入交易）。join 輪流分配 5 個帳號，分散 Brain 的每帳號限流。
- 結束會戰時撤銷這批（停用帳號、token 全失效），並刪掉這場在測試專案留下的對話；這批已在帳號頁被撤銷時也要能正常結束。
- 會戰狀態存在 auth DB（所有 backend process 共用）。
- join 會覆蓋 `openvman_session`：已經登入的人（例如管理員自己）掃了，先提示會登出原帳號，確認後才換。
- 本場身分共用偏好設定，`/loadtest` 頁不提供設定；每個請求都明確帶會戰的 `project_id`。

## 灌量（loadgen）

- 獨立容器，compose profile `loadtest`，平常不啟動；只在內部網路，由 Backend 呼叫。
- 照真人節奏：問一題、照正常速度聽完、停 2–3 秒再問。一級一級加，超過失敗率或錯誤門檻自動停；同時只跑一輪。
- 可選上游用假的（`scripts/experiments/brain-worker-split` 的假 LLM／假 TTS，只量我們自己）或真的（花 Gemini／TTS 費用，開始前要確認）。
- 主機資源看既有的 Prometheus／Grafana，不另做每秒取樣。

## 分期

0. 路由骨架（2026-12-02 完成）：後台 `/admin/loadtest`（會戰、歷史兩個分頁，admin／ROOT 才看得到）、前台 `/loadtest`（不經登入頁，先固定顯示「沒有進行中的會戰」）、前台 nginx 的 `location = /loadtest`。頁面內容與 API 留給接手的前端補。
1. 進場：後台會戰開關與 QR、`/loadtest` 免登入進場、單一視窗問答與回報。上線前做零脈絡審查（未登入就能拿到 session 的公開接口）。
2. 多視窗（固定 N 個、自動找上限）與即時加入名單。
3. loadgen 容器與灌量控制、歷史結果。

## 待決

- 測試專案用哪一個（沿用既有的測試專案，或另開一個只給會戰用的專案）。
