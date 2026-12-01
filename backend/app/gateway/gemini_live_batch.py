"""Transcribe one whole clip through one Gemini Live session.

整段音訊一次送完（不照實際時間慢慢送），關掉伺服器 VAD，用 activityStart／activityEnd
框住整段，所以一定只算一段話。每個請求開一條新 session：沿用或預熱只省連線與 setup（2026-11-30
在 dev 連跑 30 次，中位數 0.12 秒），但閒置的 session 50–60 秒就被斷線，每條待命連線每小時要
重連約 80 次，不值得。

時間幾乎都花在送完音訊之後：約 0.3 秒加上每秒音訊 0.27 秒，靜音也照算（2026-11-30 實測：尾巴
多 2 秒靜音慢 0.57 秒，分塊大小沒有影響）。前台 VAD 前後各留 0.8／1.4 秒、kiosk 等 2 秒靜音才
送，所以送出前先切掉頭尾不是講話的部分；句中停頓不動。

判定收完（實測 2026-10-30）：

- 有講話：定稿 inputTranscription → generationComplete → ACTIVITY_END。收到
  generationComplete 就結束。
- 靜音或雜訊：沒有定稿，也沒有 generationComplete，只有 ACTIVITY_END。再等一小段確認
  沒有定稿跟在後面，回空字串。
- 上游一直不回：這裡不另外計時，由 transcribe() 的單站預算取消，連線跟著關掉。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field

import httpx
import numpy as np
import websockets

from app.gateway import gemini_transcription as gemini

# 開頭沒留白時 Live 會聽錯（「hours in the morning」變「in Timmins」）。前導 0.1、0.3、
# 0.5 秒全對，0.2 秒反而錯一句，取 0.3 留餘裕；有 activityEnd 收尾，後面不必補靜音。
_LEAD_SILENCE_SECONDS = 0.3
_CHUNK_BYTES = 3200  # 100 ms
_SETTLE_SECONDS = 0.5
_MAX_MESSAGE_BYTES = 4 * 1024 * 1024
# Live 用關閉碼回報伺服器端失敗；換算成 5xx，斷路器才會把它算進連續失敗。
_SERVER_SIDE_CLOSE_CODES = frozenset({1011, 1012, 1013})
_CJK = re.compile(r"[　-鿿＀-￯]")

# 切靜音：20 ms 一格算音量，門檻是底噪往上「與最大聲差距的 30%」，最多高出底噪 10 dB（錄音
# 很乾淨時門檻才不會跟著最大聲升高）。最大聲與底噪差不到 12 dB 分不出哪裡在講話，就整段照送。
# 頭尾各留 0.6 秒：開頭或結尾那個字比最大聲小 20～30 dB 時，輕的音節跟環境音一樣大，光看音量
# 分不出來；原本留 0.25／0.35 秒會切進真話 0.23～0.34 秒（2026-12-01 重現），0.6 秒全部留住，
# 每句只少省約 0.16 秒。
_TRIM_FRAME_SAMPLES = 320
_TRIM_KEEP_BEFORE_SECONDS = 0.6
_TRIM_KEEP_AFTER_SECONDS = 0.6
_TRIM_MIN_SPAN_DB = 12.0
_TRIM_THRESHOLD_FRACTION = 0.3
_TRIM_MAX_ABOVE_FLOOR_DB = 10.0


class GeminiLiveBatchError(RuntimeError):
    """Gemini refused or dropped the session; ``status_code`` feeds the breaker."""

    def __init__(self, message: str, status_code: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class LiveBatchResult:
    text: str
    finals: tuple[str, ...]
    # generation_complete、activity_end（靜音）、closed：用哪個訊號判定收完。
    completed_by: str
    # 各段耗時與切掉的靜音秒數，寫進 log 才看得出慢在連線還是在雲端處理。
    timings: dict[str, float] = field(default_factory=dict)


def trim_silence(pcm: bytes) -> tuple[bytes, float, float]:
    """Cut the non-speech lead and tail; return the clip and seconds cut at each end."""
    samples = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2")
    frames = len(samples) // _TRIM_FRAME_SAMPLES
    if frames < 3:
        return pcm, 0.0, 0.0
    blocks = samples[: frames * _TRIM_FRAME_SAMPLES].astype(np.float64)
    blocks = blocks.reshape(frames, _TRIM_FRAME_SAMPLES)
    # 至少 1（int16 的最小刻度），純零靜音才不會變成 -inf。
    level = 20 * np.log10(np.maximum(np.sqrt(np.mean(blocks**2, axis=1)), 1.0))
    floor, peak = np.percentile(level, 10), np.percentile(level, 95)
    if peak - floor < _TRIM_MIN_SPAN_DB:
        return pcm, 0.0, 0.0
    above_floor = min(_TRIM_THRESHOLD_FRACTION * (peak - floor), _TRIM_MAX_ABOVE_FLOOR_DB)
    voiced = np.flatnonzero(level > floor + above_floor)
    rate = gemini.SAMPLE_RATE
    start = max(0, int(voiced[0]) * _TRIM_FRAME_SAMPLES - int(rate * _TRIM_KEEP_BEFORE_SECONDS))
    end = min(
        len(samples),
        (int(voiced[-1]) + 1) * _TRIM_FRAME_SAMPLES + int(rate * _TRIM_KEEP_AFTER_SECONDS),
    )
    return pcm[start * 2:end * 2], start / rate, (len(samples) - end) / rate


def _join_finals(finals: list[str]) -> str:
    joined = ""
    for text in map(gemini.tidy_transcript, finals):
        if joined and not (_CJK.match(joined[-1]) and _CJK.match(text[0])):
            joined += " "
        joined += text
    return joined


async def _collect_finals(upstream) -> tuple[list[str], str]:
    finals: list[str] = []
    activity_ended = False
    while True:
        try:
            raw = await asyncio.wait_for(
                upstream.recv(), _SETTLE_SECONDS if activity_ended else None,
            )
        except TimeoutError:
            return finals, "activity_end"
        except websockets.ConnectionClosed:
            # 定稿已經到手：斷線不影響結果；還沒拿到才算失敗，交給外層分類。
            if finals:
                return finals, "closed"
            raise
        event = gemini.parse_live_message(raw)
        if text := event.final.strip():
            finals.append(text)
        if event.generation_complete:
            return finals, "generation_complete"
        if event.voice_activity == "ACTIVITY_END":
            activity_ended = True


async def transcribe_pcm(
    pcm: bytes, *,
    api_key: str,
    transcription: dict,
    connect_timeout: float,
) -> LiveBatchResult:
    """Send 16 kHz mono PCM16 through a fresh session and return its joined finals."""
    started = time.perf_counter()
    timings = {"audio_seconds": round(len(pcm) / 2 / gemini.SAMPLE_RATE, 2)}
    # 長音檔（上限 5 分鐘）算音量要幾十毫秒，不佔事件迴圈。
    speech, timings["trimmed_lead"], timings["trimmed_tail"] = await asyncio.to_thread(trim_silence, pcm)
    padded = b"\0\0" * int(gemini.SAMPLE_RATE * _LEAD_SILENCE_SECONDS) + speech

    def mark(name: str) -> None:
        timings[name] = round(time.perf_counter() - started, 3)

    try:
        async with websockets.connect(
            gemini.GEMINI_LIVE_URL,
            additional_headers={"x-goog-api-key": api_key},
            max_size=_MAX_MESSAGE_BYTES,
            open_timeout=connect_timeout,
        ) as upstream:
            mark("connected")
            await upstream.send(gemini.setup_message(transcription, manual_activity=True))
            if not gemini.parse_setup_reply(await upstream.recv()):
                raise GeminiLiveBatchError("Gemini Live setup rejected")
            mark("setup")
            await upstream.send(gemini.ACTIVITY_START)
            for start in range(0, len(padded), _CHUNK_BYTES):
                await upstream.send(gemini.audio_message(padded[start:start + _CHUNK_BYTES]))
            await upstream.send(gemini.ACTIVITY_END)
            mark("sent")
            finals, completed_by = await _collect_finals(upstream)
            mark("done")
    # 下面全部 from None：握手請求帶著金鑰，不把它掛在例外鏈上。
    except TimeoutError:
        raise httpx.ConnectTimeout("Gemini Live connect timed out") from None
    except websockets.InvalidStatus as exc:
        status = exc.response.status_code
        raise GeminiLiveBatchError(f"Gemini Live rejected the connection (HTTP {status})", status) from None
    except websockets.ConnectionClosed as exc:
        code = exc.rcvd.code if exc.rcvd is not None else 1006
        raise GeminiLiveBatchError(
            f"Gemini Live closed before a transcript (code {code})",
            503 if code in _SERVER_SIDE_CLOSE_CODES else 0,
        ) from None
    except OSError as exc:
        raise httpx.ConnectError(f"Gemini Live unreachable ({type(exc).__name__})") from None
    return LiveBatchResult(_join_finals(finals), tuple(finals), completed_by, timings)
