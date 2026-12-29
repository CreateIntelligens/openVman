# 角色動作測試頁

測試入口為現有站台的 `/experiments/avatar-motion/`，由 avatar 靜態服務提供，經既有 nginx 對外。此入口為獨立技術預覽；正式 Vue 前台的限定人物試用見下方「接入正式 Vman」，嵌入 widget 與 Avatar SDK 公開介面維持既有契約。

預覽原始碼在 `frontend/app/public/experiments/avatar-motion/`，Vite 建置時隨 `public/` 複製進 avatar 映像，和前台一起經 CI 與 watchtower 部署；修改後需重新建置映像。驗證使用實際提供給使用者的網址。

## HCIOT 素材與對嘴資料

目前使用 `.design/hciot-motion-clips/` 的四支 1080×1920、30 fps、8 秒 MP4。來源音軌為靜音，轉檔時移除。

| 控制項 | 來源 | 封裝時間軸 | 播放行為 |
|---|---|---|---|
| 待機 | `waiting-command.mp4` | 0–8 秒 | 循環 |
| 思考 | `thinking.mp4` | 8–16 秒 | 循環；此時不播放測試語音 |
| 說話 | `waiting-command.mp4` | 0–8 秒 | 以穩定、未遮嘴的畫面對嘴，音訊結束回待機 |
| 比心 | `idle.mp4` | 16–24 秒 | 完整播放一次，再回待機 |
| 道別 | `bye.mp4` | 24–32 秒 | 完整播放一次，再回待機 |

`idle.mp4` 中段會比心，故介面以實際動作命名，待機及說話採 `waiting-command.mp4`。四片首尾皆回到接近雙手腰前的姿勢；表情與頭姿仍有微小差異，手動在動作中段切換也會看見姿勢差異。

準備素材：

```bash
bash frontend/app/scripts/prepare-hciot-motion.sh
# 可選擇其他來源目錄（檔名及規格須相同）：
# bash frontend/app/scripts/prepare-hciot-motion.sh /path/to/clips
```

腳本只傳入上述四支影片，並在既有 `avatar-pipeline` 容器內處理；輸入副本留在已忽略的 `/data/avatar-jobs/motion-lab-hciot-v1/`。需要容器已設定既有的 `AVATAR_BUNDLE_KEY`。每片正規化為 25 fps、200 幀；各自擷取特徵點、平滑、計算裁切框與姿態，避免相鄰動作互相影響幾何資料。四段使用共用臉部模板，封裝為 800 幀／32 秒的 VP9 影片及對應的 `combined_data.json.gz`，同步標記以整份封裝的幀序重新寫入。動作起點設為關鍵幀，並檢查全部幀的標記、幀數與起點關鍵幀。

產物安裝到 `/data/avatar/0624/motion-lab/hciot-v1/`：

- `01.webm`：1080×1920、25 fps、無聲 VP9。
- `combined_data.json.gz`：新人物的專屬逐幀資料與加密裁切資訊。
- `manifest.json`：來源 SHA-256、規格、動作時間軸。

安裝先在同一檔案系統完成驗證，再原子發布目錄；已存在且來源相同時略過，來源不同需使用新版本目錄。原始 `0624/01.webm`、舊 JSON 與來源 MP4 均保留。產物經既有 `/static/characters/0624/...` 權限檢查提供，未複製到公開靜態目錄；本預覽沿用能讀取 `0624` 的帳號權限。

頁面先檢查登入及新資料包存取權限，再驗證 manifest 的版本、規格及時間軸，預載完整影片後才初始化 SDK，避免整檔預載與 SDK 的媒體 Range 請求同時進行。預載失敗時會說明錯誤，且尚未消耗一次性的 runtime。SDK 使用 `characterId: "hciot-v1"` 與 `assetsBaseUrl: "/static/characters/0624/motion-lab"`。四段共用同一個 runtime；切換維持新資料包的原始時間與幀索引。預覽使用局部堆疊層級，確保交接遮罩與狀態標籤顯示在 SDK 畫布上。

## 快取與交接

載入時將影片完整存入同一份 Blob URL，並初始化一次 SDK。就緒後切換與循環不重新請求影片、JSON 或 WASM。另預備最多三個停在區段起點的待命播放器，加上一個正在播放的播放器。命中時直接交給既有 WASM；換下來的播放器在背景跳回起點，準備下次循環。快取未命中的動作會在既有待命播放器中準備，播放器數量維持上限。

