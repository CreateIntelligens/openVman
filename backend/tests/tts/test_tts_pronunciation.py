import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import tts_pronunciation as pronunciation
from app.auth.models import AccountRole
from app.config import TTSRouterConfig
from app.providers.base import NormalizedTTSResult
from app.routes import tts

_ENTRIES = [("哺乳", "póo-lóo"), ("哺乳室", "tshī-ling-sik")]


@pytest.mark.parametrize(
    ("text", "entries", "expected"),
    [
        ("找哺乳", _ENTRIES[:1], "找{哺乳|póo-lóo}"),
        ("哺乳室", _ENTRIES, "{哺乳室|tshī-ling-sik}"),
        ("{哺乳室}｛哺乳室｜a｝哺乳", _ENTRIES, "{哺乳室}｛哺乳室｜a｝{哺乳|póo-lóo}"),
        ("哺乳室和哺乳室", _ENTRIES, "{哺乳室|tshī-ling-sik}和{哺乳室|tshī-ling-sik}"),
        ("｛{哺乳}哺乳｝{哺乳室|tshī-ling-sik}", _ENTRIES, "｛{哺乳}哺乳｝{哺乳室|tshī-ling-sik}"),
        ("哺乳室{哺乳}", [], "哺乳室{哺乳}"),
    ],
)
def test_apply_pronunciation(text, entries, expected):
    assert pronunciation.apply_pronunciation(text, entries) == expected


@pytest.fixture
def brain(monkeypatch):
    cfg = TTSRouterConfig(
        _env_file=None,
        brain_chat_url="http://brain-chat.invalid/",
        gateway_internal_token="mock-token",
    )
    clock = [10.0]
    monkeypatch.setattr(pronunciation, "monotonic", lambda: clock[0])
    monkeypatch.setattr(pronunciation, "_cache", {})
    calls = []
    state = SimpleNamespace(calls=calls, clock=clock, version="a" * 12, offline=False)
    sync_client, async_client = httpx.Client, httpx.AsyncClient

    def handle(request):
        calls.append(request)
        assert request.url.host == "brain-chat.invalid"
        assert request.url.path == "/brain/internal/tts-pronunciation"
        assert request.headers["X-Internal-Token"] == "mock-token"
        assert set(request.extensions["timeout"].values()) == {0.8}
        if state.offline:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(200, json={
            "entries": [{"word": "哺乳室", "lomaji": "tshī-ling-sik"}],
            "version": state.version,
        })

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "Client", lambda **kw: sync_client(transport=transport, **kw))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(transport=transport, **kw))
    return cfg, state


@pytest.mark.asyncio
async def test_sync_and_async_share_a_project_cache_for_60_seconds(brain):
    cfg, state = brain
    first = pronunciation.project_pronunciation("p", cfg)
    assert first.entries == (("哺乳室", "tshī-ling-sik"),)
    state.version = "b" * 12
    state.clock[0] += 59
    assert await pronunciation.project_pronunciation_async("p", cfg) == first
    assert (await pronunciation.project_pronunciation_async("other", cfg)).version == state.version
    state.clock[0] += 1
    assert (await pronunciation.project_pronunciation_async("p", cfg)).version == state.version
    assert [request.url.params["project_id"] for request in state.calls] == ["p", "other", "p"]


@pytest.mark.asyncio
async def test_brain_failure_returns_empty_table_and_can_retry(brain):
    cfg, state = brain
    state.offline = True
    sync = pronunciation.project_pronunciation("p", cfg)
    asynchronous = await pronunciation.project_pronunciation_async("p", cfg)
    assert sync == asynchronous == pronunciation.PronunciationTable()
    state.offline = False
    assert pronunciation.project_pronunciation("p", cfg).entries


@pytest.mark.asyncio
async def test_audio_cache_uses_same_pronunciation_version_as_synthesis(monkeypatch):
    cfg = TTSRouterConfig(_env_file=None, tts_cache_enabled=True, tts_voxcpm_url="http://vox.invalid")
    voice_plan = tts.VoicePlan("cosyvoice", "voice", "", (("voxcpm", "voice"),))
    store = {}
    lookups = []
    snapshots = []

    async def cache_get(key):
        lookups.append(key)
        return store.get(key)

    async def cache_put(key, entry, _ttl):
        store[key] = entry

    def synthesize(request, **_kwargs):
        snapshots.append(request.pronunciation)
        assert request.text == "哺乳室"
        return SimpleNamespace(result=NormalizedTTSResult(
            audio_bytes=b"mp3", content_type="audio/mpeg", sample_rate=48000,
            provider="voxcpm", route_kind="provider", route_target="voxcpm", latency_ms=1,
        ), fallback=False)

    first = pronunciation.PronunciationTable(tuple(_ENTRIES), "a" * 12)
    second = pronunciation.PronunciationTable(tuple(_ENTRIES), "b" * 12)
    voice = AsyncMock(return_value=voice_plan)
    load = AsyncMock(side_effect=[first, first, second, pronunciation.PronunciationTable()])
    monkeypatch.setattr(tts, "get_tts_config", lambda: cfg)
    monkeypatch.setattr(tts, "get_auth_runtime", lambda: None)
    monkeypatch.setattr(tts, "cache_get", cache_get)
    monkeypatch.setattr(tts, "cache_put", cache_put)
    monkeypatch.setattr(tts, "plan_tts_voice", voice)
    monkeypatch.setattr(tts, "spoken_text", AsyncMock(return_value="哺乳室"))
    monkeypatch.setattr(tts, "project_pronunciation_async", load)
    monkeypatch.setattr(tts, "_get_service", lambda: SimpleNamespace(synthesize=synthesize))
    monkeypatch.setattr(tts.voice_policy, "request_policy", lambda *_a: ("p", None))
    monkeypatch.setattr(tts.voice_access, "tts_fallback_voice", lambda *_a, **_kw: None)
    current = SimpleNamespace(embed_key=None, user=SimpleNamespace(id="u1", role=AccountRole.ROOT))
    body = tts.SpeechRequest(input="哺乳室", language="nan")

    for expected in ("false", "true", "false", "false"):
        response = await tts.create_speech(body, current)
        await asyncio.sleep(0)  # cache_put 由背景工作儲存。
        assert response.headers["X-TTS-Cache-Hit"] == expected
    assert lookups[0] == lookups[1] != lookups[2]
    assert len(lookups) == 3
    assert len(store) == 2
    assert snapshots == [first, second, pronunciation.PronunciationTable()]

    voice.return_value = tts.VoicePlan("edge-tts", "voice", "", ())
    await tts.create_speech(tts.SpeechRequest(input="哺乳室"), current)
    assert load.await_count == 4
    assert snapshots[-1] is None
