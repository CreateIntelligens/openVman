
# 03_BRAIN_SPEC.md
## 大腦與記憶層實作指南 (Brain & Memory Implementation Spec)

### 1. 核心定位與設計原則 (Core Philosophy)
本層級負責虛擬人的「靈魂、記憶與技能」：讀取各專案的人設與知識庫，執行檢索、工具呼叫與 LLM 生成，並管理對話記憶、用量帳本與 Gemini Live 會話。

* **檔案系統是真相來源**：人設、知識文件與日誌都是 workspace 裡人類可讀的檔案；LanceDB 只是由檔案重建出來的向量與全文索引。
* **與 Backend 解耦**：Brain 不處理前台 WebSocket、語音辨識或語音合成，只對 Backend 開放（Edge nginx 對 `/brain/` 一律回 404）。它負責訊息語義、上下文、工具與模型路由。
* **訊息先正規化再生成**：輸入先經 message handling layer（第 6 節）正規化、驗證與分流，最後一步才組 prompt。
* **模型與金鑰可回退**：LLM 呼叫一律經 provider router 與 fallback chain（第 8 節），不假設單一金鑰或模型永遠可用。
* **為什麼選 LanceDB**：嵌入式向量資料庫，無需獨立部署服務端，直接在 Brain process 內開啟每個專案的資料目錄；原生支援向量檢索與 FTS 全文索引。
* **為什麼選 EmbeddingGemma 2**：開源（Apache 2.0）多語言 Embedding 模型，768 維，於本地 GPU 推論，不依賴外部 API。它取代了先前使用的 BAAI/bge-m3（已移除）；比較實測見 `scripts/experiments/embeddinggemma2/`。

### 2. 技術選型 (Tech Stack)

| 組件 | 選型 | 說明 |
|------|------|------|
| API 服務 | FastAPI（`brain/api/`） | compose 服務 `api`，容器內 `:8100`，只在內部網路 |
| 向量資料庫 | **LanceDB**（嵌入式） | 每個專案一個資料目錄，含向量表與 FTS 索引 |
| Embedding 模型 | **google/embeddinggemma-2** | 768 維 Dense，由獨立的 embedding gateway 推論；全文檢索由 LanceDB FTS 負責 |
| LLM | Gemini / OpenAI / Groq | 一律以 OpenAI 相容 API 呼叫，依 `LLM_FALLBACK_CHAIN` 路由（第 8 節） |
| 短期記憶 | SQLite（專案的 `sessions.db`，WAL、寫入等鎖上限 30 秒） | Session、訊息與待確認回合；對話紀錄寫不進去時回 503 `INTERNAL_ERROR`，不標成 `LLM_OVERLOAD` |
| 知識庫格式 | Markdown + Raw | 原始檔留在 `raw/`，Markdown 是可編輯的 canonical form |
| 文件解析 | Gateway（pdf-inspector + Docling + AnyDoc）與 Brain 內建轉換 | 見第 4.1 節 |
| 路由層 | Fallback chain + Key Pool | 金鑰冷卻、模型與 provider 切換、有界跳轉 |
| 外部工具 | 2md、Wiki 發布（預設關閉） | 網路搜尋與讀網頁、發布報告 |
| 決策供應鏈 | Gemini Decisions（預設第一站）、Clef（主／備援）、Jev（TypeSafe）、OpenAI Decisions | 本地規則不確定時執行 typed decision；管理者可調整供應商順序 |
| Redis | 選用 | 只用於多 worker 共用 2md circuit 狀態 |

#### 2.1 Embedding gateway（EmbeddingGemma 2）

模型由獨立的 embedding gateway 載入（`brain/embedding/`，compose 服務 `embedding`，`:8009`，或以 `EMBEDDING_SERVICE_URL` 指向外部 gateway），Brain 不載入模型權重，只透過 HTTP 取得向量。

* **端點**：`GET /health`（liveness，免驗證）、`GET /health/ready`、`GET /v1/models`、`POST /embed`（`texts`、`input_type`、`titles`、`identity`、`acceptable_identities`）、`POST /v1/embeddings`（OpenAI 相容）。單次最多 512 段。
* **驗證**：除 liveness 外都要 `Authorization: Bearer <EMBEDDING_BEARER_TOKEN>`（compose 傳入 `EMBEDDING_SERVICE_TOKEN`，未設定時沿用 `GATEWAY_INTERNAL_TOKEN`）；gateway 沒有設定 token 時回 503，fail closed。
* **啟動**：啟動時即在背景載入模型並預熱，第一個請求不用等載入。
* **精度**：CUDA 上以 bf16 執行，CPU 用 fp32；模型在 fp16 會產生 NaN，不可使用。
* **前綴**：非對稱模型，查詢與文件要加不同前綴才在同一空間裡可比，由 gateway 依 `input_type` 自動加上：

| `input_type` | 前綴 | 用途 |
|---|---|---|
| `document` | `title: <標題或 none> \| text: ` | 知識段落與記憶；Brain 以 `titles` 傳入檔名（不含副檔名） |
| `query` | `task: question answering \| query: ` | Brain 的檢索查詢 |
| `search_query` | `task: search result \| query: ` | 共用同一端點的其他呼叫端 |
| `symmetric` | `task: sentence similarity \| query: ` | 對稱比較 |

* **設定**：模型、revision、批次大小（`EMBEDDING_GEMMA_BATCH_SIZE`，預設 16）、最大長度（`EMBEDDING_GEMMA_MAX_LENGTH`，預設 2048）與裝置（`EMBEDDING_DEVICE`，預設 `cuda`）的預設值都在 `brain/embedding/app.py`。
* **排程與合批**：請求進兩條佇列，查詢（`query`、`search_query`）先算，文件（`document`）其次；有文件在等時，連續 4 批查詢後先算一批文件。GPU 一次只跑一批（`EMBEDDING_MAX_CONCURRENCY`，預設 1，是同時跑的批數），忙的時候排隊的請求合成一批：最多 64 段、合計 16,000 字，放不下的留給下一批，順序不變。短查詢的時間幾乎都是固定開銷（1 句與 32 句相差不到 10 ms），所以合批主要加快查詢；前向批次大小照 `EMBEDDING_GEMMA_BATCH_SIZE`，全是 256 字以內的短句時一次 64 句，VRAM 峰值不因合批變大。合批失敗時逐一重算，只有出問題的那個請求回錯。每批算完都釋放 CUDA 快取，閒置時只留模型權重。
* **失敗與冷卻**：provider 失敗後冷卻 `EMBEDDING_COOLDOWN_SECONDS`（預設 60 秒），期間改用下一家；所有 provider 都在冷卻時（只有 Gemma 一家時一失敗就是）每秒放一個請求去試，成功就解除，其餘請求直接回 503。CUDA OOM 會先釋放快取、改成一次一段重試。壓測與 OOM 實驗見 `scripts/experiments/embedding-load/`。
* **Brain 端 client**（`memory/embedder.py`）：每批 `EMBEDDING_SERVICE_CHUNK_SIZE`（32）段，逾時 `EMBEDDING_SERVICE_TIMEOUT`（30 秒），最多重試 `EMBEDDING_SERVICE_MAX_RETRIES`（3）次。Gateway 不可達、回傳未授權的 identity 或向量規格不符時，Brain fail closed，不在 API process 內自行改用其他 provider。
* **查詢向量重用**：HTTP Chat／Gemini Live 共用的 `encode_query_with_fallback` 在確認可查詢資料表的候選 identities 後，使用 worker 內的 LRU 與同鍵請求合併。`EMBEDDING_QUERY_CACHE_SIZE` 預設 1024、0 關閉；key 為 gateway client、專案、原文與候選 query identities（含順位、revision 與輸入語意）。超過 4096 字、錯誤、非有限向量與暫時回退不快取；只快取首選 identity，回傳結果互相隔離。等待共用計算最多 `EMBEDDING_QUERY_TIMEOUT_SECONDS`，逾時不取消原計算。只快取向量，不快取檢索結果；文件 embedding 不受影響。計數器與 trace 欄位見 `brain/README.md`。

#### 2.2 Embedding 版本與 identity

* 每組向量都帶 embedding identity：`<provider>:<model>:<dimensions>:<dtype>:<normalization>:<input_semantics>:<model_revision>`，記在每筆記錄 `metadata` 的 `embedding_identity`。
* 版本別名目前只有 `gemma`（`EMBEDDING_ACTIVE_VERSION`、`EMBEDDING_VERSION_ORDER`）。實體資料表名稱為 `<邏輯表名>__<版本>`，例如 `knowledge__gemma`、`memories__gemma`；索引狀態檔為 `knowledge_index_state__<版本>.json`。
* 換模型時新版本寫進另一組資料表，索引與記憶要用新模型重算；建好之前查詢退回有索引的版本（`encode_query_with_fallback`）。

#### 2.3 LanceDB 資料表

每個專案以 `lancedb.connect("/data/projects/<project_id>/lancedb")` 開啟（連線依專案快取，`infra/project_context.py`）。資料表不存在時以一筆種子記錄建立（`infra/db.py`）。

| 資料表 | 欄位 | 內容 |
|---|---|---|
| `knowledge__gemma` | `text`、`vector`（768）、`source`、`date`、`path`、`chunk_id`、`metadata`（JSON） | 知識段落，含 FTS 索引 |
| `memories__gemma` | `text`、`vector`（768）、`source`、`date`、`metadata`（JSON） | 長期記憶，含 FTS 索引 |
| `note_graph` | `source_file`、`related_files`、`relations`、`neighbour_relations`、`neighbour_confidence` | 檔案層級的知識圖譜鄰接表，供 Graph RAG 使用（第 5.2 節） |

### 3. 專案資料與 Workspace 結構 (Knowledge Base Structure)

每個專案的資料在容器內 `/data/projects/<project_id>/`（主機 `brain/data/projects/<project_id>/`）。`project_id` 只允許英數字、點、底線、連字號（1–64 字元），空值視為 `default`。workspace 不存在時，啟動或首次使用會建立 scaffold 與預設模板。

```text
/data/
├── usage.db                          # 跨專案共用的用量帳本（第 15 節）
├── backups/sessions/                 # 每日對話備份（第 13.3 節）
└── projects/<project_id>/
    ├── project.label                 # 專案顯示名稱
    ├── sessions.db                   # Session、訊息與待確認回合（SQLite）
    ├── knowledge_index_state__gemma.json  # 各文件的 fingerprint，用於增量重建
    ├── graph_index_state.json        # 知識圖譜建置狀態
    ├── skills/<skill_id>/            # 專案技能（選用，第 10 節）
    ├── lancedb/                      # knowledge__gemma、memories__gemma、note_graph
    └── workspace/
        ├── IDENTITY.md               # 代理身份（name、emoji、theme）
        ├── SOUL.md                   # 人格設定、語氣限制、核心價值觀
        ├── AGENTS.md                 # 任務分派與工作流程
        ├── TOOLS.md                  # 工具使用說明
        ├── MEMORY.md                 # 長期核心記憶（人工維護）
        ├── GUARDRAILS.md             # 保護規則：範圍限制、回覆格式、知識庫規則（專案共用）
        ├── MEMORY_SUMMARIES.md       # 記憶治理產生的每日摘要
        ├── DREAMS.md                 # Dreaming 每輪的紀錄
        ├── ASR_PROMPT.md             # 選填的語音專有名詞詞表（第 14.5 節）
        ├── .kb_settings.json         # 語言分流、回答秒數、記憶與圖譜擴展
        ├── .doc_meta.json            # 文件啟用狀態、來源與語言
        ├── .learnings/
        │   ├── LEARNINGS.md          # 學到的新知與偏好（人工維護）
        │   └── ERRORS.md             # 錯誤紀錄（系統自動寫入並輪替）
        ├── personas/<persona_id>/    # 人設覆寫（第 12 節）
        ├── knowledge/                # 知識文件；knowledge/products/<商品線>/ 為產品規格表
        ├── raw/                      # 上傳的原始檔
        ├── memory/<persona_id>/YYYY-MM-DD.md  # 每日對話日誌
        ├── archive/memory/、archive/errors/   # 過期日誌與輪替出去的錯誤紀錄
        ├── dreaming/                 # Dreaming 各階段報告與狀態（.dreams/）
        ├── graphify-out/             # 知識圖譜產物
        └── .normalization-backups/   # AI 文件整理前的備份
```

* **核心文件**：`IDENTITY.md`、`SOUL.md`、`MEMORY.md`、`AGENTS.md`、`TOOLS.md`、`GUARDRAILS.md` 與 `.learnings/LEARNINGS.md`、`.learnings/ERRORS.md` 每輪直接放進 system prompt（第 7 節），不進向量索引。
* **保護規則**（`GUARDRAILS.md`）：每個專案一份，只放工作區根目錄，不隨人設覆寫。三段固定標題 `## 範圍限制`、`## 回覆格式`、`## 知識庫規則`。新專案由 `create_project` 以 `ensure_workspace_scaffold(new_project=True)` 寫入 `NEW_PROJECT_TEMPLATES`（先寫保護規則再寫新版 `SOUL.md`、`AGENTS.md`，已存在的不覆寫，中斷後重試會補上）；全新安裝以「工作區目錄原本不存在」判斷。範本內容：不越權、無關問題婉拒、敏感議題先關懷；純文字、不用 emoji、不附網址；只依資料回答、查不到就說無法確認。升版前就存在的專案不會補這份檔案，缺 `SOUL.md`／`AGENTS.md` 時補的是升版前的 `WORKSPACE_TEMPLATES`（規則仍寫在人設裡），也不會從既有文件搬內容。讀取一律走 `read_guardrails`：檔案不存在、內容空白、是符號連結或硬連結（記 warning）、讀取失敗都當成沒設定，提示詞維持原樣（`prompt_templates.py` 的固定安全規則照樣在）。寫入上限 `GUARDRAILS_MAX_CHARS`（5000 字），工作區文件 API 的存檔、AI 整理套用與搬移到這個路徑都檢查，超過回 400；檔案是連結時存檔回 409，不寫進連結目標。
* **可索引檔案**：`.md`、`.txt`、`.csv`，以及常見程式碼與設定檔（`.py`、`.ts`、`.yaml` 等，清單見 `knowledge/workspace.py`）。
* **不進索引**：核心文件與人設核心文件，以及 `memory/`、`.learnings/`、`.normalization-backups/`、`graphify-out/`、`dreaming/`、`raw/`、`archive/` 底下的檔案。
* **不收別名**：符號連結、經過連結資料夾的檔案（解析後位置必須與原路徑相同）以及有其他名稱的硬連結（`st_nlink > 1`，記 warning）不進索引，也不出現在知識庫清單與快速問答。否則 `knowledge/` 底下指向 `AGENTS.md` 的連結會讓工作規則被檢索出來。
* **停用文件**：`.doc_meta.json` 的 `enabled: false`（後台文件頁的啟用開關）不會重建索引，而是在查詢時略過：向量／關鍵字檢索與知識圖譜擴充都會檢查。

### 4. 知識索引管線 (Knowledge Indexing Pipeline)

```
┌──────────────┐  依標題／QA／語意切段  ┌──────────────┐  Embedding   ┌──────────────┐
│  workspace   │──────────────────────►│  文字片段     │─────────────►│  LanceDB     │
│  knowledge/  │                       │  (Chunks)    │  gateway     │  knowledge   │
│  等 Markdown  │                       │  ≤ 500 字/段  │              │  + FTS 索引   │
└──────────────┘                       └──────────────┘              └──────────────┘
```

