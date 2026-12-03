"""Authentication and account-administration API tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.middleware import FailClosedAuthMiddleware, is_public_path
from app.auth.models import ResourceType, ResourceVisibility
from app.auth.resources import (
    ResourceNotFoundError,
    list_accessible_resources,
    resolve_resource,
)
from app.auth.routes import auth_router
from app.auth.users_routes import users_router
from app.auth.runtime import AuthRuntime, build_auth_runtime, get_auth_runtime
from app.config import TTSRouterConfig

_ADMIN_PASSWORD = "admin-password"
_USER_PASSWORD = "user-password"


@pytest.fixture()
def runtime(tmp_path: Path) -> AuthRuntime:
    config = TTSRouterConfig(
        _env_file=None,
        env="dev",
        session_jwt_secret="test-only-session-secret-for-tests-32",
        auth_database_path=str(tmp_path / "accounts.db"),
    )
    return build_auth_runtime(config)


@pytest.fixture()
def client(runtime: AuthRuntime) -> TestClient:
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(users_router)
    app.dependency_overrides[get_auth_runtime] = lambda: runtime
    return TestClient(app)


def _bootstrap_admin(runtime: AuthRuntime):
    from app.auth.models import AccountRole
    from app.auth.passwords import hash_password

    return runtime.users.create(
        username="admin",
        password_hash=hash_password(_ADMIN_PASSWORD),
        role=AccountRole.ADMIN,
    )


def _login(client: TestClient, username: str, password: str) -> dict:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    return response.json()


def _origin_headers() -> dict[str, str]:
    return {"Origin": "http://testserver"}


def test_session_reports_login_state_without_an_error(client, runtime):
    admin = _bootstrap_admin(runtime)

    anonymous = client.get("/api/v1/auth/session")
    assert anonymous.status_code == 200
    assert anonymous.json() == {"account": None}

    client.cookies.set("openvman_session", "not-a-real-token")
    expired = client.get("/api/v1/auth/session")
    assert expired.status_code == 200
    assert expired.json() == {"account": None}
    client.cookies.clear()

    login = _login(client, admin.username, _ADMIN_PASSWORD)
    signed_in = client.get("/api/v1/auth/session")
    assert signed_in.status_code == 200
    assert signed_in.json() == {"account": login["account"]}

    # /auth/me 的語意不變，既有的 API 呼叫端照舊拿到 401。
    client.cookies.clear()
    assert client.get("/api/v1/auth/me").status_code == 401


def test_login_me_bearer_cookie_logout_and_generic_failures(client, runtime):
    admin = _bootstrap_admin(runtime)

    wrong_password = client.post(
        "/api/v1/auth/login",
        json={"username": admin.username, "password": "wrong-password"},
    )
    unknown_account = client.post(
        "/api/v1/auth/login",
        json={"username": "missing", "password": "wrong-password"},
    )
    assert wrong_password.status_code == unknown_account.status_code == 401
    assert (
        wrong_password.json()
        == unknown_account.json()
        == {"detail": "Invalid credentials"}
    )

    login = _login(client, " ADMIN ", _ADMIN_PASSWORD)
    assert login["account"] == {
        "id": admin.id,
        "username": "admin",
        "role": "admin",
        "kind": "formal",
        "disabled": False,
        "created_at": admin.created_at,
        "created_by": None,
        "expires_at": None,
        "remaining_seconds": None,
        "defaults": None,
        "admin_portal_access": True,
        "kiosk": False,
        "loadtest": False,
        "ai_cleanup_access": True,
        "web_search_access": False,
        "vendor_name": None,
        "account_management_access": False,
    }
    assert login["token"]

    cookie_me = client.get("/api/v1/auth/me")
    bearer_me = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {login['token']}"},
    )
    assert cookie_me.status_code == bearer_me.status_code == 200
    assert cookie_me.json() == bearer_me.json() == login["account"]

    missing_origin = client.post("/api/v1/auth/logout")
    assert missing_origin.status_code == 403
    logout = client.post("/api/v1/auth/logout", headers=_origin_headers())
    assert logout.status_code == 200
    assert logout.json() == {"ok": True}
    assert client.get("/api/v1/auth/me").status_code == 401


def test_admin_portal_access_defaults_denied_and_can_be_replaced(
    client,
    runtime,
):
    from app.auth.models import AccountRole
    from app.auth.passwords import hash_password

    admin = _bootstrap_admin(runtime)
    user = runtime.users.create(
        username="portal-user",
        password_hash=hash_password(_USER_PASSWORD),
        role=AccountRole.USER,
        # admin 只管得到自己建立的帳號，這裡要如實帶上建立者。
        created_by=admin.id,
    )
    for resource_type, resource_id in (
        (ResourceType.PROJECT, "portal-project"),
        (ResourceType.AVATAR_CHARACTER, "portal-character"),
        (ResourceType.CUSTOM_VOICE, "portal-voice"),
    ):
        runtime.resources.register(
            resource_type=resource_type,
            resource_id=resource_id,
            owner_user_id=admin.id if resource_type is ResourceType.PROJECT else None,
            visibility=(
                ResourceVisibility.PRIVATE
                if resource_type is ResourceType.PROJECT
                else ResourceVisibility.SYSTEM_PUBLIC
            ),
        )

    generic_login = _login(client, user.username, _USER_PASSWORD)
    generic_headers = {
        "Authorization": f"Bearer {generic_login['token']}",
    }
    assert generic_login["account"]["admin_portal_access"] is False
    assert client.post(
        "/api/v1/auth/admin-login",
        json={"username": user.username, "password": _USER_PASSWORD},
    ).status_code == 403
    assert client.get("/api/v1/auth/admin-me", headers=generic_headers).status_code == 403
    assert client.get("/api/v1/auth/me", headers=generic_headers).status_code == 200

    admin_headers = {
        "Authorization": f"Bearer {_login(client, admin.username, _ADMIN_PASSWORD)['token']}",
    }
    access = {
        "grants": {
            "projects": ["portal-project"],
            "avatar_characters": ["portal-character"],
            "custom_voices": ["portal-voice"],
            "avatar_mascots": [],
            "avatar_backgrounds": [],
            "asr_engines": [],
        },
        "defaults": {
            "project_id": "portal-project",
            "character_id": "portal-character",
            "voice_provider": "indextts",
            "voice_id": "portal-voice",
            "mascot_id": "",
            "background_id": "",
        },
        "admin_portal_access": True,
    }
    granted = client.put(
        f"/api/v1/users/{user.id}/access",
        headers=admin_headers,
        json=access,
    )
    assert granted.status_code == 200
    assert granted.json()["admin_portal_access"] is True
    assert client.get("/api/v1/auth/me", headers=generic_headers).status_code == 401

    portal_login = client.post(
        "/api/v1/auth/admin-login",
        json={"username": user.username, "password": _USER_PASSWORD},
    )
    assert portal_login.status_code == 200
    portal_headers = {
        "Authorization": f"Bearer {portal_login.json()['token']}",
    }
    assert client.get("/api/v1/auth/admin-me", headers=portal_headers).status_code == 200

    access["admin_portal_access"] = False
    denied = client.put(
        f"/api/v1/users/{user.id}/access",
        headers=admin_headers,
        json=access,
    )
    assert denied.status_code == 200
    assert denied.json()["admin_portal_access"] is False
    assert client.get("/api/v1/auth/me", headers=portal_headers).status_code == 401


def test_production_login_cookie_has_required_flags(tmp_path: Path):
    config = TTSRouterConfig(
        _env_file=None,
        env="prod",
        session_jwt_secret="test-only-session-secret-for-tests-32",
        auth_database_path=str(tmp_path / "accounts.db"),
    )
    runtime = build_auth_runtime(config)
    _bootstrap_admin(runtime)
    app = FastAPI()
    app.include_router(auth_router)
    app.dependency_overrides[get_auth_runtime] = lambda: runtime

    with TestClient(app, base_url="https://testserver") as secure_client:
        response = secure_client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": _ADMIN_PASSWORD},
        )

    cookie = response.headers["set-cookie"]
    assert "openvman_session=" in cookie
    assert "HttpOnly" in cookie
    assert "Path=/" in cookie
    assert "SameSite=lax" in cookie
    assert "Secure" in cookie


def test_admin_lifecycle_creator_revocation_and_immediate_disable(client, runtime):
    admin = _bootstrap_admin(runtime)
    admin_login = _login(client, admin.username, _ADMIN_PASSWORD)
    admin_headers = {
        "Authorization": f"Bearer {admin_login['token']}",
    }

    created = client.post(
        "/api/v1/users",
        headers=admin_headers,
        json={
            "username": "Alice",
            "password": _USER_PASSWORD,
            "role": "user",
        },
    )
    assert created.status_code == 201
    user = created.json()
    assert user["created_by"] == admin.id
    assert user["resource_counts"] == {}

    duplicate = client.post(
        "/api/v1/users",
        headers=admin_headers,
        json={
            "username": " alice ",
            "password": _USER_PASSWORD,
            "role": "user",
        },
    )
    assert duplicate.status_code == 409

    user_login = _login(client, "alice", _USER_PASSWORD)
    user_headers = {"Authorization": f"Bearer {user_login['token']}"}
    denied = client.get("/api/v1/users", headers=user_headers)
    assert denied.status_code == 403

    revoked = client.post(f"/api/v1/users/{user['id']}/revoke", headers=admin_headers)
    assert revoked.status_code == 200
    assert client.get("/api/v1/auth/me", headers=user_headers).status_code == 401

    user_login = _login(client, "alice", _USER_PASSWORD)
    user_headers = {"Authorization": f"Bearer {user_login['token']}"}
    disabled = client.patch(
        f"/api/v1/users/{user['id']}/disabled",
        headers=admin_headers,
        json={"disabled": True},
    )
    assert disabled.status_code == 200
    assert disabled.json()["disabled"] is True
    assert client.get("/api/v1/auth/me", headers=user_headers).status_code == 401

    enabled = client.patch(
        f"/api/v1/users/{user['id']}/disabled",
        headers=admin_headers,
        json={"disabled": False},
    )
    assert enabled.status_code == 200
    assert enabled.json()["disabled"] is False


def test_admin_creates_formal_account_with_access_atomically(client, runtime):
    _bootstrap_admin(runtime)
    admin_headers = {
        "Authorization": f"Bearer {_login(client, 'admin', _ADMIN_PASSWORD)['token']}",
    }
    for resource_type, resource_id in (
        (ResourceType.PROJECT, "project-a"),
        (ResourceType.AVATAR_CHARACTER, "character-a"),
        (ResourceType.CUSTOM_VOICE, "voice-a"),
    ):
        runtime.resources.register(
            resource_type=resource_type,
            resource_id=resource_id,
            visibility=ResourceVisibility.SYSTEM_PUBLIC,
            owner_user_id=None,
            metadata={"label": resource_id},
        )

    access = {
        "grants": {
            "projects": ["project-a"],
            "avatar_characters": ["character-a"],
            "custom_voices": ["voice-a"],
            "avatar_mascots": [],
            "avatar_backgrounds": [],
            "asr_engines": [],
        },
        "defaults": {
            "project_id": "project-a",
            "character_id": "character-a",
            "voice_provider": "indextts",
            "voice_id": "voice-a",
            "mascot_id": "",
            "background_id": "",
        },
        "admin_portal_access": True,
    }
    created = client.post(
        "/api/v1/users",
        headers=admin_headers,
        json={
            "username": "ready-user",
            "password": _USER_PASSWORD,
            "role": "user",
            "access": access,
        },
    )

    assert created.status_code == 201
    assert created.json()["grants"] == {
        **access["grants"],
        "project_permissions": {
            "project-a": {"edit_knowledge": True, "edit_settings": True},
        },
    }
    assert created.json()["defaults"] == access["defaults"]
    assert created.json()["admin_portal_access"] is True

    invalid = client.post(
        "/api/v1/users",
        headers=admin_headers,
        json={
            "username": "incomplete-user",
            "password": _USER_PASSWORD,
            "role": "user",
            "access": {
                **access,
                "grants": {
                    **access["grants"],
                    "projects": ["missing-project"],
                },
                "defaults": {
                    **access["defaults"],
                    "project_id": "missing-project",
                },
            },
        },
    )
    assert invalid.status_code == 422
    assert runtime.users.get_by_username("incomplete-user") is None


def test_admin_assigns_and_replaces_formal_account_resource_access(
    client,
    runtime,
):
    admin = _bootstrap_admin(runtime)
    admin_headers = {
        "Authorization": f"Bearer {_login(client, 'admin', _ADMIN_PASSWORD)['token']}",
    }
    resources = (
        (ResourceType.PROJECT, "project-a", ResourceVisibility.PRIVATE, admin.id),
        (ResourceType.PROJECT, "project-b", ResourceVisibility.PRIVATE, admin.id),
        (
            ResourceType.AVATAR_CHARACTER,
            "character-a",
            ResourceVisibility.SYSTEM_PUBLIC,
            None,
        ),
        (
            ResourceType.AVATAR_CHARACTER,
            "character-b",
            ResourceVisibility.SYSTEM_PUBLIC,
            None,
        ),
        (
            ResourceType.CUSTOM_VOICE,
            "voice-a",
            ResourceVisibility.SYSTEM_PUBLIC,
            None,
        ),
        (
            ResourceType.CUSTOM_VOICE,
            "voice-b",
            ResourceVisibility.SYSTEM_PUBLIC,
            None,
        ),
    )
    for resource_type, resource_id, visibility, owner_user_id in resources:
        runtime.resources.register(
            resource_type=resource_type,
            resource_id=resource_id,
            visibility=visibility,
            owner_user_id=owner_user_id,
            metadata={
                "label": resource_id,
                **(
                    {"provider": "indextts"}
                    if resource_type is ResourceType.CUSTOM_VOICE
                    else {}
                ),
            },
        )

    created = client.post(
        "/api/v1/users",
        headers=admin_headers,
        json={
            "username": "scoped-user",
            "password": _USER_PASSWORD,
            "role": "user",
        },
    ).json()
    user = runtime.users.get_by_id(created["id"])
    assert user is not None
    assert list_accessible_resources(
        runtime.resources,
        user,
        ResourceType.AVATAR_CHARACTER,
    ) == []

    options = client.get("/api/v1/users/access-options", headers=admin_headers)
    assert options.status_code == 200
    assert {item["id"] for item in options.json()["projects"]} == {
        "project-a",
        "project-b",
    }

    first_access = {
        "grants": {
            "projects": ["project-a"],
            "avatar_characters": ["character-a"],
            "custom_voices": ["voice-a"],
            "avatar_mascots": [],
            "avatar_backgrounds": [],
            "asr_engines": [],
        },
        "defaults": {
            "project_id": "project-a",
            "character_id": "character-a",
            "voice_provider": "indextts",
            "voice_id": "voice-a",
            "mascot_id": "",
            "background_id": "",
        },
    }
    updated = client.put(
        f"/api/v1/users/{user.id}/access",
        headers=admin_headers,
        json=first_access,
    )
    assert updated.status_code == 200
    assert updated.json()["grants"] == {
        **first_access["grants"],
        "project_permissions": {
            "project-a": {"edit_knowledge": False, "edit_settings": False},
        },
    }
    assert updated.json()["defaults"] == first_access["defaults"]
    assert {
        record.resource_id
        for record in list_accessible_resources(
            runtime.resources,
            user,
            ResourceType.AVATAR_CHARACTER,
        )
    } == {"character-a"}
    with pytest.raises(ResourceNotFoundError):
        resolve_resource(
            runtime.resources,
            user,
            ResourceType.AVATAR_CHARACTER,
            "character-b",
        )

    second_access = {
        "grants": {
            "projects": ["project-b"],
            "avatar_characters": ["character-b"],
            "custom_voices": ["voice-b"],
            "avatar_mascots": [],
            "avatar_backgrounds": [],
            "asr_engines": [],
        },
        "defaults": {
            "project_id": "project-b",
            "character_id": "character-b",
            "voice_provider": "indextts",
            "voice_id": "voice-b",
            "mascot_id": "",
            "background_id": "",
        },
    }
    replaced = client.put(
        f"/api/v1/users/{user.id}/access",
        headers=admin_headers,
        json=second_access,
    )
    assert replaced.status_code == 200
    assert replaced.json()["grants"] == {
        **second_access["grants"],
        "project_permissions": {
            "project-b": {"edit_knowledge": False, "edit_settings": False},
        },
    }
    with pytest.raises(ResourceNotFoundError):
        resolve_resource(
            runtime.resources,
            user,
            ResourceType.PROJECT,
            "project-a",
        )

    user_headers = {
        "Authorization": f"Bearer {_login(client, 'scoped-user', _USER_PASSWORD)['token']}",
    }
    assert client.get(
        "/api/v1/users/access-options",
        headers=user_headers,
    ).status_code == 403
    assert client.put(
        f"/api/v1/users/{user.id}/access",
        headers=user_headers,
        json=first_access,
    ).status_code == 403


def test_account_deletion_resource_counts_and_admin_self_protection(client, runtime):
    admin = _bootstrap_admin(runtime)
    admin_login = _login(client, admin.username, _ADMIN_PASSWORD)
    headers = {"Authorization": f"Bearer {admin_login['token']}"}
    self_disable = client.patch(
        f"/api/v1/users/{admin.id}/disabled",
        headers=headers,
        json={"disabled": True},
    )
    self_delete = client.delete(f"/api/v1/users/{admin.id}", headers=headers)
    assert self_disable.status_code == self_delete.status_code == 403

    created = client.post(
        "/api/v1/users",
        headers=headers,
        json={
            "username": "resource-owner",
            "password": _USER_PASSWORD,
            "role": "user",
        },
    ).json()
    runtime.resources.register(
        resource_type=ResourceType.PROJECT,
        resource_id="project-owned",
        owner_user_id=created["id"],
        visibility=ResourceVisibility.PRIVATE,
    )
    account_list = client.get("/api/v1/users", headers=headers)
    listed_owner = next(
        account for account in account_list.json() if account["id"] == created["id"]
    )
    assert listed_owner["resource_counts"] == {"project": 1}
    client.patch(
        f"/api/v1/users/{created['id']}/disabled",
        headers=headers,
        json={"disabled": True},
    )

    blocked = client.delete(f"/api/v1/users/{created['id']}", headers=headers)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["resource_counts"] == {"project": 1}
    assert runtime.users.get_by_id(created["id"]) is not None

    runtime.resources.unregister(ResourceType.PROJECT, "project-owned")
    deleted = client.delete(f"/api/v1/users/{created['id']}", headers=headers)
    assert deleted.status_code == 204
    assert runtime.users.get_by_id(created["id"]) is None


def test_fail_closed_middleware_ignores_query_tokens_and_enforces_csrf(runtime):
    admin = _bootstrap_admin(runtime)
    token = runtime.tokens.issue(admin)
    app = FastAPI()

    @app.get("/healthz")
    def public_health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/private")
    def private_get() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/private")
    def private_post() -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(FailClosedAuthMiddleware, runtime=runtime)
    isolated_client = TestClient(app)

    assert is_public_path("/api/v1/auth/admin-login") is True
    assert is_public_path("/api/v1/auth/admin-temporary-login") is True
    assert is_public_path("/api/v1/auth/admin-me") is False
    assert isolated_client.get("/healthz").status_code == 200
    assert isolated_client.get("/private").status_code == 401
    assert isolated_client.get(f"/private?token={token}").status_code == 401

    isolated_client.cookies.set("openvman_session", token)
    assert (
        isolated_client.post(
            "/private",
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    bearer = isolated_client.post(
        "/private",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert bearer.status_code == 200


def test_account_list_survives_an_account_with_only_asr_grants(client, runtime):
    # 2026-10-14 正式機：4 個帳號只被授權辨識引擎，讀取時用寫入規則（專案、人物、聲音
    # 至少各一）驗證，GET /api/v1/users 整個 500，後台帳號頁打不開。
    from datetime import datetime, timezone

    from app.auth.models import AccountRole, ResourceType, ResourceVisibility
    from app.auth.passwords import hash_password

    admin = _bootstrap_admin(runtime)
    headers = {"Authorization": f"Bearer {_login(client, admin.username, _ADMIN_PASSWORD)['token']}"}
    partial = runtime.users.create(
        username="asr-only", password_hash=hash_password(_USER_PASSWORD), role=AccountRole.USER,
        created_by=admin.id,
    )
    runtime.resources.register(
        resource_type=ResourceType.ASR_ENGINE, resource_id="breeze",
        owner_user_id=None, visibility=ResourceVisibility.SYSTEM_PUBLIC,
    )
    with runtime.database.transaction(write=True) as connection:
        connection.execute(
            "INSERT INTO resource_grants(grantee_user_id, resource_type, resource_id, granted_by,"
            " created_at) VALUES (?, 'asr_engine', 'breeze', ?, ?)",
            (partial.id, admin.id, datetime.now(timezone.utc).isoformat()),
        )

    response = client.get("/api/v1/users", headers=headers)

    assert response.status_code == 200
    row = next(u for u in response.json() if u["id"] == partial.id)
    assert row["grants"]["asr_engines"] == ["breeze"]
    assert row["grants"]["projects"] == []
