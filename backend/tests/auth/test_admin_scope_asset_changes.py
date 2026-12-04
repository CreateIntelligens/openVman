"""Scoped administrators may only change shared assets their projects own.

資源上限給的是「能用」：人物、背景改名或刪除會波及所有用到它的專案，所以受限
管理員只能動屬於自己範圍內專案的素材；別的專案的、全域的，只能用、不能動，
一律當作不存在（404）。ROOT 與沒設範圍的管理員照舊。
"""

from __future__ import annotations

import io

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.auth.embed_key_routes import router as embed_key_router
from app.auth.middleware import FailClosedAuthMiddleware
from app.auth.models import AccountRole, ResourceType, ResourceVisibility
from app.auth.runtime import build_auth_runtime, get_auth_runtime
from app.config import TTSRouterConfig
from app.routes import avatar as avatar_routes
from app.routes import backgrounds as background_routes

ORIGIN = "https://partner.example"


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, format="PNG")
    return buffer.getvalue()


def _register(runtime, resource_type, resource_id, owner_project_id):
    runtime.resources.register(
        resource_type=resource_type,
        resource_id=resource_id,
        owner_user_id=None,
        visibility=(
            ResourceVisibility.PROJECT
            if owner_project_id
            else ResourceVisibility.SYSTEM_PUBLIC
        ),
        owner_project_id=owner_project_id,
    )


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("AVATAR_ASSETS_DIR", str(tmp_path / "avatar"))
    monkeypatch.setenv("AVATAR_BACKGROUNDS_DIR", str(tmp_path / "backgrounds"))
    from app.config import get_tts_config

    get_tts_config.cache_clear()
    avatar_routes.reset_store()
    background_routes.reset_store()
    monkeypatch.setattr(avatar_routes, "_personas_bound_to", lambda char_id: [])

    runtime = build_auth_runtime(
        TTSRouterConfig(
            _env_file=None,
            env="dev",
            session_jwt_secret="test-only-admin-scope-asset-secret-32",
            auth_database_path=str(tmp_path / "auth.db"),
        )
    )
    root = runtime.users.create_root(username="ai360", password_hash="unused")
    scoped = runtime.users.create(
        username="scoped", password_hash="unused", role=AccountRole.ADMIN, created_by=root.id
    )
    unscoped = runtime.users.create(
        username="unscoped", password_hash="unused", role=AccountRole.ADMIN, created_by=root.id
    )
    for project_id in ("inside", "outside"):
        runtime.resources.upsert_system_resource(
            resource_type=ResourceType.PROJECT, resource_id=project_id
        )

    characters = {"own": "inside", "shared": "outside", "foreign": "outside", "global": None}
    store = avatar_routes.get_store()
    for char_id, owner in characters.items():
        store.create_character(
            char_id=char_id, label=char_id, video_bytes=b"\x1a\x45\xdf\xa3v", data_bytes=b"\x1f\x8bd"
        )
        _register(runtime, ResourceType.AVATAR_CHARACTER, char_id, owner)

    backgrounds = {"own-bg": "inside", "system-bg": None}
    background_store = background_routes.get_store()
    for background_id, owner in backgrounds.items():
        background_store.create_background(
            background_id=background_id, label=background_id, image_bytes=_png(), filename="b.png"
        )
        _register(runtime, ResourceType.AVATAR_BACKGROUND, background_id, owner)

    runtime.admin_scopes.replace(
        admin_user_id=scoped.id,
        updated_by=root.id,
        scoped=True,
        resources=[
            (ResourceType.PROJECT, "inside"),
            (ResourceType.AVATAR_CHARACTER, "own"),
            # 用得到別的專案的人物、也用得到全域人物，但都不是自己專案的。
            (ResourceType.AVATAR_CHARACTER, "shared"),
            (ResourceType.AVATAR_CHARACTER, "global"),
            (ResourceType.AVATAR_BACKGROUND, "own-bg"),
            (ResourceType.AVATAR_BACKGROUND, "system-bg"),
        ],
    )

    app = FastAPI()
    app.include_router(avatar_routes.router)
    app.include_router(background_routes.router)
    app.include_router(embed_key_router)
    app.add_middleware(FailClosedAuthMiddleware, runtime=runtime)
    app.dependency_overrides[get_auth_runtime] = lambda: runtime
    with TestClient(app) as client:
        yield runtime, client, {"root": root, "scoped": scoped, "unscoped": unscoped}


