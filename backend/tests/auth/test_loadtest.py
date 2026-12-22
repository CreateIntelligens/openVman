"""Load test: open the official frontend to colleagues without a login, then close it."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

from app import brain_proxy
from app.auth.loadtest_access import LOADTEST_DENIED_DETAIL
from app.auth.middleware import FailClosedAuthMiddleware
from app.auth.models import AccountRole, AccountType, ResourceType, ResourceVisibility
from app.auth.passwords import hash_password
from app.auth.resources import list_accessible_resources
from app.auth.routes import auth_router
from app.auth.runtime import AuthRuntime, get_auth_runtime
from app.auth.settings_routes import settings_router
from app.auth.temporary_accounts_repository import TemporaryCredentialCreate
from app.auth.temporary_accounts_routes import temporary_accounts_router
from app.auth.users_routes import users_router
from app.gateway import websocket as websocket_routes
from app.loadtest import routes as loadtest_routes
from app.loadtest.repository import LoadtestAlreadyOpenError
from app.loadtest.routes import loadtest_router

# 工作階段 cookie 帶 Secure：測試用 https，cookie 才會送回來。
_BASE_URL = "https://testserver"
_ORIGIN = {"Origin": _BASE_URL}
_PROJECT = "test-project"
_OTHER_PROJECT = "real-project"


@pytest.fixture()
def runtime() -> AuthRuntime:
    # 跟 middleware、Brain 代理與 WebSocket 用同一個 runtime（conftest 指到暫存資料庫），
    # 它們直接呼叫 get_auth_runtime()，不吃 dependency_overrides。
    return get_auth_runtime()


@pytest.fixture()
def brain(monkeypatch) -> list[httpx.Request]:
    received: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        received.append(request)
        return httpx.Response(200, json={"status": "ok"})

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(brain_proxy._http, "get", lambda: upstream)
    return received


@pytest.fixture(autouse=True)
def brain_cleanup(monkeypatch) -> dict:
    """Fake Brain's delete-owned endpoint (sync httpx in the close route)."""
    state: dict = {"calls": [], "fail": False, "deleted": 3}

    def post(url, *, json, headers, timeout):
        state["calls"].append({"url": url, "json": json, "headers": headers})
        if state["fail"]:
            raise httpx.ConnectError("brain is down")
        return httpx.Response(
            200,
            json={"project_id": json["project_id"], "deleted": state["deleted"]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(loadtest_routes.httpx, "post", post)
    return state


@pytest.fixture()
def app(runtime: AuthRuntime, brain) -> FastAPI:
    app = FastAPI()
    app.add_middleware(FailClosedAuthMiddleware, runtime=runtime)
    for router in (
        auth_router, users_router, settings_router, temporary_accounts_router,
        loadtest_router, websocket_routes.router,
        # 萬用路由要最後掛，否則會蓋掉前面的路由。
        brain_proxy.router,
    ):
        app.include_router(router)
    app.dependency_overrides[get_auth_runtime] = lambda: runtime
    return app


@pytest.fixture()
def client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url=_BASE_URL)


@pytest.fixture()
def clock(monkeypatch):
    # 從真實時間起算：token 驗證用的是真實時間，寫死日期過了就會讓關閉測試的 401 假通過。
    state = {"now": datetime.now(timezone.utc)}
    monkeypatch.setattr(loadtest_routes, "_now", lambda: state["now"])
    return state


@pytest.fixture()
def users(runtime: AuthRuntime) -> dict[str, str]:
    root = runtime.users.create_root(username="ai360", password_hash="unused")
    ids = {"root": root.id}
    for name, role in (
        ("admin", AccountRole.ADMIN),
        ("other-admin", AccountRole.ADMIN),
        ("member", AccountRole.USER),
    ):
        ids[name] = runtime.users.create(
            username=name, password_hash="unused", role=role, created_by=root.id,
        ).id
    for resource_type, resource_id in (
        (ResourceType.PROJECT, _PROJECT),
        (ResourceType.PROJECT, _OTHER_PROJECT),
        (ResourceType.AVATAR_CHARACTER, "0713"),
        (ResourceType.CUSTOM_VOICE, "hayley"),
    ):
        runtime.resources.register(
            resource_type=resource_type,
            resource_id=resource_id,
            owner_user_id=None,
            visibility=ResourceVisibility.SYSTEM_PUBLIC,
        )
    return ids


def _bearer(runtime: AuthRuntime, user_id: str) -> dict[str, str]:
    user = runtime.users.get_by_id(user_id)
    assert user is not None
    return {"Authorization": f"Bearer {runtime.tokens.issue(user)}"}


def _open_body(minutes: int = 60, **overrides) -> dict[str, object]:
    return {
        "project_id": _PROJECT,
        "voice_provider": "indextts",
        "voice_id": "hayley",
        "character_id": "0713",
        "duration_minutes": minutes,
        **overrides,
    }


def _open(client, runtime, users, *, as_user="admin", minutes=60, **overrides):
    opened = client.post(
        "/api/v1/loadtest/session",
        headers=_bearer(runtime, users[as_user]),
        json=_open_body(minutes, **overrides),
    )
    assert opened.status_code == 201, opened.text
    return opened.json()


def _status(client, runtime, users, as_user="admin") -> dict:
    response = client.get("/api/v1/loadtest/session", headers=_bearer(runtime, users[as_user]))
    assert response.status_code == 200, response.text
    return response.json()


def _join(client: TestClient, **body):
    # 每次用乾淨的 cookie jar，模擬不同的人掃 QR。
    client.cookies.clear()
    return client.post("/api/v1/loadtest/join", headers=_ORIGIN, json=body)


def _me(client: TestClient) -> dict:
    response = client.get("/api/v1/auth/me")
    assert response.status_code == 200, response.text
    return response.json()


def _loadtest_batches(runtime: AuthRuntime) -> list:
    return [
        batch for batch in runtime.temporary_accounts.list_batches(visible_to=None)
        if batch.accounts[0].user.loadtest
    ]


# ── 開關與權限 ──────────────────────────────────────────────


def test_closed_by_default_and_join_is_public_but_refused(client, runtime, users, clock):
    assert _join(client).status_code == 404
    assert _status(client, runtime, users)["open"] is False


def test_only_admins_open_or_read_the_switch(client, runtime, users, clock):
    client.cookies.clear()
    assert client.get("/api/v1/loadtest/session").status_code == 401
    member = _bearer(runtime, users["member"])
    assert client.get("/api/v1/loadtest/session", headers=member).status_code == 403
    assert client.post(
        "/api/v1/loadtest/session", headers=member, json=_open_body(),
    ).status_code == 403
    assert client.post("/api/v1/loadtest/session/close", headers=member).status_code == 403
    assert client.post("/api/v1/loadtest/session/cleanup", headers=member).status_code == 403
    assert client.post("/api/v1/loadtest/session/cleanup").status_code == 401


def test_the_body_names_one_project_and_the_backend_builds_the_grants(
    client, runtime, users, clock,
):
    admin = _bearer(runtime, users["admin"])
    legacy = client.post("/api/v1/loadtest/session", headers=admin, json={
        **_open_body(),
        "grants": {"projects": [_PROJECT, _OTHER_PROJECT]},
    })
    assert legacy.status_code == 422
    no_avatar = client.post(
        "/api/v1/loadtest/session", headers=admin, json=_open_body(character_id=""),
    )
    assert no_avatar.status_code == 422
    assert _loadtest_batches(runtime) == []


def test_character_default_and_project_isolation(
    client, runtime, users, clock,
):
    status = _open(client, runtime, users)
    assert status["open"] is True
    assert status["project_id"] == _PROJECT
    assert status["opened_by_you"] is True
    assert status["entry_path"] == "/loadtest"

    joined = _join(client)
    assert joined.status_code == 200, joined.text
    assert joined.json()["project_id"] == _PROJECT
    assert "openvman_session" in joined.cookies
    account = _me(client)
    assert account["kind"] == AccountType.TEMPORARY.value
    assert account["defaults"]["project_id"] == _PROJECT
    assert account["defaults"]["character_id"] == "0713"
    assert account["admin_portal_access"] is False
    user = runtime.users.get_by_id(account["id"])
    assert user is not None and user.loadtest is True
    projects = {
        item.resource_id
        for item in list_accessible_resources(runtime.resources, user, ResourceType.PROJECT)
    }
    # 另一個專案即使是系統公開的，壓測帳號也碰不到。
    assert projects == {_PROJECT}
    # 沒人知道這批帳號的密碼：不存可解回的密文。
    batch = _loadtest_batches(runtime)[0]
    assert {item.credential.password_ciphertext for item in batch.accounts} == {None}


def test_account_profile_declares_loadtest_mode(client, runtime, users, clock):
    admin = _bearer(runtime, users["admin"])
    admin_me = client.get("/api/v1/auth/me", headers=admin)
    assert admin_me.status_code == 200, admin_me.text
    assert admin_me.json()["loadtest"] is False

    _open(client, runtime, users)
    assert _join(client).status_code == 200
    assert _me(client)["loadtest"] is True
    session = client.get("/api/v1/auth/session")
    assert session.status_code == 200, session.text
    assert session.json()["account"]["loadtest"] is True


def test_only_root_and_the_opener_see_which_project(client, runtime, users, clock):
    _open(client, runtime, users)
    other = _status(client, runtime, users, "other-admin")
    assert other["open"] is True
    assert other["project_id"] is None
    assert other["opened_at"] is None
    assert other["opened_by_you"] is False
    assert other["remaining_seconds"] > 0
    assert _status(client, runtime, users, "root")["project_id"] == _PROJECT
    mine = _status(client, runtime, users, "admin")
    assert mine["project_id"] == _PROJECT
    assert mine["opened_by_you"] is True


def test_join_needs_the_same_origin(client, runtime, users, clock):
    _open(client, runtime, users)
    client.cookies.clear()
    assert client.post("/api/v1/loadtest/join", json={}).status_code == 403
    assert client.post(
        "/api/v1/loadtest/join", headers={"Origin": "https://evil.example"}, json={},
    ).status_code == 403


# ── 開放：同時只能一場 ──────────────────────────────────────


def test_a_second_open_is_refused_while_one_is_running(client, runtime, users, clock):
    _open(client, runtime, users)
    again = client.post(
        "/api/v1/loadtest/session", headers=_bearer(runtime, users["root"]), json=_open_body(),
    )
    assert again.status_code == 409
    # 被拒的那次不能留下多的臨時帳號批次。
    assert len(_loadtest_batches(runtime)) == 1


def test_two_simultaneous_opens_make_one_batch(app, runtime, users, clock, monkeypatch):
    real = loadtest_routes.new_batch_credentials
    barrier = threading.Barrier(2)

    def both_past_the_first_check(*args, **kwargs):
        # 兩邊都通過「目前沒開放」的檢查後才一起往下，逼出真正的競爭。
        result = real(*args, **kwargs)
        barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(loadtest_routes, "new_batch_credentials", both_past_the_first_check)

    def open_as(name: str) -> int:
        return TestClient(app, base_url=_BASE_URL).post(
            "/api/v1/loadtest/session",
            headers=_bearer(runtime, users[name]),
            json=_open_body(),
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        statuses = sorted(executor.map(open_as, ("admin", "other-admin")))
    assert statuses == [201, 409]
    assert len(_loadtest_batches(runtime)) == 1


def test_a_refused_open_releases_the_slot(client, runtime, users, clock):
    refused = client.post(
        "/api/v1/loadtest/session",
        headers=_bearer(runtime, users["admin"]),
        json=_open_body(voice_id="not-registered"),
    )
    assert refused.status_code == 422
    assert _loadtest_batches(runtime) == []
    _open(client, runtime, users)


def test_a_failure_after_the_batch_revokes_it_and_frees_the_slot(
    app, runtime, users, clock, monkeypatch,
):
    def broken(*_args, **_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(runtime.loadtest, "attach_batch", broken)
    client = TestClient(app, base_url=_BASE_URL, raise_server_exceptions=False)
    failed = client.post(
        "/api/v1/loadtest/session", headers=_bearer(runtime, users["admin"]), json=_open_body(),
    )
    assert failed.status_code == 500
    batch = _loadtest_batches(runtime)[0]
    assert batch.batch.revoked_at is not None
    assert all(account.user.disabled for account in batch.accounts)
    assert runtime.loadtest.unclosed() is None
    monkeypatch.undo()
    _open(TestClient(app, base_url=_BASE_URL), runtime, users)


def test_a_placeholder_left_by_a_crash_expires_after_five_minutes(
    client, runtime, users, clock,
):
    now = clock["now"]
    runtime.loadtest.reserve(
        project_id=_PROJECT, opened_by=users["admin"],
        now=now - timedelta(minutes=4), closes_at=now + timedelta(hours=1),
    )
    blocked = client.post(
        "/api/v1/loadtest/session", headers=_bearer(runtime, users["admin"]), json=_open_body(),
    )
    assert blocked.status_code == 409
    assert _loadtest_batches(runtime) == []
    clock["now"] = now + timedelta(minutes=2)
    _open(client, runtime, users)


def test_only_a_unique_violation_reads_as_already_open(runtime, users, clock):
    now = clock["now"]
    with pytest.raises(sqlite3.IntegrityError) as exc:
        runtime.loadtest.reserve(
            project_id=_PROJECT, opened_by="usr_missing",
            now=now, closes_at=now + timedelta(hours=1),
        )
    assert not isinstance(exc.value.__cause__, LoadtestAlreadyOpenError)
    runtime.loadtest.reserve(
        project_id=_PROJECT, opened_by=users["admin"],
        now=now, closes_at=now + timedelta(hours=1),
    )
    with pytest.raises(LoadtestAlreadyOpenError):
        runtime.loadtest.reserve(
            project_id=_PROJECT, opened_by=users["admin"],
            now=now, closes_at=now + timedelta(hours=1),
        )


# ── 進場 ────────────────────────────────────────────────────


@contextmanager
def _no_auth_writes(runtime: AuthRuntime):
    real = runtime.database.transaction
    writes: list[bool] = []

    @contextmanager
    def watched(*, write: bool = False):
        writes.append(write)
        with real(write=write) as connection:
            yield connection

    runtime.database.transaction = watched
    try:
        yield writes
    finally:
        del runtime.database.transaction
    assert writes, "join should read the auth DB"
    assert not any(writes), "join must not write the auth DB"


def test_joins_skip_a_disabled_account_and_never_write(client, runtime, users, clock):
    _open(client, runtime, users)
    batch = _loadtest_batches(runtime)[0]
    disabled = batch.accounts[0].user.id
    with runtime.database.transaction(write=True) as connection:
        connection.execute("UPDATE users SET disabled = 1 WHERE id = ?", (disabled,))

    seen = set()
    with _no_auth_writes(runtime):
        for _ in range(40):
            joined = _join(client)
            assert joined.status_code == 200, joined.text
            seen.add(_me(client)["id"])
    assert disabled not in seen
    assert len(seen) > 1


def test_rejoining_keeps_the_same_account(client, runtime, users, clock):
    _open(client, runtime, users)
    assert _join(client).status_code == 200
    first = _me(client)["id"]
    for _ in range(10):
        again = client.post("/api/v1/loadtest/join", headers=_ORIGIN)
        assert again.status_code == 200, again.text
        assert _me(client)["id"] == first


def test_an_empty_body_joins(client, runtime, users, clock):
    _open(client, runtime, users)
    client.cookies.clear()
    assert client.post("/api/v1/loadtest/join", headers=_ORIGIN).status_code == 200


def test_the_cookie_never_outlives_the_session_lifetime(client, runtime, users, clock, monkeypatch):
    _open(client, runtime, users, minutes=60)
    monkeypatch.setattr(runtime.tokens, "lifetime_seconds", 600)
    joined = _join(client)
    assert joined.status_code == 200
    assert joined.json()["remaining_seconds"] == 600
    assert "Max-Age=600" in joined.headers["set-cookie"]


def test_joining_while_signed_in_elsewhere_asks_first(client, runtime, users, clock):
    _open(client, runtime, users)
    client.cookies.clear()
    admin = runtime.users.get_by_id(users["admin"])
    client.cookies.set("openvman_session", runtime.tokens.issue(admin))
    with _no_auth_writes(runtime):
        refused = client.post("/api/v1/loadtest/join", headers=_ORIGIN, json={})
    assert refused.status_code == 409
    assert _me(client)["username"] == "admin"

    replaced = client.post("/api/v1/loadtest/join", headers=_ORIGIN, json={"replace_existing": True})
    assert replaced.status_code == 200
    assert _me(client)["kind"] == AccountType.TEMPORARY.value


# ── 關閉 ────────────────────────────────────────────────────


def test_another_admin_cannot_close_but_root_can(client, runtime, users, clock):
    _open(client, runtime, users)
    assert _join(client).status_code == 200
    joined_cookie = client.cookies.get("openvman_session")
    assert client.get("/api/v1/auth/me").status_code == 200

    refused = client.post(
        "/api/v1/loadtest/session/close", headers=_bearer(runtime, users["other-admin"]),
    )
    assert refused.status_code == 403
    assert _status(client, runtime, users)["open"] is True
    client.cookies.clear()
    client.cookies.set("openvman_session", joined_cookie)
    assert client.get("/api/v1/auth/me").status_code == 200

    closed = client.post("/api/v1/loadtest/session/close", headers=_bearer(runtime, users["root"]))
    assert closed.status_code == 200
    assert closed.json()["open"] is False
    client.cookies.clear()
    client.cookies.set("openvman_session", joined_cookie)
    assert client.get("/api/v1/auth/me").status_code == 401
    assert _join(client).status_code == 404
    # 沒開放時關閉也是 200。
    assert client.post(
        "/api/v1/loadtest/session/close", headers=_bearer(runtime, users["admin"]),
    ).json()["open"] is False
    _open(client, runtime, users)


def test_the_opener_closes_it(client, runtime, users, clock):
    _open(client, runtime, users)
    closed = client.post("/api/v1/loadtest/session/close", headers=_bearer(runtime, users["admin"]))
    assert closed.status_code == 200
    assert _status(client, runtime, users)["open"] is False
    assert _loadtest_batches(runtime)[0].batch.revoked_at is not None


def test_a_batch_revoked_from_the_accounts_page_reads_as_closed(client, runtime, users, clock):
    _open(client, runtime, users)
    batch = _loadtest_batches(runtime)[0]
    revoked = client.post(
        f"/api/v1/temporary-accounts/batches/{batch.batch.id}/revoke",
        headers=_bearer(runtime, users["admin"]),
    )
    assert revoked.status_code == 200
    assert _join(client).status_code == 404
    assert _status(client, runtime, users)["open"] is False
    # 不必先呼叫關閉就能直接再開。
    _open(client, runtime, users)


def test_a_batch_with_every_account_disabled_reads_as_closed(client, runtime, users, clock):
    _open(client, runtime, users)
    batch = _loadtest_batches(runtime)[0]
    with runtime.database.transaction(write=True) as connection:
        connection.executemany(
            "UPDATE users SET disabled = 1 WHERE id = ?",
            [(account.user.id,) for account in batch.accounts],
        )
    assert _join(client).status_code == 404
    assert _status(client, runtime, users)["open"] is False
    # GET 說沒開放，再開就不能被 409 擋：開放時的判斷跟 current() 同一套條件。
    _open(client, runtime, users)


def test_expiry_closes_it_and_caps_the_session(client, runtime, users, clock):
    _open(client, runtime, users, minutes=30)
    joined = _join(client)
    assert 0 < joined.json()["remaining_seconds"] <= 30 * 60

    clock["now"] = clock["now"] + timedelta(minutes=31)
    assert _join(client).status_code == 404
    assert _status(client, runtime, users)["open"] is False
    # 到期那筆會自動補上關閉，下一次開放不會被擋。
    _open(client, runtime, users)


# ── 壓測帳號能做的事 ────────────────────────────────────────


def _known_password(index: int) -> str:
    # 臨時密碼格式：12 碼定位字串＋8 碼。
    return f"KnownLocat0{index}Secret12"  # gitleaks:allow


@pytest.mark.parametrize("loadtest", [False, True])
def test_temporary_login_refuses_load_test_accounts_even_with_the_password(
    client, runtime, users, loadtest,
):
    runtime.temporary_accounts.create_batch(
        created_by=users["admin"],
        credentials=[
            TemporaryCredentialCreate(
                locator=_known_password(index)[:12],
                password_hash=hash_password(_known_password(index)),
            )
            for index in range(5)
        ],
        grants=[
            (ResourceType.PROJECT, _PROJECT),
            (ResourceType.AVATAR_CHARACTER, "0713"),
            (ResourceType.CUSTOM_VOICE, "hayley"),
        ],
        defaults=(_PROJECT, "0713", "indextts", "hayley"),
        duration_seconds=3600,
        loadtest=loadtest,
    )
    client.cookies.clear()
    login = client.post("/api/v1/auth/temporary-login", json={"password": _known_password(0)})
    # 正向對照：一般臨時帳號用同一組密碼登得進去。
    assert login.status_code == (401 if loadtest else 200), login.text


def test_load_test_batches_cannot_open_the_admin_portal(client, runtime, users, clock):
    _open(client, runtime, users)
    batch = _loadtest_batches(runtime)[0]
    response = client.patch(
        f"/api/v1/temporary-accounts/batches/{batch.batch.id}/admin-portal-access",
        headers=_bearer(runtime, users["admin"]),
        json={"enabled": True},
    )
    assert response.status_code == 409
    batch = _loadtest_batches(runtime)[0]
    assert not any(account.user.admin_portal_access for account in batch.accounts)


def test_load_test_accounts_share_settings_like_visitors(client, runtime, users, clock):
    _open(client, runtime, users)
    assert _join(client).status_code == 200
    user_id = _me(client)["id"]
    saved = client.put(
        "/api/v1/settings/my-preferences", headers=_ORIGIN,
        json={"values": {"characterId": "0713"}},
    )
    assert saved.status_code == 200, saved.text
    assert runtime.account_access.get_preferences(user_id) == {}
    with runtime.database.transaction() as connection:
        assert connection.execute(
            "SELECT 1 FROM account_preferences WHERE user_id = ?", (user_id,),
        ).fetchone() is None
    assert client.get("/api/v1/settings/my-preferences").json() == {"values": {}}

    # 辨識引擎的選擇也不落地：先在資料庫放一個值，PUT 之後應該原封不動。
    runtime.account_access.set_asr_provider(user_id, "untouched")
    assert client.put(
        "/api/v1/settings/my-asr-provider", headers=_ORIGIN, json={"value": ""},
    ).status_code == 200
    assert runtime.account_access.get_asr_provider(user_id) == "untouched"


def _joined_loadtest_client(client, runtime, users) -> TestClient:
    _open(client, runtime, users)
    assert _join(client).status_code == 200
    return client


@pytest.mark.parametrize(("method", "path"), [
    # 審查指出的兩條：整個專案的對話匯出、知識文件原文。
    ("GET", f"/api/v1/sessions/export?project_id={_PROJECT}"),
    ("GET", f"/api/v1/knowledge/base/document?project_id={_PROJECT}&path=knowledge/a.md"),
    ("GET", f"/api/v1/knowledge/document?project_id={_PROJECT}&path=knowledge/a.md"),
    ("GET", f"/api/v1/sessions?project_id={_PROJECT}"),
    ("GET", f"/api/v1/chat/history?project_id={_PROJECT}"),
    ("GET", "/api/v1/users"),
    ("GET", "/api/v1/temporary-accounts/batches"),
    ("GET", "/api/v1/loadtest/session"),
    ("POST", "/api/v1/loadtest/session/close"),
    ("POST", "/api/v1/loadtest/session/cleanup"),
])
def test_load_test_accounts_cannot_reach_anything_but_the_frontend(
    client, runtime, users, clock, brain, method, path,
):
    _joined_loadtest_client(client, runtime, users)
    before = len(brain)
    response = client.request(method, path, headers=_ORIGIN)
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == LOADTEST_DENIED_DETAIL
    assert len(brain) == before


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/api/v1/chat", {"project_id": _PROJECT, "message": "你好"}),
    ("POST", "/api/v1/chat/stream", {"project_id": _PROJECT, "message": "你好"}),
    # 2026-12-02 dev 實測漏掉這條，前台每一輪都變成中斷。
    ("POST", "/api/v1/chat/accept", {"project_id": _PROJECT}),
    ("POST", "/api/v1/tts/stream", {"text": "你好"}),
    ("POST", "/v1/audio/speech", {"input": "你好"}),
    ("POST", "/api/v1/asr/transcribe", None),
    ("GET", "/api/v1/projects", None),
    ("GET", f"/api/v1/projects/{_PROJECT}/resources", None),
    ("GET", f"/api/v1/knowledge/qa/nodes?project_id={_PROJECT}", None),
    ("GET", "/api/v1/auth/me", None),
    # 人物清單與嘴型設定一起取；漏掉後者，壓測帳號進前台就整頁「權限不足」。
    ("GET", f"/api/v1/avatar?project_id={_PROJECT}", None),
    ("GET", f"/api/v1/avatar/mouth-engines?project_id={_PROJECT}", None),
    ("GET", "/static/backgrounds/bg-1/image.png", None),
])
def test_the_frontend_question_flow_is_not_blocked(
    client, runtime, users, clock, method, path, body,
):
    _joined_loadtest_client(client, runtime, users)
    response = client.request(method, path, headers=_ORIGIN, json=body)
    # 這個測試 app 沒掛那些路由，下游 404／422 沒關係，只驗不是被白名單擋下。
    assert not (
        response.status_code == 403
        and response.json().get("detail") == LOADTEST_DENIED_DETAIL
    ), response.text


# ── 即時語音 WebSocket ──────────────────────────────────────


@pytest.fixture()
def relay_connections(monkeypatch) -> list[dict]:
    captured: list[dict] = []
    ready = None

    class BrainSocket:
        async def send(self, raw):
            payload = json.loads(raw)
            captured[-1]["events"].append(payload)
            if payload["event"] == "user_speak":
                ready.set()

        async def recv(self):
            await ready.wait()
            ready.clear()
            return json.dumps({"event": "server_stream_chunk", "text": "你好"})

        async def close(self):
            pass

    async def connect(_url, *, additional_headers, **_kwargs):
        nonlocal ready
        ready = asyncio.Event()
        captured.append({"headers": additional_headers, "events": []})
        return BrainSocket()

    monkeypatch.setattr("app.gateway.brain_live_relay.websockets.connect", connect)
    return captured


def _loadtest_bearer(client, runtime, users) -> dict[str, str]:
    _joined_loadtest_client(client, runtime, users)
    return {"Authorization": f"Bearer {client.cookies.get('openvman_session')}"}


@pytest.mark.parametrize("event", [
    {"event": "user_speak", "text": "你好"},
    {"event": "set_decision_debug", "enabled": True},
])
def test_live_voice_needs_client_init_before_any_relay(
    client, runtime, users, clock, relay_connections, event,
):
    headers = _loadtest_bearer(client, runtime, users)
    with client.websocket_connect("/api/v1/ws/loadtest-socket", headers=headers) as socket:
        socket.send_json(event)
        with pytest.raises(WebSocketDisconnect) as exc:
            socket.receive_json()
    assert exc.value.code == 1008
    # 沒開 relay：Brain 不會在不知道專案時落到全站預設專案。
    assert relay_connections == []


def test_live_voice_after_client_init_uses_the_test_project(
    client, runtime, users, clock, relay_connections,
):
    headers = _loadtest_bearer(client, runtime, users)
    with client.websocket_connect("/api/v1/ws/loadtest-socket", headers=headers) as socket:
        socket.send_json({"event": "client_init", "capabilities": {"project_id": _PROJECT}})
        assert socket.receive_json()["event"] == "server_init_ack"
        socket.send_json({"event": "user_speak", "text": "你好"})
        assert socket.receive_json()["event"] == "server_stream_chunk"
    assert len(relay_connections) == 1
    assert relay_connections[0]["headers"]["X-OpenVMan-Project-ID"] == _PROJECT
    assert relay_connections[0]["events"][0]["project_id"] == _PROJECT


def test_live_voice_refuses_another_project(client, runtime, users, clock, relay_connections):
    headers = _loadtest_bearer(client, runtime, users)
    with client.websocket_connect("/api/v1/ws/loadtest-socket", headers=headers) as socket:
        socket.send_json({"event": "client_init", "capabilities": {"project_id": _OTHER_PROJECT}})
        assert socket.receive_json()["event"] == "server_error"
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
    assert relay_connections == []


# ── 關閉時清對話 ────────────────────────────────────────────


def _close(client, runtime, users, as_user="admin") -> dict:
    closed = client.post(
        "/api/v1/loadtest/session/close", headers=_bearer(runtime, users[as_user]),
    )
    assert closed.status_code == 200, closed.text
    return closed.json()


def _batch_owners(runtime: AuthRuntime, index: int = 0) -> list[str]:
    batch = _loadtest_batches(runtime)[index]
    return sorted(f"user:{account.user.id}" for account in batch.accounts)


def test_closing_deletes_what_every_batch_account_started(
    client, runtime, users, clock, brain_cleanup,
):
    _open(client, runtime, users)
    owners = _batch_owners(runtime)
    # 有一個帳號中途被停用：它開的對話也要清。
    with runtime.database.transaction(write=True) as connection:
        connection.execute(
            "UPDATE users SET disabled = 1 WHERE id = ?", (owners[0].split(":", 1)[1],),
        )

    closed = _close(client, runtime, users)

    assert closed["open"] is False
    assert closed["conversations_deleted"] == 3
    assert closed["cleanup_pending"] == 0
    [call] = brain_cleanup["calls"]
    assert call["url"].endswith("/brain/internal/conversations/delete-owned")
    assert call["json"] == {"project_id": _PROJECT, "owners": owners}
    assert call["headers"]["X-Internal-Token"] == runtime.config.gateway_internal_token
    # 清過的不再算待清；24 小時內再關一次只會補掃同一批開啟者。
    again = _close(client, runtime, users)
    assert again["cleanup_pending"] == 0
    assert [c["json"] for c in brain_cleanup["calls"]] == [call["json"], call["json"]]


def test_brain_down_still_closes_and_the_next_close_retries(
    client, runtime, users, clock, brain_cleanup,
):
    _open(client, runtime, users)
    assert _join(client).status_code == 200
    joined_cookie = client.cookies.get("openvman_session")
    brain_cleanup["fail"] = True

    closed = _close(client, runtime, users)

    assert closed == {
        **closed, "open": False, "conversations_deleted": 0, "cleanup_pending": 1,
    }
    client.cookies.clear()
    client.cookies.set("openvman_session", joined_cookie)
    assert client.get("/api/v1/auth/me").status_code == 401
    assert _status(client, runtime, users)["cleanup_pending"] == 1

    brain_cleanup["fail"] = False
    retried = _close(client, runtime, users)
    assert retried["conversations_deleted"] == 3
    assert retried["cleanup_pending"] == 0
    assert _status(client, runtime, users)["cleanup_pending"] == 0


def test_an_expired_session_is_cleaned_by_the_next_close(
    client, runtime, users, clock, brain_cleanup,
):
    _open(client, runtime, users, minutes=30)
    clock["now"] = clock["now"] + timedelta(minutes=31)
    # 還沒有人按關閉，狀態就要看得到這場待清。
    status = _status(client, runtime, users)
    assert status["open"] is False
    assert status["cleanup_pending"] == 1
    assert brain_cleanup["calls"] == []

    closed = _close(client, runtime, users)

    assert closed["conversations_deleted"] == 3
    assert closed["cleanup_pending"] == 0
    assert [call["json"]["project_id"] for call in brain_cleanup["calls"]] == [_PROJECT]


def test_sessions_ended_without_a_close_are_still_cleaned(
    client, runtime, users, clock, brain_cleanup,
):
    # 第一場到期後直接開第二場（自動結案）；第二場在帳號頁被撤銷。
    _open(client, runtime, users, minutes=30)
    first = _batch_owners(runtime)
    clock["now"] = clock["now"] + timedelta(minutes=31)
    _open(client, runtime, users, project_id=_OTHER_PROJECT)
    batches = _loadtest_batches(runtime)
    second_batch = next(b for b in batches if f"user:{b.accounts[0].user.id}" not in first)
    second = sorted(f"user:{account.user.id}" for account in second_batch.accounts)
    assert client.post(
        f"/api/v1/temporary-accounts/batches/{second_batch.batch.id}/revoke",
        headers=_bearer(runtime, users["admin"]),
    ).status_code == 200
    assert _status(client, runtime, users)["cleanup_pending"] == 2

    closed = _close(client, runtime, users)

    assert closed["conversations_deleted"] == 6
    assert [
        (call["json"]["project_id"], call["json"]["owners"])
        for call in brain_cleanup["calls"]
    ] == [(_PROJECT, first), (_OTHER_PROJECT, second)]


def test_another_admin_never_cleans_someone_elses_session(
    client, runtime, users, clock, brain_cleanup,
):
    _open(client, runtime, users, minutes=30)
    clock["now"] = clock["now"] + timedelta(minutes=31)

    closed = _close(client, runtime, users, as_user="other-admin")

    # 到期那場被記成結束，但不是他開的：不清、也不算他的待清。
    assert closed["conversations_deleted"] == 0
    assert closed["cleanup_pending"] == 0
    assert brain_cleanup["calls"] == []
    assert _status(client, runtime, users, as_user="other-admin")["cleanup_pending"] == 0
    assert _status(client, runtime, users, as_user="admin")["cleanup_pending"] == 1
    assert _status(client, runtime, users, as_user="root")["cleanup_pending"] == 1
    assert _close(client, runtime, users, as_user="root")["conversations_deleted"] == 3


def _cleanup(client, runtime, users, as_user="admin") -> dict:
    response = client.post(
        "/api/v1/loadtest/session/cleanup", headers=_bearer(runtime, users[as_user]),
    )
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def test_cleanup_clears_ended_sessions_without_touching_a_running_test(
    client, runtime, users, clock, brain_cleanup,
):
    _open(client, runtime, users, minutes=30)
    owners = _batch_owners(runtime)
    clock["now"] = clock["now"] + timedelta(minutes=31)
    _open(client, runtime, users, as_user="other-admin", project_id=_OTHER_PROJECT)
    running = next(
        b for b in _loadtest_batches(runtime) if f"user:{b.accounts[0].user.id}" not in owners
    )

    cleaned = _cleanup(client, runtime, users)

    assert cleaned["open"] is True
    assert cleaned["project_id"] is None  # 別人開的，照樣看不到專案
    assert cleaned["conversations_deleted"] == 3
    assert cleaned["cleanup_pending"] == 0
    assert [c["json"] for c in brain_cleanup["calls"]] == [
        {"project_id": _PROJECT, "owners": owners},
    ]
    still_running = next(
        b for b in _loadtest_batches(runtime) if b.batch.id == running.batch.id
    )
    assert still_running.batch.revoked_at is None
    assert _status(client, runtime, users, as_user="other-admin")["open"] is True
    assert _join(client).status_code == 200


def test_stored_accounts_still_clean_after_the_accounts_are_deleted(
    client, runtime, users, clock, brain_cleanup,
):
    _open(client, runtime, users)
    owners = _batch_owners(runtime)
    batch_id = _loadtest_batches(runtime)[0].batch.id
    brain_cleanup["fail"] = True
    assert _close(client, runtime, users)["cleanup_pending"] == 1
    # 關閉後帳號已停用，可以從帳號頁刪掉；temporary_credentials 跟著刪。
    for owner in owners:
        runtime.users.delete_guarded(actor_id=users["root"], user_id=owner.split(":", 1)[1])
    assert runtime.loadtest.batch_user_ids(batch_id) == ()

    brain_cleanup["fail"] = False
    cleaned = _cleanup(client, runtime, users)

    assert cleaned["conversations_deleted"] == 3
    assert cleaned["cleanup_pending"] == 0
    assert brain_cleanup["calls"][-1]["json"] == {"project_id": _PROJECT, "owners": owners}


def test_a_session_without_known_accounts_is_never_marked_cleared(
    client, runtime, users, clock, brain_cleanup,
):
    _open(client, runtime, users)
    owners = _batch_owners(runtime)
    brain_cleanup["fail"] = True
    _close(client, runtime, users)
    # 這欄加上之前開的場次（account_ids 為 NULL），帳號又被刪光了。
    with runtime.database.transaction(write=True) as connection:
        connection.execute("UPDATE loadtest_sessions SET account_ids = NULL")
    for owner in owners:
        runtime.users.delete_guarded(actor_id=users["root"], user_id=owner.split(":", 1)[1])
    brain_cleanup["fail"] = False
    calls_before = len(brain_cleanup["calls"])

    for _ in range(2):
        cleaned = _cleanup(client, runtime, users)
        assert cleaned["conversations_deleted"] == 0
        assert cleaned["cleanup_pending"] == 1
    assert len(brain_cleanup["calls"]) == calls_before


def test_the_first_brain_failure_stops_the_rest(
    client, runtime, users, clock, brain_cleanup,
):
    _open(client, runtime, users, minutes=30)
    clock["now"] = clock["now"] + timedelta(minutes=31)
    _open(client, runtime, users, project_id=_OTHER_PROJECT)
    brain_cleanup["fail"] = True

    closed = _close(client, runtime, users)

    assert len(brain_cleanup["calls"]) == 1
    assert closed["conversations_deleted"] == 0
    assert closed["cleanup_pending"] == 2


def test_recently_cleared_sessions_are_swept_again_for_a_day(
    client, runtime, users, clock, brain_cleanup,
):
    _open(client, runtime, users)
    first = _batch_owners(runtime)
    _close(client, runtime, users)
    assert len(brain_cleanup["calls"]) == 1

    clock["now"] = clock["now"] + timedelta(hours=1)
    _open(client, runtime, users, project_id=_OTHER_PROJECT)
    second = next(
        sorted(f"user:{a.user.id}" for a in b.accounts)
        for b in _loadtest_batches(runtime) if f"user:{b.accounts[0].user.id}" not in first
    )
    closed = _close(client, runtime, users)
    # 第二場清一次，再補掃一小時前清過的第一場。
    assert closed["conversations_deleted"] == 6
    assert [c["json"]["owners"] for c in brain_cleanup["calls"][1:]] == [second, first]

    clock["now"] = clock["now"] + timedelta(hours=24, minutes=1)
    brain_cleanup["calls"].clear()
    cleaned = _cleanup(client, runtime, users)
    # 第一場清過 25 小時、第二場 24 小時又一分：都不再掃。
    assert cleaned["conversations_deleted"] == 0
    assert brain_cleanup["calls"] == []


def test_a_failed_resweep_keeps_the_session_cleared(
    client, runtime, users, clock, brain_cleanup,
):
    _open(client, runtime, users)
    _close(client, runtime, users)
    brain_cleanup["fail"] = True

    cleaned = _cleanup(client, runtime, users)

    assert cleaned["cleanup_pending"] == 0
    assert len(brain_cleanup["calls"]) == 2
    assert _status(client, runtime, users)["cleanup_pending"] == 0


def test_the_cleanup_column_is_added_by_migration_31(runtime):
    with runtime.database.transaction() as connection:
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(loadtest_sessions)").fetchall()
        }
        versions = {
            row["version"]
            for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
        }
    assert {"cleared_at", "account_ids"} <= columns
    assert 31 in versions


