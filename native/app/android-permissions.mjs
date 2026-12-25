/** 在 `tauri android init` 產生的 AndroidManifest.xml 補上語音與鏡頭要的權限。 */
import { readFileSync, writeFileSync } from "node:fs";

const [path] = process.argv.slice(2);
const anchor = '<uses-permission android:name="android.permission.INTERNET" />';
const wanted = ["RECORD_AUDIO", "MODIFY_AUDIO_SETTINGS", "CAMERA"];

const manifest = readFileSync(path, "utf8");
if (!manifest.includes(anchor)) throw new Error(`${path} 找不到 INTERNET 權限，範本可能改了`);
const lines = wanted
  .filter((name) => !manifest.includes(`android.permission.${name}"`))
  .map((name) => `\n    <uses-permission android:name="android.permission.${name}" />`);
// 沒有鏡頭或麥克風的裝置也能裝。
const optional = ["camera", "microphone"]
  .filter((name) => !manifest.includes(`android.hardware.${name}"`))
  .map((name) => `\n    <uses-feature android:name="android.hardware.${name}" android:required="false" />`);
writeFileSync(path, manifest.replace(anchor, anchor + lines.join("") + optional.join("")));