#### 4.1 文件進入知識庫

* **Gateway 上傳**（Backend `POST /api/v1/knowledge/upload`）：`.md`、`.txt`、`.csv` 直接轉發給 Brain `POST /brain/knowledge/upload`。其他格式先把原始檔存到 `workspace/raw/`（`POST /brain/knowledge/raw/upload`），再由 Gateway 轉成 Markdown：PDF 先嘗試 **pdf-inspector** text-based fast path，掃描頁由 Gemini 讀，其餘不適合的 PDF 與 Office 文件用 **Docling**，Docling 失敗且 fallback 啟用時改用 **AnyDoc**；轉出的 Markdown 存到 `knowledge/`（未指定資料夾時為 `knowledge/ingested/`）。細節見 `04_GATEWAY_SPEC.md`。
* **原始檔匯入**（`POST /brain/knowledge/raw/upload` → `POST /brain/knowledge/raw/commit`）：Brain 在背景處理 `raw/` 的檔案，`paths` 可限定這一批，以前留下的檔案不受影響。
  * **問答表**：有問題與答案欄的 CSV，或每個非空工作表都有這兩欄的 Excel。轉成 `knowledge/qa/` 的問答文件，不經 LLM，圖片、連結、顯示欄照讀，並進快速問答。同一來源已有節點時只更新題目，名稱與上層不動；新的放進同語言的第一層分類，沒有就放最上層，不自動建立語言分類。表裡判出兩種以上語言時逐題標語言、存成 CSV，每題放進自己語言的分類（`knowledge/qa_import_review.py`）。
  * **一般文件**：轉成文字（`knowledge/converters.py`：`.md`、`.txt`、`.csv`、`.docx`、`.xlsx`、`.pdf`），再逐段以 LLM 整理成乾淨的 Markdown（`knowledge/normalizer.py`；修正 OCR 錯字與誤判的標題，不新增內容，不翻譯；輸出語言和原文不同或失敗的段落保留原文），寫入 `knowledge/`。`normalize: false` 時略過 LLM；API 不帶時預設 `true`，後台匯入畫面預設送 `false`，使用者選了 AI 整理才送 `true`。
  * **進度與結果**：`GET /brain/knowledge/raw/commit/status` 回傳逐檔狀態、`results`（目標文件、種類、語言、是否更新既有文件、所屬分類與題數、混語言表的各語言題數、要人回頭看的白話提示 `notes`）與 `skip_reasons`（沒匯入的原因）。單一檔案失敗不影響其他檔案，沒匯入的留在 `raw/`，可用 `GET`、`DELETE /brain/knowledge/raw/pending` 查看或移除。欄位定義見 `brain/README.md`。
* **既有文件重新整理**：`POST /brain/knowledge/renormalize[/preview|/apply]`，整理前的版本存到 `.normalization-backups/`。Brain 不檢查帳號；「AI 整理排版」逐帳號開放由 Backend 轉發前把關（見 `01_BACKEND_SPEC.md`）。
* 文件新增、儲存、搬移或刪除後都會排程重建：同一專案的請求以 2 秒 debounce 合併、不會同時跑兩個，索引重建完成後接著重建知識圖譜；背景重建在單一 admin worker 的記憶體 `_reindex_state` 記錄 `running`、`last_error`（下次成功時清除）與 `finished_at`（透過 `reindex_status` 查詢）。也可呼叫 `POST /brain/knowledge/reindex` 手動重建。

#### 4.2 切段與索引

索引由 `knowledge/indexer.py` 執行，切段規則在 `knowledge/chunking.py`：

1. **增量**：依 SHA-256 fingerprint 只重算有變動的文件，並移除已刪除文件的段落（以 `chunk_id` merge）。
2. **切段**：Markdown 依標題切段，每段上限 `CHUNK_CHAR_LIMIT`（預設 500 字），相鄰段重疊 `CHUNK_OVERLAP_RATIO`（預設 0.15）；QA 形式的 Markdown 與 CSV 每題一段；沒有標題的 Markdown 依句子語意相似度切段（門檻 `chunk_split`）；程式碼檔依 AST 區塊切段。
3. **嵌入**：以 `input_type: "document"` 送 embedding gateway，`titles` 帶檔名。
4. **寫入**：寫入目前 write identity 對應的資料表（例如 `knowledge__gemma`），並重建 FTS 索引。

#### 4.3 知識圖譜

* `POST /brain/knowledge/graph/rebuild`（202，背景執行）以 graphify 的 AST 抽取加上 LLM 語意抽取建立專案圖譜，產物在 `workspace/graphify-out/`，同時寫入 LanceDB `note_graph` 表。
* 查詢：`GET /brain/knowledge/graph`（JSON）、`/graph/status`、`/graph/summary`、`/graph/html`（互動式視覺化，Admin UI 的 Graph 分頁使用，見 `02_FRONTEND_SPEC.md` §12.4）。
* LLM 可用 `graph_query`、`graph_explain`、`graph_status` 工具查詢；未建圖時提示使用者到後台重建。


#### 4.4 快速問答樹

樹存在 `knowledge/.qa_nodes.json`，只決定選單怎麼顯示；檢索看文件索引，不看這棵樹。前台點題目時送出「節點名稱 + 題目」走一般問答，不直接取答案。

條目以 `source_path` + `question` 識別：

* 有 `source_path`：連到 QA 文件（CSV 或 Markdown）的題目，答案、圖片、網址與隱藏都以文件為準。多個節點可以掛同一題，也可以各掛同一份文件的不同題。
* `source_path` 為空字串：選單專用題目，只存顯示文字，不寫進任何文件，也沒有固定答案。

同一節點不能有文字相同的兩個條目，前後台都靠「節點 + 題目」定位條目。

分類樹最多三層（語言分類不計，對應 `QA_CATEGORY_DEPTH_LIMIT = 3`）：最上層語言分類（標籤對照 `qa_nodes.LANGUAGE_LABELS`，與前台 `quickQaText.ts` 一致）算第 0 層，其他最上層分類算第 1 層，往下每層加 1；掛在多處的分類取最深的位置。建立分類（`POST /nodes`）或搬移分類（`POST /nodes/{id}/move`，被搬分類或其任何子孫超過上限，搬到原本的上層底下除外）會超過第 3 層時，回 400（`快速回覆最多三層分類（語言分類不計），放到這裡會超過限制。`），`.qa_nodes.json` 不變。

| 動作 | 行為 |
|---|---|
| `PUT /nodes/{id}/merged` | 只更新這個節點的題目；同檔其他列與自訂欄原樣保留，內容沒變就不寫檔。這個節點獨佔檔案時 `index` 照畫面順序重編（拆成多檔的主題靠它記跨檔順序）；與別的節點共用時，每列留在原位、保留原本的 `index`，新題排在最大值之後，順序只記在節點上，否則同一題在兩個節點順序不同時，存一邊會改到另一邊的選單。`GET` 每列帶 `base_version`，存檔時原樣送回，列都刪光或全換新列時改用 `?base_version=`；節點已有題目卻沒帶版本，或載入後內容被改過都回 409，避免沒看過的新題被當成刪除。列的 `index` 由畫面順序決定，不看 client 帶的值。`GET` 的列若圖片已判定過，另帶唯讀的 `image_kind`；它不算進 `base_version`，`PUT` 帶回來也會忽略，判斷結果不因存檔改變 |
| 從節點拿掉一題（`PUT`） | 別的節點也掛著就只取消掛載；沒有就刪掉檔案裡那一列。列刪光了檔案仍留著，要刪檔到文件樹刪 |
| 改題目文字 | 用 `original_q` 認出原本那一列，掛同一題的節點一起改名，整份對照一次套用。改成檔案裡已有的題目，答案不同時回 400 並列出衝突；會讓別的節點出現同文字時也回 400 |
| 新增列 | 文字與答案都和檔案裡的題目相同時只多掛一處，那一列不動。選單專用列（`source_file` 空字串）帶答案回 400，它沒有地方存答案 |
| 文件裡同題重複 | 合併檢視與同步都取最後一列；有重複題的文件，內容有變動的存檔回 400，請到文件頁處理 |
| `POST /nodes/{id}/ingest-source` | 併不進去的內容不刪來源，回 400：目標放不下的欄位（含 `language`）、第一題前的說明文字、同題不同的圖片或網址、分類裡已有的同名題。文件還分給兩個以上的其他分類時也回 400；只有文件自己那個分類時是搬移 |
| 文件被編輯（`sync_entries_for_source`） | 節點保留原有的題目；只有一個節點用這份文件時照檔案順序排，分給多個節點時保留各節點自己的順序；檔案拿掉的題目從所有節點移除，隱藏與圖片同步到每個掛載處；整個分類存檔和文件存檔同步時，未掛載題目放進掛載該文件題目最多的節點，刻意拿下選單的題目除外（記在 `.qa_nodes.json` 的 `detached`）；那個節點已有同文字的選單專用題時，直接接上文件。檔案還在但讀不出任何題目時不動，可能是改到一半。文件編輯不會刪節點 |
| `POST /nodes/{id}/entries` | 帶 `source_path` 是掛載文件裡已有的題目，隱藏與圖片取自文件；不帶是新增選單專用題目 |
| `DELETE /nodes/{id}/entries` | 只把題目拿下這個節點，文件的題目留在檔案裡、仍可被檢索，也不會被同步放回去 |
| `DELETE /nodes/{id}` | 只拿掉分類與掛載，文件留著、仍可被檢索，裡面的題目也不會跑到別的節點 |
| `GET /questions` | 只讀：所有題目一題一列（來源文件＋題目文字為身分，換行符號不算差異），附分類、語言與狀態；圖片已判定過的列帶 `image_kind`，文件列另帶 `content_hash`；契約見 `brain/README.md` |
| `PUT /questions` | 直接更新標記為 QA 的來源文件裡單一題目的內容（問題、答案、圖片、網址、隱藏），保留原列位置、`index` 與其他列；帶 `base_hash` 時比對文件目前的 `content_hash`，載入後被改過就回 409。用 `original_q` 定位原題，找不到回 404，題目或答案空白回 400；改名撞到同檔已有的別題時（無論答案是否相同）一律回 400、不做合併，會讓其他掛載分類出現同名題也回 400。寫檔與節點改名／同步（`rename_questions_in_nodes`、`sync_entries_for_source(..., delete_emptied=False, place_unmounted=False, keep_order=True)`）全有或全無，失敗即還原檔案與節點。未分類題目維持原狀態，各分類的題目順序不變（即使只有一個分類引用這份文件，也不照檔案順序重排），從選單拿下的題目改名時也會更新 `detached`。成功後排程重建索引並回傳讀回的題目與新 `content_hash` |
| `POST /questions/move` | 一次完成單題或批次跨分類移動／未分類題目掛載，只讀寫一次 `.qa_nodes.json`，全有或全無：目標分類不存在回 404，`from_node_ids` 缺少該題（`question`＋`source_path`）回 404，目標分類已有其他來源的同名題或同批兩題文字相同回 400，訊息列出問題題目且整批不動。`from_node_ids` 為空時沿用單筆掛載的 QA 來源驗證，再由 `source_path` 讀取題目掛上；目標已有相同題目與來源時保留原位置，只從指定的其他分類拿掉。從原分類拿掉後即使不再掛在任何分類也不記進 `detached`（屬於搬移而非刻意拿下選單） |
| `GET /sync-status` | 回傳 `{"categories": {"<node_id>": "synced" \| "updating" \| "failed"}}`（`knowledge/qa_sync_status.py`）。每個分類只看直接掛載的 `qa_entries`（不合併子分類），去掉重複 `source_path`、略過選單專用題，只比對可索引且未停用的文件指紋（每份文件單次請求只算一次）。全部已同步或無需檢查的文件回 `synced`；有文件未同步時，專案 `pending` 或 `running` 回 `updating`，否則有 `last_error` 回 `failed`，兩者皆無（例如重啟清空記憶體狀態或外部改檔）則刻意補排一次 `schedule_reindex` 自我修復並回 `updating`。廠商請求以 `visible_workspace_path` 過濾來源（同 `_vendor_node`），只含隱藏來源的分類過濾後沒有可見文件而回 `synced`，不洩漏失敗也不觸發重建 |
| `GET /export` | 只讀：匯出快速回覆為與匯入同格式的 Excel（`.xlsx`，工作表「快速回覆」，檔名 `快速回覆_YYYYMMDD.xlsx`，台北時間）；固定欄位為語言、第一層、第二層、第三層、問題、答案、圖片、連結、顯示（是／否）、順序，一列一題一個位置（超過三層的舊分類以 ` / ` 併進第三層），未分類題目排在最後且分類與順序留空；廠商只輸出可見來源的題目與選單專用題 |
| `GET /nodes` | 不會替沒掛節點的 QA 文件建節點；要進選單用 `POST /nodes/adopt-source`（把文件拖進問答樹） |
| 刪除文件 | 移除所有引用，只有因此變空且沒有子節點的節點會一起刪除 |
| `POST /knowledge/raw/preview` | 只讀預覽（`qa_import_preview.py`）：重用匯入的 `prepare_qa_table`、`prepare_qa_document`、`question_paths`、`place_entries_by_path`、`compare_reupload` 與 `qa_table_notes`，不寫檔、不改節點、不搬原始檔。一般文件只回 `{"kind": "document"}`；問答表回 `kind: "qa"`、`target`、`existing`、`errors`（換行串接後與匯入拒絕原因相同）、`duplicate_rows`（同一題出現多次時，計入該題的每一列）、`questions`（每題 `question`、`status` 為 `new`／`same`／`conflict`、`placement` 為分類路徑陣列或 `null`、`language`，`conflict` 另附 `old` 與 `new` 的 `answer`、`image`、`url`）、`missing_images`（`{image, questions}` 清單）與 `notes` |
| 重傳同名問答表 | 合併進現有文件：新題加入，新檔沒有的舊題留著，要刪到編輯畫面刪；隱藏狀態與各分類的位置不動。舊檔沒填的圖片或連結會補上。同一題的答案、或兩邊都有值的圖片與連結不同時，若 `POST /knowledge/raw/commit` 沒帶 `decisions` 或有衝突題目未決定，整份不匯入並列出衝突；若有帶 `decisions[<raw 檔名>].conflicts[<題目>]`，依四種決定處理：（1）`overwrite`：更新答案，圖片和連結有填才更新，留白則保留原值；題目文字、隱藏狀態與各分類位置不動；（2）`keep`：維持舊內容，新列不匯入；（3）`both`：舊題不動，新列以「原題目（新）」（已存在則用「（新2）」，依此類推）加入文件並設為隱藏（`hidden=True`），結果 `both` 列出新增的隱藏題目；（4）`later`：與 `keep` 一樣舊題不動，結果 `later` 列出 `{question, answer}` 與原始上傳檔路徑 `origin_path`（`archive/originals/...`）。`decisions[<raw 檔名>].images` 可把表內圖片值替換成補傳後的 `image_id` 再寫入文件與節點；補傳的 `image_id` 不存在時整份不匯入。分類已刪除的文件只更新內容，不回選單，表裡有 `path` 也一樣；分類還在但題目都拿掉了，題目會接回那個分類。換行符號不同不算內容不同 |
| 匯入表的分類欄（`level1`、`level2`、`level3`，以及舊的 `path` 欄） | `level1`（別名 `第一層`、`第一层`）、`level2`（別名 `第二層`、`第二层`）與 `level3`（別名 `第三層`、`第三层`）會自動放在這題對應的語言分類底下（混語言的表依每題語言，否則依整份語言；找不到語言分類就放最上層，缺語言分類的提示照現有規則）。舊的 `path` 欄（別名 `路徑`、`分類`）仍相容，用 `/`（全形斜線與反斜線也算）分層，例如 `中文/產品/EUS`，維持照填的放、不自動加語言前綴。同層名稱相同（不分大小寫與全半形）就併入，隱藏與顯示同名時放顯示中的，沒有才新建。寫檔前檢查三種格式錯誤，有任何一列不符就整份不匯入（不寫檔也不動 `.qa_nodes.json`），一次列出所有違規題目：（1）同列同時填了「分類」和「第一層／第二層／第三層」；（2）填了下一層、沒填上一層；（3）`path` 去掉開頭語言分類名稱後超過三段。匯入掛題目（`place_questions_by_path`）照文件順序（依 `index`／`順序` 欄排序）逐題掛入；重傳時已掛在別處或刻意拿下選單的題目不動，只有新題依文件順序接在後面。同一分類已有同名題目時不掛上去，並在匯入結果列出。`display=false` 的題目掛上去但隱藏。同一份表裡 `path` 與 `level1`～`level3` 都空白的題目放進以檔名命名的分類 |