瀏覽器提供的 `navigator.deviceMemory` 不超過 4 GiB 時，待命上限降為兩個；未提供資訊時使用三個。無法建立待命解碼器時退回單播放器，仍使用已下載的 Blob。離頁會中止準備、清除播放器及釋放 Blob。此上限不代表已測得實體手機記憶體用量。

快取準備期間維持原動作，實際交接時才保留上一張畫面；確認 WASM 已繪製新播放器的畫面後，以 180 ms 緩進緩出淡化，再回填舊播放器。錄影也記錄同一淡化，中途切換保留當下可見的合成畫面。頁面詳情顯示命中次數及完整交接時間。`motionDemo.snapshot()` 包含 `source`、`segments`、`videoCache` 的 `hits`／`misses`／`entries`／`maxEntries`／`pending`（數量不含正在播放者），以及交接的 `cacheHit`／`prepareMs`／`renderMs`／`ms`。`ms` 包含準備、WASM 畫面與淡化完成。

「自動示範」播放待機、完整比心、思考、說話、完整道別，再回待機，約半分鐘。停止或手動切換會取消舊流程。比心與道別也可隨時手動中斷；正常播完會回待機，不會重複揮手或比心。

## 音訊、錄影與登入

`sample.wav` 為預先準備的 16 kHz 單聲道語音：「我正在測試動作切換，現在開始說話。」，以 Edge TTS 的 `zh-TW-HsiaoChenNeural` 產生。開頁不呼叫 TTS、聊天或設定寫入 API；選取的本機音訊也只留在瀏覽器。

「開始錄影」以 `MediaRecorder` 記錄實際 SDK 畫布與聲音。只有此獨立頁面會攔接 AudioNode 至錄音軌；停止後可下載 WebM，上限兩分鐘。需以使用者按鈕啟動音訊。

未登入時提供「登入 Vman」連結；在同站台的登入分頁完成登入後，回測試頁按「登入後重新檢查」，再載入角色。帳號無權存取、資料遺失或連線失敗時，會在 WASM 啟動前說明。頁面未內建帳密或金鑰。WASM 初始化失敗時使用「重新載入測試頁」，避免同文件重新初始化已處置的 runtime。

## 驗證

```bash
cd frontend/app
pnpm test
pnpm build
```

控制器測試涵蓋最後一次請求優先、原始時間軸循環、單次動作完成、取消、跳轉逾時及播放失敗；另驗證快取重用與上限、失敗退回單影片、manifest 拒絕錯版本或錯時間軸，以及登入恢復。

部署後執行真實 Chrome E2E：

```bash
BASE_URL=https://localhost:8787 \
MOTION_TEST_USERNAME='<測試帳號>' \
MOTION_TEST_PASSWORD='<測試密碼>' \
MOTION_ARTIFACT_DIR=<輸出目錄> \
node frontend/app/scripts/e2e/avatar-motion.mjs
```

`BASE_URL` 預設為 `https://localhost:8787`；`MOTION_CHROME_PATH` 預設 `/usr/bin/google-chrome`。需已安裝 `playwright-core`，可使用全域 agent-browser 套件，或以 `MOTION_PLAYWRIGHT_PACKAGE` 指定其 `package.json`。`ffprobe`／`ffmpeg` 用於檢查錄影音軌。

E2E 包含匿名登入引導與同頁登入恢復、真實 SDK／WASM、canvas 像素及動作時間軸、320／375／414／768／1440 排版、循環、比心與道別播至尾段後回待機、快速切換、完整示範及非靜音錄影、停止後取消舊流程。就緒後要求素材請求數與 SDK／WASM 初始化次數維持不變。

另包含兩個獨立情境：375 寬／觸控／回報 2 GiB 記憶體的有界快取，以及待命解碼失敗退回單播放器。只重跑這兩個情境可設 `MOTION_CACHE_FOCUSED_ONLY=1`。瀏覽器模擬不能取代實體手機、實體喇叭或麥克風測試。

此獨立預覽使用既有 SDK 載入測試資料包，尚未提供正式動作包上傳或對外 SDK 動作 API；正式 Vue 前台的限定人物接線見下節。

