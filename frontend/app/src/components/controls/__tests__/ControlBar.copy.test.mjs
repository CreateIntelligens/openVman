import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const __dirname = dirname(fileURLToPath(import.meta.url));
const source = readFileSync(resolve(__dirname, "../ControlBar.vue"), "utf8");

test("control bar shows the character's name and status, not an engineering console title", () => {
  // 來賓看到的是角色，不是「控制台」（2026-10-06 UX 審查）。
  assert.doesNotMatch(source, /控制台/);
  assert.match(source, /\{\{ title \|\| "openVman" \}\}/);
  assert.match(source, /label: "聆聽中"/);
  assert.match(source, /label: "思考中"/);
  assert.doesNotMatch(source, /Reception Console/);
  assert.doesNotMatch(source, /control-bar__eyebrow/);
});

test("immersive camera mode exposes a camera size slider", () => {
  assert.match(source, /cameraPreviewScale\?:\s*number/);
  assert.match(source, /cameraPreviewScaleChange:\s*\[scale:\s*number\]/);
  assert.match(source, /v-if="cameraActive && immersive"/);
  assert.match(source, /type="range"/);
  assert.match(source, /min="0\.85"/);
  assert.match(source, /max="1\.35"/);
});

test("camera button disappears when the vision service is unavailable", () => {
  // 先前是 disabled + tooltip 說明。但一個永遠按不下去的按鈕只是雜訊，
  // 使用者也無從得知「未啟用」是暫時的還是永久的。改成整個不顯示。
  assert.match(source, /v-if="cameraAvailable"/);
  assert.match(source, /cameraAvailable\?:\s*boolean/);
  assert.doesNotMatch(source, /cameraDisabled/);
  assert.match(source, /:title="cameraTitle"/);
  assert.match(source, /:aria-label="cameraTitle"/);
});

test("settings button can stay enabled while renderer actions are disabled", () => {
  assert.match(source, /settingsDisabled\?:\s*boolean/);
  assert.match(source, /class="control-btn settings-btn"[\s\S]*?:disabled="settingsDisabled"/);
  assert.match(source, /:disabled="disabled"/);
});

test("visitor mode hides settings and unlocks only on a long press of the title", () => {
  assert.match(source, /v-if="settingsVisible !== false"/);
  // 長按才解鎖：來賓隨手點幾下不會誤觸（2026-10-06 改掉連點三下）。
  assert.match(source, /@pointerdown="startHold"/);
  assert.match(source, /@pointerup="cancelHold"/);
  assert.match(source, /emit\("unlockRequest"\)/);
  assert.doesNotMatch(source, /titleTap/);
});

test("phones fold every button into one labelled menu that closes itself", () => {
  // 展示模式、設定各佔一整排時，手機上半部都是按鈕（2026-12-24 使用者回報）。
  const button = source.match(/<button\s+ref="menuButtonRef"[\s\S]*?>/)?.[0] ?? "";
  assert.match(button, /aria-label="更多功能"/);
  assert.match(button, /aria-controls="control-menu"/);
  assert.match(button, /:aria-expanded="menuOpen"/);
  const menu = source.slice(source.indexOf('id="control-menu"'), source.indexOf("</template>"));
  for (const label of ["開鏡頭", "系統設定", "全螢幕", "展示模式", "登出"]) {
    assert.ok(menu.includes(label), `${label} is in the menu`);
  }
  assert.match(source, /@keydown\.esc="closeMenu\(true\)"/);
  // 選完一項也要把焦點還給三點鈕，不然鍵盤使用者會掉到頁面開頭。
  assert.match(source, /closest\("button"\)\) closeMenu\(true\)/);
  assert.match(source, /document\.removeEventListener\("pointerdown", handleOutsidePointer\)/);
});
