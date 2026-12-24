import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const __dirname = dirname(fileURLToPath(import.meta.url));
const panel = readFileSync(resolve(__dirname, "../ChatPanel.vue"), "utf8");
const source = panel;
const messageList = readFileSync(resolve(__dirname, "../ChatMessageList.vue"), "utf8");

function cssBlock(selector, source = panel) {
  const start = source.indexOf(`${selector} {`);
  assert.notEqual(start, -1, `missing CSS block for ${selector}`);
  const bodyStart = source.indexOf("{", start);
  const bodyEnd = source.indexOf("\n}", bodyStart);
  assert.notEqual(bodyEnd, -1, `missing CSS block end for ${selector}`);
  return source.slice(bodyStart + 1, bodyEnd);
}

function cssBlockAfter(marker, selector, source = panel) {
  const markerStart = source.indexOf(marker);
  assert.notEqual(markerStart, -1, `missing marker ${marker}`);
  const start = source.indexOf(`${selector} {`, markerStart);
  assert.notEqual(start, -1, `missing CSS block for ${selector}`);
  const bodyStart = source.indexOf("{", start);
  const bodyEnd = source.indexOf("\n  }", bodyStart);
  assert.notEqual(bodyEnd, -1, `missing CSS block end for ${selector}`);
  return source.slice(bodyStart + 1, bodyEnd);
}

test("chat panel fills the console column while messages scroll internally", () => {
  assert.match(cssBlock(".chat-panel"), /flex:\s*1;/);
  assert.match(cssBlock(".chat-messages", messageList), /overflow-y:\s*auto;/);
});

