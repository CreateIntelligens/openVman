# 00_SYSTEM_ARCHITECTURE.md
## openVman 系統總體架構概覽 (General Architecture Overview)

### 1. 核心設計哲學：神經與認知解耦
openVman 採用三層（邏輯上為四層）解耦架構，將「低延遲的反射動作（神經系統）」與「深度思考的邏輯處理（認知核心）」完全分離。

### 2. 四大組件定義 (The 4 Pillars)

#### 2.1 表現層 (Frontend / Sensory Layer)
* **角色**：感官器官。
* **職責**：採集語音 (ASR)、以 `OpenVmanAvatarRuntime` WASM 在瀏覽器端驅動 2D 影片角色對嘴（前端把解碼後的 PCM 交給 runtime，由 runtime 內部完成嘴型繪製）、維護 UI 狀態。角色素材（`01.webm` 與 `combined_data.json.gz`）由 `avatar-pipeline/` 從上傳的影片或人像離線產生。
* **路徑**：`frontend/app/`

#### 2.2 神經中樞層 (Backend / Nervous System)
* **角色**：發聲器官與排程中心。
* **職責**：管理 WebSocket Session、文字切分 (Chunking)、語音合成 (TTS)、中斷判定 (Guard Agent)。
* **路徑**：`backend/app/`

#### 2.3 認知層 (Brain / Cognitive Core)
* **角色**：靈魂與記憶。
* **職責**：LLM 人格推理、RAG 向量檢索 (LanceDB)、技能工具調用 (Skills)。
* **路徑**：`brain/api/`
* **執行角色**：同一個 image 的 `api` 為單程序管理角色，`api-chat` 為多 worker 對話角色；Backend 以 `BRAIN_CHAT_URL` 分流。兩者共用本機資料卷、SQLite WAL 及跨程序寫入鎖，排程只由 `api` 執行；空白 chat URL 可回退所有流量到 `api`。詳見 `brain/README.md`。

#### 2.4 外部感官層 (Gateway / External Sensory Layer)
* **角色**：外部連結器。
* **職責**：文件預處理 (pdf-inspector fast path / Gemini 讀掃描頁 / Docling 主轉換 / AnyDoc fallback / Markdown canonicalization)、視覺分析插件、非同步腳本執行。
* **路徑**：`backend/app/gateway/`
* **執行角色**：不是獨立的 image。知識文件上傳在 `backend` 程序內同步轉檔；媒體上傳（`/api/v1/uploads`）放進 `redis` 佇列，由 `gateway-worker`（同一個 backend image，跑 `arq app.gateway.worker.WorkerSettings`）處理。

#### 2.5 周邊服務
| 服務 | 職責 | 備註 |
|---|---|---|
| `admin` | 邊緣 nginx 與管理後台（`frontend/admin/`） | 唯一對外開埠的容器（`PORT` 預設 8786、`HTTPS_PORT` 預設 8787）。`/` 轉 `avatar`，`/api/`、`/v1/audio/`、WebSocket 轉 `backend`，`/grafana/` 轉 `grafana`，`/brain/` 一律 404（Brain 只在內部） |
| `avatar` | 官方前台（`frontend/app/`）的靜態檔 | 只經 `admin` 轉入 |
| `redis` | 任務佇列與暫存 | `gateway-worker`、`avatar-pipeline` 的 arq 佇列；Brain 用它跨程序共用 2MD 斷路狀態（沒有 Redis 時降級為程序內） |
| `avatar-pipeline` | 從上傳的影片或人像產生角色素材 | arq worker，任務由 Backend 的 `/api/v1/avatar/jobs` 放進 `redis`，成品寫入共用的 `data/` |
| `embedding` | 向量化服務 | compose profile `embedding`，選用；也可用 `EMBEDDING_SERVICE_URL` 指向外部節點 |
| `vlm` | 視覺辨識（OpenAI 相容 API） | compose profile `vlm`，選用；由 Backend 的 vision gateway 呼叫 |
| `prometheus`／`grafana` | 監控 | Prometheus 抓 `backend`、`api`、`api-chat` 的指標 |
| `watchtower` | 自動換版 | 每 300 秒檢查 registry（公司 GHCR），只換掉標了 `com.centurylinklabs.watchtower.enable` 的容器 |
| 主機 nginx | 公開 TLS | 不在 compose 裡；由 `infra/nginx/native/` 的範本產生，轉進 `admin` |

#### 2.6 外部依賴
| 依賴 | 呼叫端 | 用途 |
|---|---|---|
| LLM（`LLM_PROVIDER`：Gemini、OpenAI、Azure、Claude、Groq、vLLM） | Brain | 對話推理；Gemini Live 也用於即時語音 |
| Clef、Jev（Decisions API） | Brain | 每輪決策與個資掃描 |
| TTS（IndexTTS、VoxCPM、CosyVoice、Gemini TTS、Edge TTS） | Backend | 語音合成；IndexTTS 等跑在外部 GPU 節點。壓測時最先成為瓶頸的就是外部 TTS |
| ASR（R2T2、Breeze、SenseVoice、OpenAI、Gemini Live） | Backend | 語音辨識 |
| 2MD（URL 轉 Markdown） | Brain | 網頁工具 |

---

### 3. 高層級資料流 (High-Level Data Flow)