## 接入正式 Vman

正式 Vue 前台可選擇 `HCIOT 醫院動作試用`（`hciot-motion`），動作設定只在兩個試用專案啟用。專案 ID 定義在 `frontend/app/src/composables/avatarMotionProfile.ts`，安裝與 E2E 腳本以環境變數帶入同一組 ID。

此人物歸屬其中一個試用專案，透過既有專案資源指派分享給另一個，素材保持受保護；兩個專案的預設人物均指向它。安裝會保留原資源清單與其他政策，只新增此人物及更新人物預設值。使用者已儲存的人物偏好優先，需在設定選取新人物；不覆寫個人偏好。

角色的一般 `01.webm` 與 JSON 是 waiting-command 前 200 幀的中立 8 秒底片。SDK、嵌入 widget 與其他專案可依原本的載入契約使用中立底片。正式 Vue 前台的允許專案則載入 `/static/characters/hciot-motion/motions/hciot-v1/` 完整動作包；缺少或不符規格時回到中立底片。正式 API 與 Avatar SDK 公開介面未增加動作參數。

動作控制：

- 對話等待或 TTS 尚在合成時播放思考；實際語音播放及其首段準備優先於思考。
- 首段 PCM 先等中立說話畫面交接完成，再交給原音訊排程器播放。停止、斷線或換訪客時取消這段等待，舊音訊不會在稍後恢復。
- 比心及道別按鈕只在這個人物的動作試用啟用時顯示；回答期間停用。正常播完回待機，也可由新對話中斷。
- 換人物、切 3D、離頁會停止循環、釋放待命影片與 Blob、還原 canvas 攔接；同人物換專案也重新核對動作範圍。

正式 Vue 前台交接時，待命影片先在背景播放並解碼，WASM 繼續繪製原動作、不凍結；確認新播放器已解出目標片段的畫面才保留當下畫面並切換 WASM 來源。原動作若已播到片段結尾（循環、單次動作完成）則直接切換，不播進下一段。新播放器經 WASM 繪製後，以 180 ms 緩進緩出淡化；舊播放器的跳轉回填延到淡化結束，避免與第一幀解碼競爭。中途取消淡化時保留當下可見的合成畫面，不跳回較早的完整姿勢。待機與說話共用 0–8 秒底片，兩者只改邏輯狀態、不換播放器或歸零；正常循環仍會回到區段起點。獨立預覽也使用同樣的 180 ms 遮罩交接。

背景回填完成或失敗會通知 Vue 更新快取狀態，避免「準備中」計數停留在舊值；這個通知不阻擋淡化或音訊排程。

揭幕前先透過 `requestVideoFrameCallback` 確認解碼幀的 `mediaTime` 位於目標片段，再等待其後一次 WASM 畫面；`play()` 成功或繪製來源是同一個 video 元素，均不能單獨當成新片段已解碼的證據。可取消／逾時，舊片段的回呼不會提早揭幕；不支援此 API 的瀏覽器使用 RAF 檢查 readyState／跳轉狀態作較弱的降級。

片段結尾除了每次畫面更新檢查，也依影片時間排計時器在結尾前 0.04 秒觸發；播到結尾先停在該段最後一幀再交接，避免畫面更新變慢時播進下一段，交接失敗則恢復播放；交接被新的切換取代、而新的切換也失敗時，同樣恢復播放暫停中的舊影片。

連續底片重用由共用播放器的 `reuseContinuousSegment` 選項啟用，預設關閉；正式 session 才開啟。因此獨立預覽的手動切換與格式首輪對照保留原先每次重播起點的行為。

180 ms 淡化比原先 80 ms 多約 100 ms，首段語音仍等這段交接完成後排程。這是降低姿勢閃跳的取捨，不表示完整交接時間縮短；總時間仍包含準備、首個 WASM 畫面與淡化。

從思考切到說話時，若手正停在下巴，先讓手真的放下來再開口：待命播放器停在思考片第 112 格（封裝時間 12.48 秒），以兩倍速播到約第 132 格（13.28 秒，雙手已在腰前）接說話；說話片提早兩格在背景準備。語音與嘴型仍一起放行。各時刻的做法如下，影格編號以思考片起點為 0，定義在 `avatarMotionProfile.ts` 的 `handReleaseStep`：

