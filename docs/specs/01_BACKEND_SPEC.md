# 01_BACKEND_SPEC.md 

發聲器官（01_BACKEND）

## 後端實作指南 (Backend Implementation Spec)

### 1. 核心技術與目標 (Tech Stack & Core Goals)
* **核心技術**：Node.js (搭配 `ws` 或 `socket.io`) 或 Python (搭配 `FastAPI` + `WebSockets`)。
  > **實作現況**：目前採用 Python + FastAPI，以 `uvicorn` 作為 ASGI server。
* **主要職責**：維持與多台機台 (Kiosk) 的 WebSocket 連線、執行訊息處理層 (message handling layer)、調用大腦層生成對話、調用 TTS 服務合成語音，最後將音訊資料打包推播（前端由 DINet AI 根據音訊即時生成嘴型）。
* **效能要求**：必須非阻塞 (Non-blocking/Async)，確保高併發下各 Session 互不干擾。首字節延遲 (TTFB) 需控制在 1 秒內。

### 1.1 入口分工（2026-10-01）

`app/main.py` 僅組裝 FastAPI、授權 middleware、HTTP metrics、lifespan、OpenAPI 及 router，並提供 server 執行入口。HTTP 業務處理由 `routes/tts.py`（同步／串流 TTS、授權、快取及備援）、`routes/asr.py`（帳號辨識、台語分流、語言路由及管理者試辨識）、`routes/documents.py`（文件轉換及暫存清理）承擔。基礎設施分為 `lifecycle.py`、`openapi.py`、`http_metrics.py`、`server_logging.py`。Brain proxy catch-all 必須最後註冊，否則遮蔽具體端點；入口邊界測試保護此順序與禁止 inline 業務端點。既有 R2T2 串流仍由 `gateway/asr_stream.py` 擁有，所有端點 URL、授權、用量與錯誤格式不變。

**Brain proxy 與用戶端斷線（2026-10-14）**：`proxy_to_brain` 等 Brain 回應標頭與讀取非串流回應時，同時等用戶端斷線；用戶端先離開就取消 httpx 請求（連線關閉，Brain 看到斷線而停止生成，見 Brain spec 的 Chat 一節），回 499 並記一行 log。工作完成當下就返回，正常請求不多等；SSE 回應（例如 `POST /api/v1/chat/stream`）交給 `StreamingResponse` 逐塊轉發，不整段收完；串流中用戶端離開時 `StreamingResponse` 結束 generator 並關掉往 Brain 的串流，Brain 同樣看到斷線而停止生成。斷線偵測靠 `app/client_disconnect.py` 的 `ClientDisconnectMiddleware`，必須是最外層 middleware：`request.is_disconnected()` 在 `BaseHTTPMiddleware`（auth、metrics、CORS 來源紀錄）後面永遠是 false。

**「AI 整理排版」權限（2026-11-13）**：`proxy_to_brain` 讀完 request body 後交給 `app/ai_cleanup_guard.py`。帳號沒有 `ai_cleanup_access`（管理員以上一律有）時，`knowledge/renormalize`、`knowledge/renormalize/preview` 與帶 `normalize: true` 的 `knowledge/raw/commit` 回 403；`raw/commit` 沒帶 `normalize` 時改寫成 `false` 再轉給 Brain。API 金鑰照所屬帳號，嵌入金鑰一律不行。細節見 `docs/operations/account-administration.md`。

**對話網路搜尋權限（2026-11-20）**。Backend 的 HTTP proxy、`POST /api/v1/vision/describe` 的視覺主動回覆與 `app/gateway/brain_live_relay.py` 依已驗證的身分產生 `X-OpenVMan-Web-Search: 0` 或 `X-OpenVMan-Web-Search: 1`。登入 session 使用帳號的 `web_search_access`，帳號 API 金鑰使用所屬帳號的值，網站嵌入金鑰使用該把金鑰的值。admin 同樣受這個開關限制；ROOT 一律視為開啟。開啟權限只能往下委派：建立帳號（含 `preset` 套用的值）、`PUT /api/v1/users/{id}/access`、臨時帳號批次與網站嵌入金鑰的建立和修改，要求開啟而操作者自己沒有權限時回 403；只擋從關閉變開啟，送回原本就開著的值不擋。`PATCH /api/v1/users/{id}/vendor` 設定非空的所屬廠商時同時把 `web_search_access` 設為 false。對外收到的同名標頭不轉送。Brain 在一般對話、SSE 與 Gemini Live 依此控制 `search_web` 及 `read_web_page` 的提示、宣告、預取及執行，且仍遵守全站工具開關。A2A、排程等未傳此標頭的內部呼叫沿用全站開關。

