# 04_GATEWAY_SPEC.md
## 網關層實作規範 (Backend Gateway Spec)

### 1. 職責與架構 (Responsibilities & Architecture)
**Backend Gateway** 位於 Kiosk 前端與主後端 (Backend/Nervous System) 之間，負責處理高運算負載與非同步任務，確保主後端保持輕量與響應性。

**核心職責**：
1. **多模態素材介入**：處理圖片 (Gemini，部署開了 VLM 就先用 VLM)、影片 (Sampling)、音訊 (Whisper)、文件 (pdf-inspector fast path + Gemini 讀掃描頁 + Docling 主轉換 + AnyDoc fallback) 的解析。
2. **非同步任務調度的**：使用 BullMQ + Redis 管理任務佇列，支援優先級與重試。
3. **擴充插件系統**：
    * **Camera Live**：定時抓取即時畫面並透過 Vision LLM 轉為情境描述。
    * **鏡頭事件判讀**：前台每秒推一幀（text 模式 `POST /api/v1/vision/describe`、Live `client_video_frame`），`CameraLivePlugin._detect_events` 把畫面以 data URL 放進 Clef 的 `images`，`vision_events.EVENT_DEFINITIONS` 每個事件一題 `noul`（機率 ≥ 0.5 成立），交給 `detect_edges` 狀態機（連續 3 幀觸發、5 幀解除）。Clef 失敗或逾時（`VISION_CLEF_TIMEOUT_SECONDS`，預設 5 秒）且有設定 VLM 時改請 VLM 輸出 JSON；同一 session 前一幀還在判讀時新幀直接丟棄。
    * **API Tool**：對外部 CRM/ERP 系統提供統一的代理解析與鑑權。
    * **Web Crawler**：爬取網頁內容並注入 Brain 層知識庫（RAG）。
4. **臨時儲存管理**：管理媒體檔案上傳，提供 TTL 自動清理與配額限制。

### 2. 技術棧 (Tech Stack)
* **核心**：Node.js + Fastify (High performance)
  > **實作現況**：Gateway 已整合進 Backend，以 Python FastAPI 實作，路由定義於 `backend/app/gateway/routes.py`。
* **任務佇列**：BullMQ + Redis (Reliability)
  > **實作現況**：以 arq + Redis 實作非同步任務佇列，無 Redis 時自動 fallback 為同步處理。
* **媒體處理**：Gemini (圖片、影格、掃描頁), Whisper API, FFmpeg (Frames), pdf-inspector PDF fast path, in-process Docling + AnyDoc fallback (Docs)
* **爬蟲**：Readability.js + JSDOM + Playwright (JS Rendering)
  > **實作現況**：以 Python httpx + BeautifulSoup 實作 web crawler plugin。
* **可觀測性**：Pino (JSON Log), Prometheus (Metrics)
  > **實作現況**：以 Python logging (JSON structured) 實作，metrics 端點為 `GET /metrics`。

### 3. API 端點規範 (API Endpoints)

#### 3.1 媒體上傳 (Media Upload)
* **POST `/api/v1/uploads?session_id={id}`**
  > `trace_id` 由 Gateway 自動生成（UUID），不需由 client 提供。
* **Content-Type**: `multipart/form-data`
* **Response (Job Accepted)**:
  ```json
  { "status": "accepted", "job_id": "...", "mode": "queued" }
  ```

#### 3.2 健康檢查 (Health)
* **GET `/healthz`**
* **Response**:
  ```json
  {
    "status": "ok",
    "dependencies": { "redis": "connected", "temp_storage": "ok", "brain": "ok", "index-tts": "healthy" },
    "stats": { "temp_usage_mb": 45, "temp_limit_mb": 5120 }
  }
  ```

  > **實作現況**：pdf-inspector / Docling 是 backend container 內的 Python dependencies，不是預設 downstream health probe；只有舊版 `DOCLING_SERVE_URL` 被設定時，health 才會額外探測外部 Docling service。

#### 3.3 監測指標 (Metrics)
* **GET `/metrics`**
* **Format**: Prometheus Text Format

