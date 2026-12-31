# openVman

openVman 是可自行部署的虛擬人對話系統：前台以 2D 影片角色進行語音與文字對話，後台管理知識庫、角色、語音與帳號，回答由 Brain 以 RAG、記憶與工具產生。

文件中的帳號、專案 ID、自架網址及主機位址為匿名示例，使用前請換成自己的部署設定。文件與實驗附件的保留規則及 CI 檢查見 [去識別化原則](docs/guides/document-privacy.md)。

## 系統架構

| 服務（compose） | 位置 | 技術 | 職責 |
|---|---|---|---|
| `admin` | `frontend/admin/` | React、Vite、Tailwind、nginx | 管理後台，並作為整個 stack 唯一對外的 edge nginx |
| `avatar` | `frontend/app/` | Vue 3、Vite | 虛擬人前台：角色舞台、語音輸入、播放與對嘴 |
| `backend` | `backend/` | FastAPI | 對外 API、帳號與權限、ASR／TTS 路由、Gemini Live 中繼、Brain 代理 |
| `gateway-worker` | `backend/app/gateway/` | arq + Redis | 文件轉換、爬蟲與其他非同步媒體處理 |
| `avatar-pipeline` | `avatar-pipeline/` | arq + MediaPipe + ffmpeg | 把說話影片或人像圖轉成虛擬人素材包（`01.webm` + `combined_data.json.gz`，可保留透明背景；另產生實驗嘴型用的 `render_data.json.gz`），一次一件 |
| `gnm-pipeline` | `gnm-pipeline/` | arq + GNM Prediction + MediaPipe | 把一張正面照片做成 gnm 人物檔（`gnm_face.vman.gz`），一次一件；compose 的 `gnm` profile，預設不啟動，見 [README](gnm-pipeline/README.md) |
| `api` | `brain/api/` | FastAPI | Brain 管理服務：單 worker，負責匯入、技能管理、用量、備份與記憶維護；保留對話入口供回退 |
| `api-chat` | `brain/api/` | FastAPI + uvicorn workers | Brain 對話服務：預設 16 workers，負責文字、語音相關判斷、Live 與檢索；僅供內部呼叫 |
| `embedding` | `brain/embedding/` | EmbeddingGemma 2（GPU） | 向量嵌入服務，Brain 與其他 stack 共用 |
| `redis` | — | Redis 7 | gateway 佇列、快取與跨 worker 狀態 |
| `prometheus`、`grafana` | `infra/` | — | 指標收集與監控儀表板 |
| `watchtower` | — | — | 2026-12-07 起停用；正式站改用 `scripts/deploy-prod.sh` 依 digest 換版 |

```
瀏覽器 ── HTTPS ──> 主機 nginx（Let's Encrypt，compose 外）
                      └──> admin（edge nginx）
                             ├── /            → avatar 前台
                             ├── /admin/      → 管理後台
                             ├── /api/        → backend ──> api-chat（對話）／api（管理）
                             │                              └──> embedding、LanceDB
                             │                    ├──> ASR／TTS 外部節點、Gemini Live
                             │                    └──> redis ──> gateway-worker、avatar-pipeline
                             └── /grafana/    → grafana ──> prometheus
```

Clef-Flash 決策 API 使用獨立網域 `https://decision-primary.example.com`，由同一台主機 nginx 終止 TLS，再代理到主機本機的 API 門面 `127.0.0.1:18100`。公開文件為 `/docs`、`/redoc`、`/openapi.json`，健康檢查與推論分別為 `/health`、`POST /v1/systemone`；Nginx 設定及憑證流程見 [Native nginx vhost](infra/nginx/native/README.md)。

前台有兩種對話模式。文字模式：辨識結果送 `POST /api/v1/chat/stream`，Backend 轉給 Brain 產生回答，回答每寫完一句就顯示字幕，整段回答到齊後打一次 TTS 串流（`/api/v1/tts/stream`）播放並驅動對嘴；部署沒有串流路由時退回 `POST /api/v1/chat`。Live 模式：前台經 `/api/v1/ws` 連線，由 Gemini Live 直接以語音回答，工具呼叫在 Brain 執行。`POST /api/v1/chat/stream` 與 `/chat` 是同樣的請求，以 SSE 逐句送出最終回答，最後一個 `done` 事件就是 `/chat` 的完整回應，整合方要邊生成邊顯示時也用它。文字模式的請求被中斷（使用者打斷、整合方 abort）時，Backend 關掉往 Brain 的請求，Brain 不再開始下一次 LLM 呼叫或工具輪，也不寫入這一輪。Brain 不對外開放（`/brain/` 一律 404），公開 API 以 Backend 的 `/docs` 為準。

