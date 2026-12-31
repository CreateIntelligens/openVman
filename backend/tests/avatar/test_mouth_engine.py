"""The v2 mouth engine is an opt-in extra; the original stays the default."""

import gzip
import inspect
import io
import json
import math

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.avatar.render_sidecar import RENDER_FILENAME, RenderDataError, normalize_render_data
from app.avatar.store import AvatarStore, RenderDataMissing
from app.routes import avatar as avatar_routes


def _ring(rx, ry):
    points = []
    for i in range(20):
        angle = i * math.pi / 10
        points += [90 - math.cos(angle) * rx, 85 - math.sin(angle) * ry]
    return points


def sidecar(count=2, **overrides):
    payload = {
        "schema": "openvman.render.v2",
        "frameRate": 25,
        "frameSize": [720, 1280],
        "geometrySource": "mediapipe-video",
        "frames": [
            {"region": [200, 300, 500, 600], "outer": _ring(36, 12), "inner": _ring(31, 1)}
            for _ in range(count)
        ],
    }
    payload.update(overrides)
    return gzip.compress(json.dumps(payload).encode())


@pytest.fixture
def store(tmp_path):
    return AvatarStore(base_dir=tmp_path)


def _make(store, char_id="008", render_data=None):
    return store.create_character(
        char_id=char_id, label="角色", video_bytes=b"video", data_bytes=b"\x1f\x8bdata",
        render_data_bytes=render_data,
    )


def test_a_character_without_sidecar_reports_the_original_engine(store):
    _make(store)
    info = store.mouth_info("008")
    assert info["has_render_data"] is False
    assert info["mouth_engine"] == "original"


def test_a_valid_sidecar_is_kept_but_the_engine_stays_original(store, tmp_path):
    _make(store, render_data=sidecar())
    assert store.mouth_info("008") == {
        "has_render_data": True, "has_gnm_data": False, "mouth_engine": "original",
    }
    assert (tmp_path / "008" / RENDER_FILENAME).is_file()


def test_an_invalid_sidecar_is_dropped_without_failing_the_character(store, tmp_path):
    summary = _make(store, render_data=sidecar(schema="openvman.render.v1"))
    assert summary["has_video"] and summary["has_data"]
    assert store.mouth_info("008")["has_render_data"] is False
    assert not (tmp_path / "008" / RENDER_FILENAME).exists()


def test_a_region_that_is_not_square_is_refused():
    frame = {"region": [200, 300, 500, 601], "outer": _ring(36, 12), "inner": _ring(31, 1)}
    with pytest.raises(RenderDataError):
        normalize_render_data(sidecar(frames=[frame]), limit=1_000_000)


def test_original_files_are_stored_byte_for_byte_with_a_sidecar(store, tmp_path):
    _make(store, render_data=sidecar())
    assert (tmp_path / "008" / "01.webm").read_bytes() == b"video"
    assert (tmp_path / "008" / "combined_data.json.gz").read_bytes() == b"\x1f\x8bdata"


def test_switching_to_v2_needs_a_sidecar(store):
    _make(store)
    with pytest.raises(RenderDataMissing):
        store.set_mouth_engine("008", "v2")
    assert store.mouth_info("008")["mouth_engine"] == "original"


def test_switching_validates_a_sidecar_written_straight_into_the_folder(store, tmp_path):
    _make(store)
    (tmp_path / "008" / RENDER_FILENAME).write_bytes(b"\x1f\x8bnot-gzip")
    with pytest.raises(RenderDataMissing):
        store.set_mouth_engine("008", "v2")
    (tmp_path / "008" / RENDER_FILENAME).write_bytes(sidecar())
    assert store.set_mouth_engine("008", "v2")["mouth_engine"] == "v2"
    assert store.set_mouth_engine("008", "original")["mouth_engine"] == "original"


def test_a_removed_sidecar_falls_back_to_the_original_engine(store, tmp_path):
    _make(store, render_data=sidecar())
    store.set_mouth_engine("008", "v2")
    (tmp_path / "008" / RENDER_FILENAME).unlink()
    assert store.mouth_info("008")["mouth_engine"] == "original"


def _stored_engine(folder):
    return json.loads((folder / "meta.json").read_text(encoding="utf-8")).get("mouth_engine")


def test_the_old_name_of_v2_is_read_and_accepted_but_never_written(store, tmp_path):
    _make(store, render_data=sidecar())
    folder = tmp_path / "008"
    assert store.set_mouth_engine("008", "experimental")["mouth_engine"] == "v2"
    assert _stored_engine(folder) == "v2"

    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8")) | {"mouth_engine": "experimental"}
    before = json.dumps(meta)
    (folder / "meta.json").write_text(before, encoding="utf-8")
    assert store.mouth_info("008")["mouth_engine"] == "v2"
    assert store.list_mouth_info()["008"]["mouth_engine"] == "v2"
    assert (folder / "meta.json").read_text(encoding="utf-8") == before, "reading must not rewrite the file"


@pytest.mark.parametrize("stored", ["gnm", "later", "", None, ["v2"], {"v2": 1}])
def test_an_engine_without_its_data_or_unknown_shows_the_original(store, tmp_path, stored):
    _make(store, render_data=sidecar())
    meta_path = tmp_path / "008" / "meta.json"
    meta_path.write_text(json.dumps({"label": "角色", "mouth_engine": stored}), encoding="utf-8")
    assert store.mouth_info("008")["mouth_engine"] == "original"


