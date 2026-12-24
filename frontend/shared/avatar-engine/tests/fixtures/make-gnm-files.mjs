// Writes gnm-files.json: small files a photo character may and may not come in. node make-gnm-files.mjs
import { writeFile } from 'node:fs/promises';
import { gzipSync } from 'node:zlib';

const bytes = (...arrays) => Buffer.concat(arrays.map(a => Buffer.from(a.buffer, a.byteOffset, a.byteLength)));
// One white pixel each.
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4DwABAQEAG7buVgAAAABJRU5ErkJggg==', 'base64');
const JPEG = Buffer.from('/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAMCAgICAgMCAgIDAwMDBAYEBAQEBAgGBgUGCQgKCgkICQkKDA8MCgsOCwkJDRENDg8QEBEQCgwSExIQEw8QEBD/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q==', 'base64');
const spans = change => Object.fromEntries(['photo', 'mouth', 'teeth', 'gums', 'tongue'].map(name => [name, { start: 0, count: 3, ...change }]));

// Header and contents both come from `files`, so a case about pictures is refused for its picture alone.
const PICTURES = [['person', 'image/jpeg', JPEG], ['matte', 'image/png', PNG], ['teeth', 'image/png', PNG]];

function pack(change = {}, arrays = {}, header = info => JSON.stringify(info), files = PICTURES) {
  const info = { schema: 'openvman.gnm.v1', vertices: 3, moving: 1, indices: 3, channels: ['jawOpen'], size: [100, 200],
    around: { channels: 1, rows: 2, columns: 2 }, moveScale: 0.5, flowScale: 0.25, pictures: files.map(([name, type, { length }]) => ({ name, type, bytes: length })),
    head: [0.5, 0.5, 0.3, 0.4], skin: [200, 170, 150], intrinsics: [[500, 0, 50], [0, 500, 100], [0, 0, 1]],
    teeth: { rows: 1, columns: 1, points: [0, 0, -1] }, groups: spans(), ...change };
  let text = header(info);
  text += ' '.repeat((4 - Buffer.byteLength(text) % 4) % 4);
  const { index = [0, 1, 2], moving = [2], positions = Array(9).fill(1) } = arrays;
  return Buffer.concat([bytes(new Uint32Array([Buffer.byteLength(text)])), Buffer.from(text), bytes(
    new Float32Array(positions), new Float32Array(6), new Int16Array([2, 4, 6]), new Int16Array(8).fill(4),
    new Uint16Array(moving), new Uint16Array(index), new Uint8Array([255, 0, 51])), ...files.map(([, , file]) => file)]);
}
const eye = { x: [0.4, 0.5], upper: [1, 0, 0, 0, 0], lower: [1, 0, 0, 0, 0], lash: 0.01, lid: 0.02 };
const withPictures = files => pack({}, {}, undefined, files);
const without = name => pack({ [name]: undefined });

const cases = [
  [true, 'the smallest character', pack()],
  [true, 'eyes, softer channels and a box', pack({ eyes: [eye, eye], soften: { jawOpen: 0.5 }, around: { channels: 1, rows: 2, columns: 2, box: [0, 0, 1, 1] } })],
  [true, 'a group this version does not know', pack({ groups: { ...spans(), hat: { start: 0, count: 0 } } })],
  [true, 'whole numbers written with a point', pack({}, {}, info => JSON.stringify(info).replace('"vertices":3', '"vertices":3.0'))],
  [false, 'another version', pack({ schema: 'openvman.gnm.v2' })],
  [false, 'a cut off file', pack().subarray(0, -1)],
  [false, 'bytes left over', Buffer.concat([pack(), Buffer.alloc(4)])],
  [false, 'an empty file', Buffer.alloc(0)],
  [false, 'a header that is not JSON', Buffer.concat([bytes(new Uint32Array([8])), Buffer.from('not json')])],
  [false, 'a header that is a list', pack({}, {}, () => '[1]')],
  [false, 'NaN in the header', pack({}, {}, info => JSON.stringify(info).replace('"moveScale":0.5', '"moveScale":NaN'))],
  [false, 'a header longer than the file', bytes(new Uint32Array([4096, 0]))],
  [false, 'more vertices than the file holds', pack({ vertices: 60000 })],
  [false, 'a count that is not whole', pack({ moving: 0.5 })],
  [false, 'a count below zero', pack({ moving: -1 })],
  [false, 'true for a number', pack({ moveScale: true })],
  [false, 'a triangle on a vertex that is not there', pack({}, { index: [0, 1, 3] })],
  [false, 'a movement of a vertex that is not there', pack({}, { moving: [9] })],
  [false, 'a place that is not a number', pack({}, { positions: [NaN, ...Array(8).fill(1)] })],
  [false, 'no channels', pack({ channels: [] })],
  [false, 'a picture size of zero', pack({ size: [0, 200] })],
  [false, 'a part that reaches past the triangles', pack({ groups: spans({ count: 6 }) })],
  [false, 'a part that starts inside a triangle', pack({ groups: spans({ start: 1, count: 0 }) })],
  [false, 'a face without a mouth', pack({ groups: { photo: { start: 0, count: 3 } } })],
  [false, 'one eye', pack({ eyes: [eye] })],
  [false, 'half an eye', pack({ eyes: [{ x: [0, 1] }, eye] })],
  [false, 'eyes that are nothing', pack({ eyes: null })],
  [false, 'a share above one', pack({ soften: { jawOpen: 3 } })],
  [false, 'a box of three', pack({ around: { channels: 1, rows: 2, columns: 2, box: [0, 0, 1] } })],
  [false, 'more flow channels than channels', pack({ around: { channels: 2, rows: 1, columns: 2 } })],
  [true, 'a room behind the person', withPictures([...PICTURES, ['ground', 'image/jpeg', JPEG]])],
  [false, 'no pictures', withPictures([])],
  ...PICTURES.map(([name]) => [false, `no ${name} picture`, withPictures(PICTURES.filter(one => one[0] !== name))]),
  [false, 'an unknown picture', withPictures([...PICTURES, ['script', 'image/png', PNG]])],
  [false, 'something else than a picture', withPictures([...PICTURES, ['ground', 'text/html', PNG]])],
  [false, 'a picture longer than the file', pack({ pictures: PICTURES.map(([name, type]) => ({ name, type, bytes: 5000 })) })],
  ...['head', 'skin', 'intrinsics', 'groups', 'teeth', 'moveScale', 'flowScale', 'around', 'size', 'channels'].map(name => [false, `a file without ${name}`, without(name)]),
  [false, 'a small file that unpacks into a huge one', Buffer.alloc(33 * 1024 * 1024)],
];
await writeFile(new URL('./gnm-files.json', import.meta.url), `${JSON.stringify(cases.map(([accepted, name, file]) => ({ name, accepted, gzip: gzipSync(file, { level: 9 }).toString('base64') })), null, 1)}\n`);
