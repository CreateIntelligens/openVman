# 照片人物（gnm）

讓一張照片做成的人物開口說話。`AvatarEngine.loadGnmCharacter()` 把它放上畫面，聲音播放、串流與嘴型模型都是[實驗嘴型引擎](../README.md)的同一份，只換掉畫面：臉是貼著照片的 3D 網格，頭髮、衣服與身體是照片本身，跟著小幅移動。不需要影片。

管理者在後台把人物的「嘴型」改成 gnm 才會用到，做法見[人物素材指南](../../../../docs/guides/avatar-character-assets.md)。目前沒有人物開啟，也還不能從照片自動產生素材。

## 使用

```js
const engine = await AvatarEngine.create({ canvas, gnmCanvas, runtimeBaseUrl });
await engine.loadGnmCharacter("/static/characters/<人物>");   // 照片人物
await engine.loadCharacter("/static/characters/<人物>");      // 換回影片人物
```

`gnmCanvas` 必須是另一張 `<canvas>`：這裡用 WebGL，影片人物用 2D，瀏覽器不讓同一張畫布換種類。頁面要自己決定顯示哪一張。換人物之前會先試畫一次：檔案不符、著色器無法編譯、手機不支援需要的畫布格式或 WebGL 中斷時都會丟出錯誤，畫面上原本的人物照常運作。

這個資料夾與 three.js（r170，壓縮後約 170 KB）在第一個照片人物載入時才下載，路徑是 `<runtimeBaseUrl>three/three.js`，由 `frontend/app/scripts/prepare-avatar-engine.mjs` 從套件複製；要用別的來源就傳 `loadThree`。

`setTuning({ opening, rounding, teeth, speed })` 調整張嘴、嘟嘴、牙齒露出與快慢，範圍同 v2。`lips`、`relax` 收下但沒有作用，因為會改到照片本人的樣子。

畫布像素依頁面上的顯示大小調整，每 0.5 秒檢查一次。每個 CSS 像素最多畫 2 個像素，避免手機的高倍螢幕用掉太多記憶體。

## 嘴型

模型每 40ms 給六個控制值。`channels.mjs` 用 `LIP_FIELD` 的同一張表換成上下唇的位置，再求出最接近的 14 個臉部通道（每個 0～1，並貼近前一步）。每步約 0.1ms，和看完整句才求解的結果相關 0.99 以上。嘴型的係數表、張嘴的門檻與可調整的範圍都直接取自 v2（`LIP_FIELD`、`OPENING_GAIN_FROM`、`tuning.mjs`），v2 改了這裡就跟著改；`channel-table.mjs` 只剩臉部網格本身的係數，換 3D 臉時才要重產。通道以名稱對應，素材少了某個通道或順序不同都可以。

說話中的停頓由模型的「說話中」旗標分辨；停止時嘴型在約 0.25 秒內淡出。

## 素材：`gnm_face.vman.gz`

每個人物一個 gzip 檔，schema 為 `openvman.gnm.v1`，約 1～1.3 MB。解開後依序是：

| 內容 | 型別 |
|---|---|
| 檔頭長度（4 的倍數） | uint32 |
| JSON 檔頭，尾端補空白 | UTF-8 |
| 頂點位置、貼圖座標 | float32 × 3、× 2 |
| 各通道的頂點位移（只含會動的頂點，乘 `moveScale`） | int16 |
| 臉外照片的位移表（乘 `flowScale`） | int16 |
| 會動的頂點編號、三角形 | uint16 |
| 嘴唇內側明暗 | uint8 |
| 圖片：`person`、`matte`、`teeth`，選用 `ground` | JPEG／PNG |

沒有 `ground` 時背景透明。檔頭的 `eyes` 是上下眼瞼的曲線，缺少就不眨眼；`soften` 讓側臉人物減輕指定通道。`data.mjs` 會先核對長度、索引與圖片類型，不符就拒絕載入，畫面上原本的人物照常運作。

## 限制

- 頭只能小幅轉動，手和身體沒有動作。
- 素材以正面、閉嘴、表情中性的照片為宜；側臉在嘟嘴時嘴角會歪。
- 只在桌機 Chrome 測過。手機與展示機的 GPU、記憶體都沒有數據。

## 來源

臉部網格的拓樸、通道與 `channel-table.mjs` 的係數衍生自 [GNM Head](https://github.com/google/GNM)（Google，Apache License 2.0）。人物素材不放進這個 repo。
