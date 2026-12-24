# 00_CORE_PROTOCOL.md
## 虛擬人核心通訊與架構契約 (Virtual Human Core Protocol)

### 1. 系統總覽：三層解耦架構 (3-Tier Architecture)
本系統採用高度模組化的三層架構，確保認知、感官與表現完全獨立，專為高併發與低延遲互動設計：

* **1. 前端表現層 (Frontend / Client)**：
  * **職責**：感官（聽覺輸入/視覺輸出）。負責 ASR 語音轉文字、維持 WebSocket 連線、播放音訊，以及純粹的畫面渲染（底層 `<video>` 播放待機動畫，上層 `<canvas>` 根據音訊時鐘執行 DINet AI 對嘴生成）。
  * **參考規格**：詳見 `02_FRONTEND_SPEC.md`。

* **2. 後端通訊與發聲層 (Backend / Nervous System)**：
  * **職責**：神經網路與發聲器官。負責 WebSocket 連線與 Session 管理，並包含一個輕量的訊息處理層 (message handling layer)，用來做事件正規化、排程、ACK、中斷與回傳封裝。它會向「大腦層」請求文字串流，並負責將文字轉為語音 (TTS)，最後將音訊推送給前端由 DINet AI 即時生成嘴型。**絕對不處理影像，也不在此層維護 RAG 知識庫。**
  * **參考規格**：詳見 `01_BACKEND_SPEC.md`。

* **3. 大腦認知層 (Brain / Cognitive Core)**：
  * **職責**：靈魂與記憶。參考 OpenClaw 的大腦設計，除 LanceDB + Markdown 檔案系統外，還必須具備訊息處理層與 Key Fallback 機制。大腦負責接收後端傳來的純文字或結構化訊息，進行 RAG 檢索、Prompt 組裝、Tool Calling、Provider/Model 路由，並以異步 Generator 的形式，將生成的文字串流 (Text Stream) 交還給通訊層。
  * **參考規格**：詳見 `03_BRAIN_SPEC.md`。

### 2. 通訊協定 (Communication Layer)
* **邊界定義**：本契約主要定義 **Frontend** 與 **Backend** 之間的網路通訊。
* **傳輸協定**：WebSocket (`ws://` 或 `wss://`)
* **資料格式**：全雙工 JSON 傳輸。音頻資料採用 Base64 編碼包裝在 JSON 內，確保與時間軸資料同步抵達。

### 3. 客戶端發送格式 (Client -> Server)

**3.1 初始化連線 (Init Session)**
客戶端啟動或重置時發送。包含協定版本號與認證 Token，用於版本協商與設備驗證。
```
{
  "event": "client_init",
  "client_id": "device_001",
  "protocol_version": "1.0.0",
  "auth_token": "jwt_or_api_key_here",
  "capabilities": {
    "asr": "webkitSpeechRecognition",
    "max_audio_format": "wav"
  },
  "timestamp": 1710123456
}
```
* `protocol_version`：語意化版本號（目前 `1.0.0`，來源是 `contracts/schemas/v1/manifest.json`）。主版本相同就相容，Backend 回 `server_init_ack`（`status: "ok"`）；主版本不同或不是 `x.y.z` 時回 `server_init_ack`（`status: "version_mismatch"`，`message` 說明原因）後以 1008 關閉連線，官方前台收到後停在錯誤狀態、不自動重連，`onServerError` 收到 `PROTOCOL_VERSION_MISMATCH`。沒帶版本的舊客戶端仍放行並記 warning。
* `auth_token`：JWT 或 API Key，用於 Kiosk 機台身份驗證（詳見 `05_SECURITY.md`）。
* `capabilities`：（可選）客戶端能力申報，方便後端做降級策略。

**3.2 發送使用者輸入 (User Input)**
前端透過內建 ASR 拿到文字後，直接傳送純文字給後端（後端會再轉交給大腦層）。
```
{
  "event": "user_speak",
  "text": "請問這套架構的核心優勢是什麼？",
  "timestamp": 1710123460
}
```
**3.3 中斷訊號 (Interrupt)**
當虛擬人正在講話，但使用者突然插話時發送，要求後端停止當前推流，並通知大腦層中止當前生成。
```
{
  "event": "client_interrupt",
  "timestamp": 1710123465
}
```