#### 3.4 文件轉換與知識上傳 (Document Conversion & Knowledge Upload)
* **POST `/api/v1/documents/convert`**：單檔轉 Markdown。`.md`、`.markdown`、`.txt` 以 UTF-8 直接讀取，其餘格式交由 AnyDoc；不保存原始檔，也不觸發 Brain 索引。
* **POST `/api/v1/knowledge/upload`**：知識入庫。`.md`、`.txt`、`.csv` 直接轉發；PDF 先嘗試 pdf-inspector fast path，有掃描頁時由 Gemini 讀那幾頁（任何一頁讀不出來就整份失敗），其餘 PDF / Office 文件以 Docling 轉換，Docling 失敗時依 `DOCLING_FALLBACK_TO_ANYDOC` 回退 AnyDoc。原始 binary 文件保存至 `workspace/raw/`，Markdown 衍生檔送至 `workspace/knowledge/` 並觸發索引。
* **POST `/api/v1/knowledge/raw/upload`**：由 Backend 驗證權限及大小後，將原始檔送至 Brain 暫存區，不做轉換。Multipart 欄位為 `files`（可多檔）、`target_dir`（預設 `raw`）、`project_id`（預設 `default`）、`relative_paths`（依檔案順序對應的相對路徑）。成功 response 沿用 Brain 的 `{ "status": "ok", "files": [...] }`，保留每檔路徑及 metadata。
* **GET `/api/v1/uploads/limits`**：需使用有效 session cookie 或 bearer token 登入；回傳各上傳端點的上限（`document_max_upload_bytes`、`asr_max_upload_bytes`、`asr_max_duration_seconds`、`avatar_*_max_upload_bytes`、`avatar_source_max_duration_seconds`、`image_max_side_px`）。Admin 的知識庫與 workspace 上傳每次先讀此端點，再按檔案大小檢查；讀取失敗或回傳無效值會停止上傳並顯示錯誤。
* **上傳上限**：由 `DOCUMENT_MAX_UPLOAD_BYTES` 控制，預設 100 MiB。上述端點（含 `documents/convert`）邊讀邊數，超過立刻回 413；副檔名限白名單、PDF 驗 magic、Office 檔有解壓總量與檔案數上限（415／413）。完整清單見 `01_BACKEND_SPEC.md`「上傳限制」。前端檢查不能取代 Backend 驗證，設定也應使用正整數 bytes。

兩個知識庫上傳端點均要求登入及目標專案的編輯權限，未授權或不存在的專案回 404。Backend 以 internal token 和已驗證的帳號／專案 headers 呼叫 Brain；不信任 client 自帶的內部 headers。通用 Brain proxy 不接受這兩條上傳路徑及其子路徑／尾斜線變體，並拒絕含 `.`／`..` 路徑片段的請求，以免上游 URL 正規化繞過大小或授權檢查。

每檔上限與 nginx 整批 request body 上限不同。目前共用 edge 設定 `frontend/admin/nginx/http.d/default.conf` 的 `/api/` location（包含 `/api/v1/knowledge/*`）body 上限為 `100m`，與外圈 host vhost 一致，只有 `POST /api/v1/avatar/jobs` 放寬到 `200m`；整批檔案加 multipart overhead 仍可能觸發 nginx 413。角色與背景沿用各自的 `AVATAR_MAX_UPLOAD_BYTES`、`AVATAR_BACKGROUND_MAX_UPLOAD_BYTES`，不使用本端點的文件上限。

Backend 沒有公開 host port。外部請求應經 admin nginx 的 `${PORT:-8786}` / `${HTTPS_PORT:-8787}` 入口；容器內診斷才使用 `http://127.0.0.1:8200`。

### 4. 插件系統協定 (Plugin Protocol)
所有插件實作 `backend/app/gateway/plugins/__init__.py` 的 `IPlugin` 協定（`id`、`execute`、`health_check`、`cleanup`），程式放在 `backend/app/gateway/plugins/`，由 `backend/app/gateway/worker.py` 建立單例。

