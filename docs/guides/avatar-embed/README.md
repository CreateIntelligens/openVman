# openVman Avatar JavaScript SDK 串接指南

openVman Avatar SDK 會直接在宿主網站的 DOM 建立透明虛擬人，不使用 iframe，也不依賴 Vue、React 或宿主網站的 bundler。公開 global 為 `window.OpenVmanAvatar`。

SDK 有兩種使用方式。預設是**播放模式**：只做角色渲染、音訊播放與嘴形同步，外部網站自行產生音訊後交給 SDK，初始化不需要任何金鑰。另一種是**對話模式**：初始化時提供 embed key（或在同源頁面沿用既有 session），即可用 `ask()` 讓 openVman 完成「回答 + 語音 + 嘴形」一整輪。未提供對話選項時，SDK 完全不會發出 chat 或 TTS 請求。

## 串接前準備

- 使用者瀏覽器可連線的 openVman HTTPS 網址。
- 宿主網頁的文字編碼不限，Big5、Shift_JIS 或沒有宣告編碼都可以。
- 宿主網站的 CSP 允許載入 openVman 的 script、WASM、影片與角色資料。
- 第一次播放由 click、tap 或檔案選擇等使用者操作觸發，避免 autoplay 被封鎖。
- 完整音訊可使用瀏覽器支援解碼的格式；串流 PCM 固定為 16 kHz、mono、signed 16-bit little-endian samples。

## 啟用 v2 嘴型

不需要新引擎的網站什麼都不用改：沒寫 `engines` 一律使用原版，SDK 不會查詢嘴型設定，後台替人物選了別的引擎也不影響。

1. 依[人物素材指南](../avatar-character-assets.md)從人物自己的 `01.webm` 補產生 `render_data.json.gz`，保留原版素材。在後台人物卡片將「嘴型」改為「v2」。
2. 在網站的 `init()` 加上 `engines: ["v2"]`。兩邊都設定了才會用 v2：只改後台或只改網站，都維持原版。
3. 讓嵌入網站的來源通過金鑰白名單，並依下方 CSP 說明允許 Worker，再重新載入嵌入頁面。後台切回「原版」也在下一次載入生效。
4. 在瀏覽器確認初始化有請求 `GET /api/v1/public/avatar/mouth-engines`。例如 `{"engines":{"demo":{"mouth_engine":"v2","has_render_data":true}}}` 表示人物 demo 使用 v2。若有 `embedKey`，查詢會帶 `X-Embed-Key`，適用與公開人物清單相同的來源、專案與人物限制，但不計入金鑰的每分鐘與每日次數，另有每把金鑰每分鐘 600 次的上限。未帶金鑰只看得到全域公開人物。

`engines` 寫了 v2，但查詢失敗、超過 2 秒、沒有對應設定、缺少 v2 嘴型資料或下載人物檔失敗時，SDK 走原版載入流程。後端暫時沒有回答（逾時或 5xx，例如換版重啟）而瀏覽器存有 v2 的人物檔時，照樣用 v2 顯示。引擎程式不存在瀏覽器裡，所以整個 openVman 都連不上時，v2 人物無法顯示，這點與原版不同。iOS 關閉「自動播放影片預覽」時，v2 人物改用原版，並照原版的方式等使用者點一下。若模組、Worker 或模型無法啟動，或人物檔在這個瀏覽器播不出來（例如宿主網站的 CSP 沒有允許 `worker-src blob:` 或 `media-src blob:`），SDK 會在 console 留下警告並改用原版，嵌入頁照常可用。`audioOutput: "silent"` 一律使用原版，因為 v2 需要使用者手勢才能啟動時鐘。v2 成功載入時只將 `render_data.json.gz` 和 `01.webm` 成組存入 Cache Storage，模組與模型使用 HTTP 快取，無須下載原版 runtime。此時 `assetsFromCache` 只描述人物檔。 嘴型程式或模型載入失敗時，SDK 隔半秒再試一次，仍失敗才退回原版。

### gnm（一張照片做成的人物）

步驟與 v2 相同，`engines` 寫 `["gnm"]`，兩種都要就寫 `["v2", "gnm"]`；用哪一種由後台替人物選的決定，不在清單裡的用原版。與 v2 不同的地方：

- 人物只下載 `gnm_face.vman.gz`（約 1～1.3 MB），不下載也不播放影片，所以不會因為影片被擋而要使用者點一下；聲音仍要使用者操作過頁面才能播。另外從 `/static/sdk/engine/three/` 載入 three.js（約 690 KB，傳輸時壓縮）。
- `#canvas_video` 改用 WebGL。瀏覽器沒有 WebGL 2、著色器無法編譯或不支援需要的畫布格式時，退回原版。
- 還沒在真手機與展示機測過。

