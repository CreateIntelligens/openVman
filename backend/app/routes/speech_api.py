"""Speech API for colleagues' programs: OpenAI-shaped, rate-limited, nothing kept.

跟對話用的 /api/v1/asr/transcribe、/v1/audio/speech 分開，因為要的正好相反：這裡可疑的
段落照回、不換引擎、不判斷語言、不進快取，而且全部加起來有同時數上限，免得批次工作
把正式站對話用的 GPU 占滿。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from pydantic import BaseModel, Field

from app import voice_policy
from app.auth import voice_access
from app.auth.dependencies import CurrentAccount, get_current_account
from app.auth.runtime import AuthRuntime, get_auth_runtime
from app.auth.speech_service import SPEECH_API_PREFIX
from app.client_disconnect import wait_for_client_disconnect
from app.config import get_tts_config
from app.gateway import ingestion_audio
from app.providers.base import SynthesizeRequest
from app.providers.cosyvoice_adapter import COSYVOICE_PROVIDER_NAME
from app.providers.voxcpm_adapter import VOXCPM_PROVIDER_NAME
from app.routes import asr as asr_routes
from app.routes import tts as tts_routes
from app.speech_slots import (
    RETRY_AFTER_SECONDS,
    CallerGone,
    LimiterUnavailable,
    QueueFull,
    speech_slot,
)
from app.tts_spoken_text import spoken_text
from app.upstream_guard import (
    as_batch_client,
    clip_seconds,
    current_request_id,
)
from app.usage_ledger_client import usage_scope_for
from app.utils.upload import (
    UploadLimitError,
    as_http_exception,
    cleanup_temp_path,
)

# 用 upstream_attempt 的 logger：backend 的 root logger 沒有 handler，INFO 會被丟掉。
_result_logger = logging.getLogger("upstream_attempt")
router = APIRouter(prefix=SPEECH_API_PREFIX, tags=["Speech API"])

_CLIENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# 只開自架引擎，值是它原生的輸出格式。Edge、Gemini 會把文字送出公司，不從這裡走。
SPEECH_ENGINES = {
    tts_routes.INDEXTTS_PROVIDER: "wav",
    VOXCPM_PROVIDER_NAME: "mp3",
    COSYVOICE_PROVIDER_NAME: "mp3",
}
_CLIENT_CLOSED_REQUEST = 499

_COMMON_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"description": "缺 X-Client，或參數不支援"},
    403: {"description": "這個帳號不能用指定的引擎或聲音"},
    429: {"description": "排隊的人太多或等太久，依 Retry-After 重試"},
    502: {"description": "指定的引擎失敗，不換別家"},
    503: {"description": "引擎沒有設定，或計算同時數的 Redis 不通"},
}


def speech_client(
    x_client: Annotated[
        str | None,
        Header(description="呼叫端的程式名稱，例如 meeting-worker。只用來記錄與統計"),
    ] = None,
) -> str:
    name = (x_client or "").strip()
    if not _CLIENT_NAME.fullmatch(name):
        raise HTTPException(
            status_code=400,
            detail=(
                "請帶標頭 X-Client，值是你的程式名稱，例如 X-Client: meeting-worker"
                "（英數字與 . _ -，最多 64 字）"
            ),
        )
    return name


@dataclass(slots=True)
class _Call:
    """What gets logged about one request; never the audio, text or vocabulary."""

    client: str
    endpoint: str
    engine: str
    username: str
    amount: dict[str, Any] = field(default_factory=dict)
    waited: float = 0.0


@asynccontextmanager
async def _tracked(call: _Call) -> AsyncIterator[None]:
    """Mark upstream work as batch traffic and write one log line at the end."""
    started = monotonic()
    status = 200
    try:
        with as_batch_client(call.client):
            yield
    except HTTPException as exc:
        status = exc.status_code
        raise
    except BaseException:
        status = 500
        raise
    finally:
        _result_logger.info(json.dumps({
            "event": "speech_api",
            "client": call.client,
            "username": call.username,
            "endpoint": call.endpoint,
            "engine": call.engine,
            "status": status,
            **call.amount,
            "waited_ms": round(call.waited * 1000),
            "elapsed_ms": round((monotonic() - started) * 1000),
            "request_id": current_request_id(),
        }, ensure_ascii=False))


@asynccontextmanager
async def _slot(request: Request, call: _Call) -> AsyncIterator[None]:
    cfg = get_tts_config()
    disconnected = asyncio.create_task(wait_for_client_disconnect(request))
    try:
        async with speech_slot(
            limit=cfg.speech_api_max_concurrent,
            wait_seconds=cfg.speech_api_queue_seconds,
            gone=disconnected.done,
        ) as waited:
            call.waited = waited
            yield
    except QueueFull as exc:
        raise HTTPException(
            status_code=429,
            detail="目前排隊的語音請求太多，請稍後再試",
            headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
        ) from exc
    except LimiterUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="語音 API 暫時無法使用，請稍後再試",
            headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
        ) from exc
    except CallerGone as exc:
        raise HTTPException(
            status_code=_CLIENT_CLOSED_REQUEST, detail="呼叫端已斷線",
        ) from exc
    finally:
        disconnected.cancel()


def _require_choice(value: str, allowed: tuple[str, ...], name: str) -> None:
    if value not in allowed:
        raise HTTPException(
            status_code=400, detail=f"{name} 只支援 {'、'.join(allowed)}",
        )


def _require_asr_engine(
    runtime: AuthRuntime, current: CurrentAccount, engine: str,
) -> None:
    scope = voice_policy.batch_asr_scope(
        runtime, current.user, None, embed=current.embed_key is not None,
    )
    if engine not in scope.explicit:
        raise HTTPException(status_code=403, detail=f"這個帳號不能使用 {engine}")
    if engine not in ingestion_audio.configured_providers():
        raise HTTPException(status_code=503, detail=f"{engine} 尚未設定")


class Transcription(BaseModel):
    """``json`` 只有 ``text``；其餘是 ``verbose_json`` 才有的欄位。"""

    text: str
    model: str | None = None
    duration: float | None = None
    suspect: bool | None = None
    reasons: list[str] | None = None
    avg_logprob: float | None = None
    compression_ratio: float | None = None


@router.post(
    "/audio/transcriptions",
    response_model=Transcription,
    response_model_exclude_unset=True,
    responses={
        **_COMMON_RESPONSES,
        413: {"description": "音檔超過 ASR_MAX_UPLOAD_BYTES 或 ASR_MAX_DURATION_SECONDS"},
        415: {"description": "讀不出音訊"},
    },
    summary="語音轉文字（OpenAI 格式）",
)
async def create_transcription(
    request: Request,
    client: Annotated[str, Depends(speech_client)],
    current: Annotated[CurrentAccount, Depends(get_current_account)],
    runtime: Annotated[AuthRuntime, Depends(get_auth_runtime)],
    file: Annotated[UploadFile, File(description="音檔（wav、mp3、flac、m4a、ogg、webm）")],
    model: Annotated[str, Form(
        description="breeze，或 gemini-live-batch（會把錄音送到 Google，要明確指定才用）",
    )] = "breeze",
    prompt: Annotated[str, Form(
        max_length=4096,
        description="這次請求的詞彙表，用頓號或逗號分隔。Breeze 只吃前 223 個 token",
    )] = "",
    response_format: Annotated[str, Form(
        description="json 只回 text；verbose_json 另回引擎的判斷。沒有時間點，所以不含 segments",
    )] = "json",
) -> Transcription:
    _require_choice(model, ingestion_audio.SINGLE_ENGINES, "model")
    _require_choice(response_format, ("json", "verbose_json"), "response_format")
    call = _Call(client, "transcriptions", model, current.user.username)
    tmp_path: str | None = None
    async with _tracked(call):
        try:
            _require_asr_engine(runtime, current, model)
            tmp_path = await asr_routes._persist_asr_clip(file, get_tts_config())
            seconds = clip_seconds() or 0.0
            call.amount["audio_seconds"] = round(seconds, 2)
            async with _slot(request, call):
                started = monotonic()
                try:
                    result = await ingestion_audio.transcribe_with(
                        model, tmp_path, prompt=prompt, audio_seconds=seconds,
                    )
                    # 在這裡就組好：引擎回了奇怪的型別也算它失敗，不能先記成功再回 500。
                    transcription = _transcription(result, model, seconds, response_format)
                except Exception as exc:
                    raise HTTPException(
                        status_code=502, detail=f"{model} 辨識失敗",
                    ) from exc
                elapsed = monotonic() - started
            await asr_routes._record_transcription_usage(
                current, project_id="", provider=model, elapsed_seconds=elapsed,
            )
        except UploadLimitError as exc:
            raise as_http_exception(exc) from exc
        finally:
            await file.close()
            cleanup_temp_path(tmp_path)
    return transcription


def _transcription(
    result: dict, model: str, seconds: float, response_format: str,
) -> Transcription:
    if response_format == "json":
        return Transcription(text=result["text"])
    return Transcription(
        text=result["text"],
        model=model,
        duration=result.get("duration") or seconds,
        suspect=result.get("suspect"),
        reasons=result.get("reasons"),
        avg_logprob=result.get("avg_logprob"),
        compression_ratio=result.get("compression_ratio"),
    )


class IntranetSpeechRequest(BaseModel):
    input: str = Field(
        ..., max_length=tts_routes.TTS_MAX_INPUT_CHARS, description="要念的文字",
    )
    model: str = Field(
        tts_routes.INDEXTTS_PROVIDER,
        description="indextts（國語、英文），cosyvoice 或 voxcpm（台語）",
    )
    voice: str = Field("", description="聲音 ID，省略時用該引擎的預設聲音")
    response_format: str = Field(
        "", description="省略即可。indextts 出 wav，cosyvoice、voxcpm 出 mp3，不轉檔",
    )
    speed: float = Field(1.0, ge=1, le=1, description="相容欄位，只接受 1")


def _speech_voice(
    current: CurrentAccount, runtime: AuthRuntime, engine: str, voice: str,
) -> str:
    """The engine's own voice name, once the account is known to be allowed it."""
    if not voice:
        voice = {
            tts_routes.INDEXTTS_PROVIDER: get_tts_config().tts_indextts_default_character,
            VOXCPM_PROVIDER_NAME: tts_routes._get_service().voxcpm_adapter.default_voice,
            COSYVOICE_PROVIDER_NAME: tts_routes._get_service().cosyvoice_adapter.default_voice,
        }[engine]
    try:
        authorized = voice_access.resolve_tts_voice(
            current, runtime, requested_provider=engine, requested_voice=voice,
        )
    except HTTPException as exc:
        raise HTTPException(
            status_code=403, detail=f"{engine} 沒有聲音 {voice}，或這個帳號不能用",
        ) from exc
    return authorized.runtime_key if authorized else voice


