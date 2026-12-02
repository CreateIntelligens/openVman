"""Open the official frontend to colleagues for a load test, without a login.

主持人（admin／ROOT）開放時建一批臨時帳號，只授權指定的測試專案；同事掃印好的 QR
（`/loadtest`）時由 join 從這批帳號簽一個工作階段給他。關閉時撤銷這批帳號，所有人的
工作階段當場失效。規劃見 docs/plans/loadtest.md。
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from math import ceil

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.auth.account_schemas import (
    AccountDefaultsProfile,
    AccountResourceGrants,
    _StrictModel,
    _defaults_tuple,
    _resource_grants,
)
from app.auth.dependencies import (
    CurrentAccount,
    authenticate_request,
    enforce_same_origin,
    require_admin,
)
from app.auth.policy import AccountPolicyError
from app.auth.repository_errors import InvalidResourceGrantError, UserNotFoundError
from app.auth.routes import _set_session_cookie
from app.auth.runtime import AuthRuntime, get_auth_runtime
from app.auth.temporary_accounts_repository import TemporaryCredentialNotFoundError
from app.auth.temporary_accounts_routes import new_batch_credentials
from app.loadtest.repository import (
    LoadtestAlreadyOpenError,
    LoadtestRepository,
    LoadtestSession,
)

loadtest_router = APIRouter(prefix="/api/v1/loadtest", tags=["Load test"])

ENTRY_PATH = "/loadtest"
_DEFAULT_MINUTES = 120
_MAX_MINUTES = 12 * 60


class OpenLoadtestRequest(_StrictModel):
    """Same grants and defaults as a temporary batch: the project, a voice and a character."""

    grants: AccountResourceGrants
    defaults: AccountDefaultsProfile
    duration_minutes: int = Field(default=_DEFAULT_MINUTES, ge=10, le=_MAX_MINUTES)


class LoadtestStatus(BaseModel):
    open: bool
    entry_path: str = ENTRY_PATH
    project_id: str | None = None
    opened_at: str | None = None
    closes_at: str | None = None
    remaining_seconds: int = 0


class JoinLoadtestRequest(_StrictModel):
    # 已經登入別的帳號（例如主持人自己）時，前台先問過使用者才帶 true。
    replace_existing: bool = False


class JoinLoadtestResponse(BaseModel):
    project_id: str
    closes_at: str
    remaining_seconds: int


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _repository(runtime: AuthRuntime) -> LoadtestRepository:
    return LoadtestRepository(runtime.database)


def _remaining(session: LoadtestSession, now: datetime) -> int:
    closes_at = datetime.fromisoformat(session.closes_at)
    return max(0, ceil((closes_at - now).total_seconds()))


def _status(session: LoadtestSession | None, now: datetime) -> LoadtestStatus:
    if session is None:
        return LoadtestStatus(open=False)
    return LoadtestStatus(
        open=True,
        project_id=session.project_id,
        opened_at=session.opened_at,
        closes_at=session.closes_at,
        remaining_seconds=_remaining(session, now),
    )


def _revoke_quietly(runtime: AuthRuntime, batch_id: str, actor_id: str) -> None:
    try:
        runtime.temporary_accounts.revoke_batch(batch_id, actor_id=actor_id)
    except TemporaryCredentialNotFoundError:
        pass


@loadtest_router.get("/session", response_model=LoadtestStatus)
def get_loadtest(
    response: Response,
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> LoadtestStatus:
    response.headers["Cache-Control"] = "no-store"
    now = _now()
    return _status(_repository(runtime).current(now), now)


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
    repository = _repository(runtime)
    now = _now()
    if repository.current(now) is not None:
        raise HTTPException(status_code=409, detail="A load test is already open")
    duration = timedelta(minutes=body.duration_minutes)
    # 只給問答用：不開後台、不當展示機台、不開 AI 整理與網路搜尋。
    _, credentials = new_batch_credentials(runtime)
    try:
        batch = runtime.temporary_accounts.create_batch(
            created_by=admin.user.id,
            credentials=credentials,
            grants=_resource_grants(body.grants),
            defaults=_defaults_tuple(body.defaults),
            duration_seconds=int(duration.total_seconds()),
        )
    except AccountPolicyError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (InvalidResourceGrantError, UserNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    user_ids = tuple(account.user.id for account in batch.accounts)
    try:
        # 開放的當下就啟用：之後每個人進場只簽 token，不再寫 auth DB。
        for user_id in user_ids:
            runtime.temporary_accounts.activate(user_id=user_id, now=now)
        session = repository.open(
            project_id=body.defaults.project_id,
            batch_id=batch.batch.id,
            user_ids=user_ids,
            opened_by=admin.user.id,
            now=now,
            closes_at=now + duration,
        )
    except LoadtestAlreadyOpenError as exc:
        _revoke_quietly(runtime, batch.batch.id, admin.user.id)
        raise HTTPException(status_code=409, detail="A load test is already open") from exc
    except BaseException:
        _revoke_quietly(runtime, batch.batch.id, admin.user.id)
        raise
    return _status(session, now)


@loadtest_router.post("/session/close", response_model=LoadtestStatus)
def close_loadtest(
    response: Response,
    admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> LoadtestStatus:
    response.headers["Cache-Control"] = "no-store"
    repository = _repository(runtime)
    now = _now()
    session = repository.current(now)
    if session is None:
        return LoadtestStatus(open=False)
    try:
        # 撤銷會停用帳號並讓已簽出的 token 全部失效；帳號頁已先撤銷過也照樣關得掉。
        _revoke_quietly(runtime, session.batch_id, admin.user.id)
    except AccountPolicyError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    repository.close(session.id, closed_by=admin.user.id, now=now)
    return LoadtestStatus(open=False)


def _existing_account(request: Request, runtime: AuthRuntime) -> CurrentAccount | None:
    try:
        return authenticate_request(request, runtime)
    except HTTPException:
        return None


@loadtest_router.post("/join", response_model=JoinLoadtestResponse)
def join_loadtest(
    body: JoinLoadtestRequest,
    request: Request,
    response: Response,
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> JoinLoadtestResponse:
    """Public: hand a session from the open load test's batch to whoever scanned the QR."""
    # 這支會設 cookie：只收同站請求，別的網站不能偷偷把人換成壓測帳號。
    enforce_same_origin(request)
    response.headers["Cache-Control"] = "no-store"
    now = _now()
    session = _repository(runtime).current(now)
    if session is None:
        raise HTTPException(status_code=404, detail="No load test is open")

    existing = _existing_account(request, runtime)
    if (
        existing is not None
        and existing.user.id not in session.user_ids
        and not body.replace_existing
    ):
        raise HTTPException(status_code=409, detail="Signed in as another account")

    # 輪流分到這批的 5 個帳號，分散 Brain 每個帳號的請求上限。
    user = runtime.users.get_by_id(secrets.choice(session.user_ids))
    if user is None or user.disabled:
        # 這批已在帳號頁被撤銷：對掃 QR 的人來說就是沒有開放。
        raise HTTPException(status_code=404, detail="No load test is open")
    credential = runtime.temporary_accounts.get_credential_for_user(user.id)
    if credential is None or credential.expires_at is None:
        raise HTTPException(status_code=404, detail="No load test is open")
    # 每個請求驗身分時也會看這個到期時間；token 不能活得比它久。
    expires_at = min(
        datetime.fromisoformat(session.closes_at),
        datetime.fromisoformat(credential.expires_at),
    )
    if expires_at <= now:
        raise HTTPException(status_code=404, detail="No load test is open")
    remaining = max(1, ceil((expires_at - now).total_seconds()))
    token = runtime.tokens.issue(user, now=now, expires_at=expires_at)
    _set_session_cookie(response, token, runtime, max_age=remaining)
    return JoinLoadtestResponse(
        project_id=session.project_id,
        closes_at=session.closes_at,
        remaining_seconds=remaining,
    )
