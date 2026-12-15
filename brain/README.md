# Brain

Brain 是 openVman 的認知層：讀取各專案的人設與知識庫，執行檢索、工具呼叫與 LLM 生成，並管理對話記憶、用量帳本與 Gemini Live 會話。它只對 Backend 開放，瀏覽器與外部客戶端一律經 Backend 的 `/api/v1/*` 存取。

設計規格見 [docs/specs/03_BRAIN_SPEC.md](../docs/specs/03_BRAIN_SPEC.md)，與 Backend 的介面見 [01_BACKEND_SPEC.md](../docs/specs/01_BACKEND_SPEC.md)，部署見 [docs/operations/11_DEPLOYMENT.md](../docs/operations/11_DEPLOYMENT.md)。

## 架構與執行元件

```text
Backend (/api/v1/*)
  -> Brain API  (compose 服務 api，容器內 :8100，只在內部網路)
       -> 專案資料    brain/data/projects/<project_id>/（workspace、LanceDB、sessions.db）
       -> Embedding gateway（compose 服務 embedding，:8009，或外部 EMBEDDING_SERVICE_URL）
       -> LLM providers（Gemini、OpenAI、Groq，依 fallback chain）
       -> 決策供應鏈：Gemini Decisions、Clef 主／備援、Jev、OpenAI Decisions
       -> 外部工具：2md（搜尋／讀網頁）、Wiki 發布（預設關閉）
       -> Redis（2md circuit 協調，選用）
```

| 元件 | 位置 | 說明 |
|---|---|---|
| Brain API | `brain/api/` | FastAPI；`main.py` 只組裝路由與 middleware，生命週期在 `startup.py` |
| Embedding gateway | `brain/embedding/` | 獨立服務，負責 EmbeddingGemma 2 推論；Brain 不載入模型權重 |
| 共用技能 | `brain/skills/` | 掛載到容器 `/skills`（唯讀），所有專案共用 |
| 執行期資料 | `brain/data/` | 掛載到容器 `/data`，gitignored |

Edge nginx 對 `/brain/` 一律回 404。除了 `GET /brain/health` 與 `GET /brain/health/ready`，所有路由都要求 `X-Internal-Token`（值為 `GATEWAY_INTERNAL_TOKEN`）。Backend 先做帳號與專案授權，再以 `X-OpenVMan-User-ID`、`X-OpenVMan-Role`、`X-OpenVMan-Project-ID`、`X-Principal-Type`、`X-Principal-Id` 傳入身分。

### 啟動流程

`startup.lifespan` 依序：

1. admin 先執行舊目錄遷移（`scripts/migrate_to_projects.py`，舊資料搬進預設專案；全新安裝時預設專案的記憶與圖譜寫為關閉），再建立預設專案（`DEFAULT_PROJECT_ID`，未設定時為 `default`）的 workspace scaffold。
2. 背景預熱：先預熱台語語音判斷的 Gemini client（Backend 跟著一起重啟、暫時拿不到金鑰時，每 2 秒重試，最多約 10 秒），再依序對每個有資料的專案建立資料表，並對 `knowledge` 跑一次實際檢索，開啟記憶的專案也預熱 `memories`。預熱失敗只記 warning，readiness 照樣放行；載入 LLM 套件、取模型設定、建工具表與各專案的 LLM client、解析型錄這些選用步驟合計最多等 30 秒，逾時就略過。映像檔沒有 `.pyc`，第一題才 import 的模組每個 worker 都要現場編譯，所以第一題會用到的程序內物件（工具表，以及各專案的 Gemini 與 LLM client）都在預熱時先建好；只建物件、不先連線（閒置連線 5 秒就會被關掉）。Compose 讓 Backend 等 Brain ready 才啟動，一起重啟時預熱拿不到模型設定與金鑰，這兩項在 readiness 放行後每 2 秒重試，最多約 2 分鐘；只重試連不到 Backend 或回 5xx 的項目，設定錯誤記 warning 後不重試，取得模型設定後再照新設定重建各專案的 LLM client。
3. `DREAMING_ENABLED` 時啟動 dreaming 排程；啟動每日對話備份排程。

Embedding gateway 不可達、回傳未授權的 identity 或向量規格不符時，Brain fail closed，不會在 API process 內自行改用其他 provider。

## 對話與管理分流

Brain 使用同一個 image 啟動兩種角色。`BRAIN_ROLE=admin` 固定單一 worker，保留完整 API、匯入互斥、技能管理與所有排程，也保留對話 API 供回退。`BRAIN_ROLE=chat` 只提供聊天、搜尋、Live、決策、ASR／語言讀取與健康指標；不提供知識管理、用量寫入或後台排程。Compose 的 `api-chat` 預設 16 個 worker，不保留 GPU，與 `api` 共用本機 `/data`。啟動時 chat 等待 admin readiness；每個 chat worker 分別預熱檢索與語言判斷。

Backend 的 `BRAIN_CHAT_URL` 只分流指定的 HTTP operation 與 Live WebSocket；留空時沿用 `BRAIN_URL`。Compose 未定義此變數時預設 `http://api-chat:8100`，回退須在 `.env` 明確寫 `BRAIN_CHAT_URL=`，再重建 Backend 與 gateway-worker。路由清單與驗收見 [實作計畫](../docs/plans/brain-chat-worker-split.md)。前台、後台、SDK 的 URL 與授權契約維持原介面，不需前端或 SDK 改版。

共用狀態適用於**單主機、同一本機資料卷**：

- 對話 SQLite 與用量 SQLite 使用 WAL、`synchronous=NORMAL`、5 秒 busy timeout，schema 初始化跨程序互斥。每日 JSONL 對話備份透過 SQLite 一致性查詢讀取，包含 WAL 中的資料；人工複製資料庫須用 SQLite backup API，見部署文件。
- `BRAIN_COORDINATION_DIR=/data/.coordination` 必須在兩種角色指向同一目錄。限流以 SQLite 原子滑動視窗共同計數；PII 以核心檔案鎖共同限制併發，worker 結束自動釋放。協調失敗不退回放大額度。
- 記憶日誌的追加、摘要讀改寫、歸檔共用檔案鎖；記憶表新增、刪除、維護覆寫與 Dreaming 寫入共用專案鎖。admin 定時掃描有新對話的專案並維護，chat 不觸發維護。知識 metadata 讀改寫跨程序互斥，KB 設定原子發佈，錯誤日誌與輪替共鎖。工作區缺檔初始化與舊日誌移轉亦共用目標鎖，避免新 worker 的模板覆蓋已追加的記錄。
- 技能狀態存於 `/data/skill_states/<技能目錄路徑雜湊>.json`，shared 與 project 技能各自獨立；`/skills` 可保持唯讀。各 worker 取用技能與工具時比對檔案與狀態簽章，變更後重載，重啟保留開關。此狀態目錄應隨 `/data` 備份。
- `python main.py` 在 supervisor 啟動時產生新的 `BRAIN_METRICS_RUN_ID`。各 worker 寫容器本機 `/tmp/brain-metrics/<run-id>/` 的 SQLite shard，抓取時加總當次啟動的全部 worker，包含已退出 worker 的計數；Prometheus 分別抓 `api` 與 `api-chat`。外部 uvicorn 啟動器須傳入相同且每次啟動重新產生的英數 run ID。多 worker 缺少 run ID 或協調目錄會拒絕啟動。

`BRAIN_THREAD_POOL_SIZE=0` 保留 Python 預設 executor；聊天使用 `asyncio.to_thread`。可設定正整數調整每 worker 的池大小，應以隔離壓測結果決定，避免一次放大所有 worker 的執行緒。admin 不允許 `BRAIN_WORKERS>1`；chat 強制停用 reload。

供應商斷路器仍是每個 worker 一份，後台供應商頁讀取與重設僅影響 admin，不代表 chat worker 的即時狀態。模型供應商、專案 Gemini 憑證與決策設定的 TTL 快取最多 10 秒後才在所有 worker 生效；refresh 不是廣播。這次不改 Backend 程序數，也不代表正式 LLM、ASR 或 TTS 已通過 100 台容量驗證。

## 目錄結構

| 路徑 | 職責 |
|---|---|
| `api/core/` | 對話主流程：`chat_service`、`agent_loop`、`prompt_builder`、`prompt_templates`、`reply_modes`、`chat_turns`、`llm_client`、`provider_router`／`fallback_chain`、`usage`、`jev_client`、`two_md` |
| `api/knowledge/` | workspace 規則、索引（`indexer`、`chunking`、`qa_csv`）、文件管理、語言與文件中繼資料、知識圖譜、產品規格表 |
| `api/memory/` | embedding client、檢索與融合、session store、記憶治理、auto recall、dreaming、語言判斷、對話備份、ASR 定稿判斷 |
| `api/tools/` | 工具註冊、執行、技能管理；內建工具在 `tools/builtin/` |
| `api/live/` | Gemini Live：會話協調、WebSocket 傳輸、payload 編碼、工具執行 |
| `api/privacy/` | 以決策服務偵測使用者訊息中的個資與稽核 |
| `api/infra/` | LanceDB、專案路徑、用量帳本、錯誤紀錄 |
| `api/routes/`、`api/internal_routes.py` | HTTP 與內部 WebSocket 路由 |
| `api/safety/` | 內部驗證、guardrails、logging、metrics |
| `api/scripts/` | 遷移與維運腳本（例如 `reindex_knowledge.py`） |

## 專案資料與 Workspace

每個專案的資料在 `brain/data/projects/<project_id>/`（容器內 `/data/projects/<project_id>/`）：

| 路徑 | 內容 |
|---|---|
| `workspace/` | 人設、知識文件與日誌，見下表 |
| `lancedb/` | `knowledge` 與 `memories` 向量表（含 FTS 索引） |
| `sessions.db` | 對話 session、訊息與待確認回合（SQLite） |
| `knowledge_index_state*.json` | 各 embedding identity 的文件 fingerprint |

跨專案共用：`brain/data/usage.db`（用量帳本）與 `brain/data/backups/sessions/`（對話備份）。

### Workspace 內容

workspace 不存在時，啟動或首次使用會建立 scaffold 與預設模板。

| 路徑 | 用途 |
|---|---|
| `IDENTITY.md`、`SOUL.md`、`AGENTS.md`、`TOOLS.md`、`MEMORY.md` | 核心文件，每輪直接放進 system prompt，不進向量索引 |
| `GUARDRAILS.md` | 保護規則（範圍限制、回覆格式、知識庫規則），專案共用、不隨人設覆寫；接在人設之後、包在 `<guardrails>` 裡放進 HTTP 與 Live 的提示詞，衝突時以它為準，不被截斷；其他區塊裡同名的標籤會被移除。不存在、空白或是連結時不帶入；只有新專案由範本產生，寫入上限 5000 字 |
| `.learnings/LEARNINGS.md`、`.learnings/ERRORS.md` | 同樣放進 prompt；`ERRORS.md` 由 `infra/learnings.record_error_event` 寫入並輪替，`LEARNINGS.md` 由人工維護 |
| `personas/<persona_id>/` | 人設覆寫：同名核心文件優先於 workspace 根目錄 |
| `knowledge/` | 知識文件；`knowledge/products/<商品線>/` 是產品規格表 |
| `raw/` | 等待匯入的原始檔；匯入後轉成 Markdown 放進 `knowledge/`，原檔搬到 `archive/originals/` |
| `memory/<persona_id>/YYYY-MM-DD.md` | 每日對話日誌 |
| `ASR_PROMPT.md` | 選填的語音專有名詞詞表，見「語言分流與回答長度」 |
| `TTS_PRONUNCIATION.md` | 選填的專案台語讀音表，可在後台「語音 → 聲音試聽」編輯 |
| `TTS_SPOKEN.md` | 選填的專案全引擎語音讀法表，可在後台「語音 → 聲音試聽」編輯 |
| `.kb_settings.json` | 語言分流與回答秒數 |
| `.doc_meta.json` | 文件啟用狀態、來源與語言 |
| `knowledge/.qa_nodes.json` | 快速問答樹：節點的名稱、上下層、排序、隱藏與掛載的題目。答案只在 QA 文件，規則見 `docs/specs/03_BRAIN_SPEC.md` 的 4.4 節 |
| `knowledge/.qa_image_kinds.json` | QA 圖片是否為 QR code 的判斷結果，回應以 `image_kind` 帶出 |
| `graphify-out/` | 知識圖譜產物 |

網站嵌入金鑰（Backend 轉來時帶 `X-Principal-Type: embed_key`）讀快速問答只拿到公開版：`GET /knowledge/qa/nodes`、`/nodes/{id}/merged` 不含隱藏的分類與題目、來源檔路徑等編輯欄位，隱藏分類展開回 404；`/knowledge/qa/images/{id}` 只給顯示中的題目引用的圖（清單快取 60 秒，題目樹一改就重算）。過濾在 `knowledge/qa_public.py`，後台照舊拿完整資料。

### 索引規則

- 可索引副檔名：`.md`、`.txt`、`.csv`，以及常見程式碼與設定檔（`.py`、`.ts`、`.yaml` 等，見 `knowledge/workspace.py`）。
- 不進索引：核心文件與人設核心文件，以及 `memory/`、`.learnings/`、`.normalization-backups/`、`graphify-out/`、`dreaming/`、`raw/`、`archive/` 底下的檔案。
- 不收別名：符號連結、經過連結資料夾的檔案與硬連結（記 warning）都略過，知識庫清單與快速問答也一樣；解析後的位置必須和原路徑相同。
- 在 `.doc_meta.json` 停用的文件不會出現在檢索結果。

## 文件匯入

上傳的檔案先存進 `raw/`，再由 `POST /knowledge/raw/commit` 在背景匯入。呼叫端帶 `paths` 就只處理這一批，`raw/` 裡以前留下的檔案不受影響。

| 檔案 | 結果 |
|---|---|
| 有問題與答案欄的 CSV 或 Excel（Excel 要每個非空工作表都有這兩欄，有一張不是就整本當一般文件） | 問答表：存成 `knowledge/qa/<檔名>.md`，不經 LLM，圖片、連結、顯示欄照讀，並進快速問答 |
| 其他 `.md`、`.txt`、`.csv`、`.docx`、`.xlsx`、`.pdf` | 一般文件：轉成文字後由 LLM 整理（`knowledge/normalizer.py`），存成 `knowledge/<原路徑>.md`；`normalize: false` 時略過 LLM |

