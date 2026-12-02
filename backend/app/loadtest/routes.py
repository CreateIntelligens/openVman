"""Open the official frontend to colleagues for a load test, without a login.

主持人（admin／ROOT）開放時建一批臨時帳號，只授權指定的測試專案；同事掃印好的 QR
（`/loadtest`）時由 join 從這批帳號簽一個工作階段給他。關閉時撤銷這批帳號，所有人的
工作階段當場失效。規劃見 docs/plans/loadtest.md。
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from math import ceil

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.auth.dependencies import (
    CurrentAccount,
    enforce_same_origin,
    require_admin,
    session_cookie_account,
)
from app.auth.models import AccountRole, ResourceType
from app.auth.policy import AccountPolicyError
from app.auth.repository_errors import InvalidResourceGrantError, UserNotFoundError
from app.auth.routes import set_session_cookie
from app.auth.runtime import AuthRuntime, get_auth_runtime
from app.auth.temporary_accounts_repository import TemporaryCredentialNotFoundError
from app.auth.temporary_accounts_routes import new_batch_credentials
from app.loadtest.repository import (
    LoadtestAccount,
    LoadtestAlreadyOpenError,
    LoadtestPlaceholderLostError,
    LoadtestSession,
    OpenLoadtest,
)

logger = logging.getLogger("backend.loadtest")

loadtest_router = APIRouter(prefix="/api/v1/loadtest", tags=["Load test"])

ENTRY_PATH = "/loadtest"
_DEFAULT_MINUTES = 120
_MAX_MINUTES = 12 * 60
# Brain 一場只做一個刪除交易；卡住時關閉不能跟著卡，逾時就留到下次再清。
_BRAIN_CLEANUP_TIMEOUT_SECONDS = 20.0
# 關閉當下還在跑的回合（或撤銷後還開著的即時語音）會在清完之後才寫進去；
# 這段時間內清過的場次，每次關閉或清理都再掃一次。
_RESWEEP_WINDOW = timedelta(hours=24)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class OpenLoadtestRequest(_StrictModel):
    """One test project, a voice, and a character or mascot; the backend builds the grants."""

    project_id: str = Field(min_length=1)
    voice_provider: str
    voice_id: str = Field(min_length=1)
    character_id: str = ""
    mascot_id: str = ""
    background_id: str = ""
    duration_minutes: int = Field(default=_DEFAULT_MINUTES, ge=10, le=_MAX_MINUTES)

    @model_validator(mode="after")
    def _needs_an_avatar(self) -> OpenLoadtestRequest:
        if not self.character_id and not self.mascot_id:
            raise ValueError("character_id or mascot_id is required")
        return self

    def grants(self) -> list[tuple[ResourceType, str]]:
        # 只授權這一個專案與選定的外觀、聲音：不收任意 grants，才不會被帶進第二個專案。
        grants = [
            (ResourceType.PROJECT, self.project_id),
            (ResourceType.CUSTOM_VOICE, self.voice_id),
        ]
        for resource_type, resource_id in (
            (ResourceType.AVATAR_CHARACTER, self.character_id),
            (ResourceType.AVATAR_MASCOT, self.mascot_id),
            (ResourceType.AVATAR_BACKGROUND, self.background_id),
        ):
            if resource_id:
                grants.append((resource_type, resource_id))
        return grants

    def defaults(self) -> tuple[str, str, str, str, str, str]:
        return (
            self.project_id,
            self.character_id,
            self.voice_provider,
            self.voice_id,
            self.mascot_id,
            self.background_id,
        )


class LoadtestStatus(BaseModel):
    open: bool
    entry_path: str = ENTRY_PATH
    # 只有 ROOT 與開放者看得到測的是哪個專案、何時開的。
    project_id: str | None = None
    opened_at: str | None = None
    closes_at: str | None = None
    remaining_seconds: int = 0
    opened_by_you: bool = False
    # 進場次數（同一支手機沿用原帳號重掃不算）；只給 ROOT 與開放者，計不到時是 None。
    joins: int | None = None
    # 已結束、但對話還沒從 Brain 清掉的場次數（只算這位管理員能管的）。
    # 按關閉或 POST /session/cleanup 會再清一次。
    cleanup_pending: int = 0


class CloseLoadtestResponse(LoadtestStatus):
    # 這次從 Brain 刪掉的對話數；Brain 連不上時那幾場留到下次關閉或清理再清。
    conversations_deleted: int = 0


class JoinLoadtestRequest(_StrictModel):
    # 已經登入別的帳號（例如主持人自己）時，前台先問過使用者才帶 true。
    replace_existing: bool = False


class JoinLoadtestResponse(BaseModel):
    project_id: str
    closes_at: str
    remaining_seconds: int


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _remaining(until: str, now: datetime) -> int:
    return max(0, ceil((datetime.fromisoformat(until) - now).total_seconds()))


def _can_manage(admin: CurrentAccount, session: LoadtestSession) -> bool:
    return admin.user.role is AccountRole.ROOT or session.opened_by == admin.user.id


def _pending_cleanup(
    runtime: AuthRuntime, admin: CurrentAccount,
) -> tuple[LoadtestSession, ...]:
    return tuple(
        session for session in runtime.loadtest.pending_cleanup()
        if _can_manage(admin, session)
    )


def _status(
    state: OpenLoadtest | None,
    now: datetime,
    admin: CurrentAccount,
    runtime: AuthRuntime,
) -> LoadtestStatus:
    pending = len(_pending_cleanup(runtime, admin))
    if state is None:
        return LoadtestStatus(open=False, cleanup_pending=pending)
    session = state.session
    visible = _can_manage(admin, session)
    return LoadtestStatus(
        open=True,
        project_id=session.project_id if visible else None,
        opened_at=session.opened_at if visible else None,
        closes_at=session.closes_at,
        remaining_seconds=_remaining(session.closes_at, now),
        opened_by_you=session.opened_by == admin.user.id,
        joins=runtime.loadtest_joins.get(session.id) if visible else None,
        cleanup_pending=pending,
    )


@loadtest_router.get("/session", response_model=LoadtestStatus)
def get_loadtest(
    response: Response,
    admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> LoadtestStatus:
    response.headers["Cache-Control"] = "no-store"
    now = _now()
    runtime.loadtest.end_stale(now)
    return _status(runtime.loadtest.current(now), now, admin, runtime)


def _abandon_open(
    runtime: AuthRuntime,
    *,
    session_id: str,
    batch_id: str | None,
    admin: CurrentAccount,
) -> None:
    # 補救失敗只記 log：呼叫端要拋的是原本的錯誤，不能被這裡的錯誤蓋掉。
    if batch_id is not None:
        try:
            runtime.temporary_accounts.revoke_batch(batch_id, actor_id=admin.user.id)
        except Exception:
            logger.exception("loadtest_open_cleanup_revoke_failed batch_id=%s", batch_id)
    try:
        runtime.loadtest.close(session_id, closed_by=admin.user.id, now=_now())
    except Exception:
        logger.exception("loadtest_open_cleanup_close_failed session_id=%s", session_id)


@loadtest_router.post(
    "/session", response_model=LoadtestStatus, status_code=status.HTTP_201_CREATED,
)
def open_loadtest(
    body: OpenLoadtestRequest,
    response: Response,
    admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> LoadtestStatus:
    response.headers["Cache-Control"] = "no-store"
    if runtime.loadtest.current(_now()) is not None:
        raise HTTPException(status_code=409, detail="A load test is already open")
    # bcrypt 放在任何交易之外：五次雜湊期間不佔著 auth DB 的寫入鎖。
    # 密碼不保存也不回傳：這批帳號只能經 join 拿工作階段。
    _, credentials = new_batch_credentials(runtime, keep_password=False)
    now = _now()
    duration = timedelta(minutes=body.duration_minutes)
    closes_at = now + duration
    try:
        session_id = runtime.loadtest.reserve(
            project_id=body.project_id,
            opened_by=admin.user.id,
            now=now,
            closes_at=closes_at,
        )
    except LoadtestAlreadyOpenError as exc:
        raise HTTPException(status_code=409, detail="A load test is already open") from exc

    batch_id: str | None = None
    try:
        # 建立時就啟用：之後每個人進場只簽 token，不再寫 auth DB。
        # 只給問答用：不開後台、不當展示機台、不開 AI 整理與網路搜尋。
        batch = runtime.temporary_accounts.create_batch(
            created_by=admin.user.id,
            credentials=credentials,
            grants=body.grants(),
            defaults=body.defaults(),
            duration_seconds=int(duration.total_seconds()),
            loadtest=True,
            activate_at=now,
        )
        batch_id = batch.batch.id
        runtime.loadtest.attach_batch(
            session_id, batch_id, [account.user.id for account in batch.accounts],
        )
    except BaseException as exc:
        _abandon_open(runtime, session_id=session_id, batch_id=batch_id, admin=admin)
        if isinstance(exc, AccountPolicyError):
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if isinstance(exc, (InvalidResourceGrantError, UserNotFoundError, ValueError)):
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if isinstance(exc, LoadtestPlaceholderLostError):
            # 開到一半被關掉（或占位放超過時限被下一次開放收走）。
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise
    return LoadtestStatus(
        open=True,
        project_id=body.project_id,
        opened_at=now.isoformat(),
        closes_at=closes_at.isoformat(),
        remaining_seconds=_remaining(closes_at.isoformat(), now),
        opened_by_you=True,
        joins=0,
        cleanup_pending=len(_pending_cleanup(runtime, admin)),
    )


def _delete_conversations(
    runtime: AuthRuntime, project_id: str, user_ids: Sequence[str],
) -> int | None:
    """Ask Brain to delete what these accounts started in the project; None when it failed."""
    config = runtime.config
    try:
        response = httpx.post(
            f"{config.brain_url.rstrip('/')}/brain/internal/conversations/delete-owned",
            # Brain 記的開啟者是 <principal 類型>:<id>；壓測帳號走登入 cookie，類型是 user。
            json={
                "project_id": project_id,
                "owners": [f"user:{user_id}" for user_id in user_ids],
            },
            headers={"X-Internal-Token": config.gateway_internal_token},
            timeout=_BRAIN_CLEANUP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return int(response.json()["deleted"])
    except Exception:  # noqa: BLE001 - 清不掉不能讓關閉失敗，留到下次再清
        logger.warning(
            "loadtest_cleanup_failed project_id=%s", project_id, exc_info=True,
        )
        return None


def _session_owners(runtime: AuthRuntime, session: LoadtestSession) -> tuple[str, ...]:
    if session.account_ids is not None:
        return session.account_ids
    # 開放時還沒記帳號的舊場次：從批次查，帳號被刪掉的就查不到了。
    if session.batch_id is None:
        return ()
    return runtime.loadtest.batch_user_ids(session.batch_id)


def _clear_ended(
    runtime: AuthRuntime, admin: CurrentAccount, now: datetime,
) -> tuple[int, int]:
    """Delete conversations of every ended session this admin may manage: (deleted, still pending).

    第一次呼叫 Brain 失敗就停：Brain 卡住時每場要等到逾時，剩下的留著下次再清。
    """
    deleted = 0
    cleared: set[str] = set()
    pending = _pending_cleanup(runtime, admin)
    brain_ok = True
    for session in pending:
        user_ids = _session_owners(runtime, session)
        if not user_ids:
            # 空清單在 Brain 那邊會被拒絕；不能當成清完，留著讓人看得到。
            logger.warning("loadtest_cleanup_no_accounts session_id=%s", session.id)
            continue
        result = _delete_conversations(runtime, session.project_id, user_ids)
        if result is None:
            brain_ok = False
            break
        deleted += result
        cleared.add(session.id)
        runtime.loadtest.mark_cleared(session.id, now=_now())
        logger.info(
            "loadtest_conversations_cleared session_id=%s deleted=%s",
            session.id, result,
        )
    if brain_ok:
        deleted += _resweep(runtime, admin, now, skip=cleared)
    return deleted, len(pending) - len(cleared)


def _resweep(
    runtime: AuthRuntime, admin: CurrentAccount, now: datetime, *, skip: set[str],
) -> int:
    """Delete again for sessions cleared recently; failures only log, cleared_at stays."""
    deleted = 0
    for session in runtime.loadtest.recently_cleared(now, within=_RESWEEP_WINDOW):
        if session.id in skip or not _can_manage(admin, session):
            continue
        user_ids = _session_owners(runtime, session)
        if not user_ids:
            continue
        result = _delete_conversations(runtime, session.project_id, user_ids)
        if result is None:
            break
        deleted += result
        if result:
            logger.info(
                "loadtest_conversations_reswept session_id=%s deleted=%s",
                session.id, result,
            )
    return deleted


@loadtest_router.post("/session/close", response_model=CloseLoadtestResponse)
def close_loadtest(
    response: Response,
    admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> CloseLoadtestResponse:
    """Close the open load test, then delete the conversations of every ended one.

    順序固定：先撤銷（所有人的工作階段當場失效）、再記關閉，最後才請 Brain 刪對話。
    Brain 連不上時關閉照樣成立，那幾場留著 cleared_at 為空，下次關閉或清理再清；
    到期、在帳號頁被撤銷、或被下一次開放自動結案的場次也是這樣補清。
    """
    response.headers["Cache-Control"] = "no-store"
    now = _now()
    runtime.loadtest.end_stale(now)
    # 結案之後還沒關的只剩進行中的那場，或開放途中的占位（還沒有批次可撤銷）。
    session = runtime.loadtest.unclosed()
    if session is not None:
        if not _can_manage(admin, session):
            raise HTTPException(
                status_code=403,
                detail="Only ROOT or the administrator who opened it can close it",
            )
        if session.batch_id is not None:
            # 撤銷會停用帳號並讓已簽出的 token 全部失效；撤銷成功才記下關閉，
            # 失敗就讓錯誤照常傳出去，不能讓主持人以為已經關了。
            try:
                runtime.temporary_accounts.revoke_batch(
                    session.batch_id, actor_id=admin.user.id,
                )
            except AccountPolicyError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except (TemporaryCredentialNotFoundError, UserNotFoundError) as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        runtime.loadtest.close(session.id, closed_by=admin.user.id, now=now)
    deleted, pending = _clear_ended(runtime, admin, now)
    return CloseLoadtestResponse(
        open=False, conversations_deleted=deleted, cleanup_pending=pending,
    )


@loadtest_router.post("/session/cleanup", response_model=CloseLoadtestResponse)
def cleanup_loadtest(
    response: Response,
    admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> CloseLoadtestResponse:
    """Delete the conversations of ended sessions only; a running test is never touched.

    別人開著的壓測照樣進行，這裡只清這位管理員能管的、已經結束的場次。
    """
    response.headers["Cache-Control"] = "no-store"
    now = _now()
    runtime.loadtest.end_stale(now)
    deleted, _ = _clear_ended(runtime, admin, now)
    status_now = _status(runtime.loadtest.current(now), now, admin, runtime)
    return CloseLoadtestResponse(
        **status_now.model_dump(), conversations_deleted=deleted,
    )


def _pick_account(
    request: Request,
    state: OpenLoadtest,
    runtime: AuthRuntime,
    *,
    replace_existing: bool,
) -> tuple[LoadtestAccount, bool]:
    """The account to sign for, and whether it is the one this browser already had."""
    if not replace_existing:
        existing = session_cookie_account(request, runtime)
        if existing is not None:
            for account in state.accounts:
                if account.user.id == existing.user.id:
                    # 同一支手機重掃：沿用原本的帳號，不要中途換人。
                    return account, True
            raise HTTPException(status_code=409, detail="Signed in as another account")
    # 輪流分到這批還能用的帳號，分散 Brain 每個帳號的請求上限。
    return secrets.choice(state.accounts), False


@loadtest_router.post("/join", response_model=JoinLoadtestResponse)
def join_loadtest(
    request: Request,
    response: Response,
    body: JoinLoadtestRequest | None = Body(default=None),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> JoinLoadtestResponse:
    """Public: hand a session from the open load test's batch to whoever scanned the QR.

    一百支手機同時掃不能變成一百個寫入交易：整支只讀 auth DB，只簽 token。
    """
    # 這支會設 cookie：只收同站請求，別的網站不能偷偷把人換成壓測帳號。
    enforce_same_origin(request)
    response.headers["Cache-Control"] = "no-store"
    body = body or JoinLoadtestRequest()
    now = _now()
    state = runtime.loadtest.current(now)
    if state is None:
        raise HTTPException(status_code=404, detail="No load test is open")
    account, reused = _pick_account(
        request, state, runtime, replace_existing=body.replace_existing,
    )
    # 每個請求驗身分時也會看憑證的到期時間；token 不能活得比它或這場壓測久。
    expires_at = min(
        datetime.fromisoformat(state.session.closes_at),
        datetime.fromisoformat(account.expires_at),
    )
    remaining = max(1, ceil((expires_at - now).total_seconds()))
    capped = min(remaining, runtime.tokens.lifetime_seconds)
    token = runtime.tokens.issue(account.user, now=now, expires_at=expires_at)
    set_session_cookie(response, token, runtime, max_age=capped)
    if not reused:
        # 數字只在這場開著時顯示；多留一小時只是讓計數自己過期，不必另外清。
        runtime.loadtest_joins.add(
            state.session.id,
            ttl_seconds=_remaining(state.session.closes_at, now) + 3600,
        )
    return JoinLoadtestResponse(
        project_id=state.session.project_id,
        closes_at=state.session.closes_at,
        remaining_seconds=capped,
    )
