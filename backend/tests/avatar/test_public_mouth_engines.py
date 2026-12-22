"""The SDK sees exactly the same characters as the public catalog."""

from app.auth.models import ResourceType, ResourceVisibility
from app.routes import public_characters, static_assets

from tests.auth.test_embed_key_principal import (
    ALLOWED_ORIGIN,
    OTHER_ORIGIN,
    _headers,
    embed_env,  # noqa: F401
)
from tests.avatar.test_mouth_engine import sidecar

PATH = "/api/v1/public/avatar/mouth-engines"


def test_sdk_catalog_and_assets(embed_env, tmp_path, monkeypatch):
    module, client, key, runtime = embed_env
    monkeypatch.setattr(static_assets, "get_tts_config", module.get_tts_config)
    store = public_characters.get_store()
    for char_id in ("aria", "secret", "ours", "theirs", "incomplete"):
        store.create_character(
            char_id=char_id, label=char_id, video_bytes=b"webm",
            data_bytes=b"legacy", render_data_bytes=sidecar(),
        )
        store.set_mouth_engine(char_id, "experimental")
    for char_id, project in (
        ("ours", "default"), ("theirs", "other"), ("incomplete", "default"),
    ):
        runtime.resources.register(
            resource_type=ResourceType.AVATAR_CHARACTER,
            resource_id=char_id,
            owner_user_id=None,
            visibility=ResourceVisibility.PROJECT,
            owner_project_id=project,
        )
    root = tmp_path / "characters"
    (root / "incomplete" / "01.webm").unlink()
    (root / "aria" / "render_data.json.gz").unlink()
    runtime.embed_keys.update(
        key.key_id, allowed_character_ids=["ours", "theirs", "incomplete"],
    )
    headers = _headers(key.key_id)
    for auth, expected in (({}, {"aria", "secret"}), (headers, {"aria", "ours"})):
        catalog = client.get("/api/v1/characters", headers=auth).json()
        assert set(catalog) == {"characters"}
        assert all(set(c) == {"char_id", "label"} for c in catalog["characters"])
        assert {c["char_id"] for c in catalog["characters"]} == expected
        response = client.get(PATH, headers=auth)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        if not auth:
            assert response.headers["access-control-allow-origin"] == "*"
        assert response.json() == {
            "engines": {cid: store.mouth_info(cid) for cid in expected}
        }
    assert response.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
    assert response.json()["engines"]["aria"]["mouth_engine"] == "original"
    assert response.json()["engines"]["ours"]["mouth_engine"] == "experimental"
    asset = "/static/characters/ours/render_data.json.gz"
    assert client.get(asset).status_code == 404
    payload = (root / "ours" / "render_data.json.gz").read_bytes()
    assert client.get(asset, headers=headers).content == payload


def test_sdk_origin_and_preflight(embed_env):
    _, client, key, _ = embed_env
    response = client.options(PATH, headers={
        "Origin": ALLOWED_ORIGIN,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "X-Embed-Key",
    })
    assert response.status_code == 204
    assert response.headers["access-control-allow-origin"] == ALLOWED_ORIGIN
    assert client.get(PATH, headers=_headers(key.key_id, OTHER_ORIGIN)).status_code == 403
    assert client.get(PATH, headers=_headers("ovk_unknown")).status_code == 401


def test_looking_up_engines_does_not_use_up_the_chat_quota(embed_env):
    _, client, key, runtime = embed_env
    runtime.embed_keys.update(key.key_id, daily_request_quota=1, rate_limit_per_minute=1)
    for _ in range(3):
        assert client.get(PATH, headers=_headers(key.key_id)).status_code == 200
    assert client.get("/api/v1/characters", headers=_headers(key.key_id)).status_code == 200
    assert client.get("/api/v1/characters", headers=_headers(key.key_id)).status_code == 429


def test_engine_lookup_has_its_own_limit(embed_env, monkeypatch):
    from app.auth import embed

    _, client, key, _ = embed_env
    monkeypatch.setitem(embed._UNMETERED_ROUTE_LIMITS, ("GET", PATH), 1)
    assert client.get(PATH, headers=_headers(key.key_id)).status_code == 200
    limited = client.get(PATH, headers=_headers(key.key_id))
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1