```mermaid
graph TD
    User((使用者)) --> HostNginx[主機 nginx<br/>公開 TLS]
    HostNginx --> Admin[admin<br/>邊緣 nginx＋管理後台]
    Admin -->|/| Avatar[avatar<br/>官方前台]
    Admin -->|/api/、/v1/audio/、WebSocket| Backend[backend<br/>神經中樞＋Gateway]
    Admin -->|/grafana/| Grafana[grafana]

    subgraph Brain["Brain（同一個 image）"]
        Api[api<br/>管理、排程，單程序]
        ApiChat[api-chat<br/>對話，多 worker]
    end

    Backend -->|管理 API、知識上傳<br/>BRAIN_URL| Api
    Backend -->|對話 SSE、即時語音 WS、enrich<br/>BRAIN_CHAT_URL| ApiChat
    Backend -->|媒體、角色素材任務| Redis[(redis)]
    Redis --> GatewayWorker[gateway-worker<br/>媒體處理]
    GatewayWorker -->|/api/v1/internal/enrich| Backend
    Redis --> AvatarPipeline[avatar-pipeline<br/>角色素材]
    Api --> BrainData[(brain/data<br/>LanceDB、SQLite、Markdown)]
    ApiChat --> BrainData
    Api -.->|向量化| Embedding[embedding<br/>選用]
    ApiChat -.->|向量化| Embedding
    Backend -.->|視覺| VLM[vlm<br/>選用]
    Prometheus[prometheus] -->|抓指標| Backend
    Prometheus -->|抓指標| Api
    Prometheus -->|抓指標| ApiChat
    Grafana --> Prometheus

    subgraph External["外部服務"]
        LLM[LLM：Gemini、OpenAI、Azure、Claude、Groq、vLLM<br/>決策：Clef、Jev]
        TTS[TTS：IndexTTS、VoxCPM、CosyVoice、Gemini TTS、Edge TTS]
        ASR[ASR：R2T2、Breeze、SenseVoice、OpenAI、Gemini Live]
    end

    Api --> LLM
    ApiChat --> LLM
    Backend --> TTS
    Backend --> ASR
```

`BRAIN_CHAT_URL` 留白時，所有 Brain 流量都送到 `api`。Gateway 與 Brain 之間沒有共用檔案，都走 HTTP 單向呼叫：知識文件由 Backend `POST /brain/knowledge/upload` 給 `api`；媒體處理結果由 `gateway-worker` 送回 Backend 的 `/api/v1/internal/enrich`，再轉給 `api-chat` 的 `/internal/enrich`。

### 4. ASCII 架構圖

為了在終端或簡易編輯器中也能快速理解架構，以下提供 ASCII 版本（省略監控與選用服務）：

```text
 使用者 ─▶ 主機 nginx ─▶ admin（邊緣 nginx＋管理後台）
                           │ /                 │ /api/、/v1/audio/、WebSocket
                           ▼                   ▼
                  avatar（官方前台）     backend（神經中樞＋Gateway）──▶ 外部 TTS、外部 ASR
                                          │        │          ▲
                       BRAIN_URL：管理、   │        │ 任務     │ /api/v1/internal/enrich
                       知識上傳            │        ▼          │
                                          │      redis ──▶ gateway-worker（媒體處理）
                                          │        └─────▶ avatar-pipeline（角色素材）
                                          │
                      ┌───────────────────┴─── BRAIN_CHAT_URL：對話、即時語音、enrich
                      ▼                                  ▼
              api（管理、排程）                  api-chat（對話，多 worker）
                      └──────────────┬───────────────────┘
                                     ▼
                     brain/data（LanceDB、SQLite、Markdown）     外部 LLM（Brain 呼叫）
```

### 5. 關鍵工作流

1. **文字對話流**：前台辨識語音（`POST /api/v1/asr/transcribe` 或 `WS /api/v1/asr/stream`）→ Backend `/api/v1/chat/stream` 轉給 `api-chat`，逐句 SSE 回傳 → 前台收到 `done` 後以整段回覆呼叫 `/api/v1/tts/stream`（或 `/v1/audio/speech`）→ 播放並把 PCM 交給 WASM runtime 對嘴。
2. **即時語音流**：前台 `WS /api/v1/ws/{client_id}` → Backend `BrainLiveRelay` 開內部 WebSocket 到 `api-chat` 的 `/brain/internal/live/{relay_session_id}`，由 Brain 的 Gemini Live session 處理。
3. **知識庫流**：Admin 上傳檔案 → Backend 的 Gateway 路由在程序內轉成 Markdown（.md/.txt/.csv 直通；PDF 先試 pdf-inspector fast path，掃描頁由 Gemini 讀，其餘 PDF／Office 走 Docling，失敗時回退 AnyDoc）→ `POST /brain/knowledge/upload` 給 `api`，寫入工作區並在背景重新索引。原始檔走 `/api/v1/knowledge/raw/upload` 轉到 Brain 的 `/brain/knowledge/raw/upload`。
4. **媒體流**：`POST /api/v1/uploads` → 任務進 `redis` → `gateway-worker` 處理後經 Backend 的 `/api/v1/internal/enrich` 轉給 `api-chat`，注入該 session 的 context。

### 6. 後續擴充
開發者應優先在 `docs/specs/` 下查看具體組件的詳細規格書：
- `01_BACKEND_SPEC.md`
- `02_FRONTEND_SPEC.md`
- `03_BRAIN_SPEC.md`
- `04_GATEWAY_SPEC.md`
- `09_API_WS_LINKAGE.md`
- `10_MICROSERVICES_GUIDE.md`

Docling 維運見 `docs/operations/05_DOCLING_RUNBOOK.md`。
