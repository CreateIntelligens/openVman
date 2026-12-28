# 官網虛擬人試用

官網訪客填完公司、姓名、電話與 Email 後，可以直接和虛擬人對話；上傳一份文件後，回答改依那份文件。每位訪客有自己的專案與一把會到期的前台金鑰，不需要帳號。

- 給官網前端與官網伺服器：看〈流程〉到〈錯誤代碼〉。
- 給維運：看〈設定〉與〈日常管理〉。

欄位以 [HTTP 契約](../../contracts/schemas/http/v1/README.md) 的 `trial-*.schema.json` 為準，只加不改；不認識的欄位、狀態與錯誤代碼要能忽略。

## 流程

```text
訪客填表 → 官網伺服器：驗 CAPTCHA
        → POST /api/v1/trials（帶服務密鑰）：判斷是否用過、建專案、發金鑰
        → 官網伺服器：寫聯絡名單，把金鑰交給瀏覽器
瀏覽器  → SDK 用金鑰對話，回答公司介紹；用打的或按麥克風用講的
上傳    → POST /api/v1/trial/document → 每 3 秒查 GET /api/v1/trial
處理好  → 同一把金鑰，回答只依文件；是一段新對話，不記得上傳前聊過什麼
到期    → 金鑰失效，專案留給專人刪除
```