def _headers(runtime, user):
    return {"Authorization": f"Bearer {runtime.tokens.issue(user)}"}


def _exists(char_id: str) -> bool:
    return avatar_routes.get_store().exists(char_id)


@pytest.mark.parametrize("char_id", ["shared", "foreign", "global"])
def test_scoped_admin_cannot_delete_characters_its_projects_do_not_own(setup, char_id):
    runtime, client, users = setup
    headers = _headers(runtime, users["scoped"])

    response = client.delete(f"/api/v1/avatar/{char_id}", headers=headers)

    assert response.status_code == 404
    assert _exists(char_id)


@pytest.mark.parametrize("char_id", ["shared", "foreign", "global"])
def test_scoped_admin_cannot_relabel_or_rename_characters_it_does_not_own(setup, char_id):
    runtime, client, users = setup
    headers = _headers(runtime, users["scoped"])

    relabel = client.patch(f"/api/v1/avatar/{char_id}", json={"label": "x"}, headers=headers)
    rename = client.post(
        f"/api/v1/avatar/{char_id}/rename", json={"new_char_id": "renamed"}, headers=headers
    )

    assert relabel.status_code == 404
    assert rename.status_code == 404
    assert _exists(char_id)
    assert not _exists("renamed")


def test_scoped_admin_changes_characters_its_projects_own(setup):
    runtime, client, users = setup
    headers = _headers(runtime, users["scoped"])

    assert client.patch("/api/v1/avatar/own", json={"label": "新名字"}, headers=headers).status_code == 200
    assert client.delete("/api/v1/avatar/own", headers=headers).status_code == 200
    assert not _exists("own")


@pytest.mark.parametrize("role", ["root", "unscoped"])
def test_root_and_unscoped_admins_still_change_any_character(setup, role):
    runtime, client, users = setup

    response = client.delete("/api/v1/avatar/foreign", headers=_headers(runtime, users[role]))

    assert response.status_code == 200
    assert not _exists("foreign")


def test_rename_keeps_the_character_inside_its_project(setup):
    runtime, client, users = setup

    response = client.post(
        "/api/v1/avatar/foreign/rename",
        json={"new_char_id": "foreign2"},
        headers=_headers(runtime, users["root"]),
    )

    assert response.status_code == 200
    record = runtime.resources.get(ResourceType.AVATAR_CHARACTER, "foreign2")
    assert record is not None
    assert record.owner_project_id == "outside"
    assert record.visibility is ResourceVisibility.PROJECT


def test_scoped_admin_cannot_change_a_system_background(setup):
    runtime, client, users = setup
    headers = _headers(runtime, users["scoped"])

    relabel = client.patch("/api/v1/backgrounds/system-bg", json={"label": "x"}, headers=headers)
    delete = client.delete("/api/v1/backgrounds/system-bg", headers=headers)

    assert relabel.status_code == 404
    assert delete.status_code == 404
    assert background_routes.get_store().exists("system-bg")


def test_scoped_admin_changes_its_own_project_background(setup):
    runtime, client, users = setup

    response = client.delete(
        "/api/v1/backgrounds/own-bg", headers=_headers(runtime, users["scoped"])
    )

    assert response.status_code == 200


def test_unscoped_admin_still_changes_a_system_background(setup):
    runtime, client, users = setup

    response = client.delete(
        "/api/v1/backgrounds/system-bg", headers=_headers(runtime, users["unscoped"])
    )

    assert response.status_code == 200