test("chat chrome does not shrink when messages grow", () => {
  assert.match(
    source,
    /\.chat-input-bar\s*{[\s\S]*flex-shrink:\s*0;/,
  );
});

test("stacked RWD chat caps the message viewport instead of growing the page", () => {
  const mobileMarker = "@media (max-width: 48rem) {";

  assert.match(cssBlockAfter(mobileMarker, ".chat-panel"), /flex:\s*none;/);
  assert.match(cssBlockAfter(mobileMarker, ".chat-panel"), /height:\s*auto;/);
  assert.match(cssBlockAfter(mobileMarker, ".chat-messages", messageList), /flex:\s*none;/);
  assert.match(cssBlockAfter(mobileMarker, ".chat-messages", messageList), /max-height:\s*40svh;/);
  assert.match(
    cssBlockAfter(mobileMarker, ".chat-messages:has(.chat-messages__content:empty)", messageList),
    /padding-block:\s*0;/,
  );
});

test("assistant media is responsive and served from the active project", () => {
  assert.match(messageList, /msg\.imageId/);
  assert.match(messageList, /project_id: message\.projectId \|\| "default"/);
  assert.match(messageList, /開啟相關連結/);
  assert.match(cssBlock(".chat-msg__media img", messageList), /max-width:\s*100%;/);
  assert.match(cssBlock(".chat-msg__media img", messageList), /object-fit:\s*contain;/);
});

test("send button styles do not leak into the microphone child component", () => {
  assert.match(source, /class="chat-send-btn"/);
  assert.match(source, /\.chat-send-btn\s*\{/);
  assert.doesNotMatch(source, /\.chat-input-bar button\s*\{/);
});

test("the composer says whether the microphone is live, and how to send", () => {
  // 使用者回報過「點了看不到反饋，不知道有沒有收音」。提示寫在輸入框裡，
  // 那是按下麥克風後眼睛會看的地方。
  assert.match(source, /:placeholder="composerPlaceholder"/);
  assert.match(source, /說完再按麥克風/);
  assert.match(source, /請直接說話/);
  assert.match(source, /辨識中，請稍候…/);
  // 操作方式不同，提示要跟著走：push-to-talk 要提醒再按一次才會送。
  assert.match(source, /props\.asrInputMode === "push-to-talk"/);
  // VAD 偵測到講話時換一句，讓使用者知道聲音真的有進來。
  assert.match(source, /props\.asrSpeaking \? "聽到了，說完會自動送出"/);
});

test("the listening status reaches assistive tech", () => {
  assert.match(source, /class="composer-status" role="status" aria-live="polite"/);
  // display: none 會連螢幕閱讀器一起擋掉，狀態區不能用它。
  const rule = source.slice(source.indexOf(".composer-status {"));
  assert.doesNotMatch(rule.slice(0, rule.indexOf("}")), /display:\s*none/);
});

test("the composer does not claim to be listening while the VAD is still starting", () => {
  // 使用者回報「剛點下去好像都沒收音，要等一秒」——那一秒在載模型、要麥克風，
  // 說的話真的收不到。提示要照實講，而且要排在「收音中」之前。
  const fn = source.slice(source.indexOf("const asrStatusText"), source.indexOf("const composerPlaceholder"));
  assert.match(fn, /props\.asrStarting\) return "麥克風啟動中…"/);
  assert.ok(fn.indexOf("asrStarting") < fn.indexOf("if (!props.asrListening)"));
});

test("quick questions sit left of the input and toggle from there (VH-455)", () => {
  const bar = source.slice(source.indexOf('class="chat-input-bar"'), source.indexOf("</template>"));
  const button = bar.indexOf('class="quick-qa-btn"');
  assert.ok(button !== -1, "the quick questions button belongs in the input bar");
  assert.ok(button < bar.indexOf('class="composer-shell"'), "it comes before the input");
  assert.match(bar, /:aria-expanded="quickQaOpen"/);
  assert.match(bar, /@click="emit\('quick-qa-toggle'\)"/);
  assert.match(source, /<slot name="quick-qa" \/>/);
});

test("the open quick questions take the message list's place on tablets and up", () => {
  // 必須是手機條件的反面，小數視窗寬度（瀏覽器縮放）才不會兩邊都不算。
  assert.doesNotMatch(source, /48\.0625rem|36\.0625rem/);
  const block = source.slice(source.indexOf("@media (width > 48rem) and (height > 36rem)"));
  assert.ok(block.length > 0 && source.includes("@media (width > 48rem) and (height > 36rem)"));
  assert.match(block, /\.chat-panel--qa-open \.chat-messages,\s*\.chat-panel--qa-open \.suggestion-row\s*\{\s*display:\s*none;/);
  assert.match(source, /'chat-panel--qa-open': quickQaOpen && !compact/);
});

test("phones and the immersive card show only the quick questions icon", () => {
  assert.match(cssBlockAfter("/* 手機的輸入列放不下文字", ".quick-qa-btn__label"), /display:\s*none;/);
  assert.match(cssBlock(".chat-panel--compact .quick-qa-btn__label"), /display:\s*none;/);
});

test("assistant media shows the QA image and source link independently", () => {
  assert.match(messageList, /v-if="msg\.imageId && !failedImages\[mediaKey\(i, msg\)\]"\s+:src="qaImageUrl\(msg\)"/);
  assert.match(messageList, /v-if="safeHttpUrl\(msg\.url\)"/);
});

test("the single phone button is mic, send or stop depending on the state", () => {
  const body = source.match(/const phoneAction = computed\((\(\) => \{[\s\S]*?\n\})\)/)?.[1];
  assert.ok(body, "phoneAction is defined");
  const action = (draft, props) => new Function("inputText", "props", `return (${body})()`)({ value: draft }, props);
  const idle = { responding: false, asrSupported: true };
  assert.equal(action("", idle), "mic");
  assert.equal(action("  ", idle), "mic");
  assert.equal(action("你好", idle), "send");
  assert.equal(action("", { ...idle, responding: true }), "stop");
  assert.equal(action("你好", { ...idle, responding: true }), "send");
  assert.equal(action("", { ...idle, asrSupported: false }), "send");
  // 收音中打了字，還是要有鈕可以結束收音（PR #161 審查）。
  const recording = { ...idle, asrListening: true, asrInputMode: "push-to-talk" };
  assert.equal(action("你好", recording), "mic");
  assert.equal(action("你好", { ...recording, asrInputMode: "continuous" }), "send");
  assert.match(source, /class="chat-input-bar" :data-action="phoneAction"/);
});

test("pressing an input bar button keeps focus until the tap lands", () => {
  // 失焦會讓手機版面跳動，按鈕從手指底下移走就按不到。
  const bar = source.match(/<div class="chat-input-bar"[^>]*>/)[0];
  assert.match(bar, /@mousedown="keepFocusOnPress"/);
  assert.match(bar, /@click="releaseFocusOnPress"/);
  const fn = source.slice(source.indexOf("function keepFocusOnPress"), source.indexOf('const inputText = ref("")'));
  assert.match(fn, /preventDefault\(\)/);
  assert.match(fn, /inputRef\.value\?\.blur\(\)/);
});

test("the immersive message list outranks the phone rules", () => {
  // 只寫一個 class 會被後面手機寬度的 .chat-messages 蓋掉，全螢幕的對話卡就被限高。
  assert.match(cssBlock(".chat-messages.chat-messages--compact", messageList), /max-height:\s*none;/);
});
