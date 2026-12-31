"""The intranet speech API: engine verdicts untouched, nothing kept, no fallback."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import tempfile
import threading
import wave
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException, WebSocket
from fastapi.testclient import TestClient

from app import speech_slots
from app.auth import voice_access
from app.auth.dependencies import authenticate_websocket
from app.auth.models import AccountRole, ResourceType
from app.auth.runtime import get_auth_runtime
from app.gateway import ingestion_audio
from app.providers import voice_catalog
from app.providers.base import NormalizedTTSResult
from app.routes import speech_api
from app.routes import tts as tts_routes
from app.upstream_guard import (
    ASR_BREAKER,
    TTS_BREAKER,
    as_batch_client,
    recent_attempts,
)
from tests.api.test_main import _load_main

BASE = "/api/speech/v1"
ASR = f"{BASE}/audio/transcriptions"
TTS = f"{BASE}/audio/speech"
CLIENT = {"X-Client": "meeting-worker"}
SECRET_TEXT = "董事會決議內容"
SECRET_PROMPT = "機密專案代號"

SUSPECT = {
    "text": f"{SECRET_TEXT} {SECRET_TEXT}", "duration": 1.5, "suspect": True,
    "reasons": ["low_logprob"], "avg_logprob": -1.4, "compression_ratio": 1.1,
}


def _wav(seconds: float = 1.0) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x00" * int(16000 * seconds))
    return buffer.getvalue()


@pytest.fixture
def scratch(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


@pytest.fixture
def api(monkeypatch, scratch):
    """The real app (middleware included) with the service account's key."""
    for name, value in {
        "ASR_BREEZE_URL": "http://breeze.test",
        "TTS_INDEXTTS_URL": "http://indextts.test",
        "TTS_COSYVOICE_URL": "http://cosy.test/v1",
        "TTS_INDEXTTS_DEFAULT_CHARACTER": "hayley",
        "API_KEY_RATE_LIMIT_PER_MINUTE": "3",
    }.items():
        monkeypatch.setenv(name, value)
    module, _ = _load_main(monkeypatch)
    get_auth_runtime.cache_clear()
    runtime = get_auth_runtime()
    root = runtime.users.create_root(username="ai360", password_hash="unused")
    grants = [
        (ResourceType.PROJECT, "p1"),
        (ResourceType.AVATAR_CHARACTER, "a1"),
        (ResourceType.CUSTOM_VOICE, "hayley"),
        (ResourceType.ASR_ENGINE, "breeze"),
    ]
    for resource_type, resource_id in grants:
        runtime.resources.upsert_system_resource(
            resource_type=resource_type, resource_id=resource_id,
            metadata={"provider": "indextts"},
        )

    def key_for(username: str) -> str:
        user = runtime.users.create(
            username=username, password_hash="unused", role=AccountRole.USER,
            created_by=root.id, grants=grants,
            defaults=("p1", "a1", "indextts", "hayley"),
        )
        _, token = runtime.api_keys.create(
            actor_id=root.id, user_id=user.id, label=username,
        )
        return token

    @asynccontextmanager
    async def free_slot(**_):
        yield 0.0

    monkeypatch.setattr(speech_api, "speech_slot", free_slot)
    ASR_BREAKER.reset()
    TTS_BREAKER.reset()
    client = TestClient(module.app)
    client.headers.update({"Authorization": f"Bearer {key_for('intranet-speech')}"})
    client.key_for = key_for
    client.grants = grants

    def regrant(username: str) -> str:
        """The same account name again, now with everything in ``grants``."""
        old = runtime.users.get_by_username(username)
        with runtime.database.connect() as connection:
            connection.execute(
                "UPDATE users SET username=?, username_normalized=? WHERE id=?",
                (f"{username}-old", f"{username}-old", old.id),
            )
            connection.commit()
        return key_for(username)

    client.regrant = regrant
    yield client
    ASR_BREAKER.reset()
    TTS_BREAKER.reset()


@pytest.fixture
def breeze(monkeypatch):
    """Fake Breeze over the real HTTP client; ``replies`` are payloads or exceptions."""
    calls: list[httpx.Request] = []
    state = {"reply": SUSPECT, "calls": calls}

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        calls.append(request)
        reply = state["reply"]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            return httpx.Response(reply, text=f"error near {SECRET_TEXT}")
        return httpx.Response(200, json=reply)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(ingestion_audio._http, "get", lambda: client)
    return state


def _transcribe(api, headers=CLIENT, audio=None, **data):
    return api.post(
        ASR, headers=headers, data=data,
        files={"file": ("a.wav", audio or _wav(), "audio/wav")},
    )


