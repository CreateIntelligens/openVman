import { AvatarEngine, type EngineOptions } from "../index.mjs";

export interface PhotoEngineOptions extends EngineOptions {
  /** Imports three.js; called when the first character is loaded. */
  loadThree: () => Promise<unknown>;
  /** Keeps the last picture readable (toDataURL) at some cost; for tests. */
  keepPicture?: boolean;
}
/** setTuning() is the v2 mouth's; lips and relax do nothing here, because they would change the photo itself. */
export class PhotoEngine extends AvatarEngine {
  static create(options: PhotoEngineOptions): Promise<PhotoEngine>;
  loadCharacter(base: string, options?: { signal?: AbortSignal; payload?: Uint8Array }): Promise<void>;
}
