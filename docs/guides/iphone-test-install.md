# 把 Vman App 裝到 iPhone 測試

用免費的 Apple ID 就能裝，不必上架，也不必有 Mac。GitHub 產生沒有簽名的安裝檔，再由 [xtool](https://github.com/xtool-org/xtool) 用測試者的 Apple ID 簽名並透過 USB 安裝。

這個流程還沒有在真的 iPhone 上跑過。 安裝檔已在 GitHub 上產生並檢查；簽名與安裝是照 xtool 1.26.0 的原始碼與說明寫的。

## 要準備的

- 一台 USB 接得到 iPhone 的 Linux 實體主機（虛擬機要另外設定 USB 轉接）。Windows 也可以用 WSL，但要先設定 USB 轉接，步驟看 xtool 的說明。
- 主機要有 `usbmuxd`：`sudo apt-get install usbmuxd`。
- 傳輸線、iPhone 的解鎖密碼。
- 一個 Apple ID，以及能收到它雙重驗證碼的裝置。xtool 用的是 Apple 沒有公開的登入方式，也會透過第三方服務產生裝置識別碼（作者說明帳號密碼只送給 Apple），建議用備用帳號。不要用平常拿來開發 iOS App 的帳號：xtool 可能會要求撤銷它現有的開發憑證。
- 不需要下載 Xcode，那是用 xtool 編譯程式才要的。

## 事前（測試前一天做完）

1. 到 GitHub Actions 的 `Vman app`，下載最近一次成功執行的 `vman-iphone-unsigned`，解壓縮得到 `Vman-iphone-unsigned.ipa`。
2. 在主機上下載 xtool：

   ```bash
   curl -fL "https://github.com/xtool-org/xtool/releases/download/1.26.0/xtool-$(uname -m).AppImage" -o xtool
   chmod +x xtool && ./xtool --version
   ```

   出現 FUSE 的錯誤時，在指令前面加 `APPIMAGE_EXTRACT_AND_RUN=1`。

## 當天（約 15 分鐘）

1. **登入**（Apple ID 的主人自己輸入）：`./xtool auth login --mode password`，依序輸入 Apple ID、密碼、驗證碼。
2. **接上 iPhone**：解鎖，出現「信任這部電腦」時按信任。`./xtool devices` 要列得出這支手機。
3. **安裝**：`./xtool install Vman-iphone-unsigned.ipa`。問到要不要撤銷憑證時先停下來，確認這個帳號沒有別人在用。
4. **打開開發者模式**（iOS 16 以上）：設定 → 隱私權與安全性 → 開發者模式，打開後手機會重新開機。
5. **信任開發者**：設定 → 一般 → VPN 與裝置管理 → 點 Apple ID → 信任。
6. 打開 Vman，填網站網址。

測完在主機上執行 `./xtool auth logout`，登入資料才不會留在共用的主機上。

App 七天後會打不開，要用同樣的方式重裝。

## 要測的

| 項目 | 怎樣算過 |
|---|---|
| 開啟 | 填網址後進得了網站，登入成功 |
| 人物影片 | 不用點畫面就會動，沒有停在載入中 |
| 麥克風 | 第一次會詢問，允許後用說的問一題，文字辨識正確 |
| 喇叭 | 聽得到回答；側邊靜音開關打開與關閉各試一次 |
| 嘴型 | 跟聲音對得上，不卡頓 |
| 鍵盤 | 打字時輸入框沒有被蓋住 |
| 連結 | 按「開啟相關連結」會跳到 Safari，切回來還在原本的畫面 |
| 背景 | 切到別的 App 五分鐘再回來，不是白畫面，還能繼續問 |
| 斷線 | 開飛航模式再關掉，會自動恢復 |
| 重開 | 關掉 App 重開，不必重填網址與重新登入 |
| 發熱 | 連續對話十分鐘，不會明顯變慢或燙手 |

沒過的項目請記下 iPhone 型號、iOS 版本，並錄下螢幕。同一題再用 Safari 開網站試一次，就能分辨是 App 還是網站的問題。

## 裝不起來時

| 狀況 | 先試 |
|---|---|
| `xtool devices` 沒有列出手機 | 解鎖手機、換一條線，確認 `systemctl status usbmuxd` 正常 |
| 登入失敗 | 先用瀏覽器登入 Apple 的開發者網站，同意條款後再試 |
| 說 App 數量超過上限 | 免費帳號有數量限制，刪掉手機上用同一個帳號裝的其他測試 App |
| 簽名或安裝失敗 | 記下完整訊息。備案是借一台 Mac，用 Xcode 直接安裝，或申請付費的開發者帳號改走 TestFlight |