def test_unknown_engine_is_rejected(store):
    _make(store, render_data=sidecar())
    with pytest.raises(ValueError):
        store.set_mouth_engine("008", "v3")


@pytest.mark.parametrize("bad", [
    {"frameRate": 30},
    {"geometrySource": "template"},
    {"frames": []},
    {"frameSize": [0, 1280]},
])
def test_sidecar_contract_is_enforced(bad):
    with pytest.raises(RenderDataError):
        normalize_render_data(sidecar(**bad), limit=10_000_000)


def test_sidecar_with_a_collapsed_mouth_is_rejected():
    payload = json.loads(gzip.decompress(sidecar()))
    payload["frames"][0]["outer"] = [90.0] * 40
    with pytest.raises(RenderDataError):
        normalize_render_data(gzip.compress(json.dumps(payload).encode()), limit=10_000_000)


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
    admin = runtime.users.get_by_username("admin") or runtime.users.create(
        username="admin", password_hash=hash_password("admin-password"), role=AccountRole.ADMIN,
    )
    current = CurrentAccount(user=admin, transport=AuthTransport.BEARER)
    app = FastAPI()
    app.dependency_overrides[get_current_account] = lambda: current
    app.dependency_overrides[require_admin] = lambda: current
    app.include_router(avatar_routes.router)
    test_client = TestClient(app)
    test_client.post(
        "/api/v1/avatar",
        data={"char_id": "008", "label": "角色八"},
        files={
            "video": ("01.webm", io.BytesIO(b"\x1a\x45\xdf\xa3v"), "video/webm"),
            "data": ("combined_data.json.gz", io.BytesIO(b"\x1f\x8bd"), "application/gzip"),
        },
    ).raise_for_status()
    return test_client


def test_route_lists_the_engine_and_refuses_v2_without_sidecar(client, tmp_path):
    assert client.get("/api/v1/avatar/mouth-engines").json()["engines"]["008"] == {
        "has_render_data": False, "has_gnm_data": False, "mouth_engine": "original",
        "choices": ["original"],
    }
    r = client.put("/api/v1/avatar/008/mouth-engine", json={"engine": "v2"})
    assert r.status_code == 409

    (tmp_path / "008" / RENDER_FILENAME).write_bytes(sidecar())
    r = client.put("/api/v1/avatar/008/mouth-engine", json={"engine": "v2"})
    assert r.status_code == 200
    assert r.json()["mouth_engine"] == "v2"
    assert client.get("/api/v1/avatar/mouth-engines").json()["engines"]["008"]["mouth_engine"] == "v2"


def test_route_still_takes_the_old_name_and_answers_with_the_new_one(client, tmp_path):
    (tmp_path / "008" / RENDER_FILENAME).write_bytes(sidecar())
    r = client.put("/api/v1/avatar/008/mouth-engine", json={"engine": "experimental"})
    assert (r.status_code, r.json()["mouth_engine"]) == (200, "v2")


def test_route_rejects_unknown_engine_and_missing_character(client):
    assert client.put("/api/v1/avatar/008/mouth-engine", json={"engine": "v3"}).status_code == 400
    assert client.put("/api/v1/avatar/nobody/mouth-engine", json={"engine": "original"}).status_code == 404


# 現有端點的回應一個欄位都不能多：舊的呼叫方（含客戶端 SDK）照原格式解析。
SUMMARY_KEYS = {"char_id", "label", "has_video", "has_data", "size_bytes", "updated_at"}


def test_existing_responses_keep_their_original_fields(client, tmp_path):
    (tmp_path / "008" / RENDER_FILENAME).write_bytes(sidecar())
    listed = client.get("/api/v1/avatar").json()["characters"][0]
    assert SUMMARY_KEYS <= set(listed)
    assert not {"mouth_engine", "has_render_data", "has_gnm_data"} & set(listed)
    renamed = client.patch("/api/v1/avatar/008", json={"label": "新名"}).json()["character"]
    assert set(renamed) == SUMMARY_KEYS
    created = client.post(
        "/api/v1/avatar",
        data={"char_id": "009", "label": "x"},
        files={
            "video": ("01.webm", io.BytesIO(b"\x1a\x45\xdf\xa3v"), "video/webm"),
            "data": ("combined_data.json.gz", io.BytesIO(b"\x1f\x8bd"), "application/gzip"),
        },
    ).json()["character"]
    assert set(created) == SUMMARY_KEYS


def test_switching_runs_off_the_event_loop():
    # Checking a long character's data takes seconds; chats on the same worker must not wait for it.
    assert not inspect.iscoroutinefunction(avatar_routes.update_character_mouth_engine)


def test_optional_mouth_weight_survives_normalization():
    payload = json.loads(gzip.decompress(sidecar()))
    frame = payload["frames"][0]
    frame["mouthWeight"] = 0.4
    normalized = normalize_render_data(sidecar(**payload), limit=1_000_000)
    frames = json.loads(gzip.decompress(normalized))["frames"]
    assert frames[0]["mouthWeight"] == 0.4
    assert "mouthWeight" not in frames[1]
    for invalid in (True, None, -0.1, 1.1, "0"):
        frame["mouthWeight"] = invalid
        with pytest.raises(RenderDataError):
            normalize_render_data(sidecar(**payload), limit=1_000_000)


def test_motion_evidence_survives_upload():
    frames = json.loads(gzip.decompress(sidecar()))["frames"]
    frames[1]["motionFromPrevious"] = True
    normalized = normalize_render_data(sidecar(frames=frames), limit=1_000_000)
    assert json.loads(gzip.decompress(normalized))["frames"] == frames
