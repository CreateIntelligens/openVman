import io
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import avatar as avatar_routes


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AVATAR_ASSETS_DIR", str(tmp_path))
    from app.config import get_tts_config
    get_tts_config.cache_clear()
    avatar_routes.reset_store()
    monkeypatch.setattr(avatar_routes, "_personas_bound_to", lambda char_id: [])

    from app.auth.dependencies import AuthTransport, CurrentAccount, get_current_account, require_admin
    from app.auth.models import AccountRole
    from app.auth.passwords import hash_password
    from app.auth.runtime import get_auth_runtime

    runtime = get_auth_runtime()
    admin = runtime.users.get_by_username("admin")
    if not admin:
        admin = runtime.users.create(
            username="admin",
            password_hash=hash_password("admin-password"),
            role=AccountRole.ADMIN,
        )
    current = CurrentAccount(user=admin, transport=AuthTransport.BEARER)

    app = FastAPI()
    app.dependency_overrides[get_current_account] = lambda: current
    app.dependency_overrides[require_admin] = lambda: current
    app.include_router(avatar_routes.router)
    return TestClient(app)


def _upload(client, char_id="008", label="角色八", video=b"\x1a\x45\xdf\xa3v", data=b"\x1f\x8bd"):
    return client.post(
        "/api/v1/avatar",
        data={"char_id": char_id, "label": label},
        files={
            "video": ("01.webm", io.BytesIO(video), "video/webm"),
            "data": ("combined_data.json.gz", io.BytesIO(data), "application/gzip"),
        },
    )


def test_list_empty(client):
    r = client.get("/api/v1/avatar")
    assert r.status_code == 200
    assert r.json() == {"characters": []}


def test_upload_then_list(client):
    assert _upload(client).status_code == 200
    chars = client.get("/api/v1/avatar").json()["characters"]
    assert len(chars) == 1
    assert chars[0]["char_id"] == "008"


def test_upload_bad_extension(client):
    r = client.post(
        "/api/v1/avatar",
        data={"char_id": "008", "label": "x"},
        files={
            "video": ("01.mp4", io.BytesIO(b"\x1a\x45\xdf\xa3"), "video/mp4"),
            "data": ("d.gz", io.BytesIO(b"\x1f\x8b"), "application/gzip"),
        },
    )
    assert r.status_code == 415


def test_upload_bad_magic(client):
    r = client.post(
        "/api/v1/avatar",
        data={"char_id": "008", "label": "x"},
        files={
            "video": ("01.webm", io.BytesIO(b"NOTWEBM"), "video/webm"),
            "data": ("d.gz", io.BytesIO(b"\x1f\x8b"), "application/gzip"),
        },
    )
    assert r.status_code == 415


def test_upload_stops_once_the_combined_limit_is_passed(client, monkeypatch):
    monkeypatch.setenv("AVATAR_MAX_UPLOAD_BYTES", "16")
    from app.config import get_tts_config

    get_tts_config.cache_clear()
    r = _upload(client, video=b"\x1a\x45\xdf\xa3" + b"v" * 8, data=b"\x1f\x8b" + b"d" * 8)
    assert r.status_code == 413
    assert "合計上限" in r.json()["detail"]
    assert client.get("/api/v1/avatar").json() == {"characters": []}


def test_upload_duplicate_conflict(client):
    assert _upload(client).status_code == 200
    assert _upload(client).status_code == 409


def test_upload_invalid_char_id(client):
    r = client.post(
        "/api/v1/avatar",
        data={"char_id": "a/b", "label": "x"},
        files={
            "video": ("01.webm", io.BytesIO(b"\x1a\x45\xdf\xa3"), "video/webm"),
            "data": ("d.gz", io.BytesIO(b"\x1f\x8b"), "application/gzip"),
        },
    )
    assert r.status_code == 400


def test_delete(client):
    from app.auth.models import ResourceType
    from app.auth.runtime import get_auth_runtime

    _upload(client)
    runtime = get_auth_runtime()
    assert runtime.resources.get(ResourceType.AVATAR_CHARACTER, "008") is not None

    assert client.delete("/api/v1/avatar/008").status_code == 200
    assert client.get("/api/v1/avatar").json()["characters"] == []
    assert runtime.resources.get(ResourceType.AVATAR_CHARACTER, "008") is None


def test_delete_missing_404(client):
    assert client.delete("/api/v1/avatar/nope").status_code == 404


def test_delete_bound_conflict(client, monkeypatch):
    _upload(client)
    monkeypatch.setattr(avatar_routes, "_personas_bound_to", lambda char_id: ["doctor01"])
    r = client.delete("/api/v1/avatar/008")
    assert r.status_code == 409
    assert "doctor01" in r.json()["detail"]


def test_rename(client):
    from app.auth.models import ResourceType
    from app.auth.runtime import get_auth_runtime

    _upload(client, char_id="008")
    r = client.post("/api/v1/avatar/008/rename", json={"new_char_id": "008b"})
    assert r.status_code == 200
    ids = [c["char_id"] for c in client.get("/api/v1/avatar").json()["characters"]]
    assert ids == ["008b"]
    resources = get_auth_runtime().resources
    assert resources.get(ResourceType.AVATAR_CHARACTER, "008") is None
    assert resources.get(ResourceType.AVATAR_CHARACTER, "008b") is not None