def _fake_jobs(monkeypatch):
    jobs = {
        "in": {"job_id": "in", "project_id": "inside", "state": "failed"},
        "out": {"job_id": "out", "project_id": "outside", "state": "failed"},
        "none": {"job_id": "none", "project_id": None, "state": "failed"},
    }
    deleted: list[str] = []

    async def list_jobs(*, store, runtime):
        return list(jobs.values())

    async def get_job(job_id, *, store, runtime):
        return jobs.get(job_id)

    async def delete_job(job_id):
        deleted.append(job_id)
        return job_id in jobs

    monkeypatch.setattr(avatar_routes.avatar_jobs, "list_jobs", list_jobs)
    monkeypatch.setattr(avatar_routes.avatar_jobs, "get_job", get_job)
    monkeypatch.setattr(avatar_routes.avatar_jobs, "delete_job", delete_job)
    return deleted


def test_scoped_admin_sees_and_deletes_only_jobs_of_its_projects(setup, monkeypatch):
    runtime, client, users = setup
    deleted = _fake_jobs(monkeypatch)
    headers = _headers(runtime, users["scoped"])

    listed = client.get("/api/v1/avatar/jobs", headers=headers).json()["jobs"]
    assert [job["job_id"] for job in listed] == ["in"]
    assert client.get("/api/v1/avatar/jobs/out", headers=headers).status_code == 404
    assert client.delete("/api/v1/avatar/jobs/out", headers=headers).status_code == 404
    assert client.delete("/api/v1/avatar/jobs/none", headers=headers).status_code == 404
    assert client.delete("/api/v1/avatar/jobs/in", headers=headers).status_code == 200
    assert deleted == ["in"]


def test_unscoped_admin_sees_every_job(setup, monkeypatch):
    runtime, client, users = setup
    _fake_jobs(monkeypatch)

    listed = client.get(
        "/api/v1/avatar/jobs", headers=_headers(runtime, users["unscoped"])
    ).json()["jobs"]

    assert sorted(job["job_id"] for job in listed) == ["in", "none", "out"]


def _create_key(client, headers, **fields):
    return client.post(
        "/api/v1/embed-keys",
        json={"project_id": "inside", "allowed_origins": [ORIGIN], **fields},
        headers=headers,
    )


def test_scoped_admin_cannot_put_an_out_of_scope_character_on_a_key(setup):
    runtime, client, users = setup
    headers = _headers(runtime, users["scoped"])

    assert _create_key(client, headers, default_character_id="foreign").status_code == 404
    assert _create_key(client, headers, allowed_character_ids=["foreign"]).status_code == 404

    created = _create_key(client, headers, default_character_id="shared")
    assert created.status_code == 201
    key_id = created.json()["key_id"]
    update = client.patch(
        f"/api/v1/embed-keys/{key_id}",
        json={"allowed_character_ids": ["foreign"]},
        headers=headers,
    )
    assert update.status_code == 404


def _upload_character(client, headers, char_id, project_id=None):
    data = {"char_id": char_id, "label": char_id}
    if project_id:
        data["project_id"] = project_id
    return client.post(
        "/api/v1/avatar",
        data=data,
        files={
            "video": ("01.webm", io.BytesIO(b"\x1a\x45\xdf\xa3v"), "video/webm"),
            "data": ("combined_data.json.gz", io.BytesIO(b"\x1f\x8bd"), "application/gzip"),
        },
        headers=headers,
    )


@pytest.fixture
def global_runtime(setup, monkeypatch):
    # 上傳路由檢查專案時用全域 runtime（resolve_resource 沒帶 admin_scopes）。
    runtime = setup[0]
    monkeypatch.setattr("app.auth.runtime.get_auth_runtime", lambda: runtime)
    return setup


def test_scoped_admin_manages_what_it_uploads_into_its_project(global_runtime):
    runtime, client, users = global_runtime
    headers = _headers(runtime, users["scoped"])

    assert _upload_character(client, headers, "fresh", "inside").status_code == 200
    assert client.patch("/api/v1/avatar/fresh", json={"label": "新"}, headers=headers).status_code == 200
    key = _create_key(client, headers, default_character_id="fresh")
    assert key.status_code == 201
    assert client.delete("/api/v1/avatar/fresh", headers=headers).status_code == 200


