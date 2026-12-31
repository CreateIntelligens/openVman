"""Integration tests for the assembled Backend and its HTTP route modules."""

from __future__ import annotations

import asyncio
import importlib
import json
import shutil
import struct
import subprocess
import sys
import types
import warnings
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))


def _silent_wav(seconds: float = 0.05) -> bytes:
    import io
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x00" * int(16000 * seconds))
    return buffer.getvalue()


def _make_test_config(*, max_upload_bytes: int = 1024, **overrides):
    base = {
        "document_max_upload_bytes": max_upload_bytes,
        "gateway_internal_token": "test-internal-token",
        "brain_url": "http://brain:8100",
        "resolved_brain_chat_url": "http://brain:8100",
        "tts_indextts_url": "http://index-tts-vllm:8011",
        "tts_indextts_default_character": "hayley",
        "tts_gcp_enabled": False,
        "tts_aws_enabled": False,
        "tts_gemini_url": "",
        "tts_cosyvoice_url": "",
        "tts_cosyvoice_api_key": "",
        "tts_cosyvoice_default_voice": "",
        "edge_tts_enabled": True,
        "edge_tts_voice": "zh-TW-HsiaoChenNeural",
        "is_dev": False,
        "backend_port": 8000,
        "tts_cache_enabled": False,
        "tts_cache_ttl_seconds": 86400,
        "session_jwt_secret": "x" * 32,
        "asr_provider": "breeze",
        "document_zip_max_uncompressed_bytes": 500 * 1024 * 1024,
        "document_zip_max_entries": 10_000,
        "asr_max_upload_bytes": 25 * 1024 * 1024,
        "asr_max_duration_seconds": 300,
    }
    base.update(overrides)
    return types.SimpleNamespace(**base)


def _load_main(monkeypatch, *, max_upload_bytes: int = 1024, **cfg_overrides):
    fake_anydoc_mod = types.ModuleType("anydoc")
    fake_anydoc_mod.convert_paths = []

    def _to_markdown(path: str) -> str:
        fake_anydoc_mod.convert_paths.append(path)
        return "converted markdown"

    fake_anydoc_mod.to_markdown = _to_markdown
    monkeypatch.setitem(sys.modules, "anydoc", fake_anydoc_mod)

    # Re-import app.main from scratch so the fake anydoc / config patches take.
    # Use monkeypatch.delitem so the original module objects (or their absence) are
    # restored on teardown — otherwise the freshly re-imported modules leak into
    # later tests and break patch("app.routes.admin...") targeting.
    for name in (
        "app.gateway.websocket", "app.routes.admin", "app.routes.tts",
        "app.routes.asr", "app.routes.documents", "app.openapi",
        "app.lifecycle", "app.main",
    ):
        parent, _, attribute = name.rpartition(".")
        if parent in sys.modules:
            monkeypatch.delattr(sys.modules[parent], attribute, raising=False)
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("app.main")
    _cfg = lambda: _make_test_config(max_upload_bytes=max_upload_bytes, **cfg_overrides)
    for target in (
        module, module.tts_routes, module.asr_routes, module.document_routes,
    ):
        monkeypatch.setattr(target, "get_tts_config", _cfg)

    return module, fake_anydoc_mod


def _authenticated_client(module, *, admin: bool = True) -> tuple[TestClient, str]:
    from app.auth.models import AccountRole, ResourceType, ResourceVisibility
    from app.auth.passwords import hash_password
    from app.auth.runtime import get_auth_runtime

    runtime = get_auth_runtime()
    username = "test-admin" if admin else "test-user"
    user = runtime.users.get_by_username(username)
    if not user:
        user = runtime.users.create(
            username=username,
            password_hash=hash_password("admin-password"),
            role=AccountRole.ADMIN if admin else AccountRole.USER,
        )
    try:
        runtime.resources.register(
            resource_type=ResourceType.CUSTOM_VOICE,
            resource_id="hayley",
            owner_user_id=None,
            visibility=ResourceVisibility.SYSTEM_PUBLIC,
            metadata={"provider": "indextts"},
        )
    except Exception:
        pass
    try:
        runtime.resources.register(
            resource_type=ResourceType.PROJECT,
            resource_id="default",
            owner_user_id=user.id,
            visibility=ResourceVisibility.PRIVATE,
        )
    except Exception:
        pass
    token = runtime.tokens.issue(user)
    client = TestClient(module.app, raise_server_exceptions=False)
    client.cookies.set("openvman_session", token)
    client.headers["Authorization"] = f"Bearer {token}"
    client.headers["Origin"] = "http://testserver"
    return client, token


def _get_tts_provider_payload(module) -> list[dict]:
    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.models import AccountRole
    from app.auth.passwords import hash_password
    from app.auth.runtime import get_auth_runtime

    runtime = get_auth_runtime()
    admin = runtime.users.get_by_username("test-admin")
    if not admin:
        admin = runtime.users.create(
            username="test-admin",
            password_hash=hash_password("admin-password"),
            role=AccountRole.ADMIN,
        )
    current = CurrentAccount(user=admin, transport=AuthTransport.BEARER)
    response = asyncio.run(module.admin_routes.get_tts_providers(current=current, runtime=runtime))
    assert response.status_code == 200
    return json.loads(response.body)


def test_app_import_avoids_on_event_deprecation(monkeypatch):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _load_main(monkeypatch, max_upload_bytes=1024)

    deprecations = [
        str(item.message)
        for item in caught
        if issubclass(item.category, DeprecationWarning) and "on_event is deprecated" in str(item.message)
    ]

    assert deprecations == []


def test_run_server_uses_configured_dev_mode(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    fake_cfg = types.SimpleNamespace(backend_port=9999, is_dev=True)
    captured: dict[str, object] = {}

    def _fake_run(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs

    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=_fake_run))
    monkeypatch.setattr(module, "get_tts_config", lambda: fake_cfg)

    module.run_server()

    assert captured["args"] == ("app.main:app",)
    assert captured["kwargs"] == {
        "host": "0.0.0.0",
        "port": 9999,
        "reload": True,
        "log_config": module._UVICORN_LOG_CONFIG,
    }


def test_convert_rejects_oversized_upload(monkeypatch):
    module, fake_anydoc = _load_main(monkeypatch, max_upload_bytes=4)
    client, _ = _authenticated_client(module)

    response = client.post(
        "/api/v1/documents/convert",
        files={"file": ("note.txt", b"abcdef", "text/plain")},
    )

    assert response.status_code == 413
    assert response.json()["error_code"] == "UPLOAD_FAILED"
    assert fake_anydoc.convert_paths == []


def test_convert_returns_upload_failed_code_when_conversion_crashes(monkeypatch):
    module, fake_anydoc = _load_main(monkeypatch, max_upload_bytes=1024)
    client, _ = _authenticated_client(module)

    def _raise_conversion_error(_path: str) -> str:
        raise RuntimeError("boom")

    fake_anydoc.to_markdown = _raise_conversion_error

    response = client.post(
        "/api/v1/documents/convert",
        files={"file": ("data.csv", b"name\nhello\n", "text/csv")},
    )

    assert response.status_code == 500
    assert response.json()["error"] == "conversion_failed"
    assert "boom" not in response.text
    assert response.json()["error_code"] == "UPLOAD_FAILED"
    assert response.json()["message"] == "檔案上傳失敗"


def test_convert_uses_anydoc_for_each_upload(monkeypatch):
    module, fake_anydoc = _load_main(monkeypatch, max_upload_bytes=1024)
    client, _ = _authenticated_client(module)

    first = client.post(
        "/api/v1/documents/convert",
        files={"file": ("first.csv", b"name\nhello\n", "text/csv")},
    )
    second = client.post(
        "/api/v1/documents/convert",
        files={"file": ("second.csv", b"name\nworld\n", "text/csv")},
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["markdown"] == "converted markdown"
    assert second.json()["markdown"] == "converted markdown"
    assert len(fake_anydoc.convert_paths) == 2


def test_convert_preserves_plaintext_without_anydoc(monkeypatch):
    module, fake_anydoc = _load_main(monkeypatch, max_upload_bytes=1024)
    client, _ = _authenticated_client(module)

    response = client.post(
        "/api/v1/documents/convert",
        files={"file": ("note.txt", b"plain text", "text/plain")},
    )

    assert response.status_code == 200
    assert response.json()["markdown"] == "plain text"
    assert fake_anydoc.convert_paths == []


def test_convert_rejects_unlisted_extension_before_anydoc(monkeypatch):
    module, fake_anydoc = _load_main(monkeypatch, max_upload_bytes=1024)
    client, _ = _authenticated_client(module)

    response = client.post(
        "/api/v1/documents/convert",
        files={"file": ("tool.exe", b"MZ", "application/octet-stream")},
    )

    assert response.status_code == 415
    assert response.json()["detail"]
    assert fake_anydoc.convert_paths == []


def test_convert_rejects_zip_bomb_before_anydoc(monkeypatch):
    import io
    import zipfile

    module, fake_anydoc = _load_main(
        monkeypatch,
        max_upload_bytes=1024 * 1024,
        document_zip_max_uncompressed_bytes=64 * 1024,
    )
    client, _ = _authenticated_client(module)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", b"\0" * (256 * 1024))

    response = client.post(
        "/api/v1/documents/convert",
        files={"file": ("bomb.docx", buffer.getvalue(), "application/octet-stream")},
    )

    assert response.status_code == 413
    assert "解壓" in response.json()["detail"]
    assert fake_anydoc.convert_paths == []


def test_openapi_merges_brain_request_schema(monkeypatch):
    import asyncio

    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    module.app.openapi_schema = None
    module.app.state.openapi_builder._built = False

    async def _fake_fetch():
        return {
            "paths": {
                "/brain/chat": {
                    "post": {
                        "tags": ["Chat"],
                        "summary": "Chat",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/ChatRequest"}
                                }
                            },
                        },
                        "responses": {"200": {"description": "Successful Response"}},
                    }
                }
            },
            "components": {
                "schemas": {
                    "ChatRequest": {
                        "title": "ChatRequest",
                        "type": "object",
                        "properties": {"message": {"type": "string"}},
                        "required": ["message"],
                    }
                }
            },
            "tags": [{"name": "Chat", "description": "Chat endpoints."}],
        }

    monkeypatch.setattr(importlib.import_module("app.openapi"), "_fetch_brain_openapi", _fake_fetch)
    schema = asyncio.run(module.app.state.openapi_builder.build())

    operation = schema["paths"]["/api/v1/chat"]["post"]
    assert operation["requestBody"]["required"] is True
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ChatRequest"
    }


def test_openapi_keeps_local_route_when_brain_remap_collides(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    local_schema = {
        "paths": {
            "/api/v1/knowledge/upload": {
                "post": {
                    "summary": "Backend knowledge upload",
                    "description": "AnyDoc fallback",
                }
            }
        }
    }
    brain_schema = {
        "paths": {
            "/brain/knowledge/upload": {
                "post": {"summary": "Brain knowledge upload"}
            }
        }
    }

    schema = importlib.import_module("app.openapi")._merge_brain_openapi(local_schema, brain_schema)

    operation = schema["paths"]["/api/v1/knowledge/upload"]["post"]
    assert operation["summary"] == "Backend knowledge upload"
    assert operation["description"] == "AnyDoc fallback"


def test_tts_providers_include_indextts_when_configured(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, list[str]]:
            return {
                "jay": ["assets/jay_promptvn.wav"],
                "hayley": ["assets/tts_references/Hayley.wav"],
            }

    class FakeClient:
        async def get(self, url: str, timeout=None, headers=None, follow_redirects=None):
            assert url == "http://index-tts-vllm:8011/audio/voices"
            assert headers == {"X-Internal-Token": "test-internal-token"}
            return FakeResponse()

    async def _fake_close() -> None:
        return None

    monkeypatch.setattr(
        "app.providers.voice_catalog._http",
        types.SimpleNamespace(get=lambda: FakeClient(), close=_fake_close),
    )
    monkeypatch.setattr(module.admin_routes, "get_tts_config", lambda: types.SimpleNamespace(
        document_max_upload_bytes=1024,
        tts_indextts_url="http://index-tts-vllm:8011",
        tts_indextts_default_character="hayley",
        gateway_internal_token="test-internal-token",
        tts_gcp_enabled=False,
        tts_aws_enabled=False,
        tts_gemini_url="",
        tts_voxcpm_url="",
        tts_cosyvoice_url="",
        edge_tts_enabled=True,
        edge_tts_voice="zh-TW-HsiaoChenNeural",
    ))

    assert _get_tts_provider_payload(module) == [
        {"id": "auto", "name": "自動", "default_voice": "", "voices": [], "available": True},
        {
            "id": "indextts",
            "name": "IndexTTS",
            "available": True,
            "default_voice": "hayley",
            "voices": ["jay", "hayley"],
            "voice_items": [
                {"id": "jay", "label": "jay"},
                {"id": "hayley", "label": "Hayley"},
            ],
        },
        {
            "id": "edge-tts",
            "name": "Edge TTS",
            "available": True,
            "default_voice": "zh-TW-HsiaoChenNeural",
            "voices": ["zh-TW-HsiaoChenNeural", "zh-TW-YunJheNeural", "zh-CN-XiaoyiNeural"],
            "voice_items": [
                {"id": "zh-TW-HsiaoChenNeural", "label": "曉臻 (Edge-TTS)"},
                {"id": "zh-TW-YunJheNeural", "label": "雲哲 (Edge-TTS)"},
                {"id": "zh-CN-XiaoyiNeural", "label": "曉伊 (Edge-TTS)"},
            ],
        },
    ]


def test_tts_providers_excludes_indextts_when_unreachable(monkeypatch):
    """IndexTTS 不可達（抓不到 voices）時，provider list 不應顯示 indextts。"""
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)

    class FakeClient:
        async def get(self, url: str, timeout=None, headers=None, follow_redirects=None):
            raise ConnectionError("index-tts-vllm unreachable")

    async def _fake_close() -> None:
        return None

    monkeypatch.setattr(
        "app.providers.voice_catalog._http",
        types.SimpleNamespace(get=lambda: FakeClient(), close=_fake_close),
    )
    monkeypatch.setattr(module.admin_routes, "get_tts_config", lambda: types.SimpleNamespace(
        document_max_upload_bytes=1024,
        tts_indextts_url="http://index-tts-vllm:8011",
        tts_indextts_default_character="hayley",
        gateway_internal_token="test-internal-token",
        tts_gcp_enabled=False,
        tts_aws_enabled=False,
        tts_gemini_url="",
        tts_voxcpm_url="",
        tts_cosyvoice_url="",
        edge_tts_enabled=True,
        edge_tts_voice="zh-TW-HsiaoChenNeural",
    ))

    ids = [p["id"] for p in _get_tts_provider_payload(module)]
    assert "indextts" not in ids
    assert ids == ["auto", "edge-tts"]