def test_update_label(client):
    _upload(client, char_id="008", label="角色八")
    r = client.patch("/api/v1/avatar/008", json={"label": "新的名字"})
    assert r.status_code == 200
    assert r.json()["character"]["char_id"] == "008"
    assert r.json()["character"]["label"] == "新的名字"
    chars = client.get("/api/v1/avatar").json()["characters"]
    assert chars[0]["char_id"] == "008"
    assert chars[0]["label"] == "新的名字"


def test_rename_conflict(client):
    _upload(client, char_id="008")
    _upload(client, char_id="009")
    r = client.post("/api/v1/avatar/008/rename", json={"new_char_id": "009"})
    assert r.status_code == 409


def test_rename_bound_conflict(client, monkeypatch):
    _upload(client, char_id="008")
    monkeypatch.setattr(avatar_routes, "_personas_bound_to", lambda char_id: ["doctor01"])
    r = client.post("/api/v1/avatar/008/rename", json={"new_char_id": "008b"})
    assert r.status_code == 409


# ── 登錄失敗 ──────────────────────────────────────────────

def _break(monkeypatch, method, error):
    from app.auth.runtime import get_auth_runtime

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(type(get_auth_runtime().resources), method, fail)


def _registered(char_id):
    from app.auth.models import ResourceType
    from app.auth.runtime import get_auth_runtime

    return get_auth_runtime().resources.get(ResourceType.AVATAR_CHARACTER, char_id)


def _register(char_id, **overrides):
    from app.auth.models import ResourceType, ResourceVisibility
    from app.auth.runtime import get_auth_runtime

    get_auth_runtime().resources.register(**{
        "resource_type": ResourceType.AVATAR_CHARACTER, "resource_id": char_id,
        "owner_user_id": None, "visibility": ResourceVisibility.SYSTEM_PUBLIC, **overrides,
    })


def test_upload_that_cannot_be_registered_is_not_a_success(client, tmp_path):
    with pytest.MonkeyPatch.context() as broken:
        _break(broken, "register", RuntimeError("database is locked"))
        failed = _upload(client)
    assert failed.status_code == 500
    assert "再上傳一次" in failed.json()["detail"]
    assert not (tmp_path / "008").exists()
    assert _upload(client).status_code == 200


def test_upload_reuses_its_own_leftover_registration(client):
    _register("008", metadata={"label": "舊名"})
    assert _upload(client, label="新名").status_code == 200
    assert json.loads(_registered("008").metadata_json) == {"label": "新名"}


def test_upload_refuses_a_leftover_registration_with_other_access(client, tmp_path):
    from app.auth.models import ResourceVisibility
    from app.auth.runtime import get_auth_runtime

    admin = get_auth_runtime().users.get_by_username("admin")
    _register("008", visibility=ResourceVisibility.PRIVATE, owner_user_id=admin.id)
    assert _upload(client).status_code == 409
    assert not (tmp_path / "008").exists()


def test_delete_that_cannot_be_unregistered_can_be_retried(client, tmp_path):
    _upload(client)
    with pytest.MonkeyPatch.context() as broken:
        _break(broken, "unregister", RuntimeError("database is locked"))
        assert client.delete("/api/v1/avatar/008").status_code == 500
    assert (tmp_path / "008").is_dir() and _registered("008") is not None
    assert client.delete("/api/v1/avatar/008").status_code == 200
    assert not (tmp_path / "008").exists() and _registered("008") is None


def test_delete_that_cannot_move_the_files_changes_nothing(client, tmp_path):
    _upload(client)
    with pytest.MonkeyPatch.context() as broken:
        def fail(*_args):
            raise OSError("disk error")

        broken.setattr("app.avatar.store.os.rename", fail)
        assert client.delete("/api/v1/avatar/008").status_code == 500
    assert (tmp_path / "008").is_dir() and _registered("008") is not None
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".deleted")] == []


def test_files_that_cannot_be_erased_do_not_bring_the_character_back(client, tmp_path):
    _upload(client)
    with pytest.MonkeyPatch.context() as broken:
        def fail(*_args, **_kwargs):
            raise OSError("disk error")

        broken.setattr("app.avatar.store.shutil.rmtree", fail)
        assert client.delete("/api/v1/avatar/008").status_code == 200
    assert _registered("008") is None
    assert client.get("/api/v1/avatar").json() == {"characters": []}
    assert _upload(client).status_code == 200


@pytest.mark.parametrize("conflict", [False, True])
def test_rename_of_an_unregistered_character_is_undone_on_failure(client, tmp_path, conflict):
    from app.auth.models import ResourceType
    from app.auth.repository_errors import ResourceConflictError
    from app.auth.runtime import get_auth_runtime

    _upload(client)
    get_auth_runtime().resources.unregister(ResourceType.AVATAR_CHARACTER, "008")
    error = ResourceConflictError("taken") if conflict else RuntimeError("database is locked")
    with pytest.MonkeyPatch.context() as broken:
        _break(broken, "register", error)
        failed = client.post("/api/v1/avatar/008/rename", json={"new_char_id": "009"})
    assert failed.status_code == (409 if conflict else 500)
    assert (tmp_path / "008").is_dir() and not (tmp_path / "009").exists()
    assert client.post("/api/v1/avatar/008/rename", json={"new_char_id": "009"}).status_code == 200
    assert _registered("009") is not None
