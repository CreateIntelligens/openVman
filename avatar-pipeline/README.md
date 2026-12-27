# avatar-pipeline

把一段正面說話的影片（或一張正面人像圖）轉成虛擬人前台能載入的素材包。backend 收上傳、排工作，
這個容器一次跑一件，產物直接寫回共用的 `/data`，轉完 backend 再把它登錄成角色。

## 素材包格式

每個角色在 `data/avatar/<char_id>/` 有兩個檔案，另有一個選用的實驗嘴型資料：

| 檔案 | 內容 |
|---|---|
| `01.webm` | VP9、25 fps、無聲；來源有透明通道時輸出 `yuva420p`（WebM `alpha_mode=1`），否則 `yuv420p`。右上角 4×4 像素是幀同步標記，灰階值 `(frame % 7) * 40`，透明素材上也強制不透明，前台 runtime 靠它從畫面反推幀序 |
| `combined_data.json.gz` | `json_data`：每幀一列，16 個姿態矩陣值接 209 個變形點的 (x, y)，座標在 180 方格內；`combined_data`：Base64(IV ‖ AES-128-CBC(內層 JSON))，內層有共用的臉部模板（465 點）、每幀嘴部裁切框、幀數 |
| `render_data.json.gz`（選用） | 實驗嘴型引擎用的 `openvman.render.v2`：從產好的 `01.webm` 以 MediaPipe 逐幀追蹤的內外唇環（各 20 點）與裁切框。後台排的轉換工作不產生它（追蹤時間約與整個轉換相當，10 秒影片約多 2 分鐘）；要用實驗嘴型的人物才手動補產生。原版引擎不讀它 |

內層 JSON 的 `uid` 以 `vman_` 開頭。姿態矩陣是模板前 209 點到該幀標準化變形點的最小平方仿射解，
所以模板不必貼合每個人的臉，矩陣會吸收差異。

## 處理流程

1. `ffmpeg` 轉成 25 fps、最長邊 1920 以內、每幀都是關鍵幀的 FFV1 BGRA 中繼檔（無損、保留透明）。
   OpenCV 讀不到透明通道，之後每一步都經 ffmpeg rawvideo 管線讀幀。
2. 首尾銜接（`loop`）：比較第一幀與最後一幀縮圖的平均灰階差，超過門檻就在後面接上倒放片段
   （`0…n-1` 再 `n-2…1`），循環播放時回到第 0 幀不會跳。
3. MediaPipe Face Mesh 逐幀取 478 個 3D 特徵點；透明像素先鋪成中性灰再偵測。第一幀要是單一正臉，臉至少 80×80 像素。
4. 邊打幀同步標記邊轉 VP9（`-auto-alt-ref 0`，隱藏參考幀會讓幀序對不上）。
5. 特徵點、裁切框中心、姿態矩陣各做一次對稱 5 幀平滑（零相位，不產生延遲）。
6. 加密、gzip、寫檔。

單一 ffmpeg 步驟超過 900 秒就中止並回報失敗。

## 輸入

| 類型 | 副檔名 | 處理 |
|---|---|---|
| 影片 | `.mp4`、`.mov`、`.webm` 等 ffmpeg 讀得到的格式 | 音軌丟棄；VP8／VP9 WebM 帶 `alpha_mode=1` 時改用 libvpx 解碼，ffmpeg 內建解碼器會忽略透明通道 |
| 圖片 | `.png`、`.jpg`、`.jpeg`、`.webp` | 解碼一次後複製成 10 秒（250 幀）的靜止片段；PNG／WebP 的透明通道保留 |

圖片只解碼一次再用 `loop` 濾鏡複製，不用 `-loop 1` 反覆讀檔：帶 C2PA 簽章或 IEND 後有多餘位元組的 PNG
（AI 生成圖常見）在 `-loop 1` 下解不出下一幀，會一直卡住。

首尾銜接由 `--loop` 控制：`auto`（預設）只在首尾差超過 `--seam-threshold`（預設 6.0，0–255 灰階）時接倒放，
`always` 一律接，`off` 不接。靜止圖片首尾相同，不會接。

