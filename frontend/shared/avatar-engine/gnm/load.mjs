/**
 * Puts a character made from one photo on screen, in an engine that already has the sound and the mouth model.
 * Imported by AvatarEngine.loadGnmCharacter only, so a page without such a character never downloads this folder
 * or three.js.
 */
import { GNM_FILENAME, decodeGnm } from "./data.mjs";
import { GnmPlayer } from "./player.mjs";

/**
 * Everything that takes time: the file, its pictures and three.js. What comes back does the rest in one go, so
 * that nobody can cancel or choose another character halfway: open(before) returns the player, drawn once, or throws
 * and leaves `before` as it was; close() is for when it is no longer wanted.
 */
export async function prepareGnmCharacter(engine, base, { signal, payload }) {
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
  const close = () => decoded.forEach(({ value }) => value?.close());
  try {
    for (const { status, reason } of decoded) if (status === "rejected") throw reason;
    const pictures = Object.fromEntries(names.map((name, i) => [name, decoded[i].value])), THREE = await three;
    return {
      close,
      open(before) {
        let player;
        // One photo character after another is shown on the scene already there.
        const scene = before instanceof GnmPlayer ? before.scene : undefined;
        try {
          player = new GnmPlayer(THREE, canvas, character, pictures, engine.tuning, { keepPicture: options.keepPicture, scene });
          player.draw();
          return player;
        } catch (error) {
          if (player && !scene) player.dispose();
          close();
          throw error;
        }
      },
    };
  } catch (error) {
    close();
    throw error;
  }
}
