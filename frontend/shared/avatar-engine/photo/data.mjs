/** Reads a photo character: one gzip file with a small 3D face, how it moves, and the pictures it wears. */

export const PHOTO_SCHEMA = "openvman.photo.v1";
export const PHOTO_FILENAME = "photo_face.vman.gz";
const LIMIT = 32 * 1024 * 1024;
const PICTURES = ["person", "matte", "ground", "teeth"];

const refuse = (why) => { throw new Error(`照片人物資料不符（${why}），請重新產製角色素材`); };
const whole = (value, most) => Number.isInteger(value) && value >= 0 && value <= most;
const numbers = (value, count) => Array.isArray(value) && value.length === count && value.every(Number.isFinite);
const PARTS = ["photo", "mouth", "teeth", "gums", "tongue"];

/** What the picture is drawn from. Checked here, because a character that fails while being shown is too late. */
function checkShape({ head, skin, intrinsics, groups, teeth, eyes, soften, around, moveScale, flowScale, indices }) {
  if (!numbers(head, 4) || !numbers(skin, 3) || !Number.isFinite(moveScale) || !Number.isFinite(flowScale)) refuse("臉部位置");
  if (!Array.isArray(intrinsics) || intrinsics.length !== 3 || !intrinsics.every(row => numbers(row, 3))) refuse("相機");
  const spans = Object.values(groups ?? {});
  if (!PARTS.every(name => groups?.[name]?.count > 0)) refuse("網格分組");
  if (!spans.every(({ start, count }) => whole(start, indices) && whole(count, indices - start) && start % 3 === 0 && count % 3 === 0)) refuse("網格分組");
  if (!whole(teeth?.rows, 256) || !whole(teeth?.columns, 256) || !numbers(teeth.points, teeth.rows * teeth.columns * 3)) refuse("牙齒");
  if (around.box !== undefined && !numbers(around.box, 4)) refuse("位移表");
  if (eyes !== undefined && !(Array.isArray(eyes) && eyes.length === 2 && eyes.every(eye =>
    numbers(eye?.x, 2) && numbers(eye.upper, 5) && numbers(eye.lower, 5) && Number.isFinite(eye.lash) && Number.isFinite(eye.lid)))) refuse("眼瞼");
  if (soften !== undefined && !Object.values(soften ?? { none: NaN }).every(v => Number.isFinite(v) && v >= 0 && v <= 1)) refuse("通道比例");
}

/** Row-major WebGL projection of an OpenCV pinhole camera (points in WebGL camera space). */
export function projection(k, [width, height], near = 0.01, far = 20) {
  return [
    2 * k[0][0] / width, 0, 1 - 2 * k[0][2] / width, 0,
    0, 2 * k[1][1] / height, 2 * k[1][2] / height - 1, 0,
    0, 0, -(far + near) / (far - near), -2 * far * near / (far - near),
    0, 0, -1, 0,
  ];
}

/** Triangles of a rows x columns vertex grid. */
export function gridIndex(rows, columns) {
  const out = [];
  for (let r = 0; r + 1 < rows; r++) {
    for (let c = 0; c + 1 < columns; c++) {
      const i = r * columns + c;
      out.push(i, i + columns, i + 1, i + 1, i + columns, i + columns + 1);
    }
  }
  return out;
}

/**
 * Layout: uint32 header length, JSON header (padded to 4 bytes), then the arrays in the order read here, then
 * the pictures. Every length comes from the header and is checked against the file before anything is used.
 */
export function unpackPhoto(buffer) {
  if (buffer.byteLength < 8 || buffer.byteLength > LIMIT) refuse("檔案大小");
  const size = new Uint32Array(buffer, 0, 1)[0];
  if (size % 4 || size > buffer.byteLength - 4) refuse("檔頭");
  let info;
  try { info = JSON.parse(new TextDecoder().decode(new Uint8Array(buffer, 4, size))); } catch { refuse("檔頭"); }
  const n = info?.vertices, k = info?.moving, channels = info?.channels, around = info?.around;
  if (info.schema !== PHOTO_SCHEMA) refuse("版本");
  if (!whole(n, 65535) || !whole(k, n) || !whole(info.indices, 1e6) || info.indices % 3) refuse("網格");
  if (!Array.isArray(channels) || !channels.length || channels.length > 64) refuse("通道");
  if (!Array.isArray(info.size) || info.size.length !== 2 || !info.size.every(v => whole(v, 8192) && v > 0)) refuse("尺寸");
  if (!around || !whole(around.rows, 512) || !whole(around.columns, 512) || !whole(around.channels, channels.length)) refuse("位移表");
  checkShape(info);
  let offset = 4 + size;
  const take = (Type, count) => {
    if (offset + count * Type.BYTES_PER_ELEMENT > buffer.byteLength) refuse("長度");
    const out = new Type(buffer, offset, count);
    offset += count * Type.BYTES_PER_ELEMENT;
    return out;
  };
  const positions = take(Float32Array, n * 3), uvs = take(Float32Array, n * 2);
  const packed = take(Int16Array, channels.length * k * 3);
  const flow = Float32Array.from(take(Int16Array, around.channels * around.rows * around.columns * 2), v => v * info.flowScale);
  const moving = take(Uint16Array, k), index = Uint32Array.from(take(Uint16Array, info.indices));
  const shade = Float32Array.from(take(Uint8Array, n), v => v / 255);
  if (moving.some(v => v >= n) || index.some(v => v >= n)) refuse("網格");
  if (!positions.every(Number.isFinite) || !uvs.every(Number.isFinite)) refuse("網格");
  const moves = channels.map((_, c) => {
    const out = new Float32Array(n * 3);
    for (let i = 0, at = c * k * 3; i < k; i++) for (let a = 0; a < 3; a++) out[moving[i] * 3 + a] = packed[at++] * info.moveScale;
    return out;
  });
  const pictures = {};
  for (const { name, type, bytes } of info.pictures ?? []) {
    if (!PICTURES.includes(name) || !["image/jpeg", "image/png"].includes(type) || !whole(bytes, LIMIT)) refuse("圖片");
    pictures[name] = new Blob([take(Uint8Array, bytes)], { type });
  }
  if (!pictures.person || !pictures.matte || !pictures.teeth) refuse("圖片");
  if (offset !== buffer.byteLength) refuse("長度");
  return { ...info, positions, uvs, moves, shade, index, flow, pictures };
}

export async function decodePhoto(bytes) {
  // A server may already have undone the gzip; the first two bytes tell.
  if (bytes[0] !== 0x1f || bytes[1] !== 0x8b) return unpackPhoto(bytes.slice().buffer);
  // Counted while it unpacks: a small file can hold far more than the memory of a phone.
  const reader = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip")).getReader(), parts = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > LIMIT) {
      await reader.cancel().catch(() => {});
      refuse("檔案大小");
    }
    parts.push(value);
  }
  return unpackPhoto(await new Blob(parts).arrayBuffer());
}
