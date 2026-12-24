/**
 * Puts a character made from one photo on screen, in an engine that already has the sound and the mouth model.
 * Imported by AvatarEngine.loadGnmCharacter only, so a page without such a character never downloads this folder
 * or three.js.
 */
import { GNM_FILENAME, decodeGnm } from "./data.mjs";
import { GnmPlayer } from "./player.mjs";

const cancelled = () => new DOMException("播放已取消", "AbortError");

export async function showGnmCharacter(engine, base, { signal, payload, check }) {
  const { options } = engine, canvas = options.gnmCanvas;
  // The other canvas already has a 2D context, and a canvas never changes kind.
  if (!canvas) throw new Error("照片人物需要自己的畫布（gnmCanvas）");
  const three = (options.loadThree ?? (() => import(/* @vite-ignore */ `${engine.base}three/three.js`)))();
  three.catch(() => {});            // reported below, once the character itself has been read
  let bytes = payload;
  if (!bytes) {
    const response = await fetch(`${base}/${GNM_FILENAME}`, { signal });
    if (!response.ok) throw new Error(`照片人物載入失敗：${response.status}，請重新產製角色素材`);
    bytes = new Uint8Array(await response.arrayBuffer());
  }
  const character = await decodeGnm(bytes);
  // Turned over here: the texture coordinates count from the bottom, and WebGL cannot turn a bitmap.
  // Every picture is waited for, also after one has failed: what was decoded is held until it is closed.
  const names = Object.keys(character.pictures);
  const decoded = await Promise.allSettled(names.map(name => createImageBitmap(character.pictures[name], { imageOrientation: "flipY", premultiplyAlpha: "none" })));
  try {
    for (const { status, reason } of decoded) if (status === "rejected") throw reason;
    const pictures = Object.fromEntries(names.map((name, i) => [name, decoded[i].value])), THREE = await three;
    if (!check()) throw cancelled();
    // One photo character after another is shown on the scene already there. If that fails, the one on screen goes on.
    const scene = engine.player instanceof GnmPlayer ? engine.player.scene : undefined;
    return new GnmPlayer(THREE, canvas, character, pictures, engine.tuning, { keepPicture: options.keepPicture, scene });
  } catch (error) {
    decoded.forEach(({ value }) => value?.close());
    throw error;
  }
}
