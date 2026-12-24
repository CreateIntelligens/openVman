/**
 * A character made from one photo. Sound, streaming and the mouth model are the v2 engine's; only what is drawn
 * differs, and there is no video. Not chosen anywhere yet: see README.md in this folder.
 */
import { AvatarEngine } from "../index.mjs";
import { PHOTO_FILENAME, decodePhoto } from "./data.mjs";
import { PhotoPlayer } from "./player.mjs";

const cancelled = () => new DOMException("播放已取消", "AbortError");

export class PhotoEngine extends AvatarEngine {
  /** options: the v2 engine's, and loadThree, which imports three.js when the first character needs it. */
  static async create(options) {
    if (typeof options.loadThree !== "function") throw new TypeError("PhotoEngine 需要 loadThree");
    const engine = new PhotoEngine(options);
    try {
      await engine.initialize();
      return engine;
    } catch (error) {
      engine.dispose();
      throw error;
    }
  }

  async loadCharacter(base, { signal, payload } = {}) {
    if (this.disposed) throw new Error("人物引擎已關閉");
    this.loadAbort?.abort();
    const operation = this.loadAbort = new AbortController(), revision = ++this.loadGeneration;
    const cancel = () => operation.abort();
    signal?.addEventListener("abort", cancel, { once: true });
    if (signal?.aborted) cancel();
    const check = () => { if (operation.signal.aborted || revision !== this.loadGeneration || this.disposed) throw cancelled(); };
    this.stop();
    try {
      const three = this.options.loadThree();
      three.catch(() => {});            // reported below, once the character itself has been read
      let bytes = payload;
      if (!bytes) {
        const response = await fetch(`${base}/${PHOTO_FILENAME}`, { signal: operation.signal });
        if (!response.ok) throw new Error(`照片人物載入失敗：${response.status}，請重新產製角色素材`);
        bytes = new Uint8Array(await response.arrayBuffer());
      }
      const character = await decodePhoto(bytes);
      // Turned over here: the texture coordinates count from the bottom, and WebGL cannot turn a bitmap.
      const names = Object.keys(character.pictures);
      // Every picture is waited for, also after one has failed: what was decoded is held until it is closed.
      const decoded = await Promise.allSettled(names.map(name => createImageBitmap(character.pictures[name], { imageOrientation: "flipY", premultiplyAlpha: "none" })));
      const before = this.player;
      try {
        for (const { status, reason } of decoded) if (status === "rejected") throw reason;
        const pictures = Object.fromEntries(names.map((name, i) => [name, decoded[i].value])), THREE = await three;
        check();
        // Shown on the scene already there. If that fails, the character on screen goes on as before.
        this.player = new PhotoPlayer(THREE, this.canvas, character, pictures, this.tuning, { keepPicture: this.options.keepPicture, scene: before?.scene });
      } catch (error) {
        decoded.forEach(({ value }) => value?.close());
        throw error;
      }
      before?.pause();
      this.player.draw();
      this.player.start();
    } finally {
      signal?.removeEventListener("abort", cancel);
      if (this.loadAbort === operation) this.loadAbort = null;
    }
  }
}
