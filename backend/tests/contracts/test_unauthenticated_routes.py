"""Require an explicit decision for routes without mandatory auth dependencies."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
from fastapi import FastAPI, Request, routing
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route, WebSocketRoute
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.auth import routes as auth_routes
from app.auth.api_key_routes import require_key_management_session
from app.auth.client_ip import client_ip
from app.auth.dependencies import (
    authenticate_request,
    authenticate_websocket,
    get_current_account,
    require_admin,
    require_admin_portal_access,
    require_root,
)
from tests.api.test_main import _load_main

AUTH_DEPENDENCIES = frozenset(
    {
        authenticate_request,
        authenticate_websocket,
        get_current_account,
        require_admin,
        require_admin_portal_access,
        require_key_management_session,
        require_root,
    }
)

LOGIN_ROUTES = (
    "/api/v1/auth/login",
    "/api/v1/auth/admin-login",
    "/api/v1/auth/temporary-login",
    "/api/v1/auth/admin-temporary-login",
)
PUBLIC_ROUTES = {
    **{
        (method, path): "FastAPI 內建 API 文件、契約與 OAuth 重新導向。"
        for path in ("/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc")
        for method in ("GET", "HEAD")
    },
    **{
        ("POST", path): "登入前可呼叫，由登入 handler 計算失敗次數並限流。"
        for path in LOGIN_ROUTES
    },
    ("GET", "/api/v1/auth/session"): "前台啟動時查詢登入狀態，匿名只回空帳號。",
    ("GET", "/api/v1/characters"): "只讀公開人物清單。",
    ("GET", "/api/v1/public/avatar/mouth-engines"): "只讀公開人物清單可見的嘴型設定。",
    (
        "GET",
        "/static/characters/{char_id}/{file_path:path}",
    ): "公開人物靜態檔，私有檔案由 handler 驗權。",
    ("GET", "/healthz"): "Backend 健康檢查。",
    ("GET", "/api/v1/health"): "Brain 健康檢查。",
    ("GET", "/metrics"): "服務監控端點。",
    ("GET", "/metrics/prometheus"): "Prometheus 採集端點。",
    (
        "POST",
        "/api/v1/loadtest/join",
    ): "掃 QR 進場，由 handler 檢查同站來源與開放中的壓測場次。",
    (
        "POST",
        "/api/v1/trials",
    ): "官網伺服器建立試用，由 handler 驗試用服務密鑰，猜錯依來源 IP 限流。",
    (
        "POST",
        "/api/v1/trials/contact",
    ): "官網伺服器取回聯絡資料，由 handler 驗試用服務密鑰，依來源 IP 限流。",
    ("POST", "/api/v1/knowledge/fetch"): "由 FailClosedAuthMiddleware 驗證身分。",
    ("GET", "/api/v1/vision/health"): "由 FailClosedAuthMiddleware 驗證身分。",
    ("POST", "/api/v1/vision/reset"): "由 FailClosedAuthMiddleware 驗證身分。",
    ("POST", "/api/v1/documents/convert"): "由 FailClosedAuthMiddleware 驗證身分。",
    ("POST", "/api/v1/internal/enrich"): "內部呼叫，由 handler 驗證內部 token。",
    (
        "GET",
        "/api/v1/internal/model-providers",
    ): "內部呼叫，由 handler 驗證內部 token。",
    ("GET", "/api/v1/internal/a2a/peers"): "內部呼叫，由 handler 驗證內部 token。",
    ("POST", "/api/v1/internal/a2a/tasks"): "內部呼叫，由 handler 驗證內部 token。",
    (
        "POST",
        "/api/v1/internal/a2a/groups/messages",
    ): "內部呼叫，由 handler 驗證內部 token。",
    ("WEBSOCKET", "/api/v1/ws/{client_id}"): "由 handler 呼叫 authenticate_websocket。",
    ("WEBSOCKET", "/api/v1/asr/stream"): "由 handler 呼叫 authenticate_websocket。",
    **{
        (method, "/api/v1/{path:path}"): (
            "由 brain_proxy._catchall_current_account 驗證，允許公開健康檢查。"
        )
        for method in ("DELETE", "GET", "OPTIONS", "PATCH", "POST", "PUT")
    },
}

_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture()
def proxy_trust():
    compose = (_ROOT / "docker-compose.yml").read_text()
    default = re.search(
        r"(?m)^\s*- FORWARDED_ALLOW_IPS=\$\{FORWARDED_ALLOW_IPS:-([^}]+)\}", compose
    )
    assert default
    return default[1]


_DOCKER_PROXY = ("172.18.0.5", 50000)


def _requires_auth(dependant) -> bool:
    return any(
        dep.call in AUTH_DEPENDENCIES or _requires_auth(dep)
        for dep in dependant.dependencies
    )


def _routes_without_auth_dependency(app: FastAPI) -> set[tuple[str, str]]:
    # FastAPI 0.137 開始保留巢狀 router，以 effective context 讀取完整路徑及依賴。
    return _collect_routes(app.routes, "")


def _collect_routes(routes, prefix):
    iter_contexts = getattr(routing, "iter_route_contexts", None)
    result = set()
    for route in iter_contexts(routes) if iter_contexts else routes:
        original = getattr(route, "original_route", route)
        path = prefix + route.path
        if isinstance(original, Mount):
            if original.routes:
                result.update(_collect_routes(original.routes, path))
            else:
                result.add(("MOUNT", path))
            continue
        if isinstance(original, (APIRoute, APIWebSocketRoute)) and _requires_auth(
            route.dependant
        ):
            continue
        if isinstance(original, (Route, WebSocketRoute)):
            methods = route.methods if isinstance(original, Route) else {"WEBSOCKET"}
            result.update((method, path) for method in methods or {"*"})
    return result


def test_routes_without_auth_dependencies_are_documented(monkeypatch):
    module, _ = _load_main(monkeypatch)
    routes = _routes_without_auth_dependency(module.app)
    assert all(reason.strip() for reason in PUBLIC_ROUTES.values()), "理由空白"
    missing = sorted(routes - PUBLIC_ROUTES.keys())
    stale = sorted(PUBLIC_ROUTES.keys() - routes)
    assert not (missing or stale), (
        "沒有驗證依賴的對外路由要寫進 PUBLIC_ROUTES 附理由。"
        f" 缺少條目 {missing!r}。過期條目 {stale!r}。"
    )


@pytest.mark.requires_repo_root
@pytest.mark.parametrize("path", LOGIN_ROUTES)
def test_login_limits_failures_from_the_same_client(monkeypatch, path, proxy_trust):
    module, _ = _load_main(monkeypatch)
    monkeypatch.setattr(auth_routes, "verify_password", lambda *_: False)
    # TestClient 直接呼叫 ASGI app，所以要補上 uvicorn 平時加的這一層。
    app = ProxyHeadersMiddleware(module.app, trusted_hosts=proxy_trust)
    client = TestClient(app, client=_DOCKER_PROXY)
    payload = {"password": "wrong-password"}
    if "temporary-login" not in path:
        payload["username"] = "test-login"

    headers = {"X-Forwarded-For": "10.9.0.5, 172.18.0.1"}
    for _ in range(5):
        assert client.post(path, json=payload, headers=headers).status_code == 401

    blocked = client.post(path, json=payload, headers=headers)
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0
    assert blocked.json() == {"detail": "嘗試太多次，請稍後再試"}

    other_client = {"X-Forwarded-For": "10.9.0.6, 172.18.0.1"}
    response = client.post(path, json=payload, headers=other_client)
    assert response.status_code == 401


def test_login_openapi_documents_retry_after(monkeypatch):
    module, _ = _load_main(monkeypatch)
    schema = get_openapi(title="Backend", version="test", routes=module.app.routes)
    for path in LOGIN_ROUTES:
        response = schema["paths"][path]["post"]["responses"]["429"]
        assert response["headers"]["Retry-After"]["schema"]["type"] == "integer"


@pytest.mark.requires_repo_root
def test_proxy_headers_ignore_addresses_before_the_untrusted_client(proxy_trust):
    app = FastAPI()

    @app.get("/")
    def origin(request: Request):
        return client_ip(request)

    wrapped = ProxyHeadersMiddleware(app, trusted_hosts=proxy_trust)
    client = TestClient(wrapped, client=_DOCKER_PROXY)
    response = client.get(
        "/", headers={"X-Forwarded-For": "1.2.3.4, 9.9.9.9, 172.18.0.1"}
    )
    assert response.json() == "9.9.9.9"

    direct = TestClient(wrapped, client=("10.9.0.5", 50000))
    response = direct.get("/", headers={"X-Forwarded-For": "1.2.3.4"})
    assert response.json() == "10.9.0.5"


def test_nested_and_plain():
    app = FastAPI()
    child = FastAPI()
    child.add_route("/plain", lambda request: None, methods=["GET"])
    app.mount("/child", child)
    app.mount("/opaque", lambda scope, receive, send: None)
    routes = _routes_without_auth_dependency(app)
    assert ("GET", "/child/plain") in routes
    assert ("MOUNT", "/opaque") in routes


@pytest.mark.requires_repo_root
def test_default_proxy_networks(proxy_trust):
    assert proxy_trust == "127.0.0.1,172.16.0.0/12"


def test_blank_reason(monkeypatch):
    monkeypatch.setitem(PUBLIC_ROUTES, ("GET", "/healthz"), "  ")
    with pytest.raises(AssertionError, match="理由空白"):
        test_routes_without_auth_dependencies_are_documented(monkeypatch)


def _check_startup(script):
    commands = [
        shlex.split(line, comments=True)
        for line in script.replace("\\\n", " ").splitlines()
    ]
    launches = [cmd for cmd in commands if cmd[:1] == ["exec"]]
    assert len(launches) >= 2
    assert all(
        cmd[1] == "uvicorn" and "--no-proxy-headers" not in cmd for cmd in launches
    )
    assert not any("gunicorn" in cmd for cmd in commands)


@pytest.mark.requires_repo_root
def test_backend_startup():
    script = (_ROOT / "backend/docker/start-backend-container.sh").read_text()
    _check_startup(script)
    for bad in ("gunicorn", "uvicorn --no-proxy-headers"):
        with pytest.raises(AssertionError):
            _check_startup(script.replace("exec uvicorn", "exec " + bad, 1))