def test_suspect_text_and_the_engine_verdict_come_back_untouched(api, breeze):
    response = _transcribe(api, response_format="verbose_json", prompt=SECRET_PROMPT)
    assert response.status_code == 200, response.text
    # 重複句也不收掉：直接打引擎拿到什麼，這裡就是什麼。
    assert response.json() == {**SUSPECT, "model": "breeze"}
    assert SECRET_PROMPT.encode() in breeze["calls"][0].content


def test_json_format_is_text_only(api, breeze):
    assert _transcribe(api).json() == {"text": SUSPECT["text"]}


def test_client_name_is_optional_and_falls_back_to_the_address(api, breeze, tts, log_lines):
    """2026-12-31：同事只是想打打看，沒帶名字就被擋。"""
    assert _transcribe(api, headers={}).status_code == 200
    assert api.post(TTS, headers={"X-Client": "  "}, json={"input": "你好"}).status_code == 200
    clients = [json.loads(x)["client"] for x in log_lines if '"speech_api"' in x]
    assert clients == ["unnamed-testclient"] * 2


def test_malformed_client_name_says_how_to_fix_it(api, breeze):
    response = _transcribe(api, headers={"X-Client": "a b"})
    assert response.status_code == 400
    assert "meeting-worker" in response.json()["detail"]
    assert breeze["calls"] == []


@pytest.mark.parametrize("data", [
    {"model": "whisper-1"}, {"response_format": "srt"},
])
def test_unsupported_options_are_refused_not_ignored(api, breeze, data):
    assert _transcribe(api, **data).status_code == 400
    assert breeze["calls"] == []


def test_google_needs_a_grant(api, breeze):
    assert _transcribe(api, model="gemini-live-batch").status_code == 403


def test_not_audio_is_refused(api, breeze):
    assert _transcribe(api, audio=b"not audio").status_code == 415


@pytest.mark.parametrize("failure", [
    503, httpx.ReadTimeout("slow"), httpx.ConnectError("down"),
])
def test_failures_are_502_and_never_pause_the_engine_for_live_traffic(
    api, breeze, scratch, failure,
):
    breeze["reply"] = failure
    for _ in range(4):
        assert _transcribe(api).status_code == 502
    assert len(breeze["calls"]) == 4
    assert not ingestion_audio._cooling_down("breeze")
    assert ASR_BREAKER.snapshot() == {}
    assert list(scratch.iterdir()) == []


def test_breaker_still_counts_live_traffic():
    """對照組：沒有批次標記的同一種失敗要照樣讓引擎暫停。"""
    TTS_BREAKER.reset()
    with as_batch_client("x"):
        assert TTS_BREAKER.record_failure("n", httpx.ConnectError("down")) is False
    assert TTS_BREAKER.cooling("n") == 0
    assert TTS_BREAKER.record_failure("n", httpx.ConnectError("down")) is True
    with as_batch_client("x"):
        TTS_BREAKER.record_success("n")
    assert TTS_BREAKER.cooling("n") > 0
    TTS_BREAKER.reset()


def test_timeout_leaves_no_temp_file_even_while_converting(api, breeze, scratch, monkeypatch):
    import subprocess

    def stuck(*args, **kwargs):
        raise subprocess.TimeoutExpired("ffmpeg", 1)

    monkeypatch.setattr(ingestion_audio.subprocess, "run", stuck)
    monkeypatch.setattr(
        speech_api.asr_routes, "_check_asr_clip", lambda path, limit: 1.0,
    )
    response = api.post(
        ASR, headers=CLIENT, files={"file": ("a.webm", b"x" * 100, "audio/webm")},
    )
    assert response.status_code == 502
    assert list(scratch.iterdir()) == []


@pytest.fixture
def log_lines():
    lines: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    handler = Collect(level=logging.DEBUG)
    # upstream_attempt 不往上傳，另外掛；其他 logger 從 root 收，DEBUG 也看。
    loggers = [logging.getLogger(), logging.getLogger("upstream_attempt")]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
    yield lines
    for logger, level in zip(loggers, levels):
        logger.removeHandler(handler)
        logger.setLevel(level)


@pytest.mark.parametrize("reply", [SUSPECT, 500])
def test_logs_say_who_and_how_long_but_never_what(api, breeze, log_lines, reply):
    breeze["reply"] = reply
    _transcribe(api, prompt=SECRET_PROMPT)
    entry = next(json.loads(x) for x in log_lines if '"speech_api"' in x)
    assert entry["client"] == "meeting-worker"
    assert entry["endpoint"] == "transcriptions"
    assert entry["audio_seconds"] == 1.0
    assert entry["status"] == (502 if reply == 500 else 200)
    everything = "\n".join(log_lines) + json.dumps(recent_attempts(), ensure_ascii=False)
    assert SECRET_TEXT not in everything
    assert SECRET_PROMPT not in everything