`source_file` 與 `source_path` 只接受 `knowledge/` 底下的文件，路徑含 `.` 開頭的資料夾（`.qa_images`）也不行，比對前先統一寫法。存回文件前一律讀回比對，讀出來的內容和預期不同（例如答案裡有 `## ` 開頭的行）就回 400，所有檔案與節點都不動；寫到一半失敗會還原檔案、節點與新檔的 meta。

問答存檔、文件頁存檔、刪除、搬移、覆蓋上傳、建立筆記與匯入都進同一把鎖（`knowledge_admin.qa_document_lock`，不可重入），路徑先統一寫法。`GET /knowledge/document` 回 `content_hash`，`PUT` 帶回 `base_hash` 時，載入後被改過就回 409，避免開著的舊全文蓋掉問答剛存的內容；檔案還不存在時以空字串的雜湊比對；不帶就不檢查。`PUT` 的回應另帶新版本的 `content_hash`。比對與寫入另在 `document_save_lock`（跨行程檔案鎖）裡，與人設 API 共用。覆蓋上傳已在問答樹上的文件時仍是 QA 文件，並同步節點。

已知限制：共用文件在文件頁改題目文字時，系統分不出是改名還是刪舊加新，新題會放進第一個引用的節點。文件頁打錯引號讓 CSV 暫時少很多題時，改回來後拆分回不來，要重新掛。

QA CSV 可以有 `language` 欄（別名 `lang`、`語言`；值接受 `zh`、`en`、`es`、`ja`、`ko` 與中文、English、Español 等名稱）。切段時寫進段落 `metadata.language`，檢索的語言排序先看它，沒標才看文件語言，所以一份 CSV 可以混多種語言。Markdown 文件仍是一份一種語言。匯入時表格有語言欄就保持 CSV；已是 Markdown 的文件重傳時，新題的語言欄會被略過。既有 CSV 可用 `python -m scripts.label_qa_languages <project_id>` 預覽，加 `--write` 寫入；有值的列不會被改，判錯直接改檔案，人工指定語言的文件整份略過。


### 5. 檢索 (Hybrid Search)

知識與記憶**不直接注入 prompt**，而是由 LLM 在 agent loop 中呼叫 `search_knowledge`、`search_memory` 工具取得（第 9 節）。唯一的例外是 auto recall（第 5.3 節）。

#### 5.1 Hybrid search

`memory/retrieval.search_records()` 預設使用 **Hybrid Search（Vector + FTS）**：

- **向量搜尋**：尋找語意相近的段落。
- **全文搜尋（FTS）**：尋找包含特定專有名詞或型號的段落。
- 兩路名次表以 RRF 融合（`RAG_RRF_K`，預設 60），輸出 min-max 正規化的 `_score`；FTS 不可用時退回 vector-only。
- **相似度門檻**：跟問題的 cosine 相似度低於 `retrieval` 門檻的段落丟掉；FTS 也命中的段落補算相似度，改用較寬的 `retrieval_fts` 門檻（常見字的 FTS 命中不能無條件放行）。
- **去重**：exact text 與向量相似度（`dedup` 門檻）兩層去重，留排前面的。
- **人設過濾**：記錄 `metadata.persona_id` 為空或 `global` 時所有人設可見，否則只回給該人設。
- **語言排序**：見第 14.1 節。

所有向量門檻（檢索、FTS 命中、去重、記憶合併、夢境整理、語意切段、網路結果重排）都寫成 cosine 相似度（0–1，越大越像），每個 embedding 版本一組，定義在 `memory/thresholds.py`；EmbeddingGemma 2 的檢索門檻為 0.68、FTS 命中 0.63。查詢退回另一個版本的索引時，用那個版本的門檻。要調整用 `EMBEDDING_THRESHOLDS` 依版本覆寫，例如 `{"gemma": {"retrieval": 0.68}}`。LanceDB 回的是 L2 平方距離，向量已正規化，距離 = 2 − 2 × 相似度，換算集中在 `memory/thresholds.py`。

```python
# 概念流程（實際程式：tools/builtin/knowledge_tools.py、memory/retrieval.py）
route = encode_query_with_fallback(query, project_id=project_id, table_names=("knowledge",))
results = search_records(
    table_name="knowledge",
    query_vector=route.vector,
    top_k=top_k,
    query_text=query,
    query_type="hybrid",
    persona_id=persona_id,
    project_id=project_id,
    embedding_version=route.version,
    language=language,
)
```

`POST /brain/search` 提供同一套檢索給管理介面；`query_type=hybrid` 時可用 `expand` 或 `RAG_QUERY_EXPANSION_ENABLED`（預設關）讓 LLM 產生語意擴展詞，每個詞另跑一次 vector + FTS 並一起進 RRF。

#### 5.2 `search_knowledge`

1. 參數 `queries`（陣列）與 `top_k`。模型改寫的每條查詢與使用者原句各檢索一次，以 RRF 融合後保留 `KNOWLEDGE_SEARCH_MERGE_LIMIT`（預設 5，依回覆模式覆寫）筆。
2. **Graph RAG**：依 `note_graph` 帶入命中檔案一跳內相鄰檔案的段落，放在結果的 `related`；連到超過 20 個檔案的 hub 節點略過。相關段落只保留命中段落有的語言。
3. 每筆結果標記 `trust_boundary: untrusted_reference_data`，並產生 `citations`。

#### 5.3 長期記憶檢索與 auto recall

* `search_memory` 工具檢索 `memories` 表（`RAG_MEMORY_TOP_K`，預設 3）。
* **Auto recall**（`AUTO_RECALL_ENABLED`，預設開）：生成前依本輪訊息檢索記憶，候選數為 `RAG_MEMORY_TOP_K × RAG_RERANK_CANDIDATE_MULTIPLIER`，依時間衰減（`MEMORY_DECAY_RATE_PER_DAY`）與重要度（`MEMORY_IMPORTANCE_WEIGHT`）重排後套用檢索門檻。有 Jev 時先由 Jev 篩選相關記憶並條列（`AUTO_RECALL_USE_JEV_FILTER`），失敗才用 LLM 摘要；結果以 `ACTIVE_RECALL_CONTEXT` 區塊放進 system prompt。單一 session 可用 `POST /brain/sessions/{id}/recall-toggle` 關閉。

### 6. 訊息處理層 (Message Handling Layer)

大腦不把 `message` 直接丟給 LLM，而是先經過 message pipeline（`protocol/message_envelope.py`、`core/pipeline.py`、`safety/guardrails.py`）：

1. **Normalize**：`build_message_envelope()` 把請求正規化成 `MessageEnvelope`（`content` + `RequestContext`），再轉成 `BrainMessage`。`message_type`（即 role）限 `system / user / assistant / tool / control` 五類。
2. **Enrich**：補上 `trace_id`（request state、body 或自動產生）、`session_id`、`channel`（body 或 `X-Brain-Channel`，預設 `web`；經 Backend 的請求不會帶這個標頭）、`locale`（body 或 `Accept-Language`，預設 `zh-TW`）、`persona_id`、`project_id`（優先用 Backend 的可信標頭 `X-OpenVMan-Project-ID`，沒有時才用 body 或 `message.project_id`；`X-Brain-Project` 不再採用）、`client_ip` 與 `metadata`。
3. **Guard**：檢查訊息不可為空、長度不超過 `MAX_INPUT_LENGTH`、channel 與識別字格式、限流、prompt injection 與 session 限制（第 16 節）；不通過時回 400。
4. **Route**：`route_message()` 依 role 決定路徑（第 9.1 節）。
5. **Assemble**：最後一步才組裝 LLM prompt（第 7 節）。

```python
@dataclass(slots=True)
class BrainMessage:
    role: str           # system | user | assistant | tool | control
    content: str
    trace_id: str
    session_id: str | None
    persona_id: str
    project_id: str
    locale: str
    channel: str
    metadata: dict[str, Any]
```

### 7. Prompt 組裝與字元預算 (Prompt Assembly & Budget)

`core/prompt_builder.build_chat_messages()` 組出 `[system, 最近對話..., user]`。system prompt 依序包含（固定內容在前、每輪會變的在後：Gemini 隱式快取只認完全相同的開頭，順序調整前只命中 25% 輸入 tokens；`tests/memory/test_prompt_recall.py` 檢查每輪內容不會插到固定內容之前）：

```
┌──────────────────────────────────────────────┐
│ 開場定位（openVman Brain 的對話核心）           │
│ 工具使用說明（不給工具時改為無工具版本）         │
│ 產品規格篩選規則（專案有規格表時）               │
│ IDENTITY → SOUL → MEMORY → AGENTS → TOOLS      │
│   → LEARNINGS → ERRORS（依人設解析的核心文件）   │
│ GUARDRAILS（<guardrails> 包起來，優先於人設）     │
│ 回答規則                                       │
│ ASR 詞表（第 14.5 節）                          │
├──────── 以下每輪會變 ─────────────────────────┤
│ ACTIVE_RECALL_CONTEXT（auto recall 摘要）      │
│ REQUEST CONTEXT（trace_id、channel、locale、    │
│   persona_id、message_type、current_time）     │
│ 較早對話摘要                                   │
│ 本輪回答語言與長度（第 14.3 節）                 │
│ 當輪語氣與檢索提示（每輪決策）                   │
└──────────────────────────────────────────────┘
```

保護規則每個專案固定，放在人設之後、回答規則之前，仍在快取的固定前綴內。廠商改得到 `SOUL.md` 與 `AGENTS.md`，所以標籤寫明兩者衝突時以保護規則為準；`core/prompt_templates.py` 的固定安全規則照舊。

* **不能偽造**：system prompt 最後會被壓成一行，所以真的保護規則以 `GUARDRAILS（保護規則：…）` 標籤開頭、內容跳脫後包在 `<guardrails>…</guardrails>` 裡（`knowledge.workspace.guardrails_block`）。其他區塊（人設、記憶、學習紀錄、auto recall、對話摘要、當輪提示）組進去前先用 `strip_guardrails_markers` 移除同名標籤與標題，HTTP 與 Live 都一樣。
* **不截斷**：保護規則不套區塊字元預算；`compress_text_keeping`（`infra/reflection.py`）在 system prompt 預算與 `enforce_context_budget` 的 system 壓縮時都把標籤到 `</guardrails>` 這一段整段保留，其餘內容依原比例分配剩下的字數；剩下的空間放不下其他內容時只留保護規則。長度由寫入時的上限保證。

每輪決策判定不需要知識庫時，會改寫工具說明與回答規則裡「一定要先查」的句子，只有這類回合的快取會從工具說明斷開。

`current_time` 以 `DREAMING_TIMEZONE`（預設 `Asia/Taipei`）顯示。短期記憶取最近 `SHORT_TERM_MEMORY_ROUNDS × 2` 則訊息（至少 8 則），每則最多 600 字；更早的訊息另以「較早對話摘要」帶入最後 8 則、每則最多 120 字。

預算以**字元**計算（`config.py`）：

| 區塊 | 設定 | 預設 |
|---|---|---|
| 整份 messages | `PROMPT_TOTAL_CHAR_BUDGET` | 150000 |
| system prompt | `PROMPT_SYSTEM_CHAR_BUDGET` | 100000 |
| 最近對話 | `PROMPT_HISTORY_CHAR_BUDGET` | 15000 |
| 較早對話摘要 | `PROMPT_HISTORY_SUMMARY_CHAR_BUDGET` | 5000 |
| `SOUL` / `MEMORY` | `PROMPT_SOUL_CHAR_BUDGET` / `PROMPT_MEMORY_CHAR_BUDGET` | 20000 / 20000 |
| `AGENTS` / `TOOLS` | `PROMPT_AGENTS_CHAR_BUDGET` / `PROMPT_TOOLS_CHAR_BUDGET` | 10000 / 10000 |
| `IDENTITY` | `PROMPT_IDENTITY_CHAR_BUDGET` | 3000 |
| `LEARNINGS` / `ERRORS` | `PROMPT_LEARNINGS_CHAR_BUDGET` / `PROMPT_ERRORS_CHAR_BUDGET` | 8000 / 5000 |
| `GUARDRAILS` | 不截斷；寫入上限 `GUARDRAILS_MAX_CHARS` | 5000 |

**溢出處理**（`core/pipeline.enforce_context_budget`）：超過的區塊以保留頭尾的方式壓縮（`compress_text`）；整份 messages 超過總預算時，先由舊到新移除對話輪次，仍超過才壓縮 system prompt。

### 8. Provider Router 與 Fallback (Key / Model Fallback)

LLM 呼叫一律經 `core/llm_client.py`，不假設單一金鑰、單一模型永遠可用。

* **Fallback chain**（`core/fallback_chain.py`）：`LLM_FALLBACK_CHAIN` 為 `provider:model,provider:model,...`，有值時其順序就是實際呼叫順序，不會把 `LLM_PROVIDER` 額外插入鏈首；未設定時為 `LLM_PROVIDER` 搭配 `LLM_MODEL` 與 `LLM_FALLBACK_MODEL`。
* **Gemini 模型展開**：鏈中的 `gemini` 項目會依 model discovery 展開成可用的 Gemini 模型清單（主模型在前）；`LLM_DISABLE_MODEL_DISCOVERY=true` 時照設定原樣使用。
* **有界跳轉**：單次請求最多 `LLM_MAX_FALLBACK_HOPS`（預設 4）跳；沒有金鑰的 provider 直接略過。
* **Provider 端點與金鑰**：`gemini`、`groq` 有內建的 OpenAI 相容 base URL；其他 provider 以 `LLM_BASE_URL` 指定端點。各 provider 金鑰為 `GEMINI_API_KEY`、`OPENAI_API_KEY`、`GROQ_API_KEY`，主 provider 另可用 `LLM_API_KEYS`（逗號分隔）／`LLM_API_KEY`。
* **Key pool**（`core/key_pool.py`）：失敗依類型分類並處置——401／403 停用該金鑰；429 或 quota／insufficient／exhausted 長冷卻（`LLM_KEY_LONG_COOLDOWN_SECONDS`，300 秒）；其他限流、5xx、連線與逾時短冷卻（`LLM_KEY_COOLDOWN_SECONDS`，60 秒）。fallback chain 解析不出任何 hop 時，才改用主 provider 的 key pool，依上述冷卻與停用狀態逐一輪替金鑰與模型；chain 的每個 provider 只用其第一把金鑰。
* **觀測**：每一跳的成功或失敗、切換原因與整條鏈耗盡都記入 metrics 與 structured logs（`trace_id` 綁定同一條鏈），route 失敗另寫入 `.learnings/ERRORS.md`。所有 hop 皆失敗時回 502（`LLM_OVERLOAD`）。
* **逾時**：見 8.1。不在聊天回合內的呼叫（建圖譜、正規化、摘要）照 `LLM_REQUEST_TIMEOUT_SECONDS`（預設 20 秒）等完整回應。