v2 自行排程與播放 PCM，`audioLeadMs` 及下文的原版起播緩衝規則只適用於原版。宿主連續呼叫 `pushPcm()` 時，停送 300 ms 且緩衝剩不到 0.3 秒才視為該段結束，緩衝還夠時中途停頓不會切斷。v2 的 `rebuildAudio()` 會中斷播放並嘗試恢復引擎時鐘。若裝置音訊仍未恢復，請重新載入頁面。

## 最小串接

```html
<input id="avatar-audio" type="file" accept="audio/*">
<button id="avatar-stop" type="button">停止</button>

<script src="https://YOUR_OPENVMAN_HOST/static/sdk/openvman-avatar-sdk.js"></script>
<script>
  const avatarPromise = OpenVmanAvatar.init({ characterId: "000" });

  document.querySelector("#avatar-audio").addEventListener("change", async (event) => {
    const file = event.target.files?.[0];
    if (!file) return;

    const avatar = await avatarPromise;
    await avatar.playAudio(file);
  });

  document.querySelector("#avatar-stop").addEventListener("click", async () => {
    const avatar = await avatarPromise;
    avatar.interrupt();
  });
</script>
```

script 必須使用完整 openVman URL。若寫成 `/static/sdk/openvman-avatar-sdk.js`，瀏覽器會向宿主網站自己的 origin 抓取 SDK。

可直接開啟 [embed-minimal.html](../../../examples/embed-minimal.html) 作為完整範例，並將 SDK script URL 改成部署網址。

## 初始化選項

```js
const avatar = await OpenVmanAvatar.init({
  characterId: "000",
  position: "bottom-right",
  width: "min(42vw, 28rem)",
  height: "min(72dvh, 42rem)",
  zIndex: 1000,
  container: document.querySelector("#avatar-stage"),
  audioOutput: "speaker",
});
```

