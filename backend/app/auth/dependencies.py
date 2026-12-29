"""FastAPI authentication, authorization, and cookie CSRF dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, WebSocket, status
from starlette.requests import HTTPConnection

from .api_keys_repository import InvalidApiKeyError
from .embed import (
    EMBED_KEY_HEADER,
    authorize_embed_request,
    embed_user_record,
)
from .models import (
    AccountRole,
    AccountType,
    ApiKeyRecord,
    EmbedKeyRecord,
    TemporaryCredentialRecord,
    UserRecord,
    has_admin_portal_access,
    has_web_search_access,
    is_at_least_admin,
)
from .runtime import AuthRuntime, get_auth_runtime
from .settings_repository import TRIAL_CLOSED, TRIAL_OPEN_KEY
from .speech_service import ensure_speech_service_route, is_speech_service
from .tokens import InvalidSessionTokenError

_SESSION_COOKIE_NAME = "openvman_session"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_INVALID_SESSION_DETAIL = "Invalid or expired session"
WEB_SEARCH_HEADER = "X-OpenVMan-Web-Search"


class AuthTransport(StrEnum):
    BEARER = "bearer"
    COOKIE = "cookie"
    EMBED_KEY = "embed_key"
    API_KEY = "api_key"


@dataclass(frozen=True, slots=True)
class CurrentAccount:
    user: UserRecord
    transport: AuthTransport
    temporary_credential: TemporaryCredentialRecord | None = None
    embed_key: EmbedKeyRecord | None = None
    api_key: ApiKeyRecord | None = None


def web_search_header_value(current: CurrentAccount | None) -> str:
    if current is None:
        return "0"
    enabled = (
        current.embed_key.web_search_access
        if current.embed_key is not None
        else has_web_search_access(current.user)
    )
    return "1" if enabled else "0"


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=_INVALID_SESSION_DETAIL,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _extract_bearer(connection: HTTPConnection) -> str | None:
    authorization = connection.headers.get("authorization")
    if authorization is None:
        return None
    scheme, separator, value = authorization.partition(" ")
    if scheme.casefold() != "bearer" or not separator or not value.strip():
        raise _unauthorized()
    return value.strip()


def _request_origin(connection: HTTPConnection) -> tuple[str, str]:
    forwarded_proto = connection.headers.get("x-forwarded-proto", "")
    scheme = forwarded_proto.split(",", maxsplit=1)[0].strip() or connection.url.scheme
    scheme = {"ws": "http", "wss": "https"}.get(scheme.casefold(), scheme)
    return scheme.casefold(), connection.headers.get("host", "").casefold()


def enforce_same_origin(connection: HTTPConnection) -> None:
    origin = connection.headers.get("origin")
    if not origin:
        raise HTTPException(status_code=403, detail="Same-origin request required")
    parsed = urlsplit(origin)
    request_scheme, request_host = _request_origin(connection)
    if (
        parsed.scheme.casefold() != request_scheme
        or parsed.netloc.casefold() != request_host
    ):
        raise HTTPException(status_code=403, detail="Same-origin request required")


def _authenticate_embed_key(
    connection: HTTPConnection,
    runtime: AuthRuntime,
    embed_key_id: str,
) -> CurrentAccount:
    """Authenticate an embed key and apply every embed gate before the handler."""
    record = runtime.embed_keys.get(embed_key_id)
    authorize_embed_request(
        record,
        method=connection.scope.get("method", "GET"),
        path=connection.scope["path"],
        origin=connection.headers.get("origin", ""),
        repository=runtime.embed_keys,
        # 後台關掉試用時，已經發出去的試用金鑰也要馬上停；一般金鑰不會讀這個設定。
        trial_open=lambda: (
            runtime.config.trial_enabled
            and runtime.settings.get(TRIAL_OPEN_KEY) != TRIAL_CLOSED
        ),
    )
    assert record is not None  # authorize_embed_request 已排除 None
    current = CurrentAccount(
        user=embed_user_record(record),
        transport=AuthTransport.EMBED_KEY,
        embed_key=record,
    )
    connection.state.current_account = current
    # Key 綁死專案，下游 proxy 直接讀這個值，不再信任 client 帶的 project_id。
    connection.state.resolved_project_id = record.project_id
    return current


def _enforce_api_key_rate_limit(runtime: AuthRuntime, key_id: str) -> None:
    limiter = getattr(runtime, "api_key_requests", None)
    if limiter is None:
        return
    retry_after = limiter.retry_after(key_id)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="API key rate limit exceeded",
            headers={"Retry-After": str(retry_after)},
        )
    limiter.record_failure(key_id)


def _authenticate_connection(
    connection: HTTPConnection,
    runtime: AuthRuntime,
    *,
    require_cookie_origin: bool,
) -> CurrentAccount:
    embed_key_id = connection.headers.get(EMBED_KEY_HEADER, "").strip()
    if embed_key_id:
        return _authenticate_embed_key(connection, runtime, embed_key_id)

    bearer = _extract_bearer(connection)
    if bearer is not None:
        token = bearer
        transport = AuthTransport.BEARER
        if token.startswith("ovk_"):
            try:
                user, api_key = runtime.api_keys.authenticate(token)
            except InvalidApiKeyError as exc:
                raise _unauthorized() from exc
            ensure_speech_service_route(user, runtime.config, connection)
            # 內網所有呼叫端共用這一把，每分鐘上限會互相擠掉；它有自己的同時數上限。
            if not is_speech_service(user, runtime.config):
                _enforce_api_key_rate_limit(runtime, api_key.key_id)
            current = CurrentAccount(
                user=user, transport=AuthTransport.API_KEY, api_key=api_key
            )
            connection.state.current_account = current
            return current
    else:
        token = connection.cookies.get(_SESSION_COOKIE_NAME, "")
        transport = AuthTransport.COOKIE
    if not token:
        raise _unauthorized()

    user = _token_user(runtime, token)
    ensure_speech_service_route(user, runtime.config, connection)
    if transport is AuthTransport.COOKIE and require_cookie_origin:
        enforce_same_origin(connection)

    current = CurrentAccount(
        user=user,
        transport=transport,
        temporary_credential=_live_temporary_credential(runtime, user),
    )
    connection.state.current_account = current
    return current


def _token_user(runtime: AuthRuntime, token: str) -> UserRecord:
    try:
        claims = runtime.tokens.decode(token)
    except InvalidSessionTokenError as exc:
        raise _unauthorized() from exc

    user = runtime.users.get_by_id(claims.subject)
    if (
        user is None
        or user.disabled
        or user.role is not claims.role
        or user.account_type is not claims.account_type
        or user.token_version != claims.token_version
    ):
        raise _unauthorized()
    return user


def _live_temporary_credential(
    runtime: AuthRuntime,
    user: UserRecord,
) -> TemporaryCredentialRecord | None:
    if user.account_type is not AccountType.TEMPORARY:
        return None
    temporary_credential = runtime.temporary_accounts.get_credential_for_user(
        user.id
    )
    if temporary_credential is None or temporary_credential.expires_at is None:
        raise _unauthorized()
    try:
        expires_at = datetime.fromisoformat(temporary_credential.expires_at)
    except ValueError as exc:
        raise _unauthorized() from exc
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc):
        raise _unauthorized()
    return temporary_credential


def session_cookie_account(
    connection: HTTPConnection,
    runtime: AuthRuntime,
) -> CurrentAccount | None:
    """The account behind a valid ``openvman_session`` cookie, or None; read-only.

    只看 cookie：API key 驗證會寫使用次數、embed key 會記額度，用來判斷「這個瀏覽器
    是不是已經登入別的帳號」不能有這些副作用，也不必理會 Bearer。
    """
    token = connection.cookies.get(_SESSION_COOKIE_NAME, "")
    if not token:
        return None
    try:
        user = _token_user(runtime, token)
        credential = _live_temporary_credential(runtime, user)
    except HTTPException:
        return None
    return CurrentAccount(
        user=user,
        transport=AuthTransport.COOKIE,
        temporary_credential=credential,
    )


def authenticate_request(request: Request, runtime: AuthRuntime) -> CurrentAccount:
    return _authenticate_connection(
        request,
        runtime,
        require_cookie_origin=request.method not in _SAFE_METHODS,
    )


def authenticate_websocket(
    websocket: WebSocket,
    runtime: AuthRuntime,
) -> CurrentAccount:
    """Authenticate a WebSocket before accept; cookie upgrades must be same-origin."""
    return _authenticate_connection(
        websocket,
        runtime,
        require_cookie_origin=not bool(_extract_bearer(websocket)),
    )


def get_current_account(
    request: Request,
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> CurrentAccount:
    existing = getattr(request.state, "current_account", None)
    if isinstance(existing, CurrentAccount):
        return existing
    return authenticate_request(request, runtime)


def require_admin(
    current: CurrentAccount = Depends(get_current_account),
) -> CurrentAccount:
    if not is_at_least_admin(current.user.role):
        raise HTTPException(status_code=403, detail="Administrator access required")
    return current


def require_admin_portal_access(
    current: CurrentAccount = Depends(get_current_account),
) -> CurrentAccount:
    if not has_admin_portal_access(current.user):
        raise HTTPException(
            status_code=403,
            detail="此帳號沒有進入管理後台的權限",
        )
    return current


def require_root(
    current: CurrentAccount = Depends(get_current_account),
) -> CurrentAccount:
    if current.user.role is not AccountRole.ROOT:
        raise HTTPException(status_code=403, detail="ROOT access required")
    return current
