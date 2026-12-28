# gnm-pipeline

把一張正面照片做成 [gnm 引擎](../frontend/shared/avatar-engine/gnm/README.md)能載入的人物檔 `gnm_face.vman.gz`。管理者在後台人物卡片按「產生 gnm」時由這裡的 worker 執行，也可以手動執行。worker 預設不啟動。

## 執行

```bash
docker build -t gnm-pipeline:local gnm-pipeline
# 模型共 3.6 GB，只下載一次；每個檔都固定版本並核對 SHA-256
docker run --rm -v <模型資料夾>:/models gnm-pipeline:local fetch
docker run --rm --network none --memory 12g --memory-swap 12g --cpus 8 --tmpfs /tmp:size=1g \
  -v <模型資料夾>:/models -v <照片資料夾>:/in:ro -v <輸出資料夾>:/out \
  gnm-pipeline:local make /in/photo.png /out/<人物 ID>
```

容器以 UID 1000 執行，模型與輸出資料夾要讓它能寫。照片不適合時結束碼是 2，原因印在 `unsuitable:` 那一行；其他錯誤是 1。輸出先寫暫存檔再改名，不會出現寫到一半的檔。做好的檔可用 `PUT /api/v1/avatar/{char_id}/gnm-data` 上傳，見[人物素材指南](../docs/guides/avatar-character-assets.md)。

一次只跑一件。每位約 7 分鐘，記憶體最高約 10 GB，不用 GPU。第一次向某位借牙齒時多花約 5 分鐘，結果存在模型資料夾的 `teeth/`，之後直接沿用；可借的有四位，所以剛裝好的主機最多有四張要約 12 分鐘。

## 給後台用的 worker

先執行 `./scripts/ensure-data-dirs.sh` 建好資料夾，再用 `docker compose --profile gnm up -d gnm-pipeline` 啟動。它只看得到 `data/avatar-jobs/gnm`（照片與結果）和模型資料夾，結果由 backend 收進人物資料夾；資料夾不存在時會直接停下，不會由 Docker 用 root 建立。第一次會下載 3.6 GB 模型到 `GNM_MODELS_DIR`（預設 `./data/gnm-models`），下載完才開始接工作；之後每次啟動會核對雜湊。沒有啟動時，後台不會出現「產生 gnm」按鈕；直接呼叫 API 會回「gnm 產製服務沒有啟動」，不會排進去等。

- 從 `vman:gnm-pipeline` 佇列一次做一件，和原版的轉檔佇列分開。進度寫進 backend 建立的工作紀錄。
- 開始前主機可用記憶體不到 `GNM_START_AVAILABLE_GB`（25）就每 2 分鐘再看一次，最多等 6 小時；執行中連續低於 `GNM_STOP_AVAILABLE_GB`（14）就停掉這一件，可以重跑。
- 超過 `GNM_JOB_TIMEOUT`（1800 秒）會停止並標成失敗。
- 正常重啟 worker 時，做到一半的會從頭重做。被強制關掉（主機當機、`docker kill`）的，下次啟動時標成失敗，按重跑才會再做。這個佇列只能有一個 worker。
- 照片不適合的原因會原樣顯示在後台；其他錯誤只寫進容器日誌。

## 照片

- 正面、閉嘴、表情自然、只有一個人，臉寬至少 120 像素，四周要看得到背景。大頭照或整身照都可以，最長邊超過 2560 會先縮小。
- 臉轉超過約 22 度會拒絕，因為再大的角度沒有驗過。18 度以內不調整；18～22 度之間逐漸減少嘟嘴與嘴角下撇的幅度，否則有的人較遠的嘴角會歪。
- 頭只能小幅轉動，手和身體不會動。

### 側臉驗過什麼

角度是擬合出來的 3D 臉相對鏡頭的左右轉角，和 MediaPipe 報的不能互換（甲 12 度、乙 20 度、丙 9 度）。都是 AI 生成的人物，在桌機 Chrome 用肉眼看嘟嘴、張嘴與嘴角下撇，照片不在這個 repo。

| 人物 | 角度 | 結果 |
|---|---|---|
| 甲（閉嘴） | 左 18、右 18 度，各一張 | 不減幅度就對稱自然 |
| 乙（嘴微張） | 右 18 度，一張 | 不減幅度就對稱自然；素材嘴沒閉緊，只當參考 |
| 丙（閉嘴，本來就有點歪嘴笑） | 22 度，一張 | 不減時較遠的嘴角往上翹，減了正常 |
| 丙，照片左右翻轉 | 22 度 | 同上；翻轉只能證明規則左右對稱，不算另一個人 |

丙的問題可能來自角度，也可能來自他原本的表情，一個人分不出來。22 度以上沒有素材。

## 流程

| 步驟 | 做法 | 程式 |
|---|---|---|
| 找臉 | MediaPipe 特徵點，在照片裡框出臉的範圍 | `photo.py` |
| 去背 | 人物與背景分開，背景補滿；合成圖常有的描邊會量出寬度後補掉 | `cut_out.py` |
| 還原 3D 臉 | Google GNM Prediction 擬合臉型、表情、姿勢與相機，約 5 分鐘 | `fit.py` |
| 貼上照片 | 每個頂點取它在照片上的像素，靜止時和照片相同；臉旁邊的照片跟著下巴移動 | `face.py`、`around.py` |
| 牙齒 | 閉嘴的照片看不到牙齒，向膚色最接近的一位借上排牙 | `teeth.py`、`mouth.py` |
| 打包 | 只留畫得到的部分，約 1～1.3 MB；超過後端上限（壓縮後 8 MB、解壓後 32 MB）就降低 JPEG 品質重包 | `pack.py` |

## 測試

```bash
cd gnm-pipeline && python -m pytest
```

測試只用程式產生的圖和假的頭部網格，不需要模型或照片。`test_pack.py` 會用後端的驗證器檢查打包結果；`test_imports.py` 要在映像檔裡跑才有意義，沒裝套件的環境會略過。

## 來源與授權

repo 與映像檔都不含模型、照片或人臉圖片，全部由 `fetch` 從下列固定版本取得，網址與雜湊在 `pipeline/files.py`。

| 元件 | 版本 | 授權 |
|---|---|---|
| [GNM 與 GNM Prediction](https://github.com/google/GNM)（Google）程式 | commit `69a73d4e` | Apache 2.0 |
| 頭部模型 [google/gnm-v4](https://huggingface.co/google/gnm-v4) | `8d61589a` | Apache 2.0 |
| 特徵點模型 [google/glr-v4](https://huggingface.co/google/glr-v4)、網格模型 [google/gmr-v4](https://huggingface.co/google/gmr-v4) | `e7139c98`、`d035e287` | Apache 2.0 |
| [MediaPipe](https://github.com/google-ai-edge/mediapipe)（Google）程式與 `face_landmarker`、`selfie_multiclass_256x256` 模型 | 1.5.0；模型版本 1 | Apache 2.0 |
| [PyMatting](https://github.com/pymatting/pymatting) | 1.1.16 | MIT |
| 借牙齒的四段影片 | 與 GNM 程式同一個 commit | Apache 2.0 |

那四段影片裡的人不是真人：GNM 的 [`sample_data/README.md`](https://github.com/google/GNM/blob/69a73d4e70c0daacdb2af9e71cc8e52260868781/gnm/prediction/fitter/sample_data/README.md) 寫明由 Google Veo 生成，並附上提示詞與雜湊，沒有寫 Veo 的版本。`channels.json` 的通道定義沿用 GNM OPENXR_HEAD 的表情參數名稱。其餘 Python 套件的版本見 `requirements.txt`。
