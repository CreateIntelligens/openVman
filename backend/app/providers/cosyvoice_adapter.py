"""CosyVoice3 adapter for TTS routing (臺灣台語).

Talks to the CastAgent-compatible ``/v1/*`` surface exposed by the CosyVoice3
service.  Same request shape as the VoxCPM360 gateway, but the endpoints live
directly under ``/v1`` instead of ``/api/v1/tts``.

輸入華語中文即可，繁簡字形轉換由服務端完成；串流端點的自訂 JSON-line 格式
與本服務的 PCM 串流不相容，故只走同步合成。

引擎偶爾念到一半就停、照樣回 200，所以長文先切段逐段送，太短的那段換種子重念，
仍然太短就當作這一站失敗，由備援念完整句。
"""

from __future__ import annotations

import logging
from time import monotonic
from urllib.parse import unquote

import httpx

from app.config import TTSRouterConfig
from app.providers.base import NormalizedTTSResult, SynthesizeRequest
from app.providers.cosyvoice_segments import (
    join_mp3,
    shortest_plausible_seconds,
    split_segments,
    spoken_units,
)
from app.tts_hanji import HanjiConverter
from app.upstream_guard import (
    knob,
    describe_error,
    exempt,
    host_of,
    tts_http_timeout,
    tts_node_seconds,
)

logger = logging.getLogger("provider.cosyvoice")

COSYVOICE_PROVIDER_NAME = "cosyvoice"
# 無 TTS_COSYVOICE_DEFAULT_VOICE 時的保底語音：Hayley（青年女聲），與 IndexTTS 的
# hayley 同一位。台語自動切到 CosyVoice 時沒指定聲音就用它（VH-384）。
COSYVOICE_DEFAULT_VOICE = "young-female-02"
# 服務端以 ffmpeg 轉 mp3 後回傳；此值只作為 cache metadata。
COSYVOICE_SAMPLE_RATE = 24000
COSYVOICE_CONTENT_TYPE = "audio/mpeg"
# 逾時依整段文字的長度計算（upstream_guard.tts_node_seconds），各段與重念共用。
#: 一段念一半時最多再念幾次；每次都是新的亂數種子，同一個種子會念出一樣的結果。
MAX_TRUNCATED_RETRIES = 2


