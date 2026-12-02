"""Load test: open the official frontend to colleagues without a login, then close it."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.middleware import FailClosedAuthMiddleware
from app.auth.models import AccountRole, AccountType, ResourceType, ResourceVisibility
from app.auth.passwords import hash_password
from app.auth.resources import list_accessible_resources
from app.auth.routes import auth_router
from app.auth.runtime import AuthRuntime, build_auth_runtime, get_auth_runtime
from app.auth.temporary_accounts_routes import temporary_accounts_router
from app.config import TTSRouterConfig
from app.loadtest import routes as loadtest_routes
from app.loadtest.routes import loadtest_router

_ADMIN_PASSWORD = "admin-password"
_USER_PASSWORD = "user-password"
_ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture()
def runtime(tmp_path: Path) -> AuthRuntime:
    return build_auth_runtime(
        TTSRouterConfig(
            _env_file=None,
            env="dev",
            session_jwt_secret="test-only-session-secret-for-tests-32",
            auth_database_path=str(tmp_path / "accounts.db"),
        )
    )


@pytest.fixture()
def client(runtime: AuthRuntime) -> TestClient:
    app = FastAPI()
    app.add_middleware(FailClosedAuthMiddleware, runtime=runtime)
    app.include_router(auth_router)
    app.include_router(temporary_accounts_router)
    app.include_router(loadtest_router)
    app.dependency_overrides[get_auth_runtime] = lambda: runtime
    return TestClient(app)


@pytest.fixture()
def clock(monkeypatch):
    state = {"now": datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(loadtest_routes, "_now", lambda: state["now"])
    return state


@pytest.fixture(autouse=True)
def _accounts(runtime: AuthRuntime):
    runtime.users.create(
        username="admin", password_hash=hash_password(_ADMIN_PASSWORD), role=AccountRole.ADMIN,
    )
    runtime.users.create(
        username="member", password_hash=hash_password(_USER_PASSWORD), role=AccountRole.USER,
    )
    for resource_type, resource_id in (
        (ResourceType.PROJECT, "test-project"),
        (ResourceType.PROJECT, "real-project"),
        (ResourceType.AVATAR_CHARACTER, "0713"),
        (ResourceType.CUSTOM_VOICE, "hayley"),
    ):
        runtime.resources.register(
            resource_type=resource_type,
            resource_id=resource_id,
            owner_user_id=None,
            visibility=ResourceVisibility.SYSTEM_PUBLIC,
        )


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    login = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200
    return {"Authorization": f"Bearer {login.json()['token']}"}


def _open_body(minutes: int = 60) -> dict[str, object]:
    return {
        "grants": {
            "projects": ["test-project"],
            "avatar_characters": ["0713"],
            "custom_voices": ["hayley"],
            "avatar_mascots": [],
            "avatar_backgrounds": [],
        },
        "defaults": {
            "project_id": "test-project",
            "character_id": "0713",
            "voice_provider": "indextts",
            "voice_id": "hayley",
            "mascot_id": "",
            "background_id": "",
        },
        "duration_minutes": minutes,
    }


def _join(client: TestClient, **body) -> object:
    # 每次用乾淨的 cookie jar，模擬不同的人掃 QR。
    client.cookies.clear()
    return client.post("/api/v1/loadtest/join", headers=_ORIGIN, json=body)


def _open(client: TestClient, minutes: int = 60):
    admin = _login(client, "admin", _ADMIN_PASSWORD)
    opened = client.post("/api/v1/loadtest/session", headers=admin, json=_open_body(minutes))
    assert opened.status_code == 201, opened.text
    return admin, opened.json()


def test_closed_by_default_and_join_is_public_but_refused(client, clock):
    assert _join(client).status_code == 404
    admin = _login(client, "admin", _ADMIN_PASSWORD)
    assert client.get("/api/v1/loadtest/session", headers=admin).json()["open"] is False


def test_only_admins_open_or_read_the_switch(client, clock):
    client.cookies.clear()
    assert client.get("/api/v1/loadtest/session").status_code == 401
    member = _login(client, "member", _USER_PASSWORD)
    assert client.post("/api/v1/loadtest/session", headers=member, json=_open_body()).status_code == 403
    assert client.post("/api/v1/loadtest/session/close", headers=member).status_code == 403


def test_join_hands_out_a_session_limited_to_the_test_project(client, runtime, clock):
    _, status = _open(client)
    assert status["open"] is True
    assert status["project_id"] == "test-project"
    assert status["entry_path"] == "/loadtest"

    joined = _join(client)
    assert joined.status_code == 200
    assert joined.json()["project_id"] == "test-project"
    assert "openvman_session" in joined.cookies

    me = client.get("/api/v1/auth/me")
    assert me.status_code == 200
    account = me.json()
    assert account["kind"] == AccountType.TEMPORARY.value
    assert account["defaults"]["project_id"] == "test-project"
    user = runtime.users.get_by_id(account["id"])
    projects = {
        item.resource_id
        for item in list_accessible_resources(runtime.resources, user, ResourceType.PROJECT)
    }
    # 另一個專案即使是系統公開的，壓測帳號也碰不到。
    assert projects == {"test-project"}
    assert account["admin_portal_access"] is False


def test_join_needs_the_same_origin(client, clock):
    _open(client)
    client.cookies.clear()
    assert client.post("/api/v1/loadtest/join", json={}).status_code == 403
    assert client.post(
        "/api/v1/loadtest/join", headers={"Origin": "https://evil.example"}, json={},
    ).status_code == 403


def test_a_second_open_is_refused_while_one_is_running(client, runtime, clock):
    admin, _ = _open(client)
    again = client.post("/api/v1/loadtest/session", headers=admin, json=_open_body())
    assert again.status_code == 409
    # 被拒的那次不能留下多的臨時帳號批次。
    assert len(runtime.temporary_accounts.list_batches(visible_to=None)) == 1


def test_joining_while_signed_in_elsewhere_asks_first(client, clock):
    _open(client)
    client.cookies.clear()
    client.post("/api/v1/auth/login", json={"username": "admin", "password": _ADMIN_PASSWORD})
    refused = client.post("/api/v1/loadtest/join", headers=_ORIGIN, json={})
    assert refused.status_code == 409
    assert client.get("/api/v1/auth/me").json()["username"] == "admin"

    replaced = client.post("/api/v1/loadtest/join", headers=_ORIGIN, json={"replace_existing": True})
    assert replaced.status_code == 200
    assert client.get("/api/v1/auth/me").json()["kind"] == AccountType.TEMPORARY.value


def test_joins_spread_over_the_batch_and_never_write_the_auth_db(client, runtime, clock, monkeypatch):
    _open(client)

    def no_writes(*_args, **_kwargs):
        raise AssertionError("join must not write the auth DB")

    monkeypatch.setattr(runtime.temporary_accounts, "activate", no_writes)
    monkeypatch.setattr(runtime.users, "record_login", no_writes)
    seen = set()
    for _ in range(40):
        assert _join(client).status_code == 200
        seen.add(client.get("/api/v1/auth/me").json()["id"])
    assert len(seen) > 1


def test_close_ends_every_session_and_the_next_scan(client, clock):
    admin, _ = _open(client)
    assert _join(client).status_code == 200
    joined_cookie = client.cookies.get("openvman_session")

    closed = client.post("/api/v1/loadtest/session/close", headers=admin)
    assert closed.status_code == 200
    assert closed.json()["open"] is False

    client.cookies.clear()
    client.cookies.set("openvman_session", joined_cookie)
    assert client.get("/api/v1/auth/me").status_code == 401
    assert _join(client).status_code == 404
    # 關了可以再開。
    _open(client)


def test_a_batch_revoked_from_the_accounts_page_reads_as_closed(client, runtime, clock):
    admin, _ = _open(client)
    batch = runtime.temporary_accounts.list_batches(visible_to=None)[0]
    revoked = client.post(
        f"/api/v1/temporary-accounts/batches/{batch.batch.id}/revoke", headers=admin,
    )
    assert revoked.status_code == 200
    assert _join(client).status_code == 404
    assert client.post("/api/v1/loadtest/session/close", headers=admin).status_code == 200
    _open(client)


def test_expiry_closes_it_and_caps_the_session(client, clock):
    admin, status = _open(client, minutes=30)
    joined = _join(client)
    assert 0 < joined.json()["remaining_seconds"] <= 30 * 60

    clock["now"] = clock["now"] + timedelta(minutes=31)
    assert _join(client).status_code == 404
    assert client.get("/api/v1/loadtest/session", headers=admin).json()["open"] is False
    # 到期那筆會自動補上關閉，下一次開放不會被擋。
    _open(client)