def test_tts_providers_lists_googles_gemini_voices_when_the_relay_is_set(monkeypatch):
    from app.providers.gemini_tts_adapter import GEMINI_PREBUILT_VOICES

    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    monkeypatch.setattr(module.admin_routes, "get_tts_config", lambda: types.SimpleNamespace(
        document_max_upload_bytes=1024,
        tts_indextts_url="",
        tts_gcp_enabled=False,
        tts_aws_enabled=False,
        tts_gemini_url="http://nurse.5gao.ai:8206",
        # 型錄跟 adapter 同一條規則：沒有共用金鑰時，路線要是轉接才列得出來。
        tts_gemini_route="relay",
        tts_voxcpm_url="",
        tts_cosyvoice_url="",
        edge_tts_enabled=False,
    ))

    # 直連與轉接用同一組 Google 聲音，不再向轉接服務查清單。
    assert _get_tts_provider_payload(module) == [
        {"id": "auto", "name": "自動", "default_voice": "", "voices": [], "available": True},
        {
            "id": "gemini-tts",
            "name": "Gemini TTS",
            "available": True,
            "default_voice": "Kore",
            "voices": list(GEMINI_PREBUILT_VOICES),
        },
    ]


def test_create_speech_uses_backend_tts_cache_when_hit(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    monkeypatch.setattr(module.tts_routes, "get_tts_config", lambda: types.SimpleNamespace(
        document_max_upload_bytes=1024,
        tts_cache_enabled=True,
        tts_cache_ttl_seconds=86400,
    ))
    module.tts_routes.make_cache_key = lambda text, voice_hint, provider, **_: "tts:v1:test"

    async def _fake_cache_get(key: str):
        assert key == "tts:v1:test"
        return types.SimpleNamespace(
            audio_bytes=b"cached-audio",
            content_type="audio/wav",
            provider="indextts",
        )

    async def _fake_cache_put(*args, **kwargs):
        raise AssertionError("cache_put should not be called on cache hit")

    class BrokenService:
        def synthesize(self, request, provider="", edge_fallback_voice="", partners=(), order=()):
            raise AssertionError("synthesize should not run on cache hit")

    module.tts_routes.cache_get = _fake_cache_get
    module.tts_routes.cache_put = _fake_cache_put
    module.tts_routes._get_service = lambda: BrokenService()

    client, _ = _authenticated_client(module)
    response = client.post(
        "/v1/audio/speech",
        json={"input": "你好", "voice": "hayley", "provider": "indextts"},
    )

    assert response.status_code == 200
    assert response.content == b"cached-audio"
    assert response.headers["X-TTS-Provider"] == "indextts"
    assert response.headers["X-TTS-Cache-Hit"] == "true"


def test_tts_stream_falls_back_to_service_when_indextts_stream_errors(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    error_response = types.SimpleNamespace(
        status_code=503,
        headers={"content-type": "text/plain"},
        closed=False,
    )

    async def _read_error_body():
        return b"stream unavailable"

    async def _close_error_response():
        error_response.closed = True

    error_response.aread = _read_error_body
    error_response.aclose = _close_error_response

    class FakeAsyncClient:
        instances: list["FakeAsyncClient"] = []

        def __init__(self, *args, **kwargs):
            self.closed = False
            self.requests: list[object] = []
            type(self).instances.append(self)

        def build_request(self, method: str, url: str, *, json: dict[str, str], **kwargs):
            request = types.SimpleNamespace(method=method, url=url, json=json, **kwargs)
            self.requests.append(request)
            return request

        async def send(self, request, *, stream: bool = False):
            assert request.method == "POST"
            assert request.url == "http://index-tts-vllm:8011/tts_stream"
            assert request.json == {"text": "你好", "character": "hayley"}
            assert stream is True
            return error_response

        async def aclose(self):
            self.closed = True

    class FakeService:
        def __init__(self):
            self.requests: list[object] = []
            # Edge disabled → fallback 走 buffered service chain（本測試的情境）。
            self.edge_adapter = types.SimpleNamespace(enabled=False)

        def synthesize(self, request, provider="", edge_fallback_voice="", partners=(), order=()):
            self.requests.append(request)
            return types.SimpleNamespace(
                result=types.SimpleNamespace(
                    audio_bytes=b"fallback-wav",
                    content_type="audio/wav",
                    provider="edge-tts",
                ),
                fallback=False,
                fallback_reason="",
            )

    fake_service = FakeService()
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: fake_service)
    monkeypatch.setattr(module.tts_routes, "get_tts_config", lambda: _make_test_config(
        document_max_upload_bytes=1024,
        tts_indextts_url="http://index-tts-vllm:8011",
        tts_indextts_default_character="hayley",
    ))

    client, _ = _authenticated_client(module)
    response = client.post("/api/v1/tts/stream", json={"text": "你好", "character": "hayley"})

    assert response.status_code == 200
    assert response.content == b"fallback-wav"
    assert response.headers["content-type"].startswith("audio/wav")
    assert len(FakeAsyncClient.instances) == 1
    assert FakeAsyncClient.instances[0].closed is True
    assert error_response.closed is True
    assert len(fake_service.requests) == 1
    assert fake_service.requests[0].text == "你好"
    assert fake_service.requests[0].voice_hint == "hayley"


def test_tts_stream_voxcpm_streaming(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)

    async def _mock_voxcpm_stream(req, **_kwargs):
        async def _gen():
            yield b"voxcpm-wav-header"
            yield b"voxcpm-pcm-chunk"
        return _gen()

    fake_voxcpm = types.SimpleNamespace(
        enabled=True,
        open_stream=_mock_voxcpm_stream,
    )
    fake_service = types.SimpleNamespace(
        voxcpm_adapter=fake_voxcpm,
        edge_adapter=types.SimpleNamespace(enabled=False),
    )
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: fake_service)
    monkeypatch.setattr(
        module.tts_routes,
        "get_tts_config",
        lambda: _make_test_config(document_max_upload_bytes=1024),
    )

    client, _ = _authenticated_client(module)
    response = client.post(
        "/api/v1/tts/stream",
        json={"text": "你好", "provider": "voxcpm"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav; rate=48000"
    assert response.content == b"voxcpm-wav-headervoxcpm-pcm-chunk"


def test_tts_stream_uses_edge_streaming_fallback_when_enabled(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)

    async def _edge_stream(request):
        yield b"edge-1"
        yield b"edge-2"

    captured: dict[str, object] = {}

    class FakeService:
        def __init__(self):
            self.synthesize_called = False
            self.edge_adapter = types.SimpleNamespace(
                enabled=True,
                synthesize_stream=lambda request: (
                    captured.setdefault("request", request),
                    _edge_stream(request),
                )[1],
            )

        def synthesize(self, request, provider="", edge_fallback_voice="", partners=(), order=()):
            self.synthesize_called = True
            raise AssertionError("buffered synthesize 不應被呼叫")

    fake_service = FakeService()
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: fake_service)
    # 無 IndexTTS → 直接進 fallback；Edge enabled → 走 streaming。
    monkeypatch.setattr(module.tts_routes, "get_tts_config", lambda: _make_test_config(
        document_max_upload_bytes=1024,
        tts_indextts_url="",
        tts_indextts_default_character="hayley",
    ))

    client, _ = _authenticated_client(module)
    response = client.post("/api/v1/tts/stream", json={"text": "你好", "character": "hayley"})

    assert response.status_code == 200
    assert response.content == b"edge-1edge-2"
    assert response.headers["content-type"].startswith("audio/mpeg")
    assert fake_service.synthesize_called is False


def _register_nurse_voice(name: str = "hayley") -> None:
    from app.auth.models import ResourceType
    from app.auth.runtime import get_auth_runtime

    get_auth_runtime().resources.upsert_system_resource(
        resource_type=ResourceType.CUSTOM_VOICE,
        resource_id=f"indextts-nurse:{name}",
        metadata={"provider": "indextts-nurse", "runtime_key": name},
    )


class _RecordingStreamClient:
    """Fake httpx.AsyncClient for the IndexTTS /tts_stream proxy."""

    requests: list[object] = []

    def __init__(self, *args, **kwargs):
        pass

    def build_request(self, method: str, url: str, *, json: dict[str, str], **kwargs):
        request = types.SimpleNamespace(method=method, url=url, json=json, **kwargs)
        type(self).requests.append(request)
        return request

    async def send(self, request, *, stream: bool = False):
        async def _chunks(chunk_size=4096):
            yield b"RIFF-nurse"

        async def _close():
            return None

        return types.SimpleNamespace(
            status_code=200,
            headers={"content-type": "audio/wav"},
            aiter_bytes=_chunks,
            aclose=_close,
        )

    async def aclose(self):
        return None


def test_tts_stream_sends_selected_nurse_voice_to_the_nurse_server(monkeypatch):
    module, _ = _load_main(
        monkeypatch, max_upload_bytes=1024, tts_indextts_nurse_url="http://nurse-tts:8001",
    )
    _RecordingStreamClient.requests = []
    monkeypatch.setattr(httpx, "AsyncClient", _RecordingStreamClient)
    client, _ = _authenticated_client(module)
    _register_nurse_voice()

    response = client.post("/api/v1/tts/stream", json={
        "text": "你好", "provider": "indextts-nurse", "voice": "indextts-nurse:hayley",
    })

    assert response.status_code == 200
    assert response.content == b"RIFF-nurse"
    assert response.headers["X-TTS-Provider"] == "indextts-nurse"
    [request] = _RecordingStreamClient.requests
    assert request.url == "http://nurse-tts:8001/tts_stream"
    assert request.json == {"text": "你好", "character": "hayley"}
    # 外部節點不拿我們的內部 token。
    assert request.headers == {}


def test_tts_stream_without_provider_stays_on_the_primary_indextts(monkeypatch):
    module, _ = _load_main(
        monkeypatch, max_upload_bytes=1024, tts_indextts_nurse_url="http://nurse-tts:8001",
    )
    _RecordingStreamClient.requests = []
    monkeypatch.setattr(httpx, "AsyncClient", _RecordingStreamClient)
    client, _ = _authenticated_client(module)

    response = client.post("/api/v1/tts/stream", json={"text": "你好", "character": "hayley"})

    assert response.status_code == 200
    assert response.headers["X-TTS-Provider"] == "indextts"
    assert [r.url for r in _RecordingStreamClient.requests] == [
        "http://index-tts-vllm:8011/tts_stream",
    ]


def test_speech_cache_keys_differ_between_the_two_indextts_servers(monkeypatch):
    module, _ = _load_main(
        monkeypatch, max_upload_bytes=1024,
        tts_indextts_nurse_url="http://nurse-tts:8001", tts_cache_enabled=True,
    )
    keys: list[str] = []
    synthesized: list[tuple[str, str]] = []

    async def _cache_get(key: str):
        keys.append(key)
        return None

    async def _cache_put(*args, **kwargs):
        return None

    class FakeService:
        def synthesize(self, request, provider="", edge_fallback_voice="", partners=(), order=()):
            synthesized.append((provider, request.voice_hint))
            return types.SimpleNamespace(
                result=types.SimpleNamespace(
                    audio_bytes=b"wav", content_type="audio/wav", provider=provider,
                    route_kind="provider", route_target=provider,
                    sample_rate=16000, latency_ms=1.0,
                ),
                fallback=False,
                fallback_reason="",
            )

    monkeypatch.setattr(module.tts_routes, "cache_get", _cache_get)
    monkeypatch.setattr(module.tts_routes, "cache_put", _cache_put)
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: FakeService())
    client, _ = _authenticated_client(module)
    _register_nurse_voice()

    for body in (
        {"input": "你好", "provider": "indextts", "voice": "hayley"},
        {"input": "你好", "provider": "indextts-nurse", "voice": "indextts-nurse:hayley"},
    ):
        assert client.post("/v1/audio/speech", json=body).status_code == 200

    assert synthesized == [("indextts", "hayley"), ("indextts-nurse", "hayley")]
    assert len(keys) == 2 and keys[0] != keys[1]


