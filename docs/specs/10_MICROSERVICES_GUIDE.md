# 10_MICROSERVICES_GUIDE.md

## openVman 微服務架構與佈署指南

本文件定義了 openVman 的全服務化解耦架構。系統由多個獨立容器組成，透過內部網路（Docker Network）通訊，以達到資源隔離與高可用性。

### 1. 邏輯架構圖 (Hub & Spoke Architecture)

在 openVman 中，`backend` 是系統的「神經中樞」，負責調度所有 AI 推理服務與基礎設施。

```mermaid
graph TD
    User((使用者)) --> Admin[admin<br/>邊緣 nginx＋管理後台]
    Admin --> Avatar[avatar<br/>官方前台]
    Admin --> Backend

    subgraph Hub["神經中樞"]
        Backend[backend]
        GatewayWorker[gateway-worker]
    end

    subgraph Brain["認知（同一個 image）"]
        Api[api<br/>管理、排程]
        ApiChat[api-chat<br/>對話]
    end

    subgraph Infra["基礎設施"]
        Redis[(redis<br/>任務佇列)]
        AvatarPipeline[avatar-pipeline<br/>角色素材]
    end

    subgraph External["外部服務"]
        TTS[外部 TTS]
        ASR[外部 ASR]
        LLM[外部 LLM]
    end

    Backend -->|管理、知識上傳| Api
    Backend -->|對話、即時語音、enrich| ApiChat
    Backend -->|語音合成| TTS
    Backend -->|語音辨識| ASR
    Backend -->|異步任務| Redis
    Redis --> GatewayWorker
    Redis --> AvatarPipeline
    GatewayWorker -->|enrich| Backend
    Api --> LLM
    ApiChat --> LLM
    Api -.-> Embedding[embedding<br/>選用]
    ApiChat -.-> Embedding
    Backend -.-> VLM[vlm<br/>選用]
```

---

### 2. 實體部署架構 (Service Topology)

所有服務跑在同一個 Docker network，只有 `admin` 對主機開埠（`PORT` 預設 8786、`HTTPS_PORT` 預設 8787），公開 TLS 由主機 nginx（`infra/nginx/native/`）轉入。服務之間的連線見上圖與 `00_SYSTEM_ARCHITECTURE.md`；部署到哪台機器見 `docs/operations/11_DEPLOYMENT.md`。

---

### 3. 服務清單 (Service Inventory)

| 服務名稱 | 職責 | 主要技術 | 資源建議 |
| :--- | :--- | :--- | :--- |
| **`backend`** | **神經中樞 (Center)**，含 Gateway 路由 | FastAPI (Python) | 輕量 (CPU) |
| **`gateway-worker`** | 媒體上傳的非同步處理 | arq（同 backend image） | 輕量 (CPU) |
| **`api`** | Brain 管理角色：管理 API、知識上傳、排程，單程序 | FastAPI, LanceDB | 中量 (CPU/GPU) |
| **`api-chat`** | Brain 對話角色：對話、即時語音、enrich，多 worker | 同 `api` image | 中量 (CPU/GPU) |
| **`embedding`** | 向量化 (optional，profile `embedding`) | PyTorch | **GPU** |
| **`vlm`** | 視覺辨識眼睛 (optional，profile `vlm`) | Qwen3-VL via vLLM | **重型 (GPU)** |
| **`avatar`** | 官方前台靜態檔 | Vue, Nginx | 輕量 (CPU) |
| **`admin`** | 管理後台前端與邊緣 nginx（唯一對外開埠） | React, Nginx | 輕量 (CPU) |
| **`avatar-pipeline`** | 角色素材產生 | arq, MediaPipe, ffmpeg | 中量 (CPU) |
| **`redis`** | 任務隊列與暫存 | Redis 7 | 輕量 (RAM) |
| **`prometheus`**／**`grafana`** | 監控 | Prometheus, Grafana | 輕量 |
| **`watchtower`** | 自動拉新 image 換版 | Watchtower | 輕量 |

文件解析不是獨立 compose service。PDF 上傳時由 `backend` container 內的 `pdf-inspector` 先判斷是否可走 text-based fast path；有掃描頁時由 Gemini 讀那幾頁；其餘不適合 fast path 的 PDF，以及 DOCX / PPTX / XLSX，會交由 Python Docling 套件 in-process 轉成 Markdown，失敗時依設定 fallback 到 Rust-backed AnyDoc。

---

### 4. 服務間通訊模式

1.  **請求/響應 (Request/Response)**：`backend` 向 `api` 或外部 TTS 節點（IndexTTS、VoxCPM、CosyVoice 等）發起同步請求。
2.  **串流 (Streaming)**：`api` -> `backend` -> 外部 TTS 節點的 Token-to-Audio 流式處理。
3.  **非同步任務 (Async Tasks)**：`backend` 將媒體預處理丟進 `redis` 隊列由 `gateway-worker` 處理，角色素材任務由 `avatar-pipeline` 處理。
4.  **視覺觀察 (Vision Observation)**：`backend` 的 camera/media gateway 呼叫 OpenAI-compatible VLM，將短描述經 Backend 的 `/api/v1/internal/enrich` 轉給 Brain `api-chat` 的 `/internal/enrich`，注入 session context。

---

### 4.1 本地 VLM 眼睛 (Optional)

`vlm` service 預設不啟動，需手動開啟 profile：

```bash
docker compose --profile vlm up -d vlm
```

預設模型為 `Qwen/Qwen3-VL-4B-Instruct-FP8`（`VLM_MODEL` 可改），對 backend 暴露內部 OpenAI-compatible endpoint。這個預設刻意避開 `vllm/vllm-openai:latest`，因為新版 image 可能要求比目前 Driver 560 / CUDA 12.6 更高的 CUDA runtime。

```env
VISION_LLM_API_KEY=local-vlm
VISION_LLM_BASE_URL=http://vlm:8000/v1
VISION_LLM_MODEL=openvman-vlm
```

這個服務只負責「眼睛」：辨識相機快照或圖片，產生短 observation，交給既有 Brain 決定是否回話。不要把 VLM 當成主大腦或 TTS；Brain、persona、RAG、tool calling 仍由 `api` 負責。

---

### 5. 故障處理與降級 (Graceful Degradation)

服務化架構允許系統在部分模塊失效時繼續運作：

*   **TTS 引擎失效**：`backend` 會捕捉錯誤，自動降級至 `Edge-TTS` (雲端) 確保虛擬人仍能發聲。
*   **大腦失效**：虛擬人會進入「待機/離線」狀態，Frontend 顯示通訊異常。
