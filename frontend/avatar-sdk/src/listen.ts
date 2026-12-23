import { suffixFor } from "../../shared/speech/asr/engines";
import { httpError, retryAfterHeader } from "./chat";
import { OpenVmanAvatarError } from "./errors";
import type { OpenVmanAvatarListenOptions, OpenVmanAvatarListeningState } from "./types";

const DEFAULT_MAX_SECONDS = 30;
const LONGEST_MAX_SECONDS = 120;
const UPLOAD_TIMEOUT_MS = 60_000;
const STOP_TIMEOUT_MS = 3_000;
const PREFERRED_TYPE = "audio/webm;codecs=opus";

interface Turn {
  recorder: MediaRecorder | null;
  upload: AbortController;
  stopped: boolean;
  /** Gives up when the browser never reports the end of the recording. */
  expire: () => void;
  /** Settles the wait for the microphone or the recording when the turn is cancelled. */
  cancel: () => void;
  cancelled: Promise<null>;
}

/**
 * Records one spoken question and turns it into text.
 *
 * 錯誤的 message 都是可以直接顯示的中文：伺服器回的 detail，或這裡寫好的麥克風說明。
 */
export class AvatarListener {
  private turn: Turn | null = null;

  constructor(
    private readonly resourceBaseUrl: string,
    private readonly embedKey: string | undefined,
    private readonly onState: (state: OpenVmanAvatarListeningState) => void,
  ) {}

  get active(): boolean {
    return this.turn !== null;
  }

  /** Resolves with the words, or "" when the turn was cancelled. */
  async listen(options: OpenVmanAvatarListenOptions = {}): Promise<string> {
    const embedKey = this.embedKey;
    if (!embedKey) {
      throw new OpenVmanAvatarError("INVALID_OPTIONS", "listen() needs the embedKey option.");
    }
    const maxSeconds = options.maxSeconds ?? DEFAULT_MAX_SECONDS;
    if (!Number.isFinite(maxSeconds) || maxSeconds <= 0 || maxSeconds > LONGEST_MAX_SECONDS) {
      throw new OpenVmanAvatarError(
        "INVALID_OPTIONS",
        `maxSeconds must be a number above 0 and at most ${LONGEST_MAX_SECONDS}.`,
      );
    }
    this.cancel();
    let cancel = () => {};
    const cancelled = new Promise<null>((resolve) => { cancel = () => resolve(null); });
    const turn: Turn = {
      recorder: null, upload: new AbortController(), stopped: false, cancel, cancelled,
      expire: () => {},
    };
    this.turn = turn;
    try {
      const clip = await this.record(turn, maxSeconds);
      if (!clip || this.turn !== turn) return "";
      if (!clip.size) throw new OpenVmanAvatarError("NO_SPEECH", "沒有錄到聲音，請再說一次。");
      this.onState("transcribing");
      const text = await this.transcribe(clip, embedKey, turn.upload);
      return this.turn === turn ? text : "";
    } catch (error) {
      if (this.turn !== turn) return "";
      throw error;
    } finally {
      if (this.turn === turn) {
        this.turn = null;
        this.onState("stop");
      }
    }
  }

  /** Ends the recording and sends it. Before the microphone has opened, this cancels. */
  stop(): void {
    const turn = this.turn;
    if (!turn || turn.stopped) return;
    if (!turn.recorder) {
      // 使用者還在看權限視窗就放開了：沒有錄到任何東西。
      this.cancel();
      return;
    }
    turn.stopped = true;
    turn.expire();
    if (turn.recorder.state !== "inactive") turn.recorder.stop();
  }

  cancel(): void {
    const turn = this.turn;
    if (!turn) return;
    this.turn = null;
    turn.upload.abort();
    turn.cancel();
    this.onState("stop");
  }