特徵點與幾何函式移植自 [DH_live](https://github.com/kleinlee/DH_live)（MIT），去掉 torch 路徑。

## 設定

複製 `.env.example` 成 `avatar-pipeline/.env`：

| 變數 | 說明 |
|---|---|
| `AVATAR_BUNDLE_KEY` | 16 個 ASCII 字元的加密金鑰，必填；前台 runtime 用同一把解密，部署後不要換 |
| `AVATAR_PIPELINE_JOB_TIMEOUT` | 單件上限秒數，預設 1800 |
| `REDIS_URL` | 由 compose 注入 |

## 佇列契約

- 佇列名稱 `vman:avatar-pipeline`，函式 `build_avatar_bundle`，payload `{"job_id", "input_path", "output_dir"}`。
- 狀態寫在 Redis `vman:avatar-pipeline:job:<job_id>`（24 小時），欄位 `state`（queued／running／done／failed）、`stage`、`done`、`total`、`error`、`frame_count`、`width`、`height`。backend 的 `app/avatar/jobs.py` 用同一把 key，改欄位要兩邊一起改。
- 一次只跑一件（`max_jobs = 1`），不重試；逾時或 MediaPipe 當掉只影響那一件。

## 手動使用

```bash
docker compose exec avatar-pipeline \
  python -m pipeline.cli --input /data/avatar-jobs/clip.mp4 --output /data/avatar-jobs/out
```

完成時最後一行是 JSON，含 `frame_count`、`width`、`height`、`alpha`（是否保留透明）、
`seam_difference`（首尾差）、`ping_pong`（是否接了倒放）。

產出的 `01.webm` 與 `combined_data.json.gz` 複製到 `data/avatar/<char_id>/` 並在後台登錄即可；
或直接在管理後台「虛擬人 → 從影片或圖片產生人物」上傳，backend 會自動排程與登錄。
手動執行時加 `--render-data` 會在最後另外產生 `render_data.json.gz`，失敗只記警告；
轉換工作的輸出目錄有這個檔時，backend 驗證後一併存下。

既有人物要用實驗嘴型，只需從它自己的影片補產生實驗資料，不重寫影片或 `combined_data`：

```bash
docker compose exec avatar-pipeline \
  python -m pipeline.video_lips --video /data/avatar/<char_id>/01.webm \
  --output /data/avatar/<char_id>/render_data.json.gz
```

頭轉到太側面、或嘴被東西擋住時，畫嘴會破圖，所以工具會逐格算出 `mouthWeight`（1 照常畫，0 直接用影片原本的嘴）。整段都不必收嘴的影片不寫這個欄位。
- 轉頭：左右 40 度開始收，48 度完全閉上；轉回 30 度以內才重新張開，因為過了 60 度，估出的角度會倒退。
- 遮擋：嘴部明暗分布跟這支影片平常的樣子相似度低於 0.33，或嘴角外側的膚色整個變了，連續三格以上就算被擋住，前後各多停 7 格。

用 3D 照片臉（角度已知）和 10 位人物加上手、麥克風、布、印字紙、皮革、杯子測過：55 度以上都不再破圖，碰到嘴的格子都有收住；43 支正常影片沒有誤收。真人側臉還沒測。整段大半時間被擋住的影片無法判斷平常的樣子；完全找不到臉時仍會中止。

完成時輸出的 `warnings` 是給挑素材的人看的提醒，不會擋下產生：嘴巴在畫面裡太小（窄於 40 像素）、臉大多側向一邊、
整段都露齒或張嘴、或有時露齒有時閉嘴。鼻尖到左右臉緣的距離差除以總和超過 0.25，連續五格（0.2 秒）就提醒第一次轉頭的時間。整片中位數已超標時只給原本的側臉提醒。
嘴中心每格移動超過兩格中較小嘴寬的 8%，會指出移動最快的時間。超過 25% 的跳動只有在畫面也能確認時才計入，避免把片頭追蹤錯位算成快移。後台排的轉換工作不產生這份資料，所以後台目前看不到這些提醒。

臉快速移動時，MediaPipe 的接續追蹤會落後：每秒點頭三下可差到一個嘴寬以上，停下來後還要幾格才追上。嘴中心單格移動超過嘴寬 8% 的那幾格會改用單張重新偵測，兩者差超過嘴寬 8% 才採用，次數記在輸出的 `tracking.redetected`。用真人物影片加上已知位移測，最大誤差由 53.6 降到 1.2 像素（嘴寬 46 像素）；沒有快速移動的影片結果完全不變。

快速往返時，單看全臉追蹤點無法分辨是頭動還是追蹤器抓錯。單格位移超過嘴寬 25% 時，在嘴周取 17×25 個 RGB 樣本，比對前一格和本格。跟著位移取樣的平均絕對差加 2 仍低於原地取樣差的 75% 時，本格寫入 `motionFromPrevious: true`。後端上傳保留這個選用欄位，新版 v2 播放器會保留有畫面佐證的短暫往返。紋理太少或遮擋時仍可能誤判。舊資料可繼續播放，若曾因快速動作出現兩張嘴，請用原影片重新產生並上傳這個檔案。

判斷嘴有沒有張開時，除了逐對看上下唇之間，也看整張嘴：閉著的唇縫比嘴唇更紅，露出的牙齒紅色只有嘴唇的一半左右。
暖光下的牙齒逐對看會有一半被當成閉嘴，嘴唇線就變成鋸齒。這個判斷在 2026-12-24 改過，之前產生、影片中有露齒的人物要重新產生。

產生後到後台人物卡片把「嘴型」切成「實驗」；切換時 backend 會先驗證這個檔。

## 測試

```bash
docker build -t openvman-avatar-pipeline:dev avatar-pipeline
docker run --rm -v "$PWD/avatar-pipeline/tests:/app/tests:ro" \
  -v "$PWD/avatar-pipeline/pytest.ini:/app/pytest.ini:ro" \
  openvman-avatar-pipeline:dev sh -c "pip install -q pytest && python -m pytest -q"
```

測試不需要 MediaPipe 模型以外的外部資源；根目錄的 `pytest.ini` 排除本目錄，
因為主機與 CI 的精簡環境沒有 mediapipe。