def test_create_speech_runs_synthesis_off_the_event_loop(monkeypatch):
    # 引擎卡住時不能拖住整個 backend：合成要在 worker thread 跑，那裡沒有 running loop。
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    loops_seen: list[bool] = []

    class FakeService:
        def synthesize(self, request, provider="", edge_fallback_voice="", partners=(), order=()):
            try:
                asyncio.get_running_loop()
                loops_seen.append(True)
            except RuntimeError:
                loops_seen.append(False)
            return types.SimpleNamespace(
                result=types.SimpleNamespace(
                    audio_bytes=b"wav", content_type="audio/wav", provider="edge-tts",
                    route_kind="provider", route_target="edge-tts",
                    sample_rate=16000, latency_ms=1.0,
                ),
                fallback=False,
                fallback_reason="",
            )

    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: FakeService())
    client, _ = _authenticated_client(module)

    response = client.post(
        "/v1/audio/speech", json={"input": "你好", "voice": "hayley", "provider": "indextts"},
    )

    assert response.status_code == 200
    assert loops_seen == [False]


class FakeRelay:
    instances: list["FakeRelay"] = []

    def __init__(self, session, *, event_sink=None, voice_source="gemini", **_kwargs):
        self.session = session
        self.event_sink = event_sink
        self.voice_source = voice_source
        self.sent_events: list[dict[str, object]] = []
        self.closed = False
        type(self).instances.append(self)

    async def send_event(self, payload: dict[str, object]) -> None:
        self.sent_events.append(payload)

    async def close(self) -> None:
        self.closed = True