協定與各層細節見 [系統架構](docs/specs/00_SYSTEM_ARCHITECTURE.md) 與 [核心協定](docs/specs/00_CORE_PROTOCOL.md)。

## 主要功能

### 虛擬人前台

- 角色舞台：2D 影片角色（WASM 對嘴），可切換背景。
- 語音輸入：VAD 自動斷句，支援批次與串流辨識；虛擬人說話時暫停收音、講完自動恢復；語音對話期間麥克風鈕隨時可以按「停止」結束，回答中按它只結束收音，打斷回答用送出鈕變成的「停止」（也可按 Esc）。
- 快速問答：輸入框左邊的「快速問題」選單，以及開口前輸入框上方的推薦問題，都取自後台的快速問答分類，點選直接送出。
- 快速問答的附圖與連結取自命中的題目。可在後台知識庫為個別題目設定圖片與網址。
- 鏡頭：開啟攝影機後每秒送一張畫面給 Clef，判斷有沒有訪客正臉、有沒有火焰或濃煙，連續 3 張成立才觸發，訪客出現時虛擬人主動打招呼。Clef 不通且有設定 VLM 時改用 VLM。Clef 單卡每秒約處理 3 張畫面並與每輪對話決策共用，同時開鏡頭的機台以 1～2 台為限。
- 前台設定（專案、人設、聲音、模式、背景）存在帳號裡，換裝置登入沿用。
- 全螢幕：按「全螢幕」進入，上方工具列幾秒後自動收起，點畫面上緣叫出（有錯誤訊息時不收）；期間長按、右鍵、拖曳與雙指縮放都不會作用，輸入框照常。1080×1920 這類直式大螢幕（kiosk）全螢幕時，字與按鈕整體放大，對話框加寬到左右各留約 50px、離底部約 80px。iOS 上瀏覽器沒有開放網頁全螢幕時，舞台仍會鋪滿，也可用「分享 › 加入主畫面」後從主畫面開啟，就沒有瀏覽器列，並回到加入時的網址（含 `?kiosk=` 等參數）。
- 訪客模式／展示機台：隱藏設定與登出、以「點一下開始對話」解鎖音訊、閒置 2 分鐘自動清空對話換下一位來賓。標題旁的鎖頭表示目前是展示模式；一般模式的右上角有「展示模式」鈕（手機收在右上角三點選單裡）。三種啟用方式擇一即可：
  - 控制列右上角的「展示模式」（先說明切回來的方法，要再按「確定切換」才生效；網址會直接加上 `?kiosk=1`），適合業務在筆電上展示
  - 後台帳號頁勾選「展示機台」（該帳號登入一律為訪客模式）
  - 網址加 `?kiosk=1`，給固定開同一個網址的機台：只在網址帶著時生效，不記在裝置上；`?kiosk=0` 清掉裝置上的紀錄。2026-12-14 以前開過 `?kiosk=1` 的裝置仍會記著，解鎖一次後清掉

  現場人員長按標題 3 秒並輸入帳號密碼即可解鎖，開始畫面最下方也會用小字提醒這個方法（「點一下開始對話」的開始畫面按住正中間的標題，對話畫面按住左上角的標題；Mac 觸控板要實際按下去不放，輕點不算）：裝置上開啟的模式會直接結束，網址上的 `?kiosk=1` 也一併拿掉；後台帳號勾選的關不掉，只暫時叫出設定與登出。

### 管理後台

後台每頁都有固定網址（例如 `/admin/voice/asr`、`/admin/knowledge/graph`、`/admin/access/accounts/temporary`），以 `?project=<id>` 指定專案，公開子路徑部署時加 `/openvman` 前綴。完整路由表見 [Canonical Routes](docs/guides/admin-canonical-routes.md)。開站時若後端暫時連不上（連線失敗或 5xx），畫面提供重試而保留登入狀態，只有 401 才回登入頁。部署換掉舊 chunk 後，閒置分頁會自動重新載入一次取得新版；頁面出錯時側欄與頂列仍可使用，錯誤畫面提供重新載入。各頁共用同一個頁首：主標題位置固定，第一層分頁一律是標題下方的底線分頁（窄畫面單行橫捲），頁內模式用分段切換，分頁殼裡的內頁標題降一級。