| 要開口時播到 | 手的位置 | 做法 | 比直接交接多等（桌機 Chrome 實測，A4000 dev） |
|---|---|---|---|
| 第 40～48 格 | 正在抬手 | 兩倍速抬到下巴，再照下一列放下來 | 約 0.55～0.75 秒 |
| 第 49～111 格 | 停在下巴 | 跳到放手段，近乎停住（0.25 倍速）淡化 80 ms，再兩倍速播完交接 | 約 0.5 秒 |
| 第 112～131 格 | 正在放下 | 同一支影片改兩倍速播完再交接 | 最多約 0.4 秒 |
| 其他 | 在腰前 | 直接交接 | 0 |

- 放手段與思考循環共用一個待命播放器：進入思考時停在放手起點，過了放手時刻或離開思考就回到循環起點，播放器上限不變，低記憶體裝置（只有兩個待命播放器）也適用。
- 待命播放器建立失敗、退回單播放器時沒有放手段，手在下巴時照直接交接。
- 背景分頁不播放手段，直接切到說話。
- 放手最多佔 1.5 秒，逾時就直接切到說話；停止、換訪客或新的動作會立刻取消。
- 影格範圍是針對 `hciot-v1` 素材逐格量測手、肩、鼻尖得出，更換思考片時必須重量。

控制器與快取的共用來源在 `frontend/shared/avatar/motion/`。預覽的靜態副本以 `node frontend/app/scripts/sync-avatar-motion.mjs` 同步；`pnpm check:motion`、build 與回歸測試會拒絕副本分歧。

### 安裝與部署

先準備上一節 HCIOT 動作包，再以環境變數提供有權限的 ROOT 管理員執行：

```bash
MOTION_TEST_USERNAME='<管理員帳號>' \
MOTION_TEST_PASSWORD='<管理員密碼>' \
MOTION_PILOT_PROJECT_IDS='<試用專案 ID>,<試用專案 ID>' \
bash frontend/app/scripts/install-hciot-motion-pilot.sh
```

腳本在 `avatar-pipeline` 容器內產生中立底片，經現有 `POST /api/v1/avatar` 登錄受保護的人物、複製動作包，並以既有 assignments／policy API 更新指定專案。Cookie 寫入請求帶同源 Origin，不繞過認證。帳密不寫入檔案。原政策備份留在 `/data/avatar-jobs/hciot-vman-install/<project_id>-policy-before.json`；重跑保留第一份備份。同名人物若屬於其他專案，安裝會停止。

前台程式照一般流程部署：推上 main 後由 CI 建映像、watchtower 換版，不在正式機另外 build 或關閉 watchtower。

要還原專案預設人物時，經 policy API 套回上述備份，並保留其他同仁後來更新的政策欄位；人物正在使用時不要刪除資源或素材。

### 正式對話 E2E

```bash
BASE_URL=https://localhost:8787 \
MOTION_TEST_USERNAME='<測試帳號>' \
MOTION_TEST_PASSWORD='<測試密碼>' \
MOTION_TEST_PROJECT_IDS='<試用專案 ID>,<試用專案 ID>' \
MOTION_ARTIFACT_DIR=<輸出目錄> \
node frontend/app/scripts/e2e/avatar-motion-vman.mjs
```

這份腳本驗證正式前台的真實聊天、TTS／AudioContext 輸出、對話動作切換、手勢、停止取消、換人物／回切、五種寬度與角色就緒後不重載，另保存實際 UI＋音訊錄影。它隔離測試帳號的遠端偏好 PUT，使用者的個人選擇維持原樣，因此不驗證偏好持久化；不偽造聊天或 TTS 成功。實體手機與實體喇叭／麥克風仍需另驗。

排查畫面閃爍時可加診斷旗標：`MOTION_FLASH_CAPTURE=1` 額外保存畫布 alpha／亮度樣本、CDP 整頁合成幀與頁面事件（全螢幕、可見性、生命週期、WebGL context），`MOTION_IMMERSIVE=1` 以全螢幕執行，`MOTION_FLASH_CHAT_ONLY=1` 只跑真實對話與停止。`MOTION_VIEWPORT_WIDTH`／`MOTION_VIEWPORT_HEIGHT`／`MOTION_DEVICE_SCALE_FACTOR` 指定 viewport，`MOTION_DEVICE_KIOSK=1` 經設定切成展示機台模式。這些擷取有取樣間隔，未錄到閃爍不代表現場不會閃。

