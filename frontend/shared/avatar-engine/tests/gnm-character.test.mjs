import assert from 'node:assert/strict';
import { gzipSync } from 'node:zlib';
import { afterEach, beforeEach, test } from 'node:test';
import { CHANNELS } from '../gnm/channel-table.mjs';
import { GNM_SCHEMA, decodeGnm } from '../gnm/data.mjs';
import { createMotion } from '../gnm/motion.mjs';
import { AvatarEngine } from '../index.mjs';
import { GnmPlayer } from '../gnm/player.mjs';
import { createScene } from '../gnm/scene.mjs';

const bytes = (...arrays) => Buffer.concat(arrays.map(a => Buffer.from(a.buffer, a.byteOffset, a.byteLength)));

/** The smallest character: one triangle, one channel, a 2 x 2 flow grid and three pictures. */
function pack(change = {}, arrays = {}) {
  const pictures = [['person', 'image/jpeg', 3], ['matte', 'image/png', 2], ['teeth', 'image/png', 4]].map(([name, type, size]) => ({ name, type, bytes: size }));
  const info = { schema: GNM_SCHEMA, vertices: 3, moving: 1, indices: 3, channels: ['jawOpen'], size: [100, 200],
    around: { channels: 1, rows: 2, columns: 2 }, moveScale: 0.5, flowScale: 0.25, pictures, head: [0.5, 0.5, 0.3, 0.4], skin: [200, 170, 150],
    intrinsics: [[500, 0, 50], [0, 500, 100], [0, 0, 1]], teeth: { rows: 1, columns: 1, points: [0, 0, -1] },
    groups: Object.fromEntries(['photo', 'mouth', 'teeth', 'gums', 'tongue'].map(name => [name, { start: 0, count: 3 }])), ...change };
  let header = JSON.stringify(info);
  header += ' '.repeat((4 - Buffer.byteLength(header) % 4) % 4);
  const { index = [0, 1, 2], moving = [2], positions = Array(9).fill(1) } = arrays;
  return Buffer.concat([bytes(new Uint32Array([Buffer.byteLength(header)])), Buffer.from(header), bytes(
    new Float32Array(positions), new Float32Array(6), new Int16Array([2, 4, 6]), new Int16Array(8).fill(4),
    new Uint16Array(moving), new Uint16Array(index), new Uint8Array([255, 0, 51]), new Uint8Array(9))]);
}

test('a character reads the same packed or already unpacked by the server', async () => {
  for (const file of [pack(), gzipSync(pack())]) {
    const read = await decodeGnm(new Uint8Array(file));
    assert.deepEqual([...read.moves[0]], [0, 0, 0, 0, 0, 0, 1, 2, 3]);
    assert.deepEqual([...read.flow], Array(8).fill(1));
    assert.deepEqual([...read.index], [0, 1, 2]);
    assert.deepEqual(Object.entries(read.pictures).map(([name, blob]) => [name, blob.size]), [['person', 3], ['matte', 2], ['teeth', 4]]);
  }
});

for (const [name, file] of [
  ['another version', () => pack({ schema: 'openvman.gnm.v0' })],
  ['a cut off file', () => pack().subarray(0, -1)],
  ['bytes left over', () => Buffer.concat([pack(), Buffer.alloc(4)])],
  ['a triangle on a vertex that is not there', () => pack({}, { index: [0, 1, 3] })],
  ['a movement of a vertex that is not there', () => pack({}, { moving: [9] })],
  ['a place that is not a number', () => pack({}, { positions: [NaN, ...Array(8).fill(1)] })],
  ['more vertices than the file holds', () => pack({ vertices: 60000 })],
  ['a missing picture', () => pack({ pictures: [] })],
  ['something else than a picture', () => pack({ pictures: [{ name: 'person', type: 'text/html', bytes: 9 }] })],
  ['an unknown picture', () => pack({ pictures: [{ name: 'script', type: 'image/png', bytes: 9 }] })],
  ...['head', 'skin', 'intrinsics', 'groups', 'teeth', 'moveScale'].map(name => [`a file without ${name}`, () => pack({ [name]: undefined })]),
  ['a part that reaches past the triangles', () => pack({ groups: Object.fromEntries(['photo', 'mouth', 'teeth', 'gums', 'tongue'].map(name => [name, { start: 0, count: 6 }])) })],
  ['a face without a mouth', () => pack({ groups: { photo: { start: 0, count: 3 } } })],
  ['half an eye', () => pack({ eyes: [{ x: [0, 1] }] })],
  ['a share above one', () => pack({ soften: { jawOpen: 3 } })],
  ['a header that is not JSON', () => Buffer.concat([bytes(new Uint32Array([8])), Buffer.from('not json')])],
]) {
  test(`refuses ${name}`, () => assert.rejects(decodeGnm(new Uint8Array(file())), /照片人物資料不符/));
}

