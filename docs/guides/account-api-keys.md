# 帳號 API key 整合

API key 適用可信任的後端程式、CLI 與服務之間的串接。每把 key 對應一個正式帳號，沿用其角色與當下的資源權限；root 的 key 可操作 root 的應用 API，admin 的 key 仍受 admin 管理階層與資源上限限制。

## 建立與管理

後台「專案與權限 → API 金鑰」網址為 `/admin/access/api-keys`，公開子路徑部署需加 `/openvman`。ROOT 與管理員可建立自己的金鑰，也可在權限範圍內替一般帳號代發。內部一般帳號可查看、修改期限及撤銷自己的既有金鑰，廠商帳號的金鑰由有權限的管理員管理。

輸入用途名稱，建立時預設不設到期時間。取消勾選後，欄位會帶入 90 天後的時間，可再調整。建立後完整 key **只顯示一次**；複製後關閉，之後列表只提供識別前綴、期限、最近使用與請求次數。遺失時建立新 key 並撤銷舊 key。每個串接對象分別建立，便可獨立停用與查用量。

在未撤銷的金鑰旁按「改到期日」，可保留原金鑰並設定未來的到期時間，或選擇不設期限。已到期的金鑰也能修改，期限更新後原金鑰可再次通過到期檢查。已撤銷的金鑰無法修改期限或重新啟用。

以下管理 API 皆需帳號登入 session（JWT Bearer 或同來源 Cookie）。

| 方法與路徑 | 請求 | 回應 |
|---|---|---|
| `GET /api/v1/api-keys` | 選填 query `user_id`，省略為自己 | `{"keys": [metadata, ...]}` |
| `POST /api/v1/api-keys` | JSON `label`、選填 `user_id`、`expires_at` | 201；metadata 加上僅這次提供的 `key` |
| `PATCH /api/v1/api-keys/{key_id}` | JSON `{"expires_at": "2027-01-10T00:00:00Z"}` 或 `{"expires_at": null}` | 200；回傳更新後的 metadata，欄位與列表項目相同 |
| `DELETE /api/v1/api-keys/{key_id}` | key 識別 ID | `{"ok": true}`；撤銷並保留紀錄 |

`label` 需 1～120 字元；`expires_at` 為含時區的未來 ISO 8601 時間，例如 `2027-01-10T00:00:00Z`，或 `null` 表示不設期限。臨時帳號不可持有長期 key。管理別人的 key 沿用帳號管理階層，不允許 admin 管理 root 或不在其管理範圍內的帳號。

ROOT 可替正式帳號發行。admin 可替自己建立的內部正式一般帳號代發，或在獲得「管理廠商帳號」旗標後替正式廠商一般帳號代發。發行當下的全部有效資源須在管理員的有效資源內。替其他 admin 發行需 ROOT。admin 仍可依既有階層查看、撤銷其能管理的 admin key。發行後使用所屬帳號當下的專案與資源權限。

`PATCH` 必須帶 `expires_at` 且禁止額外欄位。修改他人的金鑰需符合代發的帳號層級與資源上限；以 admin 身分發出的金鑰（`issued_role` 不是 `user`）只有 ROOT 能改，帳號後來被降級也一樣。期限以 UTC 儲存，稽核事件 `api_key.expiry_changed` 記錄 `key_id`、`previous_expires_at` 與 `expires_at`。更新回應只含 metadata。

- 401：缺少有效的登入 session。
- 403：帳號或資源超出管理範圍、廠商帳號操作自己的金鑰，或以帳號 API key／Embed key 呼叫。
- 404：金鑰不存在。
- 409：金鑰已撤銷，`detail` 為 `API key has been revoked`。
- 422：欄位缺漏、多餘或格式錯誤，或時間缺少時區、不在未來。

撤銷超過 7 天的金鑰會在 backend 啟動時刪除，清單與 metadata 都不再出現；撤銷動作仍留在 auth audit。

metadata 欄位為 `key_id`、`user_id`、`label`、`token_prefix`、`created_at`、`expires_at`、`revoked_at`、`last_used_at`、`request_count`。管理回應帶 `Cache-Control: no-store`。資料庫只保存高熵隨機 token 的 SHA-256；列表與 audit 不提供明文或雜湊。

## 呼叫 ASR 或其他應用 API

現有 JWT 不變，API key 使用同一個標頭：

```http
Authorization: Bearer ovk_<key_id>.<secret>
```

建議先呼叫 `GET /api/v1/me/capabilities`，取得這把 key 所屬帳號目前可用的資源與預設值，再選擇本次請求使用的專案、ASR 與聲音。完整能力契約、各欄位放置位置及可執行 Python 範例見 [串接快速開始](integration-quickstart.md)。此端點需要帳號 session 或 API key；Embed key 回 403。

以音檔上傳為例，先在自己的程式環境安全設定 `OPENVMAN_API_KEY`：