def test_migration_31_adds_a_missing_column_even_when_already_recorded(runtime):
    # 開發機可能套過只有 cleared_at 的第 31 版。
    with runtime.database.transaction(write=True) as connection:
        connection.execute("ALTER TABLE loadtest_sessions DROP COLUMN account_ids")

    runtime.database._add_loadtest_cleanup()
    runtime.database._add_loadtest_cleanup()

    with runtime.database.transaction() as connection:
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(loadtest_sessions)").fetchall()
        }
        recorded = connection.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version = 31",
        ).fetchone()[0]
    assert "account_ids" in columns
    assert recorded == 1


# ── 進場次數 ────────────────────────────────────────────────


def test_joins_count_entries_but_not_rescans(client, runtime, users, clock):
    _open(client, runtime, users)
    assert _status(client, runtime, users)["joins"] == 0

    assert _join(client).status_code == 200
    for _ in range(3):
        assert client.post("/api/v1/loadtest/join", headers=_ORIGIN).status_code == 200
    assert _status(client, runtime, users)["joins"] == 1

    assert _join(client).status_code == 200
    admin = runtime.users.get_by_id(users["admin"])
    client.cookies.clear()
    client.cookies.set("openvman_session", runtime.tokens.issue(admin))
    assert client.post(
        "/api/v1/loadtest/join", headers=_ORIGIN, json={"replace_existing": True},
    ).status_code == 200

    assert _status(client, runtime, users)["joins"] == 3
    assert _status(client, runtime, users, as_user="root")["joins"] == 3
    assert _status(client, runtime, users, as_user="other-admin")["joins"] is None


