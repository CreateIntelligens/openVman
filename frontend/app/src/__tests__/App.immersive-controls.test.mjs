import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

// VH-456：全螢幕時滑鼠移動要叫出上方工具列，停下來照原本的秒數收起。
const __dirname = dirname(fileURLToPath(import.meta.url));
const view = readFileSync(resolve(__dirname, "../composables/useImmersiveView.ts"), "utf8");
const app = readFileSync(resolve(__dirname, "../App.vue"), "utf8");

test("moving the mouse in immersive mode reveals the toolbar", () => {
  const handler = view.match(/function handlePointerMove\(event: PointerEvent\): void \{([\s\S]*?)\n  \}/)?.[1];
  assert.ok(handler, "missing pointermove handler");
  assert.match(handler, /if \(!immersive\.value \|\| event\.pointerType !== "mouse"\) return;/);
  assert.match(handler, /revealControls\(\);/);
  assert.match(view, /window\.addEventListener\("pointermove", handlePointerMove, \{ passive: true \}\);/);
  assert.match(view, /window\.removeEventListener\("pointermove", handlePointerMove\);/);
});

test("the toolbar still hides after the existing delay and other reveals are unchanged", () => {
  // 每次叫出都重新計時，所以滑鼠停下來後 CONTROLS_VISIBLE_MS 才收；秒數不變。
  assert.match(view, /const CONTROLS_VISIBLE_MS = 4000;/);
  const reveal = view.match(/function revealControls\(\): void \{([\s\S]*?)\n  \}/)?.[1] ?? "";
  assert.match(reveal, /clearHideControlsTimer\(\);/);
  assert.match(reveal, /setTimeout\(\(\) => \{[\s\S]*controlsRevealed\.value = false;[\s\S]*CONTROLS_VISIBLE_MS\)/);
  assert.match(view, /watch\(immersive, \(\) => revealControls\(\)\);/);
  for (const event of ["@pointerdown", "@input", "@focusin"]) {
    assert.match(app, new RegExp(`${event}="revealControls"`));
  }
});