```bash
curl --fail-with-body \
  'https://api.example.com/openvman/api/v1/asr/transcribe' \
  -H "Authorization: Bearer $OPENVMAN_API_KEY" \
  -F 'file=@sample.wav' \
  -F 'project_id=<已授權的專案ID>' \
  -F 'provider=<已授權且已設定的批次引擎ID>'
```

`file` 必填，`project_id`、逗號分隔的 `language_routes`、`provider` 選填，皆為 multipart form。`project_id` 是能力清單中的原始識別值，`label` 只供顯示；不可把專案名稱當 ID。指定非批次引擎回 422、未授權回 403、部署未設定回 503；明確指定時僅呼叫該引擎，台語分流不覆蓋選擇，上游失敗回 502，不暗中備援，也不寫入帳號偏好。

省略或只送空白 `provider` 時沿用帳號偏好、部署預設與既有備援；候選限帳號授權，保留原部署預設的相容例外。回應包含 `text`、實際 `provider`、`elapsed_seconds`、`language`、`language_check`、`language_routes`、`glossary`、`suspect` 與 `suspect_reasons`。辨識結果含 U+FFFD（引擎亂吐出不完整字元，常見於 Breeze 在吵雜或過長的音檔上）時整句不可信：`text` 回空字串、`suspect: true`、`suspect_reasons: ["replacement_char"]`，不會把亂碼送進對話；其他情況 `suspect` 為 `false`、`suspect_reasons` 為空陣列。整合者拿到空的 `text` 時請使用者再說一次，不要送出聊天。這條既有路徑所有上游失敗時可能仍回 HTTP 200、`provider` 為空、文字為「（音訊轉錄失敗）」；整合者須一併判斷，不能只看 HTTP 成功。

Chat、TTS 與其他應用 API 也帶相同標頭，請求／回應契約維持各端點定義。可由部署的 `/openapi.json` 與 `/docs` 查詢，Swagger 的 AccountBearer 可填 JWT 或完整 API key；管理 key 的端點使用 SessionBearer。

成功批次辨識另記音訊秒數：WAV 讀取 frames／sample rate，其他格式透過 ffprobe 讀 duration（最多等 5 秒）。無法取得長度或記帳失敗不改辨識結果；`elapsed_seconds` 仍只量轉寫，不包含此長度探測，因此非 WAV 的整體 HTTP 耗時可能較長。

## 串流 ASR

可信任的後端 WebSocket client 可連到 `wss://api.example.com/openvman/api/v1/asr/stream?project_id=<已授權的專案ID>&engine=<已授權的串流引擎ID>`，握手標頭帶同一個 `Authorization: Bearer ...`。一般帳號也可用 query `engine` 選擇已授權的串流引擎，僅影響該連線，不修改偏好；省略時沿用帳號串流偏好。批次 `r2t2` 與串流 `r2t2-live` 分別授權。未授權或不合法的引擎回 `not_allowed`；未設定回 `not_configured`、上游失敗回 `upstream_failed`，Embed key 維持拒絕。

等待 `{"type":"ready"}` 後傳 16 kHz、單聲道、16-bit little-endian PCM binary frames；接收 `interim` 暫定文字與 `final` 定稿文字。結束音訊送 `{"type":"end"}`，等待尾句後關閉。連線錯誤可能回 `error` 事件或在握手時拒絕。

API key 不接受 query 參數；不要把 key 放進網址。瀏覽器原生 WebSocket 無法自行設定 Authorization 標頭，這種串流 key 接法供後端 client 使用。既有瀏覽器串流仍使用同來源登入 Cookie；本功能沒有自動開啟跨網域 CORS，也沒有把 root／admin key 加入 Avatar SDK。

## 失效與用量

- 到期或撤銷 key 後，後續驗證拒絕；已在執行的請求或已連上的 WebSocket 不會因此自動中斷。
- 停用帳號或變更角色後，原 key 失效，需重新建立。重設密碼與撤銷登入 session（強制登出）只影響登入，不會讓 key 失效；要停用某把 key 請個別撤銷。資源授權變更則在後續請求按新權限判斷。
- `request_count` 記錄通過 key 驗證的 HTTP 請求及 WebSocket 握手，包含稍後被資源權限拒絕的請求；不代表成功辨識次數。WebSocket 每個音訊 frame 不另算一個請求。
- 推論帳本保留擁有者 `user_id`，以 `principal_type=api_key`、`principal_id=key_id` 區分每把 key；用量頁可篩選 API 金鑰。請求次數與模型 token／字元／音訊秒數是不同指標。
- 無效、到期或撤銷的 key 回 401；角色／資源不足或用 API key 管理 key 回 403。欄位驗證、音檔大小與服務失敗仍遵循各端點的狀態碼。

帳號 API key 不取代 `GATEWAY_INTERNAL_TOKEN`、embedding service token、供應商 key 或 Embed key。它授權的是 Backend 應用 API，不能直接當成內部服務的通用憑證。