**chat 回應的 `tts_text`（2026-10-19）**：`proxy_to_brain` 轉發 `chat`、`chat/accept` 的 200 JSON 與 `chat/stream` 的 SSE 時，由 `app/chat_tts_text.py` 替 `reply`（`sentence` 事件為 `text`）加上 `tts_text`：`prepare_tts_text` 去 markdown／emoji，數字照[合成前的數字讀法](#合成前的數字讀法)改寫，保留繁體；有漢字才套中文規則。SSE 逐事件改寫，收齊一個事件（空行）就轉出，不等整段。Brain 本身不產生這個欄位，OpenAPI 以 Backend 文件為準。

### Brain 對話與管理分流

Backend 設定 `brain_chat_url` 對應環境變數 `BRAIN_CHAT_URL`；`resolved_brain_chat_url` 在空白或未設定時回傳 `BRAIN_URL`。Compose 的預設與直接執行不同：`${BRAIN_CHAT_URL-http://api-chat:8100}` 只在未定義時使用 `api-chat`，明確設定空字串才回退 admin。URL 保留代理前綴並移除結尾斜線；Live 中繼依 HTTP／HTTPS 轉換為 WS／WSS。

| 呼叫入口 | Brain 目的地 |
|---|---|
| Proxy：`POST /api/v1/chat`、`/chat/stream`、`/chat/accept`、`/search`；`GET /api/v1/chat/history`、`/chat/modes` | `resolved_brain_chat_url` 下相同的 `/brain/*` 操作 |
| 視覺主動回覆、A2A 回覆 | chat 的 `POST /brain/chat` |
| Gemini Live 中繼、舊版 Live 工具檢索 | chat 的 `WS /brain/internal/live/{id}`、`POST /brain/search` |
| 打斷決策 | chat 的 `POST /internal/decision` |
| ASR 定稿判斷、音訊語言、詞表 | chat 的 `/brain/internal/asr-judge`、`/audio-language`、`/asr-glossary` |
| 語音分流讀設定、Gateway enrich | chat 的 `GET /brain/knowledge/settings`、`POST /internal/enrich` |
| 其他 Proxy 操作、`DELETE /api/v1/chat/history`、知識與技能管理、用量、備份、OpenAPI、模型設定 refresh | `BRAIN_URL`（admin） |

Proxy 以完整路徑與 HTTP method 配對，不以 `chat` 前綴分流；外部身分驗證、專案授權、可信任標頭、斷線取消與 SSE 逐句處理不變。語音分流的內部唯讀設定請求走 chat，後台經 Proxy 讀寫知識設定仍走 admin。

`/healthz` 保留 `dependencies.brain`，當 chat 與 admin 網址不同時額外探測 `dependencies["brain-chat"]`。任一服務不可用使整體狀態為 `degraded`；空值回退或相同網址時只探測一次。服務角色、共用鎖、WAL 與 metrics 的執行限制見 [部署手冊](../operations/11_DEPLOYMENT.md#brain-對話與管理分流)。

### 台語 TTS 詞表（2026-10-28）

`TTS_HANJI_CONVERT_URL` 可覆寫文字轉換服務網址；留空時從 `TTS_COSYVOICE_URL` 移除尾端 `/v1` 並接上 `/api/convert`，保留反向代理路徑前綴。`TTS_HANJI_CONVERT_ENABLED` 預設 true，設 false 可獨立停用詞表（即使填了覆寫網址也停用）。Backend 以免權杖的 `GET` 送 `text`、`version`、`log_unknown=false`，只接受同版且 `converted` 為非空字串的回應；其餘欄位為 `text`、`changed`、`unknown`。此 API 只查表，不合成、不使用 GPU、不呼叫 LLM，不把未知詞寫進上游補表清單。每次轉換的時限見 `TTS_HANJI_TIMEOUT_SECONDS`。

`TTS_HANJI_LOCAL=true` 時改在 backend 裡查同一份詞表（`app.taigi_words`），不再打 `/api/convert`；預設 false。前後處理與選版不變。

- 檔案放在 `TAIGI_WORDS_DATA`（預設 `/app/data/taigi-words`，即主機的 `backend/data/taigi-words`）：`base_v1.json`、`base_v5.json`、`base_v6.json`、`words.json`、`overrides.json`、`overrides_v6.json`，選用的 v7 另有 `v7.py` 與 `v7_stat.json`。這些檔都不進程式庫也不進映像（兩者都是公開的），新機器要另外放。
- 換檔要先寫暫存檔再改名；下一次查詢就生效，不用重啟，整段音檔快取也會跟著失效。例外是 v7 的兩個檔，換了要重啟。新檔壞掉時沿用舊的並記一筆錯誤；啟動時就讀不到，台語那一站失敗、照順位換下一家。
- `v7` 看前後文選詞，沒放 `v7.py` 就沒有這一版。實驗用，不可給病人或客戶聽：不能設成 `TTS_*_HANJI_VERSION`，只有內網免金鑰的語音 API 能用 `table=v7` 指定。

- VoxCPM 與 CosyVoice 都只講台語（VoxCPM 的聲音全標 `nan-TW`），送給它們的文字一律查表，不看請求帶的語言；VoxCPM 依 `TTS_VOXCPM_HANJI_VERSION` 選版，整段與串流一致。指定這兩家時，`/v1/audio/speech` 與 `/api/v1/tts/stream` 的文字前處理與快取一律當台語。
- CosyVoice 為台語引擎，依 `TTS_COSYVOICE_HANJI_VERSION` 選版，再向 `/v1/synthesize` 帶 `annotate=none`，避免上游預設詞表二次改寫。
- `/v1/audio/speech` 與 `/api/v1/tts/stream` 都傳遞語言，台語前處理保留字形。備援各自從正規化原文轉換；上一家轉過的文字不會變成另一家或 Edge 的輸入。轉換逾時、HTTP 失敗、錯版或無效回應使該 hop 失敗，照既有專案／部署順位備援，不默默套錯版。
- 整段音檔快取加入語言、轉換 URL 與各引擎版本設定，啟用後不命中舊策略音檔。打 `/api/convert` 時，詞表內容若在同版更新，既有音檔仍依 `TTS_CACHE_TTL_SECONDS` 到期，需立即生效時由維運清除相關 TTS 快取；在 backend 裡查表時，快取鍵用詞表內容的指紋，換檔就失效。

前台與後台透過既有 TTS 入口生效，不新增 UI；Brain 與 chat JSON／SSE 的 `tts_text` 仍提供引擎中立的華語念法（當時尚未確定實際合成／備援引擎），整合方應將它送 Backend TTS 並附 `speech_language=nan`。本地部署需一併更新 backend 與共用映像的 gateway-worker。

### 登入失敗限流（2026-12-14）

`POST /api/v1/auth/login`、`/admin-login`、`/temporary-login`、`/admin-temporary-login` 在驗密碼前逐層原子預留。正式登入使用正規化帳號，臨時登入使用以 locator 查到的臨時帳號 id（查不到取 `invalid`，不從密碼字串推導），識別值使用 SHA-256 前 32 個十六進位字元。帳號名稱超過 150 字元或密碼超過 1024 字元回 422。

預設 300 秒內每個帳號識別與來源的組合上限為 5，來源總上限為 30，正式帳號跨來源上限為 20。持續攻擊可能維持鎖定。`LOGIN_ACCOUNT_LIMIT_EXEMPT_CIDRS` 預設空白，只豁免正式帳號跨來源層。無效憑證保留預留紀錄，成功重設本次適用的帳號及組合計數並釋放來源預留，其他錯誤釋放本次預留。任一層已滿時撤回本次預留，回 429，`detail` 為「嘗試太多次，請稍後再試」，`Retry-After` 取最長等待秒數。

Uvicorn 依 `FORWARDED_ALLOW_IPS` 判定來源，預設只信任本機回環與 172.16 起的 /12 網段。IPv6 依 /64 計數。單一 worker 在記憶體計數，多 worker 共用 Redis，故障時各 worker 降級 30 秒。部署與解鎖方式見[帳號管理手冊](../operations/account-administration.md#登入失敗上鎖)。

### 帳號 API key（2026-10-12）

Backend 支援 `Authorization: Bearer ovk_<key_id>.<secret>`，與 JWT／登入 Cookie 共存，HTTP 與 WebSocket 使用同一帳號驗證。key 對應正式帳號並繼承當下資源授權；保存發行角色與 token version，角色或版本改變、帳號停用時拒絕。資料庫只存 SHA-256，明文只在建立時回傳；期限與撤銷在每次新驗證檢查。

管理 API 為 `GET/POST /api/v1/api-keys` 與 `PATCH/DELETE /api/v1/api-keys/{key_id}`，只接受登入 session。PATCH 修改未撤銷金鑰的到期時間，已到期的金鑰也可更新。管理本人或其他帳號的規則、欄位及回應見 [完整契約](../guides/account-api-keys.md)。推論保留帳號 `user_id`，另帶 `principal_type=api_key` 與 key ID；管理列表保留每把 key 的驗證次數及最後使用時間。此機制不開放內部服務 token 路徑。

**跨網域（2026-10-14）**：`CORS_ALLOWED_ORIGINS`（逗號分隔的完整來源，或 `*`；留空不開放）列出的網站，瀏覽器前端可以直接帶 API key 呼叫。CORS 在 auth middleware 裡處理：帶 `Access-Control-Request-Method` 的 preflight 在驗證之前回 204，實際回應與 401／403／429 錯誤都補上 `Access-Control-Allow-Origin`（回請求的 Origin）、`Allow-Headers: Authorization, Content-Type, X-Embed-Key`、`Expose-Headers`（`X-TTS-Provider` 等）。不送 `Allow-Credentials`，跨網域只能靠 Authorization 或 X-Embed-Key，別的網站借不到使用者已登入的後台 Cookie。Embed key 的回應已帶自己的 CORS（金鑰白名單）時不覆蓋，部署清單也不會擋掉 Embed key 允許的網域。

**來源紀錄**：每個帶外部 Origin 的請求（preflight 與自己網域除外）依「來源 × 主體（`api_key`／`embed_key`／`user`／`anonymous`）× 主體 ID」彙總寫入 Auth DB `request_origins`（migration 21），記第一次／最後一次時間、最後路徑與次數；不設外鍵，key 撤銷後紀錄仍在。寫入在回應送出後於背景進行，不拖慢回應（串流的第一個位元組不等它）。ROOT 以 `GET /api/v1/admin/request-origins?limit=` 查詢。

**限流**：每把帳號 API key 每分鐘最多 `API_KEY_RATE_LIMIT_PER_MINUTE`（預設 300，0 不限）個請求，超過回 429 與 `Retry-After`。計數掛在 API key 驗證上，60 秒滑動視窗；登入 session 與免驗證的公開路由（`GET /api/v1/characters` 等）不計。單一 process 時計數放記憶體、重啟歸零；`BACKEND_WORKERS` 大於 1 時放 Redis，各 process 共用。Embed key 沿用自己的每分鐘與每日額度。OpenAPI 由 `app/openapi.py` 在每個 `AccountBearer` 操作補上 429（`SessionBearer` 的 `/api/v1/api-keys` 與公開路由不補）。

**OpenAPI 合併**：`/openapi.json` 由 Backend 路由與 Brain 的 `/brain/openapi.json` 合併；同一操作的欄位以 Backend 為準，`responses` 逐個狀態碼合併（保留 Brain 的 422 等，Backend 宣告的同碼蓋過）。代理路由在 `app/brain_proxy.py` 的 `_BRAIN_ROUTE_DEFS` 宣告：`POST /api/v1/chat/stream` 的 200 只列 `text/event-stream`；需要專案的路由（`_PROJECT_SCOPED_PREFIXES`）列出 404（專案不存在或看不到）與 422（沒帶 `project_id`，或 query 與 body 不一致；在 Brain 的欄位驗證之前由代理層回應）。

**看得到但不能改的專案回 403**：Brain 代理路徑需要專案編輯權（刪對話、改知識庫等）而帳號只有讀取授權時回 403；看不到的專案仍回 404，不洩漏存在與否。

**共用技能在後台唯讀，只有 ROOT 能開關**：共用技能套用到所有專案，正式環境的 `brain/skills` 是唯讀掛載，內容只能改 repo 再部署。`/api/v1/skills` 底下會寫入的請求（`PUT …/files`、`PATCH …/toggle`、`DELETE`、`POST /api/v1/skills`）除了專案編輯權，還要明確指向專案範圍才照專案規則放行：query 只能有一個 `scope=project`；建立技能看 body，必須是 JSON 物件且 `"scope": "project"`（不論 `Content-Type`，因為 Brain 沒帶也照 JSON 解析），body 的 `project_id` 必須與授權的專案相同，否則 422。其餘（沒寫、寫錯、重複的範圍）一律當成共用技能：Brain 沒收到範圍時建立預設共用、其他路由在專案沒有同名技能時會落到共用技能。共用技能的改檔案、刪除、建立對所有人（含 ROOT）回 403；`PATCH …/toggle` 只放行 ROOT 帳號（session 或 ROOT 的 API key），其他帳號與 Embed key 回 403。`POST /api/v1/skills/reload` 只重讀磁碟、不改內容，維持專案編輯權。讀取（`GET …/files`）照專案讀取權，共用技能也要帶 `project_id`。技能 ID（路徑第二段與建立時 body 的 `skill_id`）必須符合 `^[A-Za-z_][A-Za-z0-9_]{0,63}$`，否則 422，與 Brain 相同。判斷在 `app/skill_write_guard.py` 的 `skill_request_refusal`，`app/brain_proxy.py` 於讀完 body（受大小上限保護）之後、送往 Brain 之前呼叫。

**轉送的路徑與 query 必須與授權看到的一致**：所有授權判斷都用解碼過一次的路徑；轉給 Brain 前以 `urllib.parse.quote(path, safe="/")` 重新編碼，Brain 解碼一次後拿到同一個字串，殘留的 `%xx`、`?`、`#` 都是字面字元，不會變成另一條路徑或另一組 query。`.`、`..` 片段仍回 404（httpx 會先把它們正規化掉）。query 取 ASGI `query_string` 原文（與 `request.query_params` 同一份）。具名路由的 Brain 路徑、`FailClosedAuthMiddleware` 的公開路徑判斷、catch-all 是否需要登入、Embed key 的路徑檢查，都看 ASGI 的 `path`，不用由字串重組再切開的 `request.url.path`。`tests/api/test_brain_proxy_wire.py` 以真的 uvicorn 跑 Backend 與假 Brain，檢查 Brain 實際收到的路徑。

**授權的專案就是 Brain 用的專案**：代理先讀 body（受 `BRAIN_PROXY_MAX_BODY_BYTES` 上限保護，超過回 413），再決定專案。專案來源包括 query 的每一個 `project_id`、body 最上層與 `message` 裡的 `project_id`；body 不論 `Content-Type`，只要是 JSON 物件就解析（Brain 也是）。query 的 `project_id` 空白或多個值不一致、body 的 `project_id` 不是字串、或各來源不一致，一律 422。授權後，需要專案的路徑轉給 Brain 時只帶授權過的正規化專案 ID：query 的 `project_id` 全部換成這一個，JSON body 最上層一律寫入（`message` 裡有寫的也覆蓋），並放在可信標頭 `X-OpenVMan-Project-ID`。呼叫端的 `X-Brain-*` 標頭一律不轉（Brain 曾把 `X-Brain-Project` 當專案備援）。Embed key 用同一個值檢查綁定。公開的 `/api/v1/health` 只放行 GET／HEAD／OPTIONS，其他方法要登入。

### 1.2 對外客服權限

專案授權包含「讀」，另有獨立的「改知識庫與人設」及「改其他設定」。任何一種寫入權都包含該專案的讀取權。專案刪除、資源指派、模型供應商與共用技能仍受各入口原有的管理層級約束。

#### 正式帳號建立預設

| 預設 | 角色與帳號管理 | 專案範圍 | 網路搜尋 | AI 整理排版 |
| --- | --- | --- | --- | --- |
| 創智研發（`rd`） | `admin`，開啟管理廠商帳號 | 沿用管理員資源範圍 | 開啟 | 沿用管理員權限 |
| BD（`bd`） | `user`，無帳號管理權 | 只授權選取的專案，可先留空 | 開啟 | 關閉 |
| 廠商編輯（`vendor_editor`） | `user`，無帳號管理權 | 須填所屬廠商及至少一個相符的專案 | 關閉 | 關閉 |

三種預設都可進後台。BD、廠商編輯為各選取專案設定 `edit_knowledge: true`、`edit_settings: false`。ROOT 可管理所有專案、授予帳號管理旗標及調整角色，創智研發預設也因此只有 ROOT 能套用。授權以建立當下選取的專案為準，後續新增專案須另行授權。廠商名稱去除前後空白後比對。正式廠商帳號只取得明確授權且名稱相符的專案，歸屬變動後每次存取重新比對。既有具編輯權的專案授權遷移為兩種寫入皆可。

- `GET /api/v1/admin/account-presets` 供 ROOT 或有帳號管理旗標的 admin 使用。回傳陣列，每個項目含 `key`、`label`、`description`、`requires_vendor_name`、`requires_projects`。`requires_vendor_name` 只對廠商編輯為 `true`。BD 與廠商編輯的 `requires_projects` 為 `true` 以顯示專案選擇，BD 可留空。
- `POST /api/v1/users` 可加選填 `preset` 與 `project_ids`。套用預設時由 Backend 設定角色、旗標及授權，帳號與專案授權寫入同一交易。省略 `preset` 時沿用既有自訂欄位，可在 `access.web_search_access` 設定網路搜尋。
- 帳號管理回應的 `preset` 與 `preset_label` 依目前角色、旗標及授權推導。未符合任一組合時兩欄為 `null`，後台顯示「自訂」。
- 新建帳號的 `web_search_access` 預設為 `false`，套用預設時依表設定。對有資源權限編輯權的正式帳號，可用 `PUT /api/v1/users/{id}/access` 單獨送 `web_search_access`，現有授權與登入預設值照原資料保留。`POST /api/v1/temporary-accounts/batches` 同樣可指定 `web_search_access`，由該批帳號共用。Auth DB migration 29 加入 `users.web_search_access` 與 `embed_keys.web_search_access`，既有內部帳號及嵌入金鑰開啟，既有廠商帳號關閉。

#### 專案權限

| 操作 | 所需專案權限 |
| --- | --- |
| 知識庫與問答、文件匯入及人設寫入 | 改知識庫與人設 |
| 更新語言分流與回答秒數（`PUT /api/v1/knowledge/settings`） | 改知識庫與人設 |
| 讀取記憶與知識圖譜擴展開關（`GET /api/v1/knowledge/settings`） | 讀 |
| 更新記憶與知識圖譜擴展開關（`PATCH /api/v1/knowledge/features`） | 改其他設定 |
| 技能、工具、記憶、工作區其他設定、專案資源政策與指派 | 改其他設定，另遵守各入口既有的管理層級 |
| 對話清單、單段歷史、匯出及對話測試 | 讀 |
| 對話單筆與批次刪除 | 改其他設定 |

內部帳號的共用工作區文件 API 依目標路徑判定，`knowledge/`、`raw/` 及人設的 `SOUL.md`、`IDENTITY.md`、`AGENTS.md`、`TOOLS.md` 使用「改知識庫與人設」。`MEMORY.md`、保護規則 `GUARDRAILS.md` 與其他工作區路徑使用「改其他設定」。移動時一併檢查來源與目的，Brain 以實際解析的路徑複核 Backend 授權。正式廠商帳號不得取得「改其他設定」。有資源上限的管理員只可列出與管理落在上限內的廠商帳號。

#### 廠商後台四頁與 API 授權

依《Vman 對外客服整合評估》4-6 ⑤ #5 與「共通：廠商帳號的後台框架」，桌面和手機只顯示下列四頁。直接開啟隱藏頁及知識庫圖譜顯示「沒有權限」。選專案時只列明確授權且歸屬相符的專案。

| 頁面 | 網址 | 廠商可用範圍 |
| --- | --- | --- |
| 知識庫 | `/admin/knowledge` | 文件、快速回覆、所有題目、回答語言與長度。文件與匯入限該專案知識庫 |
| 角色管理 | `/admin/personas` | 切換該專案既有人設，以表格模式瀏覽或儲存「個性與說話方式」（`SOUL.md`）、「工作規則」（`AGENTS.md`）與回覆字數（即知識庫的回答長度）；頁面下方灰底唯讀顯示保護規則 |
| 對話測試 | `/admin/chat` | 文字測試、快速問題及對話歷史 |
| 對話紀錄 | `/admin/sessions` | 清單、單段歷史及匯出 |

廠商帳號用帳密登入後也可以使用前台對話，範圍是授權給它的專案、人物、聲音與背景；前台會打的路徑列在 `app/auth/frontend_access.py`，與壓測帳號共用。代發的 API 金鑰不含前台的路徑（語音合成、辨識等），只有上表四頁的端點。前台的回應不帶內部資訊：語音備援原因（`X-TTS-Fallback-Reason`）、鏡頭模型名稱、資源指派者都拿掉，`/me/capabilities` 不開放；鏡頭觸發的回答跟一般對話一樣帶 `X-OpenVMan-Vendor`，只能查知識庫。

Backend 依憑證所屬帳號判斷廠商身分，登入 session 與代發 API 金鑰共用上表四頁的 HTTP 路由及方法允許清單。隱藏功能及通用工作區文件 API 回 403。允許的專案端點仍需查核專案讀取或寫入權，未獲授權的專案回 404。

- 人設清單 `GET /api/v1/personas?project_id=…` 只回角色代號、名稱與預設狀態。`GET /api/v1/personas/soul?project_id=…&persona_id=…` 回 `{content, content_hash}`，`PUT /api/v1/personas/soul` 接受 `{project_id, persona_id, content, base_hash?}`，成功回 `{status: "ok", content_hash}`。帶 `base_hash`（載入時的 `content_hash`；檔案還不存在時是空字串的雜湊）且檔案已被改過時回 409，不帶則照舊覆寫。後者需「改知識庫與人設」。預設人設對應工作區根目錄 `SOUL.md`，其餘對應 `personas/<persona_id>/SOUL.md`。指定人設沒有自己的檔案時回 404。角色建立、複製、刪除及虛擬人綁定由內部人員處理。
- `GET`／`PUT /api/v1/personas/agents` 的欄位與權限和 `soul` 相同，對應 `AGENTS.md`。角色有自己的 `SOUL.md` 但還沒有 `AGENTS.md` 時，讀取回 404、儲存會建立該角色自己的 `AGENTS.md`。
- 保護規則 `GET /api/v1/personas/guardrails?project_id=…` 回 `{content, template, linked, max_chars, content_hash}`，只需讀取權，廠商編輯與唯讀都可讀。`content` 是專案目前的內容，沒設定或檔案是符號連結／硬連結時為空字串（`linked` 為 true，AI 也不採用）；`template` 是建議內容；`max_chars` 是寫入上限（5000 字）；`content_hash` 存檔時當 `base_hash` 帶回，別處改過就回 409；檔案還不存在時是空字串的雜湊，兩個人同時第一次建立也只有先存的成功。廠商沒有任何寫入保護規則的路由：`/personas/guardrails` 只有 GET，工作區文件 API 對廠商一律 403。內部帳號以 `PUT /api/v1/knowledge/document`（`path: "GUARDRAILS.md"`）修改，需要「改其他設定」，Brain 以實際路徑複核；超過 5000 字回 400，檔案是連結時回 409。
- 人設 API（`soul`、`agents`）對廠商拒絕符號連結與硬連結；內部帳號照一般工作區規則解析，但解析後必須仍是角色的 `SOUL.md`／`AGENTS.md`（不能經由連結寫到保護規則或記憶）。沒有 `SOUL.md` 的孤立角色資料夾讀寫都回 404。
- `PUT /api/v1/knowledge/settings` 的 `language_routes` 與 `reply_seconds` 都可省略，省略的欄位保留原值；角色管理頁只送 `reply_seconds`。
- 知識庫檔案使用 `/api/v1/knowledge/base/document`（GET、PUT、DELETE）、`/base/document/meta`（PATCH）、`/base/directory`（POST、DELETE）及 `/base/move`（POST），沿用原文件操作的欄位。Backend 與 Brain 都拒絕前後帶空白的路徑。Backend 檢查路徑在 `knowledge/` 下，Brain 複核實際位置並拒絕符號連結與硬連結。清單、快速回覆、圖片、上傳與匯入也依專案及各自目錄限制。圖譜、重建索引、清理未用圖片及 AI 整理排版屬內部功能。
- Backend 轉送前移除客戶端提供的 `X-OpenVMan-*`，以已驗證的帳號身分加上可信廠商標頭。Brain 路由仍以伺服器內部權杖驗證。
- `GET /api/v1/projects` 對所有帳號（含內部帳號）回傳各專案的 `can_edit_knowledge` 與 `can_edit_features`，角色管理頁據此決定欄位與保護規則能不能改。所有寫入仍由 Backend 即時查核。

`PATCH /api/v1/knowledge/features` 只接受布林開關 `memory_enabled`、`graph_enabled`、`no_answer_judge_enabled`、`links_only_when_specific`，可只更新一項。Backend 先驗證目標專案及「改其他設定」權限，再自行產生 `X-OpenVMan-Project-Writes: edit_settings`，由 Brain 複核。廠商登入及代發金鑰都適用相同限制。`PUT /api/v1/knowledge/settings` 仍只更新語言分流與回答秒數。`GET /api/v1/projects` 的各專案摘要以 `can_edit_features` 反映當前帳號是否可更新開關。

#### 廠商 API 回應欄位

| 回應範圍 | 廠商回應須排除的欄位 |
| --- | --- |
| 專案摘要與明細 | `project_root`、`has_session_db`、`has_lancedb` 等伺服器位置、儲存細節與其他廠商歸屬 |
| 帳號與金鑰 | 密碼及雜湊、金鑰明文與雜湊、其他帳號、內部稽核、帳號管理旗標、委派關係與自身帳號回應的 `web_search_access` |
| 人設、工作區、知識庫 | 屬於隱藏功能的檔案清單、路徑、內容與中繼資料，包含 `TOOLS.md`、`MEMORY.md`、`IDENTITY.md` 與 `.learnings/`，以及內部絕對路徑（`AGENTS.md` 只經人設 API 提供，保護規則只提供內容） |
| 對話、匯出、串流、設定與錯誤 | 系統提示詞、模型供應商憑證、內部位址、技術除錯資料、呼叫堆疊與隱藏功能的設定值 |

- HTTP chat 與 SSE 提供廠商 `search_knowledge` 和 `get_document`，後者使用與文件 API 相同的目錄、空白及連結檢查。即時對話提供 `search_knowledge`。帳號及全站工具開關均允許時，才額外提供網路工具 `search_web` 與 `read_web_page`。廠商回合停用長期記憶檢索、Wiki 發布、技能、圖譜和 A2A 工具。
- WebSocket 依握手驗證的帳號判斷廠商身分，先驗證 `client_init` 的專案授權，再附上 `X-OpenVMan-Vendor: 1` 及網路搜尋權限標頭連線至 Brain。Brain 轉送語音、文字、轉錄和停止音訊事件，省略搜尋引用與決策診斷事件，並將 `server_error` 轉成固定的對話失敗訊息。
- 知識庫文件與 raw 上傳處理失敗時，保留 HTTP 狀態碼。廠商收到固定的上傳失敗或權限訊息，轉檔例外、上游網址與暫存路徑只供內部診斷。

三個月對話查詢窗、軟刪除、歡迎詞與強制載入根目錄 `AGENTS.md` 另行交付。

### 2. 連線與 Session 管理 (Session Management)
伺服器必須在記憶體中維護一個 Session Map，管理所有活躍的機台連線。
```javascript
// 概念範例 (Node.js)
const activeSessions = new Map();
// Key: client_id (e.g., 'kiosk_01')
// Value: { socket: WebSocket, llmStream: StreamController, audioQueue: Array }

wss.on('connection', (ws) => {
  ws.on('message', (message) => {
    const data = JSON.parse(message);
    if (data.event === 'client_init') {
      activeSessions.set(data.client, { socket: ws, isGenerating: false });
    }
    // 處理 user_speak 與 client_interrupt
  });
});

```
> **實作現況**：Session 管理尚未實作 WebSocket 層，目前由 Brain 端以 in-memory dict 管理 LLM 對話 session。

### 3. 訊息處理層 (Message Handling Layer)

後端不能只是單純的 WebSocket relay。必須參考 OpenClaw 的外圍編排思路，在 Backend 內建立一層輕量 message layer，負責把「前端事件」轉成「可被大腦層與 TTS 層消化的任務」。

**職責至少包含**：
1. **事件正規化**：將 `client_init`、`user_speak`、`client_interrupt` 統一轉為內部 message envelope。
2. **排程與去重**：同一個 `client_id` 在同一時間只允許一條主回應管線；重複封包需以 `message_id` 去重。
3. **狀態同步**：維護 `idle` / `thinking` / `speaking` / `interrupting` / `error` 狀態，避免前後端認知不一致。
4. **ACK 與追蹤**：所有進入後端的事件都應產生 trace id / session id，方便串接日誌與 metrics。
5. **錯誤封裝**：將大腦層、TTS 層、網路層錯誤統一轉成 `server_error`。

```javascript
const messageEnvelope = {
  trace_id: crypto.randomUUID(),
  session_id: currentSessionId,
  client_id: data.client_id,
  event: data.event,
  payload: data,
  received_at: Date.now()
};
```
> **實作現況**：目前以 FastAPI Pydantic model 實作 message envelope，trace_id / session_id 由 `uuid.uuid4()` 產生。

### 4. LLM 串流與句讀切分 (LLM Streaming & Chunking)

為了達到超低延遲，**絕對不能**等 LLM 整段話生成完才去轉 TTS。必須實作「標點符號截斷 (Punctuation Chunking)」的非同步管線 (Pipeline)。

1. **開啟 LLM 串流**：設定 LLM (如 OpenAI, Claude 或本地端 VLLM) 為 `stream: true`。
2. **文字緩衝區 (Text Buffer)**：接收 LLM 吐出的 token。
3. **觸發條件**：當緩衝區遇到標點符號（如 `，`、`。`、`？`、`！`）時，立即將這段完整的短句截斷，並丟給下一關 (TTS 模組)，同時清空緩衝區繼續接收後續 Token。

### 5. TTS 與音訊生成 (TTS & Audio Generation)

每一段生成的文字，必須產生「音頻 (Audio Buffer)」。嘴型由前端 DINet AI 根據音訊即時生成，無需後端提供 viseme 資料。

**備援方案 B：AWS Polly / GCP TTS**

公司現況沒有 Azure，因此雲端備援應落在 **AWS** 或 **GCP**：
* AWS 可作為快速 fallback provider。
* GCP 可用於通用朗讀或某些營運工具語音。
* 雲端備援主要用途是保服務不中斷，不作為品牌語音主體。

**不建議方案：Edge-TTS**

Edge-TTS 雖可快速驗證流程，但在此專案的需求下不適合作為正式方案：
* 台灣中文口音一致性不足。
* 語氣、停頓與商業場景穩定性不夠。
* 後續做品牌化語音體驗時可控性較差。

**補充：離線或私有備援**

* 若主自建 TTS pipeline 失敗，可切換到第二組推理節點或第二個 speaker index。
* 若雲端 provider 失敗，可在 AWS / GCP 之間切換。

### 6. Provider 與 Key Fallback 機制 (Provider / Key Fallback)

後端雖然主要調大腦層與 TTS 層，但對外部依賴仍要有 fallback 思維，尤其是 TTS。

**最低要求**：
1. **自建 TTS 節點 fallback**：先切同叢集不同節點，再切不同 speaker index。
2. **雲端 provider fallback**：自建失敗時切 AWS，再切 GCP（或依成本反過來）。
3. **同供應商多 key fallback**：雲端 provider 仍需多把 key 輪替與失敗切換。
4. **明確錯誤分類**：`401/403` 視為 key 問題、`429` 視為限流、`5xx` 視為節點或服務異常。
5. **降級順序固定**：先切 node，再切 speaker profile，再切 provider。

```javascript
async function synthesizeWithFallback(text, session) {
  for (const target of ttsTargets) {
    try {
      return await ttsProviderRouter(target, text, session.voice);
    } catch (error) {
      markTargetFailure(target, error);
      if (!isRetryable(error)) continue;
    }
  }
  throw new Error("All TTS targets failed");
}
```
> **實作現況**：以 Python `TTSRouterService` 實作 fallback chain（IndexTTS → VoxCPM → CosyVoice → Gemini → GCP → AWS → Edge-TTS），端點為 `POST /v1/audio/speech`；IndexTTS 與 Gemini 串流走 `POST /api/v1/tts/stream`，VoxCPM 與 CosyVoice 則由同一路徑回傳完整 MP3。第二台 IndexTTS（`indextts-nurse`，見 6.3）不在這條鏈裡，只有被指名時才用。
>
> Gemini TTS 的路線（`gemini_tts_adapter.py`）：專案綁了自己的 Gemini 金鑰時一律用它直連 Google（`streamGenerateContent?alt=sse`／`generateContent`，24 kHz PCM，模型 `TTS_GEMINI_MODEL`）；其餘看路線。`direct` 用本系統的共用 Gemini 金鑰（後台 API 金鑰或 `GEMINI_API_KEY`）直連，沒有金鑰時 Gemini 不在可用引擎內；`relay` 打 `TTS_GEMINI_URL` 的 `/api/tts`（串流帶 `stream: true`）。路線由 ROOT 在 `PUT /api/v1/settings/model-providers` 帶 `tts_gemini_route`（`direct`／`relay`）存進 Auth DB `system_settings`，`GET` 回 `tts_gemini`（`route`、`saved`、`default_route`、`relay_configured`、`direct_available`）。存檔時以「這次存完之後」的狀態檢查選的路線能不能用：沒設 `TTS_GEMINI_URL` 選 `relay`、或存完沒有共用 Gemini 金鑰（含同一次清除金鑰）選 `direct`，回 422 並附白話說明。模型、金鑰、路線與稽核紀錄在同一個 SQLite 交易寫入，提交後才更新快取。每個 worker 快取 3 秒，沒存過照 `TTS_GEMINI_ROUTE`（預設 `direct`）；讀設定失敗時沿用上次讀到的路線（不當成沒設定），存檔前已開始的讀取不會把舊值寫回快取。adapter 的可用判斷與聲音目錄（`GET /api/v1/tts/providers` 的完整型錄）用同一條規則：目前路線跑不動就不列 Gemini。`/v1/audio/speech` 的音訊快取鍵含實際生效的路線（專案自己的金鑰一律算 `direct`），切換路線後不會拿到另一條路線合成或備援的快取。直連 Google 的錯誤只保留狀態碼與認得的 Google 錯誤代碼（不含上游本文、金鑰或標頭），依此分類為認證（401、403，或 400 且 `API_KEY_INVALID`）、限流（429）、參數（400）、上游故障（5xx）；`/api/v1/tts/stream` 直連在送出音訊前失敗時，限流回 429、上游故障回 503、逾時回 504，認證與其他問題回 502（不把 Google 的 401／403 原樣回給前端）。直連的 `upstream_attempt` host 記 `generativelanguage.googleapis.com`，用量的 `credential_source` 記 `shared` 或 `project`。聲音固定為 Google 的 30 個預設聲音（預設 `Kore`），任一條路線可用就登錄成聲音資源（專案自己的金鑰永遠直連，要選得到聲音），切換路線不改變已登錄的聲音。
>
> `POST /api/v1/tts/stream` 的選填 `format`：省略或 `""` 時照引擎原樣回傳（Gemini `audio/l16;rate=24000;channels=1`、VoxCPM／IndexTTS WAV、Edge／CosyVoice MP3），前台虛擬人依賴此行為；`"pcm16k"` 時所有路徑（含台語分流、VoxCPM 失敗退回、IndexTTS 代理、Edge 串流與整段合成）都經 `app/tts_pcm.py` 轉成串流的 16 kHz mono s16le raw PCM，`Content-Type: audio/l16;rate=16000;channels=1`；其他值回 422。判斷順序為先看內容是否為 `RIFF`／`RF64` WAV（逐 chunk 解析，未知長度讀到串流結束），再看 `audio/l16`／`audio/pcm`（視為 16-bit LE），其餘交給 ffmpeg 子程序（`-i pipe:0 -f s16le -ac 1 -ar 16000 pipe:1`）邊收邊解碼。VoxCPM 串流在 `pcm16k` 時帶 `sample_rate=16000`，由節點直接輸出 16 kHz WAV（節點回 422 則不帶重送、改由我們轉換）。程序內重採樣為有狀態 polyphase FIR，以 numpy 向量化計算（1 秒 24 kHz 音訊約 2 ms CPU），在執行緒中計算不佔 event loop；不支援的 WAV 編碼（μ-law、ADPCM 等）改走 ffmpeg。
>
> 專案語音讀法表（`TTS_SPOKEN.md`）：`/v1/audio/speech` 與 `/api/v1/tts/stream` 在送往任何 TTS 引擎前，皆會以 `project_id` 向 Brain `GET /brain/internal/tts-spoken` 取得 `TTS_SPOKEN.md`（Backend 快取 60 秒），依長詞優先與 ASCII 詞界匹配替換念法，畫面與對話紀錄保留原文。對要改寫數字的引擎（`indextts`、`indextts-nurse`），已替換片段原樣保留，只有其餘片段改寫數字並轉簡體，型號讀法裡的空白與數字才不會被破壞。`/v1/audio/speech` 的快取鍵帶入讀法表 `version`；無專案或未設定 `GATEWAY_INTERNAL_TOKEN` 時略過替換，查詢失敗時沿用上次成功取到的表（10 秒後重試）；從未取到過（`version=None`）才照原文合成並略過讀音快取寫入。

#### 6.1 VoxCPM360 外部節點

Backend 透過 CastAgent 相容介面整合 VoxCPM360：`GET /api/v1/health` 探測狀態（推論 worker 死掉時回 503 `worker_dead`；`/api/v1/tts/health` 此時仍回 ok，不能用來判斷）、`GET /api/v1/tts/voices` 同步可用聲線，並以 `POST /api/v1/tts/synthesize` 傳送 JSON 的 `text` 和 `voice_id`。即時串流（`/api/v1/synthesize/stream`）另帶 `queue`（`TTS_VOXCPM_STREAM_QUEUE`，預設 `reject`）：節點滿載時立刻回 429，Backend 隔 `TTS_VOXCPM_BUSY_RETRY_SECONDS`（預設 0.5 秒）重試最多 `TTS_VOXCPM_BUSY_RETRIES`（預設 0，即不重試）次，仍滿或會超過首音上限才換下一家，不在節點排隊等到首音逾時；設 `wait` 恢復排隊。整段合成依節點預設排隊，成功時回傳 `audio/mpeg`，並可用 `X-Request-ID` 標示請求。

連線由 `TTS_VOXCPM_URL` 啟用；若上游設定 `TTS_API_KEY`，Backend 必須以 `TTS_VOXCPM_API_KEY` 傳送 Bearer token。`TTS_VOXCPM_DEFAULT_VOICE` 可覆寫預設聲線。金鑰不得放入 URL 或健康狀態回應；Backend 將 `400/422`、`401/403`、`429` 與 `5xx` 分別歸類為請求、驗證、限流與 provider 不可用，供有界 fallback 與監控使用。

- 全站語速由 `TTS_VOXCPM_SPEED` 設定，範圍為 0.5～2.0，預設 1.0。串流表單一律送字串 `speed`。整段合成僅在語速偏離預設時送 JSON 數值 `speed`。
- VoxCPM 整段與串流合成都以請求的專案取得 `TTS_PRONUNCIATION.md`。送給台語詞表服務之前，將符合的原文換成 `{詞|台羅}`，長詞優先，保留已有的半形或全形括號片段。標記只用在這一站，其他引擎、備援、顯示文字與對話紀錄都使用原文。無專案或讀音表查詢失敗時照原文合成。
- Backend 對專案讀音表快取 60 秒。可能走 VoxCPM 的整段請求（明確指定、台語備援或自動鏈）在音檔快取鍵加上讀音表版本及非預設語速，並用同一份讀音表合成。讀音表查詢失敗的請求會略過音檔快取，確定不會走 VoxCPM 的請求則沿用原來的鍵。

#### 6.2 CosyVoice3 外部節點（臺灣台語）

同樣的 CastAgent 相容介面，差別在端點直接掛在 `/v1` 之下：`GET /v1/health`、`GET /v1/voices`、`POST /v1/synthesize`。傳送 `text`、`voice_id` 與固定的 `format: "mp3"`，成功時回傳 `audio/mpeg`。

輸入華語中文即可，**不需要先轉成台文**——漢字轉換在服務端完成。回應標頭 `X-Model-Version`、`X-Spoken-Text`（實際唸出的台文）與 `X-Unfixable`（仍會念錯的字）會記入 `raw_metadata`，發音有問題時用來分辨是漢字轉換錯還是模型念錯；非 ASCII 的標頭值由服務端 percent-encode。

連線由 `TTS_COSYVOICE_URL` 啟用，`/voices` 與 `/synthesize` 都需要 `TTS_COSYVOICE_API_KEY` 的 Bearer token（與 VoxCPM360 不同，後者的 `/voices` 不驗證）。`TTS_COSYVOICE_DEFAULT_VOICE` 可覆寫預設聲線，`TTS_COSYVOICE_EXCLUDED_VOICES` 濾掉不想出現在選單的 voice_id。錯誤碼歸類與 VoxCPM360 相同。

服務端的串流端點用自訂的 JSON-line＋WAV chunk 格式，與本服務的 PCM 串流不相容，因此 CosyVoice 只走整段合成；`POST /api/v1/tts/stream` 指名 `provider=cosyvoice` 時會直接回完整 MP3，不落入 IndexTTS／Edge-TTS 的串流 fallback——那會把台語請求默默換成華語音色。只要這次用的是 CosyVoice 或 VoxCPM，不管請求有沒有帶語言，兩個台語引擎都互為備援：CosyVoice 失敗先換 VoxCPM、VoxCPM 失敗先換 CosyVoice，聲音依 `voxcpm2-cosy-<id>` ↔ `<id>` 對應成同一個人（對不到用該引擎預設；專案限制了聲音則只能換到清單裡那家的聲音），都失敗再退 IndexTTS 的部署預設角色（hayley，同一位、念華語），IndexTTS 也失敗才退 Edge；partners 的順序就是專案 `tts_engine_order`，沒設則用 `TTS_TAIWANESE_FALLBACK_ORDER`（預設 `cosyvoice,voxcpm,indextts`）；跳過正在用的那家與 Edge，沒列的不試。`service.synthesize(partners=...)` 實作，fallback hop 一樣記進指標；任何引擎回零長度或只有 WAV 檔頭（44 bytes）的音訊視為失敗（`EmptyAudioError`），擋 IndexTTS 停機時的 200 空檔。

**只念一半的處理**：引擎偶爾念到一半就停，照樣回 200。`providers/cosyvoice_segments.py` 先把超過 80 字的文字在句末或換行切開（單句太長就切在逗號）、逐段送出，再拿回應的 `X-Duration-Sec` 核對每段：每個音節少於 0.24 秒就當作沒念完（漢字、外文單字各算一個，數字結尾的零合算一個），沒有聲音內容也算；不帶種子重念，每段最多再試 2 次，各段與重念共用這一站的時間額度。仍然太短或時間不夠時這一站算失敗，由備援念完整句，不進快取，也不讓引擎進入冷卻。每次太短都記 `cosyvoice_truncated`（只有字數與秒數，沒有文字）。只少最後幾個字的情況抓不到；回應沒帶秒數時不檢查。

#### 6.3 第二台 IndexTTS（`indextts-nurse`）

另一台跑同一套 index-tts-vllm 的節點，以獨立引擎 `indextts-nurse`（顯示名稱「IndexTTS（nurse24h）」）接入，與 `TTS_INDEXTTS_URL` 那台並存、互不影響。由 `TTS_INDEXTTS_NURSE_URL` 啟用，留空時引擎不出現在 `/api/v1/tts/providers`、不同步聲音、健康檢查回 `disabled`；`TTS_INDEXTTS_NURSE_DEFAULT_CHARACTER`（預設 `hayley`，空字串也當 `hayley`）是沒指定聲音時用的角色。介面與主要那台相同：`GET /audio/voices` 列聲音（`{名稱: [參考音檔…]}`）、`POST /tts` 整段合成、`POST /tts_stream` 串流，皆送 `{text, character}`、回 16 kHz mono WAV；健康檢查打 `GET /health`（這台沒有 `/health/ready`），結果放在 `/health` 的 `index-tts-nurse`。這台不驗證，Backend 不對它送 `X-Internal-Token`。

- 聲音 ID：兩台都有 `hayley` 這類同名聲音，資源表以 `resource_id` 為鍵，所以這台的聲音登錄成 `indextts-nurse:<名稱>`，metadata 帶 `provider: indextts-nurse` 與 `runtime_key: <名稱>`；選單、授權、專案清單都用加前綴的 ID，送上游前由 `resolve_tts_voice` 換回原名稱。顯示名稱照 `VOICE_SPEAKERS` 規則（`indextts-nurse:hayley` 顯示 `Hayley`）。
- 只在被指名時使用：請求帶 `provider: indextts-nurse`、帳號或專案預設聲音是這台的聲音、或專案 `tts_engine_order` 明確列了它。它不在部署預設的備援鏈（`TTSRouterService.build_chain()` 不帶順位時排除 `OPT_IN_PROVIDERS`），也不在 `TTS_TAIWANESE_FALLBACK_ORDER` 的預設值裡；別的引擎失敗不會換到它。國語、英文的 IndexTTS 自動換台（VH-384）只換到主要那台，帳號預設已是這台的聲音時照用不換。
- 失敗處理同其他指名的引擎：`/api/v1/tts/stream` 代理失敗時往下退 Edge 串流（專案允許時），`/v1/audio/speech` 失敗退 Edge 並標 `X-TTS-Fallback`。
- 快取：`/v1/audio/speech` 的快取 key 含 provider，兩台同名聲音各存一份，不會互相命中。

<!-- >>> 上游逾時與斷路器（TTS／ASR／Brain proxy） -->
#### 6.4 上游逾時、鏈期限與斷路器（2026-10-30）

每個外部節點的等待都分成「連線」與「整站預算」，整條備援鏈另有期限；節點、主機、結果、耗時與 request id 都記一行 `upstream_attempt`。程式在 `backend/app/upstream_guard.py`（預算、期限、斷路器、紀錄）與 `backend/app/upstream_probe.py`（背景健康探測），設定都在 `config.py` 的「上游逾時、鏈期限與斷路器」區塊。環境變數全部選填，下表是預設值與理由。

**預算公式**：節點預算 = base + 每單位 × 長度，封頂 max。TTS 的長度是字數，ASR 是音訊秒數。鏈期限 = 節點預算 × chain factor（封頂 chain max）；TTS 另外保留 Edge 尾段，前面的站用不到。每一站的預算是「自己的預算」與「鏈剩下的時間」取小；剩不到 0.5 秒（或節點預算的四分之一）就不開這一站，記 `skipped_deadline`。

| 變數 | 預設 | 理由 |
|------|------|------|
| `TTS_CONNECT_TIMEOUT_SECONDS` | 2 | 內網／同機房節點連線毫秒等級；連不上不該等 10 秒以上 |
| `TTS_NODE_BASE_SECONDS` | 10 | VoxCPM 一句（約 30 字）實測約 4 秒，留約 3 倍給 GPU 排隊 |
| `TTS_NODE_PER_CHAR_SECONDS` | 0.1 | 31 字 10 步實測 3.2 秒（約 0.1 秒／字）；試聽可送 1000 字，長文不能切在十幾秒 |
| `TTS_NODE_MAX_SECONDS` | 120 | 沿用舊的 VoxCPM／CosyVoice 單一上限，長文不退步 |
| `TTS_VOXCPM_MODEL_LOAD_SECONDS` | 45 | 管理員指定未載入的 `full::` 模型時 VoxCPM 重載 30～40 秒；只加在帶 `model_id` 的 VoxCPM 這一站與它的鏈期限 |
| `TTS_HANJI_TIMEOUT_SECONDS` | 0.8 | 詞表實測中位數 25 ms、最慢 44 ms；查不到照舊讓這一站失敗、換下一家。非同步路徑是總時間，同步路徑是每個階段 |
| `TTS_STREAM_FIRST_BYTE_SECONDS` | 10 | 串流端點（`/api/v1/tts/stream` 的 VoxCPM、IndexTTS、Gemini）header 加第一段聲音的上限；到之前都還能換引擎 |
| `TTS_STREAM_STALL_SECONDS` | 10 | 聲音開始流之後兩段之間的最長停頓；超過就把串流正常收尾（header 已送出，換不了引擎），記 `timeout_read` |
| `TTS_EDGE_BASE_SECONDS`／`TTS_EDGE_PER_CHAR_SECONDS` | 8／0.03 | Edge 是最後一道，鏈期限另外保留這段給它，前面的站不能吃掉 |
| `TTS_CHAIN_FACTOR`／`TTS_CHAIN_MAX_SECONDS` | 1.5／150 | 第一站卡滿後，第二站還有半站的時間；超過就直接交給 Edge |
| `ASR_CONNECT_TIMEOUT_SECONDS` | 2 | 同上 |
| `ASR_NODE_BASE_SECONDS`／`ASR_NODE_PER_AUDIO_SECOND`／`ASR_NODE_MAX_SECONDS` | 8／0.5／120 | 5 秒音檔實測 0.8～1.5 秒；上傳上限 5 分鐘，最長那段封頂在舊的 120 秒 |
| `ASR_CHAIN_FACTOR`／`ASR_CHAIN_MAX_SECONDS` | 1.5／180 | 同 TTS；前端批次辨識的保險時間跟著這個上限 |
| `ASR_FFMPEG_BASE_SECONDS`／`ASR_FFMPEG_PER_AUDIO_SECOND` | 15／0.2 | 原本固定 60 秒；短句轉檔不到一秒，5 分鐘音檔仍有 75 秒 |
| `BRAIN_PROXY_CONNECT_TIMEOUT_SECONDS` | 2 | Brain 在同一個 docker 網路，原本 10 秒。只管連線；等連線池空位固定 30 秒，連線池上限 1,000 條（每段對話串流佔一條，直到回答結束） |
| `BACKEND_WORKERS` | 4（Compose） | Backend 的 uvicorn process 數；直接執行時預設 1。大於 1 時登入／API key／embed／A2A 送出限流與文字模式攝影機狀態改放 Redis，監控計數跨 process 加總；A2A 收進來與憑證換發由單一 Redis leader 執行（續約短暫失敗在本機租約到期時間扣除安全邊際前保留領導權、SSE 與 `is_leader` 統一檢查到期、`SET NX` 重取租約不中斷自身活動中 `_active_event_ids` 任務只重排其餘列且失敗可重試、leader 每 30 秒回收無本機任務的孤兒 `PROCESSING` 列、佇列完成／抑制／失敗退回皆檢查 `processing_owner`、重排寫入 `first_failed_at` 並將逾時或無 `first_failed_at` 但 `attempts >= 5` 的舊列標為 `FAILED`、Hub HTTP 429 重試仍受本機限流且以 `max(Retry-After, 2^attempts)` 上限 60 秒延後、5xx／網路與未預期例外採指數退避上限 60 秒並與 429 共用 10 分鐘 `first_failed_at` 總期限、已寫入 `reply_message`／`reply_task_id` 者交接重送不重呼 Brain、Brain 呼叫依 `A2A_BRAIN_TIMEOUT_SECONDS` 帶讀取逾時、`stop()` 用 250ms `busy_timeout` 壓在 < 8 秒），送出端點跨 process 共用加密憑證（依 `.stat()` 懶載入、`os.fstat` 驗 `0600`）與限流（僅 401／403 換憑證重試不重扣額度，回應帶 `X-OpenVMan-Worker-ID` 標頭，僅 `/peers` 本文另帶 `worker_id`）。見部署文件「Backend 多 process」 |
| `BRAIN_PROXY_READ_TIMEOUT_SECONDS` | 120 | 兩個 chunk 之間的上限；LLM 跑工具時句子之間會停很久，維持原值 |
| `UPSTREAM_BREAKER_FAILURES`／`UPSTREAM_BREAKER_COOLDOWN_SECONDS` | 2／60 | 同 Brain `provider_health`：逾時或 5xx 連續兩次冷卻一分鐘 |
| `UPSTREAM_PROBE_INTERVAL_SECONDS`／`UPSTREAM_PROBE_TIMEOUT_SECONDS` | 10／1.5 | 背景健康探測的週期與單次上限；0 表示不探測 |
| `EVENT_LOOP_LAG_THRESHOLD_SECONDS` | 0.25 | 每個 worker 每 0.25 秒量一次事件迴圈，晚醒超過這個值就記一行 `event_loop_lag`；0 表示不量 |

`ASR_R2T2_DEV_TIMEOUT_SECONDS`（預設 20）仍是 r2t2-dev 這一站的上限，連線另用 `ASR_CONNECT_TIMEOUT_SECONDS`。OpenAI 轉寫改成這一站的預算、`max_retries=0`（SDK 預設 600 秒並重試兩次）。

**實際上限（預設值）**

| 情境 | 改前最壞 | 改後最壞 |
|------|----------|----------|
| 一句 30 字，台語鏈（CosyVoice → VoxCPM → IndexTTS → Edge） | 約 378 秒 | 28.4 秒（前面各站共 19.5 秒＋Edge 8.9 秒） |
| 一句 30 字，華語／auto 整條鏈 | 約 130／438 秒 | 同上 28.4 秒 |
| 試聽 1000 字 | 每站 120 秒累加 | 188 秒（150＋38）；帶 `model_id` 的 VoxCPM 再加 45 秒 |
| 批次 ASR，5 秒音檔 | 每站 120 秒累加，OpenAI 最多 3 × 600 秒 | 15.75 秒 |
| 批次 ASR，5 分鐘音檔 | 同上 | 180 秒 |

整段合成（`/v1/audio/speech` 與串流路由裡的整段備援）的端點合成完才回 header，所以「首包」就是整站預算；`service.py` 在一個專用 thread pool 裡以牆鐘等到預算（httpx 的 read 是兩個 chunk 之間的上限，伺服器一點一點吐就能拖過），adapter 的 httpx read 設成預算加 1 秒，逾時的 thread 隨後自己結束。這個 pool 有 64 條（比 `asyncio.to_thread` 預設的 32 大），節點故障時逾時的 thread 多活的那一秒與下一站重疊，排隊時間才不會吃掉下一站的預算。AWS／GCP 的 SDK 沒有逐請求逾時，只受這個牆鐘限制。`/api/v1/tts/stream` 在一開始就算好整個請求的期限，先試的串流站花掉的時間，後面的整段合成鏈就少用這麼多。

**斷路器**（每個 worker 各記各的，重啟清空）：連不上（connect 失敗）立刻冷卻；逾時與 5xx 連續 `UPSTREAM_BREAKER_FAILURES` 次才冷卻；成功或 4xx 歸零。冷卻中的引擎在自動備援裡跳過（記 `skipped_breaker`），全部都在冷卻時照樣全部試。被指名的引擎照試：`provider` 指定、後台試聽帶 `model_id`、`/tts/stream` 指名 VoxCPM 都不跳過；專案引擎順位裡的引擎被跳過時，回應標 `X-TTS-Fallback: true`，`X-TTS-Fallback-Reason` 寫「`<引擎>: skipped: cooling down (…s left)`」。批次 ASR 只剩一家（使用者指定、不備援）時照試。詞表查詢失敗與 VoxCPM 自己的健康檢查（已有 10 秒快取）不計入斷路器。

**背景健康探測**：lifespan 啟動一個背景 task，每 `UPSTREAM_PROBE_INTERVAL_SECONDS` 探一次有設定網址的節點，單次上限 `UPSTREAM_PROBE_TIMEOUT_SECONDS`，永遠不在請求路徑上。TTS 用 `health_payloads.py` 的既有探測（VoxCPM `/api/v1/health`、CosyVoice `/health`、IndexTTS `/health`、nurse `/health`，回 ready 才算正常）；Gemini 轉接服務（`TTS_GEMINI_URL`，有設就探，不論目前路線）與批次 ASR（breeze、r2t2、r2t2-dev）沒有確認過的 health 格式，打 `<網址>/health`，有 HTTP 回應且不是 5xx 就算活著。不探 Edge、OpenAI 與 Google 的雲端 API。探測失敗把節點標成 down（維持三個週期，探測停了也會自己過期），自動備援直接跳過它；探測成功解除 down，也解除「連不上」造成的冷卻，但**不**解除逾時／5xx 造成的冷卻：/health 會綠、合成卻卡住的情況真的發生過（VoxCPM worker 被 OOM 殺掉、health 照回 ok）。只在狀態改變時記一行 `upstream_probe`（`node`、`host`、`state`、`elapsed_ms`、`error`）。

**串流與事件迴圈的停頓紀錄**：音訊串流（`guard_stream`）的那一行 `upstream_attempt` 另帶 `chunks`、`max_wait_ms`（有了第一包之後，等上游下一包最久等了多久）與 `max_send_ms`（交出一包後，等下游來拿下一包最久等了多久），用來分辨前台斷音是上游一陣一陣送，還是 Backend 或前台來不及收。Gemini 直連串流另帶 `end_reason`（`finish:<原因>` 表示收到 Google 的 `finishReason` 後立即結束，不等連線關閉；`done` 表示收到 `[DONE]`；`eof` 表示連線關閉時沒有收到結束訊號；逾時時省略此欄位）。每個 worker 另有一個背景 task（`backend/app/loop_lag.py`）每 0.25 秒醒來一次，晚醒超過 `EVENT_LOOP_LAG_THRESHOLD_SECONDS` 就記一行 `event_loop_lag`（`lag_ms`、`loop_cpu_ms`、`interval_ms`、`pid`）：`loop_cpu_ms` 接近 `lag_ms` 代表事件迴圈被計算卡住，接近 0 代表被同步的 I/O、鎖或 DNS 之類的等待卡住。同一個 task 另開一條看門狗執行緒盯著事件迴圈的心跳，停住超過門檻兩倍（預設 0.5 秒）時抓事件迴圈那條執行緒當下的呼叫堆疊，記一行 `event_loop_stall_stack`（`blocked_ms`、`pid`、`stack`：最內層 15 層，`目錄/檔名:行號 函式`），同一次卡住只記一筆。驗證請求（`FailClosedAuthMiddleware` 呼叫 `authenticate_request`、preflight 比對金鑰白名單）會同步讀 Auth DB 與 Redis，改在 thread pool 執行，不佔用事件迴圈。

**嘗試紀錄**：logger `upstream_attempt`（自己的 stderr handler，不開 root INFO），每一站一行 JSON：

```json
{"event": "upstream_attempt", "kind": "tts", "node": "cosyvoice", "host": "cosy.example:50010", "outcome": "timeout_total", "elapsed_ms": 13004, "request_id": "3f2a9c0d1b7e4a55", "error": "HopTimeout: cosyvoice total timeout after 13.0s", "reason": "timeout", "budget_ms": 13000, "chars": 30}
```

- `kind`：`tts`、`tts_stream`、`asr`、`asr_stream`、`brain`。
- `outcome`：`ok`、`timeout_connect`、`timeout_first_byte`、`timeout_read`、`timeout_total`、`http_error`、`error`、`skipped_breaker`、`skipped_deadline`。
- `error`：`型別: 訊息`；訊息是空字串時（非同步 `ReadTimeout`）只寫型別。
- `request_id`：`X-Request-ID`，前台有帶就沿用（合法字元 `[A-Za-z0-9._:-]`，最長 64），沒帶由 backend 產生；回應標頭帶回，轉發 Brain 時一併帶上。
- TTS 的 `reason` 分得出逾時（`timeout`）與節點不可用（`provider_unavailable`）；`tts_route_attempt`、`tts_fallback_hop` 也帶 `request_id`。`/tts/stream` 的 IndexTTS→Edge 與 VoxCPM 串流退回都會記 hop，原因照實際分類。
- Brain proxy 串流中途逾時：SSE 補一個與 Brain 同格式的 `event: error`（`{"status": 504, "detail": "brain stream interrupted: timeout_read"}`）後結束。

**前台保險**：`useTtsStreamer` 在拿到回應 header 前以後端鏈期限加 5 秒為上限（`ttsResponseTimeoutMs`，一句 30 字 33.4 秒），逾時當一般錯誤走 `onError`；使用者打斷仍不報錯。共用批次 ASR client 以 `ASR_CHAIN_MAX_SECONDS` 加 5 秒（185 秒）為上限，逾時丟「語音辨識逾時」。兩邊照後端預設寫死，`backend/tests/test_upstream_timeouts.py` 會在後端預設改了而前端沒跟上時失敗。
<!-- <<< 上游逾時與斷路器 -->

### 7. 資料打包與下發 (Data Serialization & Broadcast)

將完成的 Audio 封裝成 JSON 透過 WebSocket 發送。

```javascript
// 將音檔轉為 Base64
const audioBase64 = Buffer.from(audioData).toString('base64');

const payload = {
  event: "server_stream_chunk",
  chunk_id: generateUUID(),
  text: "這是切分出來的短句，",
  audio_base64: audioBase64,
  is_final: isLastChunk // 如果是 LLM stream 的最後一句，設為 true
};

ws.send(JSON.stringify(payload));

```
> **實作現況**：WebSocket 下發尚未實作，目前 TTS 音訊透過 HTTP response 直接回傳。

*(註：viseme 資料已廢除，前端由 DINet/Wav2Lip AI 根據音訊生成嘴型)*

### 前台設定跟著帳號（`GET/PUT /api/v1/settings/my-preferences`）

虛擬人前台設定視窗按「套用」的欄位存在 auth 資料庫 `account_preferences`（migration 15，每帳號一列 JSON），換電腦、換瀏覽器也在。
`GET` 回 `{"values": {...}}`；`PUT` 送 `{"values": {欄位: 字串}}`，只合併送來的欄位（兩台裝置各改各的不互蓋），回合併後的結果。
只收白名單欄位（`settings_routes.PREFERENCE_KEYS`，對應前台 `SettingsState`：專案、人設、角色、語音引擎與聲音、模式、回覆深度、背景、鏡頭預覽大小），
其他欄位或單值超過 2048 字回 422；前台拿掉 3D 模式後不用的 `renderMode`、`vrmAvatarId` 不在白名單，`PUT` 收到時直接丟掉、不回 422，免得舊版前台整份存不進去。嵌入金鑰是訪客共用帳號，`GET` 一律回空、`PUT` 不存（不回 403，前台遇 403 會整頁換成權限不足）。
前台開場先等這個（最多 3 秒）再挑專案與聲音；帳號沒存過時把這台瀏覽器存的上傳一次；後端失敗就用瀏覽器存的值。ASR 引擎另存於 `/my-asr-provider`。

### 8. 打斷機制處理 (Interruption Handling)

### 批次 ASR 備援（`transcribe()`）

`POST /api/v1/asr/transcribe` 的 multipart 欄位為必填 `file`、選填 `project_id`、`language_routes`、`provider`。明確指定非批次引擎回 422、未授權回 403、未設定回 503；指定時僅呼叫該引擎，台語分流不覆蓋選擇，失敗回 502，不暗中備援，不修改帳號偏好。`project_id` 保留原始 opaque ID，不接受以顯示 label 取代。

省略或空白 `provider` 時，依序試：使用者選的引擎 → `ASR_PROVIDER` → 其餘已設定網址或金鑰的引擎（breeze、r2t2、openai；r2t2-dev 與 gemini-live-batch 只在被選或設成 `ASR_PROVIDER` 時排入），並限於帳號授權候選，保留原部署預設的相容例外；既有台語 Breeze 分流維持。沒填網址的不排入。部署設定若指定已移除或未知的引擎，批次辨識會跳過它。讀取系統選項及專案順位時會忽略退役引擎，失效的預設與台語分流視為未指定。專案白名單若只剩退役引擎，仍禁止使用其他引擎，直到管理員修改白名單。某個引擎連線失敗（`httpx.ConnectError`、`httpx.ConnectTimeout`、`openai.APIConnectionError`）後立刻暫停、逾時或 5xx 連續兩次才暫停（預設 60 秒，`UPSTREAM_BREAKER_COOLDOWN_SECONDS`），背景健康探測判定掛掉的也跳過；時間到由下一個請求再試，成功就解除；4xx 代表機器還在回應，不暫停。每一站依音訊長度有自己的預算，整條鏈有期限（見 6.4）。全部都在暫停中時照樣全部試過一輪，不直接失敗。暫停狀態是每個 worker 各自記在記憶體，重啟就清空。此既有路徑全部失敗可能仍回 HTTP 200、空 `provider` 及「（音訊轉錄失敗）」；client 必須檢查結果。

### Breeze 可疑結果（2026-12-04）

Breeze 1.6 起 `/transcribe` 多回 `suspect`、`reasons`（`replacement_char`、`hit_token_cap`、`low_logprob`、`high_compression`）、`repaired`、`avg_logprob`、`compression_ratio`、`gen_tokens`。`suspect` 為真時這句當作沒聽清楚，回空字串（前台請使用者重說，不送進對話），log 事件 `breeze_transcript_discarded` 記原因與分數；不換下一個引擎。`repaired`（跳針已被壓縮）不改變判斷：Breeze 校準裡修過又被標可疑的句子壓完只剩殘渣；偶發的小跳針不會被標，照常可用。舊版 Breeze 沒有這些欄位時行為不變。判斷在 `app/gateway/ingestion_audio.breeze_discard_reasons`。

### 合成前的數字讀法

`app/tts_spoken_numbers.py` 把阿拉伯數字改成讀法再送引擎，畫面文字不變。華語與台語用同一套規則，只差「下午／下晡」「元／箍」這幾個詞。

- 台語（CosyVoice、VoxCPM）：查完台語詞表（`/api/convert`）後才改。
- 華語：只有 `TTS_NORMALIZE_PROVIDERS` 列的引擎（預設 IndexTTS）與沒指定引擎時才整句改，並轉成簡體。Edge 只改它會念錯的日期、括號裡的星期、119 這類專線、血壓、「第2/3劑」與「1/4-1/2」這種分數範圍（`speak_edge_numbers`），其餘數字它念得對；Gemini 原樣送。沒有漢字的句子原樣送出。

- 台語的斜線日期在查表**之前**先寫成「1月5日」（`write_out_dates`）：判斷是不是日期要看旁邊的「休診、回診」，而詞表會換掉這些字。其他數字仍在查表之後改。
- 「1/5」是日期還是分數：旁邊有日期用字，或同一句後面講到休診、停診、代診、門診異動，就念日期（1/5王醫師休診）；前面是「約、佔、每次」這類字，或後面接人數、份量，念分數（約1/3醫師休診）。範圍先看數值：日期要往後走、分數要由小到大（1/5-1/9 是日期，1/4-1/2 是分數），兩種都說得通的（1/2-2/3）才看緊鄰的「比例為、剩餘」。
- 台語的順序不能反：國字數字過詞表會被換壞（一一零→數個仔空、十一點半→十點半），阿拉伯數字則原樣通過。
- 時間補時段（14:00→下晡兩點），前面已經講過就不重複，跨時段才再講一次（17:30-21:00→下晡五點半到暗時九點）；台語金額的「元」念「箍」；電話、分機、診間號逐字念；110 這類專線要附近有打電話或求助的字才逐字念。
- 括號裡的星期只有接在日期或「每週、本週」後面才念（12/30（三）、每週（一）（三））；同一行前面有（一），後面的（二）就當編號，不念成星期。台語星期日念「禮拜日」，其他天念「拜一」到「拜六」。
- 台語日期的「日」念「號」（十二月三十號），「日」會黏到數字、聽成別天；天數（三日後、住院三日）不改。
- 藥量範圍有半顆時兩邊都帶單位念（1.5-2顆→一顆半到兩顆）。台語「閣半粒」後面的「到」會聽成「再」、藥量變多，所以前面有「每次、每日」時念「一粒閣半粒，上濟兩粒」，沒有時念「抑是兩粒」，範圍超過半顆的念「至少一粒閣半粒，上濟三粒」（前面有「食」就念「至少食…」）；時間範圍不套用。
- 兩邊單位相同就是範圍（1粒-2粒→一粒到兩粒）。不列單位：詞表會換字，列了會漏。
- 認不出來的寫法、英文型號、網址與 `{字|讀音}` 標記原樣保留。
- 改規則時把 `RULES_VERSION` 加一，它在 TTS 快取鍵裡；不加的話台語舊念法會再播 24 小時（華語的快取鍵用改寫後的文字，不受影響）。

### 內網語音 API（`/api/speech/v1`）

`POST /audio/transcriptions` 與 `POST /audio/speech`，格式照 OpenAI，用法見[內網語音 API](../guides/intranet-speech-api.md)。實作在 `app/routes/speech_api.py`，跟對話用的端點刻意不同：

- **辨識**走 `ingestion_audio.transcribe_with()`：只跑指定的引擎，Breeze 的回應原樣交回（可疑段落不清空、重複句不收掉），不判斷語言。
- **合成**只開 IndexTTS、VoxCPM、CosyVoice，不備援、不讀寫 TTS 快取，數字改用本機規則念。要用 Edge 或 Gemini 請走 `/v1/audio/speech`。
- **同時數**：兩個端點合計最多 `SPEECH_API_MAX_CONCURRENT`（2），計數與排隊在 Redis（`app/speech_slots.py`），全部 worker 共用、先到先得；等超過 `SPEECH_API_QUEUE_SECONDS`（60）或已有 64 個在排就回 429。名額每 10 秒續約，worker 中途死掉 30 秒內自己釋出。Redis 不通時回 503，不放行。
- **讓路給對話**：`LiveSpeechMiddleware` 在對話請求（`/api/v1/asr/transcribe`、`/api/v1/chat`、`/api/v1/chat/stream`、`/api/v1/tts/stream`、`/v1/audio/speech` 與試用語音）進行中時，在 Redis 留一個標記，這段期間不放新的批次，已經在跑的跑完為止。標記在背景寫，對話不等 Redis；worker 死掉沒清到時 30 秒後失效。對話一直不停時批次會排到 429。
- **不動斷路器**：這些請求標成批次流量（`upstream_guard.as_batch_client`），成功與失敗都不動斷路器；`upstream_attempt` 與用量紀錄多一個 `client`，錯誤只留類型，因為上游的錯誤本文可能把送去的文字抄回來。
- **服務帳號**：名稱等於 `SPEECH_API_SERVICE_USERNAME` 的帳號只能打這兩個端點，其他路徑（含 WebSocket）一律 403，也不受每把 key 每分鐘上限管制（內網所有人共用一把）。內網免金鑰由主機 nginx 補上它的 key，見 [Native nginx 說明](../../infra/nginx/native/README.md#speech-api-without-a-key-on-the-lan)。
- **紀錄**：每個請求一行 `speech_api` 事件，欄位是 `client`、`username`、`endpoint`、`engine`、`status`、`audio_seconds` 或 `chars`、`waited_ms`、`elapsed_ms`。

### 批次引擎 `gemini-live-batch`

畫面上顯示為「Gemini 整段辨識」。ID 裡的 live 指的是它走 Gemini 的 Live API（轉寫模型只開放在 Live API 上），不是邊講邊辨識；ID 是對外參數（請求的 `provider`、`ASR_PROVIDER`、帳號偏好與專案設定都存它），所以不改。

用 Gemini Live 辨識上傳的整檔，適合只能打 `POST /api/v1/asr/transcribe` 的呼叫端想用 Gemini 時。它是批次引擎：使用者講完才開始算，要邊講邊出字、或要即時回應的呼叫端應改用 WSS 串流 `gemini-live`（`/api/v1/asr/stream`）。

| 項目 | 行為 |
|---|---|
| 選用方式 | 請求的 `provider`、帳號偏好、專案預設或 `ASR_PROVIDER`。不進預設鏈也不當備援，專案順位表裡有也要被選到才跑；授權方式與其他引擎相同。不能指定為專案的台語引擎（Gemini 聽不懂台語） |
| 憑證 | `resolve_gemini_credential(專案)`：專案綁了金鑰用專案的，否則用部署預設。`project_id` 先經權限解析，拿不到沒權限專案的金鑰。讀不出金鑰視為未設定：明確指定回 503 |
| 請求 | 每個請求一條新工作階段，模型為 `ASR_GEMINI_STREAM_MODEL`。ffmpeg 轉 16 kHz 單聲道 PCM，先切掉頭尾不是講話的部分（20 ms 一格比音量，門檻為底噪加上最大聲與底噪差距的 30%、最多高出底噪 10 dB；頭尾各留 0.6 秒，開頭或結尾 0.6 秒內的輕聲（實測比最大聲小 30 dB 內）不會被切到；更長一段跟底噪一樣大的輕聲仍可能被切，光看音量分不出來，這種音量 Gemini 整段照送也常聽不出；句中停頓不動；最大聲與底噪差不到 12 dB 時整段照送），再在前面補 0.3 秒靜音，不照實際時間一次送完，`automaticActivityDetection.disabled` 並以 `activityStart`／`activityEnd` 框住。語言來自專案語言分流（沒有分流時用 `ASR_GEMINI_STREAM_LANGUAGES`），詞表逐詞放 `customVocabulary` |
| 判定收完 | 收到 `generationComplete` 結束並合併所有 `inputTranscription`。靜音或雜訊只會收到 `voiceActivity: ACTIVITY_END`，再等 0.5 秒沒有定稿就回空字串。上游都不回算逾時，不當靜音 |
| 記錄 | 每次一行 `gemini_live_batch ... timings=`：`audio_seconds`、`trimmed_lead`、`trimmed_tail`（秒），以及從開始算起的 `connected`、`setup`、`sent`、`done`（秒） |
| 逾時與斷路 | 與其他批次引擎相同：連線上限 `ASR_CONNECT_TIMEOUT_SECONDS`，牆鐘為單站預算（見 6.4），每站一行 `upstream_attempt`。關閉碼 1011／1012／1013 視同 5xx 累計斷路；1008 這類請求問題與專案金鑰讀取失敗不累計 |

實測（2026-10-30～11-02，英文短句 1.7–5.3 秒，18 段合成音）：整檔含解碼中位約 1.4 秒、p90 約 1.7 秒，`openai` 中位 0.88 秒、p90 1.46 秒，兩者在這組音檔都全對；靜音約 1.4–1.8 秒回空字串。多的時間主要是伺服器處理音訊：連線與 setup 約 0.26 秒，其餘約為 0.19 秒＋補靜音後音訊長度的 0.23 倍。短音檔要快請用 `openai`，要即時請用 `gemini-live`。

2026-11-30 dev 重測（華英西短句 2.5–4.3 秒）：連線與 setup 中位 0.12 秒，送完音訊到定稿約 0.3 秒＋音訊長度的 0.27 倍，靜音也照算（尾巴多 2 秒靜音慢 0.57 秒），分塊大小沒有影響。混入雜訊、模擬前台 VAD 前後 0.8／1.4 秒與 kiosk 尾巴 2 秒的音檔，切頭尾後送完到定稿中位從約 1.6 秒降到約 0.95 秒，40 組文字只有全半形標點不同。12-01 頭尾保留從 0.25／0.35 秒加到 0.6 秒（輕聲的頭尾字原本會被切進 0.23～0.34 秒），省下的時間變成約 0.52 秒。

沒有連線池、也不沿用工作階段：可省的只有連線與 setup 約 0.12 秒，閒置工作階段 50–60 秒就被 Gemini 斷線（1008），每條待命連線每小時要重連約 80 次，不值得。

### 帳號能力探索（`GET /api/v1/me/capabilities`）

接受帳號 session 或 API key，未登入回 401、Embed key 回 403。回傳 `schema_version: 1`、`account: {id, username, role}`、`defaults: {project_id, character_id, voice_provider, voice_id, background_id}`，以及當下授權清單 `projects`、`characters`、`backgrounds`、`tts: {providers: [...]}`。角色來源與 `/api/v1/avatar` 一致，公開 `/api/v1/characters` 僅供 SDK，不作帳號授權判斷。

`asr` 回傳 `value`（保存選擇）、`effective`（生效引擎）、`allowed`（授權 ID 陣列），及 `batch`／`stream`／`browser` 清單。前兩者項目為 `{id, configured: bool}`，browser 為 `{id, configured: null}`。`configured` 僅表必要設定是否齊全，不能用作上游健康檢查；能力清單也不保證下一次請求授權仍有效。

選填 query `project_id`（須能讀取，否則 404）時，`asr.allowed`／`batch`／`stream`／`browser` 與 `tts.providers` 改為帳號授權 ∩ 專案限制，`asr.effective` 改為這個專案實際會先用的引擎（`value` 仍是帳號保存的選擇），並多一個 `project_policy`：`{project_id, allowed_asr_engines, default_asr_engine, taiwanese_asr_engine, allowed_tts_voices, default_tts_voice, effective_tts_voice}`，`effective_tts_voice` 是省略聲音時會用的聲音（沒有可用聲音時為空字串）。不帶 `project_id` 時回應欄位與以前完全相同。

一般帳號的 TTS 清單包含跨 provider 的已授權聲音；合成時以聲音 metadata 驗證 provider，省略 provider 時由 voice 推導，省略 voice 時使用帳號預設。metadata 缺漏的舊聲音僅沿用管理員設定的預設 provider，不接受 provider／voice 不匹配；Embed key 維持綁定聲音限制。TTS 回應依實際 `Content-Type` 處理 WAV／MP3／raw PCM，不能從端點名稱推測檔案格式。完整欄位位置、狀態碼及標準庫範例見 [串接指南](../guides/integration-quickstart.md)。Brain 無新增對外契約，既有前台／後台呼叫可沿用，不需要 UI 改版。

### 預設專案與 `default` 別名

`DEFAULT_PROJECT_ID`（根目錄 `.env`，Brain 與 Backend 同讀，未設定時為 `default`）指定部署的預設專案。`project_id` 為 `default` 一律視為這個專案的別名：Brain 在 `infra.project_context.normalize_project_id` 解析（空值同樣落在預設專案），Backend 在 Brain 代理的專案授權、語音請求的專案解析、WebSocket 與 A2A 的預設值處先換成正式 ID（`app/project_ids.py`），授權與專案限制查的都是正式 ID。預設專案不可刪除，`GET /api/v1/projects` 以 `is_default: true` 標出；預設專案改成其他 ID 後，殘留的 `default` 目錄不再列出。Backend 在完全沒帶 `project_id` 的語音請求上仍不套專案限制，與以前相同。

### 專案資源限制與指派（`GET/PUT /api/v1/projects/{project_id}/policy`、`GET /api/v1/projects/{project_id}/resources`、`POST/DELETE /api/v1/projects/{project_id}/assignments`）

**引擎順位（2026-10-19）**：政策另有 `tts_engine_order`、`asr_engine_order` 兩個有序清單。`tts_engine_order` 只影響沒指定 `provider`／`voice` 的請求：`service.synthesize(order=...)` 把備援鏈換成「只有列出的引擎、照該順序」（空的用部署鏈）；`/tts/stream` 沒指定引擎時取順位中第一個在跑的引擎走它的串流分支，最後的整段合成鏈也照順位；台語分流時 `_taiwanese_providers` 依順位決定 CosyVoice／VoxCPM 誰先。指定了引擎的請求照原本的指定引擎邏輯，不受順位影響。`asr_engine_order` 給批次辨識（`/api/v1/asr/transcribe`、語音對話、後台試辨識）：`ingestion_audio.transcribe(order=...)` 的鏈是「呼叫端指定的引擎 → 順位」，不再接部署鏈；仍受允許清單與引擎是否設定齊全過濾。驗證：TTS 順位只能列 `indextts、voxcpm、cosyvoice、gemini-tts、gcp-tts、aws-polly、edge-tts`；ASR 順位只能列批次引擎，且專案有允許清單時必須是其子集。串流 ASR 引擎仍是帳號偏好，不在專案順位內。

帳號授權決定「這個人能用什麼」，專案限制決定「這個專案肯用什麼」；每次請求實際能用的是兩者交集加上專案專屬與 ROOT 指派資源。存在 Auth DB 的 `project_policies`（migration 20 與 23，主鍵 `project_id`，以 `(resource_type='project', project_id)` 外鍵指向 `resources`，刪專案時一併刪除）。

專案政策欄位：

| 欄位 | 型別 | 說明 |
|---|---|---|
| `allowed_asr_engines` | `string[]` | 允許的 ASR 引擎（批次、串流、browser 都可列）；空陣列＝不限制 |
| `default_asr_engine` | `string \| null` | 專案預設引擎 |
| `taiwanese_asr_engine` | `string \| null` | 台語分流使用的批次引擎；`null` 沿用 Breeze |
| `allowed_tts_voices` | `string[]` | 允許的聲音資源 ID（provider 由聲音 metadata 決定）；空陣列＝不限制 |
| `default_tts_voice` | `string \| null` | 專案預設聲音 |
| `allowed_characters` | `string[]` | 允許的 2D 影片人物資源 ID；空陣列＝不限制 |
| `default_character_id` | `string \| null` | 專案預設人物 |
| `allowed_backgrounds` | `string[]` | 允許的背景資源 ID；空陣列＝不限制 |
| `default_background_id` | `string \| null` | 專案預設背景 |

資源歸屬與指派模型（Migration 23）：
- `resources.owner_project_id`：資源可隸屬於單一專案（專案專屬），亦可為 NULL（全域資源）。
- `project_resource_assignments`：ROOT 可直接將資源指派給特定專案（支援跨專案指派或全域資源指定）。外鍵在資源或專案刪除時 CASCADE 清除。
- 專案有效資源計算：單一來源 `effective_project_resources(project_id, account)`。公式為 `grant ∪ project ∪ assigned`。全域資源仍需通過帳號授權與專案政策白名單檢驗；專案專屬與 ROOT 指派資源則無條件對該專案內所有授權成員開放，不受帳號授權上限或專案白名單排除限制。
- 專案有效預設值：`effective_project_default(project_id, resource_type, account)`，優先順序為「專案政策預設值 → 帳號個人預設值 → 該類別第一個可用資源」。
- ROOT 專案白名單豁免：ROOT 帳號在呼叫 TTS（聲音解析）、批次 ASR、串流 ASR 與虛擬人資源（人物、背景）時，不受 `project_policies` 允許清單排除限制，可使用系統所有可用資源；但專案政策若有設定預設值（`default_*`），ROOT 依然適用專案預設值。admin、一般帳號與 Embed key 維持交集與白名單限制。
- 資源範圍標記（`in_project_scope`）：帶 `project_id` 的列表 API（`/api/v1/me/capabilities`、`/api/v1/tts/providers`、`/api/v1/projects/{id}/resources`、`/api/v1/avatar`、`/api/v1/backgrounds`）中，對 ROOT 回傳全部可用項目並每項標記布林值 `in_project_scope`（代表若以一般成員身分是否落在有效專案範圍內）；非 ROOT 帳號則僅回傳專案範圍內項目且 `in_project_scope` 恆為 `true`。
- 快取隔離：有聲音限制的專案中，ROOT 的 `/v1/audio/speech` 結果一律存在獨立命名空間 `project:<id>:root`，不論聲音是否在清單內。ROOT 合成失敗時仍會退回 Edge，若與成員共用 `project:<id>` 會讓成員拿到專案不允許的 Edge 備援音訊。沒有聲音限制的專案維持共用 key。

端點行為：
- `GET /api/v1/projects/{project_id}/policy`：能編輯專案內容（`ResourceAccess.EDIT`）即可讀；沒有設定時回全空的「不限制」。
- `PUT /api/v1/projects/{project_id}/policy`：需 admin 以上並通過專案 `MUTATE` 解析；整份取代。受限 admin 只能放入自己權限上限內的資源（但屬於該專案的專案專屬資源或 ROOT 指派資源不受 admin 上限限制）。
- `GET /api/v1/projects/{project_id}/resources`：回傳該專案下的所有有效資源（`avatar_character`、`avatar_background`、`custom_voice`、`asr_engine`）與有效 `defaults`，每項資源標記 `source`（`project`、`assigned` 或 `grant`）與 `in_project_scope`。
- `POST /api/v1/projects/{project_id}/assignments`：**僅限 ROOT**（非 ROOT 回 403）。指派特定資源給專案（body: `{"resource_type": "...", "resource_id": "..."}`）；資源不存在回 422；已存在回 200 冪等處理。
- `DELETE /api/v1/projects/{project_id}/assignments/{resource_type}/{resource_id}`：**僅限 ROOT**（非 ROOT 回 403）。解除指派特定資源，不存在回 404。
- 專案刪除保護：專案被刪除時，其專案專屬資源不會連帶刪除檔案或資料庫記錄，而是將 `owner_project_id` 置 NULL，成為只有 ROOT 可見的「孤兒資源」；指派關聯表記錄自動 CASCADE 刪除。
- 靜態檔案授權（`/static/characters/`、`/static/backgrounds/`）：驗證呼叫者具備該資源所屬專案或任一指派專案的 `ResourceAccess.READ` 權限；Embed key 僅限綁定專案。
- 人物檔案的快取：非公開人物回 `Cache-Control: private, no-cache` 與 ETag，瀏覽器可以留檔，但每次使用前都要回來問，權限照樣檢查；檔案沒變回 304，被收回權限回 403。公開人物為 `public, max-age=3600`。
- `/api/v1/avatar` 及其子路徑由 Backend 處理。未匹配的子路徑不轉送 Brain，已登入且有權限的請求會收到 404。
- 人物與背景的改動（`DELETE`／`PATCH /api/v1/avatar/{char_id}`、`POST /api/v1/avatar/{char_id}/rename`、`DELETE`／`PATCH /api/v1/backgrounds/{background_id}`）：ROOT 與未設上限的管理員不受限；受限管理員只能改 `owner_project_id` 在上限內的素材，其餘回 404（判斷在 `app/auth/resources.py` 的 `ensure_admin_may_change`）。受限管理員上傳人物、背景與建立影片轉換工作必須帶 `project_id`，否則 403（`require_upload_project`）。影片轉換工作（`/api/v1/avatar/jobs`）的列表、查詢、刪除只給受限管理員上限內專案的工作。人物改名以 `ResourceRepository.rename` 在同一個交易裡就地改 `resources`、`resource_grants`、`admin_resource_scopes`、`project_resource_assignments` 的 ID；新 ID 已有資源列回 409，資料庫更新失敗時把檔案改回原名並回 500。上傳人物時，同 ID 的殘留資源列屬於別的專案（或全域）回 409。


套用位置（沒有專案、專案讀不到、或限制為空時，行為與改版前完全相同）：

- 批次 ASR（`/api/v1/asr/transcribe`）：明確指定 `provider` 須同時在帳號授權與專案清單內（否則 403，推論前就拒絕）。省略時依序取帳號偏好 → 專案預設 → 部署預設 `ASR_PROVIDER`，每一個都要在「（帳號授權 ∪ 部署預設）∩ 專案清單」內，備援鏈也限於此集合；專案把批次引擎全部排除時回 403。台語分流改用 `taiwanese_asr_engine`（須在允許集合內，否則不換引擎）。
- 上傳媒體（`POST /api/v1/uploads` 的 `project_id`，Embed key 一律用金鑰的專案）：背景 `process_media` 在專案有 ASR 限制時套用同一個交集；沒有限制時維持原本不設限的內部備援。
- 串流 ASR（`/api/v1/asr/stream` 的 `project_id`）：query `engine` 不在專案清單內回 `not_allowed`，管理員的「可試任何串流引擎」例外也受專案限制。未指定 `engine` 時先用帳號偏好（被專案擋掉才看專案預設；偏好是批次引擎時不會被換成串流）。
- TTS（`/v1/audio/speech`、`/api/v1/tts/stream`）：兩個端點共用 `app/routes/tts.py` 的 `plan_tts_voice` 決定引擎、聲音與台語互備，`/v1/audio/speech` 另收選填 `project_id`、`speech_language`、`language`、`language_routes`；差別只在回傳方式（整段並有快取，或串流）。`resolve_tts_voice` 帶專案；聲音不在清單回 403（帳號本身看不到仍回 404），管理員一樣受限。省略聲音時依序取專案預設 → 帳號預設 → 清單第一個可用聲音。台語分流換 CosyVoice（停用時 VoxCPM）、國語與英文換 IndexTTS（VH-384，僅在呼叫端沒指定 provider 與 voice 時）時，專案有限制就只換到清單內該 provider 的聲音，找不到就不換；`/api/v1/tts/stream` 的回應一律帶 `X-TTS-Provider`，整段合成路徑發生備援時另帶 `X-TTS-Fallback: true` 與 `X-TTS-Fallback-Reason`（第一站的錯誤描述）。合成失敗退回 Edge-TTS 只在專案不限制、或清單內有 Edge 聲音（改用該聲音）時發生，否則回 502，不默默換引擎；有聲音限制的專案在 `/v1/audio/speech` 快取 key 加上專案範圍，避免拿到別的專案備援出來的音訊。
- Embed key：沒有帳號授權，專案有限制時以專案清單代替帳號授權（批次備援、串流預設引擎、聲音）；仍不可明確指定 ASR provider 或串流 `engine`。金鑰設定的聲音不在清單內時回 403，`/api/v1/tts/providers` 也不列。
- `/api/v1/tts/providers` 與 `/api/v1/me/capabilities` 接受選填 `project_id`，見下節。`/api/v1/tts/providers` 列的是「已登錄、而且引擎現在還有」的聲音：CosyVoice 與 VoxCPM 會向上游核對，結果記 60 秒；上游沒有的只是不列，登錄與授權不刪；查不到上游清單、或一個都對不上時照登錄的列。
- VoxCPM 模型試聽（後台用）：`GET /api/v1/tts/voxcpm/models` 只給管理員（embed key 一律 403），回 `{"models": [{"id", "label", "kind", "loaded"}]}`，來源是 VoxCPM `/api/v1/catalog` 中 `voxcpm2` 引擎的模型（`full::…` 完整 checkpoint、`lora::…` LoRA），帶部署的 `TTS_VOXCPM_API_KEY`；label 以 `/ latest` 結尾的訓練目錄項目（載入最後一個 epoch、看不出版本）不列出，比較 epoch 用各自展開的扁平項目；上游連不到時回空清單。`/v1/audio/speech` 另收選填 `model_id`：只有管理員、且 `provider` 明確為 `voxcpm` 時接受，格式限 `full::` 或 `lora::` 加英數與 `._-`（最長 128 字），否則非管理員回 403、其餘回 422；通過時原樣轉給 VoxCPM CastVoice `/api/v1/tts/synthesize` 的 `model_id`，快取 key 另加 `model:<id>`。LoRA 疊在目前載入的底模上套用；換成別的 `full::` 底模會讓 VoxCPM 整個引擎重載數十秒、期間所有 Vox 請求排隊，所以不開放給一般帳號，正式對話與 `/api/v1/tts/stream` 都不帶。
- `/api/v1/tts/providers` 每個引擎除了純 ID 清單 `voices`，另帶 `voice_items: [{id, label, in_project_scope?}]` 給選單顯示。`label` 取上游的聲音名稱；同一位錄音者在各引擎 ID 不同（例如 CosyVoice `young-female-02`、VoxCPM `voxcpm2-cosy-young-female-02`、IndexTTS `hayley`），名稱一律以錄音者開頭（`Hayley · 青年女聲 02（臺灣台語）`），對照表在 `app/providers/voice_catalog.py` 的 `VOICE_SPEAKERS`。呼叫 TTS 仍送 `id`。

### 影片轉素材包（`POST/GET /api/v1/avatar/jobs`、`GET/DELETE /api/v1/avatar/jobs/{job_id}`，管理員）

管理員上傳一段無聲正面說話影片或一張正面人像圖片（multipart：`char_id`、`label`、`video`、選填 `project_id`；影片 `.mp4`／`.mov`／`.m4v`／`.webm`，圖片 `.png`／`.jpg`／`.webp`，上限見下方「上傳限制」），Backend 先做與直接上傳素材包相同的 `char_id` 與專案權限檢查（已存在回 409），把影片寫到 `AVATAR_JOBS_DIR/<job_id>/`，在 Redis 建立工作紀錄 `vman:avatar-pipeline:job:<job_id>`（24 小時），再排進 arq 佇列 `vman:avatar-pipeline`（函式 `build_avatar_bundle`）。Redis 或佇列不可用時回 503，不做同步備援，因為一件要跑數十秒到數分鐘。

`avatar-pipeline` 容器把進度（`state`：queued／running／done／failed，`stage`、`done`、`total`、`error`）合併寫回同一筆紀錄，產物寫在 `<job_id>/out/`。Backend 在管理員讀取該工作（單筆或列表）且 `state` 為 `done` 時才收尾：把 `01.webm` 與 `combined_data.json.gz` 搬進角色 store、依提交時記下的 `project_id`／可見性登錄 `avatar_character` 資源、刪掉工作目錄，並在紀錄標記已登錄，之後再讀不重複建立。收尾不重做權限檢查，權限以提交當下為準。`DELETE` 只接受 done／failed 的工作（排隊中或執行中回 409，否則 worker 之後會對不存在的輸入失敗並留下沒有 `char_id` 的紀錄）。

### 上傳限制（2026-10-29）

每個上傳端點都邊讀邊數，超過上限立刻停止，不先把整個檔案讀進記憶體；格式依實際內容判斷，不只看副檔名或 Content-Type。超過大小、長度或圖片尺寸回 **413**，格式不符或讀不出來回 **415**，回應都帶簡短中文 `detail`（`upload_failed_response` 系列的端點同時保留 `error_code`／`error`）。圖片以 magic bytes 認 PNG／JPEG／WebP，最長邊不超過 `UPLOAD_IMAGE_MAX_SIDE_PX`（預設 8192）；音訊與影片一律先過 ffprobe，讀不出來就 415。後台各上傳畫面從 `GET /api/v1/uploads/limits` 取得同一組數字，用來顯示提示並在送出前先擋過大的檔案。

| 端點 | 大小上限（環境變數，預設） | 內容與其他限制 |
|---|---|---|
| `POST /api/v1/uploads` | `GATEWAY_MAX_FILE_SIZE_MB`，100 MB | Content-Type 須在 `MEDIA_SUPPORTED_TYPES`；圖片驗 magic 與尺寸（存檔類型以實際內容為準）；影片 ffprobe、長度 ≤ `GATEWAY_VIDEO_MAX_DURATION_SECONDS`（120 秒），送 VLM 的影格最多 `GATEWAY_VIDEO_MAX_FRAMES`（60 張，短片每秒 1 張，長片平均取樣）；音訊 ffprobe、長度 ≤ `ASR_MAX_DURATION_SECONDS`；PDF 驗 `%PDF-`，Office 檔做 zip 檢查 |
| `POST /api/v1/knowledge/upload`、`POST /api/v1/knowledge/raw/upload`、`POST /api/v1/documents/convert` | `DOCUMENT_MAX_UPLOAD_BYTES`，100 MB | 副檔名限 `.md` `.markdown` `.txt` `.csv` `.pdf` `.docx` `.pptx` `.xlsx` `.html` `.htm`；PDF 驗 `%PDF-`；docx／pptx／xlsx 解壓後總量 ≤ `DOCUMENT_ZIP_MAX_UNCOMPRESSED_BYTES`（500 MB）且檔案數 ≤ `DOCUMENT_ZIP_MAX_ENTRIES`（10,000）；`target_dir` 不可含 `..`、絕對路徑或反斜線（400），raw 上傳一律正規化到 `raw/` 底下 |
| `POST /api/v1/asr/transcribe`、`POST /api/v1/asr/preview`、`POST /api/speech/v1/audio/transcriptions` | `ASR_MAX_UPLOAD_BYTES`，25 MB | ffprobe 讀得出音訊；長度 ≤ `ASR_MAX_DURATION_SECONDS`（300 秒），在呼叫任何辨識引擎前檢查 |
| `POST /api/v1/avatar`（素材包） | `AVATAR_MAX_UPLOAD_BYTES`，影片＋驅動資料合計 100 MB | 影片 `.webm`（EBML magic）、驅動資料 `.gz`（gzip magic） |
| `POST /api/v1/avatar/jobs`（影片或人像） | 影片 `AVATAR_SOURCE_MAX_UPLOAD_BYTES`，200 MB；圖片 `AVATAR_SOURCE_IMAGE_MAX_UPLOAD_BYTES`，25 MB | 影片 `.mp4`／`.mov`／`.m4v` 看 `ftyp`、`.webm` 看 EBML，ffprobe 須有影像軌、長度 ≤ `AVATAR_SOURCE_MAX_DURATION_SECONDS`（60 秒）；圖片依 magic bytes 認 PNG／JPEG／WebP、驗尺寸、不檢查時長，存檔副檔名跟著實際格式（`.png`／`.jpg`／`.webp`），素材管線靠它判斷是圖片 |
| `POST /api/v1/backgrounds` | `AVATAR_BACKGROUND_MAX_UPLOAD_BYTES`，25 MB | PNG／JPEG／WebP，副檔名與內容一致 |
| `POST /api/v1/vision/describe` | `VISION_FRAME_MAX_BYTES`，10 MB（先比 base64 長度，再比解碼後大小） | 依解碼後的 magic 判斷格式並以此送判讀，用戶端帶的 `mime_type` 不採信 |
| Brain 代理（`/api/v1/*` 轉發，例如 `/api/v1/knowledge/qa/images`） | `BRAIN_PROXY_MAX_BODY_BYTES`，110 MB | 讀取請求本體時累計，超過即 413，不轉給 Brain；Brain 端另有自己的上限（見 `brain/README.md`） |

Nginx：外圈 host vhost 與 admin 容器的 `/api/` 都是 `client_max_body_size 100m`，只有 `POST /api/v1/avatar/jobs` 另開 `location` 放寬到 200m（兩層都有）。

### 後台試辨識（`POST /api/v1/asr/preview`，管理員）

multipart：`file`、`provider`（`SERVER_ASR_PROVIDERS` 之一，空白用部署預設）、選填 `project_id`、`language_routes`（逗號分隔）。帶了專案就跟 `/api/v1/asr/transcribe` 走同一個 `_transcribe_routed()`：套專案詞表、分流同時含台語與其他語言時一併跑台語判斷（只有台語時不判斷，直接回 `language: "nan"`）；差別是引擎照 `provider`，不換成 Breeze，才比得出各家聽台語的差別。回傳 `text`、`provider`（實際辨識的引擎）、`elapsed_seconds`、`language`、`language_check`、`language_routes`、`glossary`（實際送給引擎的詞表）、`suspect`、`suspect_reasons`。辨識結果含 U+FFFD（引擎亂吐出不完整字元，常見於 Breeze 在吵雜或過長的音檔上）時整句不可信：`text` 回空字串、`suspect: true`、`suspect_reasons: ["replacement_char"]`，不會把亂碼送進對話；其他情況 `suspect` 為 `false`、`suspect_reasons` 為空陣列。

### 串流 ASR（`GET /api/v1/asr/stream`，WebSocket）

端點預設依帳號保存的串流偏好選擇引擎，也接受 query `engine`，一般帳號可指定目前已授權的 `STREAM_ASR_ENGINES`，管理員保留後台試聽能力；不改帳號偏好。嵌入金鑰不可使用。批次 `r2t2` 與串流 `r2t2-live` 分開授權，串流引擎均不進 `transcribe()` 備援鏈。沒選串流、指定非串流引擎或授權被撤銷回 `not_allowed`。

R2T2 的串流網址預設由 `ASR_R2T2_URL` 推導：HTTP／HTTPS 換成 WS／WSS，保留路徑前綴並接 `/asr_stream_api_v1`；串流分開部署時可用 `ASR_R2T2_STREAM_URL` 覆寫，另需 `ASR_R2T2_SECRET_KEY`；另有獨立引擎 `r2t2-dev-live`／批次 `r2t2-dev` 接 節點 B（`ASR_R2T2_DEV_URL`＋`ASR_R2T2_DEV_SECRET_KEY`；串流同樣自動推導，`ASR_R2T2_DEV_STREAM_URL` 可覆寫），同一套握手；帳號自己選了才用，失敗不換台，也不排進其他引擎的備援順序。批次只等 `ASR_R2T2_DEV_TIMEOUT_SECONDS`（預設 20 秒）。設定不齊回 `not_configured`。握手送 `requestId`、`language`、`use_vad=true`、金鑰與 `project_asr_prompt(account, project_id)` 詞表作為 `system_prompt`；收到 `status=connected` 後才回前台 `ready`，握手或連線失敗回 `upstream_failed`。`language` 跟著這條連線生效的分流（不含台語）：只有一種語言時帶對應值（zh→`Chinese`、en→`English`、es→`Spanish`、ja→`Japanese`、ko→`Korean`），多種語言時送 `zhen` 交給 R2T2 自己判斷，沒有分流或只有台語時送 `Chinese`。批次 `/transcribe` 用同一套規則（`language_routes.r2t2_language`）。節點 B 不會判斷（`zhen` 也當中文，西日韓被當中文解碼會整句壞掉）；節點 A 的 `zhen` 能分中英西、日文不行。只有 `Chinese`／`zhen` 的輸出做簡轉繁，日韓英西原樣送出（轉換會把「学校」改成「學校」）。金鑰只由環境提供，不在錯誤或日誌輸出握手內容。

前台送 16 kHz、PCM16 單聲道 binary（通常每 100 ms、3200 bytes），Backend 累積重切為每段 5120 bytes。收到 `{"type":"end"}` 時剩餘片段補靜音至 5120 bytes，再送文字 `YOUDAO_ONETIME_ASR_STREAM_EOS`，繼續等待最後定稿；上游正常 EOS 關閉不算故障，意外關閉會回錯誤。`msg.text` 是增量：累加後轉繁體送整句 `interim`；`reset=true` 以 `final_text` 定稿，缺少或空字串則用累加文字，轉繁體後送非空 `final` 並清空累加。靜音不產生空字幕；R2T2 定稿不問 Jev。用量記 `kind=asr`、provider `r2t2-live`、model `Confucius4-R2T2`，秒數僅算原始前台音訊，不含補齊靜音。台語分流維持 Breeze 批次。

上游 `/healthz` 提供 `active_streams`、`inference.waiting`、`busy_seconds`、`last_success_seconds_ago`；`status=stalled` 表示推論卡住超過 60 秒，部署驗收需檢查。

本次隔離驗證（2026-10-01）：使用本地新 Backend 串流轉接與真實 節點 B 上游，工業示範專案兩個 Edge 聲音各 10 題；單路及同時三路各 20 句，平均逐句錯字率皆為 6.91%，各 20 則定稿、無漏句或錯誤。題庫所有 `terms` 命中 19/24（此統計包含泛用詞，不與計畫的專有名詞 13/18 混算）。測試以隔離帳號與設定執行，未寫入正式偏好或部署設定；尚未驗證部署後前台與 Brain 回答命中率，需部署後按計畫以專用測試帳號跑 `scripts/voice_e2e/run.py`。

前台 ASR 引擎選 `gemini-live` 時使用（跟 `browser` 一樣不進 `transcribe()` 的 fallback chain，帳號要在帳號頁被授權；嵌入金鑰不可用）。前台送 16 kHz 單聲道 PCM16 binary frame（約每 100 ms），Backend 轉給 Gemini `ASR_GEMINI_STREAM_MODEL`（預設 gemini-3.5-transcribe-live，`inputAudioTranscription.languageCodes` 預設 zh-TW、en-US、es-ES；前台帶 `project_id` 時另帶 `customVocabulary`，是 Brain `/brain/internal/asr-glossary` 回的專案詞表逐詞清單，最多 100 個，拿不到就不帶）。回給前台：`ready`、`interim`（講話中約每 0.5 秒）、`final`（Gemini 自己判斷講完，停頓約 0.5 秒後定稿；同一連線可連續多句）、`error`（`not_allowed`／`not_configured`／`upstream_failed`，前台退回 VAD＋批次 ASR）。前台送 `{"type":"end"}` 會讓最後一句定稿。查詢參數 `engine` 指定串流引擎時不看帳號偏好，一般帳號仍須有該引擎授權；管理員保留試聽權限，嵌入金鑰維持拒絕。用量以送出音訊秒數記 `kind=asr`、provider `gemini-transcribe-live`。台語分流開著時前台不走串流（Gemini 聽不懂台語），改用 Breeze 批次。

前台連線時帶 `project_id`、`language_routes`（query string）：`languageCodes` 依該專案的語言分流產生（zh→zh-TW、en→en-US、es→es-ES、ja→ja-JP、ko→ko-KR），沒帶專案才用 `ASR_GEMINI_STREAM_LANGUAGES`。Gemini 的定稿偶爾比最後的暫定字幕還差（「who am i」定稿成「OMI」、定稿成韓文）：兩者不同時 Backend 呼叫 Brain `POST /brain/internal/asr-judge`，由決策供應鏈判斷（最多等 1.5 秒），回傳的文字當 `final` 送給前台；逾時或失敗照定稿。每次判斷在 `backend/logs/asr_final_judge.jsonl` 記一行（時間、專案、兩段文字、選擇、分數、毫秒），用來拿真實資料驗證準度。

`client_interrupt` 分成兩種情況：未附帶 `partial_asr`，或內容為空白時，代表明確的停止控制（例如主頁停止操作），直接中斷；帶有辨識文字時，先由 `GuardAgent` 的本地規則判斷。非字串的辨識欄位會被忽略，不中斷或關閉連線。

辨識文字中的單字「停」、stop、等一下、新問題及修正要求可觸發停止；已識別的附和、繼續／否定停止語句和帶引號的背景話不單獨觸發停止。規則僅移除已識別的非中斷片語，因此「不用停，繼續說。請問明天幾點開門？」仍會因新問題中斷。以上是確定性啟發式規則，不是完整語意理解。規則判不出的未知長句改呼叫 Brain `POST /internal/decision`，由管理者設定的決策供應鏈分類；請求以 `X-Internal-Token` 驗證，`JEV_INTERRUPT_ENABLED` 預設開，最多等待 0.6 秒，逾時或所有供應商失敗維持保守停止；設 false 則未知長句一律停止。每次決策記錄 provider、model、hop 與分類結果，不記原文。

判斷為停止後，後端必須立即執行以下清理動作，避免浪費算力與頻寬：

1. **終止 LLM 生成**：如果 LLM API 支援 AbortController，立即 `abort()` 當前的請求。
2. **清空佇列**：清空該 Session 尚未丟給 TTS 的文字緩衝區，以及尚未下發的 WebSocket 佇列。
3. **更新狀態**：將 Session 的狀態重置，準備接收新的 `user_speak` 事件。

目前 WebSocket handler 會取消 Session 的可中斷工作、保留 heartbeat 等背景工作，通知已存在的 Brain live relay，並下發 `server_stop_audio`。判斷為附和／背景話時，工作與播放不變，不通知 relay，也不下發停止事件。

### 9. 錯誤處理與斷線重連 (Error Handling & Reconnection)

* **Ping/Pong 機制**：實作心跳包 (Heartbeat) 定期檢查 Kiosk 設備是否在線（頻率建議：每 30 秒，連續 3 次無回應視為斷線）。
* **死區清理**：當連線異常中斷時，務必從 `activeSessions` 中移除並釋放相關記憶體與 LLM Stream，防止 Memory Leak。
* **錯誤推播**：所有內部異常皆應封裝為 `server_error` 事件推送給前端（事件格式詳見 `00_CORE_PROTOCOL.md` 4.3 節）。

### 10. 環境變數與配置管理 (Configuration)

所有外部服務的連線資訊與行為參數，統一透過環境變數注入，禁止硬編碼 (Hardcode)。

```env
# === LLM 設定 ===
LLM_PROVIDER=openai          # openai | claude | vllm | bedrock
LLM_API_KEY=sk-***
LLM_MODEL=gpt-4o             # 預設模型名稱
LLM_STREAM=true              # 必須為 true

# === TTS 設定 ===
TTS_INDEXTTS_URL=http://shared-gpu-node:8011
TTS_INDEXTTS_DEFAULT_CHARACTER=hayley
TTS_INDEXTTS_NURSE_URL=http://nurse-tts.example:8001   # 選用：第二台 IndexTTS，選了才用
TTS_INDEXTTS_NURSE_DEFAULT_CHARACTER=hayley
TTS_VOXCPM_URL=http://voxcpm-gateway:8800
TTS_VOXCPM_API_KEY=***
TTS_VOXCPM_DEFAULT_VOICE=voxcpm2-cosy-young-female-02
TTS_COSYVOICE_URL=http://192.0.2.35:50010/v1
TTS_COSYVOICE_API_KEY=***
TTS_COSYVOICE_DEFAULT_VOICE=young-male-02
TTS_AWS_ACCESS_KEY_ID=***
TTS_AWS_SECRET_ACCESS_KEY=***
TTS_AWS_REGION=ap-northeast-1
TTS_GCP_PROJECT_ID=my-project
TTS_GCP_CREDENTIALS_JSON=/secrets/gcp-tts.json
TTS_SPEAKER_PRIMARY=brand_zh_tw_female_a
TTS_SPEAKER_SECONDARY=brand_zh_tw_female_b
TTS_OUTPUT_FORMAT=audio-16khz-32kbitrate-mono-mp3
TTS_REQUIRE_LOCALE=zh-TW      # 強制台灣中文口音
# >>> 上游逾時與斷路器（全部選填，預設與理由見 6.4）
TTS_CONNECT_TIMEOUT_SECONDS=2
TTS_NODE_BASE_SECONDS=10
TTS_NODE_PER_CHAR_SECONDS=0.1
TTS_NODE_MAX_SECONDS=120
TTS_VOXCPM_MODEL_LOAD_SECONDS=45
TTS_HANJI_TIMEOUT_SECONDS=0.8
TTS_STREAM_FIRST_BYTE_SECONDS=10
TTS_STREAM_STALL_SECONDS=10
TTS_EDGE_BASE_SECONDS=8
TTS_EDGE_PER_CHAR_SECONDS=0.03
TTS_CHAIN_FACTOR=1.5
TTS_CHAIN_MAX_SECONDS=150
ASR_CONNECT_TIMEOUT_SECONDS=2
ASR_NODE_BASE_SECONDS=8
ASR_NODE_PER_AUDIO_SECOND=0.5
ASR_NODE_MAX_SECONDS=120
ASR_CHAIN_FACTOR=1.5
ASR_CHAIN_MAX_SECONDS=180
ASR_FFMPEG_BASE_SECONDS=15
ASR_FFMPEG_PER_AUDIO_SECOND=0.2
BRAIN_PROXY_CONNECT_TIMEOUT_SECONDS=2
BRAIN_PROXY_READ_TIMEOUT_SECONDS=120
UPSTREAM_BREAKER_FAILURES=2
UPSTREAM_BREAKER_COOLDOWN_SECONDS=60
UPSTREAM_PROBE_INTERVAL_SECONDS=10
UPSTREAM_PROBE_TIMEOUT_SECONDS=1.5
# <<< 上游逾時與斷路器

# === 訊息處理層 ===
MESSAGE_DEDUP_WINDOW_MS=3000
MESSAGE_MAX_INFLIGHT_PER_SESSION=1

# === 大腦層連線 ===
BRAIN_ENDPOINT=http://localhost:8100
BRAIN_TIMEOUT_MS=5000         # 呼叫大腦層逾時

# === 網關層連線 ===
GATEWAY_ENDPOINT=http://localhost:8050
GATEWAY_INTERNAL_TOKEN=change-me-in-production

# === WebSocket 伺服器 ===
WS_PORT=8080
WS_PING_INTERVAL_MS=30000    # 心跳頻率
WS_PING_TIMEOUT_COUNT=3      # 幾次無回應視為斷線

# === 併發與限流 ===
MAX_CONCURRENT_SESSIONS=50
CHUNK_PUNCTUATION=，。？！；：  # 標點截斷字元集
```

### 11. 健康檢查端點 (Health Check)

後端必須暴露 HTTP 健康檢查端點，供負載平衡器 (Load Balancer) 與監控系統探測：

```
GET /health

回應範例：
{
  "status": "ok",
  "active_sessions": 12,
  "uptime_seconds": 86400,
  "version": "1.0.0",
  "dependencies": {
    "brain": "ok",
    "tts": "ok",
    "llm": "ok"
  }
}
```

* `status`：`ok` | `degraded` | `error`
* `dependencies`：各上游服務的即時健康狀態

### 12. 效能監控指標 (Performance Metrics)

後端應暴露以下指標供 Prometheus / Grafana 等監控工具收集：

| 指標名稱 | 類型 | 說明 | 目標 |
|----------|------|------|------|
| `vman_ttfb_ms` | Histogram | 首字節延遲（user_speak → 第一個 stream_chunk） | < 1000ms |
| `vman_tts_latency_ms` | Histogram | 單句 TTS 合成耗時 | < 500ms |
| `vman_active_sessions` | Gauge | 當前 WebSocket 連線數 | < MAX |
| `vman_llm_tokens_per_sec` | Gauge | LLM 吞吐速率 | > 30 tok/s |
| `vman_chunk_queue_depth` | Gauge | 等待 TTS 處理的文字佇列深度 | < 5 |
| `vman_error_total` | Counter | 錯誤次數（按 error_code 分類） | 最小化 |
| `vman_tts_fallback_hops_total` | Counter | TTS 從一條路由換到下一條的次數（label：`from_target`、`to_target`；原因在 `tts_fallback_hop` log） | 越低越好 |
| `vman_tts_chain_exhausted_total` | Counter | 整條 TTS 路由鏈都失敗的次數 | 0 |

#### 官方前台診斷紀錄

`POST /api/v1/metrics/client-event` 需帳號認證（`get_current_account`）。欄位驗證通過後回 204，每筆加上 `received_at`、`user_id`、`username` 並寫成一行 JSON。預設路徑為 `backend/logs/client_events.jsonl`，可用 `CLIENT_EVENT_LOG` 指定。寫檔出錯時記錄 warning 並回 204。

| 請求欄位 | 型別與限制 |
|----------|------------|
| `event` | 必填。可用 `page_open`、`load_failed`、`load_retry`、`autoplay_blocked`、`autoplay_unlocked`、`audio_stalled`、`audio_recovered`、`video_stalled`、`video_recovered`、`reload_offered`、`reload` |
| `page_id`、`at` | 必填。頁面 ID 1～64 字元、用戶端 ISO 時間最長 40 字元 |
| `failure_type`、`detail`、`browser` | 字串，最長分別為 48、300、32 字元，預設空字串 |
| `project_id`、`session_id` | 字串，各最長 128 字元，預設空字串 |
| `attempt` | 0～100 的整數，預設 0 |
| `user_activated`、`online` | 布林值，預設分別為 `false` 和 `null`，`online` 可為 `null` |
| `visibility` | `visible`、`hidden` 或空字串，預設空字串 |
| `raf_fps` | 0～240 的數值或 `null`，預設 `null` |
| `video` | 預設 `null`。有值時包含 `paused`（布林）、`ready_state`（整數 0～4）、`network_state`（整數 0～3）、`current_time`（非負秒數）、`error_code`（整數或 `null`） |

`POST /api/v1/metrics/turn` 接受選填 `client`，包含上表的 `user_activated`、`raf_fps`、`video`，以及選填的 `failure_type` 字串，預設空字串。省略 `client` 的舊請求照常回 204，紀錄寫入 `backend/logs/turn_timing.jsonl`，可由 `TURN_TIMING_LOG` 改路徑。兩路由遇到未知欄位或欄位驗證不符時回 422。

### 13. 優雅關機 (Graceful Shutdown)

當伺服器收到終止訊號時，必須有序地清理資源，避免使用者體驗中斷：

1. **收到 `SIGTERM` / `SIGINT`**：
   * 停止接受新的 WebSocket 連線。
   * 標記伺服器為 `draining` 狀態（健康檢查返回 `degraded`）。
2. **等待進行中 Session**：
   * 設定最大等待時間 (如 30 秒)。
   * 已在進行中的 LLM 串流、TTS 合成允許完成。
3. **超時後強制關閉**：
   * 向所有殘餘 Session 發送 `server_error` (`SESSION_EXPIRED`)。
   * 關閉所有 WebSocket 連線。
   * 釋放所有記憶體與外部連線。

```javascript
// 概念範例
process.on('SIGTERM', async () => {
  server.close();            // 停止接受新連線
  healthStatus = 'degraded';

  await Promise.race([
    waitForAllSessions(),    // 等待進行中 Session 完成
    sleep(30000)             // 最多等 30 秒
  ]);

  cleanupAllSessions();
  process.exit(0);
});
```
> **實作現況**：以 FastAPI `lifespan` context manager 實作 graceful shutdown，關閉 httpx client pool、Redis 連線及 temp storage cleanup。

### 14. 日誌規範 (Logging)

所有日誌必須採用結構化 JSON 格式 (Structured Logging)，方便後續 ELK / Loki 等日誌系統查詢：

```json
{
  "timestamp": "2026-03-11T11:00:00.000Z",
  "level": "info",
  "service": "vman-backend",
  "client_id": "kiosk_01",
  "session_id": "sess_abc123",
  "event": "tts_complete",
  "chunk_id": "msg_001_chunk_01",
  "duration_ms": 320,
  "message": "TTS synthesis completed"
}
```

### 15. 與網關層整合 (Gateway Integration)

後端作為「神經中樞」，必須接收來自 Gateway 的增強訊息並轉發給大腦。

#### 15.1 內部增強介面 (Internal Enrichment)
* **POST `/api/v1/internal/enrich`**（只給容器之間呼叫，帶 `X-Internal-Token`）
* **Payload**: `trace_id`、`session_id`、`enriched_context`、`media_refs`、`project_id`、`persona_id`（詳見 `04_GATEWAY_SPEC.md`）
* **行為**:
    1. 驗證 `GATEWAY_INTERNAL_TOKEN`。
    2. 根據 `session_id` 找到活躍的 WebSocket。
    3. 將 `enriched_context` 暫存於 Session 狀態。
    4. 當下一個 `user_speak` 抵達時（或若為非同步通知則直接），將增強內容送往大腦層。

#### 15.2 狀態轉發 (Status Relay)
當 Gateway 回報插件狀態（如攝影機斷線）至後端時，後端應透過 WebSocket 發送 `gateway_status` 事件告知前端。

### 16. 知識庫管理介面 (Knowledge Base Management)

為了支援 OpenClaw/openVman 的 RAG 知識庫管理，後端需提供一組文件管理 API，對接 `~/.openclaw/workspace/` 目錄。

#### 16.1 文件管理 API
* `GET /brain/knowledge/base/documents`：取得工作區的檔案樹結構。
* `GET /brain/knowledge/document?path=...`：讀取指定的 Markdown 檔案內容。
* `PUT /brain/knowledge/document`：儲存/更新 Markdown 檔案，儲存後應觸發自動重新索引。
* `POST /brain/knowledge/upload`：上傳轉換後的 Markdown 文件並觸發知識重建。
* `POST /brain/knowledge/raw/upload`：保存原始檔案（PDF/DOCX/PPTX/XLSX）到 `workspace/raw/`，不直接索引。
* `POST /brain/knowledge/raw/preview`：匯入前只讀檢查 `raw/` 的問答表，不寫任何東西；需要該專案的知識庫編輯權，廠商帳號也開放。
* `POST /brain/knowledge/raw/commit`、`GET /brain/knowledge/raw/commit/status`：在背景把 `raw/` 的檔案匯入知識庫並查詢逐檔結果，`paths` 可限定這一批，`decisions` 帶匯入前檢查的逐題決定與補傳圖片。
* `GET`、`DELETE /brain/knowledge/raw/pending`：列出或移除等待匯入的檔案。
* `DELETE /brain/knowledge/document`：刪除文件或資料夾。
* `POST /brain/knowledge/move`：移動文件或資料夾，支援拖拽操作。

#### 16.2 自動索引流程 (Auto-Indexing Pipeline)
當文件被 `PUT` 或 Markdown `upload` 成功後，後端應非同步觸發 `LanceDB` 的重新索引任務，並透過 WebSocket 的 `gateway_status` 通知前端進度。原始檔保存與文件轉換由 Gateway 的 pdf-inspector / Docling / AnyDoc ingestion 管線負責；Brain 不直接解析 binary 辦公文件。

### 17. Token Usage 查詢介面

Backend 以 `GET /api/v1/usage/summary`、`GET /api/v1/usage/timeseries` 與 `GET /api/v1/usage/events` 提供已驗證帳號的
LLM token 用量查詢，並以 `X-Internal-Token` 轉送至 Brain 的
`/brain/usage/*`。正式管理員可指定 `user_id`；一般或臨時帳號傳入的
`user_id` 必須覆寫成自身帳號 ID。設了資源上限的管理員只看得到範圍內的專案：
指定範圍外的 `project_id` 回 404；沒指定時改帶 `project_ids`（範圍內的全部
專案，可重複；範圍是空的就帶一個空值，Brain 一筆都不回）。Brain catch-all
proxy 必須阻擋 `usage` 路徑，避免繞過此帳號範圍限制。

`summary` 只轉送 `group_by`、帳號／專案／session／類型與時間篩選；`events`
只轉送 `limit`、帳號／專案／session／trace／類型與時間篩選。未知或屬於
另一個 endpoint 的 query 參數不得轉送。

`timeseries` 轉送 `bucket`（hour/day/month）、`group_by`、`limit`（1–50）、
`report_timezone`（UTC/Asia/Taipei，預設 UTC），及帳號／主體／專案／session／類型與時間篩選。
回傳 `bucket`、`report_timezone`、`group_by`、`periods`、`series`、`points`；
有分組時使用 `series`，未分組時使用 `points`。時間桶先轉成報表時區，再按小時／日／月歸類；
UTC 起訖篩選與帳號權限限制不變，不支援的報表時區回傳 400。

**Admin「用量」頁。** `frontend/admin/src/pages/Usage.tsx` 是上述端點的
前台，導覽鍵為 `Usage`，所有已登入帳號都看得到（後端已依帳號範圍收斂資料，
不需再加前端權限判斷）。篩選列提供日期區間（預設最近七天）、專案、主體類型
（全部／帳號／Embed 金鑰）與選填的主體 ID；日期會在 `frontend/admin/src/api/usage.ts`
將台北開始日午夜與結束日次日午夜轉成 UTC `since` / `until`，採用
`created_at >= since AND created_at < until`。例如選 2026-09-10，送出
`since=2026-09-09T16:00:00+00:00`、`until=2026-09-10T16:00:00+00:00`。
預設最近七天、趨勢圖與事件顯示均採 `Asia/Taipei`，頁面明示時區，不受瀏覽器時區影響。

頁面呼叫一次 `group_by=model` 的 summary 與一次 `limit=100` 的 events。
趨勢另呼叫 timeseries（`report_timezone=Asia/Taipei`）；選取 model 以外的分組時，
另查該維度的 summary，圖表保留前 8 名，其餘併為「其他」。
Ledger 沒有 `provider` 這個分組維度，但 `group_by=model` 每一列都同時帶
`provider` 與 `model`，所以「依 Provider」表是在前端就地摺疊出來的，省一次
請求也保證兩張表數字一致。summary 不回傳延遲，因此平均延遲與各分組延遲都
取自事件視窗。

「平均每個對話回合的 LLM 呼叫數」＝事件視窗內 `kind="chat"` 的呼叫數 ÷ 不重複
的 `(session_id, trace_id)` 回合數；沒有 `trace_id` 的事件各自算一個回合，避免
被併成同一格而低估。這個數字只反映已載入的事件視窗，頁面上會標明。最近事件
表以 `trace_id` 分組並加左側色條，讓同一回合的多次呼叫視覺相鄰，讀者才看得出
一個回合為什麼花了一次或多次呼叫。

### 18. Embed 金鑰主體 (Embed Key Principal)

外部網站以 `X-Embed-Key` 標頭嵌入時，Backend 把該請求解析成一個受限主體：
`AccountType.EMBED`、`AuthTransport.EMBED_KEY`，並在 `CurrentAccount.embed_key`
帶上金鑰紀錄。金鑰在 middleware 中「先於」cookie 與 bearer 驗證，同時帶
session cookie 與 `X-Embed-Key` 時一律以金鑰為準；embed 主體不會拿到 session，
每個請求都重新驗證。

金鑰 ID 由伺服器產生，格式為 `ovk_` 加 24 個 base32 小寫字元。它是公開識別碼
而非密鑰，因此每次讀取都完整回傳；真正的保護來自來源白名單與每把金鑰的用量上限。

**路由允許清單。** embed 主體只能存取下列路徑，其餘一律在進入 handler 前回 403：

| 方法 | 路徑 |
|---|---|
| POST | `/api/v1/chat` |
| POST | `/api/v1/chat/stream` |
| GET | `/api/v1/characters` |
| GET | `/api/v1/tts/providers` |
| POST | `/api/v1/tts/stream` |
| POST | `/v1/audio/speech` |
| GET | `/api/v1/health` |
| GET | `/static/characters/{char_id}/*` |
| GET | `/api/v1/personas/greeting` |
| GET | `/api/v1/knowledge/qa/nodes` |
| GET | `/api/v1/knowledge/qa/nodes/{id}/merged` |
| GET | `/api/v1/knowledge/qa/images/{id}` |
| OPTIONS | 以上路徑的 preflight |

**快速問答只給公開版（2026-12-04）。** 嵌入金鑰讀快速問答時，Backend 照常把專案綁成金鑰的專案並帶 `X-Principal-Type: embed_key` 轉給 Brain；Brain（`knowledge/qa_public.py`）看到這個身分就只回前台會顯示的內容：隱藏的分類連同只掛在它底下的分類、隱藏的題目都拿掉，題目樹只留 `node_id`、`label`、`order`、`child_ids`、`qa_entries`（`question`、`full_question`、`image_id`）、`children`，展開只留 `index`、`q`、`a`、`img`、`url`；隱藏或不存在的分類展開回 404。圖片只給有顯示的題目引用到的檔案，其餘（孤兒圖、只有隱藏題用到的圖）回 404，跟檔案不存在一樣。可見圖片清單算一次要讀過所有分類的 QA 文件，所以快取起來：題目樹檔案（`.qa_nodes.json`）一改就重算，只改 QA 文件顯示欄時最多 60 秒後生效。後台與其他身分照舊拿完整資料。

**拒絕與限流狀態碼。** 金鑰不存在或已停用回 401；缺少 `Origin`、`Origin` 不在
白名單、路徑不在允許清單、client 帶的 `project_id` 與金鑰綁定的專案不同、
或請求的角色不是金鑰的預設／額外允許角色，皆回 403；超過
`rate_limit_per_minute`（行程內滑動視窗）或 `daily_request_quota`
（存在 auth 資料庫的每日計數）回 429 並附上 `Retry-After`。preflight 只驗身分與
來源，不計入用量，否則一次真實請求會扣掉兩次額度。每個請求的最後使用時間與每日計數在同一次寫入完成，由每個 worker 程序的一條背景執行緒依序寫入，請求不等它（磁碟慢時一次 commit 可能佔住寫入鎖好幾秒）。每日配額以台北日（Asia/Taipei，午夜歸零）計算，由計數器原子完成「計入這一次並回傳當天總數」，併發請求不會一起通過最後一筆額度，被拒的請求照樣計入。`BACKEND_WORKERS > 1` 時計數放在 Redis，鍵為 `vman:embed-daily:{key_id}:{YYYY-MM-DD}`（用 Lua 腳本 INCR，過期 2 天），多個 worker 共用；鍵不存在時才讀一次 auth 資料庫該日的筆數當起點（`SET NX` 後再 INCR），所以重啟或 Redis 資料遺失後不會從 0 重來。單一 worker，或 Redis 出錯時（記 `embed_daily_counter_redis_failed` 警告，請求照常處理），退回這個程序內的計數，同樣在第一次用到某 key 某日時以資料庫該日筆數為起點，此時多個 worker 各自計數。讀資料庫失敗以 0 為起點並記 `embed_key_quota_read_skipped` 警告。配額超過時 `Retry-After` 為距離下一個台北午夜的秒數（至少 1）。資料庫舊列存的是 UTC 日期字串：上線當天的起點是同日期的 UTC 列，不含當天台北 00:00～08:00 的請求（記在前一天的 UTC 日期下），所以上線當天會少算這段用量；不做遷移，隔天起就是純台北日。背景寫入（帶請求當下的台北日期）只負責後台用量頁讀的紀錄，不參與配額判斷。寫入失敗記 `embed_key_bookkeeping_skipped` 警告。Auth DB 連線用 `PRAGMA synchronous = NORMAL`（WAL 下不會損毀，主機斷電時可能少最後幾筆）。

**CORS。** 只有 embed 主體的回應，以及帶著有效金鑰與白名單 `Origin` 的
allowlisted preflight（回 204），才會帶上 `Access-Control-Allow-Origin`、
`Vary: Origin`、`Access-Control-Allow-Headers: Content-Type, X-Embed-Key` 與
`Access-Control-Allow-Methods`，且一律不帶 credentials 旗標。cookie 與 bearer
維持既有的同源行為。

**用量歸屬。** 轉送 Brain 時額外帶上 `X-Principal-Type: embed_key` 與
`X-Principal-Id: <key_id>`（session 帳號則是 `user` 與帳號 ID）。這兩個標頭只由
Backend 產生，呼叫端自帶的同名標頭會被濾掉。Brain 的 usage ledger 以
`principal_type` / `principal_id` 兩個欄位記錄，`/api/v1/usage/*` 可用
`principal_type`、`principal_id` 篩選，`group_by=principal` 可依金鑰彙總。

Brain Live 的內部 WebSocket 也沿用這些身分標頭及 `X-OpenVMan-User-ID`、
`X-OpenVMan-Role`；由 Backend 的已驗證帳號產生，`relay_init` payload 不可
覆寫身分。Live 秒數於回合完成或關閉時入帳，關閉會等待已開始的計量寫入，
不遺漏中途離開的回合，也不重複記錄已完成的回合。

**管理介面。** `GET/POST /api/v1/embed-keys` 與
`PATCH/DELETE /api/v1/embed-keys/{key_id}` 僅限管理員。建立時至少要有一個
來源，格式必須是精確的 `scheme://host[:port]`（不接受 `*`、缺 scheme、或帶路徑），
專案必須存在（否則 404），上限值最小為 1，省略時採 60 次/分與 1000 次/日。
設了資源上限的管理員只列得出、只建得了、只改得了範圍內專案的金鑰；範圍外的
專案與金鑰一律回 404，跟不存在一樣。建立與修改時，`default_character_id` 與
`allowed_character_ids` 也必須在他的上限內或屬於上限內專案，否則同樣回 404；兩者去掉前後空白後儲存。ROOT 與未設限的管理員管全部。
金鑰資料存在 auth 資料庫的 `embed_keys` 與 `embed_key_daily_usage` 兩張表，
由既有的 migration 機制（v8）建立。所有設定都掛在金鑰上，不引入新的環境變數。
列表與寫入 API 使用布林欄位 `web_search_access` 控制該金鑰的網路搜尋能力。
新建金鑰預設關閉，既有金鑰升級後保留開啟，更新金鑰時省略欄位保留原值。


### 壓測暫時開放（2026-12-02）

主持人暫時開放官方前台給同事測，同事掃印好的 QR（`/loadtest`）免登入進場。規劃與前台的部分見 `docs/plans/loadtest.md`。

| 方法與路徑 | 權限 | 行為 |
|---|---|---|
| `GET /api/v1/loadtest/session` | admin／ROOT | `{open, entry_path, project_id, opened_at, closes_at, remaining_seconds, opened_by_you, joins, cleanup_pending}`。ROOT 與開放者看得到 `project_id`、`opened_at`、`joins`；其他 admin 只看得到 `open`、`closes_at`、`remaining_seconds`（另三欄為 null）。`joins` 是進場次數（見下），計數讀不到時為 null。`cleanup_pending` 是已結束但對話還沒從 Brain 清掉的場次數，只算這位管理員能管的（ROOT 或開放者）；讀之前會先把已到期、批次被撤銷或帳號都不能用的場次記成結束，不必等有人按關閉就算得到。沒開放時 `open: false` |
| `POST /api/v1/loadtest/session` | admin／ROOT | body：`{project_id, voice_provider, voice_id, character_id, background_id = "", duration_minutes = 120}`（10～720 分鐘），`character_id` 必填，多餘欄位（例如舊的 `grants`）422。後端自己組授權：專案只有這一個，加上這個聲音與人物，背景選填。已有開放中的回 409；資源不存在、超出自己的授權範圍或預設不合法回 422。成功回 201 與上面的狀態 |
| `POST /api/v1/loadtest/session/close` | ROOT 或開放者 | 先把已經結束的場次記成結束，再撤銷進行中這批臨時帳號，撤銷成功才記下關閉；撤銷失敗照常回錯誤，不會假裝關掉。接著清對話（見下）。回 `{open: false, ..., conversations_deleted, cleanup_pending}`：`conversations_deleted` 是這次刪掉的對話數，`cleanup_pending` 是還沒清掉、留到下次再清的場次數。進行中（或開放途中的占位）由其他 admin 關回 403，什麼都不改。沒開放時回 200 `open: false`（仍會清自己能管的已結束場次） |
| `POST /api/v1/loadtest/session/cleanup` | admin／ROOT（壓測帳號 403），`Cache-Control: no-store` | 只清對話、不關也不撤銷任何場次：先把已經結束的場次記成結束，再清這位管理員能管的已結束場次。別人正在進行的壓測不受影響。回應跟關閉同一個形狀，但 `open` 與其他狀態欄位照 `GET /session` 的規則反映目前有沒有開放 |
| `POST /api/v1/loadtest/join` | 公開（middleware 放行），只收同站請求（`Origin` 必須與 Host 相同，否則 403） | body 可省略（視同 `{}`）。開放中：從這批還能用的帳號（沒停用、憑證沒到期）隨機挑一個，設 `openvman_session` cookie，回 `{project_id, closes_at, remaining_seconds}`。已持有本場帳號的 cookie 時沿用同一個帳號。帶著別的帳號的有效工作階段 cookie 時回 409，除非 `replace_existing: true`。沒開放、已到期、這批已撤銷或帳號都不能用回 404 |

- **開放流程**：先在任何交易之外做完 5 次 bcrypt；再在一個寫入交易裡把已經結束的列補上 `closed_at`（到期、批次撤銷或帳號都不能用、或占位超過 5 分鐘），插入 `batch_id = NULL` 的占位列（唯一索引撞到就是 409，這時還沒建任何帳號）；接著建臨時帳號批次並在同一個交易內啟用（`first_used_at` = 開放時間，`expires_at` = 開放結束），最後把批次掛到占位列。建批次或掛批次失敗時撤銷已建的批次、關掉占位列，再回原本的錯誤。
- **帳號**：一批 5 個，`users.loadtest = 1`，不開後台、不當展示機台、不開 AI 整理與網路搜尋。密碼只存雜湊、不存可解回的密文、也不回傳，沒有人知道；`/api/v1/auth/temporary-login` 與 `/admin-temporary-login` 對壓測帳號一律 401。帳號頁對壓測批次開後台權限（`PATCH /api/v1/temporary-accounts/batches/{id}/admin-portal-access`）回 409。
- **帳號資料**：`/api/v1/auth/me` 與 `/api/v1/auth/session` 的帳號資料帶布林欄位 `loadtest`，官方前台據此啟用壓測模式。
- **join**：整支只有唯讀交易、只簽 token。判斷「是否已登入別的帳號」只看 `openvman_session` cookie（不走 API key、Bearer、embed key）。token 到期 = min(開放結束, 憑證到期)；cookie `max_age` 與回應的 `remaining_seconds` 再以工作階段上限（`AUTH_SESSION_LIFETIME_SECONDS`）截短。5 個帳號隨機分配，分散 Brain 每個帳號的請求上限。
- **現況只有一個來源**：`LoadtestRepository.current(now)`（`runtime.loadtest`）在一個唯讀交易裡 join 場次、批次、憑證與帳號，回傳場次與還能用的帳號；`GET /session`、開放時的 409、join、關閉都用它。時間一律轉成 UTC 再比較。
- **壓測帳號只能做前台問答**：middleware 對 `users.loadtest = 1` 的帳號套白名單（`app/auth/loadtest_access.py` 的 `loadtest_route_allowed`），其餘一律 403（`壓測帳號只能使用前台問答。`）。白名單是官方前台問答流程會打的路徑：`/api/v1/auth/me`、`POST /api/v1/auth/logout`、`GET /api/v1/me/capabilities`、`GET/PUT /api/v1/settings/my-preferences`、`GET/PUT /api/v1/settings/my-asr-provider`、`GET /api/v1/projects`、`GET /api/v1/projects/{id}/resources`、`GET /api/v1/personas`、`GET /api/v1/personas/greeting`、`GET /api/v1/tts/providers`、`GET /api/v1/backgrounds`、`GET /static/backgrounds/...`、`GET /api/v1/avatar`、`GET /api/v1/language-routes`、`GET /api/v1/knowledge/qa/nodes`、`GET /api/v1/knowledge/qa/nodes/{id}/merged`、`GET /api/v1/knowledge/qa/images/{id}`、`POST /api/v1/chat`、`POST /api/v1/chat/stream`、`POST /api/v1/tts/stream`、`POST /v1/audio/speech`、`POST /api/v1/asr/transcribe`、`POST /api/v1/voice/interrupt`、`GET /api/v1/vision/health`、`POST /api/v1/vision/describe`、`POST /api/v1/vision/reset`、`POST /api/v1/metrics/turn`、`POST /api/v1/metrics/client-event`。對話匯出、知識文件原文、帳號與臨時帳號管理、壓測開關都碰不到。前台加新的呼叫時要一起加進白名單，否則壓測時整頁變成「權限不足」。
- **即時語音 WebSocket**（`/api/v1/ws/{client_id}`）：壓測帳號跟廠商帳號一樣，必須先送 `client_init` 並通過專案授權，才處理其他事件；沒先初始化就送事件會被以 1008 關閉，不會開 relay（否則 Brain 不知道專案，會落到全站預設專案）。
- **帳號頁不列出**：`GET /api/v1/temporary-accounts/batches` 略過壓測批次（帳號 `loadtest = 1`），由壓測主持頁管理；用批次 id 呼叫的撤銷等接口照常可用。
- **共用訪客**：壓測帳號的前台設定（`/api/v1/settings/my-preferences`）跟嵌入金鑰一樣讀回空的、寫入不落 auth DB；`PUT /api/v1/settings/my-asr-provider` 也不落地。
- **關閉**：沿用臨時帳號批次的撤銷：停用帳號、`token_version` 加一，已簽出的工作階段下一個 HTTP 請求就是 401。這批先在帳號頁被撤銷時，`GET /session` 讀作沒開放、join 回 404，不必關閉就能直接再開放。
- **關閉時清對話**：Brain 的對話記著開啟者（`sessions.owner`、`conversations.owner`，`user:<帳號 id>`）。關閉與清理對每一場 `closed_at` 有值、`cleared_at` 為空、這位管理員能管的場次，取開放時記下的這批帳號（`account_ids`；這欄加上前開的場次才退回從 `temporary_credentials` 查）呼叫 Brain `POST /brain/internal/conversations/delete-owned`（`{project_id, owners: ["user:<id>", ...]}`，內部 token，逾時 20 秒），成功才寫 `cleared_at`。帳號清單是空的（舊場次、帳號又被刪光）就不呼叫 Brain、也不記清掉，記 warning 留著待清。第一次呼叫 Brain 失敗就停，剩下的留著下次再清。順序固定是撤銷、記關閉、再清，Brain 連不上不會讓關閉失敗。到期、在帳號頁被撤銷、或被下一次開放自動結案的場次也在這裡補清，所以主持頁看到 `cleanup_pending > 0` 時按一次關閉或清理即可。清完待清的之後，24 小時內清過的場次會再請 Brain 刪一次（關閉當下還在跑的回合、撤銷後還沒斷線的即時語音，會在清完之後才寫入），這一輪失敗只記 log，不影響 `cleared_at` 與 `cleanup_pending`。只刪這批帳號開的對話：別人的對話、開啟者欄位加上前的舊對話、壓測帳號續接的既有對話都不會被刪；測試專案已經刪掉時 Brain 回 `deleted: 0`，當成清完（見 Brain README「記憶」）。
- **進場次數**：join 每簽出一個新的工作階段加一（同一支手機帶本場 cookie 重掃、沿用原帳號不算；換帳號或清掉 cookie 再掃會再算），存在 `runtime.loadtest_joins`：`BACKEND_WORKERS` 大於 1 時放 Redis（`openvman:loadtest:joins:<場次 id>`，保留到場次結束後一小時自己過期），否則放記憶體。計數失敗只記 log，不擋 join。這是進場次數，不是人數：五個帳號共用，人數推不回來。
- **資料**：migration 30（在 ROOT 重建 `users` 之後才跑，跟 `kiosk` 一樣不放進 `_MIGRATIONS`）新增 `users.loadtest INTEGER NOT NULL DEFAULT 0` 與 `loadtest_sessions(id, project_id, batch_id NULL → temporary_account_batches, opened_by, opened_at, closes_at, closed_at, closed_by)`；成員一律由 `temporary_credentials.batch_id` 查。部分唯一索引保證同時只有一筆未關閉，所有 Backend process 共用。migration 31 新增 `loadtest_sessions.cleared_at`（對話清掉的時間，NULL 表示還沒清）與 `loadtest_sessions.account_ids`（開放時這批帳號 id 的 JSON 陣列；帳號被刪時 `temporary_credentials` 會跟著刪，清對話不能靠它找人）。兩欄各自缺才補，已記過第 31 版的資料庫也會補上。
- **已知限制**：
  - 開放流程在建好批次、還沒掛上場次之間被殺掉時，會留下一批沒人用的壓測帳號：沒人知道密碼、`temporary-login` 擋掉、join 只用已掛上的批次，所以拿不到工作階段；占位列 5 分鐘後自動作廢，帳號留到原本的到期時間，可在帳號頁撤銷。
  - 撤銷後，已經建立的 WebSocket（即時語音、串流辨識）不會被主動切斷，會持續到斷線為止；新的連線與 HTTP 請求會被擋。
  - 關閉後才寫入的回合（串流中的文字問答、還沒斷線的即時語音）帶著開啟者，24 小時內的關閉或清理會補刪；超過 24 小時才寫入的要到後台對話紀錄手動刪。
  - 開啟者欄位上線前開過的壓測場次，對話沒有開啟者，清不到。
  - `account_ids` 加上前開的場次，帳號又被刪光時找不到要清誰，會一直算在 `cleanup_pending`。

### 帳號最後登入時間（2026-10-15）

- `users.last_login_at`（TEXT，可為 NULL，ISO 8601 UTC），由 migration 22（`add_users_last_login_at`）在 ROOT 重建 `users` 之後補上，跟 `kiosk` 一樣不放進 `_MIGRATIONS`。NULL 表示升級後還沒登入過。
- 寫入時機只有登入成功：`/api/v1/auth/login`、`/admin-login`、`/temporary-login`、`/admin-temporary-login`。密碼錯、停用、沒有後台權限（403）、臨時批次過期都不寫；不改 `updated_at`、不寫 `auth_audit_events`。改自己密碼（`POST /api/v1/auth/password`）會換發 session 但不算登入。API key 與 Embed key 驗證不寫這欄。
- 後台帳號 payload（`GET /api/v1/users` 與 `/api/v1/users/...` 各操作的回應）帶 `last_login_at` 與 `api_key_last_used_at`；後者是該帳號所有 API key（含已撤銷）`account_api_keys.last_used_at` 的最大值，沒用過為 `null`。`/api/v1/auth/me` 與登入回應不帶這兩欄。

### 展示機台帳號與密碼確認（2026-10-06）

- `users.kiosk`（0／1，預設 0）。帳號 payload（`/api/v1/auth/me`、登入與臨時登入回應、`GET /api/v1/users`）帶 `kiosk`；前台據此一律進入訪客模式。
- 設定：`PUT /api/v1/users/{id}/access`（`kiosk` 選填，省略不變）、`POST /api/v1/users` 與角色調整的 `access.kiosk`、`POST /api/v1/temporary-accounts/batches` 的 `kiosk`。權限沿用 `ensure_can_manage_account`；改 `kiosk` 不遞增 `token_version`，使用中的機台不會被登出。
- `GET /api/v1/auth/session`：免驗證，前端開頁判斷登入狀態用。已登入回 `{"account": <帳號 payload>}`，沒登入或憑證失效回 200 `{"account": null}`。要明確驗證身分的 API 呼叫端仍用 `GET /api/v1/auth/me`（未登入回 401）。
- `POST /api/v1/auth/verify-password`：body `{"password"}`，需登入（cookie 或 bearer）。核對目前帳號的 `password_hash`（臨時帳號即其臨時密碼）；符合回 204、不發 cookie、不換 session；不符回 400 `密碼不正確`（不用 401，前台會把 401 當 session 失效而登出）；embed key 身分 403。`FailedAttemptLimiter` 依帳號記在記憶體：5 分鐘內失敗 5 次後回 429 `嘗試太多次，請稍後再試` 並帶 `Retry-After`，成功歸零；重啟歸零、多副本各自計數。