let clock;
const real = performance.now;
beforeEach(() => { clock = 1000; performance.now = () => clock; });
afterEach(() => { performance.now = real; });

function player(character = {}) {
  const drawn = [], scene = { show() {}, fit() {}, dispose() {}, draw: (weights, motion, tuning) => drawn.push({ weights, motion, tuning }) };
  const made = new GnmPlayer(null, {}, { channels: CHANNELS, ...character }, {}, undefined, { scene });
  made.blinkAt = 1e9;
  const paint = (ms = 16) => { clock += ms; made.draw(); return drawn.at(-1).weights; };
  return { made, paint, drawn };
}
const OPEN = [14, 0, 0, 0, 0, 0, 1], REST = [0, 0, 0, 0, 0, 0, 1];

test('the mouth opens with the sound and fades shut, not in one frame', () => {
  const { made, paint } = player();
  made.running = true;
  for (let i = 0; i < 40; i++) { made.setControls([...OPEN], null, 0); paint(); }
  const open = paint().jawOpen;
  assert.ok(open > 0.2, `jawOpen ${open}`);
  made.releaseControls();
  const first = paint().jawOpen;
  assert.ok(first > open * 0.8, `fell from ${open} to ${first}`);
  for (let i = 0; i < 60; i++) paint();
  assert.ok(paint().jawOpen < 0.005);
});

test('every step of the model is solved once, however often it is painted', () => {
  const { made } = player();
  let solved = 0;
  const step = made.solver.step.bind(made.solver);
  made.solver.step = (...args) => { solved++; return step(...args); };
  const steps = Array.from({ length: 6 }, (_, i) => new Float32Array([i + 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0]));
  for (let i = 0; i + 1 < steps.length; i++) for (const phase of [0, 0.3, 0.6, 0.9]) made.setControls(steps[i], steps[i + 1], phase);
  assert.equal(solved, steps.length);
});

test('a pause in speech shuts the mouth without ending the sentence', () => {
  const { made, paint } = player();
  made.running = true;
  for (let i = 0; i < 30; i++) { made.setControls([...OPEN], null, 0); paint(); }
  for (let i = 0; i < 60; i++) { made.setControls([...REST], null, 0); paint(); }
  assert.ok(paint().jawOpen < 0.02);
  assert.ok(made.present > 0.95);
});

test('a character may ask for less of a channel, and only blinks when its lids are known', () => {
  const plain = player(), soft = player({ soften: { jawOpen: 0.5 } });
  for (const { made, paint } of [plain, soft]) for (let i = 0; i < 40; i++) { made.setControls([...OPEN], null, 0); paint(); }
  assert.ok(Math.abs(soft.paint().jawOpen / plain.paint().jawOpen - 0.5) < 0.05);
  const eyes = player({ eyes: [{}, {}] });
  for (const one of [plain, eyes]) one.made.blinkAt = clock / 1000 - 0.09;
  assert.equal(plain.paint(0).blink, 0);
  assert.ok(eyes.paint(0).blink > 0.9);
});

test('someone standing still never jumps', () => {
  const move = createMotion();
  let before = move(0, 0);
  for (let i = 1; i < 1200; i++) {
    const now = move(i / 60, i % 200 < 100 ? 0.5 : 0);
    for (const name of ['turn', 'nod', 'tilt', 'lean', 'breath']) assert.ok(Math.abs(now[name] - before[name]) < 0.01, `${name} at ${i}`);
    before = now;
  }
});

test('settings stay within what a mouth can do', () => {
  const { made, paint } = player();
  made.setTuning({ opening: NaN });
  for (let i = 0; i < 20; i++) { made.setControls([...OPEN], null, 0); paint(); }
  assert.ok(Object.values(paint()).every(Number.isFinite));
});

test('a character that cannot be shown leaves the player before it alone', () => {
  const { made, paint } = player(), scene = made.scene;
  scene.show = () => { throw new Error('no such picture'); };
  assert.throws(() => new GnmPlayer(null, {}, { channels: CHANNELS }, {}, undefined, { scene }), /no such picture/);
  for (let i = 0; i < 20; i++) { made.setControls([...OPEN], null, 0); paint(); }
  assert.ok(paint().jawOpen > 0.1);
});

