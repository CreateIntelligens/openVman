"""Offline/cooling ASR and TTS engines are flagged in settings and provider APIs."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.middleware import FailClosedAuthMiddleware
from app.auth.models import AccountRole, ResourceType
from app.auth.runtime import build_auth_runtime, get_auth_runtime
from app.auth.settings_routes import settings_router
from app.config import TTSRouterConfig, get_tts_config
from app.providers import voice_catalog
from app.routes import admin
from app.upstream_guard import ASR_BREAKER, TTS_BREAKER


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ASR_PROVIDER", "breeze")
    get_tts_config.cache_clear()
    runtime = build_auth_runtime(TTSRouterConfig(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        env="dev",
        session_jwt_secret="offline-engines-test-secret-32chars",
        auth_database_path=str(tmp_path / "accounts.db"),
    ))
    root = runtime.users.create_root(username="ai360", password_hash="unused")
    for resource_type, resource_id, metadata in [
        (ResourceType.PROJECT, "proj-1", {}),
        (ResourceType.AVATAR_CHARACTER, "avatar-1", {}),
        (ResourceType.ASR_ENGINE, "breeze", {}),
        (ResourceType.ASR_ENGINE, "r2t2", {}),
        (ResourceType.ASR_ENGINE, "r2t2-live", {}),
        (ResourceType.ASR_ENGINE, "openai", {}),
        (ResourceType.ASR_ENGINE, "browser", {}),
        (ResourceType.CUSTOM_VOICE, "vox-a", {"provider": "voxcpm"}),
        (ResourceType.CUSTOM_VOICE, "cosy-a", {"provider": "cosyvoice"}),
        (ResourceType.CUSTOM_VOICE, "edge-a", {"provider": "edge-tts"}),
    ]:
        runtime.resources.upsert_system_resource(
            resource_type=resource_type,
            resource_id=resource_id,
            metadata=metadata,
        )

    user = runtime.users.create(
        username="member",
        password_hash="unused",
        role=AccountRole.USER,
        created_by=root.id,
        grants=[
            (ResourceType.PROJECT, "proj-1"),
            (ResourceType.AVATAR_CHARACTER, "avatar-1"),
            (ResourceType.ASR_ENGINE, "breeze"),
            (ResourceType.ASR_ENGINE, "r2t2"),
            (ResourceType.ASR_ENGINE, "r2t2-live"),
            (ResourceType.ASR_ENGINE, "openai"),
            (ResourceType.ASR_ENGINE, "browser"),
            (ResourceType.CUSTOM_VOICE, "cosy-a"),
            (ResourceType.CUSTOM_VOICE, "edge-a"),
        ],
        defaults=("proj-1", "avatar-1", "cosyvoice", "cosy-a"),
    )
    embed_key = runtime.embed_keys.create(
        label="Embed",
        project_id="proj-1",
        allowed_origins=["https://example.test"],
        default_tts_provider="voxcpm",
        default_tts_voice="vox-a",
    )

    app = FastAPI()
    app.include_router(settings_router)
    app.include_router(admin.router)
    app.add_middleware(FailClosedAuthMiddleware, runtime=runtime)
    app.dependency_overrides[get_auth_runtime] = lambda: runtime

    with TestClient(app, raise_server_exceptions=False) as client:
        yield SimpleNamespace(
            client=client,
            runtime=runtime,
            root=root,
            user=user,
            embed_key=embed_key,
        )


def _auth_headers(env, user):
    return {"Authorization": f"Bearer {env.runtime.tokens.issue(user)}"}


def test_my_asr_provider_reports_probe_down_and_recovery(env):
    headers = _auth_headers(env, env.user)

    ASR_BREAKER.mark_down("r2t2", 30)
    get_res = env.client.get("/api/v1/settings/my-asr-provider", headers=headers)
    assert get_res.status_code == 200
    body = get_res.json()
    assert "r2t2" in body["allowed"]
    assert "r2t2-live" in body["allowed"]
    assert set(body["offline"]) == {"r2t2", "r2t2-live"}

    # PUT 也要回報同樣的 offline 清單，且不阻擋儲存偏好。
    put_res = env.client.put(
        "/api/v1/settings/my-asr-provider",
        headers=headers,
        json={"value": "breeze"},
    )
    assert put_res.status_code == 200
    assert set(put_res.json()["offline"]) == {"r2t2", "r2t2-live"}

    ASR_BREAKER.mark_up("r2t2")
    recovered = env.client.get("/api/v1/settings/my-asr-provider", headers=headers).json()
    assert recovered["offline"] == []


def test_cooling_breaker_marks_asr_and_tts_offline(env):
    headers = _auth_headers(env, env.user)

    ASR_BREAKER.trip("breeze", 30)
    asr_body = env.client.get("/api/v1/settings/my-asr-provider", headers=headers).json()
    assert asr_body["offline"] == ["breeze"]
    assert "openai" not in asr_body["offline"]
    assert "browser" not in asr_body["offline"]

    TTS_BREAKER.trip("cosyvoice", 30)
    tts_rows = {
        row["id"]: row
        for row in env.client.get("/api/v1/tts/providers", headers=headers).json()
    }
    assert tts_rows["cosyvoice"]["available"] is False
    assert tts_rows["edge-tts"]["available"] is True


def test_tts_providers_mark_available_across_root_scoped_and_embed(env, monkeypatch):
    monkeypatch.setattr(
        voice_catalog,
        "fetch_voxcpm_voices",
        AsyncMock(return_value=[("vox-a", "Vox A")]),
    )
    monkeypatch.setattr(
        voice_catalog,
        "fetch_cosyvoice_voices",
        AsyncMock(return_value=[("cosy-a", "Cosy A")]),
    )
    monkeypatch.setattr(voice_catalog, "gemini_tts_route_usable", lambda _cfg: True)
    monkeypatch.setattr(
        admin,
        "get_tts_config",
        lambda: TTSRouterConfig(
            _env_file=None,  # pyright: ignore[reportCallIssue]
            tts_voxcpm_url="http://voxcpm.test",
            tts_cosyvoice_url="http://cosyvoice.test",
            tts_gcp_enabled=True,
            tts_aws_enabled=True,
            edge_tts_enabled=True,
        ),
    )

    TTS_BREAKER.mark_down("voxcpm", 30)

    # 1. ROOT：完整型錄，被探測離線的是 False，雲端與 auto 為 True。
    root_rows = {
        row["id"]: row
        for row in env.client.get(
            "/api/v1/tts/providers", headers=_auth_headers(env, env.root),
        ).json()
    }
    assert root_rows["auto"]["available"] is True
    assert root_rows["voxcpm"]["available"] is False
    assert root_rows["cosyvoice"]["available"] is True
    assert root_rows["gcp"]["available"] is True
    assert root_rows["aws"]["available"] is True
    assert root_rows["gemini-tts"]["available"] is True
    assert root_rows["edge-tts"]["available"] is True

    # 2. 一般使用者（scoped_tts_providers）：帶 available 且反映斷路器狀態。
    TTS_BREAKER.mark_down("cosyvoice", 30)
    scoped_rows = {
        row["id"]: row
        for row in env.client.get(
            "/api/v1/tts/providers", headers=_auth_headers(env, env.user),
        ).json()
    }
    assert scoped_rows["cosyvoice"]["available"] is False
    assert scoped_rows["edge-tts"]["available"] is True

    # 3. 嵌入金鑰（embed_tts_providers）：綁定 voxcpm，目前離線應回 available=False。
    embed_rows = env.client.get(
        "/api/v1/tts/providers",
        headers={
            "X-Embed-Key": env.embed_key.key_id,
            "Origin": "https://example.test",
        },
    ).json()
    assert len(embed_rows) == 1
    assert embed_rows[0]["id"] == "voxcpm"
    assert embed_rows[0]["available"] is False