| 群組 | 頁面 | 用途 |
|---|---|---|
| 互動 | 對話 | 文字／語音對話測試；AI 回答可一鍵「修正成 QA」寫回知識庫 |
| | 語音 | 聲音試聽（`/admin/voice`，管理員選 VoxCPM 時可指定模型或 LoRA）；ASR 測試台（`/admin/voice/asr`）：專案詞表、辨識語言、多引擎同句比較與錯字率 |
| | 對話紀錄、知識庫搜尋 | 檢視 session、測試檢索 |
| 知識 | 知識庫 | 上傳即匯入（每個檔案的結果留在畫面上，有問題與答案欄的 Excel／CSV 進快速問答，其他文件預設直接切段放進知識庫，要選才由 AI 整理排版）、快速問答分類、回答語言、知識圖譜、多選批次移動／設定語言／刪除 |
| | 記憶管理、工作區 | 長期記憶、編輯 workspace 文件 |
| 角色 | 角色管理 | 人設。預設「表格」模式依欄位填寫角色設定、回應風格、角色與任務與回覆字數，寫回 `SOUL.md`、`AGENTS.md` 的固定標題；下方灰底區是專案的保護規則。內部帳號可切到「原始文件」直接編輯四份文件，有「改其他設定」的才能改保護規則。兩種模式存檔都會檢查版本，別的分頁或帳號先存過就拒絕並保留草稿 |
| | 虛擬人（`/admin/avatar`） | 2D 角色（可直接上傳素材包，或上傳說話影片、人像圖交給 `avatar-pipeline` 轉換、轉完自動建成角色）、背景 |
| | 工具與技能 | Brain 工具與 skills 狀態 |
| 系統 | 專案與權限（`/admin/access`） | 分頁：專案（建立專案、設定所屬廠商；「官網試用」可開關試用、整批刪除到期的試用專案）；帳號（正式帳號列表可搜尋、建立管理員時可一併設登入預設值與資源上限、臨時帳號批次、資源與引擎授權（人物依擁有的專案、聲音依引擎分區段，可收合、整段勾選、搜尋與只看已選；管理員帳號會標明不受清單限制；未儲存就切換帳號或收合面板會先提示，搜尋時編輯中的那一列保留；管理員的資源上限也含語音辨識引擎）、展示機台旗標）；側欄切回任一頁都回到上次停的子分頁；API 金鑰（`/admin/access/api-keys`，可獨立設定期限、撤銷與查使用紀錄）；權限圖譜（`/admin/access/graph`，唯讀的帳號 ↔ 專案授權網路圖，可疊加人物、聲音、辨識引擎與臨時帳號圖層，並依專案、資源、角色、帳號類型與連線種類篩選）；網站嵌入金鑰（外部網站嵌入虛擬人用的金鑰）。內部一般帳號可看專案及自己的既有金鑰，廠商從四頁共用的專案選單切換已授權專案 |
| | 模型供應商 | 全站模型順序、金鑰與 Gemini 語音路線，僅 ROOT |
| | 用量 | 依帳號、專案、session 彙總的模型與 token 用量 |
| | 系統狀態（`/admin/system`） | 分頁：健康（服務健康檢查）、監控（Grafana 儀表板，`/admin/system/monitoring`） |

可信任的後端程式可使用帳號 API key，以 `Authorization: Bearer ovk_<key_id>.<secret>` 呼叫 ASR、TTS、Chat 與其他應用 API。一般帳號的金鑰由有權管理的管理員代發，使用時沿用帳號當下的授權。完整金鑰只在建立時顯示一次，資料庫只存雜湊，管理仍需登入 session。操作、契約與 ASR 範例見 [API key 整合指南](docs/guides/account-api-keys.md)。

正式帳號的專案授權可分別開啟「改知識庫與人設」與「改其他設定」。讀取授權包含查看、匯出對話紀錄，刪除需要「改其他設定」。廠商帳號須明確授權到所屬廠商相同的專案。廠商帳號也能登入前台對話，範圍是授權給它的專案、人物、聲音與背景。最高管理員可指定專人管理正式廠商一般帳號。廠商後台只開放知識庫、角色管理（只有表格模式）、對話測試、對話紀錄，人設的文件存取限該角色的 `SOUL.md`（個性與說話方式）與 `AGENTS.md`（工作規則），專案的保護規則（`GUARDRAILS.md`）只能看。角色組合與操作方式見 [Backend 規格](docs/specs/01_BACKEND_SPEC.md) 與 [帳號管理手冊](docs/operations/account-administration.md)。

