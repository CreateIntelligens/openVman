"""Website trial: the website server creates one, the visitor's browser uses it, admins clean up.

對外契約在 contracts/schemas/http/v1/trial-*.schema.json，流程說明見
docs/guides/website-trial.md。錯誤一律是 ``{"code", "detail"}``。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import voice_policy
from app.auth.client_ip import client_ip, rate_limit_ip
from app.auth.dependencies import CurrentAccount, get_current_account, require_admin
from app.auth.embed import get_daily_counter, seconds_until_next_taipei_day
from app.auth.embed_keys_repository import TAIPEI_TZ, taipei_day
from app.auth.models import ProjectPolicyRecord, ResourceType
from app.auth.resources import resolve_admin_scope
from app.auth.runtime import AuthRuntime, get_auth_runtime
from app.auth.settings_repository import TRIAL_CLOSED, TRIAL_OPEN, TRIAL_OPEN_KEY
from app.config import TTSRouterConfig
from app.routes.asr import transcribe_routed
from app.upstream_guard import set_clip_seconds
from app.utils.upload import UploadTooLargeError, read_upload_limited

from . import service
from .documents import TRIAL_SUFFIXES, check_file, clean_filename
from .errors import (
    CONTACT_PATH,
    CREATE_PATH,
    DOCUMENT_PATH,
    SPEECH_PATH,
    STATUS_PATH,
    TrialError,
    error_message,
)
from .identity import NAME_MAX_CHARS
from .repository import TrialSession, upload_refusal
from .speech import scratch, write_clip

logger = logging.getLogger("backend.trial")
# 用 upstream_attempt 的 logger：backend 的 root logger 沒有 handler，INFO 會被丟掉。
_usage_logger = logging.getLogger("upstream_attempt")
_NO_STORE = {"Cache-Control": "no-store"}
_CREATE_BODY_MAX_BYTES = 16 * 1024


class _TrialRoute(APIRoute):
    """Answer every error of the public trial routes as ``{"code", "detail"}``."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except TrialError as exc:
                error = exc
            except (RequestValidationError, ValidationError):
                error = TrialError("INVALID_INPUT")
            return JSONResponse(
                error.body(), status_code=error.status_code,
                headers={**_NO_STORE, **(error.headers or {})},
            )

        return handle


public_router = APIRouter(route_class=_TrialRoute, tags=["Website trial"])
admin_router = APIRouter(prefix="/api/v1/trial-projects", tags=["Website trial"])


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TrialErrorBody(BaseModel):
    code: str = Field(description="固定的錯誤代碼，只加不改")
    detail: str = Field(description="可以直接顯示給訪客的中文說明")


class CreateTrialRequest(_StrictModel):
    company: str = Field(min_length=1, max_length=200)
    email: str = Field(min_length=3, max_length=254)
    phone: str = Field(min_length=6, max_length=50)
    client_ip: str = Field(max_length=64, description="訪客的 IP，由官網伺服器填")
    name: str = Field(default="", max_length=NAME_MAX_CHARS, description="訪客姓名，可不填")


class UploadRule(BaseModel):
    allowed: bool
    max_bytes: int
    extensions: list[str]


class SpeechRule(BaseModel):
    enabled: bool = Field(description="有沒有開語音輸入；false 時只能打字")
    max_seconds: int = Field(description="一段錄音最長幾秒")


class CreateTrialResponse(BaseModel):
    trial_id: str
    contact_code: str = Field(description="取回這次聯絡資料的代碼，只出現這一次")
    resumed: bool = Field(description="同一位訪客在期限內回來時為 true，拿到的是原本的金鑰")
    embed_key: str
    character_id: str
    state: str
    expires_at: str
    upload: UploadRule
    speech: SpeechRule


class TrialContactRequest(_StrictModel):
    code: str


class TrialContact(BaseModel):
    name: str
    phone: str
    email: str
    company: str


class TrialContactResponse(BaseModel):
    contact: TrialContact | None = Field(description="代碼無效或過期時為 null")


