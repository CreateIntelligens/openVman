"""Tests for project-level TTS spoken override loading, rewriting, and caching."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import tts_pronunciation as pronunciation
from app import tts_spoken_text
from app.auth.models import AccountRole
from app.config import TTSRouterConfig
from app.providers.base import NormalizedTTSResult
from app.routes import tts

_EVAK_ENTRIES = (
    ("EVAK", "Evak"),
    ("RHINO", "Rhino"),
    ("BUFFALO", "Buffalo"),
    ("NEEMO VOX", "Nemo Vox"),
    ("NEEMO", "Nemo"),
    ("Hippo 4P DN", "Hippo four P D N"),
    ("HIPPO DN", "Hippo D N"),
    ("HIPPO", "Hippo"),
    ("STEEL", "Steel"),
    ("SHAARK", "Shark"),
    ("LEOPARD", "Leopard"),
    ("ECO SLIM", "Eco Slim"),
    ("DIVA PRO", "Diva Pro"),
    ("DIVA", "Diva"),
    ("SMART", "Smart"),
    ("5-WAY", "five way"),
    ("FLEX", "Flex"),
    ("EUBM 2~7.5HP", "E U B M two dash seven point five H P"),
    ("EUBM10~20Hp", "E U B M ten dash twenty H P"),
    ("EUB-M", "E U B M"),
    ("EVM", "E V M"),
    ("ECA", "E C A"),
    ("ACM", "A C M"),
    ("DGT", "D G T"),
    ("EG", "E G"),
    ("EUSR", "E U S R"),
    ("EUS", "E U S"),
    ("EUBRV", "E U B R V"),
    ("EUBV", "E U B V"),
    ("EUBRS", "E U B R S"),
    ("EUBRI", "E U B R I"),
    ("EUBR", "E U B R"),
    ("EUBS", "E U B S"),
    ("EUBI", "E U B I"),
    ("EUBL", "E U B L"),
    ("EUBM", "E U B M"),
    ("EUB", "E U B"),
    ("EDW", "E D W"),
    ("ECU", "E C U"),
    ("ECS", "E C S"),
    ("V3P", "V three P"),
    ("V4P", "V four P"),
    ("V4S", "V four S"),
    ("V4DS", "V four D S"),
    ("EGS3DM", "E G S three D M"),
    ("DPI", "D P I"),
    ("DPC", "D P C"),
    ("AKRS", "A K R S"),
    ("AP", "A P"),
    ("MMP", "M M P"),
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("EVAK 的 EUS 與 EUSR", "Evak 的 E U S 與 E U S R"),
        ("50EUS-5.05 與 50EUSR-5.05", "50E U S-5.05 與 50E U S R-5.05"),
        ("EUB/EUBS/EUBI 與 EUBR/EUBRS/EUBRI", "E U B/E U B S/E U B I 與 E U B R/E U B R S/E U B R I"),
        ("EUBM 2~7.5HP 和 EUBM10~20Hp", "E U B M two dash seven point five H P 和 E U B M ten dash twenty H P"),
        ("RHINO、NEEMO VOX、SHAARK、Hippo 4P DN", "Rhino、Nemo Vox、Shark、Hippo four P D N"),
        ("EGS3DM、V4DS、AKRS、AP、5-WAY、MMP", "E G S three D M、V four D S、A K R S、A P、five way、M M P"),
        ("API、APP、CAPACITY、REGULAR、SEGMENT、e.g.、15-WAY、ZEUS", "API、APP、CAPACITY、REGULAR、SEGMENT、e.g.、15-WAY、ZEUS"),
    ],
)
def test_apply_spoken_overrides_evak_and_boundaries(text, expected):
    assert pronunciation.apply_spoken_overrides(text, _EVAK_ENTRIES) == expected


@pytest.mark.asyncio
async def test_spoken_text_gemini_vs_indextts_preserves_overrides(monkeypatch):
    cfg = TTSRouterConfig(_env_file=None, tts_normalize_providers="indextts,indextts-nurse")
    monkeypatch.setattr(tts_spoken_text, "get_tts_config", lambda: cfg)

    calls: list[str] = []

    async def fake_prepare(segment, *, simplified=True, **_kwargs):
        calls.append(segment)
        # 與真正的正規化一致：簡體時連帶轉簡體字。
        return segment.replace("15", "十五").replace("揚", "扬") if simplified else segment

    monkeypatch.setattr(tts_spoken_text, "prepare_tts_text_async", fake_prepare)

    gem = await tts.spoken_text(
        "**EVAK** 的 EUSR 揚程 15 公尺。",
        "gemini-tts",
        taiwanese=False,
        spoken_entries=_EVAK_ENTRIES,
    )
    assert gem == "Evak 的 E U S R 揚程 15 公尺。"
    assert calls == []

    idx = await tts.spoken_text(
        "**EVAK** 的 EUSR 與 EUBM 2~7.5HP 揚程 15 公尺。",
        "indextts",
        taiwanese=False,
        spoken_entries=_EVAK_ENTRIES,
    )
    # 沒有數字的片段走本地正規則（轉簡體）；有數字的片段交給（假的）外部正規化。
    assert idx == "Evak 的 E U S R 与 E U B M two dash seven point five H P 扬程 十五 公尺。"
    assert calls == ["揚程 15 公尺。"]


@pytest.fixture
def spoken_brain(monkeypatch):
    cfg = TTSRouterConfig(
        _env_file=None,
        brain_chat_url="http://brain-chat.invalid/",
        gateway_internal_token="mock-token",
    )
    clock = [10.0]
    monkeypatch.setattr(pronunciation, "monotonic", lambda: clock[0])
    monkeypatch.setattr(pronunciation, "_spoken_cache", {})
    calls = []
    state = SimpleNamespace(calls=calls, clock=clock, version="a" * 12, offline=False)
    async_client = httpx.AsyncClient

    def handle(request):
        calls.append(request)
        assert request.url.host == "brain-chat.invalid"
        assert request.url.path == "/brain/internal/tts-spoken"
        assert request.headers["X-Internal-Token"] == "mock-token"
        if state.offline:
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(200, json={
            "entries": [{"source": "EVAK", "spoken": "Evak"}],
            "version": state.version,
        })

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(transport=transport, **kw))
    return cfg, state


@pytest.mark.asyncio
async def test_project_spoken_async_caches_and_handles_missing_token_or_errors(spoken_brain):
    cfg, state = spoken_brain
    no_token = TTSRouterConfig(_env_file=None, brain_chat_url="http://brain-chat.invalid/")
    assert await pronunciation.project_spoken_async("p", no_token) == pronunciation.PronunciationTable(version="")

    first = await pronunciation.project_spoken_async("p", cfg)
    assert first.entries == (("EVAK", "Evak"),)
    state.version = "b" * 12
    state.clock[0] += 59
    assert await pronunciation.project_spoken_async("p", cfg) == first
    state.clock[0] += 1
    assert (await pronunciation.project_spoken_async("p", cfg)).version == state.version

    state.offline = True
    assert await pronunciation.project_spoken_async("other", cfg) == pronunciation.PronunciationTable()


@pytest.mark.asyncio
async def test_create_speech_and_stream_apply_spoken_and_invalidate_cache(monkeypatch):
    cfg = TTSRouterConfig(_env_file=None, tts_cache_enabled=True, tts_normalize_providers="indextts")
    store = {}
    synthesized_texts: list[str] = []

    async def cache_get(key):
        return store.get(key)

    async def cache_put(key, entry, _ttl):
        store[key] = entry

    async def plan(*_args, **_kwargs):
        return tts.VoicePlan("gemini-tts", "Algieba", "", ())

    def synthesize(request, **_kwargs):
        synthesized_texts.append(request.text)
        return SimpleNamespace(
            result=NormalizedTTSResult(
                audio_bytes=request.text.encode(),
                content_type="audio/wav",
                sample_rate=24000,
                provider="gemini-tts",
                route_kind="provider",
                route_target="gemini-tts",
                latency_ms=1.0,
            ),
            fallback=False,
            fallback_reason="",
        )

    class Service:
        def __init__(self):
            self.gemini_adapter = SimpleNamespace(
                enabled_for=lambda _req: True,
                host="direct",
                open_stream=AsyncMock(side_effect=lambda req: _yield_once(req.text.encode())),
            )

        def synthesize(self, request, **_kwargs):
            return synthesize(request, **_kwargs)

    async def _yield_once(data: bytes):
        yield data

    v1 = pronunciation.PronunciationTable((("EVAK", "Evak"),), "1" * 12)
    v2 = pronunciation.PronunciationTable((("EVAK", "Ee-vak"),), "2" * 12)
    failed = pronunciation.PronunciationTable()
    load_spoken = AsyncMock(side_effect=[v1, v1, v2, failed, failed, v1])

    monkeypatch.setattr(tts, "get_tts_config", lambda: cfg)
    monkeypatch.setattr(tts_spoken_text, "get_tts_config", lambda: cfg)
    monkeypatch.setattr(tts, "get_auth_runtime", lambda: SimpleNamespace())
    monkeypatch.setattr(
        tts, "resolve_gemini_credential",
        lambda *_a, **_k: SimpleNamespace(source="system", credential_id="env", version="1"),
    )
    monkeypatch.setattr(tts, "cache_get", cache_get)
    monkeypatch.setattr(tts, "cache_put", cache_put)
    monkeypatch.setattr(tts, "plan_tts_voice", plan)
    monkeypatch.setattr(tts, "_get_service", lambda: Service())
    monkeypatch.setattr(tts, "project_spoken_async", load_spoken)
    monkeypatch.setattr(tts.voice_policy, "request_policy", lambda *_a: ("proj-evak", None))
    monkeypatch.setattr(tts.voice_access, "tts_fallback_voice", lambda *_a, **_k: None)
    monkeypatch.setattr(tts, "record_usage_event", lambda **_k: None)

    current = SimpleNamespace(
        embed_key=None,
        api_key=None,
        user=SimpleNamespace(id="u1", role=AccountRole.ROOT, username="ai360"),
    )

    resp1 = await tts.create_speech(tts.SpeechRequest(input="EVAK 好用", project_id="proj-evak"), current)
    await __import__("asyncio").sleep(0)
    resp2 = await tts.create_speech(tts.SpeechRequest(input="EVAK 好用", project_id="proj-evak"), current)
    resp3 = await tts.create_speech(tts.SpeechRequest(input="EVAK 好用", project_id="proj-evak"), current)
    resp4 = await tts.create_speech(tts.SpeechRequest(input="EVAK 好用", project_id="proj-evak"), current)
    await __import__("asyncio").sleep(0)
    resp5 = await tts.create_speech(tts.SpeechRequest(input="EVAK 好用", project_id="proj-evak"), current)

    assert resp1.body == b"Evak \xe5\xa5\xbd\xe7\x94\xa8"
    assert resp2.headers["X-TTS-Cache-Hit"] == "true"
    assert resp3.body == b"Ee-vak \xe5\xa5\xbd\xe7\x94\xa8"
    # 查表失敗照原文合成；音檔快取鍵用的是替換後的文字，所以不會污染，也不必停用快取。
    assert resp4.body == b"EVAK \xe5\xa5\xbd\xe7\x94\xa8"
    assert resp5.headers["X-TTS-Cache-Hit"] == "true"
    assert synthesized_texts == ["Evak 好用", "Ee-vak 好用", "EVAK 好用"]

    stream_resp = await tts.tts_stream_endpoint(
        tts.TtsStreamRequest(text="EVAK 串流", project_id="proj-evak"),
        current,
    )
    chunks = [chunk async for chunk in stream_resp.body_iterator]
    assert b"".join(chunks) == b"Evak \xe4\xb8\xb2\xe6\xb5\x81"


@pytest.mark.asyncio
async def test_project_spoken_async_remembers_a_failed_lookup_briefly(spoken_brain):
    cfg, state = spoken_brain
    state.offline = True
    failed = await pronunciation.project_spoken_async("p", cfg)
    assert failed == pronunciation.PronunciationTable()
    requests = len(state.calls)

    # Brain 慢或掛掉時，不能每次合成都再付一次逾時。
    state.clock[0] += 5
    assert await pronunciation.project_spoken_async("p", cfg) == failed
    assert len(state.calls) == requests

    state.clock[0] += 6
    state.offline = False
    assert (await pronunciation.project_spoken_async("p", cfg)).entries == (("EVAK", "Evak"),)
    assert len(state.calls) == requests + 1


@pytest.mark.asyncio
async def test_project_spoken_async_keeps_the_last_good_table_when_brain_fails(spoken_brain):
    cfg, state = spoken_brain
    good = await pronunciation.project_spoken_async("p", cfg)
    assert good.entries == (("EVAK", "Evak"),)

    # 表過期後剛好碰上 Brain 逾時：照原文唸會把型號念錯，沿用上次的表。
    state.clock[0] += 61
    state.offline = True
    assert await pronunciation.project_spoken_async("p", cfg) == good
    requests = len(state.calls)

    # 失敗後不會每次合成都再付一次逾時，短時間後才重試。
    state.clock[0] += 5
    assert await pronunciation.project_spoken_async("p", cfg) == good
    assert len(state.calls) == requests

    state.clock[0] += 6
    state.offline = False
    state.version = "b" * 12
    assert (await pronunciation.project_spoken_async("p", cfg)).version == "b" * 12
    assert len(state.calls) == requests + 1