def test_websocket_routes_user_speak_to_brain_relay_when_relay_is_active(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    FakeRelay.instances.clear()
    module.websocket_routes.BrainLiveRelay = FakeRelay
    monkeypatch.setattr(module, "get_tts_config", lambda: _make_test_config(
        document_max_upload_bytes=1024,
    ))

    client, _ = _authenticated_client(module)
    with client.websocket_connect("/api/v1/ws/client-1") as websocket:
        websocket.send_text(json.dumps({"event": "client_init"}))
        ack = websocket.receive_json()
        assert ack["event"] == "server_init_ack"

        # Send audio event first to establish the Brain relay
        websocket.send_text(
            json.dumps({
                "event": "client_audio_chunk",
                "audio_base64": "YWJj",
                "sample_rate": 16000,
                "mime_type": "audio/pcm;rate=16000",
                "timestamp": 100,
            })
        )
        # Now user_speak should route through the active relay
        websocket.send_text(json.dumps({"event": "user_speak", "text": "你好"}))

    assert len(FakeRelay.instances) == 1
    events = [e["event"] for e in FakeRelay.instances[0].sent_events]
    assert "client_audio_chunk" in events
    assert "user_speak" in events


def test_websocket_routes_audio_events_to_brain_live_relay(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    FakeRelay.instances.clear()
    module.websocket_routes.BrainLiveRelay = FakeRelay
    monkeypatch.setattr(module, "get_tts_config", lambda: _make_test_config(
        document_max_upload_bytes=1024,
    ))

    client, _ = _authenticated_client(module)
    with client.websocket_connect("/api/v1/ws/client-2") as websocket:
        websocket.send_text(json.dumps({"event": "client_init"}))
        ack = websocket.receive_json()
        assert ack["event"] == "server_init_ack"

        websocket.send_text(
            json.dumps(
                {
                    "event": "client_audio_chunk",
                    "audio_base64": "YWJj",
                    "sample_rate": 16000,
                    "mime_type": "audio/pcm;rate=16000",
                    "timestamp": 123,
                }
            )
        )
        websocket.send_text(json.dumps({"event": "client_audio_end", "timestamp": 124}))

    assert len(FakeRelay.instances) == 1
    assert [event["event"] for event in FakeRelay.instances[0].sent_events] == [
        "client_audio_chunk",
        "client_audio_end",
    ]
    assert FakeRelay.instances[0].sent_events[0]["audio_base64"] == "YWJj"
    assert FakeRelay.instances[0].sent_events[1]["timestamp"] == 124


def test_websocket_drops_audio_before_client_init_and_uses_initialized_voice_source(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    FakeRelay.instances.clear()
    module.websocket_routes.BrainLiveRelay = FakeRelay
    monkeypatch.setattr(module, "get_tts_config", lambda: _make_test_config(
        document_max_upload_bytes=1024,
    ))

    client, _ = _authenticated_client(module)
    with client.websocket_connect("/api/v1/ws/client-preinit") as websocket:
        websocket.send_text(
            json.dumps(
                {
                    "event": "client_audio_chunk",
                    "audio_base64": "YWJj",
                    "sample_rate": 16000,
                    "mime_type": "audio/pcm;rate=16000",
                    "timestamp": 99,
                }
            )
        )
        websocket.send_text(
            json.dumps(
                {
                    "event": "client_init",
                    "client_id": "client-preinit",
                    "capabilities": {
                        "voice_source": "custom",
                        "session_id": "chat-123",
                    },
                }
            )
        )
        ack = websocket.receive_json()
        assert ack["event"] == "server_init_ack"
        websocket.send_text(
            json.dumps(
                {
                    "event": "client_audio_chunk",
                    "audio_base64": "ZGVm",
                    "sample_rate": 16000,
                    "mime_type": "audio/pcm;rate=16000",
                    "timestamp": 100,
                }
            )
        )

    assert len(FakeRelay.instances) == 1
    relay = FakeRelay.instances[0]
    # Backend no longer forwards voice_source to the relay — it's recorded on
    # the session only, since TTS is handled by the frontend via /tts_stream.
    assert relay.session.metadata["voice_source"] == "custom"
    assert relay.session.metadata["chat_session_id"] == "chat-123"
    assert [event["event"] for event in relay.sent_events] == ["client_audio_chunk"]
    assert relay.sent_events[0]["audio_base64"] == "ZGVm"


def test_handle_client_init_stores_voice_source_from_capabilities(monkeypatch):
    import asyncio
    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.models import AccountRole, ResourceType, ResourceVisibility
    from app.auth.passwords import hash_password
    from app.auth.runtime import get_auth_runtime

    runtime = get_auth_runtime()
    admin = runtime.users.get_by_username("test-admin")
    if not admin:
        admin = runtime.users.create(
            username="test-admin",
            password_hash=hash_password("admin-password"),
            role=AccountRole.ADMIN,
        )
    try:
        runtime.resources.register(
            resource_type=ResourceType.PROJECT,
            resource_id="default",
            owner_user_id=admin.id,
            visibility=ResourceVisibility.PRIVATE,
        )
    except Exception:
        pass
    current = CurrentAccount(user=admin, transport=AuthTransport.BEARER)

    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    session = types.SimpleNamespace(
        session_id="session-1",
        metadata={"_current_account": current},
    )
    websocket = types.SimpleNamespace(send_json=AsyncMock(), close=AsyncMock())

    asyncio.run(
        module.websocket_routes._handle_client_init(
            {
                "event": "client_init",
                "client_id": "client-voice",
                "capabilities": {
                    "voice_source": "custom",
                },
            },
            session,
            websocket,
        )
    )

    websocket.send_json.assert_awaited_once()
    assert session.metadata["client_id"] == "client-voice"
    assert session.metadata["voice_source"] == "custom"


@pytest.mark.parametrize(
    ("requested", "stored"),
    [("es", "es"), ("ES", "es"), ("nan", ""), ("fr", ""), (None, "")],
)
def test_handle_client_init_keeps_only_known_locked_language(monkeypatch, requested, stored):
    import asyncio
    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.models import AccountRole, ResourceType, ResourceVisibility
    from app.auth.passwords import hash_password
    from app.auth.runtime import get_auth_runtime

    runtime = get_auth_runtime()
    admin = runtime.users.get_by_username("test-admin")
    if not admin:
        admin = runtime.users.create(
            username="test-admin",
            password_hash=hash_password("admin-password"),
            role=AccountRole.ADMIN,
        )
    try:
        runtime.resources.register(
            resource_type=ResourceType.PROJECT,
            resource_id="default",
            owner_user_id=admin.id,
            visibility=ResourceVisibility.PRIVATE,
        )
    except Exception:
        pass
    current = CurrentAccount(user=admin, transport=AuthTransport.BEARER)

    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    session = types.SimpleNamespace(
        session_id="session-lang",
        metadata={"_current_account": current},
    )
    websocket = types.SimpleNamespace(send_json=AsyncMock(), close=AsyncMock())
    capabilities = {} if requested is None else {"language": requested}

    asyncio.run(
        module.websocket_routes._handle_client_init(
            {"event": "client_init", "capabilities": capabilities}, session, websocket,
        )
    )

    assert session.metadata["language"] == stored


@pytest.mark.parametrize(
    ("client_version", "status", "closed"),
    [("1.3.0", "ok", False), ("2.0.0", "version_mismatch", True)],
)
def test_handle_client_init_checks_protocol_major_version(monkeypatch, client_version, status, closed):
    import asyncio
    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.models import AccountRole, ResourceType, ResourceVisibility
    from app.auth.passwords import hash_password
    from app.auth.runtime import get_auth_runtime

    runtime = get_auth_runtime()
    admin = runtime.users.get_by_username("test-admin")
    if not admin:
        admin = runtime.users.create(
            username="test-admin",
            password_hash=hash_password("admin-password"),
            role=AccountRole.ADMIN,
        )
    try:
        runtime.resources.register(
            resource_type=ResourceType.PROJECT,
            resource_id="default",
            owner_user_id=admin.id,
            visibility=ResourceVisibility.PRIVATE,
        )
    except Exception:
        pass
    current = CurrentAccount(user=admin, transport=AuthTransport.BEARER)

    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    session = types.SimpleNamespace(session_id="session-proto", metadata={"_current_account": current})
    websocket = types.SimpleNamespace(send_json=AsyncMock(), close=AsyncMock())

    asyncio.run(
        module.websocket_routes._handle_client_init(
            {"event": "client_init", "protocol_version": client_version, "capabilities": {}},
            session,
            websocket,
        )
    )

    ack = websocket.send_json.await_args_list[0].args[0]
    assert ack["event"] == "server_init_ack"
    assert ack["status"] == status
    assert ack["server_version"] == "1.0.0"
    if closed:
        websocket.close.assert_awaited_once()
        assert websocket.close.await_args.kwargs["code"] == 1008
        assert "client_initialized" not in session.metadata
    else:
        websocket.close.assert_not_awaited()
        assert session.metadata["client_initialized"] is True


def test_websocket_routes_user_speak_to_brain_relay_even_without_prior_audio(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    FakeRelay.instances.clear()
    module.websocket_routes.BrainLiveRelay = FakeRelay

    class FakePipeline:
        instances: list["FakePipeline"] = []

        def __init__(self, session):
            self.session = session
            self.text_turns: list[str] = []
            type(self).instances.append(self)

        async def run(self, user_text: str):
            self.text_turns.append(user_text)
            yield {
                "event": "server_stream_chunk",
                "chunk_id": "chunk-1",
                "session_id": self.session.session_id,
                "text": user_text,
                "audio_base64": "YXVkaW8=",
                "is_final": True,
            }

    monkeypatch.setattr(module, "get_tts_config", lambda: _make_test_config(
        document_max_upload_bytes=1024,
    ))

    client, _ = _authenticated_client(module)
    with client.websocket_connect("/api/v1/ws/client-3") as websocket:
        websocket.send_text(json.dumps({"event": "client_init"}))
        ack = websocket.receive_json()
        assert ack["event"] == "server_init_ack"

        websocket.send_text(json.dumps({"event": "user_speak", "text": "走新路"}))

    assert len(FakeRelay.instances) == 1
    assert [event["event"] for event in FakeRelay.instances[0].sent_events] == ["user_speak"]
    assert FakeRelay.instances[0].sent_events[0]["text"] == "走新路"
    assert FakePipeline.instances == []


def test_tts_providers_includes_voxcpm_when_configured(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "model_version": "voxcpm360-castvoice-test",
                "voices": [
                    {"voice_id": "barbet-hung-yi-lee", "label": "李宏毅老師"},
                    {
                        "voice_id": "voxcpm2-cosy-young-female-01",
                        "label": "青年女聲 01",
                    },
                ],
            }

    class FakeClient:
        async def get(self, url: str, timeout=None, follow_redirects=None):
            assert url == "http://10.9.0.37:8800/api/v1/tts/voices"
            return FakeResponse()

    async def _fake_close() -> None:
        return None

    monkeypatch.setattr(
        "app.providers.voice_catalog._http",
        types.SimpleNamespace(get=lambda: FakeClient(), close=_fake_close),
    )
    monkeypatch.setattr(module.admin_routes, "get_tts_config", lambda: types.SimpleNamespace(
        document_max_upload_bytes=1024,
        tts_indextts_url="",
        tts_gcp_enabled=False,
        tts_aws_enabled=False,
        tts_gemini_url="",
        tts_voxcpm_url="http://10.9.0.37:8800",
        tts_cosyvoice_url="",
        tts_voxcpm_default_voice="",
        edge_tts_enabled=False,
    ))

    assert _get_tts_provider_payload(module) == [
        {"id": "auto", "name": "自動", "default_voice": "", "voices": [], "available": True},
        {
            "id": "voxcpm",
            "name": "VoxCPM",
            "available": True,
            # 預設聲音是 Hayley（voxcpm2-cosy-young-female-02）；上游清單沒列時補在最前面。
            "default_voice": "voxcpm2-cosy-young-female-02",
            "voices": [
                "voxcpm2-cosy-young-female-02", "barbet-hung-yi-lee", "voxcpm2-cosy-young-female-01",
            ],
            "voice_items": [
                {"id": "voxcpm2-cosy-young-female-02", "label": "Hayley"},
                {"id": "barbet-hung-yi-lee", "label": "李宏毅老師"},
                {"id": "voxcpm2-cosy-young-female-01", "label": "青年女聲 01"},
            ],
        },
    ]


def test_tts_providers_includes_cosyvoice_when_configured(monkeypatch):
    module, _ = _load_main(monkeypatch)

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "model_version": "taigi-2026.08",
                "voices": [
                    {"voice_id": "young-male-02", "label": "青年男聲 02"},
                    {"voice_id": "teen-female-01", "label": "少女聲 01"},
                ],
            }

    class FakeClient:
        async def get(self, url: str, timeout=None, follow_redirects=None, headers=None):
            assert url == "http://10.9.0.35:50010/v1/voices"
            # CosyVoice 的 /voices 需要 Bearer token，與 VoxCPM360 不同。
            assert headers == {"Authorization": "Bearer cosy-key"}
            return FakeResponse()

    async def _fake_close() -> None:
        return None

    monkeypatch.setattr(
        "app.providers.voice_catalog._http",
        types.SimpleNamespace(get=lambda: FakeClient(), close=_fake_close),
    )
    monkeypatch.setattr(module.admin_routes, "get_tts_config", lambda: types.SimpleNamespace(
        document_max_upload_bytes=1024,
        tts_indextts_url="",
        tts_gcp_enabled=False,
        tts_aws_enabled=False,
        tts_gemini_url="",
        tts_voxcpm_url="",
        tts_cosyvoice_url="http://10.9.0.35:50010/v1",
        tts_cosyvoice_api_key="cosy-key",
        tts_cosyvoice_default_voice="",
        tts_cosyvoice_excluded_voices="",
        edge_tts_enabled=False,
    ))

    assert _get_tts_provider_payload(module) == [
        {"id": "auto", "name": "自動", "default_voice": "", "voices": [], "available": True},
        {
            "id": "cosyvoice",
            "name": "CosyVoice",
            "available": True,
            # 預設聲音是 Hayley（young-female-02）；上游清單沒列時補在最前面。
            "default_voice": "young-female-02",
            "voices": ["young-female-02", "young-male-02", "teen-female-01"],
            # 不管上游名稱標不標，Hayley 這位一律以名字顯示。
            "voice_items": [
                {"id": "young-female-02", "label": "Hayley"},
                {"id": "young-male-02", "label": "青年男聲 02"},
                {"id": "teen-female-01", "label": "少女聲 01"},
            ],
        },
    ]


def test_tts_stream_cosyvoice_uses_buffered_synthesis(monkeypatch):
    """CosyVoice 沒有相容的串流端點，不能讓它掉進 Edge-TTS 的串流 fallback。

    掉下去不會報錯，只會回一段華語 Edge 音色，把台語請求默默唸成華語。
    """
    module, _ = _load_main(monkeypatch)

    captured: dict[str, object] = {}

    class FakeService:
        def __init__(self):
            self.edge_adapter = types.SimpleNamespace(enabled=True)
            self.cosyvoice_adapter = types.SimpleNamespace(enabled=True)
            self.voxcpm_adapter = types.SimpleNamespace(enabled=False)

        def synthesize(self, request, provider="", edge_fallback_voice="", partners=(), order=()):
            captured["provider"] = provider
            captured["text"] = request.text
            captured["locale"] = request.locale
            return types.SimpleNamespace(
                result=types.SimpleNamespace(
                    audio_bytes=b"taigi-mp3",
                    content_type="audio/mpeg",
                    provider="cosyvoice",
                ),
                fallback=False,
                fallback_reason="",
            )

    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: FakeService())
    monkeypatch.setattr(
        module.tts_routes,
        "get_tts_config",
        lambda: _make_test_config(document_max_upload_bytes=1024),
    )

    client, _ = _authenticated_client(module)
    response = client.post(
        "/api/v1/tts/stream",
        json={"text": "今天天氣真好", "provider": "cosyvoice"},
    )

    assert response.status_code == 200
    assert response.content == b"taigi-mp3"
    assert response.headers["content-type"] == "audio/mpeg"
    assert captured["provider"] == "cosyvoice"
    assert captured["text"] == "今天天氣真好"
    assert captured["locale"] == "nan"


@pytest.mark.parametrize(
    "path,text_field,language,provider,expected_locale",
    [
        ("/api/v1/tts/stream", "text", "nan-TW", "voxcpm", "nan-TW"),
        ("/v1/audio/speech", "input", "nan", "voxcpm", "nan"),
        ("/v1/audio/speech", "input", "", "cosyvoice", "nan"),
        # VoxCPM 只講台語：沒帶語言或標成華語也當台語。
        ("/v1/audio/speech", "input", "", "voxcpm", "nan"),
        ("/api/v1/tts/stream", "text", "zh", "voxcpm", "nan"),
    ],
)
def test_taiwanese_tts_entries_preserve_text_and_locale(
    monkeypatch, path, text_field, language, provider, expected_locale,
):
    module, _ = _load_main(monkeypatch)
    captured = []
    text = "明天請聯絡櫃檯。"
    plan = module.tts_routes.VoicePlan(
        provider=provider, voice="", character="", partners=(),
    )
    monkeypatch.setattr(
        module.tts_routes, "plan_tts_voice", AsyncMock(return_value=plan),
    )

    def synthesize(request, **kwargs):
        captured.append(request)
        return types.SimpleNamespace(
            result=types.SimpleNamespace(
                audio_bytes=b"audio", content_type="audio/mpeg",
                provider=provider, latency_ms=1,
            ),
            fallback=False,
            fallback_reason="",
        )

    async def open_stream(request, **kwargs):
        captured.append(request)

        async def chunks():
            yield b"audio"

        return chunks()

    monkeypatch.setattr(
        module.tts_routes, "_get_service", lambda: types.SimpleNamespace(
            synthesize=synthesize,
            voxcpm_adapter=types.SimpleNamespace(
                enabled=True, open_stream=open_stream,
            ),
        ),
    )
    client, _ = _authenticated_client(module)
    response = client.post(
        path, json={text_field: text, "provider": provider, "language": language},
    )

    assert response.status_code == 200
    assert len(captured) == 1
    assert captured[0].text == text
    assert captured[0].locale == expected_locale


def test_cosy_entry_keeps_taiwanese_locale_when_partner_takes_over(monkeypatch):
    from app.config import TTSRouterConfig
    from app.providers.base import NormalizedTTSResult
    from app.service import TTSRouterService

    module, _ = _load_main(monkeypatch)
    service = TTSRouterService(TTSRouterConfig(
        _env_file=None, tts_cosyvoice_url="http://cosy",
        tts_voxcpm_url="http://vox", tts_indextts_url="",
    ))
    captured = []

    def cosy_down(request):
        raise RuntimeError("cosy unavailable")

    def vox_synthesize(request):
        captured.append(request)
        return NormalizedTTSResult(
            audio_bytes=b"partner-audio", content_type="audio/mpeg",
            sample_rate=24000, provider="voxcpm", route_kind="provider",
            route_target="voxcpm", latency_ms=1,
        )

    monkeypatch.setattr(service.cosyvoice_adapter, "synthesize", cosy_down)
    monkeypatch.setattr(service.voxcpm_adapter, "synthesize", vox_synthesize)
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: service)
    monkeypatch.setattr(
        module.tts_routes, "plan_tts_voice", AsyncMock(return_value=(
            module.tts_routes.VoicePlan(
                provider="cosyvoice", voice="", character="",
                partners=(("voxcpm", "voxcpm2-cosy-young-female-02"),),
            )
        )),
    )
    client, _ = _authenticated_client(module)
    response = client.post(
        "/api/v1/tts/stream",
        json={"text": "明天請聯絡櫃檯。", "provider": "cosyvoice"},
    )

    assert response.status_code == 200
    assert response.content == b"partner-audio"
    assert response.headers["X-TTS-Provider"] == "voxcpm"
    assert captured[0].locale == "nan"
    assert captured[0].text == "明天請聯絡櫃檯。"


def test_speech_cache_separates_language_and_dictionary_url(monkeypatch):
    module, _ = _load_main(monkeypatch)
    from app.tts_cache import make_cache_key

    cfg = _make_test_config(
        tts_cache_enabled=True,
        tts_hanji_convert_url="http://dictionary-a/api/convert",
        tts_voxcpm_hanji_version="v6",
        tts_cosyvoice_hanji_version="v1",
    )
    monkeypatch.setattr(module.tts_routes, "get_tts_config", lambda: cfg)
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: None)
    monkeypatch.setattr(
        module.tts_routes, "plan_tts_voice", AsyncMock(return_value=(
            module.tts_routes.VoicePlan(
                provider="voxcpm", voice="", character="", partners=(),
            )
        )),
    )
    scopes = []
    keys = []

    def cache_key(text, voice, provider, *, scope):
        scopes.append(scope)
        key = make_cache_key(text, voice, provider, scope=scope)
        keys.append(key)
        return key

    async def cache_get(key):
        return types.SimpleNamespace(
            audio_bytes=b"cached", content_type="audio/mpeg", provider="voxcpm",
        )

    monkeypatch.setattr(module.tts_routes, "make_cache_key", cache_key)
    monkeypatch.setattr(module.tts_routes, "cache_get", cache_get)
    client, _ = _authenticated_client(module)
    for language, url, vox_version, cosy_version in (
        ("zh", "http://dictionary-a/api/convert", "v6", "v1"),
        ("nan", "http://dictionary-a/api/convert", "v6", "v1"),
        ("nan", "http://dictionary-b/api/convert", "v6", "v1"),
        ("nan", "http://dictionary-b/api/convert", "v1", "v1"),
        ("nan", "http://dictionary-b/api/convert", "v1", "v6"),
    ):
        cfg.tts_hanji_convert_url = url
        cfg.tts_voxcpm_hanji_version = vox_version
        cfg.tts_cosyvoice_hanji_version = cosy_version
        response = client.post(
            "/v1/audio/speech",
            json={"input": "你好", "provider": "voxcpm", "language": language},
        )
        assert response.status_code == 200
        assert response.headers["X-TTS-Cache-Hit"] == "true"

    # VoxCPM 只講台語，標成華語的請求也當台語，跟標台語的共用同一份音檔。
    assert keys[0] == keys[1]
    assert len(set(keys)) == 4
    assert "language:nan" in scopes[0]
    assert "language:nan" in scopes[1]
    assert "http://dictionary-a/api/convert" in scopes[1]
    assert "http://dictionary-b/api/convert" in scopes[2]


