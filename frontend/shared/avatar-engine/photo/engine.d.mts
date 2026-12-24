import type { AvatarEngine, EngineOptions } from "../index.mjs";

/** The v2 mouth's settings. lips and relax are accepted and do nothing: they would change the photo itself. */
export interface PhotoTuning { opening: number; lips: number; rounding: number; relax: number; teeth: number; speed: number; }
export interface PhotoEngineOptions extends EngineOptions {
  /** Imports three.js; called when the first character is loaded. */
  loadThree: () => Promise<unknown>;
  /** Keeps the last picture readable (toDataURL) at some cost; for tests. */
  keepPicture?: boolean;
}
export class PhotoEngine extends AvatarEngine {
  static create(options: PhotoEngineOptions): Promise<PhotoEngine>;
  loadCharacter(base: string, options?: { signal?: AbortSignal; payload?: Uint8Array }): Promise<void>;
  setTuning(values: Partial<PhotoTuning>): PhotoTuning;
}