- 語言：整理時不翻譯。每段輸出都和原文比對語言，並檢查中文字有沒有憑空出現或消失，不一致就保留那段原文。
- LLM 呼叫失敗或輸出沒通過檢查時，匯入保留那段原文；後台的「AI 整理排版」（`POST /knowledge/renormalize/preview`、`/renormalize`）則回 400，`detail` 寫白話原因，文件不變。
- 同一來源重傳：目標文件已被問答節點引用時，只更新該節點的題目，名稱、上層與隱藏狀態不動；`knowledge/qa/<檔名>.csv` 已掛在樹上時更新那份 CSV。一般文件同路徑時覆蓋，手動指定的語言保留。題目全部拿掉後分類還留著時，接回當初匯入建立的分類，不另開同名分類。
- 問答表的內容：有列只有答案沒有題目，或同一題有不同答案時，整份不匯入，原因一次列出所有這類題目；同一題重複列內容相同只算一題，答案相同但圖片、連結或顯示狀態不同也會擋下整份問答表。寫檔前也會檢查分類欄格式：同列同時填「分類」和「第一層／第二層」、只有第二層沒有第一層、或「分類」（`path`）去掉開頭語言分類名稱後超過兩層時，整份不匯入並一次列出所有違規題目。
- 混語言的問答表（`knowledge/qa_import_review.py`）：沒人標語言時，逐題以 `detect_row_language` 判斷，判出兩種以上語言才算混語言；這時空白的 `language` 欄由系統補上（人寫的值不改，看不懂的值照留），表存成 CSV，每題放進自己語言的第一層分類底下（有填「第一層」「第二層」時接在語言分類後面，沒填則放進以檔名命名的分類）。只有一種語言的表照舊整份一個語言、存成 Markdown（有填「語言」欄時保持 CSV）。已經依語言分開的同名表重傳時，就算這次只有一種語言也逐題標語言，新題放進自己的語言分類。原本是單一語言（Markdown）的同名表重傳時混了語言，不分開放，題目照舊放在一起並在 `notes` 說明，因為 Markdown 存不了每題的語言。全部列都已標語言的表不重寫，原樣存檔。`languages` 只在至少一種語言有分類、真的分開放時回傳。
- 新問答的位置與層數上限：第一層有符合語言的節點就放進去（有填 `level1`／`level2`（別名「第一層」「第二層」）時自動掛在語言分類底下，舊的 `path`／「分類」斜線欄仍照填的放），沒有語言分類就放最上層，不自動建立語言分類。名稱對照是 `knowledge/qa_category_depth.py` 的 `LANGUAGE_LABELS`，與前台 `quickQaText.ts` 相同，有測試鎖住兩邊一致。快速問答最多兩層分類（語言分類不計），建立或搬移分類超過上限時回 400。匯入時依文件排序（「順序」／`index` 欄）掛入題目，重傳時已掛題目位置不動、新題依序接在後面。
- 寫入：目標文件原子寫入，並和拖曳併入（`ingest-source`）共用 `qa_document_lock`，兩者不會互相蓋掉。`.doc_meta.json` 同樣原子寫入，匯入與後台列文件同時進行也不會蓋掉彼此的欄位。問答表轉 Markdown 前逐題轉換再讀回比對，答案裡有 `##` 開頭的行、沒收尾的 ```` ``` ```` 或題目有換行時整份不匯入，原因列出所有這類題目；逐題沒抓到、整份讀回卻不同時，保底指出第一個對不上的題目。
- 失敗：單一檔案失敗不影響其他檔案。沒匯入的留在 `raw/`，原因記在 `skip_reasons`；成功的原檔搬到 `archive/originals/`。匯入途中同一路徑又傳了新版時，新版留在 `raw/` 等下一批。

### API

`POST /knowledge/raw/preview`

預覽 `raw/` 待匯入檔案，不寫檔、不改節點、不搬移原始檔（對廠商開放，經 Backend `/api/v1/knowledge/raw/preview` 轉送並檢查廠商路徑可見性）。請求 `{ project_id, paths? }`，回應 `{ files: { "<raw 檔名>": ... } }`：

- 一般文件：`{ kind: "document" }`。
- 問答表：`{ kind: "qa", target, existing, errors, duplicate_rows, questions, missing_images, notes }`。`errors` 為格式錯誤訊息陣列，以換行串接後與匯入拒絕原因相同。`duplicate_rows` 計算在同一份表裡出現多次的題目共有幾列，包含每題第一次出現的那列。`questions` 每題含 `{ question, status: "new" | "same" | "conflict", placement: string[] | null, language, old?: { answer, image, url }, new?: { answer, image, url } }`；`missing_images` 為 `[{ image, questions }]`。

`POST /knowledge/raw/commit`

| 欄位 | 說明 |
|---|---|
| `project_id` | 專案 |
| `paths` | 選填。只匯入這些檔案，路徑相對 `raw/`，帶 `raw/` 前綴也可以。不給就是全部，空陣列就是沒有要匯入的 |
| `normalize` | 選填，預設 `true`；`false` 時略過 LLM 整理。後台「新增資料」畫面預設送 `false`，使用者選了 AI 整理才送 `true`。經 Backend（`/api/v1`）呼叫時，沒開放「AI 整理排版」的帳號送 `true` 會被擋下、沒帶會改成 `false`（見 `docs/operations/account-administration.md`） |
| `decisions` | 選填。`{ "<raw 檔名>": { conflicts?: { "<題目>": "overwrite" \| "keep" \| "both" \| "later" }, images?: { "<表內圖片值>": "<補傳後的 image_id>" } } }`。未帶或某題衝突未決定時維持整份不匯入；補傳的 `image_id` 不存在時也整份不匯入。`overwrite` 更新答案，圖片和連結有填才更新，留白時沿用舊值 |

回應的 `status`：`started`（202，帶 `job`）、`already_running`（200，帶進行中的 `job`，這次的檔案沒有開始，等這批結束再送一次）、`nothing_to_commit`（200）。路徑超出 `raw/` 回 400。

`GET /knowledge/raw/commit/status` 回傳 `state`（`idle`、`running`、`done`、`failed`）、`started_at`、`finished_at`、`files`（路徑對應 `pending`、`normalizing`、`committed`、`skipped`）、`committed`、`skipped`、`error`，以及逐檔處理完就更新的：

- `results`：路徑對應 `{ target, kind, language, updated, added?, kept?, both?, later?, origin_path?, name_clashes?, qa_node_id?, qa_node_label?, qa_parent_label?, question_count?, qa_category_count?, languages?, notes? }`。`both` 是衝突選「兩題都留」時新增的隱藏題目清單（如 `["原題目（新）"]`）；`later` 是選「稍後調整」的 `{ question, answer }` 清單，並附 `origin_path`（`archive/originals/...`）；`languages` 只在混語言的表出現，是每種語言的題數；`notes` 是匯入成功但要人回頭看的白話提示：沒讀進去的欄位、看不懂的語言值、還沒有的語言分類、沒有答案的題目、找不到的圖片，以及 CSV／Excel 因為缺問題或答案欄而當成一般文件。`kind` 是 `qa` 或 `document`；`updated` 表示目標文件原本就存在；`qa_` 開頭的欄位與 `question_count` 只有問答表才有，沒有上層時不帶 `qa_parent_label`。
- `skip_reasons`：路徑對應給工作人員看的原因。

進度存在記憶體，服務重啟後回到 `idle`，`raw/` 裡的檔案不受影響。

`GET /knowledge/raw/pending` 回傳 `{ files: [{ path, size, updated_at }] }`，`path` 相對 `raw/`。正在匯入的檔案不列；沒匯入成功的還在 `raw/`，會列出來，也會出現在 `skip_reasons`。

`DELETE /knowledge/raw/pending?project_id=...&path=...` 移除一個檔案，回傳 `{ status: "ok" }`。路徑不合法回 400，檔案不存在回 404，檔案正在匯入回 409。

## 知識索引與檢索

工作區文件與整理 API 會檢查 Backend 傳入的專案寫入權限。移動與改存時使用工作區實際解析的路徑，分別驗證知識庫與人設、其他工作區設定的編輯權。權限表見 [Backend 規格](../docs/specs/01_BACKEND_SPEC.md#12-對外客服權限第-1-段)。

索引（`knowledge/indexer.py`）：

- 依 SHA-256 fingerprint 增量重建，只重算有變動的文件，並移除已刪除文件的段落。
- Markdown 依標題切段（`CHUNK_CHAR_LIMIT`、`CHUNK_OVERLAP_RATIO`）；QA 形式的 Markdown 與 CSV 每題一段。
- 向量寫入目前的 write identity 對應的資料表（每個 embedding 版本一組，例如 `knowledge__gemma`），並建立 FTS 索引。EmbeddingGemma 2 是非對稱模型：查詢加 question answering 前綴，文件帶檔名當標題（`titles` 欄位送給 gateway）。Gateway 另有 `input_type: "search_query"`（search result 前綴），給共用端點上檢索效果較好的其他 stack（jtai）用。
- 換 embedding 模型時，新版本寫進另一組資料表、索引與記憶要用新模型重算，建好之前查詢退回有索引的版本；2026-10 從 BGE-M3 換到 EmbeddingGemma 2 的做法與數據見 `scripts/experiments/embeddinggemma2/`。
- 查詢向量使用每個 Brain worker 各自的 LRU，`EMBEDDING_QUERY_CACHE_SIZE` 預設 1024 筆、設 0 關閉快取與同鍵請求合併。key 包含 gateway client、專案、原始文字與依順位排列的完整 query identities；每次先確認資料表可用的 identities，才查快取。同鍵同時請求共用一次計算，等待者最多等 `EMBEDDING_QUERY_TIMEOUT_SECONDS`，逾時不取消其他回合的計算。只儲存通過規格驗證的首選 identity 向量，暫時回退與錯誤不儲存；超過 4096 字的查詢略過快取。只重用向量，檢索、文件可見性與語言排序仍每次執行；HTTP Chat 與 Gemini Live 的共用查詢路徑都適用，文件建索引不使用此快取。
- 觀測：`embedding_query_requests_total` 是查詢入口呼叫次數，`embedding_query_cache_total{status}` 區分 `hit`／`miss`／`coalesced`／`disabled`／`error`；`embedding_http_requests_total{input_type}` 在實際送出 HTTP 時累計，包含重試與文件批次。`rag_embed_query` 的 `node_attempt` 另帶 `cache_status` 與既有 trace ID，可核對同一輪的呼叫與命中情況，不記錄查詢原文。指標與快取一樣只涵蓋單一 worker；比較多 worker 時須各自彙整。重現方式見 `scripts/experiments/embedding-load/query_cache.py`。
- 知識圖譜由 `POST /brain/knowledge/graph/rebuild` 在背景以 graphify 建立，產物在 `graphify-out/`。

檢索（`memory/retrieval.py`、`tools/builtin/knowledge_tools.py`）：

- Hybrid：向量檢索與 FTS 以 RRF 融合（`RAG_RRF_K`），再依相似度門檻過濾；FTS 也命中的段落用較寬的門檻。
- 向量門檻（檢索、FTS 命中、去重、長期記憶合併、夢境整理、無標題 Markdown 的語意切段）一律是 cosine 相似度（0–1，越大越像），每個 embedding 版本一組，定義在 `memory/thresholds.py`；查詢退回另一個版本的索引時，用那個版本的門檻。要調整用 `EMBEDDING_THRESHOLDS` 依版本覆寫，例如 `{"gemma": {"retrieval": 0.68}}`。
- `search_knowledge` 對模型改寫的每條查詢與使用者原句各檢索一次，融合後保留 `KNOWLEDGE_SEARCH_MERGE_LIMIT` 筆（依回覆模式覆寫）。
- 專案開啟圖譜擴展時，依知識圖譜帶入一跳內相關文件的段落，放在結果的 `related`。
- 每筆結果標記 `trust_boundary: untrusted_reference_data`，並產生 citations。

## 對話流程

`POST /brain/chat` 的處理順序：

1. 驗證輸入、載入 session、解析 slash command（`/skill_id ...` 會強制呼叫該技能的工具）。
2. 組 system prompt，包含核心文件、保護規則、請求情境、歷史摘要、回答規則、ASR 詞表、本輪回答語言與長度。記憶開啟時可加入 auto recall 摘要，知識庫內容由工具取得。
3. 執行 agent loop（`core/agent_loop.py`）。
4. 寫入對話並在背景執行 PII 掃描。記憶開啟時另寫入每日日誌，並排程記憶治理。
5. 回應附上 `tool_steps`、citations、`response_time_s`、本輪 `usage` 彙總，以及回答來源 `answer_source`／`knowledge_searched`／`no_answer`（見下方「回答來源」）。
   回答附圖：查完知識庫就在背景請決策鏈從前 5 筆附圖結果選最能回答的一筆，都不相關就不附圖；決策關閉（`CHAT_REFERENCE_MEDIA_DECISION_ENABLED=false`）、逾時或失敗時照舊附第一筆引用的圖。使用者要求再看之前的圖（「再給我看看剛剛那張圖」，每輪決策的 `wants_previous_picture`，只在對話顯示過圖時才問）時，這段對話最近顯示過的 3 張圖連同當時的問題排在候選最前面，不必等查知識庫就開始選；判定否或不確定時流程不變（`TURN_DECISIONS_PREVIOUS_PICTURE_ENABLED=false` 可關掉這一題）。判定為是時 system prompt 加一行當輪提示：圖會附在回答旁邊，只說這是先前的圖、不猜是哪一張也不描述內容（選圖與回答並行，模型看不到結果）、不要呼叫 `request_action` 切換頁面（對話還沒顯示過圖時改提示照實說明）。目前只接 HTTP 聊天，Live 還沒有。

### Agent loop

- 沒有先查（下一條）時第一次 LLM 呼叫必須使用工具（`CHAT_FORCE_KNOWLEDGE_SEARCH`，僅在 `search_knowledge` 有註冊時生效；還要上網或查記憶、這一句沒有文字、或先查關閉時走這條）。模型一次決定要查哪些，沒叫 `search_knowledge` 就自動補一筆；同一輪的工具平行執行。slash command 指定的工具優先。
- 有知識庫的專案一律先查：一般使用者回合不必同時強制上網或查記憶時，改由伺服器先跑 `search_knowledge`（`CHAT_PREFETCH_KNOWLEDGE_SEARCH`，預設開啟）：查詢是使用者原句，加上「上一句問題＋這一句」一條（追問句「那價格呢？」靠它補回主詞），走跟工具同一個實作。結果以一筆已完成的 `search_knowledge` 呼叫（id `prefetch-search-knowledge`，`tool_steps` 第 0 輪）放進對話，第一次 LLM 呼叫不強制工具、提供查完知識庫後的工具（不含 `search_knowledge`），不需要其他工具時一次就答完，省掉只產生工具呼叫的那一次。這一輪系統提示裡「先叫 search_knowledge」的句子改寫成「已經查好」，模型不會照提示重查。這次先查不算模型自選的工具輪：選型題仍在第一次呼叫叫 `filter_products`，之後照下一條的輪數規則，fast 模式仍是最多一輪工具、然後只能作答。模型仍去叫已收回的 `search_knowledge` 時，伺服器提示結果已在上面、要篩選就叫 `filter_products`，這一輪不算（每回合一次），選型題不會因此沒篩選就作答。要不要先查不再由每輪決策的 `needs_knowledge` 判定（`CHAT_PREFETCH_KNOWLEDGE_ALWAYS`，預設開啟）：Clef 實測多數問題落在不確定帶（原本要多一次只為了產生工具呼叫的 LLM 呼叫），還有把門診時間判成否的；閒聊多一次約 0.3 秒檢索。關閉時照決策：是先查、不確定強制工具那一輪、否不查。
- 之後的回合拿掉 `search_knowledge`（`CHAT_ANSWER_PASS_EXCLUDES_KNOWLEDGE_SEARCH`），其他工具照常；最多再追加 `CHAT_MAX_FOLLOWUP_TOOL_ROUNDS` 輪，之後不給工具、只能作答。總回合數受 `AGENT_LOOP_MAX_ROUNDS` 限制。
- 工具收掉、只能作答的第一輪在呼叫前先告訴模型「工具已經用完，直接以文字回答」（每回合一次），不等它先叫一次被收回的工具再催。模型仍呼叫本輪沒提供的工具時，該呼叫不執行並記 warning，要求模型直接用文字回答，避免繞過回覆模式的限制。
- provider 忽略強制 tool_choice 直接回文字時，該文字當作答案。空回覆或把工具呼叫寫成文字時各重試一次。

### 回覆模式

請求欄位 `mode` 選擇深度，未知值退回 `standard`。`GET /brain/chat/modes` 列出目前設定。

| 模式 | 追加工具輪 | 知識融合筆數 | 網路搜尋 | `read_web_page` 網址上限 |
|---|---|---|---|---|
| `fast` | 0 | 3 | 不提供網路工具 | 1 |
| `standard`（預設） | 1 | 5 | 最多 8 筆 | 3 |
| `deep` | 4 | 10 | 最多 12 筆 | 5 |

模式值透過 `core/reply_modes.ModeSettings` 覆寫設定，不修改全域 settings。

### 可合併回合（`turn_id`）

前台在等待回答時可把補充句合併重送：請求帶相同 `session_id`、`turn_id`（1–128 字）與遞增的 `turn_revision`。這類回答先暫存在 `sessions.db`，回應帶 `requires_accept: true`，尚未寫入對話、日誌或記憶。前台收到後呼叫 `POST /brain/chat/accept` 確認；版本已被取代、回合不存在或主體不符時回 `409 TURN_SUPERSEDED`。確認具冪等性，版本比對與寫入在同一個 SQLite 交易內完成。未帶 `turn_id` 的呼叫照常直接寫入；視覺事件不支援這個流程。

### 用戶端斷線時停止生成

`POST /brain/chat` 在生成期間監看 HTTP 連線（Backend 代理在用戶端中斷時會關掉往 Brain 的請求）。斷線時設下這個請求的取消旗標（`core/generation_cancel.py`，以 context var 傳進 `asyncio.to_thread` 與工具執行緒），生成在下一個安全點拋出 `GenerationCancelled`：每次 LLM 呼叫與每個 fallback 站之前、串流 chunk 之間（同時關掉 provider 串流）、每輪工具之前；每輪決策的 `decide()` 也收到同一個 `cancel_event`，進行中的請求立刻放棄。已送出的 LLM 請求收不回來，只是不開下一步。取消時不挑附圖、不呼叫 `finalize_generation`／`stage_turn`，所以不寫對話、日誌、記憶，也不暫存可合併回合；回 499（用戶端已離開），記 `chat_cancelled` 事件（`trace_id`、`stage`、`tool_steps`、`llm_calls`、`elapsed_s`，`cause` 分 `client_disconnect` 與請求逾時的 `deadline`），不記成生成失敗。

### 回答路徑逾時

使用者在等第一個字的路上，每個節點都有自己的短時限，再加上整輪的預算；某一站卡住時換下一站或少帶一個來源作答，不讓使用者等到每一站各自逾時。數值都可用環境變數調整，規格見 `docs/specs/03_BRAIN_SPEC.md` §8.1。

| 節點 | 時限（預設） | 逾時後 |
|---|---|---|
| LLM 連線 | `LLM_CONNECT_TIMEOUT_SECONDS` 3 秒 | 換下一站，原因 `timeout_connect` |
| LLM 串流第一個字／兩個 chunk 之間 | `LLM_FIRST_TOKEN_TIMEOUT_SECONDS` 7 秒（flash-lite 首字約 1.1–1.4 秒） | 換下一站，`timeout_first_token`／`timeout_stall` |
| LLM 串流整段 | `LLM_REQUEST_TIMEOUT_SECONDS` 20 秒 | 換下一站，`timeout_total` |
| LLM 非串流（聊天回合內） | `LLM_NONSTREAM_TIMEOUT_SECONDS` 10 秒 | 換下一站，`timeout_total` |
| 一次 LLM 呼叫跨所有站 | `LLM_FIRST_TOKEN_BUDGET_SECONDS` 15 秒 | 不再開下一站（剩不到 0.5 秒也不開），回 502 `LLM_OVERLOAD`，原因 `budget_exhausted` |
| 整輪（準備、檢索、工具輪） | `CHAT_TURN_BUDGET_SECONDS` 30 秒 | 不再開下一輪工具，用已拿到的工具結果作答；工具逾時也不超過剩下的預算（至少 1 秒） |
| `search_knowledge`（含伺服器先查） | `KNOWLEDGE_SEARCH_TIMEOUT_SECONDS` 6 秒 | 這輪不帶知識庫作答；用到 8 成時就不再查下一條查詢、不做圖譜擴展，帶已查到的段落 |
| 圖譜鄰居擴展 | `KNOWLEDGE_GRAPH_TIMEOUT_SECONDS` 1 秒 | 只用直接命中的段落與已抓到的鄰居 |
| 查詢 embedding | `EMBEDDING_QUERY_TIMEOUT_SECONDS` 2 秒、`EMBEDDING_QUERY_MAX_RETRIES` 1 次 | 逾時或失敗都改用全文檢索查這條，後面的查詢也直接用全文檢索、不再等 embedding（另記一筆 `rag_lexical_fallback`）。全文索引對中文照空白與標點切詞，型號、英文查得到，連在一起的中文詞多半比對不到 |
| 其他工具 | `TOOL_CALL_TIMEOUT_SECONDS` 30 秒（網路搜尋最長約 20 秒） | 工具回錯誤，模型照常作答 |
| 整個請求（保險） | 回合預算＋2×跨站預算＋串流整段＋10 秒，預設 90 秒 | 設下取消旗標、回 504 `GATEWAY_TIMEOUT`（串流是 `error` 事件），記 `chat_deadline_exceeded` |

既有的時限不變：每輪決策 2 秒（每站 0.8 秒）、auto recall 3 秒、Live 預取 1 秒、附圖選擇 1 秒、Jev 定稿判斷 1 秒。

- 非串流呼叫只有在聊天回合內才用 10 秒；建圖譜、正規化、摘要這類不在回合內的呼叫照 `LLM_REQUEST_TIMEOUT_SECONDS` 等完整回應，也沒有跨站預算。embedding 也一樣分開：使用者那一句用短時限，建索引、記憶整理仍是 `EMBEDDING_SERVICE_TIMEOUT` 30 秒、重試 3 次。
- httpx 一個請求只有一個讀取逾時，所以第一個字與串流中斷共用 `LLM_FIRST_TOKEN_TIMEOUT_SECONDS`，以逾時當下有沒有收到字來分 `timeout_first_token` 與 `timeout_stall`；慢慢滴的串流由整段上限切掉。
- 已經有句子送到用戶端的站中途逾時，照舊換下一站重答（`ReplyStream.finish` 補送完整答案），另記 `llm_restart_after_partial_text`。
- 逾時跟其他暫時性錯誤分開記，斷路器仍把它們當暫時性失敗：key pool 短冷卻、`provider_health` 連續 2 次冷卻 60 秒。
- LanceDB 在本機執行、無法中途打斷，向量與全文檢索只量時間記事件；上限由 `search_knowledge` 的工具時限把關。逾時後還在跑的工具與 auto recall 執行緒，跑完時記 `node_orphan_finished`（實際耗時）。

每個節點的每次嘗試記一筆結構化事件，`trace_id` 是這一輪的 trace id（綁在用量 scope 上，準備階段就有）：

- LLM：`llm_route_attempt`，欄位 `node: "llm_hop"`、`provider`、`model`、`hop_index`、`outcome`（成功是 `ok`，失敗是原因碼）、`elapsed_ms`、`mode`（`stream`／`nonstream`）、`timeout_s`、`first_token_ms`、`streamed_chars`、`error_type`、`error`（訊息是空的就用型別名稱）；跨站預算用完記 `llm_chain_budget_exhausted`（`skipped_hops`）。
- 回合的準備階段：`node_attempt`，`node` 為 `chat_thread_wait`（等工作執行緒，`step` 欄標示等哪一步）、`chat_register_turn`、`chat_prepare`、`chat_guardrails`、`chat_session_load`、`chat_turn_decision`、`chat_build_prompt`、`chat_execute`、`chat_agent_setup`、`chat_prefetch_knowledge`，用來分清多人同時問時時間花在哪。所有事件另有毫秒時間 `ts_ms`（`ts` 只到整秒）。
- 檢索與其他節點：`node_attempt`，`node` 為 `rag_embed_query`、`rag_query`、`rag_vector`、`rag_lexical`、`rag_graph`、`auto_recall`，`outcome` 為 `ok`／`empty`／`timeout`／`error`／`skipped`，加上 `component`、`elapsed_ms`、`timeout_s`、`error_type`。工具逾時記 `tool_timeout`（`clamped_by_turn_budget`），整輪預算用完記 `turn_budget_exhausted`。

```json
{"event": "llm_route_attempt", "node": "llm_hop", "trace_id": "4f2c…", "provider": "gemini", "model": "gemini-3.5-flash-lite", "hop_index": 0, "result": "failure", "outcome": "timeout_first_token", "reason": "timeout_first_token", "elapsed_ms": 7003.1, "mode": "stream", "timeout_s": 7.0, "first_token_ms": null, "streamed_chars": 0, "error_type": "LLMTimeoutError", "error": "timeout_first_token after 7.00s (limit 7.00s)", "chain_length": 3}
```

Backend 驗證廠商帳號後，以內部權杖和 `X-OpenVMan-Vendor` 標頭轉送。人設清單採精簡欄位，`/brain/personas/soul`、`/brain/personas/agents` 由已授權專案與角色代號定位唯一檔案（拒絕符號連結與硬連結），`/brain/personas/guardrails` 只能讀；保護規則的寫入只走工作區文件 API，需要 `edit_settings`。知識庫操作複核實際路徑。廠商對話、SSE、歷史及匯出只回產品需要的欄位，工具呼叫、提示脈絡及模型用量保留在伺服器。完整對外契約見 [Backend 規格](../docs/specs/01_BACKEND_SPEC.md#廠商後台四頁與-api-授權)。

角色文件存檔的版本檢查（表格模式、原始文件模式、兩個分頁或兩個帳號同時改同一份時，後存的不會整份蓋掉先存的）：

- `GET /brain/personas/soul`、`GET /brain/personas/agents` 回 `{content, content_hash}`；`content_hash` 與 `GET /knowledge/document` 同一算法（`knowledge.workspace.content_hash`，UTF-8 的 SHA-256 十六進位前 16 碼），表格模式與原始文件模式看到的是同一個版本。檔案不存在時照舊回 404。
- `PUT /brain/personas/soul`、`PUT /brain/personas/agents` 接受選填 `base_hash`：帶了就比對檔案目前內容的雜湊，不符回 409，`detail` 為「這份文件在你編輯時被改過了，請重新載入後再存檔」，檔案不動。檔案還不存在（例如角色第一次存自己的 `AGENTS.md`）時以空字串的雜湊 `e3b0c44298fc1c14` 比對，兩個人同時第一次建立，後存的收到 409。不帶 `base_hash` 時不檢查、照舊整份覆寫（給腳本相容）。成功回 `{status: "ok", content_hash}`，`content_hash` 是下一次 GET 會算出的值（已去掉 BOM、CRLF 換成 LF），下一次存檔直接帶它。
- `PUT /knowledge/document` 帶 `base_hash` 時採同一規則：檔案還不存在也要比對空字串的雜湊（保護規則第一次建立同樣只有先存的成功）；回應另帶新版本的 `content_hash`。`GET /brain/personas/guardrails` 在檔案還不存在時的 `content_hash` 也改成空字串的雜湊，檔案是連結時仍為空字串。
- 比對與寫入在同一把跨行程鎖裡（`knowledge.workspace.document_save_lock`，以 `infra.file_lock` 鎖專案根目錄的 `.document-saves.lock`）；人設 API 與工作區文件 API 共用這把鎖，因為兩邊會存同一份 `SOUL.md`／`AGENTS.md`。廠商權限、連結檢查與路徑解析都不變。

### 逐句串流（`POST /brain/chat/stream`）

與 `POST /brain/chat` 同一個請求與流程（共用 `routes/chat.py` 的 `_generate_chat_response`），回應改成 SSE，讓整合方拿第一句就開始 TTS：

- `event: sentence`，`data: {"index", "text"}`：最終回答每完成一句送一次。
- `event: done`：與 `/chat` 回應完全相同的 JSON，之後結束。
- `event: error`，`data: {"status", "detail"}`：`/chat` 遇到同一個錯誤時的 HTTP 狀態碼與 `detail`，之後結束。請求 body 驗證失敗（422）在串流開始前就以一般 HTTP 回應。

句子來自 `core/reply_stream.py`。`ReplyStream` 以 `text_listener` 傳進 `execute_generation` → `run_agent_loop` → `stream_chat_turn` → `_consume_stream`：每個 provider 嘗試（每一輪、每個 fallback 站）先呼叫 `attempt_started()`，文字 delta 在生成執行緒送進 `SentenceSplitter`，切出的句子以 `loop.call_soon_threadsafe` 放進 `asyncio.Queue`，再由 SSE generator 送出；`done`／`error` 走同一條路，順序不會亂。帶 listener 時，除了強制工具的第一輪之外每一輪都串流（沒有 listener 時照原本的選擇，`/chat` 不變）。串流中出現工具呼叫的片段後就不再轉送那一輪的文字；開頭像 `search_knowledge(` 的文字（模型把工具呼叫寫成純文字，agent loop 會丟掉重來）先扣住不送。生成結束後 `finish(reply)` 補送最終回答還沒送出的部分，所以句子接起來一定等於 `reply`（`/chat` 對回答只做 `strip()`，句子保留中間的空白與換行）；沒有串流的回答（provider 忽略強制工具直接回文字、工具失敗後的補救回答）也在這裡整段切句送出。已送出的句子若不是最終回答的開頭（同一回合先寫字再叫工具、串流到一半換站），那幾句收不回來，最終回答照樣完整送出。

句尾：中日文 `。！？；…`；英文 `. ! ?` 後接空白或文字結束（半形 `?!` 直接接中文也算）；換行。句尾後的收尾引號、括號、`**` 併進同一句；最後一個字元是句尾符號時等下一個 token 再決定。小數、型號、網址沒有空白所以不會被切開；`Mr.`、`e.g.`、清單編號 `1.` 不算句尾。

句子在挑附圖、寫紀錄、`no_answer` 判斷之前送完。寫入、個資掃描、用量、`turn_id` 暫存、斷線取消與 `/chat` 相同：StreamingResponse 在用戶端離開時關掉 generator，generator 設下取消旗標，生成在下一個安全點停下並記 `chat_cancelled`。錯誤記在 `chat_stream_*` log 與 `record_generation_failure("chat_stream", ...)`。

斷線偵測靠最外層的 `infra/client_disconnect.py` ASGI middleware：Starlette 的 `request.is_disconnected()` 在 `BaseHTTPMiddleware`（`metrics_middleware`）後面永遠是 false。Backend 有一份相同的程式碼（`backend/app/client_disconnect.py`），測試會比對兩份。

### 回答來源（`answer_source`）

`POST /brain/chat` 與 `POST /brain/chat/accept` 的回應都有三個欄位，讓整合方決定要不要把回答換成固定的拒答句。只看本輪 `tool_steps` 裡 `search_knowledge` 的引用（含伺服器先查的那一筆）；`search_web`、`search_memory` 的引用、`filter_products` 與 `get_document` 都不算知識庫命中。可合併回合暫存與確認時從同一份 `tool_steps` 算出，兩次的值相同。

| 欄位 | 值 |
|---|---|
| `answer_source` | `qa`：引用裡至少一份文件是 QA 文件（`.doc_meta.json` 的 `source_type` 為 `qa`，即 QA CSV 匯入或 QA 筆記）；`knowledge`：有知識庫引用但都不是 QA 文件；`none`：沒有知識庫引用（沒查、查了沒結果或查詢失敗） |
| `knowledge_searched` | 本輪有沒有呼叫 `search_knowledge`（不論結果） |
| `no_answer` | `knowledge_searched` 為 true 且沒有任何知識庫引用 |

有引用不代表模型真的照著回答，`qa`／`knowledge` 只表示知識庫有命中。對話可使用網路搜尋時，知識庫沒命中但網路有結果的回答也是 `no_answer: true`。檢索門檻刻意放寬（相似度 0.68，接住錯字與跨語言），沾邊卻沒有答案的問題也會帶回段落（2026-10-14 醫院專案問「火星上有幾座醫院？」最高相似度 0.70）；相似度切不乾淨（相關最低 0.711、無關最高 0.719），所以有引用時再以決策鏈問一題 noul「回覆是不是在說查不到」（purpose `no_answer`，`NO_ANSWER_JUDGE_TIMEOUT_SECONDS` 預設 0.8 秒，`NO_ANSWER_JUDGE_ENABLED` 可關），機率 ≥ 0.5 即 `no_answer: true`；逾時或失敗只看引用。10 句真實回覆實測全對、每句約 0.12 秒。

## 工具

內建工具由 `tools/builtin/__init__.py` 註冊，再依回覆模式與專案篩選（`agent_loop._tools_for_mode`、`_tools_for_project`）。工具回傳值一律視為不可信資料，不能授權另一個工具執行。

| 工具 | 用途 | 條件 |
|---|---|---|
| `search_knowledge` | 檢索專案知識庫，參數 `queries`（陣列）、`top_k` | 一般回合第一輪必定執行 |
| `get_document` | 讀取 workspace 內單一文件（`TOOL_DOCUMENT_CHAR_LIMIT` 截斷） | |
| `filter_products` | 依產品規格表篩選、排序產品 | 專案至少有一份 `knowledge/products/<商品線>/_catalog.yaml` 才提供 |
| `search_memory` | 檢索 `memories` 表 | |
| `save_memory` | 寫入長期記憶 | 僅在使用者本輪明確要求記住時執行 |
| `search_web` | 透過 2md 搜尋公開網路，結果以 embedding 對原句重排並過濾 | 全站 `URL2MD_SEARCH_ENABLED` 與呼叫者皆允許，且回覆模式支援網路工具 |
| `read_web_page` | 透過 2md 將網頁、PDF 等轉成 Markdown，參數 `urls` 一次帶多個 | 全站 `URL2MD_READ_ENABLED` 與呼叫者皆允許，且回覆模式支援網路工具 |
| `publish_wiki` | 發布長篇報告到設定的 Wiki，只回傳公開 `shareUrl`。預設關閉：`WIKI_PUBLISH_ENABLED=true` 且設定 `WIKI_API_BASE_URL` 才提供，會把內容送到外部站台 | `WIKI_PUBLISH_ENABLED`、`WIKI_API_BASE_URL` |
| `graph_query`、`graph_explain`、`graph_status` | 查詢專案知識圖譜；未建圖時提示使用者到後台重建 | |
| `request_action` | 向使用者提議動作卡片（`rebuild_graph` 需確認、`open_graph_view` 切換頁面），工具本身不執行 | |
| `query_faq`、`query_order` | 示範用工具，讀 `tools/mock_data.py` 的假資料 | |

全站停用的網路與 Wiki 工具不會註冊給 HTTP Chat 或宣告給 Gemini Live。修改全站開關後需重啟 Brain。天氣等即時資訊走 `search_web`。

技能（skills）放在 `brain/skills/<id>/`（共用）或 `brain/data/projects/<project_id>/skills/<id>/`（專案），各含 `skill.yaml` 與 `main.py`，工具動態註冊。技能 ID 只收英文字母、數字與底線且不能以數字開頭（會變成目錄與函式名稱）；技能檔案 API 不能上傳或替換 `main.py`，正式環境的技能原始碼應唯讀並經 code review。共用技能在後台唯讀，內容改 repo 再部署；經 Backend 只有最高管理員（ROOT）能啟用／停用共用技能，改檔案、刪除、建立一律拒絕。專案技能需要該專案的編輯權。內建技能有 `graphify`、`weather`、`joke` 與 `a2a`；`a2a` 經 Backend internal facade 呼叫，Backend 的 `A2A_ENABLED` 預設關閉，正式環境未啟用。

### 產品規格篩選（`filter_products`）

選型問題（「3 吋、揚程 20 米以上有哪幾款」）需要完整清單，相似度檢索容易漏款或排錯，因此另以規格表篩選。每條商品線在 `knowledge/products/<商品線>/` 放：

- `_catalog.yaml`：`title`、`key`（產品代號欄位，預設 `model`，型別須為 text）、`fields`（每欄 `label`、`type` 為 `number`／`text`／`number_set`、`unit`、`description`）、`notes`（給模型的注意事項，例如單位換算）。欄位由各專案自訂。這是系統設定檔：`GET /knowledge/base/documents` 不列出（後台文件樹看不到，搜尋索引照舊），資料夾只剩它時 `DELETE /knowledge/directory` 回 400 並說明原因，不會刪掉。
- 每個產品一篇 Markdown，YAML frontmatter 放規格值，缺值填 `null`；正文照常進知識索引。停用的文件不列入；格式不對的筆記略過，並在結果的 `skipped_notes` 回報。

每個商品線資料夾是一份獨立的型錄（`knowledge/product_catalog.py` 的 `load_product_catalogs`），欄位、標題、`key` 各自定義，解析結果以資料夾為單位快取。直接放在 `knowledge/products/_catalog.yaml` 的舊版面仍可讀，型錄名稱記為 `products`，只收 `products/` 底下、不在任何商品線資料夾裡的筆記；新舊並存時兩份都列出，舊版面排第一。某一份型錄格式壞掉時，錯誤訊息前面帶資料夾名稱。

只有一份型錄時，工具說明、參數與系統提示和單一型錄時代一字不差（`tests/knowledge/fixtures/product_tool_single_catalog.json` 鎖住）。兩份以上時參數多一個必填的 `catalog`（各資料夾名稱的 enum），說明分段列出每份型錄的標題、款數與欄位，`field` 的 enum 是所有欄位的聯集；呼叫時照所選型錄驗證，沒給 `catalog`、給了不存在的名稱或用了別份型錄的欄位，都回中文錯誤。系統提示的範圍句列出所有型錄標題。兩份型錄同時存在時的回答品質還沒有實測過。

把既有的 `knowledge/products/` 搬成商品線資料夾，用 `knowledge/folder_move.py` 的 `move_knowledge_folder("knowledge/products", "knowledge/products/<商品線>", project_id)`：檔案一次改名（含 `_catalog.yaml` 這類不在文件列表裡的檔案），`.doc_meta.json` 寫一次，向量表與全文索引只重建一次（`rename_many_document_records`，不重新 embedding）。逐檔搬移每份都會重建一次整張表。資料夾裡有掛在快速問答的文件時拒絕搬移。

搬檔（單一文件搬移與 `move_knowledge_folder`）時，圖譜快取一併換成新路徑（`knowledge/graph.py` 的 `rename_graph_sources`）：`graph_index_state.json` 的指紋、`graphify-out/fragments/` 的抽取結果，以及現有 `graph.json`／`extract.json` 裡的來源路徑。內容沒變，下一次重建不會把搬過的文件重新交給 LLM 抽取，重建前搜尋結果也對得上圖譜節點。

參數是結構化的 `scenarios[]`，每個情境有 `name`、`conditions[]`（`{field, op, value}`，全部成立才算符合）、`sort[]`（`{field, direction}`，`direction` 為 `asc`／`desc`）與選填的 `limit`。運算子 `eq ne lt lte gt gte in contains`；`value` 一律是字串，依欄位型別轉成數字，`in` 用逗號分隔（例如 `"1,3"`）。「A 或 B」在同一欄位用 `in`，跨欄位或不同需求（例如兩個現場）拆成不同情境。`field` 以該專案的欄位做 enum。每個情境回傳：

- `matches`：符合的產品，附全部規格值與文件路徑（模型常只篩不排序，題目要的數字仍要在結果裡）；排序欄缺值的排最後。
- `unknown`：用到的欄位是 null，不能視為不符合。
- `excluded_count`：確定不符合的數量。

`conditions` 必填；查全部產品時明確給 `[]`。`sort` 可省略或給 `[]`，不能用 `null`、布林或物件代替陣列。舊 `where` 格式及未知的頂層／情境欄位會明確報錯，不能被忽略後變成無條件查詢。`limit` 可省略或為 `null`、正整數；相容供應商整數浮點值（如 `1.0`）與 `0` 表示不限，布林、字串及其他型別不接受。錯誤透過既有工具錯誤回覆提供原因，不回傳放寬條件的候選清單。

工具說明會帶入該專案的欄位與單位；有規格表的專案，系統提示另有一條規則，要求選型、比較、極值類問題在第一輪同時呼叫 `filter_products` 與 `search_knowledge`（伺服器已先查好知識庫時只叫 `filter_products`，見「Agent loop」），並以 `matches` 為準列產品，所以 `fast` 模式（不准追加工具）也用得到。規則同時寫明規格表只收錄 `title` 所列的範圍，問題不限這些產品時，範圍外的款式依檢索片段補列；規格表沒收齊全部產品時，`title` 要寫清楚涵蓋哪些系列。範例規格表見 [`scripts/experiments/product-notes/catalog/_catalog.yaml`](../scripts/experiments/product-notes/catalog/_catalog.yaml)，設計見 [docs/plans/product-spec-filter.md](../docs/plans/product-spec-filter.md)。

### 網路工具（2md）

Backend 對一般及串流對話、Gemini Live 傳入可信 `X-OpenVMan-Web-Search` 標頭，使用登入帳號、帳號 API 金鑰所屬帳號或網站嵌入金鑰的 `web_search_access` 設定。`0` 表示關閉，Brain 會從提示與工具宣告排除 `search_web`、`read_web_page`，並跳過預取、拒絕工具執行。`1` 允許使用全站已開啟的網路工具。A2A、排程等未帶標頭的內部呼叫沿用全站工具開關。帳號與金鑰的設定方式見 [帳號管理手冊](../docs/operations/account-administration.md#網路搜尋)。

- **目前沒有內建端點**（2026-12-04 撤掉舊的 2md 端點，結果太差）：`core/two_md_defaults.TWO_MD_BASE_URLS` 是空的，沒設 `URL2MD_BASE_URLS` 時 `search_web`、`read_web_page` 不註冊給對話也不宣告給 Gemini Live，帳號的 `web_search_access` 勾了也沒有作用；後台的「可用網路搜尋」與知識庫「貼網址匯入」暫時藏起來（`frontend/admin/src/features.ts`）。之後換好用的服務再設端點、改回開關。以下說明端點設定後的行為；舊版端點順序以匿名示例域名表示：`https://web-primary.example.com` → `https://web-fallback.example.com` → `https://web-tertiary.example.com`。`URL2MD_BASE_URLS` 可整份覆寫；未設定時才讀舊的 `URL2MD_PRIMARY_URL`、`URL2MD_FALLBACK_URLS`。
- 同一個請求依序嘗試端點，不平行呼叫；整條鏈共用 `URL2MD_TOTAL_BUDGET_S`。只有網路錯誤、逾時與 HTTP 408／425／429／5xx 才換下一台，其他 4xx 立即結束；重試間隔為 full-jitter。
- 連續失敗的端點暫停 `URL2MD_CIRCUIT_COOLDOWN_S` 秒。設定 `REDIS_URL` 時多個 worker 共用 circuit 與 half-open lease；Redis 不可用時退回 process-local，不會把網頁正文寫進 Redis。
- `read_web_page` 只接受解析到公開位址的 HTTP(S) URL，拒絕 private、loopback、link-local、reserved、multicast 與 unspecified 位址。
- 2md 與 Wiki 呼叫目前不帶認證。外部錯誤包成 tool error 交回 agent loop；密鑰不得放進工具參數或發布內容。

## 專案回答功能

後台「專案管理 → 回答功能」使用工作區的 `.kb_settings.json`。新專案的 `memory_enabled`、`graph_enabled` 皆為 `false`；建立表單上勾選的項目會在專案建好後立刻以 `PATCH /knowledge/features` 打開，失敗時提示到「回答功能」重設。設定檔裡沒有某個開關欄位時視為開啟，所以升版前就存在的專案、從備份還原或回滾過的專案都維持原本行為，不需要遷移。設定檔損壞或欄位不是布林值時視為關閉；在損壞的設定檔上存語言分流時，兩個開關會明寫為關閉。只改語言分流不會補寫開關欄位。

- **記憶**關閉時，HTTP chat 略過 auto recall 與其 Jev 過濾／LLM 摘要，不把 `MEMORY.md` 放進提示詞。HTTP chat 與 Gemini Live 都略過每輪的 `needs_memory` 分類、停用 `search_memory`／`save_memory` 和每日日誌。Live 依開關組裝 Gemini 的記憶上下文與工具宣告。調整開關後，既有連線會在當前回合結束、下次收到輸入時重連。每日摘要與索引維護跳過該專案。對話歷史、匯出與備份照常讀寫 SQLite。既有日誌與長期記憶保留，另有 Dreaming Light Phase 會讀每日日誌的摘要。
- **知識圖譜擴展**關閉時，`search_knowledge.related` 為空，引用僅來自直接命中的段落。模型的 `graph_query`、`graph_explain`、`graph_status` 和共用 `graphify:run` 不可用。後台仍可查看與重建知識圖譜。

專案讀取權可用 `GET /api/v1/knowledge/settings?project_id=...` 讀取兩個開關。具「改其他設定」的內部帳號可用 `PATCH /api/v1/knowledge/features` 傳入 `project_id` 及至少一個布林開關，回應更新後的完整設定。語言分流與回答秒數沿用 `PUT /api/v1/knowledge/settings`。

## 記憶

- 短期記憶：session 與訊息存在專案的 `sessions.db`。prompt 帶最近的對話並附上較早歷史的摘要（`SHORT_TERM_MEMORY_ROUNDS`、`MAX_SESSION_ROUNDS`）；超過 `MAX_SESSION_TTL_MINUTES` 未更新的 session 與空 session 會被清理。
- 對話紀錄：`conversations`、`conversation_messages` 與進行中的狀態分開，不會到期也沒有輪數上限，只有明確刪除才會消失。後台查詢、匯出與每日備份都讀這裡。
- 對話開啟者：`sessions.owner` 與 `conversations.owner` 記開這段對話的呼叫者（`<principal 類型>:<id>`，例如 `user:<帳號 id>`，寫法統一由 `safety/internal_auth.principal_key` 產生）。每條會建立 session 的寫入都帶著它：文字問答的開始、回答寫入與送達確認（`chat_turns` 登記與 accept）、Gemini Live 的開場、前台送來的文字與轉錄存檔；即時狀態那一列在第一句話前被閒置清掉、或生成途中到期時，重建的那一列也記得同一個開啟者。只在建立那一列時寫入，之後別人續接同一個 id 不會換主人；欄位加上前的舊對話留 NULL，沒有呼叫者的內部寫入（`/internal/enrich`）也不帶。`POST /brain/internal/conversations/delete-owned`（內部 token，`{project_id, owners}`，`owners` 必須是非空的 `<類型>:<id>` 清單，空值 422）刪掉該專案裡開啟者在清單中的對話，連同即時狀態，回 `{project_id, deleted}`。挑選與刪除在同一個 SQLite 寫入交易（`BEGIN IMMEDIATE`）裡：以對話紀錄的開啟者為準，還沒有紀錄時才看即時狀態；即時狀態那一列已被別人用同一個 id 重建（開啟者不同且不是 NULL）時整個 id 都不碰。專案資料夾不存在（專案已刪）時直接回 `deleted: 0`，不會把資料夾建回來。Backend 的壓測關閉與清理用它清測試對話。
- 每日日誌：每輪對話的摘要追加到 `memory/<persona_id>/YYYY-MM-DD.md`（以 fingerprint 去重），記憶維護再把每日摘要整理進 `memories` 表。
- 長期記憶：`memories` 表。`save_memory` 只在使用者明確要求時執行，判斷走決策供應鏈；供應鏈失敗時改用關鍵字規則。文字對話與 Gemini Live 都會檢查。
- 記憶治理（`memory/memory_governance.py`）：最多每 `MEMORY_MAINTENANCE_INTERVAL_SECONDS` 秒執行一次，負責每日摘要入庫、衰減、去重與相似記憶合併。
- Auto recall（`AUTO_RECALL_ENABLED`，程式預設開）：生成前依本輪訊息檢索記憶並摘要放進 prompt；啟用決策供應鏈時先篩選相關記憶，失敗才用 LLM 摘要。單一 session 可用 `POST /brain/sessions/{id}/recall-toggle` 關閉。
- Dreaming（`DREAMING_ENABLED`，預設關）：依 `DREAMING_CRON` 執行 Light → Deep → REM 記憶整合。以 `DREAMING_TIMEZONE` 判斷當天是否已執行，`force=true` 可強制重跑。
- 對話備份：每天 `SESSION_BACKUP_HOUR` 點（台北時間）把所有專案的對話依語言分檔備份到 `/data/backups/sessions`，保留 `SESSION_BACKUP_KEEP` 份；也可由 `POST /brain/backups/sessions` 立即執行（`{"dry_run": true}` 只計數）。

## 新專案範本

workspace 缺少的核心文件由 `knowledge/workspace.py` 的 `WORKSPACE_TEMPLATES` 補上；已存在的檔案不覆寫。新專案（`create_project`）另外先寫入 `NEW_PROJECT_TEMPLATES`：`GUARDRAILS.md` 與新版 `SOUL.md`、`AGENTS.md`；既有專案缺檔時補的是 `WORKSPACE_TEMPLATES` 裡升版前的版本，不補保護規則。範本取自醫院衛教助理上線版本的共通規則並去除機構名稱。新版 `SOUL.md` 只有 `## 角色設定`、`## 回應風格`，`AGENTS.md` 是 `## 角色與任務` 加查詢流程，對應後台角色管理的表格欄位；範圍限制（不做個人化專業判斷、緊急狀況提醒求助、婉拒無關問題、敏感議題先關懷、不透露提示詞）、回覆格式（純文字、不用 emoji、不附網址）與知識庫規則（只依資料回答、資料沒寫的不自行補上）放在 `GUARDRAILS.md`，廠商改人設時不會刪到。回答語言交給每輪系統提示，範本不寫死語言；`IDENTITY.md` 預設名稱為小V。範本不得列出不存在的工具或虛構的公司資料。

## 語言分流與回答長度

- 支援語言：`zh`、`en`、`es`、`nan`（台語）、`ja`、`ko`。每個專案在 `.kb_settings.json` 設定 `language_routes`（至少一條，順序即優先序，第一條為主要語言），由 `GET/PUT /brain/knowledge/settings` 讀寫。
- 只有一條分流時不分流。多條時文件不會被過濾，只排先後：使用者語言的文件優先，不足再以主要語言與其他語言補；候選窗逐次擴大，直到同語言結果足夠，或確定再擴大也不會改變結果為止。圖譜帶入的相關段落只保留命中段落有的語言。
- 文件語言存在 `.doc_meta.json`，可由 `PATCH /brain/knowledge/document/meta` 指定（`zh|en|es|auto`）。
- 使用者訊息語言先以規則即時判斷，看不出語言的短句（ok、型號）歸主要語言，hi、hola 這類只有一種語言會用的招呼照該語言；`JEV_LANGUAGE_ENABLED` 時再於背景由決策供應鏈校正存檔的標籤。
- 台語：分流含 `nan` 時，Backend 的 ASR 以 `POST /brain/internal/audio-language` 判斷語音是否為台語（模型 `LIVE_AUDIO_LANGUAGE_ID_MODEL`），判定為台語時以台語文件優先檢索。`AUDIO_LANGUAGE_DECISION_ENABLED=true` 時（預設關閉），這個端點與 Live 的台語判斷會同時問 Gemini Decisions（`AUDIO_LANGUAGE_DECISION_MODEL`，預設 `gemini-decision-1`）：一次問「是不是華語／英語／西語／日語／韓語」五題是非題，華語 ≥ 0.8 或英西 ≥ 0.75 判為該語言，華語 ≤ 0.65 且五題外語都 < 0.5 判為台語，其餘情況、失敗或逾時（`AUDIO_LANGUAGE_DECISION_TIMEOUT_SECONDS`，預設 2 秒）等原本的模型。金鑰與用量歸屬沿用專案的 Gemini 金鑰；每句分數記在 log 事件 `audio_language_decision`。
- 使用者選的語言（`POST /brain/chat` 選填 `preferred_language`，`zh|en|es|nan|ja|ko`，其他值回 422）：整合方讓使用者一開始選台語／華語／英文時帶入，只是參考、不鎖定。它取代主要語言當退路：看不出語言的短句與型號用它回答、存訊息語言標籤、決定檢索語言，並以 `user_preferred_language` 放進每輪決策的 evidence；使用者這句話看得出語言（英文句、中文句）或明講要哪種語言時仍照使用者，提示詞不會要求硬用選的語言。選 `nan` 時，中文字的句子（含看不出語言的短句）跟 ASR 聽出台語一樣以台語文件優先檢索、回答用繁體中文；看得出是其他語言的句子照那個語言。只作用在當次請求，不存進 session，每次請求都要帶。Live 沒有這個欄位。
- 指定語言（`POST /brain/chat`、`/brain/chat/stream` 選填 `language`，`zh|en|es|ja|ko`，不收 `nan`，其他值回 422）：與 `preferred_language` 不同，這是鎖定。整輪的回覆語言與檢索語言固定為它，不看使用者這句話的語言，也不看決策的 `requested_response_language`；決策關閉或失敗時照鎖，不退回偵測。prompt 寫明「一律用某語言回答，即使使用者用其他語言」，決策 evidence 多一個 `locked_language`。`search_knowledge` 同時改嚴格語言檢索（`active_retrieval_language_strict`）：`search_records(strict_language=True)` 只留語言等於 `language` 的段落（混語言 CSV 每題的 `language` 優先，否則看文件語言），不論專案有幾條分流都過濾，在 top_k 截斷之前做，候選窗會擴大到同語言夠多或掃完為止；該語言沒有紀錄就回空，不改查別的語言，圖譜帶入的相關段落也只留該語言。兩個欄位都帶時以 `language` 為準，只帶 `preferred_language` 時行為不變。快速問答沒有不經檢索的直接比對路徑，聊天時的題目都是索引後的段落，由同一個過濾涵蓋。只作用在當次請求。Live 見下一條。
- Live 的指定語言：Backend 把 WebSocket `client_init` 的 `capabilities.language`（`zh|en|es|ja|ko`，其他值忽略）放進 `relay_init.language`，Brain 只接受這五個值，其他當作沒帶；語言改變時 Backend 會重建 relay。session 有鎖定語言時：每輪決策帶 `locked_language`；文字輪的 server envelope 一律帶 `policy.response_language`／`retrieval_language`（決策停用或失敗時也帶）；語音輪沒有 envelope，改由系統指令寫明回答語言；`search_knowledge`（預取與模型自己呼叫）用鎖定語言並走 `strict_language`，決策沒給檢索語言時也守住。沒帶時行為完全不變。
- 分流兩條以上時，system prompt（文字對話與 Live 都有）列出專案會說的語言（國語、台語、英文…），模型被問到會說什麼語言時照實回答（`core/prompt_templates.supported_languages_line`）；只有一條分流不寫，免得模型拒絕用其他語言回答。
- 每輪 system prompt 結尾指定回答語言，並依 `reply_seconds`（預設 20 秒，0 為不限制，上限 120）換算成字數上限：中日韓每秒 4 字，其他語言每秒 1.5 個單字（`core/prompt_templates.reply_length_line`）。只靠提示詞，不截斷輸出。
- ASR 詞表：workspace 的 `ASR_PROMPT.md` 為選填，`#` 開頭為說明，其餘最多 800 字放進每輪 prompt，提醒模型訊息可能是語音辨識結果；可寫「常見誤聽：A→B」對照。`GET /brain/internal/asr-glossary` 只回正確詞（不含對照行）給 Backend 的辨識引擎：`terms` 是整串前文（最多 2000 字），`vocabulary` 是以頓號、逗號、分號或換行切開的逐詞清單（含空白的詞算一個，去重，最多 100 個），給 Gemini 串流的 `customVocabulary`。檔案缺失或讀取失敗時忽略；內容經 HTML 跳脫後放在 `<glossary>` 內，明確標示為參考資料而非指令。
- 台語讀音表存在 workspace 根目錄的 `TTS_PRONUNCIATION.md`。每行填「詞 = 台羅」，例如 `哺乳室 = tshī-ling-sik`。等號兩側空白可省略，`#` 開頭的說明、空行和不合格行會略過。詞與台羅皆必須有內容，且不可包含 `{}｛｝|｜`，詞也不可含 `=`。只採用前 500 條有效資料，同詞以其中最後一條為準。檔案不進知識索引。
- Backend 以 `X-Internal-Token` 呼叫 `GET /brain/internal/tts-pronunciation`，查詢參數為 `project_id`，回傳 `entries`（每筆含 `word`、`lomaji`）和 `version`（完整檔案 SHA-256 前 12 碼）。檔案缺失或讀取失敗時回空陣列與空版本。Backend 快取讀音表 60 秒，只供 VoxCPM 合成。
- 全引擎語音讀法表存在 workspace 根目錄的 `TTS_SPOKEN.md`，可在後台「語音 → 聲音試聽」編輯。每行填「原文 = 念法」，例如 `EVAK = Ee-vak`；比對區分大小寫，念法或原文含 `{ } |` 的行會略過（避免被當成台語發音標記）。等號兩側空白可省略，`#` 開頭的說明、空行與任一側為空的行會略過；只採用前 500 條有效資料，同原文以其中最後一條為準，檔案不進知識索引。Backend 以 `X-Internal-Token` 呼叫 `GET /brain/internal/tts-spoken`（回傳 `entries` 的 `source`／`spoken` 與 12 碼 `version`），快取 60 秒並套用於所有 TTS 引擎。
- ASR 定稿判斷：`POST /brain/internal/asr-judge` 在 Gemini Live 串流辨識的定稿與最後暫定字幕不同時，由決策供應鏈判斷送哪一句；暫定字幕需明顯較佳才換，供應鏈關閉、逾時或失敗都照定稿（`ASR_FINAL_JUDGE_ENABLED`、`ASR_FINAL_JUDGE_TIMEOUT_SECONDS`）。

## 決策供應鏈

Brain 以 `core/decision_router.py` 將 typed decisions 送到管理者設定的順序。預設順序是 Clef 主端點、Clef 備援端點、Jev、OpenAI Decisions，其中 Clef 備援（CPU 機器，達不到每站時限）預設不啟用。ROOT 在 Admin「System → 模型供應商」頁可調整順序與啟用狀態，管理各供應商的 key；key 加密存在 Backend 資料庫，Brain 透過 `X-Internal-Token` 向 `GET /api/v1/internal/model-providers` 取 `decision` 段，10 秒快取（`core/model_provider_config.py`）。Clef key 可選；Jev 使用 `TYPESAFE_API_KEY`，OpenAI 使用 `OPENAI_API_KEY`。部署環境變數作為後台尚未覆寫時的預設值；「移除後台金鑰，改用 .env」會清除後台覆寫。

以下自架端點使用匿名示例域名；請依管理者設定替換。

| Hop | 端點／model | 驗證與 contract |
|---|---|---|
| Clef 主 | `https://decision-primary.example.com/v1/systemone`、`clef-flash` | 選填 Bearer key；System One JSON 的 `state`、`questions`，支援 `noul`／`choice`／`score`，回應為 `answers` 與 `usage` |
| Clef 備援 | `https://decision-fallback.example.com/v1/systemone`、`clef-flash` | 與 Clef 主端點共用 key 與 contract |
| Jev | `${JEV_BASE_URL}/v1/systemone`、`jev-latest` | `Authorization: Bearer TYPESAFE_API_KEY`；沿用 System One request／response |
| OpenAI Decisions | `https://api.openai.com/v1/decisions`、`gpt-6-luna` | `Authorization: Bearer OPENAI_API_KEY`；`input` 加 `questions[]`，`noul` 轉成 `predicate`，支援 `choice`／`score`，解析 `answers[]`；[官方文件](https://developers.openai.com/api/docs/guides/decisions)目前標示 public beta |

所有 provider 共用 `noul`、`choice`、`score` normalized contract。Brain 依序嘗試啟用且符合 key 條件的 hop；超時、連線／HTTP 錯誤、拒答或無效答案會進下一個 hop；超過單次 request deadline 後交回 feature 原本的安全退路。每個 hop 以 provider、model、用途、耗時、狀態與供應商回傳的 token usage 寫入 usage ledger，不保存判斷原文或 key。Jev、OpenAI 與 Clef 會收到該次判斷的 `state` 與問題；內容可能包含使用者訊息、記憶或語音辨識文字，外送前需依部署的資料處理政策管理。現有 `core/jev_client.py` 是相容 facade，供既有 feature call sites 呼叫共用 broker。

Backend 的 `GuardAgent` 先跑本地規則；規則無法分類時呼叫 Brain `POST /internal/decision`，整體逾時或供應鏈失敗時維持保守 STOP。`POST /internal/decision` 僅接受 `X-Internal-Token`，一次最多 32 個 typed questions。

## 每輪對話決策

`TURN_DECISIONS_ENABLED` 與 retrieval／language／tone 三個分組開關預設開啟。Brain 對 HTTP Chat user turn 與送入 Gemini Live `send_text_turn()` 的 finalized text／ASR text 組成一次 batch；同一 turn 的工具呼叫不重跑 batch。Live 原始 PCM 仍使用既有串流生成；當 Gemini 送來 finalized transcription 時，Brain 會分類並用於其後的 retrieval/tool policy，該音訊回合已開始的回覆仍沿用 Live session baseline 語言與 tone。Evidence 包含原句（最多 6,000 字元）、最近 6 則 user／assistant 歷史（每則最多 600 字，總計不超過 evidence 上限）、ASR `speech_language`、專案主要語言、整合方帶的 `preferred_language`（有帶才放，欄位 `user_preferred_language`）、支援語言代碼和 allowlisted read-tool 名稱。不送 system/persona prompt、帳號 ID、秘密、工具結果或 knowledge 內容。固定 question IDs 包含 `needs_knowledge`、`needs_web`、`needs_memory`、`turn_intent`、`uses_{zh,en,es,nan,ja,ko,other}`、`dominant_language`、`requested_response_language` 與 `tone`；輸出只接受 typed `noul`／`choice` 值，不接受 provider 生成的自由文字指令。

檢索需求分開判斷：明確不需要專案知識時可以略過強制 RAG，web／memory 仍可同時需要。低信心時維持既有檢索政策；Fast mode、工具 registry、專案權限與 session recall toggle 仍由既有程式限制。`needs_memory=true` 使用 `search_memory` 並略過同回合重複 auto recall；session 關閉記憶召回時不會強制 memory read。`needs_memory=false` 可略過 auto recall；任何結果都不會授權 `save_memory`。

輸入語言、knowledge retrieval language、明確回覆語言和當輪 tone 是不同欄位。使用者明確要求的回覆語言優先於輸入／ASR 語言；回覆語言不會覆寫檢索語言或 TTS 的 speech-language。Tone 只映射清楚、同理、急迫優先等當輪措辭，低信心沿用 persona，不記入持久記憶。

Noul positive 門檻為 0.7、negative 門檻為 0.1；choice confidence 至少 0.8 且第一名領先至少 0.2 才採用，其他情況逐信號棄權。預設 budget 為整輪 2 秒、每 hop 最多 0.4 秒。四個 provider 全部失敗、設定取不到或逾時時，Chat 按既有 RAG／recall／語言／persona 規則繼續生成；同一回合不重試失效的決策鏈。Live raw PCM partial 不觸發決策；正式 `send_text_turn()` 會使用 server-owned envelope 並完整套用 language/tone policy。Live 內部 ASR transcription 在原音訊回覆已啟動後才到達，因此只影響該回合其後的合法 reads；該音訊回覆維持 session baseline 語言與 tone。這是目前 Gemini Developer API Live WebSocket 對 setup config 固定的限制。可用環境變數調整總開關、分組、門檻與時間；詳細欄位見 `.env.example` 與 `api/config.py`。

### 前台決策 Debug

虛擬人舞台的「決策 Debug」預設關閉，只有 admin／root 的正式登入看得到：Brain 只在 `X-OpenVMan-Role` 是 admin／root 且不是 embed／API 金鑰時才回傳判讀（HTTP 的 `decision_debug` 與 Live 的 `set_decision_debug` 都檢查，`safety/internal_auth.may_see_decision_debug`），展場用的一般與臨時帳號拿不到情緒機率與模型名稱。開啟後先顯示一行摘要（供應商・耗時・語氣），按「詳細」才展開；展開後會顯示真實供應商（Gemini、Clef 主／備援、Jev、OpenAI 或 baseline）、耗時、14 個固定判讀項目、noul 成立機率、choice 信心度、是否達到採用門檻，以及實際套用策略。「挫折／不耐煩」對應現有 `frustrated` code；分類不確定時顯示棄權。

HTTP `POST /chat` 接受 boolean `decision_debug`（預設 false），只有 true 時才在回應頂層加入 `decision_debug`。欄位是 `turn_id/status/provider/hop_id/model/elapsed_ms/signals/policy`，只含固定代碼與數值，不含原句、帳號、prompt、工具資料或自由文字理由。診斷在 delivery 暫存完成後加入回應，接受回覆時不保存。Live 使用 `set_decision_debug {enabled}` 開關及 `server_decision_debug {session_id, scope, diagnostics, client_turn_id?}` 事件；scope 是 `text` 或 `audio_retrieval_only`。Live 文字輸入的 `user_speak.turn_id` 會由 `client_turn_id` 回傳配對，原始音訊以 `user_transcription.decision_turn_id` 與 diagnostic turn ID 配對；前台拒絕舊回合事件。所有資料僅供當輪前台記憶體檢視，關閉面板、換專案／session 或開始新回合即清除。

驗收：開啟面板後問「我很不耐煩，直接講重點」，核對情緒原始 code、信心度與實際採用語氣；再問產品或明確指定英文回答，核對 knowledge/web/memory 與語言結果。把供應商停用後面板會顯示 fallback／disabled，對話仍可繼續。

### 手動驗收

1. 問候：「早安，今天還好嗎？」確認正常回覆、不執行強制 knowledge search。
2. 產品追問：先談產品，再問「那它有保固嗎？」確認沿用前文並先查 knowledge。
3. 多來源：問某產品「今天是否仍有供貨？」確認 knowledge 與 web 可同時讀取；停用 web 或使用 fast mode 時，確認 web tool 不會執行。
4. 語言／語氣：用中文問並指定英文回答，確認 retrieval language 保持中文、回答提示為英文；困惑或急迫訊號只改措辭，不改答案依據與長度限制。
5. 故障退路：依序讓 Clef 主、Clef 備援、Jev、OpenAI hop 失敗或停用，確認 Chat 仍用既有 RAG／語言／persona 路徑回答；Live 新 turn 不沿用前一輪語言或 tone。

本機模擬矩陣與 tool-count／端到端延遲比較尚未建立；這些指標需要獨立人工標籤案例與可用 provider 測試設定，完成前以 focused tests 與 Brain 非 integration suite 驗證程式退路。

## 隱私過濾

`PRIVACY_FILTER_ENABLED`（預設關）設為 true 時，使用者每句話在背景問決策服務有沒有個資（`privacy/detector.py`）：先問一題「有沒有任何個資」（約 0.11 秒），有才再問是哪幾類（姓名、電話、身分證／病歷／卡號等識別號碼、住址、Email、出生日期、密碼或驗證碼，每類一題 noul，機率 ≥ 0.5 算有；總判斷說有、細項都沒過時記 `unclassified`）。走跟當輪決策一樣的決策鏈（後台「模型供應商」的決策順序依序備援）。只偵測、不修改送出的內容，也不掃工具結果與模型回覆；結果寫入稽核事件，並存到該則使用者訊息的 `privacy_warning` 中繼資料，回應以 `pii_pending` 表示掃描尚未完成。同時在掃的超過 `PRIVACY_MAX_INFLIGHT`（預設 2）就跳過該句，逾時 `PRIVACY_CLEF_TIMEOUT_SECONDS`（預設 3 秒）或失敗都當作沒掃，不影響對話；決策斷路器把這個用途記為 `privacy`。命中 `PRIVACY_FILTER_BLOCK_CATEGORIES`（預設 `secret`）時記 warning。

## 用量帳本

`brain/data/usage.db` 是跨專案共用的 append-only SQLite 帳本，由 Brain 單一擁有。每筆事件記錄 provider、model、延遲、token 數，以及 `user_id`、`principal_type`、`principal_id`、`project_id`、`session_id`、`trace_id` 與 `kind`。

寫入不在回覆路徑上等 SQLite：`record_usage_event` 只把事件排進本 process 的佇列，由一條背景執行緒以常駐連線批次寫入（每 0.5 秒或滿 100 筆一個交易）。資料庫被其他 worker 鎖住時保留整批退避重試；佇列滿 10,000 筆才丟新事件並記 warning。數字存不進 SQLite 的事件（NaN、Infinity、超出 64 位元的 token 數）在入列前就拒絕；整批因其他原因寫不進去時逐筆重寫，只丟壞掉的那幾筆，`flush_usage_events()` 有事件沒寫進去就回 False。停機時在 lifespan 結束前以 `shutdown_usage_writer()` 寫完佇列（叫醒退避中的寫入執行緒，等鎖、重試與結束共用 5 秒期限，寫不完記 error；uvicorn 收到 SIGTERM 不會跑 `atexit`，所以以 lifespan 為準），同一 process 的查詢也會先寫完再讀；process 被強制終止時最多遺失最後約 0.5 秒的用量。寫入連線定期做 PASSIVE checkpoint，並以 `journal_size_limit` 限制 `usage.db-wal` 的大小。多 process 只支援各自啟動（spawn）的 worker，帳本初始化進行中 `fork` 出來的子 process 不支援。事件清單依 `created_at` 由新到舊排序。

由帳號 API key 發起時，Backend 保留擁有者 `user_id`，另注入 `principal_type=api_key`、`principal_id=<key_id>`；同帳號的多把 key 可分別查詢用量。完整 key 不會傳入 Brain 或帳本，驗證與撤銷由 Backend 負責，見 [整合指南](../docs/guides/account-api-keys.md)。

| `unit_type` | 來源 | `units` 的意義 |
|---|---|---|
| `tokens`（預設） | LLM 呼叫 | 0；數字在 `input_tokens`／`output_tokens`／`total_tokens` |
| `chars` | Backend 的 TTS | 送去合成的字元數 |
| `seconds` | Gemini Live | 音訊秒數，輸入與輸出分開記 |

不同 `unit_type` 要分開加總。`/brain/usage/summary` 的 `totals` 與每個分組都附 `chars`、`seconds` 欄位，各自只加總對應單位。

| 端點 | 說明 |
|---|---|
| `GET /brain/usage/summary` | 依 `model`、`user`、`project`、`kind` 或 `session` 彙總 |
| `GET /brain/usage/timeseries` | `bucket=hour\|day\|month`、選填 `group_by`、`limit=1..50`（預設 8）、`report_timezone=UTC\|Asia/Taipei`；有分組時回 `series`，否則回 `points`，低用量分組併成 `__other__` |
| `GET /brain/usage/events` | 依帳號、專案、session、trace、類型與時間區間查事件 |

三支查詢都另收可重複的 `project_ids`，只算列出的專案；Backend 用它把受限管理員限制在範圍內。帶了但全是空值時一筆都不回，不會變成不篩選。
| `POST /brain/usage/events` | 其他服務寫入非 LLM 用量；必填 `provider`、`unit_type`、`units`，歸屬欄位由呼叫端帶入；排入寫入佇列即回 201，數字不是有限值或超出範圍回 400，佇列已滿回 500 |

帳本以 UTC 儲存，查詢區間為 `since <= created_at < until`。瀏覽器與外部客戶端改用 Backend 的 `/api/v1/usage/*`。

## Gemini Live

Backend 透過內部 WebSocket `/brain/internal/live/{relay_session_id}` 轉接 Gemini Live 會話。`live/gemini_live.py` 協調會話、重連、每輪語言、持久化與用量；`gemini_transport.py` 負責 WebSocket，`gemini_payloads.py` 負責 setup、轉錄與 PCM／WAV 編碼，`gemini_tool_execution.py` 在專案與人設範圍內執行工具。Live 宣告的工具為 `search_knowledge`、`search_memory`、`save_memory`、`get_chat_history`、`search_web`、`read_web_page`、`publish_wiki`，依工具開關與連線所屬的帳號或金鑰權限篩選。模型與轉錄語言由 `LIVE_GEMINI_*` 設定。

## HTTP 介面

所有路徑前綴 `/brain`，Backend 對外以 `/api/v1/*` 代理。完整 schema 見 Brain 的 OpenAPI（`/brain/docs`，需內部存取）。

| 分類 | 端點 |
|---|---|
| 健康與監控 | `GET /health`（liveness，免驗證）、`GET /health/ready`（readiness，免驗證）、`GET /health/detailed`、`GET /metrics`、`GET /metrics/prometheus`、`GET /identity` |
| 對話 | `POST /chat`、`POST /chat/stream`（SSE 逐句）、`POST /chat/accept`、`GET /chat/modes`、`GET /chat/history` |
| Session | `GET /sessions`、`GET /sessions/export`（皆可用 `language` 篩選）、`DELETE /sessions/{id}`、`POST /sessions/batch-delete`、`POST /sessions/{id}/recall-toggle` |
| 檢索與記憶 | `POST /search`、`GET/POST/DELETE /memories`、`POST /memories/maintain` |
| 知識文件 | `GET /knowledge/documents`、`GET /knowledge/base/documents`、`GET/PUT/DELETE /knowledge/document`、`PATCH /knowledge/document/meta`、`POST /knowledge/move`、`POST/DELETE /knowledge/directory`、`POST /knowledge/upload`、`POST /knowledge/note`、`POST /knowledge/reindex` |
| 文件匯入 | `POST /knowledge/raw/upload`、`POST /knowledge/raw/preview`（只讀檢查）、`POST /knowledge/raw/commit`（背景執行）、`GET /knowledge/raw/commit/status`、`GET/DELETE /knowledge/raw/pending`（見「文件匯入」）、`POST /knowledge/renormalize[/preview\|/apply]` |
| 專案知識與回答設定 | `GET /knowledge/settings` 讀取全部設定，`PUT /knowledge/settings` 更新語言分流與 `reply_seconds`，`PATCH /knowledge/features` 更新記憶與圖譜擴展 |
| QA 知識 | `GET /knowledge/qa`、`GET/PUT /knowledge/qa/questions`（所有題目清單與單題直接存檔，見下）、`POST /knowledge/qa/questions/move`（單題或批次跨分類移動／掛載）、`GET /knowledge/qa/sync-status`（各分類索引同步狀態，見下）、`GET /knowledge/qa/export`（匯出 Excel，見下），以及 `/knowledge/qa/nodes*`（含 `POST`／`DELETE /knowledge/qa/nodes/{id}/entries` 掛載題目）、`/knowledge/qa/images*` |
| 知識圖譜 | `POST /knowledge/graph/rebuild`、`GET /knowledge/graph`、`GET /knowledge/graph/status`、`/summary`、`/html` |
| 專案與人設 | `GET/POST/DELETE /projects`、`GET /projects/{id}`、`GET/POST/DELETE /personas`、`POST /personas/clone`、`POST /personas/avatar`、`GET/PUT /personas/language-settings`、`GET /personas/greeting`、`PUT /personas/label`（見下） |
| 工具與技能 | `GET /tools`、`POST /skills`、`PATCH /skills/{id}/toggle`、`GET/PUT /skills/{id}/files`、`DELETE /skills/{id}`、`POST /skills/reload` |
| 用量與備份 | `/usage/*`（見上節）、`GET/POST /backups/sessions` |
| Dreaming | `GET /dreaming/status`、`POST /dreaming/run`、`GET /dreaming/candidates`、`GET /dreaming/report` |
| 內部 | `POST /internal/decision`（最多 32 個 typed questions）、`GET /internal/asr-glossary`、`POST /internal/asr-judge`、`POST /internal/audio-language`、WebSocket `/internal/live/{relay_session_id}`；另有不帶前綴的 `POST /internal/enrich`（把外部內容以 system 訊息寫入 session） |
| 協定 | `POST /protocol/validate` |

`GET /knowledge/qa/questions?project_id=` 給後台「所有題目」用（`knowledge/qa_questions.py`，只讀）：問答文件的每一題加上選單上的掛載，一題一列。題目的身分是來源文件＋題目文字（比對時換行符號與前後空白不算），只在選單上、沒有來源文件的題目是分類＋題目文字；掛在多個分類也只有一列。

- `categories`：照樹上順序的分類，`{ node_id, label, path, parent_id, hidden }`；`path` 是第一層到自己的名稱，`hidden` 是自己或上層被隱藏。
- `questions`：`{ id, question, answer, image, image_kind?, url, language, source: { kind, path, label }, content_hash?, category_ids, category_hidden, hidden_in_file, off_menu, no_answer, document_enabled }`。`image_kind`（`qr`／`image`）只在圖片已判定過時出現，讀自 `knowledge/.qa_image_kinds.json`，列清單時不會現場判斷。`content_hash` 為來源文件的版本雜湊（與 `GET /knowledge/document` 同一算法，每份檔案算一次），供單題直接存檔時帶回 `base_hash`；只在選單上的題目不帶。`language` 先看 CSV 的 `language` 欄，認不得或沒填就用文件語言，只在選單上的題目是 `null`。`source.kind` 為 `file`、`manual`（後台自己輸入，`manual_*` 文件）或 `menu_only`。`off_menu` 是 `detached`（刻意拿下）、`never`（從沒放進分類）或 `null`。`category_hidden` 是掛著的分類全部被隱藏。只在選單上的題目本來就沒有答案，`no_answer` 為 false。掛在選單上、文件裡已找不到的題目照樣列出，答案為空。

`PUT /knowledge/qa/questions` 直接修改標記為 QA 的來源文件裡的一題，保留原列位置、`index` 與其他列。請求 `{ project_id, source_path, original_q, q, a, img, url, hidden, base_hash? }`，回應 `{ question, content_hash }`。帶 `base_hash` 且與文件目前雜湊不符回 409；找不到 `original_q` 回 404；`q` 或 `a` 空白、或改名撞到同檔已有的題目（不論答案是否相同）回 400。寫檔後同步更新所有掛載節點上的題目文字、隱藏與圖片。未分類題目保留未分類，刻意拿下選單的題目改名後也保留原狀態，各分類的題目順序不變。整個分類存檔（`PUT /knowledge/qa/nodes/{id}/merged`）仍會把同檔其他符合條件的未分類題目放進引用節點。單題存檔成功後會排程重建索引。

`POST /knowledge/qa/questions/move` 一次完成單題或批次跨分類移動與未分類題目掛載，請求 `{ project_id, to_node_id, items: [{ question, source_path, from_node_ids }] }`，回應 `{ to, from }`。只讀寫一次 `.qa_nodes.json`，全有或全無：目標不存在或原分類沒有該題回 404，目標分類已有其他來源的同名題或同批題目文字重複回 400，整批不寫入。目標已有相同題目與來源時保留該條目及位置，只移除指定的其他掛載。`from_node_ids` 為空時沿用單筆掛載的 QA 來源驗證，題目可沒有答案。搬移拿掉原分類掛載時不記進 `detached`。

`GET /knowledge/qa/sync-status?project_id=` 回傳 `{"categories": {"<node_id>": "synced" | "updating" | "failed"}}`（`knowledge/qa_sync_status.py`），供後台顯示每個快速問答分類的搜尋索引同步狀態：

- **範圍與去重**：每個分類只看直接掛在該分類上的 `qa_entries`（不往下合併子分類），去掉重複 `source_path` 並略過沒有 `source_path` 的選單專用題；只檢查可索引（`is_indexable_document` 且非符號連結／硬連結）且在 `.doc_meta.json` 未停用的文件。同一份文件被多個分類引用時，單次請求只算一次 SHA-256 指紋並共用結果。
- **三種狀態**：全部需檢查的文件指紋皆與 `load_index_state` 一致（或沒有需檢查的文件）時為 `synced`。有文件不在索引裡或指紋不同時，若專案背景重建狀態（`routes/knowledge.py` 的記憶體 `_reindex_state`，含 `running`、`last_error`、`finished_at`，由 `reindex_status` 讀取）為 `pending` 或 `running` 則回 `updating`；否則若最近一次重建失敗留下了 `last_error`（下次成功時清除）則回 `failed`。
- **自我修復**：有文件未同步且專案既無 `pending`／`running` 也無 `last_error`（例如服務剛重啟清空記憶體狀態，或外部流程直接改了檔案但未排重建）時，刻意補呼叫一次 `schedule_reindex(project_id)` 並回 `updating`；同專案重建本來就會合併請求，重複呼叫不會執行兩次。
- **廠商過濾**：帶 `X-OpenVMan-Vendor` 標頭時以 `visible_workspace_path(..., "knowledge")` 過濾 `qa_entries` 的來源路徑（與 `_vendor_node` 相同）；只含隱藏來源（例如 `knowledge/.hidden/`）的分類過濾後沒有可見文件，一律回 `synced`，不洩漏失敗狀態或隱藏題目存在，也不因隱藏文件觸發補排重建。

`GET /knowledge/qa/export?project_id=` 匯出專案的快速回覆為與匯入同格式的 Excel（`knowledge/qa_export.py`，`application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`，`Content-Disposition` 使用 `attachment; filename*=UTF-8''...`，檔名為台北時間日期的 `快速回覆_YYYYMMDD.xlsx`，工作表名稱「快速回覆」）：

- 欄位與順序固定為：`語言`、`第一層`、`第二層`、`問題`、`答案`、`圖片`、`連結`、`顯示`（顯示中寫 `是`、隱藏寫 `否`）、`順序`（該分類內由 1 開始）。答案、圖片、連結與顯示以文件為準。
- 一列一題一個位置：照分類樹順序走訪，同一題掛在多個分類時每個位置各輸出一列。最上層符合 `qa_nodes.is_language_label` 時填入 `語言`，其餘填入 `第一層`、`第二層`；若遇到超過兩層的舊資料，第二層以下名稱以 ` / ` 串接放在 `第二層`。
- 未分類的題目（`list_all_questions` 中沒有任何分類掛載的列）排在最後，`語言`、`第一層`、`第二層` 與 `順序` 留空。
- 廠商呼叫（`X-OpenVMan-Vendor: 1`）只輸出廠商可見來源的題目（以 `visible_workspace_path(project_id, source, "knowledge")` 過濾，規則與 `_vendor_node` 相同）；選單專用題照常輸出。

複製人設（`POST /personas/clone`）會帶走來源的 `greetings` 與 `voices`；`avatar_char_id` 不帶。

### 回覆附件（聯絡圖片與型錄網址）

專案設定檔 `.kb_settings.json` 多兩個選填欄位（寫入時其他欄位原樣保留，`GET /knowledge/settings` 的回應不含它們）：`contact_image_id`（QA 圖片上傳代號，uuid 加副檔名，檔案要存在）與 `catalog_url`（https，1 到 500 字元，不含空白）。

| 路徑 | 說明 |
|---|---|
| `GET /knowledge/reply-links?project_id=` | 回 `{contact_image_id, catalog_url}`，沒設或內容不合法時為 `null` |
| `PUT /knowledge/reply-links` | body `{project_id, contact_image_id, catalog_url}`，兩個欄位整組取代，`null` 清除；不合法回 400（白話訊息），整筆不寫入。Backend 代理需「改知識庫與人設」，廠商與嵌入金鑰不開放 |

每則回覆（`POST /chat`、`/chat/stream` 的 `done`）有設就帶 `contact_image_id`／`contact_image_kind` 與 `catalog_url`，不論 `no_answer` 是 true 或 false，跟引用來源的 `image_id`、`url` 分開，前台決定顯示什麼。「清除未使用的 QA 圖片」會保留專案的聯絡圖片。人設層級的聯絡圖片（`PUT /personas/contact-image`）已移除，舊 `AVATAR.json` 裡的 `contact_image_id` 不再被讀取。

`POST /chat` 一次回傳完整結果；`POST /chat/stream` 以 SSE 逐句送出同一份回答（見「逐句串流」）；即時語音走 Live WebSocket。

### 人設的開場白與各語言聲音

人設中繼資料檔（`AVATAR.json`，預設人設在工作區根目錄、其他人設在自己的資料夾，與 `avatar_char_id` 同一份）多兩個欄位，舊檔沒有時視為空物件，寫入時其他欄位原樣保留：

- `greetings`：`{ "<語言>": "<文字>" }`，語言限 `zh|en|es|ja|ko`，文字去頭尾空白後 1 到 500 字元。
- `voices`：`{ "<語言>": "<聲音代號>" }`，代號 1 到 128 字元，只允許英數字與 `. _ : -`。

| 路徑 | 說明 |
|---|---|
| `GET /personas/language-settings?persona_id=&project_id=` | 回 `{persona_id, greetings, voices}` |
| `PUT /personas/language-settings` | body `{persona_id, project_id, greetings, voices}`，整份取代這兩個欄位；格式不合回 400（白話中文訊息），人設不存在回 404；`default` 人設也能設 |
| `GET /personas/greeting?persona_id=&project_id=&language=` | 回 `{language, text, voice}`，沒設聲音時 `voice` 為 `null`；該語言沒有開場白回 404。有 `X-OpenVMan-Project-ID` 標頭（Backend 依登入身分或嵌入金鑰算出的專案）時以標頭為準，跟網址的 `project_id` 不同回 400；網站嵌入金鑰可呼叫 |
| `PUT /personas/label` | body `{persona_id, project_id, label}`，去頭尾空白後 1 到 40 字、不可換行，否則 400；人設不存在 404。寫進人設 `AVATAR.json` 的 `label`（預設人設是專案根目錄那份），不改 `SOUL.md`；沒設時預設人設顯示「預設角色」、其他人設顯示 `SOUL.md` 的第一個標題。檔內其他欄位原樣保留 |

這幾個路徑與其他 `/personas` 路徑一樣要內部 token；專案權限由 Backend 代理檢查（讀取需讀取權、寫入需「改知識庫與人設」），Brain 不另做帳號判斷，也不開放廠商模式。

### 上傳限制

Backend 會先檢查一次，Brain 自己再擋一次，內部呼叫端也不能繞過。大小都是邊讀邊數，超過就停。

| 端點 | 限制 | 超過時 |
|---|---|---|
| `POST /knowledge/upload` | 每檔 `KNOWLEDGE_UPLOAD_MAX_BYTES`（預設 100 MB）；`target_dir` 必須在 `knowledge/` 底下 | 413；路徑不合 400 |
| `POST /knowledge/raw/upload` | 每檔 `KNOWLEDGE_UPLOAD_MAX_BYTES`；`target_dir` 必須在 `raw/` 底下（不能寫到 `personas/`、`memory/`、`.learnings/` 或核心文件）；副檔名限 `.md` `.markdown` `.txt` `.csv` `.pdf` `.docx` `.pptx` `.xlsx` `.html` `.htm` | 413；路徑不合 400；副檔名不符 415 |
| `POST /knowledge/qa/images` | 每檔 `QA_IMAGE_MAX_BYTES`（預設 10 MB）；內容的 magic bytes 要跟副檔名一致（png、jpg、webp、gif、bmp、ico、avif）；png／jpg／webp／gif／bmp 最長邊 `QA_IMAGE_MAX_SIDE_PX`（預設 8192） | 太大 413；格式不符 415 |

## 設定

Brain 由 compose 讀取根目錄 `.env`，完整清單與預設值見 `brain/api/config.py` 與根目錄 `.env.example`。

| 類別 | 主要變數 |
|---|---|
| 環境 | `ENV`（`prod`／`dev`）、`GATEWAY_INTERNAL_TOKEN` |
| LLM | `LLM_PROVIDER`、`LLM_MODEL`、`LLM_FALLBACK_CHAIN`、`LLM_API_KEYS`、`LLM_REQUEST_TIMEOUT_SECONDS`、`LLM_CONNECT_TIMEOUT_SECONDS`、`LLM_FIRST_TOKEN_TIMEOUT_SECONDS`、`LLM_NONSTREAM_TIMEOUT_SECONDS`、`LLM_FIRST_TOKEN_BUDGET_SECONDS`、`LLM_DISABLE_MODEL_DISCOVERY`、`LLM_STREAM_INCLUDE_USAGE`、`GEMINI_API_KEY`、`OPENAI_API_KEY`、`GROQ_API_KEY` |
| Embedding | `EMBEDDING_THRESHOLDS`、`EMBEDDING_SERVICE_URL`（外部 gateway 才填）、`EMBEDDING_SERVICE_TOKEN`、`EMBEDDING_DEV_BEARER_TOKEN`（gateway 端給同主機 dev 用的第二把，見 [共用推論服務](../docs/operations/gpu-service-sharing.md)）、`EMBEDDING_QUERY_TIMEOUT_SECONDS`、`EMBEDDING_QUERY_MAX_RETRIES`；模型與 identity 的預設值在 `config.py` |
| 檢索 | `RAG_KNOWLEDGE_TOP_K`、`RAG_MEMORY_TOP_K`、`EMBEDDING_THRESHOLDS`、`RAG_RRF_K`、`KNOWLEDGE_SEARCH_MERGE_LIMIT`、`KNOWLEDGE_SEARCH_TIMEOUT_SECONDS`、`KNOWLEDGE_GRAPH_TIMEOUT_SECONDS`、`CHUNK_CHAR_LIMIT`、`CHUNK_OVERLAP_RATIO` |
| Agent | `AGENT_LOOP_MAX_ROUNDS`、`CHAT_FORCE_KNOWLEDGE_SEARCH`、`CHAT_PREFETCH_KNOWLEDGE_SEARCH`、`CHAT_PREFETCH_KNOWLEDGE_ALWAYS`、`CHAT_MAX_FOLLOWUP_TOOL_ROUNDS`、`CHAT_ANSWER_PASS_EXCLUDES_KNOWLEDGE_SEARCH`、`CHAT_TURN_BUDGET_SECONDS`、`TOOL_CALL_TIMEOUT_SECONDS`、`TOOL_DOCUMENT_CHAR_LIMIT` |
| 記憶 | `SHORT_TERM_MEMORY_ROUNDS`、`MAX_SESSION_ROUNDS`、`MAX_SESSION_TTL_MINUTES`、`AUTO_RECALL_ENABLED`、`DREAMING_ENABLED`、`DREAMING_CRON`、`DREAMING_TIMEZONE`、`SESSION_BACKUP_ENABLED`、`SESSION_BACKUP_HOUR`、`SESSION_BACKUP_KEEP` |
| 決策供應鏈 | `CLEF_API_KEY`（選填）、`TYPESAFE_API_KEY`、`JEV_BASE_URL`、`OPENAI_API_KEY`、`JEV_MEMORY_GATE_ENABLED`、`JEV_LANGUAGE_ENABLED`、`JEV_GATE_TIMEOUT_SECONDS`、`AUTO_RECALL_USE_JEV_FILTER`、`ASR_FINAL_JUDGE_ENABLED` |
| 每輪決策 | `TURN_DECISIONS_ENABLED`、`TURN_DECISIONS_RETRIEVAL_ENABLED`、`TURN_DECISIONS_LANGUAGE_ENABLED`、`TURN_DECISIONS_TONE_ENABLED`、`TURN_DECISIONS_PREVIOUS_PICTURE_ENABLED`、`TURN_DECISIONS_TIMEOUT_SECONDS`、`TURN_DECISIONS_HOP_TIMEOUT_SECONDS`、`TURN_DECISIONS_NOUL_*`、`TURN_DECISIONS_CHOICE_*` |
| 網路工具 | `URL2MD_SEARCH_ENABLED`、`URL2MD_READ_ENABLED`、`URL2MD_BASE_URLS`、`URL2MD_TOTAL_BUDGET_S`、`URL2MD_CIRCUIT_COOLDOWN_S`、`REDIS_URL`、`WEB_SEARCH_BLOCKED_DOMAINS`（結果重排門檻在 `EMBEDDING_THRESHOLDS`） |
| Wiki | `WIKI_PUBLISH_ENABLED`、`WIKI_API_BASE_URL`、`WIKI_PUBLISH_MAX_CHARS` |
| 隱私 | `PRIVACY_FILTER_ENABLED`、`PRIVACY_CLEF_TIMEOUT_SECONDS`、`PRIVACY_MAX_INFLIGHT`、`PRIVACY_FILTER_BLOCK_CATEGORIES` |
| 上傳 | `KNOWLEDGE_UPLOAD_MAX_BYTES`、`QA_IMAGE_MAX_BYTES`、`QA_IMAGE_MAX_SIDE_PX`（見「上傳限制」） |
| 安全 | `MAX_INPUT_LENGTH`、`ENABLE_CONTENT_FILTER`、`BLOCK_PROMPT_INJECTION`、`REQUEST_RATE_LIMIT_PER_MINUTE`、`ALLOWED_CHANNELS` |
| Live | `LIVE_GEMINI_MODEL`、`LIVE_GEMINI_TOOLS_ENABLED`、`LIVE_GEMINI_TRANSCRIPTION_LANGUAGES`、`LIVE_AUDIO_LANGUAGE_ID_MODEL`、`LIVE_GEMINI_PREFETCH_TIMEOUT_SECONDS`、`AUDIO_LANGUAGE_DECISION_ENABLED`、`AUDIO_LANGUAGE_DECISION_MODEL`、`AUDIO_LANGUAGE_DECISION_TIMEOUT_SECONDS` |

注意事項：

- 主對話鏈的來源：ROOT 在後台「模型供應商」改過主對話那一區並儲存後，`core/fallback_chain.py` 改用 Backend `GET /api/v1/internal/model-providers` 的 `chat_llm` 段（Gemini／OpenAI／Groq 的順序、啟用、模型、端點與 key；Backend 沒有某家 key 而來源不是後台時，補用 Brain 自己的環境變數），10 秒快取；Backend 暫時失敗沿用上一次設定，從未取得或後台沒存過則照環境變數。Gemini 模型探索、`LLM_MAX_FALLBACK_HOPS` 與缺 key 略過在兩種來源下相同。
- 主對話那一區沒存過（或按了「改回部署設定」）時，`LLM_FALLBACK_CHAIN` 有值就是實際呼叫順序；後台存過的 key（`chat_llm.credential_overrides`，含刻意清除）仍會取代同一家的環境變數 key。
- 工具名稱：技能工具叫 `技能:工具`（專案技能 `proj:<專案>:技能:工具`），OpenAI 只收 `^[a-zA-Z0-9_-]{1,64}$`，tools 與對話歷史裡的名稱不合就整個請求 400。`core/tool_names.py` 在每次送出前把名稱改成合法形式（`:` 換 `__`，撞名加編號，過長截斷加雜湊），模型回傳的工具呼叫再對回原名；三家都經過這層，其他程式只看到原名。
- 失敗的站會往後排（`core/provider_health.py`，主對話與決策共用）：401／403 視為 key 無效，換 key 或重開前都排到最後；配額用完（429）冷卻 5 分鐘；逾時、5xx、連線或回應錯誤連續 2 次冷卻 60 秒，時間到再試一次，成功即恢復。400（請求本身被拒，原因 `request_invalid`）只換下一站答這一題，不冷卻這站也不扣 key；Gemini 對無效 key 回的 400 仍照錯誤處理。站不會被拿掉：健康的站都失敗後仍會試冷卻中與 key 無效的站。決策的逾時若是因為前面的站把時間用掉（剩不到一半），不算這一站失敗。狀態以 key 的 sha256 前 12 碼區分，後台換新 key 立即重試；決策鏈再依用途（每輪決策、附圖選擇、插話判斷…）分開記，小請求成功不會把大請求的失敗次數歸零；`GET /brain/internal/provider-health` 列出正在失敗的站，後台「模型供應商」頁據此顯示每站狀態；頁面的「重置」按鈕經 Backend 呼叫 `POST /brain/internal/provider-health/reset`（可只清某一類或某一站）。後台存檔後 Backend 呼叫 `POST /brain/internal/model-providers/refresh` 立即清掉設定快取，Brain 連不上時照常 10 秒內生效。決策鏈每站時限之外，跨公網的 OpenAI Decisions 每站至少 1.5 秒（仍受整次請求期限限制）。
- 未設定外部 `EMBEDDING_SERVICE_URL` 時，`COMPOSE_PROFILES` 必須包含 `embedding`。Gateway 的模型、revision、批次大小等預設值都寫在 `brain/embedding/app.py`，compose 只傳 token 與雲端 API key；要覆寫再在 compose 的 embedding 服務加環境變數。
- `EMBEDDING_MAX_CONCURRENCY` 是同一容器、同一模型的批次 worker 數，預設 1；不會新增容器或模型副本。2026-11-11 隔離實測並行 2 使純查詢吞吐下降，混合文件的查詢延遲也沒有穩定改善，維持 1；方法與限制見 `scripts/experiments/embedding-load/README.md`。
- Embedding gateway 沒有 Bearer token 時 fail closed；預設不允許瀏覽器跨來源呼叫（目前所有呼叫端都是後端）。

## 本機執行與部署

正式環境使用根目錄 `docker-compose.yml`，image 由 CI 建置並由 Watchtower 更新。Worktree 開發疊加 `docker-compose.dev.yml`，掛載原始碼並強制 `ENV=dev`。Brain API 與 embedding image 為 CUDA／amd64。

需要在本機建置時一次只建一個，等它完成再啟動：

```bash
docker compose build embedding
docker compose build api
docker compose up -d
```

## 測試

```bash
cd brain/api
python -m pytest tests/ -m "not integration" -q   # 單元測試
python -m pytest tests/ -m integration -v         # 需要模型與外部服務
cd ../embedding && python -m pytest tests/ -q     # embedding gateway
```

根目錄 `tests/test_entry_boundaries.py` 檢查 Python 入口檔與正式程式檔的行數上限。單元測試 patch 的位置應指向實際負責的模組。