@pytest.fixture
def tts(monkeypatch):
    """Real router service with fake adapters; records what each engine was sent."""
    sent: list[tuple[str, str, str]] = []
    failing: set[str] = set()
    ready: list[bool] = []
    service = tts_routes._get_service()

    def fake(name: str):
        def synthesize(request):
            sent.append((name, request.text, request.voice_hint))
            ready.append(request.taiwanese_ready)
            if name in failing:
                raise RuntimeError(f"cannot read {request.text}")
            return NormalizedTTSResult(
                audio_bytes=b"RIFF" + b"\x01" * 100, content_type="audio/wav",
                sample_rate=16000, provider=name, route_kind="provider",
                route_target=name, latency_ms=1.0, raw_metadata={},
            )
        return synthesize

    for name, adapter, _ in service._provider_routes():
        monkeypatch.setattr(adapter, "synthesize", fake(name))

    async def no_cache(*args, **kwargs):
        raise AssertionError("audio was cached")

    monkeypatch.setattr(tts_routes, "cache_put", no_cache)
    monkeypatch.setattr(tts_routes, "cache_get", no_cache)
    return {"sent": sent, "failing": failing, "ready": ready}


def test_speech_uses_the_named_engine(api, tts, log_lines):
    response = api.post(TTS, headers=CLIENT, json={
        "model": "indextts", "input": SECRET_TEXT, "voice": "hayley",
    })
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["X-TTS-Provider"] == "indextts"
    [(engine, _, voice)] = tts["sent"]
    assert (engine, voice) == ("indextts", "hayley")
    entry = next(json.loads(x) for x in log_lines if '"speech_api"' in x)
    assert entry["chars"] == len(SECRET_TEXT)
    assert SECRET_TEXT not in "\n".join(log_lines)


def test_speech_failure_does_not_move_to_another_engine(api, tts, log_lines):
    tts["failing"].add("indextts")
    for _ in range(3):
        response = api.post(TTS, headers=CLIENT, json={"input": "你好"})
        assert response.status_code == 502
    assert {engine for engine, _, _ in tts["sent"]} == {"indextts"}
    assert TTS_BREAKER.cooling("indextts") == 0
    assert "你好" not in "\n".join(log_lines)


@pytest.mark.parametrize("model", ["gcp-tts", "auto", ""])
def test_unknown_engines_are_refused(api, tts, model):
    response = api.post(TTS, headers=CLIENT, json={"model": model, "input": "你好"})
    assert response.status_code == 400
    assert tts["sent"] == []


@pytest.fixture
def other_voices(api):
    """A second in-house engine and one that sends text outside the company."""
    runtime = get_auth_runtime()
    for voice, provider in (("young-female-02", "cosyvoice"), ("zh-TW-HsiaoChenNeural", "edge-tts")):
        runtime.resources.upsert_system_resource(
            resource_type=ResourceType.CUSTOM_VOICE, resource_id=voice,
            metadata={"provider": provider, "label": f"{provider} 的聲音"},
        )
        api.grants.append((ResourceType.CUSTOM_VOICE, voice))


def test_shared_account_never_sends_content_outside_even_when_granted(api, other_voices, tts, breeze):
    """免金鑰誰都能打，出了事查不到是誰；外部引擎要用自己的金鑰。"""
    api.headers["Authorization"] = f"Bearer {api.regrant('intranet-speech')}"
    refused = api.post(TTS, json={"model": "edge-tts", "input": "你好"})
    assert refused.status_code == 403
    assert "金鑰" in refused.json()["detail"]
    assert _transcribe(api, model="openai").status_code == 403
    assert tts["sent"] == []
    assert api.post(TTS, json={"model": "cosyvoice", "input": "你好"}).status_code == 200

    api.headers["Authorization"] = f"Bearer {api.key_for('emily')}"
    assert api.post(TTS, json={"model": "edge-tts", "input": "你好"}).status_code == 200
    assert [engine for engine, _, _ in tts["sent"]] == ["cosyvoice", "edge-tts"]


