export type OpenVmanAvatarErrorCode =
  | "AUDIO_PLAYBACK_FAILED"
  | "AUDIO_STALLED"
  | "AUTOPLAY_BLOCKED"
  | "CHAT_FAILED"
  | "DOM_CONFLICT"
  | "INSTANCE_EXISTS"
  | "INVALID_OPTIONS"
  | "LISTEN_FAILED"
  | "MICROPHONE_BLOCKED"
  | "MICROPHONE_UNAVAILABLE"
  | "NO_SPEECH"
  | "RATE_LIMITED"
  | "RESOURCE_LOAD_FAILED"
  | "RUNTIME_DISPOSED"
  | "SPEECH_FAILED"
  | "UNAUTHORIZED"
  | "VIDEO_STALLED"
  | "WEBGL_CONTEXT_LOST";

export class OpenVmanAvatarError extends Error {
  readonly code: OpenVmanAvatarErrorCode;
  // 只有 RATE_LIMITED 會帶值，來自後端 Retry-After。
  readonly retryAfterSeconds?: number;

  constructor(
    code: OpenVmanAvatarErrorCode,
    message: string,
    retryAfterSeconds?: number,
  ) {
    super(message);
    this.name = "OpenVmanAvatarError";
    this.code = code;
    if (retryAfterSeconds !== undefined) {
      this.retryAfterSeconds = retryAfterSeconds;
    }
  }
}
