"""Open the official frontend to colleagues for a load test, without a login.

主持人（admin／ROOT）開放時建一批臨時帳號，只授權指定的測試專案；同事掃印好的 QR
（`/loadtest`）時由 join 從這批帳號簽一個工作階段給他。關閉時撤銷這批帳號，所有人的
工作階段當場失效。規劃見 docs/plans/loadtest.md。
"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from math import ceil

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


def _status(
    state: OpenLoadtest | None,
    now: datetime,
    admin: CurrentAccount,
) -> LoadtestStatus:
    if state is None:
        return LoadtestStatus(open=False)
    session = state.session
    visible = _can_manage(admin, session)
    return LoadtestStatus(
        open=True,
        project_id=session.project_id if visible else None,
        opened_at=session.opened_at if visible else None,
        closes_at=session.closes_at,
        remaining_seconds=_remaining(session.closes_at, now),
        opened_by_you=session.opened_by == admin.user.id,
    )


@loadtest_router.get("/session", response_model=LoadtestStatus)
def get_loadtest(
    response: Response,
    admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> LoadtestStatus:
    response.headers["Cache-Control"] = "no-store"
    now = _now()
    return _status(runtime.loadtest.current(now), now, admin)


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
        runtime.loadtest.attach_batch(session_id, batch_id)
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
    )


@loadtest_router.post("/session/close", response_model=LoadtestStatus)
def close_loadtest(
    response: Response,
    admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> LoadtestStatus:
    response.headers["Cache-Control"] = "no-store"
    now = _now()
    state = runtime.loadtest.current(now)
    if state is not None:
        session = state.session
    else:
        # 開放途中（或途中當掉）的占位還沒有批次可撤銷，有權限的人直接關掉。
        session = runtime.loadtest.unclosed()
        if session is None or session.batch_id is not None:
            return LoadtestStatus(open=False)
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
    return LoadtestStatus(open=False)


def _pick_account(
    request: Request,
    state: OpenLoadtest,
    runtime: AuthRuntime,
    *,
    replace_existing: bool,
) -> LoadtestAccount:
    if not replace_existing:
        existing = session_cookie_account(request, runtime)
        if existing is not None:
            for account in state.accounts:
                if account.user.id == existing.user.id:
                    # 同一支手機重掃：沿用原本的帳號，不要中途換人。
                    return account
            raise HTTPException(status_code=409, detail="Signed in as another account")
    # 輪流分到這批還能用的帳號，分散 Brain 每個帳號的請求上限。
    return secrets.choice(state.accounts)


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
    account = _pick_account(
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
    return JoinLoadtestResponse(
        project_id=state.session.project_id,
        closes_at=state.session.closes_at,
        remaining_seconds=capped,
    )
