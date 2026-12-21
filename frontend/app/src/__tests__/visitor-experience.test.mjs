import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import ts from "typescript";

const __dirname = dirname(fileURLToPath(import.meta.url));
const read = (path) => readFileSync(resolve(__dirname, path), "utf8");
async function load(path, replacements = []) {
  let source = read(path);
  for (const [from, to] of replacements) source = source.replace(from, to);
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } });
  return import(`data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`);
}

// vue 在 data: URL 裡解析不到，換成最小的 ref／computed 就能測純邏輯。
const fakeVue = `const ref = (value) => ({ value });
const computed = (get) => ({ get value() { return get(); } });`;
const { readKioskFlag, urlWithoutKiosk, urlWithKiosk } = await load("../composables/useVisitorMode.ts", [
  [/import \{ computed, ref \} from "vue";/, fakeVue],
  [/import \{ useAuth \} from "\.\/useAuth";/, "const useAuth = () => ({ account: { value: null } });"],
]);
const { suggestedQuestions } = await load("../components/controls/quickQaText.ts");
const app = read("../App.vue");

test("the URL decides kiosk mode when it carries the parameter, otherwise the device flag does", () => {
  assert.equal(readKioskFlag("?kiosk=1", null), true);
  assert.equal(readKioskFlag("?project=a&kiosk=true", null), true);
  assert.equal(readKioskFlag("?kiosk=0", "1"), false);
  assert.equal(readKioskFlag("", "1"), true);
  assert.equal(readKioskFlag("", null), false);
});

test("the start screen only appears in visitor mode and starts listening after the tap", () => {
  assert.match(app, /const started = ref\(!visitor\.kiosk\.value\)/);
  assert.match(app, /<StartOverlay\s+v-if="!started"/);
  assert.match(app, /await handleStart\(\)/);
  assert.match(app, /handleAsrToggle\(\)/);
  assert.match(app, /:settings-visible="visitor\.settingsVisible\.value"/);
  // 來賓不能按到登出：帳號和登出跟設定鈕在同一個條件下。
  assert.match(
    read("../components/controls/ControlBar.vue"),
    /v-if="settingsVisible !== false"\s+class="control-btn control-btn--logout"/,
  );
});

const tree = [
  { node_id: "en", label: "English", order: 0, children: [
    { node_id: "en-hours", label: "Hours", qa_entries: [{ question: "When do you open?" }] },
  ] },
  { node_id: "zh", label: "中文", order: 1, children: [
    { node_id: "t1", label: "營業", order: 1, qa_entries: [
      { question: "隱藏題", hidden: true },
      { question: "幾點開門？", source_path: "knowledge/qa/a.md" },
    ] },
    { node_id: "t0", label: "產品", order: 0, qa_entries: [{ question: "有哪些型號？" }] },
    { node_id: "t2", label: "停用", hidden: true, qa_entries: [{ question: "不該出現" }] },
  ] },
];

test("suggestions take one visible question per topic from the Chinese category", () => {
  assert.deepEqual(suggestedQuestions(tree), [
    { label: "有哪些型號？", message: "產品 有哪些型號？", sourcePath: undefined },
    { label: "幾點開門？", message: "營業 幾點開門？", sourcePath: "knowledge/qa/a.md" },
  ]);
  assert.equal(suggestedQuestions(tree, 1).length, 1);
  // 只有一個主題時從同一類往下拿，不會只有一題（鶴記 94 題都在同一類）。
  const single = [{ node_id: "zh", label: "中文", children: [
    { node_id: "faq", label: "型錄", qa_entries: ["一", "二", "三", "四", "五"].map((q) => ({ question: q })) },
  ] }];
  assert.deepEqual(suggestedQuestions(single).map((item) => item.label), ["一", "二", "三", "四"]);
  assert.deepEqual(suggestedQuestions(undefined), []);
});

test("the chat panel shows suggestions before the first question and a live mic meter", () => {
  const panel = read("../components/chat/ChatPanel.vue");
  assert.match(panel, /v-if="!compact && messages\.length === 0 && suggestions\.length"/);
  assert.match(panel, /emit\('suggest', item\.message, item\.sourcePath, item\.label\)/);
  assert.match(panel, /<MicLevel v-if="asrListening && !asrPaused"/);
  assert.match(app, /@suggest="handleSuggestion"/);
  assert.match(app, /useMicLevel\(computed\(\(\) => activeAsr\.value\.isListening\.value\)\)/);
});