def test_scoped_admin_cannot_upload_global_assets(global_runtime):
    runtime, client, users = global_runtime
    headers = _headers(runtime, users["scoped"])

    character = _upload_character(client, headers, "noproject")
    background = client.post(
        "/api/v1/backgrounds",
        data={"background_id": "noproject-bg", "label": "x"},
        files={"image": ("b.png", io.BytesIO(_png()), "image/png")},
        headers=headers,
    )

    assert character.status_code == 403
    assert background.status_code == 403
    assert not _exists("noproject")
    assert not background_routes.get_store().exists("noproject-bg")


def test_upload_does_not_take_over_another_projects_leftover_row(global_runtime):
    runtime, client, users = global_runtime
    _register(runtime, ResourceType.AVATAR_CHARACTER, "ghost", "outside")

    response = _upload_character(client, _headers(runtime, users["scoped"]), "ghost", "inside")

    assert response.status_code == 409
    assert not _exists("ghost")


def test_rename_moves_scope_and_grants_with_the_character(setup):
    runtime, client, users = setup
    member = runtime.users.create(
        username="member", password_hash="unused", role=AccountRole.USER, created_by=users["root"].id
    )
    with runtime.resources.database.transaction(write=True) as connection:
        connection.execute(
            "INSERT INTO resource_grants (grantee_user_id, resource_type, resource_id,"
            " granted_by, created_at) VALUES (?, 'avatar_character', 'own', ?, ?)",
            (member.id, users["root"].id, "2026-12-04T00:00:00Z"),
        )
    headers = _headers(runtime, users["scoped"])

    response = client.post("/api/v1/avatar/own/rename", json={"new_char_id": "own2"}, headers=headers)

    assert response.status_code == 200
    scope = runtime.admin_scopes.get(users["scoped"].id)
    assert scope.allows(ResourceType.AVATAR_CHARACTER, "own2")
    assert not scope.allows(ResourceType.AVATAR_CHARACTER, "own")
    assert runtime.resources.has_grant(member.id, ResourceType.AVATAR_CHARACTER, "own2")
    record = runtime.resources.get(ResourceType.AVATAR_CHARACTER, "own2")
    assert record.owner_project_id == "inside"
    assert client.patch("/api/v1/avatar/own2", json={"label": "x"}, headers=headers).status_code == 200


def test_rename_onto_a_leftover_row_is_refused(setup):
    runtime, client, users = setup
    _register(runtime, ResourceType.AVATAR_CHARACTER, "ghost", "outside")

    response = client.post(
        "/api/v1/avatar/own/rename",
        json={"new_char_id": "ghost"},
        headers=_headers(runtime, users["scoped"]),
    )

    assert response.status_code == 409
    assert _exists("own")
    assert runtime.resources.get(ResourceType.AVATAR_CHARACTER, "ghost").owner_project_id == "outside"


def test_failed_rename_puts_the_files_back(setup, monkeypatch):
    runtime, client, users = setup

    def broken_rename(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(runtime.resources, "rename", broken_rename)
    with TestClient(client.app, raise_server_exceptions=False) as raw:
        response = raw.post(
            "/api/v1/avatar/foreign/rename",
            json={"new_char_id": "foreign2"},
            headers=_headers(runtime, users["root"]),
        )

    assert response.status_code == 500
    assert _exists("foreign")
    assert not _exists("foreign2")
    assert runtime.resources.get(ResourceType.AVATAR_CHARACTER, "foreign") is not None


def test_embed_key_character_ids_are_stored_trimmed(setup):
    runtime, client, users = setup

    created = _create_key(
        client, _headers(runtime, users["scoped"]), allowed_character_ids=[" shared "]
    )

    assert created.status_code == 201
    assert created.json()["allowed_character_ids"] == ["shared"]