建立正式帳號可套用創智研發、BD、廠商編輯預設，也可自訂。自訂資源權限時，專案、2D 人物與聲音各須指定預設值，舞台背景可選「不指定」。BD 與廠商編輯逐一授權專案。網路搜尋可在正式帳號的「資源權限」與各把網站嵌入金鑰獨立開關，帳號 API 金鑰沿用所屬帳號權限。設定同時適用文字與 Gemini Live 對話，並受 Brain 全站工具開關限制。操作方式見 [帳號管理手冊](docs/operations/account-administration.md#網路搜尋)。

有「改其他設定」權限的內部帳號可在「專案管理 → 回答功能」逐專案開關記憶與知識圖譜擴展，建立專案時也可以直接勾選。新專案兩項預設關閉，升版時既有專案保留開啟。記憶關閉時仍可查看與匯出對話紀錄，圖譜擴展關閉時仍可在後台查看與重建圖譜。 [Brain 設定說明](brain/README.md#專案回答功能)

先以 `GET /api/v1/me/capabilities` 取得帳號已授權資源、ASR 模式／部署設定與預設值，再指定單次辨識 `provider`、串流連線 `engine` 或 TTS 聲音，不必改帳號偏好。`configured` 代表必要設定齊全，不保證上游健康；專案以原始 `project_id` 傳遞，`label` 只供顯示。可執行的 Python 標準庫 CLI 與音訊格式處理見 [串接快速開始](docs/guides/integration-quickstart.md) 及 [integration_client.py](scripts/integration_client.py)。

### Brain

- RAG：知識文件轉為 Markdown 後以 EmbeddingGemma 2 向量化，存於 LanceDB；快速問答分類與 CSV 轉換的 QA 同樣索引。
- 記憶：workspace 核心文件（`SOUL.md`、`MEMORY.md` 等）直接進 prompt，對話歸檔與夜間記憶整理（dreaming）。
- 工具：知識檢索、圖譜、記憶、網路搜尋與網頁轉 Markdown（2md）、Wiki 發布，以及依專案 `knowledge/products/<商品線>/_catalog.yaml` 啟用的產品規格篩選 `filter_products`。
- 模型路由：主對話依序嘗試 Gemini、OpenAI、Groq 中啟用的供應商；後台沒存過設定時照 `LLM_PROVIDER`／`LLM_FALLBACK_CHAIN`。
- 決策輔助：本地 Guard Agent 規則先判；規則無法判斷時依後台順序呼叫 Gemini Decisions、Clef 主／備援、Jev、OpenAI Decisions（預設 Gemini 優先）。
- 模型供應商：ROOT 在後台「System → 模型供應商」調整主對話與決策的順序、啟用狀態、主對話模型名稱，以及各家 API key（加密存放，每家一把、各類共用），約 10 秒內生效。
- Gemini 語音路線：同一頁的「Gemini 語音」分頁選擇直連 Google（用本系統的 Gemini 金鑰，費用算在這把金鑰）或經轉接服務（`TTS_GEMINI_URL`），Backend 各 worker 約 3 秒內生效、不用重開；沒存過照 `TTS_GEMINI_ROUTE`（預設直連）。存檔後跑不動的路線不能存（沒有共用 Gemini 金鑰不能選直連、沒設 `TTS_GEMINI_URL` 不能選轉接）。兩條路線用同一組 30 個 Google 預設聲音，切換不影響可選的聲音。專案綁了自己的 Gemini 金鑰時一律用它直連。
- 專案專屬 Gemini 金鑰：ROOT 可在專案設定替正式專案綁定自己的 Gemini 金鑰（加密存放，後台只顯示名稱與遮罩），該專案的 Gemini 對話、TTS 與 Live 都改用它；金鑰失效時不會改借共用金鑰，用量依專案分開記。沒綁定的專案照共用設定。
- 決策診斷：HTTP Chat 帶 `decision_debug=true`（只有 admin／root 的正式登入拿得到）會在回應附上當輪判讀，供 API 除錯用；前台沒有介面，診斷不持久化。
- 每輪決策：文字回合以一個 batch 評估檢索來源、多語言、回覆語言與當輪語氣；全部決策服務失效時沿用既有對話流程。門檻、資料邊界與 Live 限制見 [Brain 文件](brain/README.md#每輪對話決策)。
- 隱私：使用者每句話在背景問決策服務有沒有個資（跟當輪決策同一條鏈），記錄稽核事件並在後台對話顯示提醒，不改寫內容（`PRIVACY_FILTER_ENABLED`，預設關）。
- 用量帳本：每次模型呼叫記錄 token 與歸屬，供後台用量頁查詢。

工具清單、API 與環境變數見 [Brain 文件](brain/README.md) 與 [Brain 規格](docs/specs/03_BRAIN_SPEC.md)。

### 語音引擎

| 類型 | 引擎（設定 id） | 設定 |
|---|---|---|
| 批次 ASR | Breeze-ASR（`breeze`）、Confucius4-R2T2（`r2t2`）、OpenAI Whisper（`openai`） | `ASR_BREEZE_URL`、`ASR_R2T2_URL`、`WHISPER_API_KEY` |
| 串流 ASR | Confucius4-R2T2 串流（`r2t2-live`）、Gemini Live（`gemini-live`） | `ASR_R2T2_URL`、`ASR_R2T2_SECRET_KEY`、`GEMINI_API_KEY`；串流網址預設自動推導 |
| 批次 ASR（選了才用，不進備援） | Gemini 整段辨識（`gemini-live-batch`）；比串流與 OpenAI 慢，即時情境請用 `gemini-live` | `GEMINI_API_KEY` 或專案的 Gemini 金鑰；模型同 `ASR_GEMINI_STREAM_MODEL` |
| 開發節點 | `r2t2-dev`、`r2t2-dev-live`（帳號選了才用，不進備援） | `ASR_R2T2_DEV_URL`、`ASR_R2T2_DEV_SECRET_KEY`；串流網址預設自動推導 |
| 瀏覽器 | 瀏覽器內建辨識（`browser`） | 無 |
| TTS | VoxCPM、CosyVoice、Edge TTS、Gemini TTS（台語改用 CosyVoice，停用時 VoxCPM；國語、英文在沒指定聲音時用 IndexTTS） | `TTS_VOXCPM_URL`、`TTS_COSYVOICE_URL`、`TTS_EDGE_*`、`GEMINI_API_KEY`／`TTS_GEMINI_ROUTE`／`TTS_GEMINI_URL` |
| 第二台 IndexTTS | `indextts-nurse`（IndexTTS（nurse24h）；帳號或專案選了才用，不進備援） | `TTS_INDEXTTS_NURSE_URL`、`TTS_INDEXTTS_NURSE_DEFAULT_CHARACTER`（預設 `hayley`） |

同服務只需設定一個主要網址：R2T2 的 `ASR_R2T2_URL` 自動推導串流端點（HTTPS 對應 WSS），開發節點同理；Cosy 的 `TTS_COSYVOICE_URL` 自動推導詞表端點。不同服務位置才另填 `ASR_R2T2_STREAM_URL`、`ASR_R2T2_DEV_STREAM_URL`、`TTS_HANJI_CONVERT_URL` 覆寫。

台語詞表預設啟用，可用 `TTS_HANJI_CONVERT_ENABLED=false` 停用。以 `TTS_VOXCPM_HANJI_VERSION`、`TTS_COSYVOICE_HANJI_VERSION` 分別指定詞表版本（兩家都只講台語，一律套用）；備援換引擎會從原文重選詞表，CosyVoice 關閉上游二次轉換。`TTS_HANJI_LOCAL=true` 時改在 Backend 裡查表，詞表檔放 `backend/data/taigi-words/`（不進程式庫）。此設定由 Backend 執行，前台與後台沿用原本 TTS API。契約與故障處理見 [Backend 規格](docs/specs/01_BACKEND_SPEC.md#台語-tts-詞表2026-10-28)。

TTS、批次 ASR 與 Brain proxy 的每個外部節點都有連線上限（預設 2 秒）與依文字或音訊長度計算的整站預算，整條備援鏈另有期限：一句 30 字的 TTS 最多約 28 秒（最後保留一段給 Edge），5 秒音檔的批次 ASR 最多約 16 秒。逾時、5xx 連續兩次或連不上的節點冷卻 60 秒，背景每 10 秒探測一次各節點，掛掉的在自動備援裡直接跳過；被指名的引擎照試。每一站記一行 `upstream_attempt` JSON log（節點、主機、結果、耗時、`X-Request-ID`）。設定都是選填的 `TTS_*`／`ASR_*`／`BRAIN_PROXY_*`／`UPSTREAM_*` 變數，預設與理由見 [Backend 規格 6.4](docs/specs/01_BACKEND_SPEC.md#64-上游逾時鏈期限與斷路器2026-10-30)。

- 未自選引擎的帳號使用 `ASR_PROVIDER`；每個帳號可選哪些引擎由帳號頁授權。
- 部署以 `DEFAULT_PROJECT_ID` 指定預設專案，沒帶專案的請求與 `project_id=default` 都落在這個專案，前後台找不到上次選的專案時也退回它；預設專案不可刪除。
- 專案可在「專案與權限 → 專案 → 資源與語音設定」限制能用的人物、背景、ASR 引擎與聲音、指定預設值與台語分流引擎，並自訂 TTS 與批次 ASR 的引擎順位（沒指定引擎時照順位試，台語分流也照它挑 CosyVoice／VoxCPM 誰先）；一般帳號實際能用的是帳號授權與專案限制的交集加上專案專屬與 ROOT 指派資源；ROOT 帳號則豁免於專案白名單限制（但仍套用專案預設值），選單中超出專案範圍之項目以紅字加註提示。讀不到目前設定時對話框不開放儲存，避免以空清單（不限制）覆蓋原有限制。規則見 [Backend 規格](docs/specs/01_BACKEND_SPEC.md)。
- 專案可設定語言分流與 ASR 詞表；未明確指定單次 ASR provider 時，開啟台語分流的專案改用 Breeze（或專案指定的台語引擎）批次辨識並判斷是否為台語，明確指定則保留該引擎。
- TTS 依帳號授權選擇供應商與聲音，主要節點失敗時自動改用下一家。

語音輸入與串流細節見 [前端規格](docs/specs/02_FRONTEND_SPEC.md)，TTS 與中斷處理見 [Backend 規格](docs/specs/01_BACKEND_SPEC.md)。

官方前台會偵測人物畫面和聲音是否卡住，先嘗試恢復播放，必要時請使用者點擊恢復。開頁、載入重試、播放解鎖與卡頓恢復事件依頁面 ID 串接。Backend 預設寫到 `backend/logs/client_events.jsonl`，可用 `CLIENT_EVENT_LOG` 改路徑。詳見[前台診斷流程](docs/specs/02_FRONTEND_SPEC.md#31-用戶端紀錄)與[後端紀錄契約](docs/specs/01_BACKEND_SPEC.md#官方前台診斷紀錄)。

### 對外嵌入

第三方網站以 Avatar JavaScript SDK（`frontend/avatar-sdk/`，發布於 `/static/sdk/openvman-avatar-sdk.js`）搭配 Embed 金鑰載入角色，以 `playAudio()` 或 `pushPcm()` 提供自己的音訊驅動對嘴，或以 `ask(text)` 走對話模式：經 `POST /api/v1/chat/stream` 逐句取得回答，回答結束後以 `POST /api/v1/tts/stream` 整段合成並播放。SDK 初始化時依後台人物設定選用嘴型引擎，預設原版。選用實驗引擎需要人物的 `render_data.json.gz` 與宿主網站允許 `worker-src blob:`。v2 會讓嘴型跟隨快速移動的影片影格。若短暫晃動曾讓嘴巴留在原地，請用原影片[重新產生嘴型資料](avatar-pipeline/README.md)並上傳，讓播放器取得畫面位移的比對結果。整合方式見 [Avatar 外部整合指南](docs/guides/avatar-embed/README.md)。

官網訪客可以不登入試用：官網伺服器以 `POST /api/v1/trials` 為每位訪客建立專案與會到期的前台金鑰，訪客上傳一份 `.doc`、`.docx` 或 `.md` 後，回答改依該文件；可以打字，也可以按麥克風用講的。訪客的聯絡資料加密保存到試用到期，官網伺服器用建立時拿到的代碼以 `POST /api/v1/trials/contact` 取回。預設關閉，串接、設定與清理見 [官網虛擬人試用](docs/guides/website-trial.md)。

動作切換技術預覽位於 `/experiments/avatar-motion/`，以 HCIOT 四段素材與專屬逐幀對嘴資料切換待機、思考、說話、比心與道別，沿用同一個 SDK 與預載快取，不影響正式對話流程。正式 Vman 另提供限定兩個醫院專案使用的 `HCIOT 醫院動作試用` 人物，依思考與實際播放狀態換動作。素材準備、安裝、還原與 E2E 見 [角色動作測試頁](docs/guides/avatar-motion-lab.md)。

同一個 edge nginx 也以 Bearer token 對其他 stack 提供 Embedding 端點（`/api/embedding`、OpenAI 相容的 `/api/embedding/v1/embeddings`），設定見 [GPU 服務共用指南](docs/operations/gpu-service-sharing.md)。

## 部署

### 環境變數

所有服務共用根目錄唯一一份 `.env`：compose 的 `${VAR}` 插值與 `api`、`api-chat`、`backend`、`gateway-worker` 的 `env_file` 都讀它。例外是 `avatar-pipeline`，它只讀 `avatar-pipeline/.env`（素材包加密金鑰 `AVATAR_BUNDLE_KEY`，見 [avatar-pipeline/README.md](avatar-pipeline/README.md)）。

```bash
cp .env.example .env
```

| 類別 | 主要變數 |
|---|---|
| Compose | `PORT`、`HTTPS_PORT`、`COMPOSE_PROFILES`（目前為 `embedding`）、`OPENVMAN_IMAGE_TAG` |
| 公開網域 | `PUBLIC_DOMAIN`、`LETSENCRYPT_EMAIL` |
| 安全 | `GATEWAY_INTERNAL_TOKEN`、`SESSION_JWT_SECRET`、`AUTH_TEMPORARY_PASSWORD_SECRET`、`MODEL_PROVIDER_ENCRYPTION_SECRET`、`GRAFANA_PASSWORD` |
| Brain 分流 | `BRAIN_CHAT_URL`、`BRAIN_WORKERS`（Compose 預設 16）、`BRAIN_THREAD_POOL_SIZE`（預設 0） |
| Backend process 數 | `BACKEND_WORKERS`（Compose 預設 4） |
| Brain 對話記憶體上限 | `BRAIN_CHAT_MEMORY_LIMIT`（Compose 預設 12g；調高 `BRAIN_WORKERS` 時一起調，見[部署手冊](docs/operations/11_DEPLOYMENT.md)） |
| 官網試用 | `TRIAL_ENABLED`、`TRIAL_SERVICE_SECRET`、`TRIAL_CONTACT_HASH_SECRET`、`TRIAL_DEFAULT_PROJECT_ID`、`TRIAL_ALLOWED_ORIGINS`（預設關閉） |
| LLM | `LLM_PROVIDER`、`LLM_MODEL`、`LLM_FALLBACK_CHAIN`、`GEMINI_API_KEY` 及各供應商金鑰 |
| 語音 | 見上方語音引擎表 |

缺少的內部 token、session secret 與 Grafana 密碼由 `./scripts/up.sh` 自動產生（也可單獨執行 `./scripts/ensure-runtime-secrets.sh`）。外部服務金鑰向服務管理者取得，不寫入版本控制。

Compose 預設將對話送到 `http://api-chat:8100`；直接執行 Backend 時，未設 `BRAIN_CHAT_URL` 則沿用 `BRAIN_URL`。Compose 部署要回退單程序時，必須在 `.env` **明確設 `BRAIN_CHAT_URL=`**，再重建 Backend 與 gateway-worker 容器；刪掉這個變數會恢復 Compose 的分流預設。`api-chat` 可保留但不再接收這些請求，詳見 [部署與回退](docs/operations/11_DEPLOYMENT.md#brain-對話與管理分流)。

兩個 Brain 服務共用 `/data` 與 `/data/.coordination`：對話紀錄及用量使用 SQLite WAL，限流與 PII 併發上限跨程序共用。對話服務不執行管理排程；Prometheus 分別抓取兩個服務，並彙總各服務本次啟動下所有 worker 的指標。模型供應商設定正常情況最多 10 秒同步，斷路器仍各 worker 獨立，後台顯示的是管理服務狀態。手動備份使用中的 `.db` 請使用 SQLite backup API；日常 JSON 對話備份沿用一致性 SELECT 快照，操作細節見同一份部署文件。

### 啟動

```bash
./scripts/up.sh --remove-orphans
```

`up.sh` 等同 `docker compose up -d`，另外會先建立資料目錄、修正擁有者並補齊 runtime secrets，三者皆冪等。它只啟動不建置；需要自行建置時一次只 build 一個服務，完成後再 `up`。

### 對外 HTTPS

edge nginx 監聽 `PORT`（預設 8786，HTTP）與 `HTTPS_PORT`（預設 8787，自簽憑證）。正式網域由主機 nginx 終止 TLS 後轉入，這層不在 compose 內：

```bash
./scripts/setup-public-https.sh            # 首次：產生 vhost、申請憑證、設定續期
./infra/nginx/native/deploy.sh             # 修改 openvman.conf.template 後推送（--check 只比對）
```

只在內網測試可略過，直接連 `https://<host>:8787`。

### 初始 ROOT

空白安裝只建立一個 ROOT。登入名稱由部署參數 `AUTH_ROOT_USERNAME` 與程式常數 `ROOT_USERNAME` 決定；先從 secret store 將初始密碼注入執行環境的 `BOOTSTRAP_ADMIN_PASSWORD`，服務啟動後執行一次：

```bash
docker compose exec -e BOOTSTRAP_ADMIN_PASSWORD backend \
  python -m app.scripts.create_user
```

正式部署須在首次登入後立即更換密碼。帳號層級、臨時帳號與備份方式見 [帳號管理手冊](docs/operations/account-administration.md)。

### 更新流程

正式環境只換上 CI 建的 image：合進 `main` → GitHub Actions（`docker-publish.yml`）建置並推送 `ghcr.io/createintelligens/openvman-*` image，每個 image 都標上 commit SHA → 在正式主機執行 `./scripts/deploy-prod.sh`，它確認該 commit 的 CI 全綠後，把各 image 的 digest 寫進 `docker-compose.override.yml`，只重建有變的服務，健康檢查沒過就整批退回。watchtower 自 2026-12-07 起停用（見部署手冊「日常更新」）。image 一律從公司 GHCR 拉（見部署手冊「image 來源」）。在正式目錄本機 build 的 image 會被 watchtower 拉回遠端版本。服務增刪或 ports、volumes、environment 等結構變更，需更新 repository 後重新執行 `./scripts/up.sh --remove-orphans`。

一起開發的人請先讀 [CONTRIBUTING.md](CONTRIBUTING.md)：不要直接推 `main`（推上去就上線），開分支發 PR。開發請使用 worktree 並疊加 `docker-compose.dev.yml`（掛載原始碼、前端 HMR、停用 watchtower）。首次部署、疑難排解、CI 細節與 worktree 流程見 [部署手冊](docs/operations/11_DEPLOYMENT.md)。

前端 Docker 建置與開發階段使用 Node.js 24.22.1 LTS；正式前端 image 以 nginx 提供靜態檔。

### 選用元件

以下元件保留在 compose 或程式中，但目前部署未啟用：

- VLM 本地視覺模型（`vlm` profile；鏡頭判讀用 Clef，VLM 只當備援）
- A2A Agent-to-Agent 網絡（`A2A_ENABLED`，預設關閉）

## 開發與測試

`backend/` 與 `brain/api/` 是兩個獨立的 Python runtime，各有 `requirements.txt`，不可互相 import。

```bash
# Backend
cd backend && python -m pytest tests/ -v

# Brain（略過需要模型與外部服務的整合測試）
cd brain/api && python -m pytest tests/ -m "not integration" -v

# 入口邊界檢查（repo 根目錄）
python -m pytest tests/ -q

# 管理後台
cd frontend/admin && pnpm install && pnpm test && pnpm build

# 虛擬人前台
cd frontend/app && pnpm install && pnpm test && pnpm build

# Avatar SDK
cd frontend/avatar-sdk && pnpm install && pnpm test
```

協定契約由 `contracts/schemas/v1/` 產生 TypeScript 與 Python 型別，修改 schema 後必須重新產生，CI 會檢查是否過期：

```bash
python contracts/scripts/generate_protocol_contracts.py          # 重新產生
python contracts/scripts/generate_protocol_contracts.py --check  # CI 檢查
```

語音端到端驗收（以合成語音跑完整一輪辨識、回答與 TTS）見 [voice_e2e](scripts/voice_e2e/README.md)。開發代理的工作規則見 [AGENTS.md](AGENTS.md)。

## 文件

| 主題 | 文件 |
|---|---|
| 文件總覽 | [docs/README.md](docs/README.md) |
| 架構與協定 | [系統架構](docs/specs/00_SYSTEM_ARCHITECTURE.md)、[核心協定](docs/specs/00_CORE_PROTOCOL.md) |
| 各層規格 | [Backend](docs/specs/01_BACKEND_SPEC.md)、[Frontend](docs/specs/02_FRONTEND_SPEC.md)、[Brain](docs/specs/03_BRAIN_SPEC.md)、[Gateway](docs/specs/04_GATEWAY_SPEC.md) |
| 部署與維運 | [部署手冊](docs/operations/11_DEPLOYMENT.md)、[帳號管理](docs/operations/account-administration.md)、[GPU 服務共用](docs/operations/gpu-service-sharing.md) |
| 文件匯入與 QA | [文件解析手冊](docs/operations/05_DOCLING_RUNBOOK.md)、[型錄 PDF 轉 QA SOP](docs/guides/PDF_CATALOG_TO_QA_SOP.md) |
| 外部整合 | [帳號 API key](docs/guides/account-api-keys.md)、[能力探索與語音串接](docs/guides/integration-quickstart.md)、[對外 HTTP 格式契約](contracts/schemas/http/v1/README.md)、[Avatar JavaScript SDK](docs/guides/avatar-embed/README.md) |
| Brain | [brain/README.md](brain/README.md) |
| 版本變更 | [CHANGELOG.md](CHANGELOG.md) |

## 授權

本專案採用 GNU General Public License v3.0（GPLv3），詳見 [LICENSE](LICENSE)。