test("an idle kiosk resets for the next visitor, but never mid-answer", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const listeners = {};
  globalThis.window = {
    addEventListener: (name, fn) => { listeners[name] = fn; },
    removeEventListener: () => {},
  };
  const { useIdleReset } = await load("../composables/useIdleReset.ts", [
    [/import \{ onUnmounted, watch \} from "vue";/,
      "const onUnmounted = () => {}; const watch = (_s, cb, o) => { globalThis.__rerun = cb; if (o?.immediate) cb(); };"],
  ]);
  const state = { enabled: true, busy: false, resets: 0 };
  useIdleReset({
    enabled: () => state.enabled,
    busy: () => state.busy,
    activity: () => 0,
    timeoutMs: 1000,
    onIdle: () => { state.resets += 1; },
  });

  t.mock.timers.tick(900);
  listeners.pointerdown();          // 來賓點了畫面：重新計時
  t.mock.timers.tick(900);
  assert.equal(state.resets, 0);

  state.busy = true;                // 虛擬人在回答：不算閒置
  globalThis.__rerun();
  t.mock.timers.tick(5000);
  assert.equal(state.resets, 0);

  state.busy = false;
  globalThis.__rerun();
  t.mock.timers.tick(1000);
  assert.equal(state.resets, 1);
  delete globalThis.window;
});