test('a small file that unpacks into a huge one is stopped on the way', async () => {
  const bomb = gzipSync(Buffer.alloc(200 * 1024 * 1024));
  assert.ok(bomb.length < 1024 * 1024);
  const before = process.memoryUsage().arrayBuffers;
  await assert.rejects(decodeGnm(new Uint8Array(bomb)), /檔案大小/);
  assert.ok(process.memoryUsage().arrayBuffers - before < 100 * 1024 * 1024);
});

test('a channel is found by its name, whatever the character holds and in which order', () => {
  const heard = character => {
    const { made } = player(character);
    for (let i = 0; i < 20; i++) made.setControls([...OPEN], null, 0);
    return made.wanted;
  };
  const usual = heard();
  assert.ok(usual.jawOpen > 0.2);
  assert.deepEqual(heard({ channels: [...CHANNELS].reverse() }), usual);
  assert.equal(heard({ channels: CHANNELS.slice(3) }).mouthPucker, usual.mouthPucker);
});

/** An engine without sound or model: only what decides who is on screen. */
function bareEngine(options) {
  const video = { src: 'blob:1', paused: false, removeAttribute(name) { delete this[name]; }, load() {}, pause() { this.paused = true; } };
  return Object.assign(Object.create(AvatarEngine.prototype), { options: { gnmCanvas: {}, ...options }, video, videoWaiters: new Set(), waiters: new Set(), loadGeneration: 0, generation: 0 });
}

/** Loads the smallest character with stand-ins for the browser; returns what was decoded and how it ended. */
async function load({ spoil, loadThree = async () => ({}) }) {
  const decoded = [], before = globalThis.createImageBitmap;
  globalThis.createImageBitmap = async blob => {
    if (blob.size === spoil) throw new Error('bad picture');
    // The others are still being read when one fails.
    await new Promise(resolve => setTimeout(resolve, 5));
    const picture = { closed: false, close() { this.closed = true; } };
    decoded.push(picture);
    return picture;
  };
  const engine = bareEngine({ loadThree });
  try {
    return { decoded, error: await engine.loadGnmCharacter('', { payload: new Uint8Array(pack()) }).then(() => null, error => error) };
  } finally { globalThis.createImageBitmap = before; }
}

test('pictures already decoded are let go when the character cannot be shown', async () => {
  for (const [why, message, count] of [
    [{ spoil: 2 }, /bad picture/, 2],
    [{ loadThree: async () => { throw new Error('no three.js'); } }, /no three/, 3],
    [{ loadThree: async () => ({}) }, /./, 3],                // three.js without what the scene needs
  ]) {
    const { decoded, error } = await load(why);
    assert.match(String(error), message);
    assert.equal(decoded.length, count);
    assert.ok(decoded.every(picture => picture.closed), String(error));
  }
});

/** Just enough of three.js to build a head, keeping count of what still holds memory on the GPU. */
function countingThree() {
  const held = new Set();
  const gl = { FRAMEBUFFER_COMPLETE: 1, checkFramebufferStatus: () => 1, isContextLost: () => false, getProgramInfoLog: () => 'no such precision' };
  const loose = () => new Proxy(function () {}, { get: (own, key) => (key === Symbol.toPrimitive ? () => 1 : own[key] ??= loose()), apply: () => loose(), set: (own, key, value) => { own[key] = value; return true; } });
  const kinds = new Map();
  const THREE = new Proxy({}, { get: (_, kind) => {
    if (kind === 'then') return undefined;                     // not a promise
    if (!kinds.has(kind)) kinds.set(kind, class {
      constructor(first, second) {
        const own = { kind, children: [], userData: {}, position: loose(), morphAttributes: {}, dispose: () => held.delete(own) };
        if (kind === 'Mesh') Object.assign(own, { geometry: first, material: second, morphTargetInfluences: [] });
        if (kind === 'Texture') own.image = first;
        if (/Geometry$|Material$|^Texture$/.test(kind)) held.add(own);
        if (kind === 'WebGLRenderer') Object.assign(own, { debug: {}, getContext: () => gl, render: scene => gl.render?.(own, scene) });
        own.self = own;
        return new Proxy(own, { get: (_, key) => {
          if (key in own) return own[key];
          if (key === 'add') return (...parts) => { own.children.push(...parts); return own; };
          if (key === 'remove') return part => { own.children = own.children.filter(one => one.self !== part.self); };
          return own[key] = loose();
        } });
      }
    });
    return kinds.get(kind);
  } });
  return { THREE, held, gl };
}