@pytest.mark.parametrize(("after", "stored"), [("local-a", 1), ("local-b", 0)])
def test_audio_made_while_the_word_table_changed_is_not_cached(monkeypatch, after, stored):
    """鍵在合成前算；途中換了詞表，存進去會讓舊鍵一直命中新表的聲音。"""
    from app.providers.base import NormalizedTTSResult

    module, _ = _load_main(monkeypatch)
    cfg = _make_test_config(tts_cache_enabled=True)
    result = NormalizedTTSResult(
        audio_bytes=b"audio", content_type="audio/mpeg", sample_rate=24000,
        provider="cosyvoice", route_kind="node", route_target="t", latency_ms=1.0,
    )
    service = types.SimpleNamespace(synthesize=lambda *_a, **_k: types.SimpleNamespace(
        result=result, fallback=False, fallback_reason="",
    ))
    put = AsyncMock()
    monkeypatch.setattr(module.tts_routes, "get_tts_config", lambda: cfg)
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: service)
    monkeypatch.setattr(module.tts_routes, "cache_get", AsyncMock(return_value=None))
    monkeypatch.setattr(module.tts_routes, "cache_put", put)
    monkeypatch.setattr(
        module.tts_routes, "hanji_source_async", AsyncMock(side_effect=["local-a", after]),
    )
    monkeypatch.setattr(module.tts_routes, "plan_tts_voice", AsyncMock(return_value=(
        module.tts_routes.VoicePlan(provider="cosyvoice", voice="", character="", partners=())
    )))
    client, _ = _authenticated_client(module)
    response = client.post("/v1/audio/speech", json={"input": "你好", "provider": "cosyvoice"})
    assert response.status_code == 200, response.text
    assert put.call_count == stored


def test_vox_dictionary_timeout_uses_streaming_fallback(monkeypatch):
    import httpx

    from app.config import TTSRouterConfig
    from app.service import TTSRouterService

    module, _ = _load_main(monkeypatch)
    service = TTSRouterService(TTSRouterConfig(
        _env_file=None, tts_voxcpm_url="http://vox", tts_indextts_url="",
        TTS_HANJI_CONVERT_URL="http://dictionary/api/convert",
    ))
    monkeypatch.setattr(
        service.voxcpm_adapter, "_ensure_healthy_async", AsyncMock(),
    )
    monkeypatch.setattr(
        service.voxcpm_adapter._hanji, "convert_async",
        AsyncMock(side_effect=httpx.ReadTimeout("dictionary timeout")),
    )
    send = AsyncMock()
    monkeypatch.setattr(service.voxcpm_adapter, "_send_stream", send)
    captured = []

    async def edge_stream(request):
        captured.append(request)
        yield b"fallback-audio"

    monkeypatch.setattr(service.edge_adapter, "synthesize_stream", edge_stream)
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: service)
    monkeypatch.setattr(
        module.tts_routes, "plan_tts_voice", AsyncMock(return_value=(
            module.tts_routes.VoicePlan(
                provider="voxcpm", voice="", character="", partners=(),
            )
        )),
    )
    client, _ = _authenticated_client(module)
    response = client.post(
        "/api/v1/tts/stream",
        json={"text": "明天請聯絡櫃檯。", "provider": "voxcpm", "language": "nan"},
    )

    assert response.status_code == 200
    assert response.content == b"fallback-audio"
    assert response.headers["X-TTS-Provider"] == "edge-tts"
    send.assert_not_called()
    assert captured[0].text == "明天請聯絡櫃檯。"


def _usage_account(module, *, admin: bool):
    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.models import AccountRole
    from app.auth.passwords import hash_password
    from app.auth.runtime import get_auth_runtime

    runtime = get_auth_runtime()
    username = "usage-admin" if admin else "usage-user"
    user = runtime.users.get_by_username(username)
    if not user:
        user = runtime.users.create(
            username=username,
            password_hash=hash_password("password"),
            role=AccountRole.ADMIN if admin else AccountRole.USER,
        )
    return CurrentAccount(user=user, transport=AuthTransport.BEARER)


def _install_fake_brain_usage(module, captured: dict[str, object], monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, dict[str, int]]:
            return {"totals": {"total_tokens": 42}}

    class FakeAsyncClient:
        async def get(self, url: str, params=None, headers=None, timeout=None):
            captured["url"] = url
            captured["params"] = dict(params or {})
            captured["headers"] = dict(headers or {})
            return FakeResponse()

    class FakeClient:
        def get(self) -> FakeAsyncClient:
            return FakeAsyncClient()

        async def close(self) -> None:
            return None

    monkey_cfg = types.SimpleNamespace(
        brain_url="http://brain:8100/",
        resolved_brain_chat_url="http://brain:8100/",
        gateway_internal_token="internal-secret",
    )
    monkeypatch.setattr(module.admin_routes, "_health_http", FakeClient())
    monkeypatch.setattr(module.admin_routes, "get_tts_config", lambda: monkey_cfg)


def _usage_request(query: str) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/usage/summary",
        "query_string": query.encode(),
        "headers": [],
    }
    return Request(scope)