test("the idle reset clears the conversation and returns to the start screen", () => {
  const conversation = read("../composables/useAvatarConversation.ts");
  assert.match(conversation, /function resetForNextVisitor\(\): void \{[\s\S]*chat\.disconnect\(\);[\s\S]*chat\.messages\.value = \[\];/);
  assert.match(app, /enabled: \(\) => visitor\.kiosk\.value && started\.value/);
  assert.match(app, /busy: \(\) => avatarResponding\.value/);
  assert.match(app, /resetForNextVisitor\(\);\s*started\.value = false;/);
});

test("typing on a phone shrinks the regular stage while immersive retains its viewport", () => {
  const panel = read("../components/chat/ChatPanel.vue");
  assert.match(panel, /@focus="handleComposerFocus"/);
  assert.match(panel, /@blur="emit\('composing', false\)"/);
  assert.match(app, /@composing="composing = \$event"/);
  const shell = read("../styles/app-shell.css");
  const mobile = shell.slice(shell.indexOf("@media (max-width: 48rem) {"));
  assert.match(mobile, /\.app-shell\.composing:not\(\.immersive\) \.stage-card \{\s*height: clamp\(6rem, 20svh, 9rem\);/);
  assert.match(read("../../index.html"), /interactive-widget=resizes-content/);
});

test("kiosk mode comes from the account flag, the device setting, or the URL", () => {
  const mode = read("../composables/useVisitorMode.ts");
  assert.match(mode, /const kiosk = computed\(\(\) => accountKiosk\.value \|\| deviceKiosk\.value\)/);
  assert.match(mode, /window\.history\.replaceState\(window\.history\.state, "", urlWithKiosk\(window\.location\.href\)\)/);
  assert.match(read("../api/auth.ts"), /kiosk\?: boolean/);
});

test("the control bar switches this device into kiosk mode; settings no longer do", () => {
  const modal = read("../components/controls/SettingsModal.vue");
  assert.doesNotMatch(modal, /切換成展示機台/);
  assert.doesNotMatch(modal, /enterKiosk/);
  assert.match(modal, /這個帳號固定是展示機台/);
  const bar = read("../components/controls/ControlBar.vue");
  assert.match(bar, /v-if="kioskSwitchable"/);
  assert.match(bar, />展示模式</);
  assert.match(app, /:kiosk-switchable="visitor\.kioskSource\.value === 'off' && !visitor\.loadtest\.value"/);
  assert.match(app, /<ControlBar[\s\S]*?@enter-kiosk="handleEnterKiosk"/);
  assert.match(app, /visitor\.enterDeviceKiosk\(\);\s*started\.value = false;/);
  assert.match(app, /@unlock-request="!visitor\.loadtest\.value && \(showUnlock = true\)"/);
  assert.match(app, /<UnlockDialog\s+v-if="!visitor\.loadtest\.value"/);
  assert.match(app, /@unlocked="visitor\.unlock"/);
  const dialog = read("../components/controls/UnlockDialog.vue");
  assert.match(dialog, /await verifyPassword\(password\.value\)/);
  // 密碼錯不能回 401：apiFetch 會把 401 當登入過期，機台就被登出了。
  assert.match(read("../api/auth.ts"), /\/api\/v1\/auth\/verify-password/);
});


async function visitorMode({ account = null, stored = "1", search = "" } = {}) {
  const href = `https://example.test/openvman/${search}`;
  const replaced = [];
  const storage = new Map(stored ? [["openvman.kiosk", stored]] : []);
  globalThis.localStorage = {
    getItem: (key) => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: (key) => storage.delete(key),
  };
  globalThis.window = {
    location: { search, href },
    history: { state: null, replaceState: (_state, _title, url) => replaced.push(url) },
  };
  const { useVisitorMode } = await load("../composables/useVisitorMode.ts", [
    [/import \{ computed, ref \} from "vue";/, `${fakeVue}\n// ${Math.random()}`],
    [/import \{ useAuth \} from "\.\/useAuth";/, `const useAuth = () => ({ account: { value: ${JSON.stringify(account)} } });`],
  ]);
  return { visitor: useVisitorMode(), storage, replaced };
}

test("?kiosk=1 turns kiosk on only while it is in the URL, and is not remembered", async () => {
  const { visitor, storage } = await visitorMode({ stored: null, search: "?kiosk=1" });
  assert.equal(visitor.kiosk.value, true);
  assert.equal(storage.has("openvman.kiosk"), false);

  const later = await visitorMode({ stored: null, search: "" });
  assert.equal(later.visitor.kiosk.value, false);
});

test("a flag remembered before this change still keeps a device in kiosk mode", async () => {
  const { visitor, storage } = await visitorMode({ stored: "1", search: "" });
  assert.equal(visitor.kiosk.value, true);
  assert.equal(storage.get("openvman.kiosk"), "1");
});

test("?kiosk=0 clears a remembered flag", async () => {
  const { visitor, storage } = await visitorMode({ stored: "1", search: "?kiosk=0" });
  assert.equal(visitor.kiosk.value, false);
  assert.equal(storage.has("openvman.kiosk"), false);
});

test("the control bar button puts ?kiosk=1 in the URL instead of remembering it", async () => {
  const { visitor, storage, replaced } = await visitorMode({ stored: null, search: "?project=a" });
  assert.equal(visitor.kioskSource.value, "off");
  visitor.enterDeviceKiosk();
  assert.equal(visitor.kiosk.value, true);
  assert.deepEqual(replaced, ["https://example.test/openvman/?project=a&kiosk=1"]);
  assert.equal(storage.has("openvman.kiosk"), false);
});

test("urlWithKiosk sets the parameter once", () => {
  assert.equal(urlWithKiosk("https://example.test/openvman/"), "https://example.test/openvman/?kiosk=1");
  assert.equal(urlWithKiosk("https://example.test/openvman/?kiosk=0"), "https://example.test/openvman/?kiosk=1");
});

test("unlocking a URL kiosk drops ?kiosk=1 so the URL matches the screen", async () => {
  const { visitor, replaced } = await visitorMode({ stored: null, search: "?project=a&kiosk=1" });
  visitor.unlock();
  assert.equal(visitor.kiosk.value, false);
  assert.deepEqual(replaced, ["https://example.test/openvman/?project=a"]);
});

test("urlWithoutKiosk leaves URLs without the parameter alone", () => {
  assert.equal(urlWithoutKiosk("https://example.test/openvman/"), null);
  assert.equal(urlWithoutKiosk("https://example.test/openvman/?kiosk=1"), "https://example.test/openvman/");
});

test("a locked kiosk shows a lock beside the title on both screens", () => {
  assert.match(app, /:locked="visitor\.kiosk\.value && !visitor\.settingsVisible\.value && !visitor\.loadtest\.value"/);
  assert.match(read("../components/controls/ControlBar.vue"), /v-if="locked"[\s\S]*?按住標題 3 秒解鎖/);
  assert.match(read("../components/StartOverlay.vue"), /start-overlay__lock[\s\S]*?按住標題 3 秒解鎖/);
});

test("the start screen tells staff how to leave kiosk mode", () => {
  const overlay = read("../components/StartOverlay.vue");
  assert.match(overlay, /<span v-if="unlockHint" class="start-overlay__unlock-hint">\{\{ unlockHint \}\}<\/span>/);
  assert.match(app, /<StartOverlay[^>]*:unlock-hint="startUnlockHint"/);
  assert.match(app, /if \(visitor\.loadtest\.value\) return "";/);
  assert.match(app, /按住鎖頭旁的文字 3 秒、輸入密碼，就可以切回一般模式/);
  assert.match(app, /kioskSource\.value === "account"[\s\S]*?就可以叫出設定/);
});

test("unlocking a device kiosk ends kiosk mode for good", async () => {
  const { visitor, storage } = await visitorMode();
  assert.equal(visitor.kiosk.value, true);
  assert.equal(visitor.settingsVisible.value, false);

  visitor.unlock();

  assert.equal(visitor.kiosk.value, false);
  assert.equal(visitor.settingsVisible.value, true);
  assert.equal(visitor.kioskSource.value, "off");
  assert.equal(storage.has("openvman.kiosk"), false);
});

test("unlocking an account kiosk only reveals the controls until reload", async () => {
  const { visitor } = await visitorMode({ account: { kiosk: true }, stored: null });

  visitor.unlock();

  assert.equal(visitor.kiosk.value, true);
  assert.equal(visitor.settingsVisible.value, true);
  assert.equal(visitor.kioskSource.value, "account");
});

test("load test hides settings and blocks unlock without changing kiosk mode", async () => {
  const ordinaryDevice = await visitorMode({ account: { loadtest: true }, stored: null });
  assert.equal(ordinaryDevice.visitor.loadtest.value, true);
  assert.equal(ordinaryDevice.visitor.kiosk.value, false);
  assert.equal(ordinaryDevice.visitor.settingsVisible.value, false);
  ordinaryDevice.visitor.unlock();
  assert.equal(ordinaryDevice.visitor.settingsVisible.value, false);

  const kioskDevice = await visitorMode({ account: { loadtest: true } });
  assert.equal(kioskDevice.visitor.kiosk.value, true);
  assert.equal(kioskDevice.visitor.settingsVisible.value, false);
  kioskDevice.visitor.unlock();
  assert.equal(kioskDevice.visitor.kiosk.value, true);
  assert.equal(kioskDevice.visitor.settingsVisible.value, false);
  assert.equal(kioskDevice.storage.get("openvman.kiosk"), "1");
});

test("the unlock dialog says what unlocking will do", () => {
  const dialog = read("../components/controls/UnlockDialog.vue");
  assert.match(dialog, /結束展示機台模式/);
  assert.match(dialog, /暫時顯示設定與登出/);
  assert.match(app, /:ends-kiosk="visitor\.kioskSource\.value !== 'account'"/);
});

test("switching to kiosk explains the way back and asks twice", () => {
  const bar = read("../components/controls/ControlBar.vue");
  // 切換後設定鈕會不見，說明要在按下去之前就看得到。
  assert.match(bar, /按住畫面上的標題 3 秒/);
  // 第一次按只叫出確認，第二次才真的切換。
  assert.match(bar, /@click="confirmingKiosk = !confirmingKiosk"/);
  assert.match(bar, /function confirmEnterKiosk\(\): void \{\s*confirmingKiosk\.value = false\s*emit\("enterKiosk"\)/);
  assert.doesNotMatch(bar, /@click="emit\("enterKiosk"\)"/);
});

test("a hold fires once after the full time, and a short tap or early release never does", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { createHold } = await load("../composables/holdToUnlock.ts", [
    [/import \{ UNLOCK_HOLD_MS \} from "\.\/useVisitorMode";/, "const UNLOCK_HOLD_MS = 3000;"],
  ]);
  let holds = 0;
  const hold = createHold(() => { holds += 1; });

  hold.start();
  t.mock.timers.tick(2999);
  hold.cancel();
  t.mock.timers.tick(5000);
  assert.equal(holds, 0);
  assert.equal(hold.consumeFired(), false);

  hold.start();
  t.mock.timers.tick(3000);
  assert.equal(holds, 1);
  // 放開時的 click 只吞一次，下一次點擊照常。
  assert.equal(hold.consumeFired(), true);
  assert.equal(hold.consumeFired(), false);
});

test("staff can unlock from the kiosk start screen, which covers the control bar title", () => {
  const overlay = read("../components/StartOverlay.vue");
  // 開始畫面是全螢幕按鈕，壓在控制列上面；標題要能在這裡直接長按。
  assert.match(overlay, /class="start-overlay__title"\s+@pointerdown="hold\.start"/);
  assert.match(overlay, /const hold = createHold\(\(\) => emit\("unlockRequest"\)\)/);
  // 長按放開後的 click 不能變成「開始對話」。
  assert.match(overlay, /function handleClick\(\): void \{\s*\/\/[^\n]*\n\s*if \(hold\.consumeFired\(\)\) return\s*emit\("start"\)/);
  assert.match(overlay, /@click="handleClick"/);
  assert.match(app, /<StartOverlay[^>]*@unlock-request="!visitor\.loadtest\.value && \(showUnlock = true\)"/);
  // 兩者同一層：解鎖視窗要排在開始畫面後面，才會蓋在上面。
  assert.ok(app.indexOf("<UnlockDialog") > app.indexOf("<StartOverlay"));
  for (const source of [overlay, read("../components/controls/ControlBar.vue")]) {
    assert.match(source, /-webkit-touch-callout: none;/);
  }
});

test("entering kiosk from ?kiosk=0 survives a reload when the URL cannot be rewritten in place", async () => {
  // ?kiosk=0 重新整理時會清掉備援紀錄，只記 localStorage 不夠，要整頁換到 kiosk=1。
  const { visitor } = await visitorMode({ stored: null, search: "?kiosk=0" });
  const navigated = [];
  globalThis.window.history.replaceState = () => { throw new Error("blocked"); };
  globalThis.window.location.replace = (url) => navigated.push(url);
  visitor.enterDeviceKiosk();
  assert.deepEqual(navigated, ["https://example.test/openvman/?kiosk=1"]);
});