`partial_asr` 是可選的辨識文字。省略或空白表示明確停止控制，立即中斷；非空文字則經 GuardAgent 過濾附和、否定停止與引用背景話，例如「停」會停止，「不用停，繼續說」不會。非字串欄位會被忽略。事件 schema 不變。

**3.4 心跳回應 (Pong)**
回應伺服器的 Ping，維持連線活性。
```
{
  "event": "pong",
  "timestamp": 1710123470
}
```

**3.5 媒體檔案上傳 (Media Upload)**
當使用者透過 Kiosk UI（或語音指令後端請求）上傳圖片、影音或文件時，客戶端應將檔案 `POST` 至 Gateway 的 `/uploads` 端點。
Gateway 會回傳 `job_id`，處理完成後會透過 Backend 的 `/api/v1/internal/enrich` 把結果寫入 session。
*(此流程在 HTTP 層進行，不佔用 WebSocket 頻寬)*

**3.6 切換對嘴模式 (Set Lip Sync Mode)**
客戶端於初始化設備偵測後、或動態切換對嘴策略時發送。告知後端目前使用的對嘴方式，以便優化頻寬（在 DINet 或 Wav2Lip 模式下，後端無需傳送 viseme 資料）。
```json
{
  "event": "set_lip_sync_mode",
  "mode": "dinet",
  "timestamp": 1710123472
}
```

### 4. 伺服器發送格式 (Server -> Client)

**4.1 音頻與動作串流 (Stream Chunk)**
後端通訊層從大腦層拿到文字短句後，呼叫 TTS 生成音訊並下發給前端。前端接收音訊後，由 DINet 或 Wav2Lip AI 模型即時生成嘴型畫面。
* `audio_base64`: 該段落的音訊二進位資料。
```
{
  "event": "server_stream_chunk",
  "chunk_id": "msg_001_chunk_01",
  "text": "這套架構最大的優勢，",
  "audio_base64": "UklGRi... (Base64 String)",
  "emotion": "smile",
  "is_final": false 
}
```

*(註：viseme 資料已廢除，由前端 AI 對嘴模型根據音訊直接生成嘴型)*
*(註：`is_final: true` 代表大腦層已經結束生成，且這是最後一段音檔，前端播放完畢後應切換回待機狀態。)*

**4.2 對嘴技術對應表 (Lip-Sync Technology Map)**
本系統支援以下對嘴技術，由前端根據設備能力自動選擇：
* `dinet`: DINet (Deformation Inpainting Network) - 2023 年新技術，**低算力需求 (39 Mflops)**，高畫質，可保留牙齒與口腔細節，適用於手機/無 GPU 設備
* `wav2lip`: Wav2Lip AI - 2D 卷積生成，算力需求中等，適用於有 GPU 的高階設備

*(註：舊版 Viseme 查表法已廢除)*

**4.3 錯誤事件 (Error Event)**
當後端或大腦層發生異常時，推播錯誤事件給前端，前端應據此顯示使用者友善訊息或觸發重試。
```
{
  "event": "server_error",
  "error_code": "TTS_TIMEOUT",
  "message": "語音合成服務逾時，請稍後再試",
  "retry_after_ms": 3000,
  "timestamp": 1710123480
}
```
標準錯誤碼定義：
| 錯誤碼 | 說明 | 前端建議行為 |
|--------|------|------------|
| `TTS_TIMEOUT` | TTS 服務逾時 | 顯示提示，自動重試 |
| `LLM_OVERLOAD` | LLM 服務過載/限流 | 顯示等待訊息，延遲重試 |
| `BRAIN_UNAVAILABLE` | 大腦層無法連線 | 顯示故障提示，通知管理員 |
| `AUTH_FAILED` | 認證失敗 | 斷開連線，提示重新認證 |
| `SESSION_EXPIRED` | Session 逾期 | 自動重新 `client_init` |
| `INVALID_REQUEST` | 請求被拒：空訊息、超過長度上限或內容檢查擋下（HTTP 400） | 顯示提示，不重試、不視為服務故障 |
| `INTERNAL_ERROR` | 未預期的內部錯誤 | 顯示通用錯誤訊息 |

