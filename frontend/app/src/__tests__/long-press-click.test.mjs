import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";

const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const { outputText } = ts.transpileModule(read("../utils/longPressClick.ts"), {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
});
const { installLongPressClick } = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`
);

globalThis.Element ??= class Element {};

class Button extends Element {
  clicks = 0;
  isConnected = true;
  closest() { return this; }
  click() { this.clicks += 1; }
}

function setup(t) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const root = new EventTarget();
  const button = new Button();
  root.elementFromPoint = () => button;
  t.after(installLongPressClick(root));
  const fire = (name, init = {}) => {
    const event = new Event(name, { cancelable: true });
    const values = { target: button, pointerId: 1, pointerType: "touch", isPrimary: true, clientX: 10, clientY: 10, ...init };
    for (const [key, value] of Object.entries(values)) Object.defineProperty(event, key, { value });
    root.dispatchEvent(event);
    return event;
  };
  return { root, button, fire, wait: (ms) => t.mock.timers.tick(ms) };
}

test("a touch whose click never arrives still presses the button once", (t) => {
  const { button, fire, wait } = setup(t);
  fire("pointerdown"); fire("pointerup"); wait(200);
  assert.equal(button.clicks, 1);
});

test("a normal tap keeps its own click and gets no second one", (t) => {
  const { button, fire, wait } = setup(t);
  fire("pointerdown"); fire("pointerup");
  assert.equal(fire("click", { isTrusted: true }).defaultPrevented, false);
  wait(200);
  assert.equal(button.clicks, 0);
});

test("a late native click is swallowed after the replacement", (t) => {
  const { button, fire, wait } = setup(t);
  fire("pointerdown"); fire("pointerup"); wait(200);
  assert.equal(fire("click", { isTrusted: true }).defaultPrevented, true);
  assert.equal(button.clicks, 1);
});

test("scrolling, sliding off, another button and the mouse do not press", (t) => {
  const { root, button, fire, wait } = setup(t);
  fire("pointerdown"); fire("pointercancel"); fire("pointerup"); wait(200);
  fire("pointerdown"); fire("pointerup", { clientY: 60 }); wait(200);
  fire("pointerdown", { pointerType: "mouse" }); fire("pointerup", { pointerType: "mouse" }); wait(200);
  root.elementFromPoint = () => new Button();
  fire("pointerdown"); fire("pointerup"); wait(200);
  assert.equal(button.clicks, 0);
});

test("the app installs it at startup", () => {
  assert.match(read("../main.ts"), /installLongPressClick\(\)/);
});
