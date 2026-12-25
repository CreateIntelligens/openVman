# Vman Windows 桌面版

用 Tauri 2 做的外殼，直接開啟 Vman 網站。網站更新，桌面版就跟著更新，不必重發安裝檔；登入、語音與嘴型都由網站處理，跟瀏覽器裡一樣。需要連網。

## 使用

第一次開啟填網站網址（要 https；本機測試可用 `http://localhost`）。設定存在 `%APPDATA%\com.createintelligens.vman\settings.json`。

| 功能 | 說明 |
|---|---|
| 展示模式 | 全螢幕開啟，網址帶網站原有的 `?kiosk=1` |
| 開機後自動開啟 | 寫在目前使用者的登入啟動項目 |
| 斷線重試 | 網站載不起來或回錯誤頁時，回到連線頁自動重試；已經開好的網頁由網站自己重連 |
| 麥克風、鏡頭 | 不再另外詢問。Windows「設定 → 隱私權」要允許桌面應用程式使用麥克風 |
| Ctrl + Shift + S | 開設定；右下角工具列圖示也可以 |
| F11 | 切換全螢幕 |

視窗只停在設定的網站，其他網站的連結用系統瀏覽器開；展示模式下不開。展示模式的設定頁沒有另外上鎖，接著鍵盤的機台可以按快速鍵叫出來。

自簽憑證的網站要先把憑證裝進 Windows 的信任清單，否則會停在連線頁。

解除安裝預設會留下設定與登入狀態（`%APPDATA%` 與 `%LOCALAPPDATA%` 底下的 `com.createintelligens.vman`），重裝後直接能用。電腦要轉給別人時一併清掉：

```
"%LOCALAPPDATA%\Vman\uninstall.exe" /S /DELETEAPPDATA
```

## 安全

`capabilities/shell.json` 只把指令開給外殼自己的頁面，網站呼叫會被拒絕。網頁能通知外殼的只有兩件事：開設定、切換全螢幕（`src/navigation.rs`）。

## 打包與測試

[GitHub Actions](../../.github/workflows/app.yml) 在 Windows 上打包、靜默安裝、用 `e2e/installed-app.mjs` 操作安裝好的程式，再解除安裝。安裝檔在該次執行的 `vman-windows-installer`。

在 Windows 上自己打包，先裝 Rust 與 Visual Studio Build Tools，再到本目錄執行 `npx @tauri-apps/cli@2.13.1 build`。

安裝檔沒有簽章，Windows 會跳出「已保護您的電腦」，按「其他資訊 → 仍要執行」。發給客戶之前要先買程式碼簽章憑證。

真的麥克風、喇叭與嘴型在 CI 測不到，要在實機上跑 `e2e/real-site.mjs`：用測試帳號對真的網站打字問一題、用錄音問一題，再用真的麥克風聽喇叭有沒有出聲。用法寫在檔案開頭。

### Apple 平台的網站測試

CI 在乾淨的 Mac 安裝 Vman.app 後執行 `node e2e/apple.mjs`，在開機並裝好 App 的 iPhone 模擬器執行 `node e2e/apple.mjs "$phone"`（phone 為 UDID）。使用 Node 24，先設定 RUNNER_TEMP 作為截圖暫存目錄，並關閉 App。已有 settings.json 時會停止，避免覆寫個人設定。

測試先讓 App 離線啟動，再於本機開啟假網站。收到 502 頁的回報才恢復服務，接著由正常頁面回報展示模式、四個外殼指令遭拒、未點擊即可啟動 AudioContext，以及外部導覽遭阻擋。失敗截圖放在 screenshots-apple。此測試不要求麥克風權限，也無法確認喇叭實際發聲。
