from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import internal_routes
from app.gateway import forward


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(internal_routes.router)
    return TestClient(app, raise_server_exceptions=False)


def _payload() -> dict[str, object]:
    return {
        "trace_id": "trace-timeout",
        "session_id": "session-timeout",
        "enriched_context": [{"type": "camera_snapshot", "content": "有人靠近櫃台"}],
        "media_refs": [],
    }


def test_internal_enrich_returns_504_when_brain_times_out():
    mock_client = SimpleNamespace(
        post=AsyncMock(side_effect=httpx.ReadTimeout("brain enrich timeout"))
    )

    with (
        patch.object(
            internal_routes,
            "get_tts_config",
            return_value=SimpleNamespace(
                brain_url="http://brain:8100",
                resolved_brain_chat_url="http://brain:8100",
                gateway_internal_token="test-token",
            ),
        ),
        patch.object(internal_routes._http, "get", return_value=mock_client),
        _client() as client,
    ):
        response = client.post(
            "/api/v1/internal/enrich",
            json=_payload(),
            headers={internal_routes.INTERNAL_TOKEN_HEADER: "test-token"},
        )

    assert response.status_code == 504
    assert response.json() == {"detail": "brain enrich timeout"}
    assert mock_client.post.await_args.kwargs["headers"] == {
        internal_routes.INTERNAL_TOKEN_HEADER: "test-token"
    }


def test_internal_enrich_fails_closed_when_token_is_not_configured():
    with (
        patch.object(
            internal_routes,
            "get_tts_config",
            return_value=SimpleNamespace(
                brain_url="http://brain:8100",
                resolved_brain_chat_url="http://brain:8100",
                gateway_internal_token="",
            ),
        ),
        _client() as client,
    ):
        response = client.post("/api/v1/internal/enrich", json=_payload())

    assert response.status_code == 503
    assert response.json() == {"detail": "internal token is not configured"}


def test_internal_enrich_brain_timeout_is_shorter_than_gateway_forward_timeout():
    assert internal_routes._http._timeout.read < forward._http._timeout.read


@pytest.mark.parametrize(("clef_url", "expected"), [
    (" http://clef.test:8890/v1/decision ", ["openai", "clef-primary"]),
    ("", ["openai"]),
])
def test_internal_model_provider_route_requires_token_and_returns_enabled_hops(
    tmp_path, monkeypatch, clef_url, expected,
):
    monkeypatch.setenv("CLEF_URL", clef_url)
    from app.auth.model_provider_repository import CategoryUpdate
    from app.auth.runtime import build_auth_runtime
    from app.config import TTSRouterConfig

    runtime = build_auth_runtime(TTSRouterConfig(
        _env_file=None,
        env="dev",
        session_jwt_secret="test-only-session-secret-for-tests-32",
        model_provider_encryption_secret="provider-encryption-secret-for-test-32-bytes",
        auth_database_path=str(tmp_path / "accounts.db"),
    ))
    actor = runtime.users.create_root(username="ai360", password_hash="hash")
    runtime.model_providers.update(
        {"decision": CategoryUpdate(
            ("openai", "jev", "clef-backup", "clef-primary", "gemini"),
            ("openai", "clef-primary"),
        )},
        credentials={"openai": "openai-secret"},
        actor_id=actor.id,
    )
    from app.auth import runtime as auth_runtime
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(internal_routes.router)
    app.dependency_overrides[auth_runtime.get_auth_runtime] = lambda: runtime

    with (
        patch.object(
            internal_routes,
            "get_tts_config",
            return_value=SimpleNamespace(gateway_internal_token="test-token"),
        ),
        patch.object(auth_runtime, "get_auth_runtime", return_value=runtime),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        rejected = client.get("/api/v1/internal/model-providers")
        response = client.get(
            "/api/v1/internal/model-providers",
            headers={internal_routes.INTERNAL_TOKEN_HEADER: "test-token"},
        )

    assert rejected.status_code == 403
    assert response.status_code == 200
    decision = response.json()["decision"]
    # 沒設 CLEF_URL 就不送這一站：送空網址過去，Brain 會拒絕整份設定。
    assert decision["order"] == expected
    assert [hop["id"] for hop in decision["providers"]] == expected
    if clef_url:
        assert decision["providers"][1]["endpoint"] == "http://clef.test:8890/v1/decision"
    assert decision["providers"][0]["api_key"] == "openai-secret"
    # 只存了決策：主對話仍照 .env，但後台存的 OpenAI key 要一起生效。
    assert response.json()["chat_llm"] == {
        "configured": False, "credential_overrides": {"openai": "openai-secret"},
    }


def test_model_provider_runtime_route_bypasses_user_auth_but_keeps_internal_auth():
    from app.auth.middleware import is_auth_bypass_path

    assert is_auth_bypass_path("/api/v1/internal/model-providers") is True