def test_a_broken_counter_never_blocks_a_join(client, runtime, users, clock, monkeypatch):
    from app.loadtest.join_counter import RedisJoinCounter

    class _Down:
        def pipeline(self):
            raise ConnectionError("redis is down")

        def get(self, _key):
            raise ConnectionError("redis is down")

    broken = RedisJoinCounter(_Down())
    monkeypatch.setattr(runtime.loadtest_joins, "add", broken.add)
    monkeypatch.setattr(runtime.loadtest_joins, "get", broken.get)
    _open(client, runtime, users)

    assert _join(client).status_code == 200
    assert _status(client, runtime, users)["joins"] is None


def test_a_corrupt_counter_value_reads_as_unknown():
    from app.loadtest.join_counter import RedisJoinCounter

    class _Corrupt:
        def get(self, _key):
            return b"not-a-number"

    assert RedisJoinCounter(_Corrupt()).get("loadtest_x") is None


def test_the_accounts_page_does_not_list_load_test_batches(client, runtime, users, clock):
    _open(client, runtime, users)
    loadtest_batch = _loadtest_batches(runtime)[0].batch.id

    for who in ("admin", "root"):
        listed = client.get(
            "/api/v1/temporary-accounts/batches", headers=_bearer(runtime, users[who]),
        )
        assert listed.status_code == 200, listed.text
        assert loadtest_batch not in {batch["batch_id"] for batch in listed.json()}
    # 只是不列出來：主持頁的關閉照樣撤銷得了這批。
    closed = client.post("/api/v1/loadtest/session/close", headers=_bearer(runtime, users["admin"]))
    assert closed.status_code == 200
    assert _loadtest_batches(runtime)[0].batch.revoked_at is not None