```env
LLM_FALLBACK_CHAIN=gemini:gemini-3.5-flash-lite,openai:gpt-4.1-mini,groq:openai/gpt-oss-120b
```

#### 8.1 回答路徑逾時 (Answer-Path Timeouts)

`POST /brain/chat` 與 `/brain/chat/stream` 綁定一個回合預算（`core/turn_budget.py`，context var，跟取消旗標一樣傳進工具與 LLM 執行緒）。綁定時：

| 節點 | 設定（預設） | 逾時處置與原因碼 |
|---|---|---|
| LLM 連線 | `LLM_CONNECT_TIMEOUT_SECONDS`（3） | 換下一站；`timeout_connect` |
| LLM 串流讀取（首字與 chunk 間隔共用） | `LLM_FIRST_TOKEN_TIMEOUT_SECONDS`（7） | 換下一站；尚未收到字為 `timeout_first_token`，之後為 `timeout_stall` |
| LLM 串流整段 | `LLM_REQUEST_TIMEOUT_SECONDS`（20） | 換下一站；`timeout_total` |
| LLM 非串流整段 | `LLM_NONSTREAM_TIMEOUT_SECONDS`（10） | 換下一站；`timeout_total` |
| 一次 LLM 呼叫的跨站預算 | `LLM_FIRST_TOKEN_BUDGET_SECONDS`（15） | 每站時限取「站時限」與「剩餘預算」較小者；剩不到 0.5 秒不開下一站，整條鏈以 `budget_exhausted` 結束 → 502 `LLM_OVERLOAD` |
| 整輪 | `CHAT_TURN_BUDGET_SECONDS`（30，從收到請求起算） | 第 2 輪起不再開新的 LLM／工具輪，以 `ToolPhaseError` 的退路用已取得的工具結果作答（退路那次 LLM 呼叫有自己的跨站預算）；工具時限取 min(工具時限, 剩餘預算)，至少 1 秒 |
| `search_knowledge` | `KNOWLEDGE_SEARCH_TIMEOUT_SECONDS`（6） | 整個工具逾時：該輪不帶知識庫作答。到 80% 時不再查下一條查詢、不做圖譜擴展；某條查詢逾時後其餘查詢略過 |
| 圖譜鄰居擴展 | `KNOWLEDGE_GRAPH_TIMEOUT_SECONDS`（1） | 逐個鄰居檢查，超過即回傳已抓到的鄰居 |
| 查詢 embedding | `EMBEDDING_QUERY_TIMEOUT_SECONDS`（2）、`EMBEDDING_QUERY_MAX_RETRIES`（1） | 改用全文檢索（FTS only，`search_records` 的 `query_vector=None`），同一次 `search_knowledge` 其餘查詢不再呼叫 embedding；另記一筆 `node=rag_lexical_fallback`（embedder 自己的 `rag_embed_query` 失敗照記，不重複）。退避上限為時限的 1/4 |
| 向量／全文檢索、RRF 融合 | 無獨立時限 | LanceDB 在本機執行、無法中途打斷；記時間，由 `search_knowledge` 時限把關 |
| 整個請求 | 回合預算＋2×跨站預算＋`LLM_REQUEST_TIMEOUT_SECONDS`＋10（90） | 設取消旗標，回 504 `GATEWAY_TIMEOUT`（串流為 `error` 事件） |

未綁定回合預算的呼叫（索引、記憶整理、背景摘要）沒有跨站預算，非串流 LLM 照 `LLM_REQUEST_TIMEOUT_SECONDS`，embedding 照 `EMBEDDING_SERVICE_TIMEOUT`（30 秒）與 `EMBEDDING_SERVICE_MAX_RETRIES`（3）。

* **原因碼**：`timeout_connect`、`timeout_first_token`、`timeout_stall`、`timeout_total` 與 `transient_error`（連線被拒、其他錯誤）、`provider_error`（5xx）、`request_invalid`（400，請求本身被拒）等分開記。key pool 與 `provider_health` 仍把逾時當暫時性失敗（短冷卻、連續 2 次冷卻 60 秒）；`request_invalid` 只換下一站，不冷卻也不扣 key（訊息提到 API key 的 400 除外，那是 Gemini 回無效 key 的方式）。
* **工具名稱**：送給 provider 的工具名一律符合 `^[a-zA-Z0-9_-]{1,64}$`。`core/tool_names.py` 在每次請求把 tools、`tool_choice` 與歷史訊息（assistant `tool_calls`、`role=tool` 的 `name`）裡的技能工具名（`技能:工具`）改寫成 `技能__工具`，回傳的工具呼叫對回原名；只影響送出的副本。
* **串流中途失敗**：已有句子送出的站逾時，仍換下一站重答，`ReplyStream.finish` 補送完整答案，並記 `llm_restart_after_partial_text`。
* **回合準備階段的時間**：`chat_thread_wait`（等工作執行緒）、`chat_register_turn`、`chat_prepare`、`chat_guardrails`、`chat_session_load`、`chat_turn_decision`、`chat_build_prompt`、`chat_execute`、`chat_agent_setup`、`chat_prefetch_knowledge` 也各記一筆 `node_attempt`，事件帶毫秒 `ts_ms`。
* **事件**：每次節點嘗試一筆。LLM 為 `llm_route_attempt`（`node=llm_hop`、`provider`、`model`、`hop_index`、`outcome`、`elapsed_ms`、`mode`、`timeout_s`、`first_token_ms`、`streamed_chars`、`error_type`、`error`）；檢索與其他節點為 `node_attempt`（`node` 為 `rag_embed_query`／`rag_query`／`rag_vector`／`rag_lexical`／`rag_lexical_fallback`／`rag_graph`／`auto_recall`，`outcome` 為 `ok`／`empty`／`timeout`／`error`／`skipped`，加 `component`、`elapsed_ms`、`timeout_s`、`error_type`）。另有 `llm_chain_budget_exhausted`、`turn_budget_exhausted`、`tool_timeout`、`chat_deadline_exceeded`，以及逾時後仍在跑的工具或 auto recall 執行緒跑完時的 `node_orphan_finished`。所有事件帶本輪 `trace_id`；`str(exc)` 為空時 `error` 用例外型別名稱。

### 9. 工具調用 (Tool Calling)

* Brain 使用 LLM 的 Native Function Calling。工具回傳值作為 `tool` 訊息餵回 LLM 繼續生成，並一律視為不可信資料，不能授權另一個工具執行。
* 每輪的工具呼叫與結果記在回應的 `tool_steps`。
* LLM 呼叫內部可能使用串流以縮短等待。`POST /brain/chat` 一次回傳完整結果；`POST /brain/chat/stream` 把最終回答逐句以 SSE 送出（第 18 節），工具輪的文字不送出。

#### 9.1 路由模式 (Routing Modes)

`core/pipeline.route_message()` 依訊息種類分流：

1. **Direct Route**：role 為 `system`、`assistant`、`control` 的訊息不帶工具，直接呼叫一次 LLM。
2. **Tool-Enabled Route**：一般 `user` 訊息走 agent loop（`core/agent_loop.py`）的兩段式流程，避免模型憑記憶亂答：
   - **第一次呼叫（必須用工具，平行檢索；只在沒有先查時）**：下一條的伺服器先查是預設路徑，這條只在還要上網或查記憶、這一句沒有文字、或先查關閉時走。帶完整 tool schema，`tool_choice=required`，模型一次決定要查哪些。`search_knowledge` 一定執行（模型漏叫時系統以使用者原句補上），問題涉及公開或即時資訊時同一輪一併叫 `search_web`；同一輪的工具平行執行（`CHAT_FORCE_KNOWLEDGE_SEARCH`，預設開啟；只在 `search_knowledge` 有註冊時生效）。此回合套用 `FORCED_TOOL_MODEL_OVERRIDE`／`FORCED_TOOL_MAX_TOKENS`（預設 400）。
   - **先查知識庫（有知識庫的專案一律先查）**：一般使用者回合（非 slash command）且不必同時強制 `search_web`／`search_memory` 時，伺服器在第一次呼叫前以使用者原句與「上一句問題＋這一句」執行 `search_knowledge`（圖文混合的訊息只取文字部分；這一句沒有文字時不先查）（同一個工具實作，語言分流與圖譜擴充一致），結果以已完成的工具呼叫（帶 Gemini 要求的 thought_signature 略過值）與工具結果放進對話；第一次呼叫改為 `tool_choice=auto`、提供排除 `search_knowledge` 後的工具，模型可直接作答，或在這一輪叫 `filter_products` 等其他工具。這一輪系統提示裡要求先叫 `search_knowledge` 的句子（「第一輪 search_knowledge 一定要叫」「必須先呼叫此工具再回答」等）改寫成「已經查好、結果在對話裡」，免得模型照提示重查。這次先查不計入模型自選的工具輪；模型仍叫已收回的 `search_knowledge`（且沒有其他工具呼叫、沒有文字）時，伺服器丟掉該呼叫並提示「已查過，要篩選就叫 `filter_products`」，這一輪也不計入（每回合只一次），之後的輪數規則同下（`CHAT_PREFETCH_KNOWLEDGE_SEARCH`，預設開啟）。產品規格表的系統提示規則補一句「對話裡已經有這一句的 `search_knowledge` 結果時只叫 `filter_products`」。要不要先查不再由每輪決策的 `needs_knowledge` 判定（`CHAT_PREFETCH_KNOWLEDGE_ALWAYS`，預設開啟；Clef 實測多數問題落在不確定帶、不確定帶原本要多一次只為了產生 `search_knowledge` 呼叫的 LLM 呼叫，還有把門診時間判成否的）：是、不確定、否都先查，閒聊多一次約 0.3 秒檢索；`needs_knowledge` 仍記在決策輸出與 debug／metrics。關閉時照決策：是先查、不確定維持強制工具的第一次呼叫、否不查。
   - **第二次呼叫起（排除知識庫）**：工具結果回填後不再提供 `search_knowledge`，其他工具（`search_web`、wiki、技能）照常，最多再追加 `CHAT_MAX_FOLLOWUP_TOOL_ROUNDS` 輪（依回覆模式），之後不給工具、只能以文字作答（`CHAT_ANSWER_PASS_EXCLUDES_KNOWLEDGE_SEARCH`，預設開啟）。總回合數受 `AGENT_LOOP_MAX_ROUNDS`（預設 6）限制。
   - **產品規格篩選**：專案有 `knowledge/products/<商品線>/_catalog.yaml` 時才提供 `filter_products`（說明帶該專案欄位與單位；多條商品線時多一個必填的 `catalog` 參數指定型錄，舊的 `knowledge/products/_catalog.yaml` 版面仍可讀），system prompt 要求選型、比較、極值類問題在第一輪與 `search_knowledge` 平行呼叫，並寫明規格表收錄的範圍（`_catalog.yaml` 的 `title`），範圍外的產品依檢索片段補列。參數是結構化的情境與條件，回傳各情境的 `matches`／`unknown`／`excluded_count`；null 是未知、不算不符合。格式見 `brain/README.md`「產品規格篩選」。
   - **例外處理**：provider 忽略 `tool_choice` 直接回文字時，第一回合的文字即視為答案並記一筆 warning；工具收掉、只能作答的第一輪（至少跑過一輪工具之後）在呼叫前先加一句「工具已經用完，這一輪請直接以文字回答」（`agent_loop._ANSWER_ONLY_MSG`，每回合一次），模型就不會先叫一次被收回的工具再被催；模型仍呼叫本輪沒提供的工具時，該呼叫不執行，改要求直接用文字回答；空回覆或把工具呼叫寫成文字時各重試一次，重試訊息後面會再附上本輪的回答語言與長度規則（`agent_loop._with_reply_rules`）。工具階段超出輪次或失敗時，以已取得的工具結果加提示再生成一次。
   - 兩個開關都關閉時，第一回合改為 `tool_choice=auto`，每輪都提供全部工具，直到模型以文字作答或達 `AGENT_LOOP_MAX_ROUNDS`。
   - role 為 `tool` 的訊息走同一個 agent loop，但不強制先查知識庫。
3. **Forced Tool Call Route**：訊息以 `/<skill_id>[:<tool>] 參數` 開頭時，`core/slash_command.py` 先重新載入該專案技能，再把訊息改寫成「請立即呼叫工具 `<namespaced tool>`」，第一回合以 `tool_choice` 指定該工具（不強制知識庫）；原始訊息保留在 `metadata.original_user_message` 並以它存入對話。技能動態註冊（第 10 節），新上線或修改過的技能毋需重啟即可使用。Admin Chat 的 `/skill` slash command 即走此路徑。

#### 9.2 回覆模式 (Reply Modes)

請求欄位 `mode` 選擇深度，未知值退回 `standard`；`GET /brain/chat/modes` 列出目前設定。模式值透過 `core/reply_modes.ModeSettings` 覆寫設定，不修改全域 settings。

一般 HTTP user turn 在載入近期歷史後、建立 prompt 前執行一次 `core.turn_decisions` batch，結果只存於伺服器端 `GenerationContext`。固定 5 題 typed questions：knowledge、web、memory 需求、明確回覆語言與當輪 tone；輸入語言不問供應商，由 `memory.language_detect` 規則判斷。題數影響延遲：Clef 包裝層每題固定約 60～80 tokens，延遲與 tokens 成正比，5 題約 0.39～0.52 秒。evidence 僅含當輪原句、最多 6 則 user／assistant 歷史（每則 600 字元）、語音語言、專案主要語言和允許的 read-tool 名稱，總字元上限 6,000。Noul 門檻為 positive 0.7、negative 0.1；choice confidence 0.8 且領先 0.2 才採用。信號逐項棄權，整體 2 秒、每 hop 0.8 秒（OpenAI Decisions 至少 1.5 秒，仍受整體期限限制；`TURN_DECISIONS_HOP_TIMEOUT_SECONDS`；Clef 單次約 450～800 ms，0.6 秒時多半逾時轉 Jev，反而更慢）。全部 hops、設定讀取或 timeout 失敗時使用 baseline policy；auto recall 會跳過本回合的 Jev filter，改走原有 LLM／formatted 摘要路徑。

回應帶圖時同時帶 `image_kind`：`qr` 表示整張以 QR code 為主（解得出內容，且佔畫面至少 25%），`image` 是一般圖片；判斷不了時不出現，呼叫端應照常顯示。判斷由 `knowledge/qa_images.py` 用 OpenCV 執行，只看「偵測到」會誤判插圖，所以要解得出內容；上傳時判斷，舊圖第一次用到時補判，結果依檔案大小與修改時間存在 `knowledge/.qa_image_kinds.json`，之後只查表。後台的題目清單（`GET /knowledge/qa/questions`）與分類題目（`GET /knowledge/qa/nodes/{id}/merged`）也從這份表帶出 `image_kind`，但只查不判：沒判斷過或圖檔換過的圖不帶，後台顯示「未判定」。既有圖片可跑 `python -m scripts.classify_qa_images` 一次補完。

