/**
 * 調整 `tauri android init` 產生的專案：node android-project.mjs <gen/android 路徑>
 *
 * 專案每次由範本產生，不進 git；這裡只放我們要改的部分，範本變了找不到位置就停下來。
 */
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const [project] = process.argv.slice(2);
const main = join(project, "app/src/main");

// 語音與鏡頭要的權限；沒有鏡頭或麥克風的裝置也能裝。
const manifestPath = join(main, "AndroidManifest.xml");
const anchor = '<uses-permission android:name="android.permission.INTERNET" />';
const manifest = readFileSync(manifestPath, "utf8");
if (!manifest.includes(anchor)) throw new Error(`${manifestPath} 找不到 INTERNET 權限`);
const added = [
  ...["RECORD_AUDIO", "MODIFY_AUDIO_SETTINGS", "CAMERA"]
    .map((name) => `<uses-permission android:name="android.permission.${name}" />`),
  ...["camera", "microphone"]
    .map((name) => `<uses-feature android:name="android.hardware.${name}" android:required="false" />`),
].filter((line) => !manifest.includes(line));
writeFileSync(manifestPath, manifest.replace(anchor, [anchor, ...added].join("\n    ")));

// Android 15 起 App 一律畫到螢幕最邊緣，時間與電量會疊在網站的標題列上，鍵盤也會蓋住輸入框。
// 把系統列、瀏海與鍵盤佔的地方讓出來；網頁底色是淺的，系統圖示固定用深色。
const activityPath = join(main, "java/com/createintelligens/vman/MainActivity.kt");
const activity = readFileSync(activityPath, "utf8");
if (!activity.includes("class MainActivity : TauriActivity()")) throw new Error(`${activityPath} 的內容跟預期不同`);
writeFileSync(activityPath, `package com.createintelligens.vman

import android.graphics.Color
import android.os.Bundle
import android.view.View
import androidx.activity.SystemBarStyle
import androidx.activity.enableEdgeToEdge
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat

class MainActivity : TauriActivity() {
  override fun onCreate(savedInstanceState: Bundle?) {
    val bars = SystemBarStyle.light(Color.TRANSPARENT, Color.TRANSPARENT)
    enableEdgeToEdge(bars, bars)
    super.onCreate(savedInstanceState)
    val content = findViewById<View>(android.R.id.content)
    content.setBackgroundColor(Color.rgb(0xfa, 0xf9, 0xf7))
    ViewCompat.setOnApplyWindowInsetsListener(content) { view, insets ->
      val taken = insets.getInsets(
        WindowInsetsCompat.Type.systemBars() or
          WindowInsetsCompat.Type.displayCutout() or
          WindowInsetsCompat.Type.ime()
      )
      view.setPadding(taken.left, taken.top, taken.right, taken.bottom)
      WindowInsetsCompat.CONSUMED
    }
  }
}
`);