  private async record(turn: Turn, maxSeconds: number): Promise<Blob | null> {
    if (typeof MediaRecorder === "undefined" || !navigator.mediaDevices?.getUserMedia) {
      throw new OpenVmanAvatarError(
        "MICROPHONE_UNAVAILABLE", "這個瀏覽器不能錄音，請改用打字。",
      );
    }
    const opening = navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    let stream: MediaStream | null;
    try {
      stream = await Promise.race([opening, turn.cancelled]);
    } catch (error) {
      throw microphoneError(error);
    }
    if (!stream || this.turn !== turn) {
      // 取消之後使用者才按「允許」：麥克風一打開就要關掉，不然錄音燈會一直亮著。
      opening.then(release, () => {});
      return null;
    }

    let timer: number | undefined;
    let stopTimer: number | undefined;
    try {
      // iOS 26 錄 mp4 會漏掉後半段，webm 正常（WebKit bug 299164），所以能錄 webm 就用 webm；
      // 較舊的 iPhone 不支援，用瀏覽器預設的 mp4，伺服器都收。語音 64 kbps 就夠，上傳比較快。
      const recorder = new MediaRecorder(stream, {
        ...(MediaRecorder.isTypeSupported?.(PREFERRED_TYPE) ? { mimeType: PREFERRED_TYPE } : {}),
        audioBitsPerSecond: 64_000,
      });
      const chunks: Blob[] = [];
      const finished = new Promise<Blob>((resolve, reject) => {
        recorder.ondataavailable = ({ data }) => { if (data?.size) chunks.push(data); };
        recorder.onstop = () => resolve(new Blob(chunks, { type: recorder.mimeType }));
        const broken = () => reject(new OpenVmanAvatarError(
          "MICROPHONE_UNAVAILABLE", "錄音中斷了，請再試一次。",
        ));
        recorder.onerror = broken;
        turn.expire = () => { stopTimer = window.setTimeout(broken, STOP_TIMEOUT_MS); };
      });
      recorder.start();
      turn.recorder = recorder;
      this.onState("recording");
      timer = window.setTimeout(() => this.stop(), maxSeconds * 1000);
      return await Promise.race([finished, turn.cancelled]);
    } catch (error) {
      throw error instanceof OpenVmanAvatarError ? error : microphoneError(error);
    } finally {
      window.clearTimeout(timer);
      window.clearTimeout(stopTimer);
      // 先關麥克風再上傳：iPhone 開著麥克風時，回答的聲音會變小或從聽筒出來。
      release(stream);
    }
  }

  private async transcribe(
    clip: Blob, embedKey: string, upload: AbortController,
  ): Promise<string> {
    const form = new FormData();
    form.append("file", clip, `speech${suffixFor(clip.type)}`);
    const timer = window.setTimeout(() => upload.abort(), UPLOAD_TIMEOUT_MS);
    try {
      const response = await fetch(`${this.resourceBaseUrl}/api/v1/trial/speech`, {
        body: form,
        credentials: "omit",
        headers: { "X-Embed-Key": embedKey },
        method: "POST",
        signal: upload.signal,
      });
      const body = await response.json().catch(() => null) as
        { code?: unknown; detail?: unknown; text?: unknown } | null;
      if (response.ok && typeof body?.text === "string" && body.text) return body.text;
      const message = typeof body?.detail === "string" ? body.detail : FAILED;
      if (body?.code === "NO_SPEECH") throw new OpenVmanAvatarError("NO_SPEECH", message);
      // 到期是 410；ask() 遇到到期時也是 UNAUTHORIZED，頁面用同一套處理。
      const status = response.status === 410 ? 401 : response.status;
      throw httpError(status, "LISTEN_FAILED", retryAfterHeader(response), message);
    } catch (error) {
      throw error instanceof OpenVmanAvatarError
        ? error
        : new OpenVmanAvatarError("LISTEN_FAILED", FAILED);
    } finally {
      window.clearTimeout(timer);
    }
  }
}

const FAILED = "語音辨識暫時無法使用，請稍後再試或改用打字。";

function release(stream: MediaStream): void {
  for (const track of stream.getTracks()) track.stop();
}

function microphoneError(error: unknown): OpenVmanAvatarError {
  const name = (error as Error | null)?.name;
  return name === "NotAllowedError" || name === "SecurityError"
    ? new OpenVmanAvatarError(
      "MICROPHONE_BLOCKED", "沒有麥克風權限，請在瀏覽器設定允許這個網站使用麥克風，或改用打字。",
    )
    : new OpenVmanAvatarError(
      "MICROPHONE_UNAVAILABLE", "無法使用麥克風，請確認裝置有麥克風，或改用打字。",
    );
}