回答附圖由 `core/reference_media.py` 決定：`search_knowledge` 一有附圖或附網址的結果就在背景把使用者問題與前 5 筆候選（有 `image_id` 或 `url` 的 QA）交給決策鏈（`choice`，含 `none`），與模型寫回答同時進行；使用者送出的是「分類 題目」（各前台點快速問題時送出的格式，由 `knowledge/qa_tapped.py` 照原文辨認）時，`search_knowledge` 直接讀出那一題放在結果最前面（不靠語意檢索查到它），`core/turn_reads.py` 也用題目原文檢索，附件直接用那一題的，不問決策鏈；選中的那筆回傳它的 `image_id`／`url`，`none` 或信心低於 `CHAT_REFERENCE_MEDIA_MIN_CONFIDENCE`（預設 0.6；圖與連結都相同的候選，機率加在一起算）時不附並拿掉 citations 的 `image_id`、`image`、`url`、`source_url`，`CHAT_REFERENCE_MEDIA_DECISION_ENABLED=false`／逾時／失敗時沿用第一筆 citation 的圖片。專案開啟 `links_only_when_specific` 時，同一次決策多問 `specific`（noul，門檻 0.5；證據另帶候選的題目與最近 4 則對話）：未達門檻時只回 `image_id`、不回 `url`，沒有決策結果時也不附連結。每輪決策另有 `wants_previous_picture`（只在對話紀錄裡有附過圖的 assistant 訊息時才問；noul，門檻同其他是非題 0.7；決策證據中附過圖的 assistant 訊息尾端標 `[A picture was shown with this reply.]`），判定為是時把 session 中最近 3 張已顯示的圖（assistant message metadata 的 `image_id`／`url`，附上引出它的 user 問題）排在候選前面、建構時即開始選；與這一輪檢索到的同一張圖去重。可替換回合在暫存時決定一次，確認時沿用。HTTP Chat 預設（`CHAT_PREFETCH_KNOWLEDGE_ALWAYS`）不論 `needs_knowledge` 結果都由伺服器在第一次 LLM 呼叫前先執行 `search_knowledge`（見 9.1「先查知識庫」），`needs_knowledge` 只記錄訊號；關閉時高信心 `needs_knowledge=false` 略過知識檢索（仍保留 knowledge tool 供 agent 補查）、高信心 `true` 先查、不確定維持強制工具那一輪；正向 web／memory 會在合法工具第一輪以原句補上缺失 read call。要先查哪些、用什麼查詢由 `core/turn_reads.py` 統一決定（HTTP 與 Live 共用；知識庫查詢是這一句加「上一句＋這一句」，關閉 session recall 時取消 memory read），執行與放回對話的方式由各入口負責。Live finalized text 會在送出 generation 前並行執行必要 read-only prefetch，並以 bounded envelope 提供結果；結果明確標為不可信參考資料，已完成來源不重複呼叫，帶 citations 的結果照一般工具呼叫送出 `server_search_results`。預取總時限為 `LIVE_GEMINI_PREFETCH_TIMEOUT_SECONDS`（預設 1 秒），逾時的那項取消並改列 `required_reads` 由模型自己查。`[視覺事件]` 回合不跑決策與預取。Mode、工具 registry、URL2MD 開關與 session recall 開關仍由既有程式決定。memory positive 使用 `search_memory` 並略過同回合 auto-recall；session recall 關閉時不會強制 memory read。memory write 仍由原本明確使用者意圖閘門控制。語言解析把 input、retrieval 與 response 分開；明確回覆語言優先於 ASR，response language 不會改寫訊息標籤或 TTS speech-language。Tone 只加當輪 delivery hint，不持久化。

| 模式 | 追加工具輪 | 知識融合筆數 | 網路搜尋 | `read_web_page` 網址上限 |
|---|---|---|---|---|
| `fast` | 0 | 3 | 不提供網路工具 | 1 |
| `standard`（預設） | 1 | 5 | 最多 8 筆 | 3 |
| `deep` | 4 | 10 | 最多 12 筆 | 5 |

呼叫端可用 HTTP `decision_debug=true` 或 Live `set_decision_debug` 開啟當輪診斷。HTTP 回應的 `decision_debug` 與 Live `server_decision_debug` 只回固定 question IDs、normalized 答案／機率、接受門檻結果與套用 policy，排除 evidence、自由文字理由與密鑰。前台自 2026-12-24 起不使用。這是明確選用的除錯例外，情緒標籤仍不寫入 session/history、chat-turn delivery payload、usage 或服務日誌。Live event schema 及 generated contracts 位於 `contracts/`。

#### 9.3 內建工具

內建工具由 `tools/builtin/__init__.py` 註冊，再依回覆模式與專案篩選（`agent_loop._tools_for_mode`、`_tools_for_project`）。

| 工具 | 用途 | 條件 |
|---|---|---|
| `search_knowledge` | 檢索專案知識庫（第 5.2 節） | 一般回合第一輪必定執行 |
| `get_document` | 讀取 workspace 內單一文件（`TOOL_DOCUMENT_CHAR_LIMIT` 截斷） | |
| `filter_products` | 依產品規格表篩選、排序產品 | 專案有 `knowledge/products/<商品線>/_catalog.yaml` |
| `search_memory` | 檢索 `memories` 表 | |
| `save_memory` | 寫入長期記憶 | 僅在使用者本輪明確要求記住時執行，由決策供應鏈判斷（失敗時用關鍵字規則） |
| `search_web` | 透過 2md 搜尋公開網路，結果以 embedding 對原句重排並過濾 | 全站 `URL2MD_SEARCH_ENABLED` 與呼叫者皆允許，且回覆模式支援網路工具 |
| `read_web_page` | 透過 2md 將網頁、PDF 等轉成 Markdown，參數 `urls` 一次帶多個 | 全站 `URL2MD_READ_ENABLED` 與呼叫者皆允許，且回覆模式支援網路工具。只接受公開位址 |
| `publish_wiki` | 發布長篇報告到設定的 Wiki，只回傳公開 `shareUrl`。預設關閉：`WIKI_PUBLISH_ENABLED=true` 且設定 `WIKI_API_BASE_URL` 才提供 | `WIKI_PUBLISH_ENABLED`、`WIKI_API_BASE_URL` |
| `graph_query`、`graph_explain`、`graph_status` | 查詢專案知識圖譜 | |
| `request_action` | 向使用者提議動作卡片（第 9.4 節），工具本身不執行 | |
| `query_faq`、`query_order` | 示範用工具，讀 `tools/mock_data.py` 的假資料 | |

