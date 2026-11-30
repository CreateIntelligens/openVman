"""Account ASR uploads, admin previews, and project language route discovery."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from time import monotonic
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app import asr_glossary as asr_glossary_mod
from app import language_routes as language_routes_mod
from app import voice_policy
from app.auth.dependencies import (
    CurrentAccount,
    get_current_account,
    require_admin,
)
from app.auth.runtime import AuthRuntime, get_auth_runtime
from app.auth.settings_repository import SERVER_ASR_PROVIDERS
from app.config import get_tts_config
from app.error_payloads import upload_failed_response, upload_rejected_response
from app.upstream_guard import clip_seconds, current_request_id, set_clip_seconds
from app.usage_ledger_client import (
    UNIT_SECONDS,
    record_usage_event,
    usage_scope_for,
)
from app.utils import media as media_mod
from app.utils.upload import (
    UnsupportedUploadError,
    UploadLimitError,
    cleanup_temp_path,
    persist_upload_to_tempfile,
)

logger = logging.getLogger("backend")
# 用 upstream_attempt 的 logger：backend 的 root logger 沒有 handler，INFO 會被丟掉。
_result_logger = logging.getLogger("upstream_attempt")
router = APIRouter()


class AsrTranscription(BaseModel):
    text: str
    provider: str
    elapsed_seconds: float
    language: str | None
    language_check: dict[str, Any] | None
    language_routes: list[str]
    glossary: str
    suspect: bool = False
    suspect_reasons: list[str] = []


def _check_asr_clip(file_path: str, max_seconds: float) -> float:
    """ffprobe 讀得出音訊且長度在上限內，才交給任何（可能計費的）辨識引擎；回傳秒數。"""
    probe = media_mod.probe_media(file_path)
    if not probe.has_audio:
        raise UnsupportedUploadError("檔案裡沒有音訊")
    media_mod.require_duration(probe, max_seconds=max_seconds, what="音檔")
    return probe.duration_seconds


async def _persist_asr_clip(file: UploadFile, cfg: Any) -> str:
    suffix = os.path.splitext(file.filename or "")[1] or ".wav"
    tmp_path, _ = await persist_upload_to_tempfile(
        file,
        suffix=suffix,
        max_bytes=cfg.asr_max_upload_bytes,
    )
    try:
        seconds = await asyncio.to_thread(_check_asr_clip, tmp_path, cfg.asr_max_duration_seconds)
    except BaseException:
        cleanup_temp_path(tmp_path)
        raise
    # 已經量過長度：transcribe() 拿它算每一站的逾時，不必再 ffprobe 一次。
    set_clip_seconds(seconds)
    return tmp_path


async def _record_transcription_usage(
    account: CurrentAccount,
    *,
    project_id: str,
    provider: str,
    elapsed_seconds: float,
) -> None:
    if not provider:
        return
    try:
        # 用上傳時 ffprobe 量到的秒數，不看 WAV header：串流產生的 WAV 把長度填成
        # 0xFFFFFFFF，照 header 算會記成 134217 秒。
        seconds = clip_seconds()
        if seconds is None or seconds <= 0:
            logger.warning("ASR duration unavailable; usage event skipped")
            return
        record_usage_event(
            provider=provider,
            kind="asr",
            unit_type=UNIT_SECONDS,
            units=seconds,
            latency_ms=elapsed_seconds * 1000,
            scope=usage_scope_for(
                account,
                project_id=language_routes_mod.resolve_project(
                    account, project_id,
                ) or "",
                channel="http",
            ),
            raw={"streaming": False},
        )
    except Exception as exc:
        # 記帳故障不能把已完成的辨識變成上傳失敗。
        logger.warning("ASR usage recording failed: %s", type(exc).__name__)


# 引擎吐出不完整的 UTF-8 片段時解碼成 U+FFFD：Whisper 類模型（Breeze）在吵雜或過長的
# 音檔上亂吐 byte token 才會這樣，整句已不可信，刪掉那幾個字也救不回原意。
_REPLACEMENT_CHAR = "\ufffd"


def transcript_suspect_reasons(text: str) -> list[str]:
    """Why a transcript must not reach the conversation; empty when it looks usable."""
    return ["replacement_char"] if _REPLACEMENT_CHAR in text else []


async def _transcribe_routed(
    account: CurrentAccount,
    tmp_path: str,
    *,
    project_id: str,
    language_routes: str | None,
    preferred: str | None,
    trace_id: str,
    taiwanese_engine: str | None,
    allowed_providers: set[str] | None = None,
    strict_provider: bool = False,
    engine_order: tuple[str, ...] = (),
) -> dict:
    """Transcribe with the project's glossary and language routes, as a real chat turn does."""
    from app.gateway.ingestion_audio import transcribe

    routes = await language_routes_mod.effective_routes(
        account, project_id, language_routes_mod.parse_requested(language_routes),
    )
    prompt = await asr_glossary_mod.project_asr_prompt(account, project_id)
    scope = (
        {"allowed_providers": allowed_providers}
        if allowed_providers is not None else {}
    )
    if engine_order:
        scope["order"] = engine_order
    # Gemini 用（找專案金鑰、逐詞詞表）；resolve_project 確保拿不到沒權限的專案金鑰。
    scope["project_id"] = language_routes_mod.resolve_project(account, project_id) or ""
    scope["vocabulary_loader"] = lambda: asr_glossary_mod.project_asr_vocabulary(account, project_id)
    # 只量轉寫本身，不含上傳與轉檔：比的是引擎誰快，網路時間算進去會讓同一個引擎在
    # 不同網路下看起來像兩回事。
    started = monotonic()
    speech_language: str | None = None
    language_check: dict | None = None
    if routes == [language_routes_mod.TAIWANESE]:
        # 分流只剩台語，語言已經定了：再判斷只會多等 Flash-Lite，還可能把台語判成華語。
        if taiwanese_engine:
            preferred = taiwanese_engine
        result = await transcribe(
            tmp_path, trace_id, preferred, prompt=prompt, routes=routes, **scope,
        )
        speech_language = language_routes_mod.TAIWANESE
    elif language_routes_mod.TAIWANESE in routes:
        # 台語分流：Breeze（或專案指定的台語引擎）把台語直接翻成華語（華語也準），同時
        # 請 Brain 聽是不是台語，轉錄出來的華語文字看不出原本講的是台語。後台試辨識與
        # 明確指定 provider 的請求傳 None，照選的引擎跑，才比得出各家聽台語的差別。
        if taiwanese_engine:
            preferred = taiwanese_engine
        result, heard = await asyncio.gather(
            transcribe(
                tmp_path, trace_id, preferred, prompt=prompt, routes=routes,
                **scope,
            ),
            language_routes_mod.detect_taiwanese(
                tmp_path,
                project_id=language_routes_mod.resolve_project(
                    account, project_id,
                ) or "",
            ),
        )
        speech_language = heard.language if heard.language == language_routes_mod.TAIWANESE else None
        language_check = {"result": heard.result, "ms": heard.ms}
    else:
        result = await transcribe(
            tmp_path, trace_id, preferred, prompt=prompt, routes=routes, **scope,
        )
    if strict_provider and result.provider != preferred:
        raise HTTPException(status_code=502, detail="Requested ASR provider failed")
    elapsed_seconds = round(monotonic() - started, 2)
    await _record_transcription_usage(
        account,
        project_id=project_id,
        provider=result.provider or "",
        elapsed_seconds=elapsed_seconds,
    )
    reasons = transcript_suspect_reasons(result.content)
    if reasons:
        # 回空字串：前台與整合方本來就把空結果當「沒聽清楚」，不會送進對話。
        _result_logger.warning(
            "asr_transcript_discarded trace_id=%s provider=%s reasons=%s chars=%d",
            trace_id, result.provider or "-", ",".join(reasons), len(result.content),
        )
    return {
        "text": "" if reasons else result.content,
        # 實際辨識的引擎：指定的掛掉由備援接手時不是同一個；全掛時是空字串。
        "provider": result.provider or "",
        "elapsed_seconds": elapsed_seconds,
        "language": speech_language,
        # 有跑台語判斷才有（分流同時含台語與其他語言）：判斷結果（語言代碼、timeout、failed）與耗時。
        "language_check": language_check,
        "language_routes": routes,
        # 這次實際送給引擎的詞表（空字串：專案沒設、拿不到，或沒帶專案）。
        "glossary": prompt,
        # 辨識結果不可信、已清空 text 時為 true；原因例如 replacement_char（亂碼）。
        "suspect": bool(reasons),
        "suspect_reasons": reasons,
    }


