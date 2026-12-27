export interface RenderData {
  schema: 'openvman.render.v2'; frameRate: 25; frameSize: [number, number];
  geometrySource: 'mediapipe-video';
  frames: {region: [number, number, number, number]; outer: number[]; inner: number[]; mouthWeight?: number}[];
}
export interface EngineOptions {
  canvas: HTMLCanvasElement;
  video?: HTMLVideoElement;
  /** Where loadGnmCharacter draws. Not the same element as canvas: that one is 2D, this one WebGL. */
  gnmCanvas?: HTMLCanvasElement;
  /** Imports three.js for a gnm character; by default the copy under runtimeBaseUrl. */
  loadThree?: () => Promise<unknown>;
  /** Keeps a gnm character's last picture readable (toDataURL) at some cost; for tests. */
  keepPicture?: boolean;
  videoSource?: () => HTMLVideoElement;
  runtimeBaseUrl: string;
  audioOutput?: 'speaker' | 'silent';
  onSpeakingChange?: (speaking: boolean) => void;
  onError?: (error: Error) => void;
}
export type MouthTuningName = 'opening' | 'lips' | 'rounding' | 'relax' | 'teeth' | 'speed';
export type MouthTuning = Record<MouthTuningName, number>;
export const MOUTH_TUNING: Readonly<Record<MouthTuningName, Readonly<{ initial: number; min: number; max: number; suggested: readonly [number, number] }>>>;
export function decodeRenderPayload(bytes: Uint8Array): Promise<RenderData>;
export class AvatarEngine {
  static create(options: EngineOptions): Promise<AvatarEngine>;
  readonly audioContext: AudioContext;
  readonly bufferedSeconds: number;
  readonly surfaceCanvas?: HTMLCanvasElement;
  readonly video: HTMLVideoElement;
  readonly state: string;
  readonly speaking: boolean;
  prepare(): Promise<void>;
  loadCharacter(base: string, options?: {signal?: AbortSignal; payload?: Uint8Array; videoUrl?: string}): Promise<void>;
  /** A character made from one photo; needs gnmCanvas. */
  loadGnmCharacter(base: string, options?: {signal?: AbortSignal; payload?: Uint8Array}): Promise<void>;
  /** Null while the character on screen has no video. */
  readonly visibleVideo: HTMLVideoElement | null;
  /** Stops speaking and painting until the next character is loaded. */
  suspend(): void;
  applyCharacterData(data: RenderData): void;
  setTuning(values?: Partial<MouthTuning>): MouthTuning;
  appendPcm(pcm: Int16Array): Promise<void>;
  finishAudio(): Promise<void>;
  stop(): void;
  dispose(): void;
  subscribe(listener: (state: string, previous?: string, details?: Record<string, unknown>) => void): () => void;
  diagnostics(): { state: string; generation: number; speaking: boolean; controls: number[]; sources: number; telemetry: Record<string, unknown>; frame: number };
}