class UploadStatus(UploadRule):
    filename: str | None
    error_code: str | None
    error: str | None = Field(description="上次處理失敗的原因，可以直接顯示")


class TrialStatus(BaseModel):
    state: str = Field(description="default、processing、ready 或 failed")
    expires_at: str
    upload: UploadStatus
    speech: SpeechRule


class DocumentAccepted(BaseModel):
    state: str


class SpeechText(BaseModel):
    text: str = Field(description="聽到的內容，一定有字")


def _errors(*codes: int) -> dict[int | str, dict[str, Any]]:
    return {code: {"model": TrialErrorBody} for code in codes}


def _local_time(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(TAIPEI_TZ).isoformat(timespec="seconds")


def _upload_rule(cfg: TTSRouterConfig, trial: TrialSession) -> dict[str, Any]:
    return {
        "allowed": trial.upload_allowed(cfg.trial_upload_max_attempts),
        "max_bytes": cfg.trial_upload_max_bytes,
        "extensions": list(TRIAL_SUFFIXES),
    }


def _speech_rule(cfg: TTSRouterConfig) -> dict[str, Any]:
    return {
        "enabled": cfg.trial_speech_daily_limit > 0,
        "max_seconds": cfg.trial_speech_max_seconds,
    }


# ── 官網伺服器 ─────────────────────────────────────────────

def _require_service_secret(request: Request, runtime: AuthRuntime) -> None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    expected = runtime.config.trial_service_secret
    if (
        expected
        and scheme.casefold() == "bearer"
        and hmac.compare_digest(token.strip().encode(), expected.encode())
    ):
        # 對的先放行，不看失敗次數：官網跑在共用出口 IP 的平台，別人在同一個 IP 上亂猜不能把
        # 官網一起擋掉。密鑰至少 32 字元，猜不到靠的是長度。
        return
    source = rate_limit_ip(client_ip(request))
    wait = runtime.trial_secret_failures.retry_after(source)
    if wait:
        raise TrialError("RATE_LIMITED", retry_after=wait)
    runtime.trial_secret_failures.record_failure(source)
    raise TrialError("SERVICE_UNAUTHORIZED")


async def _limited_json(request: Request) -> bytes:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _CREATE_BODY_MAX_BYTES:
            raise TrialError("INVALID_INPUT")
    return body


@public_router.post(
    CREATE_PATH,
    response_model=CreateTrialResponse,
    status_code=201,
    responses={
        200: {"model": CreateTrialResponse, "description": "同一位訪客在期限內回來"},
        **_errors(400, 401, 409, 410, 429, 503),
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": CreateTrialRequest.model_json_schema()}},
        },
    },
    summary="建立試用（官網伺服器呼叫）",
)
async def create_trial(
    request: Request, runtime: AuthRuntime = Depends(get_auth_runtime),
) -> JSONResponse:
    """`Authorization: Bearer <TRIAL_SERVICE_SECRET>`；密鑰只放官網伺服器端。"""
    # 密鑰先驗、body 後讀：沒有密鑰的人送再大的內容也不會被讀進來。
    await asyncio.to_thread(_require_service_secret, request, runtime)
    if not await asyncio.to_thread(service.is_open, runtime):
        raise TrialError("TRIAL_CLOSED")
    payload = CreateTrialRequest.model_validate_json(await _limited_json(request))
    created = await service.create_trial(
        runtime, company=payload.company, email=payload.email,
        phone=payload.phone, client_ip=payload.client_ip, name=payload.name,
    )
    trial = created.trial
    return JSONResponse(
        {
            "trial_id": trial.id,
            "contact_code": created.contact_code,
            "resumed": created.resumed,
            "embed_key": trial.key_id,
            "character_id": runtime.config.trial_character_id,
            "state": trial.state,
            "expires_at": _local_time(trial.expires_at),
            "upload": _upload_rule(runtime.config, trial),
            "speech": _speech_rule(runtime.config),
        },
        status_code=200 if created.resumed else 201,
        headers=_NO_STORE,
    )