@router.post(
    "/api/v1/asr/transcribe",
    tags=["ASR"],
    response_model=AsrTranscription,
    responses={
        403: {"description": "指定引擎未授權"},
        413: {"description": "音檔超過 ASR_MAX_UPLOAD_BYTES（預設 25 MB）或長度超過 ASR_MAX_DURATION_SECONDS（預設 5 分鐘）"},
        415: {"description": "ffprobe 讀不出音訊"},
        422: {"description": "無效的批次引擎或請求欄位"},
        502: {"description": "明確指定的辨識引擎失敗，不執行備援"},
        503: {"description": "指定引擎尚未完成部署設定"},
    },
    summary="以已授權的引擎轉寫語音，可於單次請求指定 provider",
)
async def transcribe_for_account(
    account: CurrentAccount = Depends(get_current_account),
    file: UploadFile = File(..., description="一句話的錄音（wav、webm、mp3 等）"),
    project_id: str = Form(
        "",
        description=(
            "要套用的專案：帶了且讀得到才會用該專案的詞表與語言分流（例如台語）。"
            "沒帶或沒權限時不報錯，當成沒有專案：沒有詞表、只辨識華語"
        ),
    ),
    language_routes: str | None = Form(
        None,
        description=(
            "逗號分隔的語言代碼（zh、nan、en…），只能縮小專案在知識庫設定開的分流，不能多開。"
            "分流含 nan 時改用專案的台語引擎（預設 breeze）；同時含其他語言時會判斷是否為台語，"
            "只有 nan 時不判斷，直接當台語。回應的 language 為 nan 代表這句是台語。"
            "前端已讓使用者選好語言時，請帶單一語言（zh 或 nan），可省掉語言判斷"
        ),
    ),
    provider: Annotated[
        str,
        Form(
            description=(
                "指定批次引擎（breeze、r2t2、openai、sensevoice、gemini-live-batch 等），須在帳號授權與專案清單內；"
                "指定時只跑這個引擎、不備援，也不依台語分流換引擎。省略時依帳號偏好、專案預設、部署預設"
            ),
        ),
    ] = "",
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> JSONResponse:
    """Transcribe a clip for an ordinary signed-in user.

    明確指定時先驗證批次模式、授權與部署設定，只執行該引擎，不修改帳號偏好。
    省略時保留帳號偏好與部署預設；備援限於授權引擎及既有部署預設。
    """
    tmp_path: str | None = None
    cfg = get_tts_config()
    try:
        requested = provider.strip()
        resolved_project, policy = voice_policy.request_policy(runtime, account, project_id)
        scope = voice_policy.batch_asr_scope(
            runtime, account.user, policy, embed=account.embed_key is not None,
        )
        if requested:
            from app.gateway.ingestion_audio import configured_providers

            if requested not in SERVER_ASR_PROVIDERS:
                raise HTTPException(status_code=422, detail="Invalid batch ASR provider")
            if account.embed_key is not None or requested not in scope.explicit:
                raise HTTPException(status_code=403, detail="ASR provider not allowed")
            if requested not in configured_providers(resolved_project):
                raise HTTPException(status_code=503, detail="ASR provider not configured")
        elif (
            policy is not None and policy.restricts_asr
            and not scope.allowed & SERVER_ASR_PROVIDERS
        ):
            # 專案把批次引擎全關了（例如只開串流）：直接說不行，不要回「轉錄失敗」。
            raise HTTPException(status_code=403, detail="ASR provider not allowed")
        preferred = requested or scope.preferred
        # The deployment default remains an implicit choice for existing clients
        # without explicit grants, unless the project policy excludes it. A
        # fallback must not expose other engines.
        providers = {requested} if requested else set(scope.allowed)
        tmp_path = await _persist_asr_clip(file, cfg)
        body = await _transcribe_routed(
            account, tmp_path,
            project_id=project_id,
            language_routes=language_routes,
            preferred=preferred,
            trace_id="asr-chat",
            taiwanese_engine=None if requested else scope.taiwanese,
            allowed_providers=providers,
            strict_provider=bool(requested),
            engine_order=tuple(policy.asr_engine_order) if policy is not None else (),
        )
        # 呼叫端（例如經 proxy 的機台）常把回應裡的 provider 丟掉，只有這裡查得到實際走哪個引擎。
        _result_logger.info(json.dumps({
            "event": "asr_transcribed",
            "username": getattr(account.user, "username", ""),
            "project_id": project_id,
            "requested_provider": requested,
            "provider": body["provider"],
            "language": body["language"],
            "language_routes": body["language_routes"],
            "elapsed_seconds": body["elapsed_seconds"],
            "request_id": current_request_id(),
        }, ensure_ascii=False))
        return JSONResponse(content=body)
    except HTTPException:
        raise
    except UploadLimitError as exc:
        return upload_rejected_response(exc)
    except Exception as exc:
        logger.error("asr transcribe failed: %s", exc)
        return upload_failed_response(status_code=500, error=str(exc))
    finally:
        await file.close()
        cleanup_temp_path(tmp_path)


@router.get(
    "/api/v1/language-routes",
    tags=["Settings"],
    summary="這個專案後台開了哪些語言分流",
)
async def get_language_routes(
    project_id: str = "",
    current: CurrentAccount = Depends(get_current_account),
) -> JSONResponse:
    """前台據此列出可臨時開關的分流；至少要留一條。"""
    project = language_routes_mod.resolve_project(current, project_id)
    return JSONResponse(content={
        "project_id": project,
        "available": await language_routes_mod.admin_routes(project),
    })


@router.get(
    "/api/v1/asr/engines",
    tags=["ASR"],
    summary="列出這個部署設定齊全的伺服器端 ASR 引擎",
)
async def list_asr_engines(
    admin: CurrentAccount = Depends(require_admin),
    project_id: str = "",
) -> JSONResponse:
    """Engines the admin test bench can actually reach, so dead ones are not offered.

    ``engines`` 是批次（音檔上傳），``stream`` 是串流（/api/v1/asr/stream）；瀏覽器內建
    辨識在使用者裝置上跑，後端不知道能不能用，不列。
    """
    from app.gateway.asr_stream import configured_stream_engines
    from app.gateway.ingestion_audio import configured_providers

    return JSONResponse(content={
        "engines": configured_providers(
            language_routes_mod.resolve_project(admin, project_id),
        ) if project_id else configured_providers(),
        "stream": configured_stream_engines(
            language_routes_mod.resolve_project(admin, project_id),
        ) if project_id else configured_stream_engines(),
    })


@router.post(
    "/api/v1/asr/preview",
    tags=["ASR"],
    response_model=AsrTranscription,
    responses={
        413: {"description": "音檔超過大小或長度上限（同 /api/v1/asr/transcribe）"},
        415: {"description": "ffprobe 讀不出音訊"},
    },
    summary="用指定的引擎試辨識一段語音",
)
async def preview_asr(
    admin: CurrentAccount = Depends(require_admin),
    file: UploadFile = File(...),
    provider: str = Form(""),
    project_id: str = Form(""),
    language_routes: str | None = Form(None),
) -> JSONResponse:
    """Transcribe an uploaded clip so an operator can hear-test an engine.

    走正式對話用的同一條 transcribe()，所以看到的就是實際會發生的行為，包含
    fallback；回傳實際辨識的引擎，指定的那家掛掉時看得出是備援答的。帶了專案就
    跟正式對話一樣套用專案詞表與語言分流（開台語分流時也聽是不是台語），但引擎
    照這裡選的跑，不換成 Breeze。只影響這一次，不會改到任何人的設定。
    """
    from app.auth.settings_repository import SERVER_ASR_PROVIDERS

    if provider and provider not in SERVER_ASR_PROVIDERS:
        return upload_failed_response(
            status_code=422,
            error=f"provider must be one of: {', '.join(sorted(SERVER_ASR_PROVIDERS))}",
        )
    tmp_path: str | None = None
    cfg = get_tts_config()
    try:
        tmp_path = await _persist_asr_clip(file, cfg)
        return JSONResponse(content=await _transcribe_routed(
            admin, tmp_path,
            project_id=project_id,
            language_routes=language_routes,
            preferred=provider or None,
            trace_id="asr-preview",
            taiwanese_engine=None,
        ))
    except UploadLimitError as exc:
        return upload_rejected_response(exc)
    except Exception as exc:
        logger.error("asr preview failed: %s", exc)
        return upload_failed_response(status_code=500, error=str(exc))
    finally:
        await file.close()
        cleanup_temp_path(tmp_path)