前台全螢幕對話輸入列另有獨立 E2E，驗證實際 fullscreen、五種寬度與短高畫面、真實送出／停止及操作區遮擋；同樣隔離遠端偏好寫入，未涵蓋實體手機鍵盤：

```bash
BASE_URL=https://localhost:8787 \
MOTION_TEST_USERNAME='<測試帳號>' \
MOTION_TEST_PASSWORD='<測試密碼>' \
node frontend/app/scripts/e2e/avatar-fullscreen-chat.mjs
```

## WebM／MP4 混播效能對照

`frontend/app/scripts/e2e/avatar-motion-formats.mjs` 使用真實 SDK／WASM，分別執行全 VP9 WebM、全 H.264 MP4，以及待機／說話用 WebM、思考／比心／道別用 MP4 三組。每組固定四個播放器、相同時間軸、控制器、80 ms 淡化與動作流程；混播組兩個 WebM、兩個 MP4，各播放器只設定一次 Blob 來源。這是獨立的格式快取實驗，正式試用人物目前仍使用 WebM 與原本的 `MotionVideoCache`。

前置條件為已安裝正式試用人物，以及完整動作包目錄內的 `01.mp4`：1080×1920、25 fps、800 幀、H.264／yuv420p、無音軌，0／8／16／24 秒為關鍵幀。MP4 必須保留 WebM 的所有逐幀同步標記，沿用同一份 JSON；轉檔與檢查須在 `avatar-pipeline` 容器內完成，不能只換檔名或使用原始 30 fps MP4。

```bash
BASE_URL=https://localhost:8787 \
MOTION_TEST_USERNAME='<測試帳號>' \
MOTION_TEST_PASSWORD='<測試密碼>' \
MOTION_ARTIFACT_DIR=<輸出目錄> \
node frontend/app/scripts/e2e/avatar-motion-formats.mjs
```

預設依序執行 1440 與 375 寬度的三組情境。`MOTION_FORMAT_VIEWPORTS=desktop,mobile` 與 `MOTION_FORMAT_MODES=all-webm,all-mp4,mixed-state` 可選取子集。效能量測先暖機兩秒，包含正常播放、循環、動作切換及快速取消；錄影另在量測後執行，避免編碼負載混入數據。原始樣本、逐播放器計數、摘要、畫面及混播錄影存於同一輸出目錄。

報告同時列出 `getVideoPlaybackQuality` 的總幀／掉幀、`requestVideoFrameCallback` 的來源幀間距、實際 SDK canvas 新畫面的間距，以及包含淡化的交接時間。連續播放與交接分開計數；總幀計數含待命播放器的解碼／跳轉，不可直接當成觀眾看到的掉幀率。每個來源為 25 fps，不以螢幕 60 Hz 為目標。這份短測每組只跑一輪，375 寬為同一台主機的瀏覽器模擬，不能推論實體手機、Safari 或長時間記憶體表現。

單獨對嘴基準使用同一腳本，設定 `MOTION_FORMAT_MODES=single-lipsync` 與 `MOTION_FORMAT_REPORT_PREFIX=single-report`，保留原六組報告。此模式改載入 `hciot-motion` 原生中立 8 秒／200 幀素材，只建立一個影片播放器、使用原生循環，不建立快取或動作控制器。暖機後持續播放 18 秒測試語音，記錄實際音訊 RMS、AudioContext 排程及 WASM 嘴型貼圖繪製次數，確保量到實際對嘴。量測後另外錄製 8 秒畫面與真實音訊，錄影負載不計入掉幀數據。

`frontend/app/scripts/e2e/avatar-motion-handoff.mjs` 是交接專用錄影探針：用真實 SDK 預載完整的 800 幀 JSON，再載入目前的正式 motion session 原始碼，分別在思考約 1.2／3.5／6.5 秒後切到說話並播放測試語音，保存實際淡化合成影片與逐格像素變化。設定 `MOTION_ARTIFACT_DIR` 可保留修改前後兩份產物。此探針沒有正式 Vue 對話狀態機，不能替代前述正式有聲 E2E；錄影本身有負載，也不是效能比較基準。