| 插件 `id` | 主要輸入參數 | 回傳內容 | 說明 |
|----------|----------|----------|------|
| `camera_live` | `session_id`, `camera_url`, `action` (`start`/`stop`/`snapshot`) | `type: "camera_snapshot"` 與 `description` | 長跑模式每 `camera_snapshot_interval_sec`（預設 5 秒）截圖描述 |
| `api_tool` | `api_id`, `method`, `body`, `query` | `status`, `body`, `api_id` | 代理外部系統串接 |
| `web_crawler` | `url` | `url`, `title`, `content`, `status` | 網頁爬取 |

`camera_live` 的長跑模式會將每次 VLM 描述轉成短 observation，透過 `/api/v1/internal/enrich` 注入對應 Brain session；單次 `snapshot` 模式預設只回傳結果，帶 `forward: true` 時才注入 Brain。

### 5. 增強訊息轉發 (Enrichment Forwarding)
媒體或插件任務的結果以 enriched context 送進 Backend 的 internal enrich 端點，由 Backend 驗證 internal token 後轉發至 Brain `/internal/enrich`：
* **URL**: `POST /api/v1/internal/enrich`（容器之間直接呼叫 Backend，例如 `http://backend:8200`；邊緣 nginx 不對外提供 `/api/v1/internal/`）
* **Header**: `X-Internal-Token: ${GATEWAY_INTERNAL_TOKEN}`
* **Payload**:
  ```json
  {
    "trace_id": "...",
    "session_id": "...",
    "enriched_context": [
      { "type": "camera_snapshot", "content": "...", "source": "camera_live" }
    ],
    "media_refs": [],
    "project_id": "default",
    "persona_id": "default"
  }
  ```

### 6. 安全與清理 (Security & Cleanup)
1. **路徑穿越**：所有路徑操作需驗證 `session_id` 是否含有 `../`。
2. **自動清理**：每 5 分鐘執行一次 Cron 任務，標記超過 `TTL` 分鐘的暫存檔為過期並刪除。
3. **磁碟保護**：所有上傳操作前必須檢查磁碟配額，避免耗盡主機空間。
4. **爬蟲網路邊界**：Web Crawler 在對 provider 發送請求前必須拒絕 private、loopback 與 link-local 目標，並將 DNS 解析限制在 5 秒內。

### 7. 888a2a-lite Agent 橋接 (A2A Bridge)
* **協定規範**: 遵循 `888a2a-lite` Hub 協定 (`https://a2a.example.com/llms.txt`)。
* **身分註冊與私有圈 (Circle)**:
  - 只有部署明確提供 `A2A_HUB_KEY` 時，首次註冊才帶入 registration-only `X-Hub-Key`；不可在程式碼或文件硬編碼私有圈金鑰。無 key 僅在 `A2A_ALLOW_PUBLIC_CIRCLE=true` 時允許加入 public circle。
  - 憑證持久化於 `A2A_CREDENTIALS_PATH`（預設 `/data/a2a/credentials.json`，檔案權限 0600）；`agentToken` 必須靜態加密，缺少 encryption key 時 fail closed。
  - 只保存 registration key 的不可逆指紋；當 `.env` 中修改 `A2A_HUB_KEY` 時，Bridge 自動偵測並向新私有圈重新註冊，無痛金鑰輪替。
  - 多 worker／replica 透過 Redis leader lease 只允許一個 SSE listener；standby 不註冊第二個 identity。
* **即時事件串流 (SSE)**:
  - 連線 `GET /hub/v1/agents/{agentId}/inbox/stream?afterSequence={lastSeq}`。
  - 斷線採用指數退避演算法（1s ~ 30s）自動重連。
* **Instant ACK 與防迴音 (Anti-Echo)**:
  - 先將完整事件 commit 至 SQLite WAL durable queue，再對 `/inbox/{seq}/ack` 發出確認；`<50ms` 只作為受控環境的 latency target，不是網路硬保證。
  - ACK 失敗時保留事件、重試且不前進 replay cursor。所有 peer 內容送至 Brain `/brain/chat`；只有 Brain 回應 `[[A2A_NO_REPLY]]` 才終止回送，避免在 LLM 前用硬編碼片語跳過安全流程。
  - Brain skill 不直接讀取 Backend credential file；同儕查詢、派工與群組操作一律經 Backend internal A2A facade。