@public_router.post(
    CONTACT_PATH,
    response_model=TrialContactResponse,
    responses=_errors(401, 429),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": TrialContactRequest.model_json_schema()}},
        },
    },
    summary="用代碼取回訪客的聯絡資料（官網伺服器呼叫）",
)
async def read_trial_contact(
    request: Request, response: Response, runtime: AuthRuntime = Depends(get_auth_runtime),
) -> TrialContactResponse:
    """密鑰同建立試用。代碼不對、過期或格式錯都回 `{"contact": null}`，不說是哪一種。"""
    response.headers.update(_NO_STORE)
    await asyncio.to_thread(_require_service_secret, request, runtime)
    await asyncio.to_thread(
        service.take, runtime.trial_contact_requests, rate_limit_ip(client_ip(request)),
    )
    # 不看試用總開關：關閉後官網仍要能處理已經收到的名單。
    try:
        code = TrialContactRequest.model_validate_json(await _limited_json(request)).code
    except (TrialError, ValidationError):
        return TrialContactResponse(contact=None)
    contact = await asyncio.to_thread(service.read_contact, runtime, code)
    return TrialContactResponse(
        contact=None if contact is None else TrialContact(
            name=contact.name, phone=contact.phone, email=contact.email, company=contact.company,
        ),
    )


# ── 訪客的瀏覽器（X-Embed-Key；身分、來源、到期與頻率由 middleware 先擋）──────────

