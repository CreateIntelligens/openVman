"""Create a trial, take its one document, and remove it; each step undoes itself on failure."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidTag

from app.auth.attempt_limiter import FailedAttemptLimiter, RedisAttemptLimiter
from app.auth.client_ip import rate_limit_ip
from app.auth.models import ROOT_USERNAME, ResourceType, ResourceVisibility
from app.auth.runtime import AuthRuntime
from app.auth.settings_repository import TRIAL_CLOSED, TRIAL_OPEN_KEY
from app.config import TTSRouterConfig
from app.project_ids import canonical_project_id
from app.utils.log_safe import log_safe

from . import brain, contact as contacts
from .contact import Contact, SealedContact
from .documents import convert
from .errors import TrialError
from .identity import (
    company_hash,
    contact_hash,
    normalize_company,
    normalize_email,
    normalize_name,
    normalize_phone,
)
from .repository import UPLOAD_LEASE, TrialSession

logger = logging.getLogger("backend.trial")

_MIN_SECRET_CHARS = 32
_CREATE_TIMEOUT_SECONDS = 60
# 同一個人連點兩次：第二個請求等第一個建好，拿到同一把金鑰。
_DUPLICATE_WAIT_SECONDS = 20
_INDEX_QUEUE_SECONDS = 20 * 60
_INDEX_POLL_SECONDS = 1.0
_SHUTDOWN_CREATE_SECONDS = 5
_PURGE_CONTACTS_SECONDS = 5 * 60


@dataclass(frozen=True, slots=True)
class CreatedTrial:
    trial: TrialSession
    resumed: bool
    contact_code: str = field(repr=False)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def allowed_origins(cfg: TTSRouterConfig) -> list[str]:
    origins = [item.strip() for item in cfg.trial_allowed_origins.split(",") if item.strip()]
    for origin in origins:
        parsed = urlsplit(origin)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.netloc or "*" in origin
            or parsed.path or parsed.query or parsed.fragment
        ):
            logger.error("TRIAL_ALLOWED_ORIGINS has an invalid origin")
            return []
    return [origin.casefold() for origin in origins]


def is_configured(cfg: TTSRouterConfig) -> bool:
    return bool(
        cfg.trial_enabled
        and len(cfg.trial_service_secret) >= _MIN_SECRET_CHARS
        and len(cfg.trial_contact_hash_secret) >= _MIN_SECRET_CHARS
        and cfg.trial_default_project_id.strip()
        and allowed_origins(cfg)
    )


def is_open(runtime: AuthRuntime) -> bool:
    return (
        is_configured(runtime.config)
        and runtime.settings.get(TRIAL_OPEN_KEY) != TRIAL_CLOSED
    )


def take(limiter: FailedAttemptLimiter | RedisAttemptLimiter, key: str) -> None:
    wait = limiter.acquire(key)
    if isinstance(wait, int):
        raise TrialError("RATE_LIMITED", retry_after=wait)


# ── 建立 ──────────────────────────────────────────────────

_creating: set[asyncio.Task[CreatedTrial]] = set()


async def create_trial(
    runtime: AuthRuntime, *, company: str, email: str, phone: str, client_ip: str, name: str = "",
) -> CreatedTrial:
    """Create or resume; a caller that hangs up does not leave a half-made trial behind."""
    task = asyncio.create_task(_create(
        runtime, company=company, email=email, phone=phone, client_ip=client_ip, name=name,
    ))
    _creating.add(task)
    task.add_done_callback(_creating.discard)
    return await asyncio.shield(task)


async def _create(
    runtime: AuthRuntime, *, company: str, email: str, phone: str, client_ip: str, name: str,
) -> CreatedTrial:
    cfg = runtime.config
    secret = cfg.trial_contact_hash_secret
    company = normalize_company(company)
    contact = {
        "company": company,
        "company_hash": company_hash(secret, company),
        "email_hash": contact_hash(secret, "email", normalize_email(email)),
        "phone_hash": contact_hash(secret, "phone", normalize_phone(phone)),
    }
    # 存這次填的，不存上一次的：同一人回來時可能改了姓名或寫法。
    typed = Contact(
        name=normalize_name(name), phone=phone.strip(), email=email.strip(), company=company,
    )
    source = rate_limit_ip(client_ip.strip())
    if source == "unknown":
        raise TrialError("INVALID_INPUT", "client_ip 格式不正確。")
    await asyncio.to_thread(take, runtime.trial_requests_by_ip, source)
    await asyncio.to_thread(take, runtime.trial_requests_by_email, contact["email_hash"])

    deadline = asyncio.get_running_loop().time() + _DUPLICATE_WAIT_SECONDS
    while True:
        reservation = await asyncio.to_thread(
            runtime.trials.reserve,
            **contact,
            now=now_utc(),
            lifetime=timedelta(hours=cfg.trial_lifetime_hours),
            daily_limit=cfg.trial_daily_limit,
        )
        if reservation.outcome == "resume":
            return await _resume(runtime, reservation.trial, typed)
        if reservation.outcome == "new":
            code = contacts.new_code()
            sealed = contacts.seal(code, reservation.trial.id, typed)
            built = await _build(runtime, reservation.trial, sealed)
            return CreatedTrial(built, resumed=False, contact_code=code)
        if asyncio.get_running_loop().time() >= deadline:
            raise TrialError("RATE_LIMITED", "試用正在建立，請稍候幾秒再試。", retry_after=5)
        await asyncio.sleep(0.5)


async def _resume(runtime: AuthRuntime, trial: TrialSession, typed: Contact) -> CreatedTrial:
    code = contacts.new_code()
    sealed = contacts.seal(code, trial.id, typed)
    if not await asyncio.to_thread(runtime.trials.save_contact, trial.id, sealed):
        # 金鑰已停用，或剛好在這一刻到期或被後台刪掉。
        raise TrialError("TRIAL_EXPIRED")
    return CreatedTrial(trial, resumed=True, contact_code=code)


async def _build(
    runtime: AuthRuntime, trial: TrialSession, sealed: SealedContact,
) -> TrialSession:
    project_id: str | None = None
    key_id: str | None = None
    try:
        async with asyncio.timeout(_CREATE_TIMEOUT_SECONDS):
            owner_id, default_project = await asyncio.to_thread(_prerequisites, runtime)
            project_id = await brain.create_project(trial.project_name or "")
            if not await asyncio.to_thread(runtime.trials.attach_project, trial.id, project_id):
                raise RuntimeError("the reservation was given up")
            await brain.add_trial_guardrails(project_id)
            await asyncio.to_thread(
                runtime.resources.register,
                resource_type=ResourceType.PROJECT,
                resource_id=project_id,
                owner_user_id=owner_id,
                visibility=ResourceVisibility.PRIVATE,
                metadata={"label": trial.project_name or "", "trial_id": trial.id},
            )
            key_id = await asyncio.to_thread(_create_key, runtime, trial, default_project)
            if not await asyncio.to_thread(runtime.trials.activate, trial.id, key_id, sealed):
                raise RuntimeError("the reservation was given up")
    except BaseException as exc:
        logger.exception("trial_create_failed trial_id=%s project_id=%s", trial.id, project_id)
        await asyncio.shield(_undo(runtime, trial, project_id, key_id))
        if isinstance(exc, Exception):
            raise TrialError("TRIAL_UNAVAILABLE") from exc
        raise
    logger.info("trial_created trial_id=%s project_id=%s", trial.id, project_id)
    created = runtime.trials.get(trial.id)
    assert created is not None
    return created


def _prerequisites(runtime: AuthRuntime) -> tuple[str, str]:
    root = runtime.users.get_by_username(ROOT_USERNAME)
    project_id = canonical_project_id(runtime.config.trial_default_project_id)
    if root is None or runtime.resources.get(ResourceType.PROJECT, project_id) is None:
        raise RuntimeError("the ROOT account or the default trial project is missing")
    return root.id, project_id


def _create_key(runtime: AuthRuntime, trial: TrialSession, project_id: str) -> str:
    cfg = runtime.config
    return runtime.embed_keys.create(
        label=f"官網試用 {trial.id}",
        project_id=project_id,
        allowed_origins=allowed_origins(cfg),
        default_character_id=cfg.trial_character_id,
        allowed_character_ids=[cfg.trial_character_id],
        default_tts_provider=cfg.trial_tts_provider,
        default_tts_voice=cfg.trial_tts_voice,
        rate_limit_per_minute=cfg.trial_rate_limit_per_minute,
        daily_request_quota=cfg.trial_daily_request_quota,
        expires_at=trial.expires_at,
        kind="trial",
    ).key_id


async def _undo(
    runtime: AuthRuntime, trial: TrialSession, project_id: str | None, key_id: str | None,
) -> None:
    """Take back whatever was made; what cannot be removed stays listed for the admin."""
    removed = False
    try:
        if key_id is not None:
            await asyncio.to_thread(runtime.embed_keys.delete, key_id)
        if project_id is not None:
            await _remove_project(runtime, project_id)
        else:
            # Brain 可能建好了卻沒回應。那是一個空專案；只憑名稱相同就刪，會刪到別人的，
            # 所以只留紀錄給人查。
            logger.warning(
                "trial_project_unconfirmed trial_id=%s label=%s",
                trial.id, log_safe(trial.project_name or ""),
            )
        removed = True
    except Exception:
        logger.exception("trial_undo_failed trial_id=%s project_id=%s", trial.id, project_id)
    try:
        await asyncio.to_thread(runtime.trials.abandon, trial.id, project_removed=removed)
    except Exception:
        logger.exception("trial_abandon_failed trial_id=%s", trial.id)


async def _remove_project(runtime: AuthRuntime, project_id: str) -> None:
    await brain.delete_project(project_id)
    await asyncio.to_thread(runtime.resources.unregister, ResourceType.PROJECT, project_id)


# ── 聯絡資料 ──────────────────────────────────────────────

def read_contact(runtime: AuthRuntime, code: str) -> Contact | None:
    """The contact behind a code, as often as asked until the trial ends."""
    code_hash = contacts.lookup_hash(code)
    found = runtime.trials.find_contact(code_hash, now_utc()) if code_hash else None
    if found is None:
        return None
    trial_id, sealed = found
    try:
        return contacts.unseal(code, trial_id, sealed)
    except InvalidTag:
        logger.error("trial_contact_unreadable trial_id=%s", trial_id)
        return None


async def purge_contacts_loop(
    runtime: AuthRuntime, interval: float = _PURGE_CONTACTS_SECONDS,
) -> None:
    """Delete contacts soon after their trial ends, starting with what ended while we were down."""
    while True:
        try:
            removed = await asyncio.to_thread(runtime.trials.purge_contacts, now_utc())
            if removed:
                logger.info("trial_contacts_purged count=%d", removed)
        except Exception:  # noqa: BLE001 - 這次沒刪成，下一輪再刪；迴圈停掉個資就會一直留著
            logger.exception("trial_contacts_purge_failed")
        await asyncio.sleep(interval)


# ── 上傳 ──────────────────────────────────────────────────

class UploadGivenUp(RuntimeError):
    """This attempt lost its lease; another one, or a delete, may already be under way."""


_running: set[asyncio.Task[None]] = set()


@contextlib.asynccontextmanager
async def _lease(runtime: AuthRuntime, trial_id: str, token: str) -> AsyncIterator[None]:
    """Keep the upload marked as alive while the body runs; cancel the body once it is not.

    租約斷過就代表名額已經退還：訪客可能在重傳，專案可能已經刪掉，舊的這份不能再寫進去。
    """
    owner = asyncio.current_task()
    assert owner is not None
    lost = False

    async def renew() -> None:
        nonlocal lost
        while True:
            await asyncio.sleep(UPLOAD_LEASE.total_seconds() / 4)
            try:
                if not await asyncio.to_thread(
                    runtime.trials.renew_upload, trial_id, token, now_utc(),
                ):
                    lost = True
                    owner.cancel()
                    return
            except Exception:  # noqa: BLE001 - 一次寫不進去還有三次機會，不必放棄整份上傳
                logger.warning("trial_lease_renew_failed trial_id=%s", trial_id, exc_info=True)

    task = asyncio.create_task(renew())
    try:
        yield
    except asyncio.CancelledError:
        if lost and not owner.uncancel():
            raise UploadGivenUp(trial_id) from None
        raise
    finally:
        task.cancel()


async def accept_document(
    runtime: AuthRuntime, trial: TrialSession, *, filename: str, suffix: str, content: bytes,
) -> None:
    """Convert now, so the visitor learns at once when a file is unreadable; index later."""
    cfg = runtime.config
    token = await asyncio.to_thread(
        runtime.trials.begin_upload,
        trial.id,
        filename=filename,
        now=now_utc(),
        max_attempts=cfg.trial_upload_max_attempts,
    )
    try:
        async with _lease(runtime, trial.id, token):
            markdown = await convert(
                content, suffix,
                max_chars=cfg.trial_document_max_chars,
                max_sentences=cfg.trial_document_max_sentences,
            )
    except BaseException as exc:
        code = exc.code if isinstance(exc, TrialError) else "PROCESSING_FAILED"
        await _fail(runtime, trial.id, token, code)
        if isinstance(exc, UploadGivenUp):
            raise TrialError("PROCESSING_FAILED") from exc
        raise
    task = asyncio.create_task(_index(runtime, trial, token, markdown))
    _running.add(task)
    task.add_done_callback(_running.discard)


async def _fail(runtime: AuthRuntime, trial_id: str, token: str, code: str) -> None:
    await asyncio.shield(
        asyncio.to_thread(runtime.trials.fail_upload, trial_id, token, code),
    )


async def _index(
    runtime: AuthRuntime, trial: TrialSession, token: str, markdown: str,
) -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        assert trial.project_id is not None
        async with _lease(runtime, trial.id, token):
            while not await asyncio.to_thread(
                runtime.trials.start_indexing, trial.id, token,
                limit=runtime.config.trial_index_concurrency, now=now_utc(),
            ):
                if loop.time() - started > _INDEX_QUEUE_SECONDS:
                    raise TimeoutError("waited too long for an indexing slot")
                await asyncio.sleep(_INDEX_POLL_SECONDS)
            waited = loop.time() - started
            # 寫進 Brain 之前再確認一次：這個 process 可能剛從長時間停頓醒來。
            if not await asyncio.to_thread(
                runtime.trials.renew_upload, trial.id, token, now_utc(),
            ):
                raise UploadGivenUp(trial.id)
            await brain.index_document(trial.project_id, markdown)
        switched = await asyncio.to_thread(runtime.trials.finish_upload, trial.id, token)
        logger.info(
            "trial_document_indexed trial_id=%s chars=%d waited_s=%.1f total_s=%.1f switched=%s",
            trial.id, len(markdown), waited, loop.time() - started, switched,
        )
    except BaseException as exc:
        logger.exception("trial_index_failed trial_id=%s", trial.id)
        await _fail(runtime, trial.id, token, "PROCESSING_FAILED")
        if not isinstance(exc, Exception):
            raise


async def stop_running() -> None:
    """At shutdown, let creations finish and fail the uploads so visitors can retry at once."""
    if _creating:
        await asyncio.wait(_creating, timeout=_SHUTDOWN_CREATE_SECONDS)
    tasks = [*_running, *_creating]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# ── 刪除 ──────────────────────────────────────────────────

async def delete_trial(runtime: AuthRuntime, trial_id: str) -> str:
    """Remove one trial's project and document; returns ``deleted``, ``busy`` or ``failed``."""
    trial = await asyncio.to_thread(runtime.trials.begin_delete, trial_id, now_utc())
    if trial is None:
        return "busy"
    try:
        if trial.project_id:
            await _remove_project(runtime, trial.project_id)
        await asyncio.to_thread(runtime.trials.mark_deleted, trial.id, now_utc())
    except (httpx.HTTPError, ValueError, RuntimeError):
        # 金鑰已經停用；狀態停在 cleanup，留在清單上可以再刪一次。
        logger.exception("trial_delete_failed trial_id=%s", trial.id)
        return "failed"
    logger.info("trial_deleted trial_id=%s", trial.id)
    return "deleted"
