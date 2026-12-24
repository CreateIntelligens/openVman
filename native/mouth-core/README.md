# mouth-core

實驗版 Rust 嘴型核心。每路聲音建立一個 `MouthStream`，送入 16 kHz 單聲道 i16 PCM，每句開始前呼叫 `reset`。首步需要 560 個取樣，之後每 640 個取樣（40 ms）輸出 6 個控制值。C 介面見 [mouth_core.h](include/mouth_core.h)。每次預留 `samples / 640 + 1` 步，空間不足仍回傳完整步數，超出的結果會丟棄。`append` 不配置記憶體，可以在聲音執行緒呼叫。

## 建置

在本目錄用已安裝對應 target 的 Rust 執行 `cargo rustc --release --target <target> --crate-type <類型>`。產物位於 Cargo 目標目錄的 `<target>/release/`。

| 用途 | target | 類型 | 已編譯產物 |
|---|---|---|---|
| iOS ARM64 | aarch64-apple-ios | staticlib | libmouth_core.a |
| Android ARM64（供 JNI 連結） | aarch64-linux-android | staticlib | libmouth_core.a |

網頁的[實驗嘴型引擎](../../frontend/shared/avatar-engine/README.md) 已使用這份 Rust 核心。Worker 直接將 PCM 交給 `mouth-model.wasm` 的 `append(n)`，由模組完成聲音特徵與嘴型推論。網頁版需要 WebAssembly SIMD，外層包裝提供輸入輸出緩衝區與加密權重。包裝程式未公開，單獨編譯這個目錄無法產生可直接替換的網頁模組。

手機的函式庫只驗證過交叉編譯，沒有在實機或模擬器執行。Android 還要用 NDK 連結成 `.so` 並加上 JNI；上架 Google Play 需要 16 KB 分頁的連結設定。

## 權重

此儲存庫公開，訓練權重未公開，由呼叫端另行提供。依序傳入 **326,023 個有限 f32**。矩陣按輸出列排列，全連接層先放矩陣再放偏差。

1. 平均值 160、標準差 160、靜音門檻 1。
2. 全連接層 160 → 128。
3. 三個殘差區塊，時間間隔依序為 1、2、4。每塊依序是卷積權重 128 × 128 × 3（輸出、輸入、由舊到新的時間點）、偏差 128、全連接層 128 → 128。
4. GRU 輸入矩陣、狀態矩陣（各 384 × 128）、輸入偏差、狀態偏差（各 384）。每組依 reset、update、new 排列。
5. 全連接層 128 → 64、64 → 6。

## 測試

執行 `cargo test --release`，以合成音訊、假權重和獨立的 f64 計算驗證。執行 `cargo clippy --all-targets -- -D warnings` 檢查程式碼。

需要更新 JS 特徵基準時執行 `node tests/fixtures/make-fbank.mjs`。產生的 `fbank.bin` 採 little-endian，依序為 u32 取樣數、u32 影格數、i16 取樣、每幀 80 個 f32 特徵。
