export type OpenVmanAvatarEventType =
  | "destroyed"
  | "error"
  | "listening"
  | "ready"
  | "reply"
  | "sentence"
  | "speaking";

// 對話鎖定的語言；不含台語（nan），台語沒有穩定的書寫形式可鎖。
export type OpenVmanAvatarLanguage = "en" | "es" | "ja" | "ko" | "zh";

export type OpenVmanAvatarAudioOutput = "speaker" | "silent";

// 要網站明確開啟才會用的引擎；原版不用寫。
export type OpenVmanAvatarEngine = "v2" | "gnm";

export type OpenVmanAvatarListeningState = "recording" | "transcribing" | "stop";

export interface OpenVmanAvatarListenOptions {
  // 錄到這麼久就自動停下來送出（預設 30）；用試用狀態的 speech.max_seconds。
  maxSeconds?: number;
}

export interface OpenVmanAvatarTtsOptions {
  provider?: string;
  voice?: string;
  // 回答要唸的語言（zh、en、nan…）。nan 且專案開了台語分流時改用台語引擎。
  language?: string;
}

export interface OpenVmanAvatarOptions {
  assetsBaseUrl?: string;
  // pushPcm 每段話開頭先扣住的毫秒數（預設 150），讓嘴型模型拿到足夠的音訊；
  // 0 表示收到就播。
  audioLeadMs?: number;
  // 宿主自行播放音訊時，可用 silent 只驅動嘴型。
  audioOutput?: OpenVmanAvatarAudioOutput;
  // 預設 true：人物與播放程式存在瀏覽器裡，之後開頁面不再下載，伺服器暫時連不上也顯示得出來。
  cacheAssets?: boolean;
  characterId?: string;
  container?: HTMLElement;
  // 設定後 ask() 以 embed key 驗證，未設定則沿用同源 session cookie。
  embedKey?: string;
  // 這個網站願意用的新引擎。沒寫就一律原版，後台替人物選了別的引擎也一樣。
  engines?: OpenVmanAvatarEngine[];
  height?: string;
  // 指定後每次 ask() 都帶 language：整場對話一律用這個語言回答，知識也只查這個語言。
  // greet() 也用它挑開場白。
  language?: OpenVmanAvatarLanguage;
  personaId?: string;
  position?: "bottom-left" | "bottom-right";
  projectId?: string;
  tts?: OpenVmanAvatarTtsOptions;
  width?: string;
  zIndex?: number;
}

export interface OpenVmanAvatarEventMap {
  destroyed: { type: "destroyed" };
  error: {
    code: string;
    message: string;
    recoverable?: boolean;
    paused?: boolean;
    readyState?: number;
    retryAfterSeconds?: number;
    type: "error";
  };
  // recording 是麥克風真的打開之後才發；使用者還在看權限視窗時不算。
  listening: { state: OpenVmanAvatarListeningState; type: "listening" };
  ready: { type: "ready" };
  // sessionId／traceId 讓宿主頁面把這一輪對到 openVman 後端的對話紀錄與 log；後端沒給時為空字串。
  reply: { text: string; type: "reply"; sessionId: string; traceId: string };
  // 串流回答每到一句派送一次，index 從 0 起算；整段回答以 reply 為準。
  sentence: { index: number; text: string; type: "sentence" };
  speaking: { state: "start" | "stop"; type: "speaking" };
}

export type OpenVmanAvatarEventHandler<T extends OpenVmanAvatarEventType> = (
  event: OpenVmanAvatarEventMap[T],
) => void;

export interface OpenVmanAvatarInstance {
  ask(text: string): Promise<string>;
  /** True when this init downloaded nothing (every file came from the browser's cache). */
  readonly assetsFromCache: boolean;
  /**
   * True while the character video is loaded but the browser refused to start it
   * (iOS Low Power Mode, no interaction yet). It starts on the next tap or key
   * press anywhere on the page; an `error` event with `AUTOPLAY_BLOCKED` is sent
   * to every `error` handler while this is true.
   */
  readonly videoAwaitingGesture: boolean;
  destroy(): void;
  /**
   * 念出這個人設在 `language` 下設定的開場白（字幕、語音、嘴形），不進對話、不呼叫模型。
   * 沒設 `language` 會丟錯；這個語言沒有開場白時什麼都不做。
   */
  greet(): Promise<void>;
  interrupt(): void;
  /**
   * Records one question from the microphone and resolves with its text, ready
   * for ask(). Call it directly from a click or tap; it stops the avatar's
   * current answer first. Ends on stopListening() or after maxSeconds. Resolves
   * "" when cancelled. Website-trial keys only.
   */
  listen(options?: OpenVmanAvatarListenOptions): Promise<string>;
  /** True from listen() until its text or error is ready. */
  readonly listening: boolean;
  /** Ends the recording and lets the pending listen() resolve with the text. */
  stopListening(): void;
  /** Throws the recording away; the pending listen() resolves with "". */
  cancelListening(): void;
  off<T extends OpenVmanAvatarEventType>(
    type: T,
    handler: OpenVmanAvatarEventHandler<T>,
  ): void;
  on<T extends OpenVmanAvatarEventType>(
    type: T,
    handler: OpenVmanAvatarEventHandler<T>,
  ): void;
  playAudio(source: Blob | ArrayBuffer): Promise<void>;
  pushPcm(chunk: Int16Array): Promise<void>;
  /** Call directly from a user gesture to rebuild the speaker AudioContext. */
  rebuildAudio(): Promise<void>;
}

export interface OpenVmanAvatarCharacter {
  charId: string;
  label: string;
}

export interface OpenVmanAvatarGlobal {
  init(options: OpenVmanAvatarOptions): Promise<OpenVmanAvatarInstance>;
  listCharacters(): Promise<OpenVmanAvatarCharacter[]>;
  /**
   * Removes the runtime and character files stored in this site's Cache Storage;
   * the next init() downloads them again. Resolves false when nothing was stored.
   */
  clearAssetCache(): Promise<boolean>;
  readonly resourceBaseUrl: string;
}
