# 壓測：暫時開放官方前台給同事測

狀態：Draft（2026-12-02）

## 目標

把 arwin-avatar-kiosk `loadtest` 分支的壓測搬回 openVman。不另做一份壓測頁：同事掃 QR 進來用的就是**原本的官方前台**（`frontend/app` 的 `App.vue`），只是為了方便測試，進場不用登入，並藏掉測試用不到的東西。官方前台之後的優化，壓測也直接測到最新版。

想回答兩件事：

1. 伺服器端：Backend、Brain、TTS 在 N 台同時用時的出聲時間與斷音（優先）。
2. 前台端：一台電腦能開幾個虛擬人、對嘴延遲多少（沿用 arwin `play.html` 的多視窗做法）。

使用方式：主持人在 `/loadtest/host` 暫時開放，同事掃事先印好的 QR 進來，測完主持人關掉。

## 路由

全部在官方前台，不用後台；前台 nginx 已有 `location = /loadtest` 與 `/loadtest/host`（同 `/login`，回 `index.html`），dev 與正式站相同。

| 路徑 | 誰用 | 用途 |
|---|---|---|
| `/loadtest` | 同事掃 QR | 拿到暫時開放的工作階段後，顯示原本的官方前台並打開壓測模式；沒開放時顯示「目前沒有開放壓測」 |
| `/loadtest?slot=N` | 同一台的多個視窗（第二期） | 每個視窗都是完整的原介面 |
| `/loadtest/host` | 主持人（admin／ROOT 登入） | 開放／關閉、選測試專案、顯示 QR、加入人數；之後加灌量控制與結果 |
| `POST /api/v1/loadtest/join` | `/loadtest` | 開放中才核發只限本次的 cookie；列入 middleware 的公開路徑 |
| `GET/POST /api/v1/loadtest/session`、`POST /api/v1/loadtest/session/close` | `/loadtest/host` | 讀取狀態、開放（body 同建臨時帳號批次：grants、defaults，加 duration_minutes）、關閉 |
| `/api/v1/loadtest/runs*` | `/loadtest/host` | 灌量（loadgen）開始、停止、狀態、歷史（第三期） |

QR 內容固定為 `https://<公開網域>/openvman/loadtest`，已先產生（2026-12-02）。網址不含秘密（repo 是公開的），安全靠開關：預設關閉；開放時任何人掃了都能進，但只能用測試專案、只能問答。

## 壓測模式要改原介面的地方

- 進場：`Root.vue` 遇到 `/loadtest` 不走登入（已完成），之後改成呼叫 join，成功就顯示 `App.vue`。
- 用一個壓測模式的旗標，在原介面藏掉：登出、帳號與偏好設定、切換專案或角色。其他（問答、語音、對嘴）照原本的程式跑。
- 每個請求都帶開放時指定的測試專案，不靠帳號預設。
- 數字：原介面的 `useTurnTiming` 已會把每輪的送出→第一段聲音→開播回報到 `/api/v1/metrics/turn`，只要多帶這次壓測的 id；fps、出聲→嘴動等前台數字可加在同一份回報裡。
- 角落疊一層小資訊（這台的編號、fps），可選自動出題；同事也可以自己講話測。

## 後端要點

- 開放時建一批臨時帳號（一批固定 5 個，只授權測試專案），當下就 `activate`；join 只簽 token、不寫 auth DB（一百支手機同時掃不會變成一百個寫入交易），並輪流分配 5 個帳號，分散 Brain 的每帳號限流。
- 關閉時撤銷這批（停用帳號、token 全失效），並刪掉這次在測試專案留下的對話；這批已在帳號頁被撤銷時也要能正常關閉。
- 開放狀態存在 auth DB（所有 backend process 共用）。
- join 會覆蓋 `openvman_session`：已登入的人（例如主持人自己）掃了，先提示會登出原帳號，確認後才換。
- 上線前做零脈絡審查：這是未登入就能拿到工作階段的公開接口。

## 灌量（loadgen，第三期）

- 獨立容器，compose profile `loadtest`，平常不啟動；只在內部網路，由 Backend 呼叫。
- 照真人節奏：問一題、照正常速度聽完、停 2–3 秒再問。一級一級加，超過失敗率或錯誤門檻自動停；同時只跑一輪。
- 可選上游用假的（`scripts/experiments/brain-worker-split` 的假 LLM／假 TTS，只量我們自己）或真的（花 Gemini／TTS 費用，開始前要確認）。
- 主機資源看既有的 Prometheus／Grafana，不另做每秒取樣。

## 分期與分工

0. 路由骨架（2026-12-02 完成）：`/loadtest`（不經登入，先固定顯示「目前沒有開放壓測」）、`/loadtest/host`（admin／ROOT 登入後才看得到，先放佔位內容）、前台 nginx 兩條 location。
1. 後端 API（2026-12-02 完成，契約見 `docs/specs/01_BACKEND_SPEC.md`「壓測暫時開放」；關閉時清對話、加入人數還沒做）＋ 原介面的壓測模式與主持人頁（前端同事做）。
2. 多視窗（固定 N 個、自動找上限）與即時加入名單（前端）。
3. loadgen 與灌量控制、歷史結果。

## 待決

- 測試專案用哪一個（沿用既有的測試專案，或另開一個只給壓測用的專案）。