class CosyVoiceAdapter:
    """Synthesize speech via CosyVoice3 (HTTP) and return a NormalizedTTSResult."""

    def __init__(self, config: TTSRouterConfig) -> None:
        base_url = (
            config.tts_cosyvoice_url.rstrip("/")
            if config.tts_cosyvoice_url
            else ""
        )
        self._base_url = base_url
        self._url = f"{base_url}/synthesize" if base_url else ""
        self._default_voice = (
            config.tts_cosyvoice_default_voice or COSYVOICE_DEFAULT_VOICE
        )
        self._headers = _auth_headers(config.tts_cosyvoice_api_key)
        self._hanji = HanjiConverter(config)
        self._hanji_version = getattr(config, "tts_cosyvoice_hanji_version", "v1")
        self._config = config
        self._host = host_of(base_url)
        self._client = httpx.Client(
            timeout=tts_http_timeout(config, knob(config, "tts_node_max_seconds")),
        )

    @property
    def host(self) -> str:
        return self._host

    @property
    def default_voice(self) -> str:
        """The voice used when a request carries none."""
        return self._default_voice

    @property
    def provider_name(self) -> str:
        return COSYVOICE_PROVIDER_NAME

    @property
    def enabled(self) -> bool:
        return bool(self._url)

    def _build_payload(self, request: SynthesizeRequest) -> dict[str, object]:
        payload: dict[str, object] = {
            "text": request.text,
            "voice_id": request.voice_hint or self._default_voice,
            "format": "mp3",
        }
        if request.taiwanese_ready:
            payload["annotate"] = "none"
        elif self._hanji.enabled:
            try:
                payload["text"] = self._hanji.convert(
                    request.text, self._hanji_version,
                )
            except (httpx.HTTPError, RuntimeError) as exc:
                raise exempt(
                    CosyVoiceHTTPError(503, "Taiwanese word table unavailable"),
                ) from exc
            # 已依引擎設定選表，上游不能再套自己的預設表。
            payload["annotate"] = "none"
        return payload

    def synthesize(self, request: SynthesizeRequest) -> NormalizedTTSResult:
        """POST to /v1/synthesize on the CosyVoice3 service."""
        if not self._url:
            raise RuntimeError("CosyVoice URL is not configured")

        payload = self._build_payload(request)
        budget = request.timeout_seconds or tts_node_seconds(
            self._config, len(request.text),
        )
        t0 = monotonic()
        deadline = t0 + budget
        retries = 0
        responses: list[httpx.Response] = []
        for segment in split_segments(str(payload["text"])):
            response, attempts = self._read_segment({**payload, "text": segment}, deadline)
            retries += attempts
            responses.append(response)
        latency_ms = (monotonic() - t0) * 1000

        first = responses[0]
        return NormalizedTTSResult(
            audio_bytes=join_mp3([response.content for response in responses]),
            content_type=first.headers.get("content-type", COSYVOICE_CONTENT_TYPE),
            sample_rate=COSYVOICE_SAMPLE_RATE,
            provider=COSYVOICE_PROVIDER_NAME,
            route_kind="provider",
            route_target=COSYVOICE_PROVIDER_NAME,
            latency_ms=round(latency_ms, 2),
            raw_metadata={
                "voice_id": payload["voice_id"],
                "status_code": first.status_code,
                # 服務端回報實際使用的模型版本、轉出的台文，以及仍會念錯
                # 的字；發音有問題時用來分辨是漢字轉換錯還是模型念錯。
                # 非 ASCII 的標頭值由服務端 percent-encode。
                "model_version": first.headers.get("X-Model-Version", ""),
                "spoken_text": _joined_header(responses, "X-Spoken-Text"),
                "unfixable": _joined_header(responses, "X-Unfixable"),
                "truncated_retries": retries,
            },
        )

    def _read_segment(
        self, payload: dict[str, object], deadline: float,
    ) -> tuple[httpx.Response, int]:
        """Synthesize one segment, again when the engine stopped halfway."""
        text = str(payload["text"])
        shortest = shortest_plausible_seconds(text)
        for attempt in range(MAX_TRUNCATED_RETRIES + 1):
            started = monotonic()
            if started >= deadline:
                # 外層已經換下一家了，後面的段落不要再佔用引擎。
                raise CosyVoiceHTTPError(504, "time budget used up")
            response = self._post(payload, deadline - started)
            took = monotonic() - started
            seconds = _duration_seconds(response)
            if response.content and (seconds is None or seconds >= shortest):
                return response, attempt
            # 不記文字內容；用真實流量校正門檻時只需要字數與秒數。
            logger.warning(
                "cosyvoice_truncated units=%d seconds=%.2f shortest=%.2f attempt=%d seed=%s",
                spoken_units(text), seconds or 0.0, shortest, attempt + 1,
                response.headers.get("X-Seed", ""),
            )
            if monotonic() + took > deadline:
                break
        # 引擎本身沒壞，不要因此讓它進入冷卻；這一句換別的引擎念。
        raise exempt(CosyVoiceHTTPError(502, "audio stopped before the end of the text"))

    def _post(self, payload: dict[str, object], seconds: float) -> httpx.Response:
        try:
            response = self._client.post(
                self._url,
                json=payload,
                headers=self._headers,
                timeout=tts_http_timeout(self._config, max(seconds, 0.05)),
            )
        except httpx.RequestError as exc:
            raise CosyVoiceHTTPError(
                status_code=503,
                detail=f"Request failed: {describe_error(exc)}",
            ) from exc
        if response.status_code >= 400:
            raise CosyVoiceHTTPError(
                status_code=response.status_code,
                detail=response.text[:500],
            )
        return response


def _duration_seconds(response: httpx.Response) -> float | None:
    """The engine's own measurement; ``None`` when it does not report one."""
    try:
        return float(response.headers["X-Duration-Sec"])
    except (KeyError, ValueError):
        return None


def _joined_header(responses: list[httpx.Response], name: str) -> str:
    return "".join(unquote(response.headers.get(name, "")) for response in responses)


def _auth_headers(api_key: str) -> dict[str, str]:
    # 上游留空即不驗證；這裡同樣留空就不送 Authorization。
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


class CosyVoiceHTTPError(Exception):
    """Raised when CosyVoice3 returns an HTTP error."""

    def __init__(self, status_code: int, detail: str = "") -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"CosyVoice HTTP {status_code}: {detail}")