@router.post(
    "/audio/speech",
    response_class=Response,
    responses={
        **_COMMON_RESPONSES,
        200: {
            "description": "整段音檔，格式看 Content-Type",
            "content": {"audio/wav": {}, "audio/mpeg": {}},
        },
    },
    summary="文字轉語音（OpenAI 格式，只有自架引擎）",
)
async def create_intranet_speech(
    request: Request,
    body: IntranetSpeechRequest,
    client: Annotated[str, Depends(speech_client)],
    current: Annotated[CurrentAccount, Depends(get_current_account)],
    runtime: Annotated[AuthRuntime, Depends(get_auth_runtime)],
) -> Response:
    engine = body.model.strip()
    _require_choice(engine, tuple(SPEECH_ENGINES), "model")
    if body.response_format:
        _require_choice(
            body.response_format, (SPEECH_ENGINES[engine],), f"{engine} 的 response_format",
        )
    call = _Call(client, "speech", engine, current.user.username)
    async with _tracked(call):
        cfg = get_tts_config()
        if not tts_routes._stream_engine_running(engine, cfg):
            raise HTTPException(status_code=503, detail=f"{engine} 尚未設定")
        voice = _speech_voice(current, runtime, engine, body.voice.strip())
        locale = tts_routes._tts_locale(engine, "")
        text = await spoken_text(
            body.input, engine, taiwanese=locale == "nan", local_only=True,
        )
        if not text:
            raise HTTPException(status_code=400, detail="input 沒有可以念的文字")
        call.amount["chars"] = len(text)
        async with _slot(request, call):
            try:
                # 不帶備援：edge_fallback_voice=None 禁止退到 Edge，也不換別家自架引擎。
                output = await asyncio.to_thread(
                    tts_routes._get_service().synthesize,
                    SynthesizeRequest(
                        text=text, locale=locale, voice_hint=voice,
                        usage_scope=usage_scope_for(current, channel="http"),
                    ),
                    provider=engine, edge_fallback_voice=None,
                )
            except RuntimeError as exc:
                raise HTTPException(status_code=502, detail=f"{engine} 合成失敗") from exc
    result = output.result
    return Response(
        content=result.audio_bytes,
        media_type=result.content_type,
        headers={tts_routes.TTS_PROVIDER_HEADER: result.provider},
    )