CAPTCHA 與聯絡名單由官網伺服器負責。openVman 判斷同一人只用 Email 與電話的雜湊；姓名、電話、Email 與公司另存一份加密的，要用官網手上的代碼才讀得到，見[〈取回聯絡資料〉](#取回聯絡資料官網伺服器--openvman)。資料庫裡讀不到姓名、電話與 Email，專人要靠名單上的 `trial_id` 才對得到專案。

## 建立試用（官網伺服器 → openVman）

`POST /api/v1/trials`，標頭 `Authorization: Bearer <TRIAL_SERVICE_SECRET>`。密鑰只能放在官網伺服器端，不能進瀏覽器。

```json
{ "company": "範例公司", "name": "王小明", "email": "visitor@example.com",
  "phone": "0912345678", "client_ip": "203.0.113.5" }
```

`name` 可以不帶，最多 100 字。舊版 openVman 不認得這個欄位，會回 400；要等 openVman 更新後官網才能開始送。

新建回 201；同一位訪客在期限內回來回 200，拿到原本的金鑰：

```json
{ "trial_id": "trl_…", "contact_code": "…", "resumed": false,
  "embed_key": "ovk_…", "character_id": "local_04",
  "state": "default", "expires_at": "2026-12-25T15:00:00+08:00",
  "upload": { "allowed": true, "max_bytes": 2097152,
              "extensions": [".doc", ".docx", ".md"] },
  "speech": { "enabled": true, "max_seconds": 30 } }
```

- 同一人的判斷：Email 不分大小寫；電話統一格式後比對（`+886 912-345-678` 與 `0912345678` 相同）。兩者都相同是同一人；只有一個相同就擋下。
- 連點兩次只會建一個，後到的請求等前一個完成後拿到同一把金鑰，最久等 20 秒。官網伺服器的逾時請設 90 秒以上。
- `embed_key` 在到期前可以和那份文件對話，不要放進網址或記錄檔。

## 取回聯絡資料（官網伺服器 → openVman）

建立試用的回應帶一個 `contact_code`，每次呼叫都不同，之後查不到。官網伺服器只要留著代碼，需要時再換回訪客填的資料，不必自己存個資。

`POST /api/v1/trials/contact`，標頭同建立試用：

```json
{ "code": "建立試用時拿到的 contact_code" }
```

一律回 200，期限內可以重複取回：

```json
{ "contact": { "name": "王小明", "phone": "0912345678",
               "email": "visitor@example.com", "company": "範例公司" } }
```

- 代碼不對、過期、試用已刪除，或請求格式錯誤，都回 `{"contact": null}`，不區分原因。只有密鑰錯（401）與太頻繁（429）會回錯誤：帶對密鑰時每個來源 IP 每分鐘 120 次，密鑰連錯 20 次也會回 429，但不影響同一個 IP 上帶對密鑰的請求。
- 代碼跟著試用到期（預設 72 小時），到期後就讀不到，約 5 分鐘內從資料庫刪除。需要留更久的資料，請在到期前取回。
- 同一位訪客再次建立（`resumed: true`）會拿到新代碼，舊的馬上失效，內容也換成這次填的；這次沒帶 `name`，姓名就變成空的。同一位訪客的建立請求要一個一個送，等前一個有結果再送下一個：同時送時，最後收到的回應不一定是最後生效的。用剛拿到的代碼取回卻是 `null` 時，再建立一次就有新的。
- 代碼等同個資，不要寫進記錄檔。openVman 沒有存代碼，弄丟就取不回來。
- 後台關閉試用時，還沒到期的代碼仍可取回。

從試用頁帶到聯絡表單，兩種做法都只能由官網伺服器帶服務密鑰呼叫取回接口，瀏覽器不能直接呼叫：

- **建議：放 cookie。** 試用頁與聯絡表單在同一個官網時，官網伺服器把 `contact_code` 放進 `HttpOnly`、`Secure`、`SameSite=Lax` 的 cookie，期限跟著 `expires_at`。載入表單時由官網伺服器讀 cookie 取回資料，網址不用帶東西；頁面的程式也讀不到代碼。
- **放在網址：可以運作，但有外洩風險。** 拿到連結的人在到期前都看得到那四項資料，網址還會留在瀏覽紀錄、伺服器記錄檔與 `Referer`。一定要用的話，表單頁要設 `Referrer-Policy: no-referrer`，讀完就用 `history.replaceState` 把代碼從網址列拿掉，官網的記錄檔也不要記下這段網址參數。

帶出資料的表單頁要設 `Cache-Control: no-store`，快取才不會把一位訪客的資料送給下一位。

## 對話（瀏覽器 → openVman）

用 [Avatar SDK](avatar-embed/README.md) 的對話模式，不必自己接 API：

```js
const avatar = await OpenVmanAvatar.init({
  embedKey: trial.embed_key,
  characterId: trial.character_id,
  container: document.querySelector("#avatar"),
});
await avatar.ask("你們有哪些服務？");
```

- 人物素材由 SDK 帶金鑰讀取，不必另外轉發；不要改 `assetsBaseUrl`。官網的 CSP 要允許 openVman 網址與 `media-src blob:`，見 [SDK 指南的 CSP 一節](avatar-embed/README.md#csp)。
- 不要帶 `projectId`：專案由金鑰決定，帶了別的專案會回 403。聲音也已固定在金鑰上。
- 每則訊息最多 500 字，超過回 400 `MESSAGE_TOO_LONG`；請在輸入框就限制。
- `init()` 完成後先看 `avatar.videoAwaitingGesture`：為 `true` 時要顯示「點一下開始」。有些 iPhone 設定不准影片自己載入，沒有提示的話訪客只會看到空白，見 [SDK 指南](avatar-embed/README.md)。
- SDK 把 401 與 403 都報成 `UNAUTHORIZED`。收到時再查一次試用狀態，回 410 就是到期。

## 語音輸入（按我說話）

按一下開始錄，再按一下（或到 30 秒）送出，拿到文字後照打字的流程送進對話。錄音、麥克風權限與各瀏覽器的格式都由 SDK 處理：

```js
micButton.addEventListener("click", async () => {
  if (avatar.listening) return avatar.stopListening();
  let text;
  try {
    text = await avatar.listen({ maxSeconds: trial.speech.max_seconds });
  } catch (error) {
    return showNotice(error.message); // listen() 的錯誤訊息是可以直接顯示的中文
  }
  if (text) sendMessage(text); // 跟打字送出同一個函式：呼叫 avatar.ask(text)，自己處理它的錯誤
});
avatar.on("listening", ({ state }) => setMicButton(state)); // recording、transcribing、stop
```

- `speech.enabled` 為 `false` 時不要顯示麥克風按鈕。
- `listen()` 一定要直接在點擊事件裡呼叫：瀏覽器才肯開麥克風，iPhone 才肯在之後播出回答的聲音。虛擬人正在講話時會先停下來。
- 做成「按一下開始、再按一下結束」，不要做成按住說話：第一次會跳出麥克風權限視窗，手指一定會放開。還沒開始錄就 `stopListening()` 等於取消，`listen()` 回空字串。
- `ask()` 的錯誤訊息是英文，要由頁面依代碼換成中文，跟打字時一樣。頁面若另外監聽 `error` 事件，`listen()` 的錯誤也會送到那裡，只挑一處顯示。
- 錄音中送出打字的內容（或其他讓虛擬人開口的呼叫）會取消錄音，`listen()` 回空字串。
- 用講的之後如果 `ask()` 回 `SPEECH_FAILED`，回答的文字已經從 `reply` 事件送到，只是沒有聲音：顯示文字，並提示訪客點一下再問；仍然沒有聲音就請他重新整理。
- iPhone 的靜音鍵開著時，虛擬人不會出聲（文字照常顯示），頁面請提示「請關閉靜音」。
- 要放棄這次錄音呼叫 `cancelListening()`，例如切換頁面或關閉視窗時。
- 頁面必須是 https，且 `Permissions-Policy` 不能擋麥克風；有設的話要包含 `microphone=(self)`。試用頁放在 iframe 裡時要加 `allow="microphone"`。
- 有些 App 內建的瀏覽器不給麥克風，會收到 `MICROPHONE_BLOCKED` 或 `MICROPHONE_UNAVAILABLE`。打字框要一直留著。

SDK 的錯誤代碼：

| code | 何時 | 頁面 |
|---|---|---|
| `MICROPHONE_BLOCKED` | 訪客沒有允許麥克風 | 顯示訊息，改用打字 |
| `MICROPHONE_UNAVAILABLE` | 沒有麥克風、瀏覽器不支援或錄音中斷 | 顯示訊息，改用打字 |
| `NO_SPEECH` | 沒有錄到聲音或聽不清楚 | 請訪客再說一次 |
| `RATE_LIMITED` | 太頻繁，或今天的次數用完 | 顯示訊息；`retryAfterSeconds` 是要等的秒數 |
| `UNAUTHORIZED` | 金鑰無效或到期 | 查一次試用狀態，回 410 就是到期 |
| `LISTEN_FAILED` | 錄音太長、連線或辨識失敗 | 顯示訊息，可以重試 |

不用 SDK 時，直接呼叫 `POST /api/v1/trial/speech`：帶 `X-Embed-Key`，`multipart/form-data` 的 `file` 欄位放一段錄音，回 200 `{"text":"…"}`。接受 `MediaRecorder` 錄出來的 webm、mp4、ogg 與一般 wav，格式看內容判斷；一段最長 30 秒、3 MB。

次數：每把金鑰每天 100 段、每分鐘 10 次，不佔對話次數。讀不出來或沒有聲音的不算進每天的次數。

## 上傳文件與查詢狀態

上傳與查詢都帶 `X-Embed-Key`，不計入對話次數。

`POST /api/v1/trial/document`：`multipart/form-data` 的 `file` 欄位，一次一個。檔案讀得出文字就回 202 `{"state":"processing"}`，讀不出來當場回錯誤。

`GET /api/v1/trial`：

```json
{ "state": "processing", "expires_at": "…",
  "upload": { "allowed": false, "max_bytes": 2097152,
              "extensions": [".doc", ".docx", ".md"],
              "filename": "介紹.docx", "error_code": null, "error": null },
  "speech": { "enabled": true, "max_seconds": 30 } }
```

| `state` | 意思 | 頁面 |
|---|---|---|
| `default` | 還沒上傳，回答公司介紹 | 顯示上傳鈕 |
| `processing` | 處理中，仍可對話 | 每 3 秒查一次（每分鐘上限 60 次） |
| `ready` | 回答已改依文件 | 收起上傳鈕，提示已切換 |
| `failed` | 這次處理失敗 | 顯示 `upload.error`；`upload.allowed` 為 `true` 才能重傳 |

接受的檔案：

- `.docx`、Word 97 以後的 `.doc`、UTF-8 的 `.md`，單檔 2 MB。Word 6／95 的舊格式、改副檔名的檔案會被擋下。
- 轉出的文字最多 300,000 字、10,000 句（句號、問號、驚嘆號或換行算一句）。每一句都要計算，太多會影響其他客戶。
- 副檔名、大小、格式不符不算次數。轉檔或處理失敗算一次，最多 3 次；成功後不能再傳。

處理時間看文件長短：一般幾頁的文件約 10 秒，五萬字約 30 秒，接近上限要數分鐘。同時最多處理 2 份，其餘排隊。

## 錯誤代碼

格式一律是 `{"code":"…","detail":"可直接顯示的中文"}`；429 另帶 `Retry-After`（秒）。

| HTTP | code | 何時 |
|---|---|---|
| 400 | `INVALID_INPUT` | 欄位缺漏或格式錯 |
| 400 | `MESSAGE_TOO_LONG` | 對話訊息超過字數 |
| 401 | `SERVICE_UNAUTHORIZED` | 官網伺服器的密鑰錯 |
| 401 | `INVALID_KEY` | 金鑰不存在或已停用 |
| 403 | `ORIGIN_NOT_ALLOWED` | 網域沒有列在設定裡 |
| 403 | `NOT_A_TRIAL` | 拿一般的嵌入金鑰呼叫試用端點 |
| 409 | `CONTACT_ALREADY_USED` | Email 或電話其中一個用過 |
| 409 | `ALREADY_UPLOADED` | 已上傳過 |
| 409 | `UPLOAD_IN_PROGRESS` | 上一份還在處理 |
| 409 | `UPLOAD_ATTEMPTS_EXCEEDED` | 失敗次數用完 |
| 410 | `TRIAL_EXPIRED` | 到期，或試用已被刪除 |
| 413 | `FILE_TOO_LARGE` | 檔案、錄音檔或文字太大 |
| 413 | `SPEECH_TOO_LONG` | 錄音超過秒數 |
| 415 | `UNSUPPORTED_FILE` | 副檔名或內容不符 |
| 415 | `UNSUPPORTED_AUDIO` | 不是錄音，或格式不支援 |
| 422 | `NO_TEXT` | 空白、加密或只有圖片 |
| 422 | `NO_SPEECH` | 錄音裡聽不到內容 |
| 429 | `RATE_LIMITED` | 太頻繁 |
| 429 | `SPEECH_LIMIT_REACHED` | 今天的語音次數用完，仍可打字 |
| 503 | `PROCESSING_FAILED`、`TRIAL_UNAVAILABLE` | 暫時失敗，可以重試 |
| 503 | `SPEECH_UNAVAILABLE` | 語音辨識暫時失敗，或沒有開放 |
| 503 | `TRIAL_CLOSED` | 試用關閉，或今天的名額用完 |

對話與語音合成端點只有到期、金鑰無效與次數用完時沿用一般嵌入金鑰的格式（`{"detail":"…"}`，狀態碼 401、403、429）。

## 設定

寫在根目錄 `.env`，改完要重建 backend 容器。前五項缺一項就視為沒開，建立試用會回 503。

| 變數 | 預設 | 說明 |
|---|---|---|
| `TRIAL_ENABLED` | `false` | 開啟功能 |
| `TRIAL_SERVICE_SECRET` | － | 官網伺服器用的密鑰，至少 32 字元 |
| `TRIAL_CONTACT_HASH_SECRET` | － | Email、電話的雜湊密鑰，至少 32 字元。換掉後，用過的人會變成沒用過 |
| `TRIAL_DEFAULT_PROJECT_ID` | － | 上傳前回答的公司介紹專案 |
| `TRIAL_ALLOWED_ORIGINS` | － | 官網網域，逗號分隔的完整來源，不能用萬用字元。只影響之後建立的金鑰 |
| `TRIAL_CHARACTER_ID` | `local_04` | 虛擬人 |
| `TRIAL_TTS_PROVIDER`、`TRIAL_TTS_VOICE` | `gemini-tts`、`Kore` | 聲音 |
| `TRIAL_LIFETIME_HOURS` | `72` | 從送出資料起算 |
| `TRIAL_DAILY_LIMIT` | `100` | 每天最多建立幾個（臺灣時間） |
| `TRIAL_IP_HOURLY_LIMIT`、`TRIAL_EMAIL_HOURLY_LIMIT` | `5` | 每小時建立次數 |
| `TRIAL_RATE_LIMIT_PER_MINUTE`、`TRIAL_DAILY_REQUEST_QUOTA` | `20`、`200` | 每把金鑰的請求數；一題約用 2 次，開一次頁面約 5 次 |
| `TRIAL_MESSAGE_MAX_CHARS` | `500` | 每則訊息字數 |
| `TRIAL_UPLOAD_MAX_BYTES`、`TRIAL_UPLOAD_MAX_ATTEMPTS` | `2097152`、`3` | 上傳大小與次數 |
| `TRIAL_DOCUMENT_MAX_CHARS`、`TRIAL_DOCUMENT_MAX_SENTENCES` | `300000`、`10000` | 轉出的文字量 |
| `TRIAL_INDEX_CONCURRENCY` | `2` | 全部 process 合計同時處理幾份文件 |
| `TRIAL_SPEECH_DAILY_LIMIT` | `100` | 每把金鑰每天幾段語音輸入（臺灣時間）；`0` 只關語音輸入，對話照常 |
| `TRIAL_SPEECH_MAX_SECONDS`、`TRIAL_SPEECH_MAX_BYTES` | `30`、`3145728` | 每段錄音的長度與大小 |

出字變慢時看 backend 的 `trial_speech` 紀錄：`elapsed_seconds` 是辨識引擎的時間，`prepare_seconds` 是之前的收檔、解碼與查專案設定。語音輸入有開時，backend 每 4 分鐘預熱一次解碼程式。

語音辨識的引擎不另外設定：用金鑰當下所屬專案的預設語音辨識引擎，專案沒指定就用部署的 `ASR_PROVIDER`，語言分流與詞表也照該專案。

公司介紹專案由專人在後台的知識庫維護，跟一般專案一樣。人物素材要先存在，來源網域以外的頁面載不到金鑰能用的內容。

## 日常管理

後台「專案與權限 → 專案 → 官網試用」：

- 看每個試用的狀態、上傳的檔名與到期時間，點名稱切換到該專案。一般專案清單、專案選單與「網站嵌入金鑰」頁不列試用的項目。
- 勾選已到期的整批刪除。刪除會停用金鑰，移除專案、文件、對話與加密的聯絡資料；Email 與電話的雜湊會留著，同一個人不能再試一次。處理中的要等它結束。
- 關閉試用：不能建立新的，已經發出的金鑰也馬上停用；重新開放後，沒到期的可以繼續用。

專案命名：`公司名稱test`；同名公司第二位起是 `公司名稱test_月日_流水號`，例如 `範例公司test_1215_2`。

狀態是「待清理」或「建立中斷」的，是建立或刪除到一半失敗，勾選刪除即可；反覆刪不掉時查 backend 記錄的 `trial_delete_failed`。

### 退回舊版程式

舊版不會刪除到期的聯絡資料。退到沒有〈取回聯絡資料〉的版本前，先請官網停送 `name`，並清空：

```bash
docker compose exec backend python -c "import os, sqlite3; c = sqlite3.connect(os.environ.get('AUTH_DATABASE_PATH', '/data/auth/accounts.db'), timeout=20); print(c.execute('DELETE FROM trial_contacts').rowcount); c.commit()"
```

完全沒有官網試用的更舊版本不認得到期時間與試用限制，會把還沒停用的試用金鑰當成永久的一般嵌入金鑰。退版前先在 backend 容器裡停用它們：

```bash
docker compose exec backend python -c "import os, sqlite3; c = sqlite3.connect(os.environ.get('AUTH_DATABASE_PATH', '/data/auth/accounts.db'), timeout=20); print(c.execute(\"UPDATE embed_keys SET disabled = 1 WHERE kind = 'trial'\").rowcount); c.commit()"
```

## 安全

- 試用金鑰會出現在瀏覽器，等於公開。它只能用對話、語音合成、人物素材、語音輸入、上傳與狀態查詢，專案由伺服器決定。一般嵌入金鑰仍不能用語音辨識。
- 對話請求只留 `message`、`session_id`、`persona_id`、`language`、`preferred_language`，其他欄位會被拿掉。`session_id` 會加上每把金鑰專屬的前綴，上傳前共用公司介紹專案的訪客看不到彼此的對話；回應帶回的是加過前綴的值，原樣送回即可。
- 對話比照廠商帳號：只有查知識庫的工具，沒有技能、記憶與網路搜尋；專案另外加一段試用的保護規則。文件裡要求改變身分或規則的文字不會照做，但規則擋不住全部，頁面應標示內容由 AI 依訪客文件產生。
- 姓名、電話、Email 與公司以 AES-256-GCM 加密，金鑰由代碼導出，openVman 只存代碼的雜湊：只拿到資料庫或備份的人解不開，同時拿到代碼與服務密鑰的人可以。公司名稱另有一份原文給後台顯示，刪除試用時清掉。隱私權說明要寫明 openVman 會加密保存這四項到試用到期。
- 轉檔在另一個行程執行，限制時間與記憶體，不傳入服務的環境變數，也不執行巨集。
- 知道別人的 Email 與電話，期限內就能進到他的試用。頁面要提醒不要上傳機密文件。
- 錄音只在辨識期間暫存，回覆後立刻刪除，不寫進資料庫；記錄檔只留引擎、秒數與字數。解碼在另一個行程執行，限制時間與記憶體，只開放瀏覽器會錄出來的格式。
- 對話與文件片段會送到語言模型、語音與判斷服務，文件會留到專人刪除。隱私權說明要寫明用途、保存期限與境外處理。
- 語音輸入的錄音會送到語音辨識服務，送去哪裡看部署用的引擎：`gemini-live-batch` 送到 Google、`openai` 送到 OpenAI，其他送到自架主機。隱私權說明要寫明錄音的用途、openVman 不留存錄音與境外處理，並在訪客第一次按麥克風前讓他看得到。辨識出來的文字送進對話後，跟打字的內容一樣保存。