def test_voices_the_engine_no_longer_has_are_neither_listed_nor_the_default(
    api, other_voices, tts, monkeypatch,
):
    runtime = get_auth_runtime()
    runtime.resources.upsert_system_resource(
        resource_type=ResourceType.CUSTOM_VOICE, resource_id="child-female-02",
        metadata={"provider": "cosyvoice"},
    )
    api.grants.append((ResourceType.CUSTOM_VOICE, "child-female-02"))
    api.headers["Authorization"] = f"Bearer {api.regrant('intranet-speech')}"

    async def on_the_engine(*_):
        return [("young-female-02", "青年女聲 02")]

    monkeypatch.setattr(voice_catalog, "fetch_cosyvoice_voices", on_the_engine)
    monkeypatch.setattr(voice_catalog, "_live_voices", {})
    monkeypatch.setattr(voice_access, "deployment_default_voice", lambda _: "child-female-02")
    listed = api.get(f"{BASE}/voices?model=cosyvoice").json()["data"]
    assert [(v["id"], v["default"]) for v in listed] == [("young-female-02", True)]
    assert api.post(TTS, json={"model": "cosyvoice", "input": "你好"}).status_code == 200
    assert tts["sent"][-1][2] == "young-female-02"


@pytest.fixture
def word_table(monkeypatch):
    """The word table service: v1 and v6 exist, and it says so when asked for another."""
    async def convert(self, text, version):
        if version not in ("v1", "v6"):
            response = httpx.Response(
                404, json={"detail": "沒有這個版本，可用的是 ['v1', 'v6']"}, request=httpx.Request("GET", "http://t"),
            )
            response.raise_for_status()
        return f"{version}:{text}"

    monkeypatch.setattr(speech_api.HanjiConverter, "convert_async", convert)


@pytest.mark.parametrize(("table", "spoken"), [("v6", "v6:你好"), ("none", "你好")])
def test_caller_picks_the_word_table(api, other_voices, tts, word_table, table, spoken):
    api.headers["Authorization"] = f"Bearer {api.regrant('intranet-speech')}"
    response = api.post(TTS, json={"model": "cosyvoice", "input": "你好", "table": table})
    assert response.status_code == 200, response.text
    assert tts["sent"][-1][1] == spoken
    assert tts["ready"][-1] is True


def test_unknown_or_pointless_tables_are_explained(api, other_voices, tts, word_table):
    api.headers["Authorization"] = f"Bearer {api.regrant('intranet-speech')}"
    unknown = api.post(TTS, json={"model": "cosyvoice", "input": "你好", "table": "v9"})
    assert unknown.status_code == 400
    assert "v1" in unknown.json()["detail"]
    mandarin = api.post(TTS, json={"model": "indextts", "input": "你好", "table": "v1"})
    assert mandarin.status_code == 400
    assert tts["sent"] == []


def test_experimental_table_is_only_for_the_intranet(api, other_voices, tts, word_table):
    """v7 的語料只供研究：客戶自己的金鑰不能用，內網測試可以。"""
    body = {"model": "cosyvoice", "input": "你好", "table": "v7"}
    own = api.post(TTS, json=body, headers={"Authorization": f"Bearer {api.key_for('customer')}"})
    assert own.status_code == 403
    assert "實驗用" in own.json()["detail"]
    api.headers["Authorization"] = f"Bearer {api.regrant('intranet-speech')}"
    assert api.post(TTS, json=body).status_code == 400  # 過了身分檢查，由詞表說有沒有這一版


def test_lists_say_exactly_what_can_be_called(api, other_voices, tts):
    api.headers["Authorization"] = f"Bearer {api.regrant('intranet-speech')}"
    models = {m["id"]: m for m in api.get(f"{BASE}/models").json()["data"]}
    assert models["cosyvoice"] == {
        "id": "cosyvoice", "object": "model", "name": "CosyVoice", "endpoint": "audio/speech",
        "languages": ["nan"], "response_format": "mp3", "default_voice": "young-female-02",
        "default_table": "v1", "external": False, "available": True,
    }
    assert models["indextts"]["default_table"] is None
    assert models["edge-tts"]["external"] and not models["edge-tts"]["available"]
    assert models["breeze"]["endpoint"] == "audio/transcriptions" and models["breeze"]["available"]

    voices = api.get(f"{BASE}/voices").json()["data"]
    assert {(v["model"], v["id"]) for v in voices} == {
        ("indextts", "hayley"), ("cosyvoice", "young-female-02"),
    }
    # 列出來的每一個都真的打得通。
    for voice in voices:
        response = api.post(TTS, json={"model": voice["model"], "voice": voice["id"], "input": "你好"})
        assert response.status_code == 200, response.text
    assert [v["id"] for v in api.get(f"{BASE}/voices?model=cosyvoice").json()["data"]] == ["young-female-02"]
    assert api.get(f"{BASE}/voices?model=nope").status_code == 400