全站停用的網路與 Wiki 工具不會註冊給 HTTP Chat 或宣告給 Gemini Live。修改全站開關後需重啟 Brain。2md 端點順序、重試與 circuit 規則見 [Brain 的網路工具說明](../../brain/README.md#網路工具2md)。

HTTP Chat、SSE 與 Gemini Live 依已驗證的 `X-OpenVMan-Web-Search` 控制 `search_web`、`read_web_page`。`0` 時，工具從系統提示及模型宣告排除，預取跳過，工具執行也會拒絕。`1` 時仍須符合全站開關及適用的回覆模式。未帶標頭的內部呼叫（例如 A2A、排程）沿用全站開關。廠商回合必須明確收到 `1` 才開放網路工具，其他工具仍受廠商允許清單限制。

#### 9.4 Action Request Flow（操作者確認型動作）

具副作用或需人為確認的操作，agent 只能**提議**、不能直接執行（`tools/actions.py`）：

* LLM 呼叫 `request_action`（`action` + `params` + `reason`），Brain 依登錄表驗證後回傳結構化的 `action_request` payload（名稱、標籤、說明、`kind`、端點、風險等級、參數），出現在該工具步驟的結果中（回應的 `tool_steps`，存入訊息 metadata 的 `action_requests`）。
* Admin UI 的 `ActionRequestCard` 呈現提案；操作者確認後由前端自行呼叫對應的 HTTP 端點或切換頁面，Brain 不代為執行。
* `kind` 分為 `mutate`（確認後呼叫端點）、`navigate`（切換頁面）、`embed`（在對話中嵌入頁面）。目前登錄的動作為 `rebuild_graph`（重建知識圖譜，需確認）、`open_graph_view`（切到圖譜分頁）、`embed_graph_view`（嵌入圖譜視覺化）。
* 新增動作是在 `_ACTIONS` 登錄一個 `ActionSpec`；登錄只讓 agent 能提出確認卡片，不賦予執行權。

### 10. 大腦技能系統 (Brain Skills System)

* **兩種範圍**：共用技能放在 `brain/skills/<id>/`（掛載到容器 `/skills`，唯讀，所有專案可用）；專案技能放在 `/data/projects/<project_id>/skills/<id>/`，於首次使用或 `reload_project_skills` 時載入。
* **檔案**：`skill.yaml` 定義 `id`、`name`、`description`、`version` 與 `tools[]`（各含 `name`、`description`、`parameters` JSON Schema）；`main.py` 實作與 `tools[]` 同名的 Python 函式。
* **命名空間**：共用技能的工具註冊為 `<skill_id>:<tool>`（例如 `weather:get_weather`），專案技能為 `proj:<project_id>:<skill_id>:<tool>`，同 id 可並存。
* **動態註冊**：`tools/skill_manager.py` 與 `tools/tool_registry.py` 在執行期同步，透過 Admin API 新增、修改、啟用／停用、刪除或重新載入的技能，下一次請求即生效，無需重啟 Brain。管理端點：`GET /brain/tools`、`POST /brain/skills`、`PATCH /brain/skills/{id}/toggle`、`GET/PUT /brain/skills/{id}/files`、`DELETE /brain/skills/{id}`、`POST /brain/skills/reload`。
* **安全**：技能 ID 只收 `^[A-Za-z_][A-Za-z0-9_]{0,63}$`（建立與所有 `/brain/skills/{id}` 路由），技能目錄必須落在目標資料夾內；建立時 `skill.yaml` 以 `yaml.safe_dump` 產生，`main.py` 範本只放技能 ID，名稱與說明不進程式碼。技能路由（含 `GET /brain/tools`、`POST /brain/skills/reload`）的 `project_id` 以 `normalize_project_id` 正規化，拒絕 `.`、`..`。`PUT …/files` 先在記憶體驗證 `skill.yaml`（YAML 合法、是 mapping、`tools` 格式正確、`id` 不能改），不合格回 400 且不動磁碟。技能檔案 API 不能上傳或替換 `main.py`；正式環境的技能原始碼應唯讀並經 code review。經 Backend 對外時，共用技能在後台唯讀：改檔案、刪除、建立一律拒絕（內容改 repo 再部署），啟用／停用只限 ROOT，沒寫 `scope` 也當共用技能處理；專案技能需要該專案的編輯權（見 `01_BACKEND_SPEC.md`）。
* **內建技能**：`graphify`（`graphify:run`，執行 graphify CLI 的 query／path／explain／add 等子命令）、`weather`、`joke`、`a2a`（經 Backend internal facade 呼叫，Backend 的 `A2A_ENABLED` 預設關閉）。

### 11. 記憶治理 (Memory Governance)

* **每日日誌**：專案開啟記憶時，每輪對話完成後，`memory/memory.archive_session_turn()` 把 `## HH:MM:SS | session <id>`、`### User`、`### Assistant` 追加到 `workspace/memory/<persona_id>/YYYY-MM-DD.md`。背景另追加一個帶 fingerprint 的 `### Summary` 區塊（相同 fingerprint 不重複寫）。視覺事件等 ephemeral 訊息不寫日誌。
* **記憶維護**（`memory/memory_governance.run_memory_maintenance`）：每輪對話後在背景觸發，最多每 `MEMORY_MAINTENANCE_INTERVAL_SECONDS`（預設 300）秒執行一次；啟動時與 `POST /brain/memories/maintain` 會強制執行。步驟：
  1. 把超過 `TRANSCRIPT_RETENTION_DAYS`（預設 30）天的日誌移到 `archive/memory/`。
  2. 以規則從每日日誌整理摘要（使用者主題與回覆重點各最多 6 條），寫入 `MEMORY_SUMMARIES.md`。
  3. 讀出 `memories` 表，做 exact 與向量相似度（`memory_merge` 門檻，同人設內）去重，換上新的每日摘要記錄後整表重寫。
* **長期記憶寫入**：`save_memory` 工具與 `POST /brain/memories`；`MEMORY.md` 與 `LEARNINGS.md` 由人工維護。
* **錯誤紀錄**：provider route 失敗與生成失敗由 `infra/learnings.record_error_event` 寫入 `.learnings/ERRORS.md`（與最近 20 行重複時略過），超過 `ERRORS_ROTATION_MAX_LINES`（預設 200）行時，較舊的行依月份移到 `archive/errors/YYYY-MM.md`。
* **Dreaming**（`DREAMING_ENABLED`，預設關）：依 `DREAMING_CRON`（預設 `0 3 * * *`，`DREAMING_TIMEZONE`）對每個專案執行 Light → Deep → REM 記憶整合，以 `DREAMING_TIMEZONE` 判斷當天是否已執行，`force=true` 可強制重跑。
  1. **Light**：從每日日誌的摘要區塊與檢索紀錄（`dreaming/.dreams/recall-traces*.jsonl`）收集候選並去重。
  2. **Deep**：依多項訊號加權評分，達 `DREAMING_MIN_SCORE`、`DREAMING_MIN_RECALL_COUNT`、`DREAMING_MIN_UNIQUE_QUERIES` 且與既有記憶不相似（`dreaming_dedup` 門檻）的候選寫入 `memories` 表（`source="dreaming"`）。
  3. **REM**：把近期查詢分群成主題，寫入下一輪使用的階段訊號。
  各階段報告寫在 `dreaming/<phase>/YYYY-MM-DD.md`，每輪摘要追加到 `DREAMS.md`。端點：`GET /brain/dreaming/status`、`POST /brain/dreaming/run`、`GET /brain/dreaming/candidates`、`GET /brain/dreaming/report`。

```
記憶整理流程
┌─────────────┐  每輪追加   ┌──────────────────────┐  規則摘要  ┌──────────────────────┐
│ 對話回合     │───────────►│ memory/<persona>/     │──────────►│ MEMORY_SUMMARIES.md  │
│ (sessions.db)│            │ YYYY-MM-DD.md         │           │ + memories 表（去重） │
└─────────────┘            └──────────┬───────────┘           └──────────▲───────────┘
                                      │ Dreaming（選用）                   │
                                      └──── Light → Deep → REM ───────────┘
```

### 12. 多角色切換 (Multi-Persona)

請求以 `persona_id`（預設 `default`，英數字、點、底線、連字號，1–64 字元，不可是 `.` 或 `..`，一定是 `personas/` 底下的一層）切換虛擬人角色。建立與複製時的新 ID 另外必須以英文字母或數字開頭；舊版建立的 `_sales`、`-night`、`.draft` 這類名稱照常列出、使用與刪除，資料夾名稱不合規則的直接略過、不讓清單失敗：

* 每個 persona 的覆寫檔放在 `workspace/personas/<persona_id>/`；`SOUL.md`、`AGENTS.md`、`TOOLS.md`、`MEMORY.md`、`IDENTITY.md` 有同名檔時優先於 workspace 根目錄，沒有就用根目錄的版本。`.learnings/` 為專案共用。
* 每日日誌依 persona 分目錄（`memory/<persona_id>/`）；長期記憶檢索依記錄 `metadata.persona_id` 過濾（空值或 `global` 為共用）。
* `AVATAR.json` 記錄 persona 綁定的 avatar 角色（`POST /brain/personas/avatar`）。
* 管理端點：`GET/POST/DELETE /brain/personas`、`POST /brain/personas/clone`。
* 角色管理頁的文件端點：`GET/PUT /brain/personas/soul`、`GET/PUT /brain/personas/agents`（`{project_id, persona_id, content, base_hash?}`；GET 回 `{content, content_hash}`，PUT 帶 `base_hash` 且檔案已被改過回 409，檔案還不存在時以空字串的雜湊比對，成功回新的 `content_hash`）與唯讀的 `GET /brain/personas/guardrails`（`{content, template, linked, max_chars, content_hash}`：`content` 是專案目前的內容，未設定或檔案是連結時為空字串；`template` 是建議範本，給有權限的內部帳號一鍵帶入；`linked` 表示檔案是連結；`content_hash` 與工作區文件 API 相同，存檔時當 `base_hash` 帶回，別處改過就回 409）。路徑由角色代號組出；廠商請求（`X-OpenVMan-Vendor`）拒絕符號連結與硬連結，內部請求照一般工作區規則解析，但解析後必須仍是某個角色的 `SOUL.md`／`AGENTS.md`，否則 403。非預設角色要有自己的 `SOUL.md`，只剩 `AGENTS.md` 的孤立資料夾讀寫都回 404；`agents` 在角色有 `SOUL.md` 但還沒有 `AGENTS.md` 時，儲存會建立該角色的 `AGENTS.md`，讀取回 404。保護規則的寫入只走工作區文件 API，需要「改其他設定」（`X-OpenVMan-Project-Writes: edit_settings`）。

### 13. 對話紀錄 (Sessions)

#### 13.1 列表、匯出與刪除

* `GET /brain/sessions` 依 `project_id`、`persona_id`、日期、關鍵字與 `language` 篩選，回傳 `sessions` 與 `session_count`。日期（`date_from`、`date_to`，`YYYY-MM-DD` 或含時分秒，以台北時間判斷）兩端都要在近 6 個月內、不能晚於今天，起迄最長 3 個月（以日曆月計），違反回 400（「查詢區間限制為近 6 個月內」「查詢起迄最長 3 個月」「結束日期不能早於開始日期」）。少給的一端自動補成最長 3 個月：都不給是最近 3 個月；只給起日，迄日為起日加 3 個月與今天較早者；只給迄日，起日為迄日減 3 個月，但不早於 6 個月前（VH-453）。
* `GET /brain/sessions/export` 使用同一組篩選，日期區間限近三個月（未給起始日時從三個月前起算），並可用逗號分隔的 `session_ids` 限定單筆或多筆。回應包含 `exported_at`、`project_id`、`persona_id`、`sessions`（session 摘要連同依時間排序且移除內部 metadata 的訊息）、`total_messages` 與 `total_sessions`。帶 `simple=true` 時每則訊息只留 `role`、`content`、`created_at`。外部呼叫一律經 Backend `GET /api/v1/sessions/export` 代理，需要專案的 sessions 編輯權限。
* `search` 以空白切成多個關鍵字，每個都要出現在該 session 的任一則訊息（不限同一則、不管順序）；比對前兩邊都經 OpenCC `t2s` 轉簡體並轉小寫（SQLite 自訂函式 `search_fold`），所以繁簡與「污／汙」「後台／後臺」這類異體字互通，`%`、`_` 當一般字元。
* `DELETE /brain/sessions/{id}` 刪除單筆；`POST /brain/sessions/batch-delete` 帶 `{"session_ids": [...]}`（1–500 筆）一次刪除多筆，去重並略過空白，回應 `deleted` 與 `missing` 兩個清單，部分不存在不會讓整批失敗。經 Backend 代理時需要 sessions 的編輯權限。
* 資料分兩層：`sessions`／`messages` 是進行中的狀態，給模型當上下文，超過 `MAX_SESSION_TTL_MINUTES` 未更新會清除，訊息數也有上限；`conversations`／`conversation_messages` 是對話紀錄，不會到期，只有 `DELETE` 明確刪除才會消失。列表、匯出、`GET /chat/history`、每日備份都讀對話紀錄。
* 清理不是排程，而是請求建立或讀取該專案的進行中 session 時順便執行；只影響進行中的狀態。沒有訊息的空 session 也會清除。
* 查詢區間限半年、下載限近三個月是操作範圍，不是資料保存期限。

#### 13.2 訊息語言

* 每筆 session 摘要都帶 `language`，取最後一則使用者訊息的語言；列表與匯出都可用 `language=<code>` 篩選。
* 語言存在 `messages.language`（只有使用者訊息有值）：請求帶 `speech_language`（第 14.4 節）時直接採用；否則寫入時先用字元與常用字規則判斷（`memory/language_detect.py`，判斷不出來的短句歸專案主要語言），再於背景透過決策供應鏈校正，結果不同才改寫（`JEV_LANGUAGE_ENABLED`，預設開；短句、日文、韓文不送；供應鏈失敗保留規則結果）。欄位為 NULL 的舊訊息在列表時用規則補算。舊 Jev 專用評估見 `scripts/experiments/lang-detect/`。

#### 13.3 對話備份

`memory/session_backup.py` 每天 `SESSION_BACKUP_HOUR`（預設 3，台北時間）把所有已有 `sessions.db` 的專案匯出到 `SESSION_BACKUP_DIR`（預設 `/data/backups/sessions`）：每次一個 `YYYYMMDD-HHMMSS/` 目錄，內含 `manifest.json` 與 `<project_id>/<language>.jsonl`（只寫有資料的語言），每行一個 session 摘要連同全部訊息（格式同匯出）。先寫 `.<id>.partial` 再改名，只保留最近 `SESSION_BACKUP_KEEP`（預設 30）份；同時只允許一個備份在跑。`SESSION_BACKUP_ENABLED=false` 關閉排程。

- `GET /brain/backups/sessions` → `{"backups": [manifest...], "running": bool}`（新到舊）。
- `POST /brain/backups/sessions` 立即備份；帶 `{"dry_run": true}` 只回各專案分語言的數量不寫檔；已有備份在跑回 409。
- 預覽與正式備份以單一 SQLite SELECT 讀取每個專案的摘要及訊息快照，不執行 TTL 清理；仍存在資料庫中的過期對話也會匯出。備份讀取不得修改或刪除來源資料。
- 兩者只收 internal token。對外只有 Backend `GET/POST /api/v1/backups/sessions`，限 ROOT；`backups` 列在 Backend 代理的 `_BACKEND_OWNED_PREFIXES`，catch-all 一律 404。後台「對話紀錄」頁只對 ROOT 顯示備份區塊（預覽、立即備份、最近 5 份）。

備份與正式資料在同一個資料卷，防得了誤刪與程式寫壞，防不了整顆磁碟損壞；要異地保存需另外同步主機的 `brain/data/backups/`。

### 14. 語言分流與回答長度 (Language Routes)

**專案回答功能**（2026-11-19）

- 兩個布林欄位 `memory_enabled`、`graph_enabled` 與語言分流共用工作區的 `.kb_settings.json`。欄位缺少視為 `true`（升版前的專案、備份還原與回滾都沿用原行為，沒有啟動遷移）；新建立的專案兩項寫為 `false`，全新安裝自動建立的預設專案也寫為 `false`。設定檔損壞或值非布林視為關閉，在損壞的設定檔上寫入其他欄位時兩項明寫為 `false`。語言分流的寫入只更新它自己的欄位，不補寫開關。
- 第四個布林欄位 `links_only_when_specific` 決定附件的連結是否只在問到特定項目時附上（見 9.2 的 `core/reference_media.py`）。只有明確寫 `true` 才開。
- 第三個布林欄位 `no_answer_judge_enabled` 決定有引用時要不要再問決策鏈「回覆是不是在說查不到」（見「回答來源」的 `no_answer`）。只有明確寫 `false` 才關；欄位缺少、檔案損壞或值非布林都照舊判斷，新專案也是開啟。關閉後每輪少等約 0.2 秒，`no_answer` 只看有沒有知識庫引用。
- `GET /brain/knowledge/settings` 回傳三個開關，`PUT /brain/knowledge/settings` 只更新語言與回答秒數。獨立的 `PATCH /brain/knowledge/features` 接受一個以上的布林開關，回傳合併後的設定。Brain 複核 Backend 的 `edit_settings` 能力標頭。更新共用檔案鎖與原子取代，各 worker 依檔案簽章重新讀取。
- 記憶關閉時，HTTP prompt 略過 `MEMORY.md` 與 auto recall，連帶略過相關 Jev 過濾與 LLM 摘要。HTTP 與 Live 的決策批次不問 `needs_memory`，也不提供或執行對話記憶工具。Live 在 Gemini 連線 setup 省略記憶上下文及工具宣告，執行工具時再檢查目前設定。變更設定會在空閒後收到下一次輸入時重新建立 Gemini 連線，沿用 SQLite session。對話仍寫入 `sessions.db`。每日 Markdown 日誌、`memory_governance` 摘要與索引停止寫入，保留已累積資料。Dreaming 的 Light Phase 仍以既有日誌為資料來源。
- 圖譜關閉時，知識檢索不擴展圖譜鄰居，`related` 回傳空陣列，citations 僅含直接檢索結果。對話工具清單排除三個內建圖譜工具與共用 `graphify:run`。圖譜查看與重建端點照常運作。

#### 14.1 分流設定與知識庫排序

* 分流由管理者在後台知識庫標題列的「分流」按鈕勾選，不看有哪些文件（例如醫院的文件可能只有中文，但仍要開台語分流）。設定存在 workspace 的 `.kb_settings.json`（`language_routes`），由 `GET/PUT /brain/knowledge/settings` 讀寫。可選 `zh`、`en`、`es`、`nan`（台語）、`ja`、`ko`，至少一條、不一定是中文，預設只有 `zh`；清單順序即優先序，排第一的是主要語言。
* **只有一條分流**：不做語言排序，所有文件一起查。
* **多條分流**：所有文件都查得到，語言只決定誰先進 `top_k`——使用者語言的文件優先，不夠再用主要語言補，最後才是其他語言（例如只勾英、西時，中文提問先拿中文文件、再英文、再西語）。使用者語言有勾時會逐次擴大候選窗找同語言的原文，直到同語言結果達 `top_k`、查完候選，或確定再擴大也不會改變結果（字面命中已全部拿到、向量窗尾已超過相關度門檻，且被截掉或還沒進向量窗口的段落都過不了門檻）；沒勾就只在第一輪候選窗內排序。去重時留排前面的，所以同一段內容的其他語言版本會讓給同語言的原文。擴展詞向量在單次搜尋內重用。
* 文字 `search_knowledge` 與 Live 的知識檢索都經 `search_records(language=...)`，以使用者原話判斷語言（規則，不等 Jev；模型改寫成其他語言的查詢不影響），「ok」這類看不出語言的短句以主要語言查。Graph RAG 帶出的相關段落只留與命中段落同語言的。
* **多語版本**：跨語言提問靠同一份內容的多語版本（例如產品型錄的中英西三版，翻譯版在後台手動標語言），不在查詢時翻譯；使用者用哪種語言問就用那個版本的原文回答。沒有其他語言文件的專案拿到的都是中文文件，不需要開關。

#### 14.2 語言判斷

* **使用者訊息**（`memory/language_detect.detect_language`）：有中文字就是中文；日文、韓文靠假名、諺文判斷（實測見 `scripts/experiments/ja-ko/`）；一兩個拉丁字的短句（ok、型號）與判斷不出來的歸主要語言；但有 ¿¡ñ 的再短也是西語（「¿Quién eres?」），除非英文功能字比西語多（英文句子提到 Español、El Niño）；用到只有一種語言會用的招呼或客套話（hi、hello、thanks／hola、gracias、buenos días）的照該語言。
* **文件語言**存在 `.doc_meta.json` 的 `language`／`language_source`：`auto` 由文件開頭 2 萬字以規則判斷，第一次被列表或查詢用到時判斷並存下，內容儲存後清掉重判；`manual` 是後台指定，永不覆蓋。`PATCH /brain/knowledge/document/meta` 帶 `language=zh|en|es|nan|ja|ko` 指定、`auto` 取消指定；文件列表回傳 `language` 與 `language_source`。
* 文件自動判斷也認台語：有台羅聲調符號，或台語特有漢字與詞的密度達 3%（先排除「給予」「欲望」等華語詞）。後台可手動標「台語」。實驗見 `scripts/experiments/taigi/`。

#### 14.3 回答語言與長度

* **文字對話**：每一輪在 system prompt 最後明講「這一輪的回答語言」（`core/prompt_templates.reply_language_line`）。有效 per-turn decision 的明確回覆語言優先，其餘照規則判斷；台語語音 retrieval 保留 `nan`，回覆文字使用指定的文字語言或繁體中文。decision 棄權時沿用規則判斷、ASR 與 project fallback。知識庫與人設裡的中文固定說法翻成回答語言。
* **回答長度**（`reply_length_line`，接在回答語言之後）：以念多久為準，秒數是專案的 `reply_seconds`（後台知識庫設定，預設 20、上限 120、0＝不限制且不加這行），中日韓每秒 4 字、其他語言每秒 1.5 個單字（20 秒＝80 字／30 個單字），寫成硬上限「每次回覆嚴格不超過 N 字，超過即違規」，一次問好幾件事時每件只講重點；不給「要詳細規格可以更長」的例外，也不截斷輸出。`GET /brain/knowledge/settings` 回應附 `speech_rates`。
* **Gemini Live**：session setup instruction 維持連線共用；`send_text_turn()` 收到 finalized text（含 Backend 完成的 ASR 文字）會帶 server-owned JSON envelope，包含固定 policy code、必要 read 名稱與原始 user text。模型只把 envelope 的 policy 當當輪 guidance，`user_text` 保持不可信輸入。Gemini 直接接收 raw PCM 時，內部 ASR finalized transcript 更新當輪 policy/retrieval context，raw PCM partial 不單獨觸發 batch；此時 Gemini 生成已啟動，當輪音訊回覆維持 session baseline 語言與語氣。每輪 revision 更新會取消舊決策、清掉上一輪的 policy，並防止舊預取套用；決策 task 被新回合取消時當作沒有決策，不會中斷 listener 或 relay 連線。Live 仍使用既有語音回答長度行為。

#### 14.4 台語

* **Live 音訊**：分流含 `nan` 時，Live 每句使用者語音暫存最後 20 秒；轉錄是中文字的句子才在背景送 `LIVE_AUDIO_LANGUAGE_ID_MODEL`（預設 gemini-3.5-flash-lite，逾時 30 秒）聽是不是台語，判成 `nan` 才覆寫訊息語言；英西看轉錄文字即可。Live 的 `search_knowledge` 最多等這個結果 3 秒，台語就讓台語文件優先（沒有就用主要語言與其他語言的文件補）。Live 每個文字新回合會清除前一句的語音語言判定。
* **Brain 端點** `POST /brain/internal/audio-language`：Backend 把音訊轉成 WAV 送來，Brain 以同一個模型判斷是否為台語（重複使用同一個 Gemini client，啟動時預熱）。
* **Gemini Decisions 前置判斷**（`AUDIO_LANGUAGE_DECISION_ENABLED`，預設關閉）：這個端點與 Live 的台語判斷同時送出 Gemini Decisions 與上述模型。Decisions 一次問五題是非題「是不是華語／英語／西語／日語／韓語」，不直接問台語（它對台語的概念模糊，華語也常給 0.4～0.6）。華語 ≥ 0.8 或英西 ≥ 0.75 回該語言；華語 ≤ 0.65 且五題外語都 < 0.5 回 `nan`；其他情況（日韓分數偏高常是真人台語被聽成韓語）、失敗或逾時就等原本模型的答案。回傳格式不變，呼叫端不需要知道用了哪一個。
* **請求帶入語言**：Backend 的 ASR 判成台語時，前台隨訊息送 `speech_language`（文字模式放 `metadata.speech_language`、Live 放 `user_speak.speech_language`），Brain 以它存訊息語言，並讓 `search_knowledge` 查台語文件。回答文字仍是華語。文字模式另可帶 `preferred_language: "nan"`（使用者選了台語），中文字句子同樣以台語文件優先（見第 18 節）。
* **Backend 端行為**（細節見 `01_BACKEND_SPEC.md`）：
  - 前台先 `GET /api/v1/language-routes?project_id=` 取後台開的分流，設定視窗的「麥克風要聽哪些語言」可在這範圍內臨時關掉／勾回（存在瀏覽器、依專案分開，至少留一條）；語音請求帶 `project_id`、`language_routes`，Backend 取與後台設定的交集（嵌入金鑰一律用金鑰綁定的專案，前台不能開出後台沒有的語言）。Backend 讀專案分流快取 30 秒；Brain 暫時查不到時沿用上次查到的設定，從沒查到過才當沒有分流。
  - 交集含台語時，前台語音走批次 `POST /api/v1/asr/transcribe`，ASR 一律改用 Breeze（台語直接翻成華語、華語也準），同時呼叫 Brain `POST /brain/internal/audio-language`；判斷最多等 `ASR_LANGUAGE_CHECK_TIMEOUT_SECONDS`（預設 2.5 秒），逾時當不是台語。上傳的已是 16 kHz 單聲道 PCM16 WAV 時不再跑 ffmpeg。回應多 `language`（台語時為 `nan`）與 `language_check: {"result", "ms"}`（`result` 為語言代碼、`timeout` 或 `failed`，用來分辨「判成華語」與「沒判出來」）。整句重複的轉錄會收成一次再回；含 U+FFFD 的轉錄整句清空並標 `suspect`（見 `01_BACKEND_SPEC.md`）。瀏覽器內建辨識在台語分流時停用。實際生效的分流只有 `nan` 時語言已定，不呼叫判斷，直接回 `language: "nan"`、`language_check: null`，引擎一樣用台語引擎。
  - TTS（`POST /api/v1/tts/stream` 帶 `project_id`、`language_routes`、`speech_language`／`language`）：語言取 ASR 判斷的 `speech_language`，沒有時用使用者選的 `language`。交集含台語、語言是 `nan`、原本又不是 CosyVoice／VoxCPM 時，改用 CosyVoice 部署預設聲音（CosyVoice 停用時改 VoxCPM），並跳過帳號的聲音授權判斷；CosyVoice 會把漢字轉成台文，VoxCPM 照字唸會唸成華語。語言是 `zh`、`en` 且呼叫端沒指定 provider 與 voice 時改用 IndexTTS（VH-384）。回應帶 `X-TTS-Provider` 標出實際引擎。

#### 14.5 ASR 詞表

* 語音辨識的專有名詞靠專案 workspace 的 `ASR_PROMPT.md`（選填）：詞表與「常見誤聽：A→B」對照，`#` 開頭是說明。
* 每輪對話 prompt 放入最多 800 字（`core/asr_glossary.py`，在回答語言那行前面），提醒模型訊息可能是語音辨識結果，由模型在理解問題與寫查詢時對回誤聽，不多一次模型呼叫。內容經 HTML 跳脫後放在 `<glossary>` 內，明確標示為參考資料而非指令；檔案缺失或讀取失敗時忽略。
* `GET /brain/internal/asr-glossary` 只回正確詞（不含對照行）給 Backend 的辨識引擎：`terms` 是整串前文（最多 2000 字），給 Breeze、R2T2 與 OpenAI 辨識當前文；`vocabulary` 是以頓號、逗號、分號或換行切開的逐詞清單（去重，最多 100 個），給 Gemini 串流當 `customVocabulary`。
* **ASR 定稿判斷**：`POST /brain/internal/asr-judge` 在串流辨識的定稿與最後暫定字幕不同時，由決策供應鏈判斷送哪一句；暫定字幕需明顯較佳才換，供應鏈關閉、逾時或失敗都照定稿（`ASR_FINAL_JUDGE_ENABLED`、`ASR_FINAL_JUDGE_TIMEOUT_SECONDS`）。

### 15. 用量帳本 (Token Usage Ledger)

Brain 將每次 LLM 與決策供應商呼叫的 token 數、provider、model、延遲及 request scope 寫入 `/data/usage.db`。每個 fallback hop 都有自己的 provider、用途和狀態記錄，不保存判斷原文或 API key。

帳號 API key 請求由 Backend 注入 `principal_type=api_key`、`principal_id=<key_id>`，`user_id` 仍為所屬正式帳號。Brain 不驗證或接收完整 key；帳本及篩選保留 key ID，讓同帳號不同整合的用量可分開統計。

| `unit_type` | 來源 | `units` 的意義 |
|---|---|---|
| `tokens`（預設） | LLM 呼叫 | 0；數字在 `input_tokens`／`output_tokens`／`total_tokens` |
| `chars` | Backend 的 TTS | 送去合成的字元數 |
| `seconds` | Gemini Live、Backend 的 ASR | 音訊秒數 |

* `POST /brain/chat` 回應包含該次 request scope 的 `usage` 彙總。
* 內部查詢介面為 `GET /brain/usage/summary`、`GET /brain/usage/timeseries` 與 `GET /brain/usage/events`；其他服務以 `POST /brain/usage/events` 寫入非 LLM 用量（必填 `provider`、`unit_type`、`units`，排入寫入佇列即回 201）。皆須驗證 `X-Internal-Token`。不同 `unit_type` 要分開加總。
* 對外查詢由 Backend `/api/v1/usage/*` 套用帳號範圍：正式管理員可指定 `user_id`，其餘帳號一律由 Backend 覆寫成自己的帳號 ID。
* 時間戳以 UTC 儲存，`since` 包含起點、`until` 不包含終點。Admin 將台北日期轉成 UTC 邊界；timeseries 以 `report_timezone=UTC|Asia/Taipei`（預設 UTC）決定 `hour`／`day`／`month` 的分桶日期，回傳同名欄位，非法值回傳 400。台北報表的篩選、趨勢分桶與事件顯示必須使用相同時區，詳見 Backend 規格第 17 節。
* 串流呼叫預設送出 `stream_options.include_usage=true`；若相容 provider 不支援，可用 `LLM_STREAM_INCLUDE_USAGE=false` 關閉。provider 沒有回傳 usage 時仍保留零值事件與 `usage_missing` 標記，且 ledger 寫入失敗不得中斷使用者請求。
* 寫入不得阻塞回覆路徑：`record_usage_event` 只排入本 process 的佇列並立即返回，由每個 process 一條背景執行緒、一條常駐 SQLite 連線批次寫入（每 0.5 秒或滿 100 筆一個交易）。寫鎖被其他 worker 占用時保留整批退避重試；佇列上限 10,000 筆，超過才丟棄新事件（`POST /brain/usage/events` 回 500）。token 數超出 SQLite 64 位元整數、`units` 或 `latency_ms` 不是有限數字（NaN、Infinity）的事件在入列前就拒絕（`record_usage_event` 回 None、`POST /brain/usage/events` 回 400）；整批寫入因鎖以外的原因失敗時改逐筆重寫，只丟寫不進去的那幾筆，`flush_usage_events()` 只在呼叫前排隊的事件全部寫進去時才回 True。佇列保存事件的副本，呼叫端改動拿回的 dict 不影響帳本。lifespan 結束時呼叫 `shutdown_usage_writer()`：叫醒退避中的寫入執行緒，等寫鎖、最後一次重試與執行緒結束共用同一個 5 秒期限，寫不完記 error（uvicorn 收到 SIGTERM 會直接結束 process、不跑 `atexit`，`atexit` 只是其他結束方式的補強）；同一 process 的查詢先寫完再讀，讀取用各自的短連線。寫入連線定期做 PASSIVE checkpoint 並設 `journal_size_limit`，避免 `usage.db-wal` 持續成長。多 process 只支援各自啟動（spawn）的 worker：帳本初始化進行中 `fork` 出來的子 process 可能永遠等在繼承來的路徑鎖上。
* `GET /brain/usage/events` 依 `created_at` 由新到舊排序（同時間再依 `id`）；各 worker 批次提交，`id` 是寫入順序而不是發生順序。

### 16. 安全防護 (Guardrails)

**16.1 內部驗證**
* 除了 `GET /brain/health` 與 `GET /brain/health/ready`，所有路由都要求 `X-Internal-Token`（值為 `GATEWAY_INTERNAL_TOKEN`）。Backend 先做帳號與專案授權，再以 `X-OpenVMan-User-ID`、`X-OpenVMan-Role`、`X-OpenVMan-Project-ID`、`X-Principal-Type`、`X-Principal-Id` 傳入身分。

**16.2 輸入過濾 (Input Sanitization)**（`safety/guardrails.py`）
* 長度限制：單輪 `message` 最多 `MAX_INPUT_LENGTH`（預設 500）字，超過直接回 400，不截斷。
* Prompt injection：`ENABLE_CONTENT_FILTER` 與 `BLOCK_PROMPT_INJECTION` 皆開啟時，對對話與新增記憶以規則比對覆寫系統指令、要求揭露隱藏 prompt、繞過安全限制與越獄角色等模式，命中即回 400。
* Channel 必須在 `ALLOWED_CHANNELS`（預設 `web,api,kiosk,admin,system`）；`persona_id`、`session_id` 須符合識別字格式。
* 限流：同一 action、專案、呼叫者與 channel 每分鐘最多 `REQUEST_RATE_LIMIT_PER_MINUTE`（預設 1200）次，超過回 429、`LLM_OVERLOAD` 與 `Retry-After`。呼叫者是 Backend 驗證後傳來的 `X-Principal-Type`／`X-Principal-Id`（每把 API key、Embed key、每個登入帳號各自計），沒有時才用 client IP；Brain 只收 Backend 的請求，只看 IP 等於整個專案共用。
* 工具與檢索結果一律視為不可信資料（`trust_boundary: untrusted_reference_data`）。

**16.3 個資偵測**
* `PRIVACY_FILTER_ENABLED`（預設關）設為 true 時，使用者每句話在背景問決策服務有沒有個資（`privacy/detector.py`）：先問一題「有沒有任何個資」（約 0.11 秒），有才再問是哪幾類（姓名、電話、身分證／病歷／卡號等識別號碼、住址、Email、出生日期、密碼或驗證碼，每類一題 noul，機率 ≥ 0.5 算有；總判斷說有、細項都沒過時記 `unclassified`）。走跟當輪決策一樣的決策鏈（後台「模型供應商」的決策順序依序備援）。只偵測、不修改送出的內容，也不掃工具結果與模型回覆；結果寫入稽核事件，並存到該則使用者訊息的 `privacy_warning` 中繼資料，回應以 `pii_pending` 表示掃描尚未完成。同時在掃的超過 `PRIVACY_MAX_INFLIGHT`（預設 2）就跳過該句，逾時 `PRIVACY_CLEF_TIMEOUT_SECONDS`（預設 3 秒）或失敗都當作沒掃，不影響對話；決策斷路器把這個用途記為 `privacy`。命中 `PRIVACY_FILTER_BLOCK_CATEGORIES`（預設 `secret`）時記 warning。

**16.4 對話限制**
* 單 Session 最大對話輪次：`MAX_SESSION_ROUNDS`（預設 100），達上限回 400。
* Session 存活時間：`MAX_SESSION_TTL_MINUTES`（預設 43200，即 30 天）未更新的 session 不再接受新訊息並會被清理。

### 17. 環境變數 (Configuration)

Brain 由 compose 讀取根目錄 `.env`，完整清單與預設值見 `brain/api/config.py` 與根目錄 `.env.example`。

```env
# === 環境 ===
ENV=dev                          # dev | prod
GATEWAY_INTERNAL_TOKEN=***

# === LLM ===
LLM_PROVIDER=gemini
LLM_MODEL=gemini-3.5-flash-lite
LLM_FALLBACK_MODEL=
LLM_FALLBACK_CHAIN=gemini:gemini-3.5-flash-lite,openai:gpt-4.1-mini,groq:openai/gpt-oss-120b
LLM_MAX_FALLBACK_HOPS=4
LLM_API_KEYS=                    # 主 provider 的金鑰池（逗號分隔）
LLM_REQUEST_TIMEOUT_SECONDS=20   # 單站整段上限；回合外的非串流呼叫照這個等
LLM_CONNECT_TIMEOUT_SECONDS=3
LLM_FIRST_TOKEN_TIMEOUT_SECONDS=7
LLM_NONSTREAM_TIMEOUT_SECONDS=10
LLM_FIRST_TOKEN_BUDGET_SECONDS=15
LLM_DISABLE_MODEL_DISCOVERY=false
LLM_STREAM_INCLUDE_USAGE=true
GEMINI_API_KEY=***
OPENAI_API_KEY=
GROQ_API_KEY=***

# === Embedding ===
EMBEDDING_SERVICE_URL=           # 外部 gateway 才填；空白為 http://embedding:8009
EMBEDDING_SERVICE_TOKEN=         # 空白沿用 GATEWAY_INTERNAL_TOKEN
EMBEDDING_ACTIVE_VERSION=gemma
EMBEDDING_THRESHOLDS=            # JSON，依版本覆寫向量門檻
EMBEDDING_QUERY_TIMEOUT_SECONDS=2
EMBEDDING_QUERY_MAX_RETRIES=1
CHUNK_CHAR_LIMIT=500
CHUNK_OVERLAP_RATIO=0.15

# === 檢索與 Agent ===
RAG_KNOWLEDGE_TOP_K=5
RAG_MEMORY_TOP_K=3
RAG_RRF_K=60
KNOWLEDGE_SEARCH_MERGE_LIMIT=5
AGENT_LOOP_MAX_ROUNDS=6
CHAT_FORCE_KNOWLEDGE_SEARCH=true
CHAT_PREFETCH_KNOWLEDGE_SEARCH=true
CHAT_ANSWER_PASS_EXCLUDES_KNOWLEDGE_SEARCH=true
CHAT_MAX_FOLLOWUP_TOOL_ROUNDS=1
FORCED_TOOL_MODEL_OVERRIDE=
FORCED_TOOL_MAX_TOKENS=400
TOOL_CALL_TIMEOUT_SECONDS=30
TOOL_DOCUMENT_CHAR_LIMIT=4000
CHAT_TURN_BUDGET_SECONDS=30
KNOWLEDGE_SEARCH_TIMEOUT_SECONDS=6
KNOWLEDGE_GRAPH_TIMEOUT_SECONDS=1

# === 記憶 ===
SHORT_TERM_MEMORY_ROUNDS=20      # 短期記憶保留輪次
MAX_SESSION_ROUNDS=100           # 單 Session 最大輪次
MAX_SESSION_TTL_MINUTES=43200    # 進行中 session 的存活時間（30 天），對話紀錄不受影響
MEMORY_MAINTENANCE_INTERVAL_SECONDS=300
AUTO_RECALL_ENABLED=true
DREAMING_ENABLED=false
DREAMING_CRON=0 3 * * *
DREAMING_TIMEZONE=Asia/Taipei
SESSION_BACKUP_ENABLED=true
SESSION_BACKUP_HOUR=3
SESSION_BACKUP_KEEP=30

# === 決策供應鏈（部署預設；後台可設定排序並覆寫金鑰） ===
# Clef 主端點由 CLEF_URL 指定（完整網址，路徑為 /v1/decision 或 /v1/systemone），沒設就跳過這一站；
# 備援端點固定在程式設定。兩端共用選填的 Clef API key。
# CLEF_URL=
# CLEF_API_KEY=
TYPESAFE_API_KEY=
JEV_BASE_URL=https://api.typesafe.ai
OPENAI_API_KEY=
JEV_MEMORY_GATE_ENABLED=true
JEV_LANGUAGE_ENABLED=true
AUTO_RECALL_USE_JEV_FILTER=true
ASR_FINAL_JUDGE_ENABLED=true

# === 安全 ===
MAX_INPUT_LENGTH=500             # 單輪輸入最大字數
ENABLE_CONTENT_FILTER=true
BLOCK_PROMPT_INJECTION=true
REQUEST_RATE_LIMIT_PER_MINUTE=1200
ALLOWED_CHANNELS=web,api,kiosk,admin,system
PRIVACY_FILTER_ENABLED=false

# === Live ===
LIVE_GEMINI_MODEL=gemini-3.8-live
LIVE_GEMINI_TOOLS_ENABLED=true
LIVE_GEMINI_TRANSCRIPTION_LANGUAGES=zh-TW
LIVE_AUDIO_LANGUAGE_ID_MODEL=gemini-3.5-flash-lite
```

網路工具（`URL2MD_*`、`WEB_SEARCH_*`、`REDIS_URL`）與 Wiki（`WIKI_*`）的設定見 `brain/README.md`「設定」。未設定外部 `EMBEDDING_SERVICE_URL` 時，`COMPOSE_PROFILES` 必須包含 `embedding`。

### 18. 與 Backend 層的介面約定 (Interface with Backend Layer)

所有 HTTP 路徑前綴 `/brain`，Backend 對外以 `/api/v1/*` 代理；完整端點清單見 `brain/README.md`「HTTP 介面」與 Brain 的 OpenAPI（`/brain/docs`，需內部存取）。`POST /brain/chat` 一次回傳完整結果；`POST /brain/chat/stream` 以 SSE 逐句送出同一份回答；即時語音走 Live WebSocket。對外憑證的網路搜尋權限由 Backend 驗證，並在 HTTP 及 Live 握手送入可信 `X-OpenVMan-Web-Search` 標頭。

**對話（`POST /brain/chat`）**：
```
POST /brain/chat
X-Internal-Token: <GATEWAY_INTERNAL_TOKEN>
Content-Type: application/json

{
  "message": "請問我的訂單狀態",
  "project_id": "default",
  "persona_id": "customer_service",
  "session_id": "可省略，省略時建立新 session",
  "metadata": {"speech_language": "zh"},
  "preferred_language": "nan",
  "mode": "standard",
  "turn_id": null,
  "turn_revision": null
}
```

`preferred_language`（選填，`zh|en|es|nan|ja|ko`，其他值 422）是使用者在整合方介面選的語言，只是參考、不鎖定回答語言：使用者這句話看得出語言或明講要哪種語言時照使用者；看不出語言的短句與型號用它取代專案主要語言來決定回答語言、訊息語言標籤與檢索語言，並以 `user_preferred_language` 放進每輪決策 evidence。值為 `nan` 時，中文字的句子與看不出語言的短句跟 `speech_language=nan` 一樣讓 `search_knowledge` 以台語文件優先、回答用繁體中文；看得出是其他語言的句子照那個語言。只作用在當次請求，不存進 session。Live 不支援。

`language`（選填，`zh|en|es|ja|ko`，不收 `nan`，其他值 422）是鎖定：整輪回覆語言與檢索語言固定為它，不看使用者這句話的語言與決策的 `requested_response_language`，決策關閉或失敗時也一樣，prompt 明寫「一律用該語言回答，即使使用者用其他語言」，evidence 記 `locked_language`。`search_knowledge` 只回語言等於 `language` 的段落（嚴格過濾，不是排序優先），查不到就回空。與 `preferred_language` 同時帶時以 `language` 為準；只帶 `preferred_language` 時行為不變。人設的各語言開場白與聲音見 `brain/README.md`「人設的開場白與各語言聲音」。Live 與 WebSocket 還不支援。

處理順序：解析 slash command → 建立 envelope 與 guardrails（第 6 節）→ 載入 session 與歷史、組 prompt（第 7 節）→ agent loop（第 9 節）→ 寫入對話、每日日誌，背景執行記憶治理與 PII 掃描。

回應欄位：`status`、`trace_id`、`session_id`、`request_context`、`reply`、`history`（含本輪 user／assistant）、`citations`、`pii_pending`、`answer_source`、`knowledge_searched`、`no_answer`、`tool_steps`、`response_time_s`、`usage`；附圖由決策鏈從這輪前 5 筆附圖檢索結果中挑選（見 9.1「回答附圖」），選中時附 `image_id`／`url`；決策關閉、逾時或失敗時沿用第一筆 citation 的圖片或網址。生成失敗時：驗證不通過回 400，LLM 失敗或空回覆回 502（`LLM_OVERLOAD`，`retry_after_ms`）。

**回答來源**：三個欄位只看本輪 `tool_steps` 中 `search_knowledge`（含伺服器預查）的引用，網路與記憶的引用不算：
* `answer_source`：`qa` = 至少一筆引用文件的 `.doc_meta.json` `source_type` 是 `qa`（QA CSV 匯入、QA 筆記）；`knowledge` = 有知識庫引用但都不是 QA；`none` = 沒有知識庫引用。
* `knowledge_searched`：本輪有沒有呼叫 `search_knowledge`，不論結果或錯誤。
* `no_answer`：`knowledge_searched` 且沒有知識庫引用。整合方可據此把回答換成固定拒答句；知識庫沒命中但網路搜尋有結果時也是 true。有引用時再以決策鏈判斷回覆是否在說查不到（purpose `no_answer`，逾時 `NO_ANSWER_JUDGE_TIMEOUT_SECONDS`，`NO_ANSWER_JUDGE_ENABLED` 可關全部，專案設定 `no_answer_judge_enabled` 可關單一專案），判斷是則 `no_answer` 為 true；判斷失敗只看引用。
`POST /brain/chat/accept` 由暫存的同一份 `tool_steps` 重算，與暫存回應相同。

**可合併回合（`turn_id`）**：前台在等待回答時可把補充句合併重送：請求帶相同 `session_id`、`turn_id`（1–128 字）與遞增的 `turn_revision`。這類回答先暫存在 `sessions.db`，回應帶 `requires_accept: true`，尚未寫入對話、日誌或記憶；前台收到後呼叫 `POST /brain/chat/accept` 確認。版本已被取代、回合不存在或主體不符時回 `409 TURN_SUPERSEDED`。確認具冪等性，版本比對與寫入在同一個 SQLite 交易內完成。視覺事件（`metadata.ephemeral_user_message`）不支援這個流程。

**逐句串流（`POST /brain/chat/stream`）**：請求 body 與 `/brain/chat` 相同，回應 `text/event-stream`，事件格式 `event: <名稱>\ndata: <JSON>\n\n`：
* `sentence`：`{"index": n, "text": "..."}`，最終回答每完成一句就送出，`index` 從 0 起算。
* `done`：與 `/brain/chat` 回應相同的 JSON，之後結束。
* `error`：`{"status": <HTTP 狀態碼>, "detail": ...}`，值與 `/brain/chat` 遇到同一個錯誤時的狀態碼與 `detail` 相同，之後結束。請求 body 驗證失敗（422）在串流開始前就以一般 HTTP 回應。

句尾規則：中日文 `。！？；…`；英文 `. ! ?` 後接空白或文字結束（半形 `?!` 直接接中日文也算）；換行。收尾的引號、括號、`**` 併入前一句；小數（`3.5`）、型號（`HIPPO-50`）、網址不切；`Mr.`、`e.g.`、清單編號 `1.` 不算句尾；最後一段在結束前補送。句子保留原文空白，全部依序接起來等於 `done.reply`（`/brain/chat` 對回答只做 `strip()`）。只送最終回答的文字：工具輪不送；看起來是把工具呼叫寫成文字的回合先扣住；provider 在同一回合先寫文字再叫工具，或串流到一半換 fallback 站時，已送出的句子不在 `reply` 裡，最終回答仍完整送出。句子在挑附圖、寫入與 `no_answer` 判斷之前送完；寫入、個資掃描、用量、`turn_id` 暫存、`answer_source`／`no_answer` 與斷線取消都與 `/brain/chat` 相同。實作見 `core/reply_stream.py` 與 `brain/README.md`「逐句串流」。

**用戶端斷線**：生成期間監看 HTTP 連線（最外層 `ClientDisconnectMiddleware` 記下 `http.disconnect`；`request.is_disconnected()` 在 `BaseHTTPMiddleware` 後面看不到斷線）。斷線時設定該請求的取消旗標，生成在下一個安全點停止：每次 LLM 呼叫與每個 fallback 站之前、串流 chunk 之間（關掉 provider 串流）、每輪工具之前；每輪決策的 `decide()` 收到同一個 `cancel_event`，進行中的請求立刻放棄。已送出的 LLM 請求不會被中止，只是不開下一步。取消的回合不呼叫 `finalize_generation`／`stage_turn`：不寫對話、日誌、記憶，可合併回合也不暫存（之後的 accept 回 409）。回 499，記 `chat_cancelled`（`trace_id`、`stage`、`tool_steps`、`llm_calls`、`elapsed_s`），不計入生成失敗。

**其他介面**：
* `POST /internal/enrich`（不帶 `/brain` 前綴）：把 Gateway 產生的外部內容（視覺、檔案描述等）以 system 訊息寫入 session。
* `POST /internal/decision`：Backend 以 `X-Internal-Token` 呼叫共用決策供應鏈；request 帶 `state`、`questions`、`purpose` 與 `timeout_seconds`（0–10 秒），最多 32 題；response 回 `answers`、實際 provider、hop 與 model。失敗回 503，呼叫端執行該功能的既有安全退路。
* Gemini Live：Backend 透過內部 WebSocket `/brain/internal/live/{relay_session_id}` 轉接（第 19 節）。
* 健康檢查：`GET /brain/health`（liveness）、`GET /brain/health/ready`（readiness，compose healthcheck 使用）、`GET /brain/health/detailed`、`GET /brain/metrics`、`GET /brain/metrics/prometheus`。

### 19. 程式入口與 Live 模組邊界 (Entry Points & Module Boundaries)

* `brain/api/main.py` 只組裝 FastAPI app、路由與 middleware；啟動、預熱與排程器生命週期在 `startup.py`，HTTP tracing／metrics／logging 在 `safety/server_http.py`。HTTP 路由依資源拆在 `routes/`（`chat`、`knowledge`、`knowledge_qa`、`sessions`、`memory`、`personas`、`projects`、`tools`、`search`、`usage`、`backups`、`workspace`、`protocol`、`health`），內部端點與 Live WebSocket 在 `internal_routes.py`。
* **啟動流程**（`startup.lifespan`）：建立 default 專案 workspace 並執行一次性的舊目錄遷移（`scripts/migrate_to_projects.py`）→ 背景預熱（先預熱台語判斷的 Gemini client，Backend 暫時連不上時每 2 秒重試、最多約 10 秒，再對每個有資料的專案建立資料表，並對 `knowledge` 跑一次實際檢索，開啟記憶的專案也預熱 `memories`；預熱失敗只記 warning，不擋 readiness；載入 LLM 套件、取模型設定、建工具表與各專案的 LLM client、解析型錄這幾個選用步驟合計最多等 30 秒，超過就略過，readiness 不再被它們無限期延後；模型設定與對話路徑若因 Backend 還沒起來而失敗，readiness 放行後每 2 秒重試，最多約 2 分鐘，只重試連不到 Backend 或回 5xx 的項目）→ `DREAMING_ENABLED` 時啟動 dreaming 排程，並啟動每日對話備份排程。
* **Gemini Live**：`live/gemini_live.py` 的 `GeminiLiveSession` 負責連線、收訊、重連與保活，並把事件分派給三個各自持有狀態的元件：`gemini_turns.py` 的 `GeminiLiveTurns` 持有回合版本、決策與預取結果，負責每輪決策、預取（查什麼由 `core/turn_reads.py` 決定）與工具呼叫；`gemini_audio.py` 的 `GeminiLiveAudio` 持有語句暫存、台語判定與音訊秒數，負責輸出音訊與用量；`gemini_transcripts.py` 的 `GeminiLiveTranscripts` 持有串流中的回覆，負責轉錄與回覆的持久化。三者共用的身分、設定與事件送出由 `gemini_context.py` 的 `LiveSessionContext` 在建構時傳入；`gemini_transport.py` 負責 WebSocket，`gemini_payloads.py` 負責 setup、轉錄與 PCM／WAV 編碼，`gemini_tool_execution.py` 在專案與人設範圍內執行工具。Live 的系統指令由 IDENTITY、SOUL、保護規則（專案有設定時才帶）、近期對話、記憶、工具使用規則與預設語言（第 14.3 節）組成。人設與近期對話沿用 relay 初始化時的快照，保護規則則獨立讀取（其他核心文件讀不到不影響它），每次組 setup（含重連）都重新讀；Live 不載入 `AGENTS.md`；宣告的工具為 `search_knowledge`、`search_memory`、`save_memory`、`get_chat_history`、`search_web`、`read_web_page`、`publish_wiki`（依開關篩選），`save_memory` 同樣只在使用者明確要求時執行。上下行音訊以秒數記入用量帳本。模型與轉錄語言由 `LIVE_GEMINI_*` 設定。
* 根目錄 `tests/test_entry_boundaries.py` 禁止 inline 業務處理回到入口檔，並檢查自有正式程式碼每檔不超過 1000 實體行。


### Brain 對話／管理角色與同機共用狀態（2026-11-13）

`BRAIN_ROLE=admin` 僅允許一個 worker，保留所有路由及資料遷移、Dreaming、備份、記憶維護排程；`chat` 僅掛對話、搜尋、Live、decision、enrich、ASR／語言讀取、KB 設定 GET 與健康指標。每個 worker 各自預熱。chat 不啟動管理工作、不在回合結束後執行記憶維護；admin 依對話 SQLite 的新訊息定時處理各專案。

對話與用量 SQLite 以 WAL／NORMAL／5 秒 busy timeout 運作。每日日誌追加與摘要重寫使用同一 sidecar 檔案鎖；記憶表新增、刪除與整表維護共享專案鎖。知識 metadata 讀改寫跨程序互斥，KB 設定原子發佈。技能開關以技能來源絕對路徑雜湊持久化於資料卷 `skill_states/`，各 worker 取用時比對技能檔案及開關簽章重新同步工具 registry。

同主機兩種角色必須共用 `BRAIN_COORDINATION_DIR`：限流以共用 SQLite 滑動視窗原子計數，PII 以 flock slot 限制整體併發。此機制不支援多主機或不保證 flock／SQLite 語義的網路檔案系統。計數指標存於容器內按啟動 epoch 隔離的 worker shard，抓取端彙總該 epoch 的所有 worker。供應商斷路器仍獨立，後台查詢與 reset 只針對 admin；模型／憑證／決策設定最長 10 秒 TTL。詳細參數與回退見 [Brain README](../../brain/README.md#對話與管理分流)。