test('changing the character frees everything the one before it held', async () => {
  const { THREE, held } = countingThree(), before = globalThis.document;
  const pixels = { data: new Uint8ClampedArray(80) };
  globalThis.document = { createElement: () => ({ getContext: () => ({ drawImage() {}, getImageData: () => pixels }) }) };
  try {
    const character = await decodeGnm(new Uint8Array(pack())), scene = createScene(THREE, {});
    const empty = held.size;
    scene.show(character, { person: {}, matte: {}, teeth: {} });
    const one = held.size;
    assert.ok(one > empty + 6);
    for (let i = 0; i < 3; i++) scene.show(character, { person: {}, matte: {}, teeth: {} });
    assert.equal(held.size, one, [...held].slice(one).map(({ kind }) => kind).join(', '));
  } finally { globalThis.document = before; }
});

/** Whoever was on screen before: remembers what was done to it. */
const onScreen = () => ({ calls: [], ...Object.fromEntries(['start', 'pause', 'dispose', 'draw', 'releaseControls'].map(name => [name, function () { this.calls.push(name); }])) });

test('a photo that cannot be shown leaves the video character on screen, still running', async () => {
  const before = globalThis.createImageBitmap, engine = bareEngine({ loadThree: async () => { throw new Error('no three.js'); } });
  globalThis.createImageBitmap = async () => ({ close() {} });
  const player = engine.player = onScreen();
  try { await assert.rejects(engine.loadGnmCharacter('', { payload: new Uint8Array(pack()) }), /no three/); } finally { globalThis.createImageBitmap = before; }
  assert.equal(engine.player, player);
  assert.equal(player.calls.at(-1), 'start');
  assert.ok(!player.calls.includes('dispose'));
  assert.deepEqual([engine.video.src, engine.video.paused, engine.visibleVideo], ['blob:1', false, engine.video]);
});

test('a host without a canvas of its own for photos is told so', async () => {
  await assert.rejects(bareEngine({ gnmCanvas: undefined }).loadGnmCharacter('/x', { payload: new Uint8Array(pack()) }), /gnmCanvas/);
});

/** Runs a test with just enough of a page to paint on. */
async function onPage(run) {
  const saved = { document: globalThis.document, raf: globalThis.requestAnimationFrame, cancel: globalThis.cancelAnimationFrame, bitmap: globalThis.createImageBitmap, style: globalThis.getComputedStyle, ratio: globalThis.devicePixelRatio };
  const pixels = { data: new Uint8ClampedArray(80) };
  Object.assign(globalThis, { document: { createElement: () => ({ getContext: () => ({ drawImage() {}, getImageData: () => pixels }) }) }, requestAnimationFrame: () => 1, cancelAnimationFrame() {}, createImageBitmap: async () => ({ close() {} }), getComputedStyle: () => ({}), devicePixelRatio: 1 });
  try {
    await run();
  } finally {
    Object.assign(globalThis, { document: saved.document, requestAnimationFrame: saved.raf, cancelAnimationFrame: saved.cancel, createImageBitmap: saved.bitmap, getComputedStyle: saved.style, devicePixelRatio: saved.ratio });
  }
}

test('a photo takes over from a video, and a newer choice wins', () => onPage(async () => {
  const { THREE } = countingThree();
  const engine = bareEngine({ loadThree: async () => THREE }), video = engine.player = onScreen(), payload = () => ({ payload: new Uint8Array(pack()) });
  await engine.loadGnmCharacter('', payload());
  assert.equal(video.calls.at(-1), 'dispose');
  assert.equal(engine.video.src, undefined);
  assert.equal(engine.visibleVideo, null);
  assert.ok(engine.player.running);
  const first = engine.player, late = engine.loadGnmCharacter('', payload()), newest = engine.loadGnmCharacter('', payload());
  await assert.rejects(late, { name: 'AbortError' });
  await newest;
  assert.ok(!first.running && engine.player.running);
  assert.equal(engine.player.scene, first.scene);          // one WebGL scene for all photo characters
  engine.suspend();
  assert.ok(!engine.player.running && engine.video.paused);
}));

