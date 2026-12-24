# 照片人物引擎

`PhotoEngine` 讓一張照片做成的人物開口說話。聲音播放、串流與嘴型模型都沿用[實驗嘴型引擎](../README.md)，只換掉畫面：臉是貼著照片的 3D 網格，頭髮、衣服與身體是照片本身，跟著小幅移動。不需要影片。

**目前沒有任何地方會選用它。** 前台、SDK、後台與素材產製都還沒接上，`prepare-avatar-engine.mjs` 也不會把這個資料夾打包出去。

## 使用

```js
const engine = await PhotoEngine.create({
  canvas, runtimeBaseUrl, loadThree: () => import("three"),
});
await engine.loadCharacter("/static/characters/<人物>");
```

`loadThree` 必填，載入第一個人物時才呼叫，沒有照片人物的頁面不必下載 three.js（以 r170 測試）。`appendPcm()`、`finishAudio()`、`stop()`、`prepare()`、`dispose()` 與 `AvatarEngine` 相同。`setTuning({ opening, rounding, teeth, speed })` 調整張嘴、嘟嘴、牙齒露出與快慢；`opening` 預設 1.3，其餘 1；超出範圍會收到上下限，不是數字就用預設。v2 的 `lips`、`relax` 收下但沒有作用，因為會改到照片本人的樣子。

畫布只能給 WebGL 用，不能和用 2D 畫的引擎共用同一個 `<canvas>`。畫布像素依頁面上的顯示大小調整，每 0.5 秒檢查一次。每個 CSS 像素最多畫 2 個像素，避免手機的高倍螢幕用掉太多記憶體。

## 嘴型

模型每 40ms 給六個控制值。`channels.mjs` 用 `LIP_FIELD` 的同一張表換成上下唇的位置，再求出最接近的 14 個臉部通道（每個 0～1，並貼近前一步）。每步約 0.1ms，和看完整句才求解的結果相關 0.99 以上。嘴型的係數表、張嘴的門檻與可調整的範圍都直接取自 v2（`LIP_FIELD`、`OPENING_GAIN_FROM`、`tuning.mjs`），v2 改了這裡就跟著改；`channel-table.mjs` 只剩臉部網格本身的係數，換 3D 臉時才要重產。通道以名稱對應，素材少了某個通道或順序不同都可以。

說話中的停頓由模型的「說話中」旗標分辨；停止時嘴型在約 0.25 秒內淡出。

## 素材：`photo_face.vman.gz`

每個人物一個 gzip 檔，schema 為 `openvman.photo.v1`，約 1～1.3 MB。解開後依序是：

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
