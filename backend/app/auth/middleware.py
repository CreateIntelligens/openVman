"""Fail-closed HTTP authentication middleware with a narrow public allowlist."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware

from app.cors import api_cors_headers, origin_allowed
from app.trial.errors import CONTACT_PATH, CREATE_PATH, TrialError, is_trial_path

from .dependencies import CurrentAccount, authenticate_request
from .embed import EMBED_KEY_HEADER, cors_headers, is_preflight_target
from .loadtest_access import LOADTEST_DENIED_DETAIL, loadtest_route_allowed
from .policy import is_vendor_account
from .runtime import AuthRuntime, get_auth_runtime
from .vendor_access import vendor_request_allowed

_PUBLIC_EXACT_PATHS = frozenset(
    {
        "/api/v1/auth/login",
        "/api/v1/auth/session",
        "/api/v1/auth/admin-login",
        "/api/v1/auth/admin-temporary-login",
        "/api/v1/auth/temporary-login",
        # 壓測暫時開放：掃 QR 的人還沒有帳號；開關與身分檢查在路由裡做。
        "/api/v1/loadtest/join",
        "/api/v1/health",
        "/api/v1/characters",
        "/api/v1/public/avatar/mouth-engines",
        "/healthz",
        "/metrics",
        "/metrics/prometheus",
        "/openapi.json",
        "/docs",
        "/redoc",
    }
)
_INTERNAL_AUTH_BYPASS_PATHS = frozenset({
    "/api/v1/internal/enrich",
    "/api/v1/internal/a2a/peers",
    "/api/v1/internal/a2a/tasks",
    "/api/v1/internal/a2a/groups/messages",
    "/api/v1/internal/model-providers",
    # 官網伺服器建立試用與取回聯絡資料，由 handler 驗試用服務密鑰。
    CREATE_PATH,
    CONTACT_PATH,
})
_PUBLIC_PREFIXES = (
    "/static/characters/",
    "/avatar-sdk/",
    "/favicon",
    "/login",
)


def is_public_path(path: str) -> bool:
    return path in _PUBLIC_EXACT_PATHS or path.startswith(_PUBLIC_PREFIXES)


def is_auth_bypass_path(path: str) -> bool:
    """Skip end-user auth for public or separately authenticated routes."""
    return path in _INTERNAL_AUTH_BYPASS_PATHS or is_public_path(path)


class FailClosedAuthMiddleware(BaseHTTPMiddleware):
    """Authenticate every request whose path is not explicitly public."""

    def __init__(self, app, *, runtime: AuthRuntime | None = None) -> None:
        super().__init__(app)
        self._runtime = runtime

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        runtime = self._runtime or get_auth_runtime()
        origin = request.headers.get("origin", "")
        api_cors = origin_allowed(
            getattr(runtime.config, "cors_allowed_origins", ""), origin,
        )
        if (
            api_cors
            and request.method.upper() == "OPTIONS"
            and request.headers.get("access-control-request-method")
        ):
            return Response(status_code=204, headers=api_cors_headers(origin))
        response = await self._dispatch_authenticated(request, call_next)
        # Embed key 的回應已帶自己的 CORS；其餘（API key、錯誤回應）照部署清單補上，
        # 401／429 也要帶，否則瀏覽器擋掉回應，前端讀不到狀態碼。
        if api_cors and "access-control-allow-origin" not in response.headers:
            response.headers.update(api_cors_headers(origin))
        path = request.scope["path"]
        if path == "/api/v1/api-keys" or path.startswith("/api/v1/api-keys/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def _dispatch_authenticated(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # X-Embed-Key 一律先驗，連公開路徑也不例外：金鑰的來源白名單、
        # 額度與角色限制必須套用在它能觸及的每一條路徑上。
        runtime = self._runtime or get_auth_runtime()
        carries_embed_key = bool(request.headers.get(EMBED_KEY_HEADER, "").strip())
        origin = request.headers.get("origin", "")

        # 瀏覽器的 preflight 不會帶自訂標頭（X-Embed-Key 正是它要先問能不能帶的
        # 東西），所以這裡驗不到金鑰，只能用 Origin 對照所有啟用中的金鑰白名單。
        # 讀 Auth DB 與 Redis 都是同步呼叫：放到執行緒跑，資料庫偶爾卡住時只卡這一個請求，
        # 不會讓整個 worker 的 event loop 停住（11/24、11/26 全部 worker 同時卡 1～2 秒）。
        if (
            not carries_embed_key
            and request.method.upper() == "OPTIONS"
            and request.headers.get("access-control-request-method")
            and is_preflight_target(request.scope["path"])
            and await run_in_threadpool(_origin_allowed_by_any_key, runtime, origin)
        ):
            return Response(status_code=204, headers=cors_headers(origin))

        # 路由與代理都看 ASGI 的 path；request.url.path 由字串重組再切開，路徑裡
        # 解碼出的 ? 會把 /api/v1/health%3F/... 截成公開的 /api/v1/health。
        if not carries_embed_key and is_auth_bypass_path(request.scope["path"]):
            return await call_next(request)

        try:
            current = await run_in_threadpool(authenticate_request, request, runtime)
        except HTTPException as exc:
            if (
                exc.status_code == 401
                and not isinstance(exc, TrialError)
                and is_trial_path(request.scope["path"])
            ):
                # 試用頁忘了帶金鑰：一樣回固定的錯誤格式。
                exc = TrialError("INVALID_KEY")
            headers = dict(exc.headers or {})
            # 401/403/429 也要帶 CORS，否則瀏覽器會把回應整個擋掉，
            # SDK 讀不到狀態碼就無法區分金鑰失效與額度用盡。
            if carries_embed_key and await run_in_threadpool(
                _embed_error_gets_cors, runtime, request, origin,
            ):
                headers.update(cors_headers(origin))
            return JSONResponse(
                status_code=exc.status_code,
                content=exc.body() if isinstance(exc, TrialError) else {"detail": exc.detail},
                headers=headers,
            )

        if is_vendor_account(current.user) and not vendor_request_allowed(
            current, request.method, request.scope["path"],
        ):
            return JSONResponse(
                status_code=403,
                content={"detail": "沒有權限使用這個功能。"},
                headers={"X-OpenVMan-Operation-Denied": "1"},
            )
        # 壓測帳號是公開拿得到的工作階段：只放前台問答，專案讀權限能碰到的其他東西都擋。
        if current.user.loadtest and not loadtest_route_allowed(
            request.method, request.scope["path"],
        ):
            return JSONResponse(
                status_code=403,
                content={"detail": LOADTEST_DENIED_DETAIL},
            )

        if not _is_embed_principal(current):
            response = await call_next(request)
            if is_vendor_account(current.user):
                if response.status_code == 403:
                    response.headers["X-OpenVMan-Operation-Denied"] = "1"
                # 內容是上游引擎的錯誤原文，可能帶內網位址。
                if "X-TTS-Fallback-Reason" in response.headers:
                    del response.headers["X-TTS-Fallback-Reason"]
            return response

        origin = request.headers.get("origin", "")
        # Preflight 不必走到 handler：允許清單與金鑰都驗過了就直接回 204。
        if request.method.upper() == "OPTIONS":
            return Response(status_code=204, headers=cors_headers(origin))

        response = await call_next(request)
        response.headers.update(cors_headers(origin))
        return response


def _is_embed_principal(current: CurrentAccount | None) -> bool:
    return current is not None and current.embed_key is not None


def _origin_allowed_by_any_key(runtime: AuthRuntime, origin: str) -> bool:
    return runtime.embed_keys.origin_in_use(origin)


def _embed_error_gets_cors(runtime: AuthRuntime, request: Request, origin: str) -> bool:
    """Echo the origin on embed failures unless the origin itself was the failure.

    金鑰不存在時無從比對白名單，回應內容也只有「金鑰無效」，直接回應即可；
    金鑰存在但 Origin 不在清單上才是真的不該給 CORS。
    """
    if not origin:
        return False
    key = runtime.embed_keys.get(request.headers.get(EMBED_KEY_HEADER, "").strip())
    return key is None or key.allows_origin(origin)
