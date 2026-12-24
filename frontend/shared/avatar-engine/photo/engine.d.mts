import type { AvatarEngine, EngineOptions } from "../index.mjs";

export interface PhotoTuning { opening?: number; rounding?: number; teeth?: number; speed?: number; }
export interface PhotoEngineOptions extends EngineOptions {
  /** Imports three.js; called when the first character is loaded. */
  loadThree: () => Promise<unknown>;
  /** Keeps the last picture readable (toDataURL) at some cost; for tests. */
  keepPicture?: boolean;
}
export class PhotoEngine extends AvatarEngine {
  static create(options: PhotoEngineOptions): Promise<PhotoEngine>;
  loadCharacter(base: string, options?: { signal?: AbortSignal; payload?: Uint8Array }): Promise<void>;
  setTuning(values: PhotoTuning): Required<PhotoTuning> | PhotoTuning;
}
