"""Who may switch the mouth engine in the front end, and what they are offered."""

from __future__ import annotations

import gzip
import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.database import AuthDatabase
from app.auth.models import AccountRole, ResourceType, has_mouth_engine_access
from app.auth.passwords import hash_password
from app.auth.routes import auth_router
from app.auth.runtime import AuthRuntime, build_auth_runtime, get_auth_runtime
from app.auth.settings_routes import settings_router
from app.auth.temporary_accounts_routes import temporary_accounts_router
from app.auth.user_repository import UserRepository
from app.auth.users_routes import users_router
from app.config import TTSRouterConfig
from app.routes import avatar as avatar_routes
from tests.auth.test_kiosk import _defaults, _grants, _register_resources

PASSWORD = "mouth-engine-password-1"
PREFS = "/api/v1/settings/my-preferences"


@pytest.fixture()
def runtime(tmp_path: Path) -> AuthRuntime:
    return build_auth_runtime(TTSRouterConfig(
        _env_file=None, env="dev", session_jwt_secret="test-only-session-secret-for-tests-32",
        auth_database_path=str(tmp_path / "accounts.db"),
    ))


@pytest.fixture()
def client(runtime: AuthRuntime) -> TestClient:
    app = FastAPI()
    for router in (auth_router, users_router, temporary_accounts_router, settings_router, avatar_routes.router):
        app.include_router(router)
    app.dependency_overrides[get_auth_runtime] = lambda: runtime
    return TestClient(app)


@pytest.fixture()
def accounts(client: TestClient, runtime: AuthRuntime):
    _register_resources(runtime)
    admin = runtime.users.create(username="admin", password_hash=hash_password(PASSWORD), role=AccountRole.ADMIN)
    user = runtime.users.create(
        username="clerk", password_hash=hash_password(PASSWORD), role=AccountRole.USER, created_by=admin.id,
    )

    def headers(username: str) -> dict[str, str]:
        login = client.post("/api/v1/auth/login", json={"username": username, "password": PASSWORD})
        return {"Authorization": f"Bearer {login.json()['token']}"}

    def grant(enabled: bool | None) -> dict:
        body = {"grants": _grants(), "defaults": _defaults()}
        if enabled is not None:
            body["mouth_engine_access"] = enabled
        response = client.put(f"/api/v1/users/{user.id}/access", headers=headers("admin"), json=body)
        assert response.status_code == 200, response.text
        return response.json()

    return {"admin": headers("admin"), "user": headers("clerk"), "grant": grant, "record": user}


def test_migration_starts_everyone_off_and_can_rerun(tmp_path: Path):
    database = AuthDatabase(tmp_path / "accounts.db")
    database.initialize()
    users = UserRepository(database)
    legacy = users.create(username="legacy", password_hash="hash", role=AccountRole.USER)
    with database.transaction(write=True) as connection:
        connection.execute("ALTER TABLE users DROP COLUMN mouth_engine_access")
        connection.execute("DELETE FROM schema_migrations WHERE version = 35")
    database.initialize()
    database.initialize()
    reloaded = users.get_by_id(legacy.id)
    assert reloaded is not None and reloaded.mouth_engine_access is False


def test_admins_always_may_and_shared_load_test_accounts_never(accounts):
    user = accounts["record"]
    assert has_mouth_engine_access(replace(user, role=AccountRole.ADMIN))
    assert not has_mouth_engine_access(user)
    assert has_mouth_engine_access(replace(user, mouth_engine_access=True))
    assert not has_mouth_engine_access(replace(user, mouth_engine_access=True, loadtest=True))


def test_an_admin_grants_it_and_an_old_client_does_not_clear_it(client, accounts):
    me = lambda: client.get("/api/v1/auth/me", headers=accounts["user"]).json()["mouth_engine_access"]
    assert me() is False
    assert accounts["grant"](True)["mouth_engine_access"] is True
    assert me() is True
    assert accounts["grant"](None)["mouth_engine_access"] is True
    refused = client.put(
        f"/api/v1/users/{accounts['record'].id}/access", headers=accounts["user"],
        json={"grants": _grants(), "defaults": _defaults(), "mouth_engine_access": True},
    )
    assert refused.status_code == 403


@pytest.mark.parametrize("enabled", [False, True])
def test_new_and_temporary_accounts_carry_it(client, accounts, runtime, enabled):
    access = {"grants": _grants(), "defaults": _defaults(), "mouth_engine_access": enabled}
    created = client.post("/api/v1/users", headers=accounts["admin"], json={
        "username": "writer", "password": "writer-password-1", "access": access,
    })
    assert created.json()["mouth_engine_access"] is enabled
    batch = client.post("/api/v1/temporary-accounts/batches", headers=accounts["admin"], json=access).json()
    assert batch["mouth_engine_access"] is enabled
    stored = runtime.users.get_by_id(batch["credentials"][0]["user_id"])
    assert stored is not None and stored.mouth_engine_access is enabled


def test_the_choice_is_kept_only_while_the_account_may_choose(client, accounts):
    def save(values):
        response = client.put(PREFS, headers=accounts["user"], json={"values": values})
        # 前台遇到 403 會把整頁換成「權限不足」，沒權限也只是不存。
        assert response.status_code == 200, response.text
        return response.json()["values"]

    def saved():
        return client.get(PREFS, headers=accounts["user"]).json()["values"]

    assert save({"mouthEngine": "v2", "replyMode": "deep"}) == {"replyMode": "deep"}
    accounts["grant"](True)
    assert "mouthEngine" not in saved()
    assert save({"mouthEngine": "v2"})["mouthEngine"] == "v2"
    accounts["grant"](False)
    assert saved() == {"replyMode": "deep"}
    bad = client.put(PREFS, headers=accounts["user"], json={"values": {"mouthEngine": "gnm"}})
    assert bad.status_code == 422


def test_only_accounts_that_may_choose_are_offered_engines(client, accounts, runtime, tmp_path, monkeypatch):
    character = _grants()["avatar_characters"][0]
    folder = tmp_path / "avatar" / character
    folder.mkdir(parents=True)
    sidecar = folder / "render_data.json.gz"
    store = avatar_routes.AvatarStore(tmp_path / "avatar")
    monkeypatch.setattr(avatar_routes, "get_store", lambda: store)

    def info(headers):
        return client.get("/api/v1/avatar/mouth-engines", headers=headers).json()["engines"][character]

    def write(schema):
        sidecar.write_bytes(gzip.compress(json.dumps({"schema": schema, "frames": []}).encode()))

    assert runtime.resources.list_by_type(ResourceType.AVATAR_CHARACTER)
    accounts["grant"](False)  # 只給人物，不給切換權限
    write("openvman.render.v2")
    assert "choices" not in info(accounts["user"])
    assert info(accounts["admin"])["choices"] == ["original", "v2"]
    accounts["grant"](True)
    assert info(accounts["user"])["choices"] == ["original", "v2"]
    # 舊格式 v2 引擎會拒收，不能列出來讓人選了卻沒有變化。
    write("openvman.render.v1.old")
    assert info(accounts["user"]) == {
        "has_render_data": False, "has_gnm_data": False, "mouth_engine": "original", "choices": ["original"],
    }