| 選項 | 必填 | 預設值 | 說明 |
|---|---:|---|---|
| `characterId` | 否 | `000` | `/static/characters/<id>/` 下的角色 ID，可用 `OpenVmanAvatar.listCharacters()` 查詢可用清單。 |
| `position` | 否 | `bottom-right` | 預設懸浮位置，可設為 `bottom-left`。 |
| `width` | 否 | `min(42vw, 28rem)` | CSS width 值。 |
| `height` | 否 | `min(72dvh, 42rem)` | CSS height 值。 |
| `zIndex` | 否 | `2147483000` | 覆寫 root 的 stacking order。 |
| `container` | 否 | `document.body` | 指定時改為填滿該容器，不使用 viewport 懸浮位置。 |
| `assetsBaseUrl` | 否 | SDK origin 的 `/static/characters` | 自訂角色資料根路徑，可用相對或絕對 URL。 |
| `cacheAssets` | 否 | `true` | 把播放程式與人物檔存進瀏覽器（見下方「素材存在瀏覽器」）。設 `false` 則每次都從網路下載、不寫入瀏覽器。 |
| `audioLeadMs` | 否 | `150` | `pushPcm` 每段話開頭先扣住的毫秒數（0～2000）：收滿這段時間的 PCM 再一起送進嘴型模型並開始播，照播放速度送 PCM 時嘴才張得開。這段期間 `speaking` 不會先發 `start`。`ask()` 念回答時依回答長度加大：預估音長（中文約每秒 4 字）的 4%，至少是這個值、最多 800 ms（這個值更大時以它為準），回答越長越不容易在中途斷音。設 `0` 則收到就播（舊行為），`ask()` 也不再加大。宿主若已自己扣住開頭，請設 `0`，避免延遲疊加。 |
| `audioOutput` | 否 | `speaker` | `speaker` 由 SDK 播放音訊；`silent` 保留播放時間軸與嘴型但靜音，適用於宿主另行播放同一段音訊的情境。`silent` 以頁面時鐘排程、不建立 AudioContext，沒被使用者點過的視窗（開機後的 kiosk、`window.open` 開出的視窗）也能對嘴，不會丟 `AUTOPLAY_BLOCKED`。 |
| `engines` | 否 | 無 | 這個網站願意使用的新引擎，可寫 `"v2"`、`"gnm"`。沒寫或空陣列一律用原版。人物在後台選的引擎不在清單裡，也用原版。SDK 不認得的名稱會略過；不是字串陣列時丟 `INVALID_OPTIONS`。啟用步驟見[啟用 v2 嘴型](#啟用-v2-嘴型)。 |
| `embedKey` | 否 | 無 | 對話模式用的 embed key。設定後 `ask()` 會帶 `X-Embed-Key` 且不送 cookie；未設定則以同源 session cookie 呼叫。 |
| `projectId` | 否 | 後端預設 | `ask()` 使用的專案 ID。使用 embed key 時必須與該金鑰綁定的專案一致，否則回 403。 |
| `personaId` | 否 | 後端預設 | `ask()` 使用的人格 ID。 |
| `language` | 否 | 無 | `zh`、`en`、`es`、`ja`、`ko`。設定後每次 `ask()` 的請求都帶 `language`：整場對話一律用這個語言回答，知識也只查這個語言（使用者改講別種語言也一樣）；`greet()` 用它挑開場白。不設就不帶，行為與之前相同。不支援台語。 |
| `tts` | 否 | 後端預設 | `{ provider, voice, language }`，指定 `ask()` 合成語音的 TTS 供應商與音色；`language` 是回答要唸的語言（`zh`、`en`、`nan`…），`nan` 且專案開了台語分流時改用台語引擎。 |

`init()` 先把播放程式與人物檔都拿到（瀏覽器存檔或網路），才建立 runtime 與畫面。連不上、逾時或 5xx 時自動再試兩次（間隔 1 秒、3 秒）；仍失敗就回 `RESOURCE_LOAD_FAILED`，頁面上沒有留下任何東西，可以直接再呼叫 `init()`，不必重新整理。人物影片解碼失敗（檔案已拿到之後）仍會讓這一頁不能再建 runtime（`RUNTIME_DISPOSED`）。瀏覽器不准影片自己播時 `init()` 照樣成功，`avatar.videoAwaitingGesture` 為 `true`，訂閱 `error` 會收到一次 `AUTOPLAY_BLOCKED`；使用者在頁面任何地方點一下或按鍵，影片就開始播（SDK 放在同源 iframe 時，點外層頁面也算）。iOS 省電模式下人物停在第一格；使用者關掉 iOS「輔助使用 → 動態效果 → 自動播放影片預覽」時，連影片都還不能載入，**人物是空白的**，所以網頁一定要顯示「點一下開始」之類的提示。影片載入的逾時只算頁面看得到的時間：頁面在背景開啟時，`init()` 會等到回到前景才繼續。

同一頁只允許一個 WASM runtime。完全相同的設定會回傳既有 instance；不同設定會回報 `INSTANCE_EXISTS`。`embedKey`、`engines`、`projectId`、`personaId` 與 `tts` 一併計入設定比對，因此只改這些選項再次 `init()` 同樣會被拒絕。`destroy()` 後必須重新載入頁面才能再次初始化。

### 素材存在瀏覽器

預設（`cacheAssets: true`）播放程式（`OpenVmanAvatarRuntime.js`／`.wasm`）與人物檔（`combined_data.json.gz`、`01.webm`）第一次下載、而且 runtime 建好、人物影片確實載入成功後，才存進嵌入頁面網域的 Cache Storage（載不起來的那份不會留到下次），之後開頁面不必再下載；已載入 SDK 的頁面遇到 openVman 暫時連不上，人物也照樣出現（SDK 本體仍要連得到，見下方）。對話與語音（`ask()`）每次都要連到 openVman，連不上時照常回錯誤。

- 用存檔前先向 openVman 確認（只等回應標頭，最多 3 秒）：
  - 回 401、403、404（金鑰撤銷、人物取消指派或刪除、換了沒有權限的帳號）：清掉那組存檔，`init()` 失敗，不會先顯示。
  - 連不上、逾時、5xx，或回的是網頁而不是檔案（登入頁、captive portal）：當作暫時離線，用存檔。
  - `Last-Modified` 與 `Content-Length` 都跟存檔相同：立刻中斷那個請求，不下載內容。
  - 有變：這次照樣用存檔，背景下載新版，整組（播放程式兩支一組、人物兩支一組）換好後下一次開頁面生效。背景下載的新版這次沒有播過；下次開頁若播不了，照下方的規則重新下載一份、播得了才換掉存檔。
- 因此有存檔時，每次開頁面仍多一次往返（等標頭）；openVman 連不上時要等到逾時（最多 3 秒）才用存檔。
- 離線期間存檔會一直留著，登出也不會清：同一台瀏覽器之前看過的專案人物，openVman 連不上時仍顯示得出來。30 天沒用到的那組會在之後的載入時清掉。
- 第一次下載時連不上、逾時（等標頭 15 秒、下載 120 秒）、5xx 或下載到一半中斷，自動再試兩次。
- `avatar.assetsFromCache` 為 `true` 表示這次 `init()` 完全沒有下載。
- 存檔的人物影片先複製到記憶體再交給 `<video>`：iOS Safari 播不了直接從 Cache Storage 讀出的影片（第一次開可以、之後每次失敗）。複製後仍播不了，就重新下載一份影片再試：新的播得了才清掉那組人物存檔（下次開頁換成新存的）；新的也播不了表示頁面不准 `blob:` 影片（CSP），存檔留著、在 localStorage 記下 `openvman-avatar:blob-video-blocked`，之後開頁直接改從原網址載入。
- `await OpenVmanAvatar.clearAssetCache()` 清掉這個網域存的所有播放程式與人物檔，下次 `init()` 重新下載；沒有東西可清或瀏覽器沒有 Cache Storage 時回 `false`。
- 嵌入頁面必須是 https（或 localhost）才有 Cache Storage；隱私模式、使用者清除網站資料、瀏覽器空間不足時存檔會不見，就回到第一次下載。這些情況與快取出錯都只會改走網路，不會讓 `init()` 失敗。
- 存檔的播放程式與人物影片以 `blob:` 網址載入。頁面的 CSP 不允許 `blob:` 腳本（`script-src`）或媒體（`media-src`）時，那一項改從原網址載入，此時 openVman 連不上就載不到。播放程式本身仍需要 `'unsafe-eval'` 與 `'wasm-unsafe-eval'`（跟以前一樣）。
- SDK 本體（`openvman-avatar-sdk.js`）的標頭是 `no-cache`：每次開頁先確認有沒有新版，沒變只回 304、不重新下載，換版後第一次開頁就是新版。2026-12-30 以前的設定會先用舊版最多 30 天，瀏覽器裡已存的舊版要再開一次頁面才會換掉。因此 openVman 連不上時，SDK 本體載不到，嵌入頁面不會顯示人物。
- 原版播放程式兩支的標頭同樣是 `no-cache`。SDK 自己存在 Cache Storage 的那組照上面的規則：更新後這次先用存檔，兩支一起換好，下次開頁生效。
- 第一次開頁面要等人物影片整檔下載完才出畫面（以前邊下載邊播），影片 1～13 MB。

## 對話模式

設定對話選項後，`await avatar.ask(text)` 會完成一整輪：送出 `POST /api/v1/chat/stream`，回答每寫完一句就派送 `sentence` 事件。回答結束時派送一次 `reply` 事件（完整回答），再以整段回答呼叫一次 `POST /api/v1/tts/stream`（`format: "pcm16k"`）串流合成：收到第一段 16 kHz PCM 就開始播放並驅動嘴形，不必等整段合成完。不逐句合成：逐句時下一段要等上一段下載完才送，第一句短時中間會斷音，每段的語氣也各自不同；多數引擎的第一段聲音跟文字長短無關，整段合成只多等其餘句子生完的時間。CosyVoice（台語）要整段合成完才出聲，字數越多第一聲越晚。部署沒有串流合成路由（回 404／405）時，該 instance 之後改用 `POST /v1/audio/speech` 整段合成。Promise 在語音播完後 resolve，回傳回覆文字。需要知道開口時機請監聽 `speaking` 事件。

`await avatar.greet()` 念出人設在 `language` 下設定的開場白：送出 `GET /api/v1/personas/greeting?language=&persona_id=&project_id=`（後兩個有設才帶，驗證方式與 `ask()` 相同），拿到文字後以 `sentence`、`reply` 事件與 TTS、嘴形播出，跟回答走同一條播放流程，但不進對話、不呼叫模型。沒設 `language` 時丟 `INVALID_OPTIONS`；該語言沒有開場白（404）時什麼都不播、Promise 正常 resolve，並在 console 警告一次。回應有 `voice` 時，這個 instance 之後的語音（含開場白與之後每次回答）都用它，`tts.voice` 有給則以 `tts.voice` 為準。`greet()` 也會中止上一輪還在播的內容。開場白與聲音在後台以 `PUT /api/v1/personas/language-settings` 設定。

同一個 instance 的每次 `ask()` 都會沿用同一組 `session_id`，因此後端看得到完整上下文。新的 `ask()`、`interrupt()` 或 `destroy()` 會連同上一輪的串流、合成與正在播的語音一起中止，不會兩段答案疊在一起；在回答結束前被中止的 `ask()` 會 resolve 為已收到的句子，不派送 `reply`，這一輪也不寫入對話紀錄；回答已結束、只剩語音在播時才中止，則 resolve 為完整回答（`reply` 已派送過）。

部署沒有串流路由（回 404／405）而 `POST /api/v1/chat` 可用時，該 instance 之後的 `ask()` 都直接走 `/api/v1/chat`，等整段回答後再合成。

### 外部網站（embed key）

embed key 是公開識別碼，不是密鑰，可以直接寫在前端。實際權限由後端的 origin allowlist、專案綁定、速率與每日配額決定，請在後台「專案與權限 → 網站嵌入金鑰」分頁建立並限定允許的 origin。每輪 `ask()` 會用掉 1 個對話串流請求，加上 1 個以上的語音請求（合成期間到的句子會併進同一個請求），設定速率與每日配額時請一併計入。每日配額在台北時間午夜歸零。

```html
<button id="ask" type="button">問一句</button>

<script src="https://YOUR_OPENVMAN_HOST/static/sdk/openvman-avatar-sdk.js"></script>
<script>
  const avatarPromise = OpenVmanAvatar.init({
    characterId: "000",
    embedKey: "ovk_YOUR_EMBED_KEY",
    projectId: "your-project",
    personaId: "default",
    tts: { provider: "voxcpm", voice: "zh-female" },
  });

  document.querySelector("#ask").addEventListener("click", async () => {
    const avatar = await avatarPromise;
    avatar.on("reply", ({ text }) => {
      console.log("回覆：", text);
    });

    try {
      await avatar.ask("請介紹一下你們的服務");
    } catch (error) {
      console.error(error.code, error.message);
    }
  });
</script>
```

請求會帶 `X-Embed-Key` 且 `credentials: "omit"`，所以宿主網站的 cookie 不會外送。

### 同源頁面（session）

在已登入 openVman 的同源頁面省略 `embedKey` 即可，請求改以 `credentials: "include"` 送出，沿用既有 session cookie。

```js
const avatar = await OpenVmanAvatar.init({
  characterId: "000",
  projectId: "your-project",
});

const reply = await avatar.ask("今天有哪些待辦？");
```

### 對話事件與錯誤

`ask()` 期間會派送 `sentence`、`reply`、`speaking` 與 `error` 事件；`error` 事件與 `ask()` reject 的錯誤內容相同，方便集中處理。`sentence`（`{ index, text }`）適合逐句顯示字幕，通常所有句子依序接起來等於 `reply` 的 `text`；模型中途改寫時已送出的句子不在 `reply` 裡，最終文字與語音都以 `reply` 為準。

```js
avatar.on("sentence", ({ text }) => appendToBubble(text));
avatar.on("reply", ({ text }) => replaceBubble(text));
avatar.on("error", ({ code, retryAfterSeconds }) => {
  if (code === "RATE_LIMITED") {
    showNotice(`請於 ${retryAfterSeconds ?? 60} 秒後再試。`);
  }
});
```

| 代碼 | 觸發情境 | 建議處理 |
|---|---|---|
| `UNAUTHORIZED` | HTTP 401 或 403：金鑰無效、已停用、origin 不在 allowlist，或 `projectId` 與金鑰綁定的專案不符。 | 停用對話 UI，不要重試。 |
| `RATE_LIMITED` | HTTP 429：超過每分鐘速率或每日配額；有 `Retry-After`（或串流 `error` 事件的 `retry_after_ms`）時會帶 `retryAfterSeconds`。 | 依 `retryAfterSeconds` 退避後再試。 |
| `CHAT_FAILED` | 其他對話失敗：網路錯誤、後端 5xx、串流中途的 `error` 事件，或沒有收到完整回答。已開口的部分會停掉。 | 提示稍後再試。 |
| `SPEECH_FAILED` | 語音合成失敗。SDK 仍會讀完回答並派送 `reply` 事件後才 reject，宿主可只顯示文字。 | 降級為純文字回覆。 |

若初始化時設定 `audioOutput: "silent"`，`ask()` 一樣會驅動嘴型並正常 resolve，只是 SDK 不出聲，適合宿主自行播放同一段語音的情境。

## JavaScript API

### `await OpenVmanAvatar.clearAssetCache()`

清掉 SDK 存在這個網域 Cache Storage 的播放程式與人物檔，下次 `init()` 會重新下載。可在 `init()` 前呼叫，不需要 instance；有清到東西回 `true`。人物顯示異常、想讓訪客「回到第一次開」時使用，不必依賴 SDK 內部的快取名稱。

### `await OpenVmanAvatar.listCharacters()`

回傳目前可用角色清單，可在 `init()` 前呼叫，不需要 instance。只列出素材完整（影片與驅動資料齊全）的角色，回傳 `{ charId, label }[]`。

```js
const characters = await OpenVmanAvatar.listCharacters();
for (const { charId, label } of characters) {
  const option = document.createElement("option");
  option.value = charId;
  option.textContent = label;
  characterSelect.append(option);
}
```

### `await avatar.ask(text)`

只在對話模式可用，完成一整輪對話並回傳回覆文字，詳見上方[對話模式](#對話模式)。

### `await avatar.listen({ maxSeconds })`

用麥克風錄一句話並回傳文字，可直接交給 `ask()`。目前只有[官網試用](../website-trial.md#語音輸入按我說話)的金鑰能用，其他金鑰會得到 `UNAUTHORIZED`；沒有設 `embedKey` 回 `INVALID_OPTIONS`。

- 要直接在 click／tap 的處理函式裡呼叫。它會先停掉虛擬人正在講的內容，並在同一次點擊裡啟用喇叭，之後的 `ask()` 才播得出聲音。
- `avatar.stopListening()` 結束錄音並送出，`listen()` 隨後 resolve 為文字；超過 `maxSeconds`（預設 30，最多 120）會自動結束。使用者還沒允許麥克風就呼叫等於取消。
- `avatar.cancelListening()` 丟掉這次錄音，`listen()` resolve 為空字串；`destroy()` 也會取消。
- `avatar.listening` 從呼叫 `listen()` 起為 `true`，直到拿到文字或錯誤。
- 錯誤的 `message` 是可以直接顯示的中文（`INVALID_OPTIONS` 除外，那是程式寫錯），同時會派送 `error` 事件。
- 開始上傳前就關掉麥克風。錄音中呼叫 `ask()`、`greet()`、`playAudio()` 或 `pushPcm()` 會取消錄音，不會在虛擬人講話時還開著。

### `await avatar.playAudio(source)`

接受 `Blob` 或 `ArrayBuffer`，由瀏覽器解碼、播放並同步驅動嘴形。新的 `playAudio()` 會中止並取代前一次完整音訊。

```js
const response = await fetch("https://YOUR_AUDIO_SERVICE/example.wav");
await avatar.playAudio(await response.arrayBuffer());
```

### `await avatar.pushPcm(chunk)`

接受 `Int16Array` PCM chunk。SDK 會按照呼叫順序排入 Web Audio 時間軸，適合外部 TTS 的串流結果。

```js
for await (const chunk of pcmStream) {
  await avatar.pushPcm(chunk);
}
```

每個 chunk 必須是 16 kHz、單聲道、signed 16-bit PCM samples。若網路 payload 是 bytes，宿主應先處理 byte order 與 alignment，再建立 `Int16Array`。

如果宿主已播放相同音訊，初始化時請設定 `audioOutput: "silent"`。SDK 仍會排程 PCM 並驅動嘴型，但不會將訊號送至喇叭，可避免重複出聲。

### `avatar.interrupt()`

立即停止完整音訊與 PCM queue，清除嘴形狀態並派送 `{ state: "stop" }`；`ask()` 進行中時一併中止對話串流與還沒送出的合成。

### `await avatar.rebuildAudio()`

收到 `AUDIO_STALLED` 後，可由宿主顯示按鈕，直接在使用者點擊的處理函式裡呼叫 `rebuildAudio()`。SDK 會停止目前回答與音訊佇列，並在同一次手勢中建立及啟用新的 AudioContext。若要重播，宿主可在方法完成後重新送出音訊或詢問。`audioOutput: "silent"` 的聲音由宿主管理，此方法會直接完成。

### `avatar.on(type, handler)`／`avatar.off(type, handler)`

新增或移除同一 JavaScript context 內的事件 handler。

### `avatar.destroy()`

停止音訊並移除 SDK 建立的 root、style 與可見資源。vendor WASM 沒有 terminate API，因此 destroy 後必須重新載入頁面才能建立新 runtime。

## 事件

| 事件 | Payload | 說明 |
|---|---|---|
| `ready` | `{ type: "ready" }` | runtime 與角色已可用；在 init 完成後訂閱也會收到。 |
| `speaking` | `{ type, state: "start" \| "stop" }` | 音訊播放狀態。`start` 在第一段音訊真正開始播時才派送；佇列播完後再等 300 ms 沒有新音訊才派送 `stop`（`audioLeadMs: 0` 時播完立即派送），照播放速度送 PCM 的空檔不會斷成好幾段。 |
| `reply` | `{ type, text, sessionId, traceId }` | 對話模式取得回覆文字，於語音合成前派送。`sessionId` 是這個 instance 的對話 ID，`traceId` 是後端這一輪的追蹤 ID（後端沒給時為空字串），可用來對照後端 log 與對話紀錄。 |
| `listening` | `{ type, state: "recording" \| "transcribing" \| "stop" }` | 語音輸入的狀態。`recording` 在麥克風真的打開後才派送。 |
| `error` | `{ type, code, message, retryAfterSeconds?, recoverable?, paused?, readyState? }` | 音訊、畫面、資源、autoplay 或對話錯誤。`retryAfterSeconds` 用於 `RATE_LIMITED`，恢復資訊見下方的錯誤碼表。 |
| `destroyed` | `{ type: "destroyed" }` | instance 已清理。 |

## CSP

宿主網站若有 Content-Security-Policy，至少需允許 openVman origin：

```http
Content-Security-Policy: script-src 'self' https://YOUR_OPENVMAN_HOST; connect-src 'self' https://YOUR_OPENVMAN_HOST; media-src 'self' https://YOUR_OPENVMAN_HOST; style-src 'self' 'unsafe-inline'
```

使用 v2 時，請在宿主網站既有政策中允許 `worker-src blob:`、`media-src blob:`，並在 `script-src` 允許 SDK 來源及 `'wasm-unsafe-eval'`，在 `connect-src` 允許 SDK 與人物素材來源。跨來源模組必須回傳 JavaScript MIME。內建 nginx 對引擎檔允許跨來源讀取，另設代理時請保留 CORS 回應標頭。設定查詢與金鑰保護的素材需允許宿主 Origin、GET 與 OPTIONS 預檢的 `X-Embed-Key`。SDK 不修改宿主政策。

SDK 會建立 inline style 與 element style，因此目前需要 `style-src 'unsafe-inline'`。

## 公開資源

人物大多屬於某個專案（2026-10-16 起全部人物都是專案專屬），不帶憑證讀不到素材。初始化時有給 `embedKey` 且使用預設素材網址，SDK 會自己帶金鑰讀取：先照公開人物的方式要，被拒才帶金鑰再要一次，所以公開人物不會用到金鑰的次數，v2 與原版相同。檔案先下載再以 Blob 播放，宿主網站的 CSP 要允許 `media-src blob:`。金鑰的人物清單要包含這個人物，載入一次約算 2～3 次請求。自訂外部素材網址不會收到金鑰。

播放模式（沒有 `embedKey`）、不能允許 `blob:` 的網站，或不想把金鑰放進頁面時，請由你的網站伺服器轉發 `/static/characters/`，在轉發時加上 `X-Embed-Key` 與金鑰白名單內的 `Origin`，金鑰只放在伺服器端。nginx 範例：

```nginx
location /static/characters/ {
    proxy_pass https://<openVman 網址>/static/characters/;
    proxy_ssl_server_name on;
    proxy_set_header Origin "https://your-site.example";
    proxy_set_header X-Embed-Key "<embed key>";
}
```

| 路徑 | 用途 |
|---|---|
| `/static/sdk/openvman-avatar-sdk.js` | IIFE SDK。 |
| `/api/v1/public/avatar/mouth-engines` | 依公開人物清單權限提供引擎設定，僅供讀取。 |
| `/static/sdk/engine/` | v2 模組、Worker、模型與 manifest。 |
| `/static/characters/<characterId>/render_data.json.gz` | v2 嘴型資料，與影片使用相同權限。 |
| `/static/characters/<characterId>/gnm_face.vman.gz` | gnm 照片人物資料，與影片使用相同權限。 |
| `/static/sdk/runtime/OpenVmanAvatarRuntime.js` | 內部 runtime 公開別名。 |
| `/static/sdk/runtime/OpenVmanAvatarRuntime.wasm` | 內部 WASM 公開別名。 |
| `/api/v1/characters` | 可用角色清單（唯讀）。不帶憑證只列全域公開的人物；帶 `X-Embed-Key` 時只列金鑰允許的人物：全域公開人物加上金鑰綁定專案的專屬與指派人物，列出的人物素材都讀得到。 |
| `/static/characters/<characterId>/combined_data.json.gz` | 角色驅動資料。專案專屬人物要帶 `X-Embed-Key`。 |
| `/static/characters/<characterId>/01.webm` | 透明角色影片。專案專屬人物要帶 `X-Embed-Key`。 |
| `/api/v1/chat` | 對話模式的回答端點（需 embed key 或 session）。 |
| `/api/v1/chat/stream` | 同一個回答以 SSE 逐句送出，SDK 的 `ask()` 預設走這條（需 embed key 或 session；事件格式見[串接快速開始](../integration-quickstart.md)）。 |
| `/api/v1/tts/stream` | 對話模式的語音合成端點，SDK 帶 `format: "pcm16k"` 邊收邊播（需 embed key 或 session）。 |
| `/api/v1/trial/speech` | `listen()` 的語音辨識，只有官網試用金鑰能用。 |
| `/v1/audio/speech` | 整句語音合成；部署沒有 `/api/v1/tts/stream` 時 SDK 退回這條（需 embed key 或 session）。 |
| `GET /api/v1/knowledge/qa/nodes` | 快速問答的題目樹（唯讀，需 embed key 或 session）。embed key 只讀得到它綁定的專案，帶別的 `project_id` 回 403；而且只拿到前台會顯示的分類與題目（隱藏的不回），欄位為 `node_id`、`label`、`order`、`child_ids`、`qa_entries`（`question`、`full_question`、`image_id`）、`children`。 |
| `GET /api/v1/knowledge/qa/nodes/<nodeId>/merged` | 展開一個快速問答節點（唯讀，限金鑰綁定的專案）。embed key 只拿到顯示中的題目，欄位為 `index`、`q`、`a`、`img`、`url`；隱藏的分類回 404。 |
| `GET /api/v1/knowledge/qa/images/<imageId>` | 快速問答與回答附的圖片（唯讀，限金鑰綁定的專案；embed key 只讀得到顯示中的題目引用的圖，其餘回 404）。`<img src>` 帶不了 `X-Embed-Key`，請用 `fetch` 帶標頭取回後轉成 blob URL；每張圖都計入每分鐘限流與每日配額。 |

`/api/embed/*`、`/ws/embed/*`、`/embed/avatar`、`/vman-embed.js` 與 `<vman-avatar>` 都不是支援的串接面，且已全數回 404。除上表列出者外，openVman 內部使用的 `/api/v1/*` 其餘端點不屬於 Avatar SDK 公開契約；embed key 也只能存取上表所列路徑。

## 錯誤碼

| 代碼 | 意義 |
|---|---|
| `INVALID_OPTIONS` | 初始化選項無效。 |
| `INSTANCE_EXISTS` | 同頁已有不同設定的 runtime。 |
| `RUNTIME_DISPOSED` | runtime 已 destroy，或人物影片在 runtime 建立後解碼／播放失敗，必須重新載入頁面。 |
| `DOM_CONFLICT` | 宿主頁已占用 vendor 固定 DOM ID。 |
| `RESOURCE_LOAD_FAILED` | vendor JS、WASM 或角色資源載入失敗。 |
| `AUDIO_PLAYBACK_FAILED` | 音訊讀取、解碼或播放失敗。 |
| `AUDIO_STALLED` | 喇叭模式開始播放 1500 ms 後取樣，400 ms 內音訊時鐘沒有前進，嘗試一次 `resume()` 後再等 600 ms 仍停住。事件帶 `recoverable: true`，宿主可請使用者點擊重建音訊。 |
| `AUTOPLAY_BLOCKED` | 瀏覽器要求先有 click／tap 等 user gesture。播音訊時（只有 `audioOutput: "speaker"` 會發生）讓呼叫失敗；人物影片被擋時只透過 `error` 事件通知、不讓 `init()` 失敗，使用者點一下影片就開始播（見 `avatar.videoAwaitingGesture`）。 |
| `WEBGL_CONTEXT_LOST` | 瀏覽器丟掉了嘴型用的 WebGL 畫布。人物影片照常播放、不再貼嘴型，直到重新載入頁面；這個錯誤只透過 `error` 事件通知，不會讓呼叫失敗。 |
| `VIDEO_STALLED` | 人物影片在前景連續 2000 ms 未前進。SDK 會先嘗試播放暫停的影片，等待初次手勢期間跳過檢查。事件帶 `paused` 和 `readyState`，提示與是否重新載入由宿主決定。 |
| `UNAUTHORIZED` | 對話請求回 401 或 403。 |
| `RATE_LIMITED` | 對話請求回 429，可能帶 `retryAfterSeconds`。 |
| `CHAT_FAILED` | 對話請求失敗或回應缺少 `reply`。 |
| `SPEECH_FAILED` | 語音合成請求失敗。 |
| `MICROPHONE_BLOCKED` | `listen()`：使用者或網站設定不允許麥克風。 |
| `MICROPHONE_UNAVAILABLE` | `listen()`：沒有麥克風、瀏覽器不支援錄音，或錄音中斷。 |
| `NO_SPEECH` | `listen()`：沒有錄到聲音或聽不清楚。 |
| `LISTEN_FAILED` | `listen()`：錄音太長、連線或辨識失敗。 |

## 排錯

### SDK 或 runtime 404

確認 script 使用完整 openVman URL，並確認 `admin` service 已建置最新 SDK 且正常運行。

### 有角色但沒有聲音

第一次 `playAudio()` 或 `pushPcm()` 應直接放在使用者操作 handler 內，並確認分頁未靜音。完整音訊還需使用瀏覽器支援的編碼。

### PCM 有雜音或速度錯誤

確認資料是 16 kHz、mono、signed 16-bit PCM，而且 byte order 與 chunk 邊界正確。不要把 WAV header 一起傳給 `pushPcm()`。

### 角色有矩形背景

SDK root 本身是透明的；矩形背景通常來自不含 alpha 的 WebM 素材，必須更換角色素材。

## 瀏覽器與授權

SDK 依賴 ES2022、Fetch、Web Audio、WebAssembly、WebM 與透明 Canvas，應使用近期 Chrome、Edge、Firefox 或 Safari 實機驗證。每次對外發布前，至少要從不同 origin 測試 init、`playAudio()`、`pushPcm()`、`interrupt()`、destroy 與行動裝置尺寸。

avatar runtime 與角色資料可能包含第三方著作。對外提供前，仍須取得引擎嵌入／再分發與角色資料的書面授權；公開名稱改為 openVman 不會改變原始著作權歸屬。