for (const [why, spoil] of [
  ['a drawing that throws', gl => { gl.render = () => { throw new Error('out of memory'); }; }],
  ['a shader that does not compile, which three.js only logs', gl => { gl.render = renderer => renderer.debug.onShaderError(gl, {}); }],
  ['layers in a format the phone cannot draw on', gl => { gl.checkFramebufferStatus = () => 0; }],
  ['a lost WebGL context', gl => { gl.isContextLost = () => true; }],
]) {
  test(`${why} leaves the character before it on screen`, () => onPage(async () => {
    const log = console.error, payload = () => ({ payload: new Uint8Array(pack()) });
    console.error = () => {};
    try {
      // After a video character: everything made for the photo is let go again.
      const bad = countingThree(), engine = bareEngine({ loadThree: async () => bad.THREE }), video = engine.player = onScreen();
      spoil(bad.gl);
      await assert.rejects(engine.loadGnmCharacter('', payload()));
      assert.equal(engine.player, video);
      assert.ok(!video.calls.includes('dispose') && video.calls.at(-1) === 'start');
      assert.equal(engine.video.src, 'blob:1');
      assert.ok(![...bad.held].some(({ kind }) => kind === 'Texture'));
      // After another photo: the scene they share shows that one again.
      const good = countingThree(), second = bareEngine({ loadThree: async () => good.THREE });
      await second.loadGnmCharacter('', payload());
      const photo = second.player, held = [...good.held], { render, checkFramebufferStatus, isContextLost } = good.gl;
      spoil(good.gl);
      await assert.rejects(second.loadGnmCharacter('', payload()));
      Object.assign(good.gl, { render, checkFramebufferStatus, isContextLost });
      assert.equal(second.player, photo);
      assert.ok(photo.running);
      assert.deepEqual([...good.held], held);
      // What is painted now is the first photo's mesh, not the one that was let go.
      const painted = [];
      good.gl.render = (_, scene) => painted.push(...scene.children.filter(({ kind }) => kind === 'Mesh'));
      photo.draw();
      assert.ok(painted.length > 3 && painted.every(({ geometry }) => good.held.has(geometry.self) || geometry.kind === 'PlaneGeometry'), String(painted.length));
    } finally { console.error = log; }
  }));
}

test('a load cancelled at the last moment changes nothing', () => onPage(async () => {
  const { THREE, held } = countingThree(), stop = new AbortController();
  const engine = bareEngine({ loadThree: async () => { queueMicrotask(() => queueMicrotask(() => stop.abort())); return THREE; } }), video = engine.player = onScreen();
  await assert.rejects(engine.loadGnmCharacter('', { payload: new Uint8Array(pack()), signal: stop.signal }), { name: 'AbortError' });
  assert.equal(engine.player, video);
  assert.equal(held.size, 0);
}));

test('whoever was suspended stays still when the next character fails to load, by either way', () => onPage(async () => {
  const failing = { loadThree: async () => { throw new Error('no three.js'); } };
  const ways = {
    gnm: engine => engine.loadGnmCharacter('', { payload: new Uint8Array(pack()) }),
    v2: engine => engine.loadCharacter('', { payload: new Uint8Array([1]) }),
  };
  for (const [name, load] of Object.entries(ways)) {
    const hidden = bareEngine(failing), shown = bareEngine(failing);
    for (const engine of [hidden, shown]) engine.player = onScreen();
    hidden.suspend();
    // Twice: the first failure must not wake it for the second.
    for (let i = 0; i < 2; i++) await assert.rejects(load(hidden));
    await assert.rejects(load(shown));
    assert.ok(!hidden.player.calls.includes('start'), `${name}: painting while hidden`);
    assert.equal(shown.player.calls.at(-1), 'start', `${name}: frozen on screen`);
  }
}));

test('a character that loads after a suspension is on screen again', () => onPage(async () => {
  const { THREE } = countingThree();
  let works = true;
  const engine = bareEngine({ loadThree: async () => { if (!works) throw new Error('no three.js'); return THREE; } }), load = () => engine.loadGnmCharacter('', { payload: new Uint8Array(pack()) });
  engine.player = onScreen();
  engine.suspend();
  await load();
  assert.ok(engine.player.running);
  works = false;
  await assert.rejects(load());
  assert.ok(engine.player.running);
}));

test('a photo keeps its own opening unless the caller explicitly selects one', () => {
  const engine = Object.create(AvatarEngine.prototype);
  const { made } = player();
  assert.equal(made.tuning.opening, 1.3);
  assert.equal(engine.setTuning({ speed: 1.2 }).opening, 1.8);
  made.setTuning(engine.tuning);
  assert.equal(made.tuning.opening, 1.3);
  engine.player = made;
  assert.equal(engine.setTuning({ opening: 1.8 }).opening, 1.8);
  assert.equal(engine.setTuning({ opening: NaN }).opening, 1.3);
});