**4.4 心跳探測 (Ping)**
伺服器定期發送心跳包，偵測 Kiosk 設備是否在線。客戶端收到後必須回覆 `pong`。
```
{
  "event": "ping",
  "timestamp": 1710123475
}
```
* **頻率建議**：每 30 秒一次。
* **超時判定**：若連續 3 次 Ping 未收到 Pong，伺服器應視為斷線並清理該 Session。

**4.5 連線確認 (Init Ack)**
伺服器收到 `client_init` 後回覆連線確認，告知客戶端伺服器狀態與協定相容性。
```
{
  "event": "server_init_ack",
  "session_id": "sess_abc123",
  "server_version": "1.0.0",
  "status": "ok",
  "timestamp": 1710123457
}
```

**4.6 網關狀態同步 (Gateway Status)**
當 Gateway 的外掛狀態變更（如攝影機斷線、限流觸發）或非同步任務完成時，由 Backend 轉發狀態給前端。
```
{
  "event": "gateway_status",
  "plugin": "camera-live",
  "status": "unavailable",
  "message": "攝影機連線中斷",
  "timestamp": 1710123490
}
```

### 5. 狀態機與對時原則 (State Machine & Syncing)

**5.1 虛擬人狀態 (Frontend States)**
前端必須維護以下三種狀態，控制 `<video>` 和 `<canvas>` 的表現：
1. IDLE (待機)：角色底片 `01.webm` 循環播放，不疊加說話嘴型。
2. THINKING (思考)：收到 `user_speak` 到收到第一個 `server_stream_chunk` 的過渡期。（此時大腦層正在檢索 LanceDB 與推理）
3. SPEAKING (說話)：依賴 Web Audio API 時鐘，在 `<canvas>` 上繪製對應的嘴型。

**5.2 絕對時鐘原則 (The Golden Sync Rule)**
嚴格禁止前端使用 `setTimeout` 或 `setInterval` 進行對時。
對嘴由 `OpenVmanAvatarRuntime` WASM 內部處理：前端把解碼後的 PCM 交給 runtime（`useOpenVmanAvatarRuntime.ts` 的 `pushAudio`），runtime 依音訊排程繪製嘴型，前端沒有獨立的 JS 對嘴渲染迴圈。角色影片右上角的幀同步標記讓 runtime 從畫面反推幀序（見 `avatar-pipeline/README.md`），避免嘴型與底片漂移。

### 6. 協定版本管理 (Protocol Versioning)

* 版本號遵循語意化版本 (Semantic Versioning)：`MAJOR.MINOR.PATCH`。
* **MAJOR** 變更：不向後相容的協定修改（如事件名稱變更、欄位移除）。
* **MINOR** 變更：向後相容的新增功能（如新增可選欄位）。
* **PATCH** 變更：修正與澄清（不影響實作）。
* 伺服器在 `server_init_ack` 中回傳自身版本，客戶端應比對 MAJOR 版本是否一致。


### 決策診斷（2026-10-08；前台介面 2026-12-24 移除）

協定保留給 API 除錯，前台不送也不顯示。預設關閉。Client 可送 `set_decision_debug {enabled: boolean}` 為目前 Live session 開關當輪診斷；Server 在開啟時送 `server_decision_debug {session_id, scope, diagnostics, client_turn_id?}`。`scope` 為 `text` 或 `audio_retrieval_only`，後者只影響原始 PCM 回合的後續 reads。`diagnostics` 包含 `turn_id/status/provider/hop_id/model/elapsed_ms/signals/policy`，signal 是固定 question ID、typed 結果、數值機率／信心與 confidence 門檻接受狀態。結果只屬於目前回合，不寫入 history、delivery、usage 或日誌；排除 evidence、prompt、工具內容與自由文字理由。Schema 以 `contracts/schemas/v1/set_decision_debug.schema.json`、`server_decision_debug.schema.json` 為準。HTTP Chat 的對應 opt-in 是 `decision_debug=true`，結果在回應頂層 `decision_debug`。

Debug 回合關聯：Live 文字輸入可帶 `user_speak.turn_id`，診斷 event 回傳同一個 `client_turn_id`。原始音訊的 `user_transcription` 在 Debug 開啟時帶 `decision_turn_id`，對應稍後 diagnostics 的 `turn_id`；呼叫端用這兩個 ID 分辨是不是目前回合的結果。