def test_voice_must_be_granted(api, tts):
    response = api.post(TTS, headers=CLIENT, json={"input": "你好", "voice": "someone"})
    assert response.status_code == 403
    assert tts["sent"] == []


@pytest.mark.parametrize("extra", [{"response_format": "mp3"}, {"speed": 1.5}])
def test_speech_options_it_cannot_honour_are_refused(api, tts, extra):
    response = api.post(TTS, headers=CLIENT, json={"input": "你好", **extra})
    assert response.status_code in (400, 422)
    assert tts["sent"] == []


@pytest.mark.parametrize(("error", "status"), [
    (speech_slots.QueueFull, 429), (speech_slots.LimiterUnavailable, 503),
])
def test_no_slot(api, breeze, tts, scratch, monkeypatch, error, status):
    @asynccontextmanager
    async def none_left(**_):
        raise error
        yield

    monkeypatch.setattr(speech_api, "speech_slot", none_left)
    for response in (
        _transcribe(api), api.post(TTS, headers=CLIENT, json={"input": "你好"}),
    ):
        assert response.status_code == status
        assert int(response.headers["Retry-After"]) > 0
    assert breeze["calls"] == [] and tts["sent"] == []
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/api/v1/auth/me"), ("GET", "/api/v1/projects"),
    ("POST", "/api/v1/chat"), ("POST", "/v1/audio/speech"),
    ("POST", "/api/v1/asr/transcribe"), ("GET", "/api/speech/v1/other"),
])
def test_service_account_reaches_nothing_else(api, method, path):
    assert api.request(method, path).status_code == 403


def test_service_account_cannot_authenticate_a_websocket(api):
    """WebSocket 不經 HTTP middleware，所以限制要在驗證身分那一步。"""
    socket = WebSocket(
        {
            "type": "websocket", "path": "/api/v1/ws/abc", "query_string": b"",
            "headers": [(b"authorization", api.headers["Authorization"].encode())],
        },
        receive=None, send=None,
    )
    with pytest.raises(HTTPException) as caught:
        authenticate_websocket(socket, get_auth_runtime())
    assert caught.value.status_code == 403


def test_shared_key_is_not_rate_limited_but_ordinary_keys_are(api, breeze):
    assert {_transcribe(api).status_code for _ in range(6)} == {200}
    own = {**CLIENT, "Authorization": f"Bearer {api.key_for('someone')}"}
    statuses = [_transcribe(api, headers=own).status_code for _ in range(5)]
    assert statuses == [200, 200, 200, 429, 429]


def test_no_key_is_401(api, breeze):
    response = _transcribe(api, headers={**CLIENT, "Authorization": ""})
    assert response.status_code == 401
    assert breeze["calls"] == []


def test_uploads_are_deleted(api, breeze, scratch):
    seen: list[int] = []
    original = speech_api.ingestion_audio.transcribe_with

    async def spy(engine, path, **kwargs):
        seen.append(len(list(Path(path).parent.iterdir())))
        return await original(engine, path, **kwargs)

    speech_api.ingestion_audio.transcribe_with = spy
    try:
        assert _transcribe(api).status_code == 200
    finally:
        speech_api.ingestion_audio.transcribe_with = original
    assert seen == [1]
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("reply", [
    {}, ["x"], {"text": None}, {"text": "ok", "duration": "bad"},
])
def test_malformed_engine_answer_is_a_502_not_a_success(api, breeze, log_lines, reply):
    breeze["reply"] = reply
    assert _transcribe(api, response_format="verbose_json").status_code == 502
    entry = next(json.loads(x) for x in log_lines if '"speech_api"' in x)
    assert entry["status"] == 502


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [
    lambda path: ingestion_audio.transcribe_with("breeze", path, audio_seconds=1),
    # 對話用的那條同樣會在逾時時取消。
    lambda path: ingestion_audio._transcribe_breeze(path, "t"),
])
async def test_cancelled_conversion_leaves_no_recording(monkeypatch, scratch, call):
    started, finish = threading.Event(), threading.Event()

    def slow(path):
        handle = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        handle.close()
        started.set()
        finish.wait(5)
        return handle.name, handle.name

    monkeypatch.setattr(ingestion_audio, "_as_wav", slow)
    task = asyncio.create_task(call("a.webm"))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(list(scratch.iterdir())) == 1
    finish.set()
    async with asyncio.timeout(3):
        while list(scratch.iterdir()):
            await asyncio.sleep(0.01)