def test_usage_summary_admin_forwards_filters(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    captured: dict[str, object] = {}
    _install_fake_brain_usage(module, captured, monkeypatch)

    response = asyncio.run(
        module.admin_routes.get_usage_summary(
            _usage_request("group_by=user&user_id=someone&project_id=p1&bogus=1"),
            current=_usage_account(module, admin=True),
        )
    )

    assert response.status_code == 200
    assert json.loads(response.body) == {"totals": {"total_tokens": 42}}
    assert captured["url"] == "http://brain:8100/brain/usage/summary"
    assert captured["params"] == {
        "group_by": "user",
        "user_id": "someone",
        "project_id": "p1",
    }
    assert captured["headers"] == {"X-Internal-Token": "internal-secret"}


def test_usage_events_non_admin_is_scoped_to_self(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    captured: dict[str, object] = {}
    _install_fake_brain_usage(module, captured, monkeypatch)
    current = _usage_account(module, admin=False)

    response = asyncio.run(
        module.admin_routes.get_usage_events(
            _usage_request("user_id=someone-else&limit=5"),
            current=current,
        )
    )

    assert response.status_code == 200
    assert captured["url"] == "http://brain:8100/brain/usage/events"
    assert captured["params"] == {"user_id": current.user.id, "limit": "5"}


def _scope_usage_admin(current, project_ids):
    from app.auth.models import ResourceType
    from app.auth.runtime import get_auth_runtime

    runtime = get_auth_runtime()
    root = runtime.users.get_by_username("ai360") or runtime.users.create_root(
        username="ai360", password_hash="unused"
    )
    for project_id in ("p1", "p2", "p3"):
        runtime.resources.upsert_system_resource(
            resource_type=ResourceType.PROJECT, resource_id=project_id
        )
    runtime.admin_scopes.replace(
        admin_user_id=current.user.id,
        updated_by=root.id,
        scoped=True,
        resources=[(ResourceType.PROJECT, project_id) for project_id in project_ids],
    )


def test_usage_scoped_admin_only_sees_projects_in_scope(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    captured: dict[str, object] = {}
    _install_fake_brain_usage(module, captured, monkeypatch)
    current = _usage_account(module, admin=True)
    _scope_usage_admin(current, ["p2", "p1"])

    response = asyncio.run(
        module.admin_routes.get_usage_summary(
            _usage_request("group_by=user&user_id=someone"), current=current
        )
    )

    # 沒選專案＝只看範圍內的專案，不是全系統。
    assert response.status_code == 200
    assert captured["params"] == {
        "group_by": "user",
        "user_id": "someone",
        "project_ids": ["p1", "p2"],
    }


def test_usage_scoped_admin_gets_404_for_a_project_outside_scope(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    captured: dict[str, object] = {}
    _install_fake_brain_usage(module, captured, monkeypatch)
    current = _usage_account(module, admin=True)
    _scope_usage_admin(current, ["p1"])

    outside = asyncio.run(
        module.admin_routes.get_usage_events(
            _usage_request("project_id=p3"), current=current
        )
    )
    assert outside.status_code == 404
    assert captured == {}

    inside = asyncio.run(
        module.admin_routes.get_usage_events(
            _usage_request("project_id=p1"), current=current
        )
    )
    assert inside.status_code == 200
    assert captured["params"] == {"project_id": "p1"}


def test_usage_admin_scoped_to_no_projects_sees_nothing(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    captured: dict[str, object] = {}
    _install_fake_brain_usage(module, captured, monkeypatch)
    current = _usage_account(module, admin=True)
    _scope_usage_admin(current, [])

    asyncio.run(
        module.admin_routes.get_usage_summary(_usage_request("group_by=model"), current=current)
    )

    assert captured["params"] == {"group_by": "model", "project_ids": [""]}


def test_usage_routes_only_forward_endpoint_parameters(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    captured: dict[str, object] = {}
    _install_fake_brain_usage(module, captured, monkeypatch)
    current = _usage_account(module, admin=True)

    asyncio.run(
        module.admin_routes.get_usage_summary(
            _usage_request(
                "group_by=model&limit=5&trace_id=t1&report_timezone=Asia/Taipei"
            ),
            current=current,
        )
    )
    assert captured["params"] == {"group_by": "model"}

    asyncio.run(
        module.admin_routes.get_usage_events(
            _usage_request("limit=5&group_by=user&report_timezone=Asia/Taipei"),
            current=current,
        )
    )
    assert captured["params"] == {"limit": "5"}


def test_usage_timeseries_forwards_timezone_and_preserves_account_scope(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    captured: dict[str, object] = {}
    _install_fake_brain_usage(module, captured, monkeypatch)
    params = {
        "bucket": "day",
        "group_by": "project",
        "limit": "3",
        "report_timezone": "Asia/Taipei",
        "since": "2026-12-31T16:00:00+00:00",
        "until": "2027-01-01T16:00:00+00:00",
        "user_id": "someone-else",
        "project_id": "p1",
    }

    for admin in [True, False]:
        current = _usage_account(module, admin=admin)
        response = asyncio.run(
            module.admin_routes.get_usage_timeseries(
                _usage_request(urlencode({**params, "bogus": "1", "trace_id": "t1"})),
                current=current,
            )
        )

        assert response.status_code == 200
        assert captured["url"] == "http://brain:8100/brain/usage/timeseries"
        assert captured["headers"] == {"X-Internal-Token": "internal-secret"}
        assert captured["params"] == {
            **params,
            "user_id": "someone-else" if admin else current.user.id,
        }


def test_tts_stream_voxcpm_failure_falls_back_to_edge(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    from app.providers.voxcpm_adapter import VoxCPMHTTPError

    async def _failing_voxcpm_stream(req, **_kwargs):
        raise VoxCPMHTTPError(status_code=503, detail="gpu node down")

    def _edge_stream(req):
        async def _gen():
            yield b"edge-mp3"
        return _gen()

    fake_service = types.SimpleNamespace(
        voxcpm_adapter=types.SimpleNamespace(enabled=True, open_stream=_failing_voxcpm_stream),
        edge_adapter=types.SimpleNamespace(enabled=True, synthesize_stream=_edge_stream),
    )
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: fake_service)
    monkeypatch.setattr(
        module.tts_routes,
        "get_tts_config",
        lambda: _make_test_config(document_max_upload_bytes=1024),
    )

    # 另一家台語引擎與 IndexTTS 都沒在跑，才輪到 Edge。
    monkeypatch.setattr(module.tts_routes, "_stream_engine_running", lambda *_: False)

    client, _ = _authenticated_client(module)
    response = client.post("/api/v1/tts/stream", json={"text": "你好", "provider": "voxcpm"})

    # VoxCPM 掛了要往下走 Edge，而不是直接把錯誤丟給前端
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/mpeg")
    assert response.content == b"edge-mp3"


def test_tts_stream_explicit_edge_skips_indextts(monkeypatch):
    """指定 Edge 就用 Edge：先送沒在跑的 IndexTTS 會回 200 空音檔（voice_e2e 2026-10-02）。"""
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)

    async def _indextts_must_not_run(**kwargs):
        raise AssertionError("explicit Edge must not go to IndexTTS")

    def _edge_stream(req):
        async def _gen():
            yield b"edge-mp3"
        return _gen()

    fake_service = types.SimpleNamespace(
        voxcpm_adapter=types.SimpleNamespace(enabled=False),
        edge_adapter=types.SimpleNamespace(enabled=True, synthesize_stream=_edge_stream),
    )
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: fake_service)
    monkeypatch.setattr(module.tts_routes, "_proxy_indextts_stream", _indextts_must_not_run)
    monkeypatch.setattr(
        module.tts_routes,
        "get_tts_config",
        lambda: _make_test_config(document_max_upload_bytes=1024, tts_indextts_url="http://indextts:8011"),
    )
    monkeypatch.setattr("app.auth.voice_access.resolve_tts_voice", lambda *a, **kw: None)

    client, _ = _authenticated_client(module)
    response = client.post(
        "/api/v1/tts/stream",
        json={"text": "你好", "provider": "edge-tts", "voice": "zh-TW-HsiaoChenNeural"},
    )

    assert response.status_code == 200
    assert response.content == b"edge-mp3"


def test_tts_stream_auto_provider_streams_voxcpm_when_indextts_is_absent(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)

    async def _mock_voxcpm_stream(req, **_kwargs):
        async def _gen():
            yield b"wav"
        return _gen()

    fake_service = types.SimpleNamespace(
        voxcpm_adapter=types.SimpleNamespace(enabled=True, open_stream=_mock_voxcpm_stream),
        edge_adapter=types.SimpleNamespace(enabled=False),
    )
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: fake_service)
    monkeypatch.setattr(
        module.tts_routes,
        "get_tts_config",
        lambda: _make_test_config(document_max_upload_bytes=1024, tts_indextts_url=""),
    )

    client, _ = _authenticated_client(module)
    response = client.post("/api/v1/tts/stream", json={"text": "你好"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav; rate=48000"


def test_voxcpm_voice_list_drops_excluded_ids(monkeypatch):
    """上游清單不是我們維護的：黑名單裡的 voice_id 不該出現在選單。"""
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"voices": [
                {"voice_id": "barbet-hung-yi-lee", "label": "李宏毅老師"},
                {"voice_id": "voxcpm2-cosy-young-female-01", "label": "年輕女聲"},
            ]}

    class _Client:
        async def get(self, *args, **kwargs):
            return _Response()

    monkeypatch.setattr(
        "app.providers.voice_catalog._http",
        types.SimpleNamespace(get=lambda: _Client()),
    )
    monkeypatch.setattr(module.admin_routes, "get_tts_config", lambda: types.SimpleNamespace(
        tts_indextts_url="",
        tts_gcp_enabled=False,
        tts_aws_enabled=False,
        tts_gemini_url="",
        tts_voxcpm_url="http://voxcpm.invalid",
        # 預設聲音指定成清單裡有的那一個，這裡只驗黑名單，不讓預設聲音被補進清單。
        tts_voxcpm_default_voice="voxcpm2-cosy-young-female-01",
        tts_voxcpm_excluded_voices=" barbet-hung-yi-lee, ",
        tts_cosyvoice_url="",
        edge_tts_enabled=False,
    ))

    voxcpm = [
        provider for provider in _get_tts_provider_payload(module)
        if provider["id"] == "voxcpm"
    ]
    assert [provider["voices"] for provider in voxcpm] == [
        ["voxcpm2-cosy-young-female-01"],
    ]


def test_asr_preview_returns_the_transcript_and_the_engine_that_answered(monkeypatch):
    """試辨識要走正式對話用的同一條 transcribe()，並回報實際辨識的引擎。

    指定的那家掛掉時是備援答的，回傳要看得出來；指定引擎只影響這一次。
    """
    module, _ = _load_main(monkeypatch)
    seen: dict[str, object] = {}

    async def _transcribe(path, trace_id, preferred=None, prompt="", routes=None, **_):
        seen["trace_id"] = trace_id
        seen["preferred"] = preferred
        seen["routes"] = routes
        return types.SimpleNamespace(
            content_type="audio_transcription", content="今仔日天氣袂䆀", provider="breeze",
        )

    import app.gateway.ingestion_audio as ingestion_audio

    monkeypatch.setattr(ingestion_audio, "transcribe", _transcribe)
    monkeypatch.setattr(
        module, "get_tts_config",
        lambda: _make_test_config(document_max_upload_bytes=1024 * 1024),
    )

    client, _ = _authenticated_client(module)
    response = client.post(
        "/api/v1/asr/preview",
        files={"file": ("preview.webm", _silent_wav(), "audio/webm")},
        data={"provider": "r2t2"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["text"] == "今仔日天氣袂䆀"
    assert body["provider"] == "breeze"
    assert seen["preferred"] == "r2t2"
    # R2T2 照生效的語言分流決定解碼語言，所以分流要一路傳到 transcribe()。
    assert seen["routes"] == body["language_routes"]
    # 操作者要能比較兩家引擎誰快，所以回傳這一次實測到的耗時。
    assert isinstance(body["elapsed_seconds"], (int, float))


def test_asr_preview_refuses_an_unknown_engine(monkeypatch):
    module, _ = _load_main(monkeypatch)
    client, _ = _authenticated_client(module)
    response = client.post(
        "/api/v1/asr/preview",
        files={"file": ("preview.webm", b"x", "audio/webm")},
        data={"provider": "browser"},
    )
    assert response.status_code == 422


def test_asr_engines_lists_only_configured_engines(monkeypatch):
    """沒設定的引擎（例如停機的小米）不該出現在試辨識：選了只會被備援接走。"""
    module, _ = _load_main(monkeypatch)
    import app.gateway.ingestion_audio as ingestion_audio

    import app.gateway.asr_stream as asr_stream

    cfg = _make_test_config(
        asr_breeze_url="http://breeze", asr_r2t2_url="http://r2t2", asr_r2t2_dev_url="",
        whisper_api_key="",
        asr_r2t2_stream_url="ws://r2t2", asr_r2t2_secret_key="k",
        asr_r2t2_dev_stream_url="", asr_r2t2_dev_secret_key="",
    )
    monkeypatch.setattr(ingestion_audio, "get_tts_config", lambda: cfg)
    monkeypatch.setattr(asr_stream, "get_tts_config", lambda: cfg)
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    client, _ = _authenticated_client(module)

    response = client.get("/api/v1/asr/engines")

    assert response.status_code == 200
    assert response.json() == {
        "engines": ["breeze", "r2t2", "gemini-live-batch"],
        "stream": ["gemini-live", "r2t2-live"],
    }


def test_the_site_asr_default_endpoints_are_gone(monkeypatch):
    module, _ = _load_main(monkeypatch)
    paths = {getattr(route, "path", "") for route in module.app.routes}
    assert "/api/v1/settings/asr-provider" not in paths
    assert "/api/v1/settings/asr-provider/preview" not in paths


def test_chat_transcribe_is_open_to_ordinary_users(monkeypatch):
    """一般使用者要能在聊天室用語音，後台那個端點限 admin。"""
    module, _ = _load_main(monkeypatch)

    async def _transcribe(
        path, trace_id, preferred=None, prompt="", routes=None,
        *, allowed_providers=None, **_,
    ):
        assert allowed_providers == {"breeze"}
        return types.SimpleNamespace(
            content_type="audio_transcription", content="你好", provider="breeze",
        )

    import app.gateway.ingestion_audio as ingestion_audio

    monkeypatch.setattr(ingestion_audio, "transcribe", _transcribe)
    monkeypatch.setattr(
        module, "get_tts_config",
        lambda: _make_test_config(document_max_upload_bytes=1024 * 1024),
    )

    client, _ = _authenticated_client(module, admin=False)
    response = client.post(
        "/api/v1/asr/transcribe",
        files={"file": ("speech.webm", _silent_wav(), "audio/webm")},
    )

    assert response.status_code == 200
    assert response.json()["text"] == "你好"
    assert response.json()["provider"] == "breeze"


def test_chat_transcribe_rejects_an_ungranted_client_supplied_engine(monkeypatch):
    """單次請求可指定引擎，但仍必須在帳號授權清單內。"""
    module, _ = _load_main(monkeypatch)
    transcribe = AsyncMock()

    import app.gateway.ingestion_audio as ingestion_audio

    monkeypatch.setattr(ingestion_audio, "transcribe", transcribe)
    monkeypatch.setattr(
        module, "get_tts_config",
        lambda: _make_test_config(document_max_upload_bytes=1024 * 1024),
    )

    client, _ = _authenticated_client(module, admin=False)
    response = client.post(
        "/api/v1/asr/transcribe",
        data={"provider": "openai"},
        files={"file": ("speech.webm", _silent_wav(), "audio/webm")},
    )

    assert response.status_code == 403
    transcribe.assert_not_awaited()


def _routed_asr_fixture(monkeypatch, module, routes):
    """Fake transcribe, project routes, glossary and Taiwanese check for the routed ASR paths."""
    seen: dict[str, object] = {}

    async def _transcribe(
        path, trace_id, preferred=None, prompt="", routes=None,
        *, allowed_providers=None, **_,
    ):
        seen.update(preferred=preferred, prompt=prompt, trace_id=trace_id)
        return types.SimpleNamespace(
            content_type="audio_transcription", content="今仔日天氣真好", provider=preferred or "breeze",
        )

    async def _routes(account, project_id, requested):
        seen["project_id"] = project_id
        return routes

    async def _glossary(account, project_id):
        return "沉水泵 DIVA" if project_id else ""

    async def _detect(path, *, project_id=""):
        return module.asr_routes.language_routes_mod.LanguageCheck("nan", "nan", 812)

    import app.gateway.ingestion_audio as ingestion_audio

    monkeypatch.setattr(ingestion_audio, "transcribe", _transcribe)
    monkeypatch.setattr(module.asr_routes.language_routes_mod, "effective_routes", _routes)
    monkeypatch.setattr(module.asr_routes.language_routes_mod, "detect_taiwanese", _detect)
    monkeypatch.setattr(module.asr_routes.asr_glossary_mod, "project_asr_prompt", _glossary)
    monkeypatch.setattr(
        module.asr_routes, "get_tts_config",
        lambda: _make_test_config(document_max_upload_bytes=1024 * 1024),
    )
    return seen


def test_asr_preview_with_a_project_uses_its_glossary_and_taiwanese_check(monkeypatch):
    """後台試辨識帶了專案就跟正式對話一樣套詞表、聽台語，但引擎照操作者選的跑。"""
    module, _ = _load_main(monkeypatch)
    seen = _routed_asr_fixture(monkeypatch, module, ["zh", "nan"])
    client, _ = _authenticated_client(module)
    response = client.post(
        "/api/v1/asr/preview",
        files={"file": ("preview.wav", _silent_wav(), "audio/wav")},
        data={"provider": "r2t2", "project_id": "p1", "language_routes": "zh,nan"},
    )

    assert response.status_code == 200
    body = response.json()
    # 選了 R2T2 就用 R2T2，不像正式對話一樣換成 Breeze：才比得出各家聽台語的差別。
    assert seen["preferred"] == "r2t2"
    assert seen["prompt"] == "沉水泵 DIVA"
    assert seen["project_id"] == "p1"
    assert body["glossary"] == "沉水泵 DIVA"
    assert body["language"] == "nan"
    assert body["language_check"] == {"result": "nan", "ms": 812}
    assert body["language_routes"] == ["zh", "nan"]


def test_chat_transcribe_still_switches_to_breeze_on_the_taiwanese_route(monkeypatch):
    module, _ = _load_main(monkeypatch)
    seen = _routed_asr_fixture(monkeypatch, module, ["zh", "nan"])
    client, _ = _authenticated_client(module, admin=False)
    response = client.post(
        "/api/v1/asr/transcribe",
        files={"file": ("speech.wav", _silent_wav(), "audio/wav")},
        data={"project_id": "p1"},
    )

    assert response.status_code == 200
    assert seen["preferred"] == "breeze"
    assert response.json()["language"] == "nan"


def test_asr_preview_rejects_a_clip_over_the_upload_limit(monkeypatch):
    module, _ = _load_main(monkeypatch)
    monkeypatch.setattr(
        module.asr_routes, "get_tts_config",
        lambda: _make_test_config(asr_max_upload_bytes=8),
    )

    client, _ = _authenticated_client(module)
    response = client.post(
        "/api/v1/asr/preview",
        files={"file": ("preview.webm", b"x" * 64, "audio/webm")},
    )

    assert response.status_code == 413


def _asr_cfg_with_real_probe(monkeypatch, module, **overrides):
    import app.gateway.ingestion_audio as ingestion_audio

    transcribe = AsyncMock()
    monkeypatch.setattr(ingestion_audio, "transcribe", transcribe)
    monkeypatch.setattr(
        module.asr_routes, "get_tts_config",
        lambda: _make_test_config(**overrides),
    )
    return transcribe


@pytest.mark.parametrize("path", ["/api/v1/asr/preview", "/api/v1/asr/transcribe"])
def test_asr_rejects_content_ffprobe_cannot_read_before_any_engine(monkeypatch, path):
    module, _ = _load_main(monkeypatch)
    transcribe = _asr_cfg_with_real_probe(monkeypatch, module)
    client, _ = _authenticated_client(module)
    response = client.post(
        path,
        files={"file": ("speech.wav", b"definitely not audio" * 4, "audio/wav")},
    )

    assert response.status_code == 415
    assert response.json()["detail"]
    transcribe.assert_not_awaited()


@pytest.mark.parametrize("path", ["/api/v1/asr/preview", "/api/v1/asr/transcribe"])
def test_asr_rejects_clips_longer_than_the_limit_before_any_engine(monkeypatch, path):
    module, _ = _load_main(monkeypatch)
    # 0.2 秒的真 WAV，對 0.1 秒的上限來說太長。
    transcribe = _asr_cfg_with_real_probe(monkeypatch, module, asr_max_duration_seconds=0.1)
    client, _ = _authenticated_client(module)
    response = client.post(
        path,
        files={"file": ("speech.wav", _silent_wav(seconds=0.2), "audio/wav")},
    )

    assert response.status_code == 413
    assert "長度" in response.json()["detail"]
    transcribe.assert_not_awaited()


def _flat_routes(routes):
    # FastAPI 0.142 起 include_router 的路由包在 _IncludedRouter 裡，app.routes 不再攤平。
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from _flat_routes(included.routes)
        else:
            yield route


def test_session_backup_routes_are_root_only(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    from app.auth.dependencies import require_root

    routes = {
        (route.path, method): route
        for route in _flat_routes(module.app.routes)
        if getattr(route, "path", "") == "/api/v1/backups/sessions"
        for method in route.methods
    }
    assert set(routes) == {("/api/v1/backups/sessions", "GET"), ("/api/v1/backups/sessions", "POST")}
    for route in routes.values():
        assert require_root in [dep.call for dep in route.dependant.dependencies]


def test_session_backup_forwards_dry_run_to_brain(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"backup_id": "x", "dry_run": True}

    class FakeAsyncClient:
        async def request(self, method, url, json=None, headers=None, timeout=None):
            captured.update(method=method, url=url, json=json, headers=dict(headers or {}))
            return FakeResponse()

    class FakeClient:
        def get(self):
            return FakeAsyncClient()

    monkeypatch.setattr(module.admin_routes, "_health_http", FakeClient())
    monkeypatch.setattr(
        module.admin_routes,
        "get_tts_config",
        lambda: types.SimpleNamespace(brain_url="http://brain:8100/", gateway_internal_token="internal-secret"),
    )

    async def body():
        return {"type": "http.request", "body": b'{"dry_run": true, "extra": 1}'}

    request = Request({"type": "http", "method": "POST", "path": "/api/v1/backups/sessions", "headers": []}, body)
    response = asyncio.run(module.admin_routes.post_session_backup(request, _root=None))

    assert response.status_code == 200
    assert captured == {
        "method": "POST",
        "url": "http://brain:8100/brain/backups/sessions",
        "json": {"dry_run": True},
        "headers": {"X-Internal-Token": "internal-secret"},
    }


def test_asr_uses_breeze_and_reports_taiwanese_when_route_is_on(monkeypatch, tmp_path):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024 * 1024)
    import app.gateway.ingestion_audio as ingestion_audio

    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.models import ResourceType
    from app.auth.runtime import get_auth_runtime

    calls: dict[str, object] = {}

    async def fake_transcribe(
        path, trace_id, preferred=None, prompt="", routes=None,
        *, allowed_providers=None, **_,
    ):
        calls["preferred"] = preferred
        calls["prompt"] = prompt
        calls["allowed_providers"] = allowed_providers
        return types.SimpleNamespace(content="我現在頭很痛", provider="breeze")

    async def fake_routes(current, project_id, requested):
        calls["routes_args"] = (project_id, requested)
        return ["zh", "nan"]

    async def fake_detect(path, *, project_id=""):
        return module.asr_routes.language_routes_mod.LanguageCheck("nan", "nan", 1234)

    async def fake_prompt(current, project_id):
        calls["prompt_project"] = project_id
        return "沉水泵、污泥泵"

    monkeypatch.setattr(ingestion_audio, "transcribe", fake_transcribe)
    monkeypatch.setattr(module.asr_routes.language_routes_mod, "effective_routes", fake_routes)
    monkeypatch.setattr(module.asr_routes.language_routes_mod, "detect_taiwanese", fake_detect)
    monkeypatch.setattr(module.asr_routes.asr_glossary_mod, "project_asr_prompt", fake_prompt)

    from starlette.datastructures import UploadFile

    upload = UploadFile(filename="clip.wav", file=__import__("io").BytesIO(_silent_wav()))
    runtime = get_auth_runtime()
    user = runtime.users.create_root(username="ai360", password_hash="unused")
    for engine in ("r2t2", "breeze"):
        runtime.resources.upsert_system_resource(
            resource_type=ResourceType.ASR_ENGINE, resource_id=engine,
        )
    runtime.account_access.set_asr_provider(user.id, "r2t2")
    account = CurrentAccount(user=user, transport=AuthTransport.BEARER)
    response = asyncio.run(module.asr_routes.transcribe_for_account(
        account=account, file=upload, project_id="proj-hospital",
        language_routes="zh,nan", runtime=runtime,
    ))

    body = json.loads(response.body)
    assert calls["preferred"] == "breeze"
    assert calls["allowed_providers"] == {"breeze", "r2t2"}
    # 專案詞表帶給 Breeze 當前文。
    assert calls["prompt"] == "沉水泵、污泥泵" and calls["prompt_project"] == "proj-hospital"
    assert calls["routes_args"] == ("proj-hospital", ["zh", "nan"])
    assert body["language"] == "nan" and body["provider"] == "breeze"
    assert body["language_routes"] == ["zh", "nan"]
    assert body["language_check"] == {"result": "nan", "ms": 1234}


def test_taiwanese_only_route_uses_the_taiwanese_engine_without_a_check(monkeypatch):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    calls = {}

    import app.gateway.ingestion_audio as ingestion_audio
    from app.auth.dependencies import AuthTransport, CurrentAccount
    from app.auth.models import ResourceType
    from app.auth.runtime import get_auth_runtime

    async def fake_transcribe(path, trace_id, preferred="", **kwargs):
        calls["preferred"] = preferred
        return types.SimpleNamespace(content="你好", provider="breeze")

    async def fake_routes(current, project_id, requested):
        return ["nan"]

    async def fake_detect(path, *, project_id=""):
        raise AssertionError("只有台語時不該判斷語言")

    async def fake_prompt(current, project_id):
        return ""

    monkeypatch.setattr(ingestion_audio, "transcribe", fake_transcribe)
    monkeypatch.setattr(module.asr_routes.language_routes_mod, "effective_routes", fake_routes)
    monkeypatch.setattr(module.asr_routes.language_routes_mod, "detect_taiwanese", fake_detect)
    monkeypatch.setattr(module.asr_routes.asr_glossary_mod, "project_asr_prompt", fake_prompt)

    from starlette.datastructures import UploadFile

    upload = UploadFile(filename="clip.wav", file=__import__("io").BytesIO(_silent_wav()))
    runtime = get_auth_runtime()
    user = runtime.users.create_root(username="ai360", password_hash="unused")
    for engine in ("r2t2", "breeze"):
        runtime.resources.upsert_system_resource(
            resource_type=ResourceType.ASR_ENGINE, resource_id=engine,
        )
    runtime.account_access.set_asr_provider(user.id, "r2t2")
    account = CurrentAccount(user=user, transport=AuthTransport.BEARER)
    response = asyncio.run(module.asr_routes.transcribe_for_account(
        account=account, file=upload, project_id="proj-hospital",
        language_routes="nan", runtime=runtime,
    ))

    body = json.loads(response.body)
    assert calls["preferred"] == "breeze"
    assert body["language"] == "nan"
    assert body["language_check"] is None


def test_tts_stream_switches_to_voxcpm_before_voice_authorization(monkeypatch):
    """台語分流：原本是別家就改 VoxCPM，而且不能先被帳號的聲音授權擋掉。"""
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)

    async def fake_routes(current, project_id, requested):
        return ["zh", "nan"]

    def must_not_authorize(*_a, **_kw):
        raise AssertionError("voice authorization should be skipped when switching to VoxCPM")

    opened: dict[str, object] = {}

    class FakeVox:
        enabled = True

        async def open_stream(self, request, **_kwargs):
            opened["voice"] = request.voice_hint
            opened["locale"] = request.locale

            async def _gen():
                yield b"RIFF"
            return _gen()

    monkeypatch.setattr(module.tts_routes.language_routes_mod, "effective_routes", fake_routes)
    monkeypatch.setattr("app.auth.voice_access.resolve_tts_voice", must_not_authorize)
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: types.SimpleNamespace(
        voxcpm_adapter=FakeVox(), cosyvoice_adapter=types.SimpleNamespace(enabled=False),
    ))
    monkeypatch.setattr(module.tts_routes, "record_usage_event", lambda **kw: None)
    monkeypatch.setattr(module.tts_routes, "usage_scope_for", lambda *a, **kw: {})

    body = module.tts_routes.TtsStreamRequest(
        text="你好", provider="gemini-tts", voice="Kore", project_id="p",
        language_routes="zh,nan", speech_language="nan",
    )
    current = types.SimpleNamespace(user=types.SimpleNamespace(id="u1"), embed_key=None)
    response = asyncio.run(module.tts_routes.tts_stream_endpoint(body, current=current))

    assert response.status_code == 200
    assert opened["voice"] == ""
    assert opened["locale"] == "nan"
    # VoxCPM 不再打遠端正規化，台語原文直接送（也就不會被轉成簡體）。
    assert "simplified" not in opened

    # 打字、快速問答、講華語沒有 speech_language：照使用者選的 TTS，走一般授權。
    authorized: list[str] = []

    def record_authorization(*_a, requested_provider, **_kw):
        authorized.append(requested_provider)
        return None

    monkeypatch.setattr("app.auth.voice_access.resolve_tts_voice", record_authorization)
    typed = module.tts_routes.TtsStreamRequest(
        text="你好", provider="voxcpm", voice="", project_id="p", language_routes="zh,nan",
    )
    asyncio.run(module.tts_routes.tts_stream_endpoint(typed, current=current))
    gemini = module.tts_routes.TtsStreamRequest(
        text="你好", provider="gemini-tts", voice="Kore", project_id="p", language_routes="zh,nan",
    )
    try:
        asyncio.run(module.tts_routes.tts_stream_endpoint(gemini, current=current))
    except Exception:
        pass  # 假服務沒有 gemini adapter；只看有沒有被換掉
    assert authorized == ["voxcpm", "gemini-tts"]


def _turn_payload(**overrides):
    payload = {
        "turn_id": "t-1",
        "input": "voice",
        "outcome": "played",
        "started_at": "2026-09-29T04:00:00.000Z",
        "marks_ms": {"speech_start": 0, "speech_end": 1800, "asr_done": 3100, "playback_start": 7400},
        "durations_ms": {"asr": 1300, "total": 5600},
        "project_id": "proj-x",
        "asr_engine": "breeze",
        "tts_provider": "voxcpm",
    }
    payload.update(overrides)
    return payload


def test_turn_timing_is_appended_as_one_json_line(monkeypatch, tmp_path):
    """整個流程多久要能從 log 撈：每輪一行 JSON，寫在部署重建也不會消失的地方。"""
    module, _ = _load_main(monkeypatch)
    log = tmp_path / "turn_timing.jsonl"
    monkeypatch.setenv("TURN_TIMING_LOG", str(log))
    client, _ = _authenticated_client(module, admin=False)

    assert client.post("/api/v1/metrics/turn", json=_turn_payload()).status_code == 204
    assert client.post("/api/v1/metrics/turn", json=_turn_payload(turn_id="t-2")).status_code == 204

    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [line["turn_id"] for line in lines] == ["t-1", "t-2"]
    assert lines[0]["username"] == "test-user"
    assert lines[0]["durations_ms"]["total"] == 5600
    assert "received_at" in lines[0]


def test_turn_timing_accepts_a_merged_turn(monkeypatch, tmp_path):
    """思考中補一句時，前台把前一輪記成 merged（不是失敗）。"""
    module, _ = _load_main(monkeypatch)
    log = tmp_path / "turn_timing.jsonl"
    monkeypatch.setenv("TURN_TIMING_LOG", str(log))
    client, _ = _authenticated_client(module, admin=False)

    response = client.post("/api/v1/metrics/turn", json=_turn_payload(outcome="merged"))

    assert response.status_code == 204
    assert json.loads(log.read_text(encoding="utf-8"))["outcome"] == "merged"


def test_turn_timing_accepts_the_first_streamed_sentence(monkeypatch, tmp_path):
    """逐句串流的文字模式從第一句開始合成，前台另記 first_sentence。"""
    module, _ = _load_main(monkeypatch)
    log = tmp_path / "turn_timing.jsonl"
    monkeypatch.setenv("TURN_TIMING_LOG", str(log))
    client, _ = _authenticated_client(module, admin=False)

    marks = {"sent": 0, "first_sentence": 650, "tts_start": 650, "first_audio": 1900, "playback_start": 1950}
    response = client.post(
        "/api/v1/metrics/turn", json=_turn_payload(input="text", marks_ms=marks),
    )

    assert response.status_code == 204
    assert json.loads(log.read_text(encoding="utf-8"))["marks_ms"]["first_sentence"] == 650


def test_turn_timing_rejects_unknown_marks(monkeypatch, tmp_path):
    module, _ = _load_main(monkeypatch)
    monkeypatch.setenv("TURN_TIMING_LOG", str(tmp_path / "turn_timing.jsonl"))
    client, _ = _authenticated_client(module, admin=False)

    response = client.post(
        "/api/v1/metrics/turn", json=_turn_payload(marks_ms={"whatever": 1}),
    )
    assert response.status_code == 422
    assert not (tmp_path / "turn_timing.jsonl").exists()


def test_turn_timing_needs_a_signed_in_account(monkeypatch):
    module, _ = _load_main(monkeypatch)
    from fastapi.testclient import TestClient

    assert TestClient(module.app).post("/api/v1/metrics/turn", json=_turn_payload()).status_code == 401


def _client_video_state():
    return {
        "paused": True,
        "ready_state": 2,
        "network_state": 1,
        "current_time": 0.25,
        "error_code": None,
    }


def _client_event_payload(**overrides):
    return {
        "event": "autoplay_blocked",
        "page_id": "page-1",
        "at": "2026-11-27T04:00:00.000Z",
        "failure_type": "video_blocked",
        "detail": "瀏覽器拒絕自動播放",
        "video": _client_video_state(),
        "raf_fps": 30,
        "browser": "ios_safari",
        **overrides,
    }


def test_client_event_writes_one_authenticated_json_line(monkeypatch, tmp_path):
    from app.auth.runtime import get_auth_runtime

    module, _ = _load_main(monkeypatch)
    log = tmp_path / "client_events.jsonl"
    monkeypatch.setenv("CLIENT_EVENT_LOG", str(log))
    client, _ = _authenticated_client(module, admin=False)
    user = get_auth_runtime().users.get_by_username("test-user")
    payload = _client_event_payload()

    response = client.post("/api/v1/metrics/client-event", json=payload)

    assert response.status_code == 204
    assert response.content == b""
    [line] = log.read_text(encoding="utf-8").splitlines()
    record = json.loads(line)
    assert record["user_id"] == user.id
    assert record["username"] == "test-user"
    assert record["received_at"]
    assert {key: record[key] for key in payload} == payload


@pytest.mark.parametrize(
    "overrides",
    [
        {"user_id": "spoofed"},
        {"event": "unknown_event"},
        {"video": {**_client_video_state(), "ready_state": 5}},
        {"raf_fps": 241},
    ],
)
def test_client_event_rejects_invalid_payload(monkeypatch, tmp_path, overrides):
    module, _ = _load_main(monkeypatch)
    log = tmp_path / "client_events.jsonl"
    monkeypatch.setenv("CLIENT_EVENT_LOG", str(log))
    client, _ = _authenticated_client(module, admin=False)

    response = client.post(
        "/api/v1/metrics/client-event", json=_client_event_payload(**overrides)
    )

    assert response.status_code == 422
    assert not log.exists()


def test_client_event_needs_a_signed_in_account(monkeypatch, tmp_path):
    module, _ = _load_main(monkeypatch)
    log = tmp_path / "client_events.jsonl"
    monkeypatch.setenv("CLIENT_EVENT_LOG", str(log))
    response = TestClient(module.app).post(
        "/api/v1/metrics/client-event", json=_client_event_payload()
    )
    assert response.status_code == 401
    assert not log.exists()


def test_client_event_log_write_failure_still_returns_204(monkeypatch, tmp_path, caplog):
    module, _ = _load_main(monkeypatch)
    monkeypatch.setenv("CLIENT_EVENT_LOG", str(tmp_path))
    client, _ = _authenticated_client(module, admin=False)

    assert client.post("/api/v1/metrics/client-event", json=_client_event_payload()).status_code == 204
    assert "client_event_write_failed" in caplog.text


def test_turn_timing_accepts_old_payloads_and_optional_client_state(monkeypatch, tmp_path):
    module, _ = _load_main(monkeypatch)
    log = tmp_path / "turn_timing.jsonl"
    monkeypatch.setenv("TURN_TIMING_LOG", str(log))
    client, _ = _authenticated_client(module, admin=False)
    state = {"user_activated": True, "raf_fps": None, "video": _client_video_state()}

    assert client.post("/api/v1/metrics/turn", json=_turn_payload()).status_code == 204
    assert client.post("/api/v1/metrics/turn", json=_turn_payload(client=state)).status_code == 204

    old, new = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert old["client"] is None
    assert new["client"] == {**state, "failure_type": ""}


# --- /tts/stream format=pcm16k ----------------------------------------------

PCM16K = "audio/l16;rate=16000;channels=1"


def _pcm16k_client(monkeypatch, service, **config):
    module, _ = _load_main(monkeypatch, max_upload_bytes=1024)
    monkeypatch.setattr(module.tts_routes, "_get_service", lambda: service)
    monkeypatch.setattr(
        module.tts_routes,
        "get_tts_config",
        lambda: _make_test_config(document_max_upload_bytes=1024, **config),
    )
    monkeypatch.setattr("app.auth.voice_access.resolve_tts_voice", lambda *a, **kw: None)
    client, _ = _authenticated_client(module)
    return module, client


def _gemini_service(chunks):
    async def _open_stream(request, **_kwargs):
        async def _gen():
            for chunk in chunks:
                yield chunk
        return _gen()

    return types.SimpleNamespace(
        gemini_adapter=types.SimpleNamespace(
            enabled=True, enabled_for=lambda request: True, open_stream=_open_stream,
        ),
        voxcpm_adapter=types.SimpleNamespace(enabled=False),
        edge_adapter=types.SimpleNamespace(enabled=False),
    )


def _wav_bytes(pcm: bytes, rate: int, data_size: int | None = None) -> bytes:
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    size = len(pcm) if data_size is None else data_size
    body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", size) + pcm
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _tiny_mp3() -> bytes:
    return subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=0.5:sample_rate=24000",
            "-ac", "1", "-f", "mp3", "pipe:1",
        ],
        check=True,
        capture_output=True,
    ).stdout


def test_tts_stream_pcm16k_resamples_gemini_pcm(monkeypatch):
    raw = b"\x10\x00" * 2400  # 0.1 s of 24 kHz
    _, client = _pcm16k_client(
        monkeypatch, _gemini_service([raw[:1], raw[1:777], raw[777:]]), tts_indextts_url="",
    )
    response = client.post(
        "/api/v1/tts/stream",
        json={"text": "你好", "provider": "gemini-tts", "voice": "Kore", "format": "pcm16k"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == PCM16K
    assert len(response.content) == 1600 * 2


def test_tts_stream_default_format_keeps_gemini_bytes(monkeypatch):
    raw = b"\x10\x00\x20" * 100
    _, client = _pcm16k_client(monkeypatch, _gemini_service([raw]), tts_indextts_url="")
    response = client.post(
        "/api/v1/tts/stream",
        json={"text": "你好", "provider": "gemini-tts", "voice": "Kore"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/l16;rate=24000;channels=1"
    assert response.content == raw


def test_tts_stream_pcm16k_strips_voxcpm_wav_header(monkeypatch):
    wav = _wav_bytes(b"\x00\x01" * 4800, 48000, data_size=0xFFFFFFFF)

    async def _open_stream(request, **_kwargs):
        async def _gen():
            yield wav[:44]
            yield wav[44:1001]
            yield wav[1001:]
        return _gen()

    service = types.SimpleNamespace(
        voxcpm_adapter=types.SimpleNamespace(enabled=True, open_stream=_open_stream),
        edge_adapter=types.SimpleNamespace(enabled=False),
    )
    _, client = _pcm16k_client(monkeypatch, service)
    response = client.post(
        "/api/v1/tts/stream", json={"text": "你好", "provider": "voxcpm", "format": "pcm16k"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == PCM16K
    assert len(response.content) == 1600 * 2
    assert b"RIFF" not in response.content


def test_tts_stream_pcm16k_converts_indextts_proxy(monkeypatch):
    from fastapi.responses import StreamingResponse

    wav = _wav_bytes(b"\x00\x01" * 1600, 16000)

    async def _proxy(**kwargs):
        async def _gen():
            yield wav
        return StreamingResponse(_gen(), media_type="audio/wav")

    module, client = _pcm16k_client(
        monkeypatch, types.SimpleNamespace(voxcpm_adapter=types.SimpleNamespace(enabled=False)),
    )
    monkeypatch.setattr(module.tts_routes, "_proxy_indextts_stream", _proxy)
    response = client.post(
        "/api/v1/tts/stream", json={"text": "你好", "character": "hayley", "format": "pcm16k"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == PCM16K
    assert response.content == b"\x00\x01" * 1600


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed on this host")
def test_tts_stream_pcm16k_decodes_edge_and_cosyvoice_mp3(monkeypatch):
    mp3 = _tiny_mp3()

    def _edge_stream(request):
        async def _gen():
            yield mp3[:100]
            yield mp3[100:]
        return _gen()

    class Service:
        voxcpm_adapter = types.SimpleNamespace(enabled=False)
        cosyvoice_adapter = types.SimpleNamespace(enabled=False)
        edge_adapter = types.SimpleNamespace(enabled=True, synthesize_stream=_edge_stream)

        def synthesize(self, request, provider="", edge_fallback_voice="", partners=(), order=()):
            return types.SimpleNamespace(
                result=types.SimpleNamespace(audio_bytes=mp3, content_type="audio/mpeg", provider="cosyvoice"),
                fallback=False,
                fallback_reason="",
            )

    _, client = _pcm16k_client(monkeypatch, Service(), tts_indextts_url="")
    for provider in ("edge-tts", "cosyvoice"):
        response = client.post(
            "/api/v1/tts/stream",
            json={"text": "你好", "provider": provider, "format": "pcm16k"},
        )
        assert response.status_code == 200, provider
        assert response.headers["content-type"] == PCM16K
        # 0.5 s 的 MP3 解成 16 kHz，加上編碼器頭尾 padding。
        assert 7500 * 2 <= len(response.content) <= 9500 * 2


def test_tts_stream_rejects_unknown_format(monkeypatch):
    _, client = _pcm16k_client(monkeypatch, _gemini_service([b""]))
    response = client.post(
        "/api/v1/tts/stream", json={"text": "你好", "format": "pcm24k"},
    )
    assert response.status_code == 422


def _capture_speech_requests(monkeypatch, module):
    captured = []
    plan = module.tts_routes.VoicePlan(
        provider="voxcpm", voice="", character="", partners=(),
    )
    monkeypatch.setattr(module.tts_routes, "plan_tts_voice", AsyncMock(return_value=plan))

    def synthesize(request, **kwargs):
        captured.append(request)
        return types.SimpleNamespace(
            result=types.SimpleNamespace(
                audio_bytes=b"audio", content_type="audio/mpeg",
                provider="voxcpm", latency_ms=1,
            ),
            fallback=False,
            fallback_reason="",
        )

    monkeypatch.setattr(
        module.tts_routes, "_get_service", lambda: types.SimpleNamespace(synthesize=synthesize),
    )
    return captured


def test_admin_preview_passes_the_chosen_voxcpm_model(monkeypatch):
    module, _ = _load_main(monkeypatch)
    captured = _capture_speech_requests(monkeypatch, module)
    client, _ = _authenticated_client(module)

    response = client.post("/v1/audio/speech", json={
        "input": "你好", "provider": "voxcpm", "model_id": "lora::vh387-hayley-mix",
    })

    assert response.status_code == 200
    assert captured[0].model_id == "lora::vh387-hayley-mix"


@pytest.mark.parametrize("body,status", [
    ({"provider": "voxcpm", "model_id": "lora::a b"}, 422),
    ({"provider": "voxcpm", "model_id": "../etc"}, 422),
    ({"provider": "cosyvoice", "model_id": "lora::vh387-hayley-mix"}, 422),
])
def test_speech_rejects_invalid_model_ids(monkeypatch, body, status):
    module, _ = _load_main(monkeypatch)
    captured = _capture_speech_requests(monkeypatch, module)
    client, _ = _authenticated_client(module)

    response = client.post("/v1/audio/speech", json={"input": "你好", **body})

    assert response.status_code == status
    assert captured == []


def test_only_administrators_can_switch_the_voxcpm_model(monkeypatch):
    module, _ = _load_main(monkeypatch)
    captured = _capture_speech_requests(monkeypatch, module)
    client, _ = _authenticated_client(module, admin=False)

    response = client.post("/v1/audio/speech", json={
        "input": "你好", "provider": "voxcpm", "model_id": "lora::vh387-hayley-mix",
    })

    assert response.status_code == 403
    assert captured == []


def test_voxcpm_model_list_is_for_administrators_only(monkeypatch):
    module, _ = _load_main(monkeypatch)
    models = [{"id": "lora::vh387-hayley-mix", "label": "mix", "kind": "lora", "loaded": False}]
    monkeypatch.setattr(module.admin_routes, "fetch_voxcpm_models", AsyncMock(return_value=models))
    monkeypatch.setattr(
        module.admin_routes, "get_tts_config",
        lambda: types.SimpleNamespace(tts_voxcpm_url="http://vox", tts_voxcpm_api_key="k"),
    )

    user_client, _ = _authenticated_client(module, admin=False)
    assert user_client.get("/api/v1/tts/voxcpm/models").status_code == 403

    admin_client, _ = _authenticated_client(module)
    response = admin_client.get("/api/v1/tts/voxcpm/models")
    assert response.status_code == 200
    assert response.json() == {"models": models}
