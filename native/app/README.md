# Vman App

用 Tauri 2 做的外殼，直接開啟 Vman 網站，支援 Windows、macOS、Android 與 iPhone。網站更新，App 就跟著更新，不必重發安裝檔；登入、語音與嘴型都由網站處理，跟瀏覽器裡一樣。需要連網。

## 安裝

| 平台 | 檔案 | 安裝時會遇到的事 |
|---|---|---|
| Windows | `Vman_*_x64-setup.exe` | 沒有簽章，會跳出「已保護您的電腦」，按「其他資訊 → 仍要執行」 |
| macOS（Intel 與 Apple 晶片） | `Vman_*_universal.dmg` | 沒有經過 Apple 公證，第一次會被擋。到「系統設定 → 隱私權與安全性」按「仍要打開」 |
| Android（arm64） | `*arm64*.apk` | 測試版，要允許安裝不明來源的 App。每次打包的測試簽章不同，換新版要先解除安裝，設定與登入會一併清掉 |
| iPhone | `Vman-iphone-unsigned.ipa` | 沒有簽名，不能直接點開安裝。要接電腦用 Apple ID 簽名，免費帳號七天後過期，步驟見[裝到 iPhone 測試](../../docs/guides/iphone-test-install.md) |

安裝檔在 [GitHub Actions](../../.github/workflows/app.yml) 每次執行的成品裡：`vman-windows-installer`、`vman-macos`、`vman-android`、`vman-iphone-unsigned`。

## 使用

第一次開啟填網站網址（要 https；本機測試可用 `http://localhost`）。

| 功能 | 電腦 | 手機 |
|---|---|---|
| 展示模式：網址帶網站原有的 `?kiosk=1` | 有，並切成全螢幕 | 有 |
| 開機後自動開啟 | 有，只對目前使用者 | 沒有 |
| 改設定 | Ctrl + Shift + S（Mac 是 Command + Shift + S），或工具列的 Vman 圖示 | 關掉 App 重開，在「正在連線」時按「設定」 |
| 切換全螢幕 | F11，或工具列的 Vman 圖示（Mac 的 F11 可能被系統拿去用） | 沒有 |
| 麥克風、鏡頭 | Windows 不另外詢問，但「設定 → 隱私權」要允許桌面應用程式使用；Mac 由系統詢問一次 | 由系統詢問一次 |

網站載不起來或回錯誤頁時，會回到連線頁自動重試；已經開好的網頁由網站自己重連。iPhone 與 Mac 把背景的網頁收掉時，會自動重新載入。

App 只停在設定的網站，其他網站與要開新分頁的連結用系統瀏覽器開；展示模式下不開。展示模式的設定頁沒有另外上鎖，接著鍵盤的機台可以按快速鍵叫出來。

自簽憑證的網站要先把憑證裝進系統的信任清單，否則會停在連線頁。

### 設定存在哪裡

| 平台 | `settings.json` 的位置 |
|---|---|
| Windows | `%APPDATA%\com.createintelligens.vman\` |
| macOS | `~/Library/Application Support/com.createintelligens.vman/` |
| Android、iPhone | App 自己的資料夾，解除安裝時一併清掉 |

Windows 解除安裝預設會留下設定與登入狀態（`%APPDATA%` 與 `%LOCALAPPDATA%` 底下的 `com.createintelligens.vman`），重裝後直接能用。電腦要轉給別人時一併清掉：

```
"%LOCALAPPDATA%\Vman\uninstall.exe" /S /DELETEAPPDATA
```

## 安全

`capabilities/shell.json` 只把指令開給外殼自己的頁面，網站呼叫會被拒絕。網頁能通知外殼的只有三件事：開設定、切換全螢幕、用系統瀏覽器開一個連結（`src/navigation.rs`）。

## 程式結構

各平台共用 `src/lib.rs`；電腦與手機不同的地方在 `src/desktop.rs` 與 `src/mobile.rs`，兩邊提供一樣的函式。Android 與 iPhone 的專案每次打包時由 Tauri 產生，不進 git；對 Android 專案的修改寫在 `android-project.mjs`。

## 打包與測試

GitHub Actions 在 `main` 以外的分支打包並操作打包好的 App：

| 平台 | 自動測試 |
|---|---|
| Windows | 安裝後用 `e2e/installed-app.mjs` 操作，再解除安裝 |
| macOS | 從磁碟映像安裝，檢查簽章與麥克風權限說明，再用 `e2e/apple.mjs` 操作 |
| Android | 在模擬器上用 `e2e/android.mjs` 操作 |
| iPhone | 裝進模擬器，用 `e2e/apple.mjs` 操作；實機用的安裝檔只檢查內容，沒有執行 |

自己打包 Windows 版，先裝 Rust 與 Visual Studio Build Tools，再到本目錄執行 `npx @tauri-apps/cli@2.13.1 build`。其他平台的步驟看 workflow。

真的麥克風、喇叭與嘴型在 CI 測不到。Windows 可以在實機上跑 `e2e/real-site.mjs`：用測試帳號對真的網站打字問一題、用錄音問一題，再用真的麥克風聽喇叭有沒有出聲，用法寫在檔案開頭。Mac 與手機要人工試。

## 發給客戶之前

- 自動更新還沒做。外殼本身要改時，得重新發安裝檔。
- Windows 要買程式碼簽章憑證；macOS 與 iPhone 要 Apple 開發者帳號；Android 要固定的簽章金鑰，上架還要 Google Play 帳號。