async def _current_trial(
    current: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> TrialSession:
    if current.embed_key is None or not current.embed_key.is_trial:
        raise TrialError("NOT_A_TRIAL")
    trial = await asyncio.to_thread(
        runtime.trials.by_key, current.embed_key.key_id, service.now_utc(),
    )
    if trial is None:
        raise TrialError("INVALID_KEY")
    return trial


@public_router.get(
    STATUS_PATH,
    response_model=TrialStatus,
    responses=_errors(401, 403, 410, 429, 503),
    summary="查詢試用狀態",
)
async def get_trial(
    response: Response,
    trial: TrialSession = Depends(_current_trial),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> TrialStatus:
    response.headers.update(_NO_STORE)
    return TrialStatus(
        state=trial.state,
        expires_at=_local_time(trial.expires_at),
        upload=UploadStatus(
            **_upload_rule(runtime.config, trial),
            filename=trial.upload_filename,
            error_code=trial.upload_error,
            error=error_message(trial.upload_error) if trial.upload_error else None,
        ),
        speech=SpeechRule(**_speech_rule(runtime.config)),
    )


_ONE_FILE = {
    "requestBody": {
        "required": True,
        "content": {"multipart/form-data": {"schema": {
            "type": "object",
            "required": ["file"],
            "properties": {"file": {"type": "string", "format": "binary"}},
        }}},
    },
}


@public_router.post(
    DOCUMENT_PATH,
    response_model=DocumentAccepted,
    status_code=202,
    responses=_errors(400, 401, 403, 409, 410, 413, 415, 422, 429, 503),
    openapi_extra=_ONE_FILE,
    summary="上傳試用文件（一次一份）",
)
async def upload_document(
    request: Request,
    response: Response,
    trial: TrialSession = Depends(_current_trial),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> DocumentAccepted:
    response.headers.update(_NO_STORE)
    cfg = runtime.config
    if not trial.upload_allowed(cfg.trial_upload_max_attempts):
        raise upload_refusal(trial, service.now_utc(), cfg.trial_upload_max_attempts)
    filename, content = await _read_file(request, cfg.trial_upload_max_bytes)
    suffix = await asyncio.to_thread(check_file, filename, content)
    await service.accept_document(
        runtime, trial, filename=filename, suffix=suffix, content=content,
    )
    return DocumentAccepted(state="processing")


@public_router.post(
    SPEECH_PATH,
    response_model=SpeechText,
    responses=_errors(400, 401, 403, 410, 413, 415, 422, 429, 503),
    openapi_extra=_ONE_FILE,
    summary="把一段錄音轉成文字",
)
async def transcribe_speech(
    request: Request,
    response: Response,
    trial: TrialSession = Depends(_current_trial),
    current: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> SpeechText:
    """只回文字，不送進對話；頁面拿到後照打字的流程送出。錄音不留存。"""
    response.headers.update(_NO_STORE)
    cfg = runtime.config
    if cfg.trial_speech_daily_limit <= 0:
        raise TrialError("SPEECH_UNAVAILABLE", "目前沒有開放語音輸入，請改用打字。")
    started = monotonic()
    _, content = await _read_file(request, cfg.trial_speech_max_bytes)
    with scratch() as folder:
        clip, seconds = await write_clip(
            content, Path(folder), max_seconds=cfg.trial_speech_max_seconds,
        )
        # 讀不出來或沒聲音的不算次數；從這裡開始才會用到（可能計費的）辨識引擎。
        await asyncio.to_thread(_count_speech, trial, cfg.trial_speech_daily_limit)
        return SpeechText(text=await _recognize(
            runtime, current, trial, clip, seconds, started,
        ))


def _count_speech(trial: TrialSession, limit: int) -> None:
    # 計數只在 Redis，掉了從 0 重算：總量還有每分鐘上限、到期時間與每日試用數擋著。
    # 用試用編號不用金鑰：計數器出錯時會把這個值寫進記錄檔。
    used = get_daily_counter().count_use(
        f"{trial.id}:speech", taipei_day(service.now_utc()), lambda: 0,
    )
    if used > limit:
        raise TrialError(
            "SPEECH_LIMIT_REACHED", retry_after=seconds_until_next_taipei_day(),
        )


def _asr_scope(
    runtime: AuthRuntime, current: CurrentAccount,
) -> tuple[ProjectPolicyRecord | None, voice_policy.BatchAsrScope]:
    _, policy = voice_policy.request_policy(runtime, current, "")
    return policy, voice_policy.batch_asr_scope(runtime, current.user, policy, embed=True)


async def _recognize(
    runtime: AuthRuntime, current: CurrentAccount, trial: TrialSession, clip: Path, seconds: float,
    started: float,
) -> str:
    # 逾時與用量照這個秒數算。
    set_clip_seconds(seconds)
    try:
        policy, scope = await asyncio.to_thread(_asr_scope, runtime, current)
        result = await transcribe_routed(
            current, str(clip),
            project_id="",
            language_routes=None,
            preferred=scope.preferred,
            trace_id="trial-speech",
            taiwanese_engine=scope.taiwanese,
            allowed_providers=set(scope.allowed),
            engine_order=tuple(policy.asr_engine_order) if policy is not None else (),
        )
    except Exception as exc:
        logger.warning("trial_speech_failed trial_id=%s error=%s", trial.id, type(exc).__name__)
        raise TrialError("SPEECH_UNAVAILABLE") from exc
    _usage_logger.info(json.dumps({
        "event": "trial_speech",
        "trial_id": trial.id,
        "provider": result["provider"],
        "audio_seconds": round(seconds, 1),
        "elapsed_seconds": result["elapsed_seconds"],
        # 收檔、解碼與查專案設定的時間：變慢時看得出不是辨識引擎。
        "prepare_seconds": round(monotonic() - started - result["elapsed_seconds"], 2),
        "chars": len(result["text"]),
    }))
    # 引擎全掛時 text 是「（音訊轉錄失敗）」，不能當成訪客說的話；provider 空的才看得出來。
    if not result["provider"]:
        raise TrialError("SPEECH_UNAVAILABLE")
    text = result["text"].strip()
    if not text:
        raise TrialError("NO_SPEECH")
    return text


async def _read_file(request: Request, max_bytes: int) -> tuple[str, bytes]:
    try:
        # 整份請求的大小已由 body 上限的 middleware 擋住，這裡再精確算檔案本身。
        async with request.form(max_files=1, max_fields=5) as form:
            upload = form.get("file")
            if not isinstance(upload, (UploadFile, StarletteUploadFile)) or not upload.filename:
                raise TrialError("INVALID_INPUT", "請選擇一個檔案。")
            return clean_filename(upload.filename), await read_upload_limited(
                upload, max_bytes=max_bytes,
            )
    except UploadTooLargeError as exc:
        raise TrialError("FILE_TOO_LARGE", str(exc)) from exc
    except TrialError:
        raise
    except StarletteHTTPException as exc:
        # 解析不了的 multipart、一次多個檔案。
        raise TrialError("INVALID_INPUT", "一次只能上傳一個檔案。") from exc


# ── 後台 ──────────────────────────────────────────────────

class TrialSettingsRequest(_StrictModel):
    open: bool


class DeleteTrialsRequest(_StrictModel):
    trial_ids: list[str] = Field(min_length=1, max_length=50)


def _visible(
    runtime: AuthRuntime, admin: CurrentAccount, trials: list[TrialSession],
) -> list[TrialSession]:
    scope = resolve_admin_scope(admin.user, runtime.admin_scopes)
    if not scope.scoped:
        return trials
    return [
        trial for trial in trials
        if trial.project_id and scope.allows(ResourceType.PROJECT, trial.project_id)
    ]


@admin_router.get("", summary="列出官網試用專案")
def list_trials(
    response: Response,
    admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> dict[str, Any]:
    response.headers.update(_NO_STORE)
    now = service.now_utc()
    cfg = runtime.config
    return {
        "configured": service.is_configured(cfg),
        "open": runtime.settings.get(TRIAL_OPEN_KEY) != TRIAL_CLOSED,
        "created_today": runtime.trials.created_on(taipei_day(now)),
        "daily_limit": cfg.trial_daily_limit,
        "trials": [
            {
                "trial_id": trial.id,
                "company": trial.company,
                "project_id": trial.project_id,
                "project_name": trial.project_name,
                "state": trial.state,
                "expired": trial.is_expired(now),
                "upload_filename": trial.upload_filename,
                "created_at": trial.created_at,
                "expires_at": trial.expires_at,
            }
            for trial in _visible(runtime, admin, runtime.trials.list_all(now))
        ],
    }


@admin_router.put("/settings", summary="開放或關閉官網試用")
def put_trial_settings(
    body: TrialSettingsRequest,
    admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> dict[str, bool]:
    """關閉後立刻生效：不能建立新的，已經發出去的試用金鑰也暫停使用。"""
    if resolve_admin_scope(admin.user, runtime.admin_scopes).scoped:
        raise HTTPException(status_code=403, detail="受限管理員不能更改全站設定")
    runtime.settings.set(
        TRIAL_OPEN_KEY, TRIAL_OPEN if body.open else TRIAL_CLOSED, actor_id=admin.user.id,
    )
    return {"open": body.open}


@admin_router.post("/delete", summary="批次刪除官網試用專案")
async def delete_trials(
    body: DeleteTrialsRequest,
    admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> dict[str, list[dict[str, str]]]:
    """逐筆刪除並停用金鑰；每筆各自回報 ``deleted``、``busy``（處理中）、``failed`` 或 ``not_found``。"""
    visible = {
        trial.id for trial in _visible(
            runtime, admin,
            await asyncio.to_thread(runtime.trials.list_all, service.now_utc()),
        )
    }
    results = []
    for trial_id in dict.fromkeys(body.trial_ids):
        outcome = (
            await service.delete_trial(runtime, trial_id) if trial_id in visible else "not_found"
        )
        results.append({"trial_id": trial_id, "result": outcome})
    logger.info(
        "trial_batch_delete by=%s deleted=%d total=%d", admin.user.id,
        sum(item["result"] == "deleted" for item in results), len(results),
    )
    return {"results": results}
