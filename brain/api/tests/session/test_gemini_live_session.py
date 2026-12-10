"""Tests for the Brain-owned Gemini Live session manager."""

from __future__ import annotations

import asyncio
import base64
import functools
import importlib
import json
import sys
import types
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))


_saved_modules: dict[str, object] = {}
_saved_package_attributes: dict[tuple[str, str], object] = {}
_MISSING = object()
_LIVE_MODULES = (
    "live.gemini_live",
    "live.gemini_payloads",
    "live.gemini_tool_execution",
    "live.gemini_transport",
)


# 收集測試時先拿到真的設定類別；之後 _load_module 會把 sys.modules["config"] 換成替身。
_REAL_SETTINGS = importlib.import_module("config").BrainSettings


class _FakeConfig(types.SimpleNamespace):
    """測試指定的設定之外，其他照真實預設值：單獨跑這個檔時，別的模組會第一次在替身底下讀設定。"""

    def __getattr__(self, name):
        return getattr(_REAL_SETTINGS(), name)


def _load_module():
    fake_config = _FakeConfig(
        gemini_api_key="test-key",
        live_gemini_model="gemini-3.8-live",
        live_gemini_system_instruction="",
        live_gemini_output_audio_transcription=True,
        live_gemini_tools_enabled=True,
        live_gemini_thinking_level="",
        live_gemini_context_compression=True,
        turn_decisions_enabled=False,
    )
    for mod_name in ("config", "memory.embedder", "memory.retrieval", "memory.memory"):
        _saved_modules.setdefault(mod_name, sys.modules.get(mod_name))
    sys.modules["config"] = types.SimpleNamespace(
        BrainSettings=object,
        get_settings=lambda: fake_config,
    )
    # infra.db 在模組層 import encode_text；單獨跑這個檔時它第一次就在這個替身底下載入。
    sys.modules["memory.embedder"] = types.SimpleNamespace(
        encode_query_with_fallback=lambda *args, **kwargs: types.SimpleNamespace(
            version="gemma",
            vector=[0.1, 0.2],
        ),
        encode_text=lambda *args, **kwargs: [0.1, 0.2],
    )
    sys.modules["memory.retrieval"] = types.SimpleNamespace(
        search_records=lambda *args, **kwargs: [{"text": "result"}]
    )
    for mod_name in _LIVE_MODULES:
        _saved_modules.setdefault(mod_name, sys.modules.get(mod_name))
        package_name, attribute = mod_name.rsplit(".", 1)
        package = sys.modules.get(package_name)
        _saved_package_attributes.setdefault(
            (package_name, attribute), getattr(package, attribute, _MISSING),
        )
        sys.modules.pop(mod_name, None)
    return importlib.import_module("live.gemini_live"), fake_config


@pytest.fixture(autouse=True)
def _restore_modules():
    """Restore sys.modules after each test to prevent leaking stubs."""
    yield
    for mod_name, orig in _saved_modules.items():
        if orig is None:
            sys.modules.pop(mod_name, None)
        else:
            sys.modules[mod_name] = orig
    _saved_modules.clear()
    for (package_name, attribute), original in _saved_package_attributes.items():
        package = sys.modules.get(package_name)
        if original is _MISSING:
            if hasattr(package, attribute):
                delattr(package, attribute)
        elif package is not None:
            setattr(package, attribute, original)
    _saved_package_attributes.clear()


class FakeTransport:
    def __init__(self) -> None:
        self.connect_calls = 0
        self.ping_calls = 0
        self.close_calls = 0
        self.sent_messages: list[dict] = []
        self._messages: asyncio.Queue[object] = asyncio.Queue()
        self._messages.put_nowait({"setupComplete": {}})

    async def connect(self) -> None:
        self.connect_calls += 1

    async def send_json(self, payload: dict) -> None:
        self.sent_messages.append(payload)

    async def recv_json(self) -> dict | None:
        item = await self._messages.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def ping(self) -> None:
        self.ping_calls += 1

    async def close(self) -> None:
        self.close_calls += 1
        return None


class HangingSetupTransport(FakeTransport):
    def __init__(self) -> None:
        self.connect_calls = 0
        self.ping_calls = 0
        self.close_calls = 0
        self.sent_messages: list[dict] = []

    async def recv_json(self) -> dict | None:
        await asyncio.Future()


@pytest.mark.asyncio
async def test_gemini_live_session_reuses_transport_across_text_turns():
    module, fake_config = _load_module()
    transport = FakeTransport()
    emitted: list[dict] = []

    async def _sink(event: dict) -> None:
        emitted.append(event)

    session = module.GeminiLiveSession(
        relay_session_id="relay-1",
        client_id="client-1",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=_sink,
    )

    await session.send_text_turn("你好")
    await session.send_text_turn("再說一次")
    await asyncio.sleep(0)
    await session.close()

    assert emitted == []
    assert transport.connect_calls == 1
    assert transport.close_calls == 1
    setup = transport.sent_messages[0]["setup"]
    assert setup["model"] == "models/gemini-3.8-live"
    # Compression lifts the 2-min/15-min session cap that otherwise triggers 1008.
    assert setup["contextWindowCompression"] == {"slidingWindow": {}}
    assert transport.sent_messages[1]["realtimeInput"]["text"] == "你好"
    assert transport.sent_messages[2]["realtimeInput"]["text"] == "再說一次"


@pytest.mark.asyncio
async def test_gemini_live_session_sends_realtime_input_and_turn_complete():
    module, fake_config = _load_module()
    transport = FakeTransport()
    emitted: list[dict] = []

    async def _sink(event: dict) -> None:
        emitted.append(event)

    session = module.GeminiLiveSession(
        relay_session_id="relay-audio",
        client_id="client-audio",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=_sink,
    )

    await session.send_realtime_input("YWJj", "audio/pcm;rate=16000")
    await session.send_turn_complete()
    await session.close()

    assert emitted == []
    assert transport.connect_calls == 1
    assert transport.sent_messages[1] == {
        "realtimeInput": {
            "audio": {
                "mimeType": "audio/pcm;rate=16000",
                "data": "YWJj",
            }
        }
    }
    assert transport.sent_messages[2] == {
        "realtimeInput": {"audioStreamEnd": True}}


@pytest.mark.asyncio
async def test_gemini_live_session_reconnects_after_listener_failure(monkeypatch):
    module, fake_config = _load_module()
    first = FakeTransport()
    second = FakeTransport()
    transports = iter([first, second])
    emitted: list[dict] = []
    retry_delays: list[int] = []

    async def _sink(event: dict) -> None:
        emitted.append(event)

    async def _fake_sleep(delay: int) -> None:
        retry_delays.append(delay)

    monkeypatch.setattr(module, "_sleep_before_retry", _fake_sleep)

    session = module.GeminiLiveSession(
        relay_session_id="relay-2",
        client_id="client-2",
        config=fake_config,
        transport_factory=lambda _cfg: next(transports),
        event_sink=_sink,
    )

    await session.send_text_turn("你好")
    first._messages.put_nowait(RuntimeError("socket dropped"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await session.close()

    assert retry_delays == [1]
    assert first.connect_calls == 1
    assert second.connect_calls == 1
    assert emitted[0]["event"] == "server_stop_audio"
    assert emitted[0]["session_id"] == "relay-2"
    assert emitted[0]["reason"] == "provider_reconnect"


@pytest.mark.asyncio
async def test_gemini_live_session_marks_transport_unavailable_after_max_retries(monkeypatch):
    module, fake_config = _load_module()
    first = FakeTransport()
    emitted: list[dict] = []
    retry_delays: list[int] = []

    class FailingReconnectTransport(FakeTransport):
        async def connect(self) -> None:
            raise RuntimeError("connect failed")

    async def _sink(event: dict) -> None:
        emitted.append(event)

    async def _fake_sleep(delay: int) -> None:
        retry_delays.append(delay)

    monkeypatch.setattr(module, "_sleep_before_retry", _fake_sleep)
    reconnect_attempts = [FailingReconnectTransport() for _ in range(5)]
    transports = iter([first, *reconnect_attempts])

    session = module.GeminiLiveSession(
        relay_session_id="relay-3",
        client_id="client-3",
        config=fake_config,
        transport_factory=lambda _cfg: next(transports),
        event_sink=_sink,
    )

    await session.send_text_turn("你好")
    first._messages.put_nowait(RuntimeError("socket dropped"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await session.close()

    assert retry_delays == [1, 2, 4, 8, 16]
    assert session._unavailable is True
    assert emitted[-1]["event"] == "server_error"
    assert emitted[-1]["error_code"] == "INTERNAL_ERROR"
    assert "unavailable after reconnect retries" in emitted[-1]["message"]


@pytest.mark.asyncio
async def test_gemini_live_session_drops_audio_during_reconnect():
    module, fake_config = _load_module()
    transport = FakeTransport()
    emitted: list[dict] = []

    async def _sink(event: dict) -> None:
        emitted.append(event)

    session = module.GeminiLiveSession(
        relay_session_id="relay-4",
        client_id="client-4",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=_sink,
    )

    session._reconnecting = True
    await session.send_realtime_input("YWJj", "audio/pcm;rate=16000")
    await session.close()

    assert emitted == []
    assert transport.sent_messages == []


@pytest.mark.asyncio
async def test_gemini_live_session_keepalive_pings_transport(monkeypatch):
    module, fake_config = _load_module()
    transport = FakeTransport()

    async def _sink(event: dict) -> None:
        return None

    session = module.GeminiLiveSession(
        relay_session_id="relay-keepalive",
        client_id="client-keepalive",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=_sink,
    )
    session._transport = transport

    sleep_calls = 0

    async def _fake_sleep(delay: int) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        assert delay == module._KEEPALIVE_INTERVAL_SECONDS
        session._closed = True

    monkeypatch.setattr(module.asyncio, "sleep", _fake_sleep)

    await session._keepalive_loop()

    assert sleep_calls == 1
    assert transport.ping_calls == 1


@pytest.mark.asyncio
async def test_gemini_live_session_emits_stream_chunks_with_session_id():
    module, fake_config = _load_module()
    pcm_audio = base64.b64encode(b"\x00\x00\x00\x00").decode("ascii")
    transport = FakeTransport()
    transport._messages = asyncio.Queue()
    transport._messages.put_nowait(
        {
            "serverContent": {
                "modelTurn": {
                    "parts": [
                        {"text": "哈囉"},
                        {
                            "inlineData": {
                                "mimeType": "audio/pcm;rate=24000",
                                "data": pcm_audio,
                            }
                        },
                    ]
                }
            }
        }
    )
    transport._messages.put_nowait(None)
    emitted: list[dict] = []

    async def _sink(event: dict) -> None:
        emitted.append(event)

    session = module.GeminiLiveSession(
        relay_session_id="relay-stream",
        client_id="client-stream",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=_sink,
    )

    session._transport = transport
    session._reconnect = lambda _reason: asyncio.sleep(
        0, result=False)  # type: ignore[method-assign]
    await session._listen()

    assert emitted[0]["event"] == "server_stream_chunk"
    assert emitted[0]["session_id"] == "relay-stream"


@pytest.mark.asyncio
async def test_gemini_live_session_emits_final_empty_chunk_with_session_id():
    module, fake_config = _load_module()
    transport = FakeTransport()
    transport._messages = asyncio.Queue()
    transport._messages.put_nowait({"serverContent": {"turnComplete": True}})
    transport._messages.put_nowait(None)
    emitted: list[dict] = []

    async def _sink(event: dict) -> None:
        emitted.append(event)

    session = module.GeminiLiveSession(
        relay_session_id="relay-final",
        client_id="client-final",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=_sink,
    )

    session._transport = transport
    session._response_in_progress = True
    session._reconnect = lambda _reason: asyncio.sleep(
        0, result=False)  # type: ignore[method-assign]
    await session._listen()

    assert emitted == [
        {
            "event": "server_stream_chunk",
            "chunk_id": "gemini-live-relay-final-1",
            "session_id": "relay-final",
            "text": "",
            "audio_base64": "",
            "is_final": True,
        }
    ]


@pytest.mark.asyncio
async def test_gemini_live_session_setup_timeout_raises_runtime_error(monkeypatch):
    module, fake_config = _load_module()
    monkeypatch.setattr(
        module, "_SETUP_COMPLETE_TIMEOUT_SECONDS", 0.01, raising=False)
    transport = HangingSetupTransport()
    session = module.GeminiLiveSession(
        relay_session_id="relay-timeout",
        client_id="client-timeout",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=None,
    )

    with pytest.raises(RuntimeError, match="setup complete"):
        await asyncio.wait_for(session.send_text_turn("你好"), timeout=0.05)


@pytest.mark.asyncio
async def test_gemini_live_session_search_tool_runs_in_thread(monkeypatch):
    module, fake_config = _load_module()
    to_thread_calls: list[tuple[object,
                                tuple[object, ...], dict[str, object]]] = []

    async def _fake_to_thread(func, *args, **kwargs):
        to_thread_calls.append((func, args, kwargs))
        return func(*args, **kwargs)

    monkeypatch.setattr(module.asyncio, "to_thread", _fake_to_thread)
    session = module.GeminiLiveSession(
        relay_session_id="relay-search",
        client_id="client-search",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=None,
    )

    response = await session._turns.execute_function_call(
        {
            "id": "call-1",
            "name": "search_knowledge",
            "args": {"query": "退款政策", "top_k": 2},
        }
    )

    assert len(to_thread_calls) == 1
    assert response["id"] == "call-1"
    assert response["name"] == "search_knowledge"
    payload = response["response"]
    assert payload["table"] == "knowledge"
    assert payload["queries"] == ["退款政策"]
    assert payload["embedding_versions"] == ["gemma"]
    assert len(payload["results"]) == 1
    assert payload["results"][0]["text"] == "result"
    assert payload["results"][0]["matched_queries"] == ["退款政策"]


def test_gemini_live_declarations_include_2md_and_wiki_tools():
    module, fake_config = _load_module()
    # publish_wiki 預設關閉，要打開開關並給網址才宣告。
    fake_config.wiki_publish_enabled = True
    fake_config.wiki_api_base_url = "https://wiki.invalid/api"

    declarations = importlib.import_module("live.gemini_tools").build_gemini_tool_declarations()

    assert {item["name"] for item in declarations} >= {
        "search_web",
        "read_web_page",
        "publish_wiki",
    }


def test_gemini_live_declarations_respect_external_tool_flags():
    module, fake_config = _load_module()
    fake_config.url2md_search_enabled = False
    fake_config.url2md_read_enabled = False
    fake_config.wiki_publish_enabled = False

    declarations = importlib.import_module("live.gemini_tools").build_gemini_tool_declarations()
    names = {item["name"] for item in declarations}

    assert {"search_web", "read_web_page", "publish_wiki"}.isdisjoint(names)


@pytest.mark.asyncio
async def test_gemini_live_session_dispatches_2md_and_wiki_tools(monkeypatch):
    module, fake_config = _load_module()
    fake_config.wiki_publish_enabled = True
    fake_config.wiki_api_base_url = "https://wiki.invalid/api"
    session = module.GeminiLiveSession(
        relay_session_id="relay-1",
        client_id="client-1",
    )

    monkeypatch.setattr(session._tools, "_search_web", lambda args: {"results": []})
    monkeypatch.setattr(session._tools, "_read_web_page", lambda args: {"content": "page"})
    monkeypatch.setattr(session._tools, "_publish_wiki", lambda args: {"shareUrl": "https://wiki/share/1"})

    search_response = await session._turns.execute_function_call({"id": "1", "name": "search_web", "args": {"query": "x"}})
    read_response = await session._turns.execute_function_call(
        {"id": "2", "name": "read_web_page", "args": {"url": "https://example.com"}}
    )
    wiki_response = await session._turns.execute_function_call(
        {"id": "3", "name": "publish_wiki", "args": {"path": "r", "markdown": "# r"}}
    )

    assert search_response["response"] == {"results": []}
    assert read_response["response"] == {"content": "page"}
    assert wiki_response["response"] == {"shareUrl": "https://wiki/share/1"}


@pytest.mark.asyncio
async def test_gemini_live_session_listener_cleanup_preserves_newer_transport():
    module, fake_config = _load_module()
    first = FakeTransport()
    first._messages = asyncio.Queue()
    first._messages.put_nowait(RuntimeError("socket dropped"))
    second = FakeTransport()

    session = module.GeminiLiveSession(
        relay_session_id="relay-reconnect-cancel",
        client_id="client-reconnect-cancel",
        config=fake_config,
        transport_factory=lambda _cfg: first,
        event_sink=None,
    )
    session._transport = first
    replacement_listener = asyncio.create_task(asyncio.sleep(10))

    async def _fake_reconnect(_reason: str) -> bool:
        session._transport = second
        session._listener_task = replacement_listener
        return False

    session._reconnect = _fake_reconnect  # type: ignore[method-assign]

    task = asyncio.create_task(session._listen())
    session._listener_task = task

    await task

    assert session._transport is second
    assert second.close_calls == 0
    replacement_listener.cancel()
    await asyncio.gather(replacement_listener, return_exceptions=True)


@pytest.mark.asyncio
async def test_input_transcription_skips_visual_context():
    """視覺脈絡轉錄不得存入 session message，避免進入記憶。"""
    module, fake_config = _load_module()
    import types as _types

    saved: list[tuple] = []

    fake_memory = _types.SimpleNamespace(
        append_session_message=lambda *a, **kw: saved.append((a, kw))
    )
    import sys as _sys
    _sys.modules["memory.memory"] = fake_memory

    transport = FakeTransport()

    async def _sink(event: dict) -> None:
        pass

    session = module.GeminiLiveSession(
        relay_session_id="relay-vis",
        client_id="client-vis",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=_sink,
    )

    await session._handle_input_transcription({"text": "[視覺事件] 畫面中出現一位訪客。"})
    assert saved == [], "視覺脈絡不應被存入 session message"

    await session._handle_input_transcription({"text": "你好"})
    assert len(saved) == 1, "正常語音轉錄應被儲存"


def _stub_memory() -> tuple[list[tuple], list[dict]]:
    """Capture session-message and turn-archive writes from the live session."""
    import sys as _sys
    import types as _types

    saved: list[tuple] = []
    archived: list[dict] = []
    _saved_modules.setdefault("memory.memory", _sys.modules.get("memory.memory"))
    _sys.modules["memory.memory"] = _types.SimpleNamespace(
        append_session_message=lambda *a, **kw: saved.append((a, kw)),
        archive_session_turn=lambda **kw: archived.append(kw),
    )
    return saved, archived


async def _wait_for(predicate, *, timeout: float = 2.0) -> None:
    """Poll until the predicate holds.

    flush 走 `asyncio.to_thread`，完成時機由執行緒排程決定，固定次數的
    `sleep(0)` 會偶發性地在寫入前就往下跑，所以這裡等條件而不是等次數。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out waiting for the live session to persist its turn")


def _server_content(text: str, *, turn_complete: bool) -> dict:
    content: dict = {"modelTurn": {"parts": [{"text": text}]}}
    if turn_complete:
        content["turnComplete"] = True
    return content


@pytest.mark.asyncio
async def test_live_persists_assistant_reply_on_turn_complete():
    """回覆串完要存成 assistant，否則切回文字模式時歷史全是 user。

    刻意走完整的 listener 迴圈而不是直接呼叫 flush，這樣「listener 沒接上
    flush」這個真正的 bug 才會讓測試變紅。
    """
    module, fake_config = _load_module()
    saved, archived = _stub_memory()
    transport = FakeTransport()

    async def _sink(_event: dict) -> None:
        pass

    session = module.GeminiLiveSession(
        relay_session_id="relay-persist",
        client_id="client-persist",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=_sink,
    )

    await session.send_text_turn("你誰")
    # 一個 turn 拆成兩段送來，最後一段帶 turnComplete。
    transport._messages.put_nowait(
        {"serverContent": _server_content("我是", turn_complete=False)}
    )
    transport._messages.put_nowait(
        {"serverContent": _server_content("小鶴。", turn_complete=True)}
    )
    await _wait_for(lambda: bool(saved) and bool(archived))
    await session.close()

    roles = [args[2] for args, _ in saved]
    assert roles == ["assistant"], f"應只寫一筆 assistant，實際 {roles}"
    assert saved[0][0][3] == "我是小鶴。", "分段回覆要併成完整一句再存"
    assert archived == [
        {
            "session_id": session.session_id,
            "user_message": "你誰",
            "assistant_message": "我是小鶴。",
            "persona_id": session.persona_id,
            "project_id": session.project_id,
        }
    ]


@pytest.mark.asyncio
async def test_live_assistant_buffer_does_not_leak_across_turns():
    """前一回合 flush 後緩衝要清空，否則下一回合會重複串到舊內容。"""
    module, fake_config = _load_module()
    saved, _ = _stub_memory()

    session = module.GeminiLiveSession(
        relay_session_id="relay-two-turns",
        client_id="client-two-turns",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=lambda _event: asyncio.sleep(0),
    )

    session._events_from_server_content(_server_content("第一回合。", turn_complete=True))
    await session._flush_assistant_turn()
    session._events_from_server_content(_server_content("第二回合。", turn_complete=True))
    await session._flush_assistant_turn()

    texts = [args[3] for args, _ in saved]
    assert texts == ["第一回合。", "第二回合。"]


@pytest.mark.asyncio
async def test_live_flush_is_noop_without_reply_text():
    """沒有回覆文字就不該寫入空白訊息。"""
    module, fake_config = _load_module()
    saved, archived = _stub_memory()

    session = module.GeminiLiveSession(
        relay_session_id="relay-empty",
        client_id="client-empty",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=lambda _event: asyncio.sleep(0),
    )
    session._turns._last_user_message = "你誰"

    await session._flush_assistant_turn()

    assert saved == []
    assert archived == []


@pytest.mark.asyncio
async def test_live_voice_turn_records_user_message_for_archive():
    """語音輸入也要設 _last_user_message，turn 歸檔才有問句。"""
    module, fake_config = _load_module()
    _stub_memory()

    session = module.GeminiLiveSession(
        relay_session_id="relay-voice",
        client_id="client-voice",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=lambda _event: asyncio.sleep(0),
    )

    await session._handle_input_transcription({"text": "我剛問了幾題"})
    assert session._turns._last_user_message == "我剛問了幾題"

    # 視覺脈絡不是真實發言，不該覆蓋本回合的問句。
    await session._handle_input_transcription({"text": "[視覺事件] 有人走近。"})
    assert session._turns._last_user_message == "我剛問了幾題"


@pytest.mark.asyncio
async def test_live_reads_input_transcription_inside_server_content():
    """Gemini 把收音轉錄包在 serverContent 裡；只看頂層時使用者的話從沒存進歷史。"""
    module, fake_config = _load_module()
    saved, _ = _stub_memory()
    transport = FakeTransport()
    events: list[dict] = []

    async def _sink(event: dict) -> None:
        events.append(event)

    session = module.GeminiLiveSession(
        relay_session_id="relay-input",
        client_id="client-input",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=_sink,
    )
    await session.ensure_connected()
    transport._messages.put_nowait(
        {"serverContent": {"inputTranscription": {"text": "Hola, ¿qué bomba me recomiendas?"}}}
    )
    await _wait_for(lambda: bool(saved))
    await session.close()

    assert saved[0][0][2:4] == ("user", "Hola, ¿qué bomba me recomiendas?")
    assert [e["text"] for e in events if e["event"] == "user_transcription"] == [
        "Hola, ¿qué bomba me recomiendas?"
    ]


@pytest.mark.asyncio
async def test_live_keeps_word_spacing_across_transcription_chunks():
    """英西的字間空格落在逐段轉錄的頭尾，strip 會把字黏成 "suciade"。"""
    module, fake_config = _load_module()
    saved, _ = _stub_memory()

    session = module.GeminiLiveSession(
        relay_session_id="relay-spacing",
        client_id="client-spacing",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=lambda _event: asyncio.sleep(0),
    )
    chunks = ["For draining dirty water ", "from a basement,", " I recommend HIPPO."]
    texts = [
        event["text"]
        for chunk in chunks
        for event in session._events_from_server_content(
            {"outputTranscription": {"text": chunk}, "modelTurn": {"parts": [{"inlineData": {
                "mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(b"\0\0").decode()}}]}}
        )
    ]
    await session._flush_assistant_turn()

    assert "".join(texts) == "For draining dirty water from a basement, I recommend HIPPO."
    assert saved[0][0][3] == "For draining dirty water from a basement, I recommend HIPPO."


def test_thinking_level_is_dropped_for_models_that_reject_it():
    """3.8 起一般 live 模型不吃 thinkingLevel，帶了會被 API 拒絕。"""
    module, fake_config = _load_module()
    fake_config.live_gemini_thinking_level = "high"

    def _setup_for(model: str) -> dict:
        fake_config.live_gemini_model = model
        session = module.GeminiLiveSession(
            relay_session_id="relay-think",
            client_id="client-think",
            config=fake_config,
            transport_factory=lambda _cfg: FakeTransport(),
        )
        return session._build_setup_message()

    assert "thinkingConfig" not in _setup_for("gemini-3.8-live")["generationConfig"]
    # extended-thinking 變體與舊的 3.1 preview 仍然接受這個欄位。
    assert _setup_for("gemini-3.8-live-extended-thinking")["generationConfig"][
        "thinkingConfig"
    ] == {"thinkingLevel": "high"}
    assert _setup_for("gemini-3.1-flash-live-preview")["generationConfig"][
        "thinkingConfig"
    ] == {"thinkingLevel": "high"}


@pytest.mark.asyncio
@pytest.mark.parametrize("principal_type,principal_id", [
    ("user", "account-1"), ("embed_key", "key-1"),
])
async def test_live_meters_audio_seconds_per_turn(principal_type, principal_id):
    """Live 按音訊秒數計價，輸入與輸出分開記（兩者費率不同）。"""
    module, fake_config = _load_module()
    import sys as _sys
    import types as _types

    events: list[dict] = []
    _saved_modules.setdefault("infra.usage_ledger", _sys.modules.get("infra.usage_ledger"))
    _sys.modules["infra.usage_ledger"] = _types.SimpleNamespace(
        UNIT_SECONDS="seconds",
        record_usage_event=lambda **kw: events.append(kw),
    )

    session = module.GeminiLiveSession(
        relay_session_id="relay-meter",
        client_id="client-meter",
        user_id="account-1",
        role="user",
        principal_type=principal_type,
        principal_id=principal_id,
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
    )

    # 24000 Hz、16-bit mono：48000 bytes = 1.0 秒。
    session._audio._output_audio_seconds = 0.0
    session._events_from_server_content({
        "modelTurn": {"parts": [{"inlineData": {
            "mimeType": "audio/pcm;rate=24000",
            "data": base64.b64encode(b"\x00" * 48000).decode("ascii"),
        }}]},
    })
    assert session._audio._output_audio_seconds == pytest.approx(1.0)

    session._audio._input_audio_seconds = 2.5
    await session._audio.record_usage()

    by_direction = {e["raw"]["direction"]: e for e in events}
    assert set(by_direction) == {"input", "output"}
    assert by_direction["input"]["units"] == pytest.approx(2.5)
    assert by_direction["output"]["units"] == pytest.approx(1.0)
    assert all(e["unit_type"] == "seconds" for e in events)
    assert all(e["kind"] == "live" for e in events)
    assert all(e["scope"].user_id == "account-1" for e in events)
    assert all(e["scope"].principal_type == principal_type for e in events)
    assert all(e["scope"].principal_id == principal_id for e in events)

    # 記完要歸零，否則下一輪會重複計費。
    assert session._audio._input_audio_seconds == 0.0
    assert session._audio._output_audio_seconds == 0.0
    await session.close()
    assert len(events) == 2


@pytest.mark.asyncio
async def test_live_close_flushes_unfinished_audio_once():
    module, fake_config = _load_module()
    events = []
    _saved_modules.setdefault("infra.usage_ledger", sys.modules.get("infra.usage_ledger"))
    sys.modules["infra.usage_ledger"] = types.SimpleNamespace(
        UNIT_SECONDS="seconds", record_usage_event=lambda **kw: events.append(kw),
    )
    session = module.GeminiLiveSession(
        relay_session_id="relay-close", client_id="client-close",
        config=fake_config, transport_factory=lambda _cfg: FakeTransport(),
    )
    await session.send_realtime_input(
        base64.b64encode(b"\x00" * 32000).decode(), "audio/pcm;rate=16000",
    )
    session._events_from_server_content({
        "modelTurn": {"parts": [{"inlineData": {
            "mimeType": "audio/pcm;rate=24000",
            "data": base64.b64encode(b"\x00" * 96000).decode(),
        }}]},
    })
    await session.close()
    await session.close()
    assert [(e["raw"]["direction"], e["units"]) for e in events] == [
        ("input", 1.0), ("output", 2.0),
    ]


@pytest.mark.asyncio
async def test_live_close_waits_for_cancelled_listener_ledger_write(monkeypatch):
    module, fake_config = _load_module()
    session = module.GeminiLiveSession(
        relay_session_id="relay-race", client_id="client-race", config=fake_config,
    )
    entered, release = asyncio.Event(), asyncio.Event()
    recorded = []

    async def persist(pending):
        entered.set()
        await release.wait()
        recorded.extend(pending)

    monkeypatch.setattr(session._audio, "_persist_usage", persist)
    session._audio._input_audio_seconds = 1.0
    session._audio._output_audio_seconds = 2.0
    session._listener_task = asyncio.create_task(session._audio.record_usage())
    await entered.wait()
    closing = asyncio.create_task(session.close())
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    await closing
    assert recorded == [("input", 1.0), ("output", 2.0)]


@pytest.mark.parametrize("languages, expected", [
    ("zh-TW", {"languageCodes": ["zh-TW"]}),
    ("zh-TW, en-US", {"languageCodes": ["zh-TW", "en-US"]}),
    ("", {}),
])
def test_transcription_language_codes_follow_config(languages, expected):
    """不指定語言時 Gemini 的中文轉錄是簡體。"""
    module, fake_config = _load_module()
    fake_config.live_gemini_transcription_languages = languages
    session = module.GeminiLiveSession(
        relay_session_id="relay-lang",
        client_id="client-lang",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
    )
    setup = session._build_setup_message()
    assert setup["inputAudioTranscription"] == expected
    assert setup["outputAudioTranscription"] == expected


@pytest.mark.asyncio
async def test_live_classifies_each_utterance_from_audio(monkeypatch):
    """有台語分流時，中文字的轉錄句拿那一句的音訊去聽，判成台語才寫回訊息語言。"""
    module, fake_config = _load_module()
    monkeypatch.setattr(module, "project_has_taiwanese_route", lambda pid: pid == "proj-hospital")
    import sys as _sys
    import types as _types

    saved: list[tuple] = []
    languages: list[tuple] = []
    _saved_modules.setdefault("memory.memory", _sys.modules.get("memory.memory"))
    _sys.modules["memory.memory"] = _types.SimpleNamespace(
        append_session_message_with_id=lambda *a, **kw: (saved.append(a) or (None, 42)),
        update_session_message_language=lambda mid, lang, pid: languages.append((mid, lang, pid)),
    )
    heard: list[bytes] = []
    async def hear_as(language, wav, **_kwargs):
        heard.append(wav)
        return language

    monkeypatch.setattr(importlib.import_module("live.gemini_audio"), "detect_audio_language_async", functools.partial(hear_as, "nan"))

    session = module.GeminiLiveSession(
        relay_session_id="relay-tw",
        client_id="client-tw",
        project_id="proj-hospital",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=lambda _event: asyncio.sleep(0),
    )
    chunk = base64.b64encode(b"\x01\x00" * 1600).decode()
    await session.send_realtime_input(chunk, "audio/pcm;rate=16000")
    await session.send_realtime_input(chunk, "audio/pcm;rate=16000")
    await session._handle_input_transcription({"text": "我現在頭殼很痛"})
    await _wait_for(lambda: bool(languages))

    assert languages == [(42, "nan", "proj-hospital")]
    # 兩個 chunk 的 PCM 加 44 bytes WAV 檔頭。
    assert len(heard[0]) == 2 * 3200 + 44
    assert session._audio._utterance_pcm == bytearray(), "判斷完要清空，下一句不能混到上一句"

    # 英西看轉錄文字就分得出來，不送去聽；判斷不是台語也不覆寫。
    await session.send_realtime_input(chunk, "audio/pcm;rate=16000")
    await session._handle_input_transcription({"text": "Which pump do you recommend?"})
    monkeypatch.setattr(importlib.import_module("live.gemini_audio"), "detect_audio_language_async", functools.partial(hear_as, "zh"))
    await session.send_realtime_input(chunk, "audio/pcm;rate=16000")
    await session._handle_input_transcription({"text": "請問急診在哪裡"})
    await _wait_for(lambda: len(heard) == 2)
    await asyncio.sleep(0.05)
    assert languages == [(42, "nan", "proj-hospital")]
    await session.close()


@pytest.mark.asyncio
async def test_live_skips_audio_language_without_taiwanese_route(monkeypatch):
    module, fake_config = _load_module()
    monkeypatch.setattr(module, "project_has_taiwanese_route", lambda pid: pid == "proj-hospital")
    async def never(wav, **_kwargs):
        pytest.fail("should not classify")

    monkeypatch.setattr(importlib.import_module("live.gemini_audio"), "detect_audio_language_async", never)
    _stub_memory()

    session = module.GeminiLiveSession(
        relay_session_id="relay-zh",
        client_id="client-zh",
        project_id="proj-other",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=lambda _event: asyncio.sleep(0),
    )
    await session.send_realtime_input(base64.b64encode(b"\x01\x00" * 1600).decode(), "audio/pcm;rate=16000")
    await session._handle_input_transcription({"text": "你好"})
    await asyncio.sleep(0.05)
    assert session._audio._utterance_pcm == bytearray()
    await session.close()


@pytest.mark.asyncio
async def test_live_knowledge_search_waits_for_taiwanese_verdict(monkeypatch):
    """Live 轉錄一到就查知識庫；要等聽台語的結果，台語才會查台語文件。"""
    module, fake_config = _load_module()
    monkeypatch.setattr(module, "project_has_taiwanese_route", lambda pid: True)
    _stub_memory()
    captured: dict = {}

    def fake_search_sync(self, table, args, user_message, heard_language=None):
        captured["heard"] = heard_language
        return {"results": []}

    monkeypatch.setattr(module.GeminiLiveToolExecutor, "search_sync", fake_search_sync)
    session = module.GeminiLiveSession(
        relay_session_id="relay-wait",
        client_id="client-wait",
        project_id="proj-hospital",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=lambda _event: asyncio.sleep(0),
    )

    async def slow_verdict():
        await asyncio.sleep(0.05)
        return "nan"

    session._audio._utterance_language = asyncio.create_task(slow_verdict())
    await session._turns.execute_function_call({"name": "search_knowledge", "args": {"queries": ["急診在哪裡"]}})
    assert captured["heard"] == "nan"
    await session.close()


@pytest.mark.asyncio
async def test_text_turn_does_not_reuse_previous_audio_language(monkeypatch):
    module, fake_config = _load_module()
    monkeypatch.setattr(module, "project_has_taiwanese_route", lambda pid: True)
    _stub_memory()
    captured = []

    def search_sync(self, table, args, user_message, heard_language=None):
        captured.append(heard_language)
        return {"results": []}

    monkeypatch.setattr(module.GeminiLiveToolExecutor, "search_sync", search_sync)
    session = module.GeminiLiveSession(
        relay_session_id="relay-language-reset",
        client_id="client-language-reset",
        project_id="proj-hospital",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=lambda _event: asyncio.sleep(0),
    )

    async def verdict():
        return "nan"

    session._audio._utterance_language = asyncio.create_task(verdict())
    await session._audio._utterance_language
    await session._turns.execute_function_call({"name": "search_knowledge", "args": {"queries": ["急診在哪裡"]}})
    await session.send_text_turn("Which pump do you recommend?")
    await session._turns.execute_function_call({"name": "search_knowledge", "args": {"queries": ["pump"]}})
    assert captured == ["nan", None]
    await session.close()


@pytest.mark.asyncio
async def test_text_turn_language_is_bound_to_its_own_turn(monkeypatch):
    """前台 ASR 帶台語的回合要查台語；下一句沒帶就不能沿用上一句的台語判定。"""
    module, fake_config = _load_module()
    monkeypatch.setattr(module, "project_has_taiwanese_route", lambda pid: True)
    _stub_memory()
    session = module.GeminiLiveSession(
        relay_session_id="relay-turns",
        client_id="client-turns",
        project_id="proj-hospital",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=lambda _event: asyncio.sleep(0),
    )

    await session.send_text_turn("我現在頭很痛", speech_language="nan")
    assert await session._audio.language_for_search() == "nan"

    await session.send_text_turn("Which pump do you recommend?")
    assert await session._audio.language_for_search() is None
    await session.close()


def test_live_short_greeting_searches_in_the_primary_language(monkeypatch):
    module, fake_config = _load_module()
    seen: list[str | None] = []
    monkeypatch.setattr(
        importlib.import_module("live.gemini_tool_execution"), "search_records",
        lambda *args, **kwargs: seen.append(kwargs.get("language")) or [],
    )
    monkeypatch.setattr(importlib.import_module("live.gemini_tool_execution"), "primary_language", lambda project_id: "en")
    session = module.GeminiLiveSession(
        relay_session_id="relay-hi",
        client_id="client-hi",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        event_sink=None,
    )
    session._turns._last_user_message = "hi"

    session._tools.search_sync("knowledge", {"query": "greeting"}, session._turns._last_user_message)

    # 「hi」判斷不出語言：歸主要語言，跟文字模式的 search_knowledge 一致。
    assert seen and set(seen) == {"en"}


def test_live_locked_language_search_is_strict_and_ignores_the_users_own_language(monkeypatch):
    module, fake_config = _load_module()
    seen: list[dict] = []
    tools_module = importlib.import_module("live.gemini_tool_execution")
    monkeypatch.setattr(
        tools_module, "search_records",
        lambda *args, **kwargs: seen.append(kwargs) or [],
    )
    session = module.GeminiLiveSession(
        relay_session_id="relay-lock",
        client_id="client-lock",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
        language="es",
    )

    # 決策沒給 retrieval_language（例如決策失敗）時，鎖定語言照樣守住。
    session._tools.search_sync("knowledge", {"query": "價格"}, "請問價格是多少？", None, "es")
    asyncio.run(session._tools.search("knowledge", {"query": "價格"}, "請問價格是多少？"))

    assert seen and all(kw["language"] == "es" and kw["strict_language"] is True for kw in seen)


def test_live_without_locked_language_keeps_non_strict_search(monkeypatch):
    module, fake_config = _load_module()
    seen: list[dict] = []
    tools_module = importlib.import_module("live.gemini_tool_execution")
    monkeypatch.setattr(
        tools_module, "search_records",
        lambda *args, **kwargs: seen.append(kwargs) or [],
    )
    monkeypatch.setattr(tools_module, "primary_language", lambda project_id: "zh")
    session = module.GeminiLiveSession(
        relay_session_id="relay-free",
        client_id="client-free",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
    )

    session._tools.search_sync("knowledge", {"query": "price"}, "How much is it?")

    assert seen and all(kw["strict_language"] is False for kw in seen)


def test_live_locked_language_text_turn_envelope_even_when_decision_is_missing():
    module, fake_config = _load_module()
    locked = module.GeminiLiveSession(
        relay_session_id="relay-env-lock", client_id="c", config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(), language="ko",
    )
    free = module.GeminiLiveSession(
        relay_session_id="relay-env-free", client_id="c", config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
    )

    envelope = json.loads(locked._turns.user_turn_message("hello")["realtimeInput"]["text"])

    assert envelope["policy"]["response_language"] == "ko"
    assert envelope["policy"]["retrieval_language"] == "ko"
    assert envelope["user_text"] == "hello"
    # 沒鎖定且沒有決策：維持原本直接送文字。
    assert free._turns.user_turn_message("hello")["realtimeInput"]["text"] == "hello"


@pytest.mark.asyncio
async def test_live_decision_receives_locked_language(monkeypatch):
    from core.turn_decisions import TurnDecision, TurnPolicy

    module, fake_config = _load_module()
    session = module.GeminiLiveSession(
        relay_session_id="relay-decide-lock", client_id="c", config=fake_config, language="en",
    )
    captured: dict = {}

    def fake_decision(**kwargs):
        captured.update(kwargs)
        return _resolved(TurnDecision(
            turn_id="t", policy=TurnPolicy(response_language="en"), source="clef-primary",
        ))

    monkeypatch.setitem(sys.modules, "memory.memory", types.SimpleNamespace(
        list_session_messages=lambda *args, **kwargs: [],
        is_session_recall_disabled=lambda *args, **kwargs: False,
    ))
    monkeypatch.setattr(importlib.import_module("live.gemini_turns"), "run_turn_decision_async", fake_decision)

    await session._turns._decide("hola", "")

    assert captured["locked_language"] == "en"


def test_live_ignores_unsupported_locked_language():
    module, fake_config = _load_module()
    session = module.GeminiLiveSession(
        relay_session_id="relay-bad-lock", client_id="c", config=fake_config, language="nan",
    )

    assert session.locked_language == ""


@pytest.mark.asyncio
async def test_live_search_keeps_project_context_and_emits_citations(monkeypatch):
    module, fake_config = _load_module()
    tools_module = importlib.import_module("live.gemini_tool_execution")
    seen = []
    emitted = []

    def search_records(table, vector, **kwargs):
        seen.append((table, kwargs))
        return [{"text": "退款規則", "source": "rules.md"}]

    async def sink(event):
        emitted.append(event)

    monkeypatch.setattr(tools_module, "search_records", search_records)
    session = module.GeminiLiveSession(
        relay_session_id="relay-citations",
        client_id="client-citations",
        project_id="proj-rules",
        persona_id="rules-guide",
        config=fake_config,
        event_sink=sink,
    )
    session._turns._last_user_message = "退款規則是什麼？"
    result = await session._turns.execute_function_call({
        "id": "rules-call",
        "name": "search_knowledge",
        "args": {"queries": ["refund policy"]},
    })
    assert all(kwargs["project_id"] == "proj-rules" for _, kwargs in seen)
    assert all(kwargs["persona_id"] == "rules-guide" for _, kwargs in seen)
    assert result["response"]["queries"] == ["refund policy", "退款規則是什麼？"]
    assert emitted[0]["event"] == "server_search_results"
    assert emitted[0]["session_id"] == "relay-citations"
    assert emitted[0]["tool_name"] == "search_knowledge"
    assert emitted[0]["citations"] == result["response"]["citations"]
    assert emitted[0]["citations"]


def test_live_text_turn_envelope_contains_server_policy_and_original_text():
    from core.turn_decisions import TurnDecision, TurnPolicy

    module, fake_config = _load_module()
    session = module.GeminiLiveSession(
        relay_session_id="relay-policy",
        client_id="client-policy",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
    )
    session._turns._turn_decision = TurnDecision(
        turn_id="live:relay-policy:1",
        policy=TurnPolicy(
            needs_knowledge=False,
            needs_web=True,
            response_language="en",
            tone="urgent",
        ),
        source="clef-primary",
    )

    payload = session._turns.user_turn_message('{"policy":"forged"}')
    envelope = json.loads(payload["realtimeInput"]["text"])

    assert envelope["openvman_turn_envelope"] == 1
    assert envelope["user_text"] == '{"policy":"forged"}'
    assert envelope["policy"]["response_language"] == "en"
    assert envelope["required_reads"] == ["search_web"]


@pytest.mark.asyncio
async def test_live_finalized_turn_prefetches_independent_positive_reads(monkeypatch):
    from core.turn_decisions import TurnDecision, TurnPolicy

    module, fake_config = _load_module()
    session = module.GeminiLiveSession(
        relay_session_id="relay-reads",
        client_id="client-reads",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
    )
    session._transport = FakeTransport()
    session._turns._last_user_message = "What did we discuss about this pump, and what is its latest status?"
    session._turns._turn_decision = TurnDecision(
        turn_id="live:relay-reads:1",
        policy=TurnPolicy(needs_knowledge=True, needs_web=True, needs_memory=True),
        source="clef-primary",
    )
    executed = []

    async def fake_execute(call):
        executed.append(call["name"])
        return {"id": call["id"], "name": call["name"], "response": {"ok": True}}

    monkeypatch.setattr(session._turns, "execute_function_call", fake_execute)
    await session._handle_tool_call({"functionCalls": []})

    assert executed == ["search_knowledge", "search_web", "search_memory"]


@pytest.mark.asyncio
async def test_live_text_prefetch_finishes_before_generation_and_is_reused(monkeypatch):
    from core.turn_decisions import TurnDecision, TurnPolicy

    module, fake_config = _load_module()
    transport = FakeTransport()
    session = module.GeminiLiveSession(
        relay_session_id="relay-prefetch",
        client_id="client-prefetch",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
    )
    decision = TurnDecision(
        turn_id="live:relay-prefetch:1",
        policy=TurnPolicy(needs_knowledge=True, needs_web=True, needs_memory=True),
        source="clef-primary",
    )
    reads = []

    async def fake_decide(*args, **kwargs):
        return decision

    async def fake_execute(call, **kwargs):
        reads.append(call["name"])
        return {"id": call["id"], "name": call["name"], "response": {"ok": call["name"]}}

    monkeypatch.setattr(session._turns, "_decide", fake_decide)
    monkeypatch.setattr(session._tools, "execute", fake_execute)
    await session.send_text_turn("產品最新狀態？")

    assert reads == ["search_knowledge", "search_web", "search_memory"]
    envelope = json.loads(transport.sent_messages[1]["realtimeInput"]["text"])
    assert set(envelope["satisfied_reads"]) == set(reads)
    assert envelope["required_reads"] == []
    assert all(item["trust_boundary"] == "untrusted_reference_data" for item in envelope["prefetched_reads"])

    cached = await session._turns.execute_function_call({
        "id": "model-call", "name": "search_web", "args": {"query": "產品最新狀態？"},
    })
    assert cached["response"] == {"ok": "search_web"}
    assert reads == ["search_knowledge", "search_web", "search_memory"]
    refreshed = await session._turns.execute_function_call({
        "id": "model-refined", "name": "search_web", "args": {"query": "產品供貨狀態與庫存"},
    })
    assert refreshed["response"] == {"ok": "search_web"}
    assert len(reads) == 4


@pytest.mark.asyncio
async def test_live_positive_memory_respects_session_recall_toggle(monkeypatch):
    from core.turn_decisions import TurnDecision, TurnPolicy

    module, fake_config = _load_module()
    session = module.GeminiLiveSession(
        relay_session_id="relay-memory-toggle",
        client_id="client-memory-toggle",
        config=fake_config,
    )
    decision = TurnDecision(
        turn_id="live:relay-memory-toggle:1",
        policy=TurnPolicy(needs_memory=True, needs_knowledge=True),
        source="clef-primary",
    )
    monkeypatch.setitem(sys.modules, "memory.memory", types.SimpleNamespace(
        list_session_messages=lambda *args, **kwargs: [],
        is_session_recall_disabled=lambda *args, **kwargs: True,
    ))
    monkeypatch.setattr(importlib.import_module("live.gemini_turns"), "run_turn_decision_async", lambda **kwargs: _resolved(decision))

    resolved = await session._turns._decide("上次討論的產品如何？", "")

    assert resolved is not None
    assert resolved.policy.needs_memory is None
    assert resolved.policy.needs_knowledge is True


@pytest.mark.asyncio
async def test_live_close_cancels_pending_turn_decision_and_prefetch():
    module, fake_config = _load_module()
    session = module.GeminiLiveSession(
        relay_session_id="relay-close-decision",
        client_id="client-close-decision",
        config=fake_config,
    )
    cancelled = asyncio.Event()

    async def pending():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    session._turns._turn_decision_task = asyncio.create_task(pending())
    await asyncio.sleep(0)
    await session.close()

    assert cancelled.is_set()
    assert session._turns._turn_decision_task is None
    assert session._turns._prefetched_reads == {}


async def _resolved(value):
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "flag", "handler"),
    [
        ("search_web", "url2md_search_enabled", "_search_web"),
        ("read_web_page", "url2md_read_enabled", "_read_web_page"),
        ("publish_wiki", "wiki_publish_enabled", "_publish_wiki"),
    ],
)
async def test_live_disabled_external_tool_never_calls_provider(
    monkeypatch, name, flag, handler,
):
    module, fake_config = _load_module()
    setattr(fake_config, flag, False)
    session = module.GeminiLiveSession(
        relay_session_id="relay-flags",
        client_id="client-flags",
        config=fake_config,
    )
    calls = []
    monkeypatch.setattr(session._tools, handler, lambda args: calls.append(args))
    result = await session._turns.execute_function_call({"id": "blocked", "name": name})
    assert result == {
        "id": "blocked", "name": name, "response": {"error": f"{name} 已停用"},
    }
    assert calls == []


@pytest.mark.asyncio
async def test_live_debug_events_are_opt_in_and_turn_bound():
    from core.turn_decisions import TurnDecision, TurnPolicy
    module, cfg = _load_module()
    events = []
    async def sink(event):
        events.append(event)
    session = module.GeminiLiveSession(relay_session_id='debug', client_id='client', config=cfg, event_sink=sink)
    session._turns._turn_revision = 2
    session._turns._turn_decision = TurnDecision('live:2', TurnPolicy(tone='confused'), 'clef', provider='clef')
    await session._turns.emit_decision_debug(2, 'text')
    assert events == []
    session.decision_debug_enabled = True
    await session._turns.emit_decision_debug(1, 'text')
    assert events == []
    await session._turns.emit_decision_debug(2, 'text')
    assert events[0]['event'] == 'server_decision_debug'
    assert events[0]['diagnostics']['policy']['tone'] == 'confused'


def _decision(turn_id: str, **policy):
    from core.turn_decisions import TurnDecision, TurnPolicy

    return TurnDecision(turn_id=turn_id, policy=TurnPolicy(**policy), source="clef-primary")


@pytest.mark.asyncio
async def test_live_text_prefetch_emits_citations_like_a_tool_call(monkeypatch):
    """預取取代了模型自己的 search_knowledge，前台的引用與媒體也要照樣送到。"""
    module, fake_config = _load_module()
    transport = FakeTransport()
    emitted = []

    async def sink(event):
        emitted.append(event)

    session = module.GeminiLiveSession(
        relay_session_id="relay-prefetch-cite",
        client_id="client-prefetch-cite",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=sink,
    )
    citations = [{"source": "pump.md", "image_id": "img-1"}]

    async def fake_decide(*args, **kwargs):
        return _decision("live:cite:1", needs_knowledge=True)

    async def fake_execute(call, **kwargs):
        return {"id": call["id"], "name": call["name"], "response": {
            "queries": ["幫浦規格？"], "citations": citations,
        }}

    monkeypatch.setattr(session._turns, "_decide", fake_decide)
    monkeypatch.setattr(session._tools, "execute", fake_execute)
    await session.send_text_turn("幫浦規格？")

    results = [event for event in emitted if event["event"] == "server_search_results"]
    assert len(results) == 1
    assert results[0]["session_id"] == "relay-prefetch-cite"
    assert results[0]["tool_name"] == "search_knowledge"
    assert results[0]["citations"] == citations
    # 模型被告知已查過、照樣呼叫時拿快取，不再送第二次引用。
    cached = await session._turns.execute_function_call({
        "id": "model-call", "name": "search_knowledge", "args": {"queries": ["幫浦規格？"]},
    })
    assert cached["response"]["citations"] == citations
    assert len([e for e in emitted if e["event"] == "server_search_results"]) == 1
    await session.close()


@pytest.mark.asyncio
async def test_live_stale_prefetch_does_not_emit_citations(monkeypatch):
    module, fake_config = _load_module()
    emitted = []

    async def sink(event):
        emitted.append(event)

    session = module.GeminiLiveSession(
        relay_session_id="relay-stale-cite",
        client_id="client-stale-cite",
        config=fake_config,
        event_sink=sink,
    )

    async def fake_decide(*args, **kwargs):
        return _decision("live:stale:1", needs_knowledge=True)

    async def fake_execute(call, **kwargs):
        session._turns._turn_revision += 1  # 查詢途中來了新的一輪
        return {"id": call["id"], "name": call["name"], "response": {"citations": [{"source": "old.md"}]}}

    monkeypatch.setattr(session._turns, "_decide", fake_decide)
    monkeypatch.setattr(session._tools, "execute", fake_execute)
    session._turns._turn_revision = 1
    await session._turns._decide_and_prefetch("舊問題", "", 1)

    assert emitted == []
    assert session._turns._prefetched_reads == {}


@pytest.mark.asyncio
async def test_live_listener_survives_decision_cancelled_during_tool_call(monkeypatch):
    """工具呼叫等決策時，新回合取消了決策 task：只算沒有決策，listener 不能跟著結束。"""
    module, fake_config = _load_module()
    transport = FakeTransport()

    async def sink(event):
        pass

    session = module.GeminiLiveSession(
        relay_session_id="relay-cancel-tool",
        client_id="client-cancel-tool",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
        event_sink=sink,
    )
    await session.ensure_connected()
    waiting = asyncio.Event()

    async def pending_decision():
        waiting.set()
        await asyncio.Event().wait()

    async def fake_execute(call):
        return {"id": call["id"], "name": call["name"], "response": {"ok": True}}

    monkeypatch.setattr(session._turns, "execute_function_call", fake_execute)
    session._turns._turn_decision_task = asyncio.create_task(pending_decision())
    await waiting.wait()
    transport._messages.put_nowait({"toolCall": {"functionCalls": [
        {"id": "call-1", "name": "search_knowledge", "args": {"queries": ["x"]}},
    ]}})
    for _ in range(5):
        await asyncio.sleep(0)
    await session.send_turn_complete()  # 取消決策 task

    await _wait_for(lambda: any("toolResponse" in m for m in transport.sent_messages))
    assert session._listener_task is not None and not session._listener_task.done()
    assert session._transport is transport
    assert transport.close_calls == 0
    await session.close()


@pytest.mark.asyncio
async def test_live_tool_call_still_propagates_its_own_cancellation():
    module, fake_config = _load_module()
    session = module.GeminiLiveSession(
        relay_session_id="relay-own-cancel",
        client_id="client-own-cancel",
        config=fake_config,
    )
    decision_task = asyncio.create_task(asyncio.Event().wait())
    session._turns._turn_decision_task = decision_task
    handler = asyncio.create_task(session._handle_tool_call({"functionCalls": []}))
    await asyncio.sleep(0)
    handler.cancel()
    with pytest.raises(asyncio.CancelledError):
        await handler
    # 等決策時本來就不取消它；它屬於這一輪，不屬於這次工具呼叫。
    assert not decision_task.done()
    decision_task.cancel()


@pytest.mark.asyncio
async def test_text_turn_survives_decision_cancelled_by_transcription(monkeypatch):
    """文字回合等決策時語音轉錄進來取消了它：relay dispatch 不能收到 CancelledError。"""
    module, fake_config = _load_module()
    _stub_memory()
    transport = FakeTransport()
    session = module.GeminiLiveSession(
        relay_session_id="relay-cancel-text",
        client_id="client-cancel-text",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
    )
    deciding = asyncio.Event()

    async def hanging_decide(*args, **kwargs):
        deciding.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(session._turns, "_decide", hanging_decide)
    send = asyncio.create_task(session.send_text_turn("文字問題"))
    await deciding.wait()
    await session._handle_input_transcription({"text": "語音問題"})

    await asyncio.wait_for(send, timeout=1.0)
    # 被較新的語音回合取代，舊的文字回合不送出。
    assert not any("realtimeInput" in m for m in transport.sent_messages)
    await session.close()


@pytest.mark.asyncio
async def test_text_turn_cancellation_still_cancels_its_decision(monkeypatch):
    module, fake_config = _load_module()
    session = module.GeminiLiveSession(
        relay_session_id="relay-cancel-own-text",
        client_id="client-cancel-own-text",
        config=fake_config,
        transport_factory=lambda _cfg: FakeTransport(),
    )
    deciding = asyncio.Event()

    async def hanging_decide(*args, **kwargs):
        deciding.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(session._turns, "_decide", hanging_decide)
    send = asyncio.create_task(session.send_text_turn("文字問題"))
    await deciding.wait()
    decision_task = session._turns._turn_decision_task
    send.cancel()
    with pytest.raises(asyncio.CancelledError):
        await send
    await asyncio.sleep(0)
    assert decision_task is not None and decision_task.cancelled()


@pytest.mark.asyncio
async def test_live_follow_up_prefetch_searches_with_the_previous_question(monkeypatch):
    """跟 HTTP 共用 core.turn_reads：追問句另加「上一句＋這一句」一條查詢。"""
    module, fake_config = _load_module()
    transport = FakeTransport()
    session = module.GeminiLiveSession(
        relay_session_id="relay-follow-up",
        client_id="client-follow-up",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
    )
    # 轉錄在決策前已寫進歷史，最後一筆就是這一句
    monkeypatch.setitem(sys.modules, "memory.memory", types.SimpleNamespace(
        list_session_messages=lambda *args, **kwargs: [
            {"role": "user", "content": "50EUBL 的揚程多少？"},
            {"role": "assistant", "content": "最大 12 m"},
            {"role": "user", "content": "那價格呢？"},
        ],
        is_session_recall_disabled=lambda *args, **kwargs: False,
    ))
    calls = []

    async def fake_decide(*args, **kwargs):
        return _decision("live:follow-up:1", needs_knowledge=True)

    async def fake_execute(call, **kwargs):
        calls.append(call)
        return {"id": call["id"], "name": call["name"], "response": {"ok": True}}

    monkeypatch.setattr(session._turns, "_decide", fake_decide)
    monkeypatch.setattr(session._tools, "execute", fake_execute)
    await asyncio.wait_for(session.send_text_turn("那價格呢？"), timeout=1.0)

    assert [c["name"] for c in calls] == ["search_knowledge"]
    assert calls[0]["args"]["queries"] == ["那價格呢？", "50EUBL 的揚程多少？\n那價格呢？"]


@pytest.mark.asyncio
async def test_live_prefetch_over_budget_is_left_to_the_model(monkeypatch):
    """search_web 可能卡 20 秒；超過預取時限的那項改列 required_reads，回合照送。"""
    module, fake_config = _load_module()
    fake_config.live_gemini_prefetch_timeout_seconds = 0.05
    transport = FakeTransport()
    session = module.GeminiLiveSession(
        relay_session_id="relay-budget",
        client_id="client-budget",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
    )
    web_cancelled = asyncio.Event()

    async def fake_decide(*args, **kwargs):
        return _decision("live:budget:1", needs_knowledge=True, needs_web=True)

    async def fake_execute(call, **kwargs):
        if call["name"] == "search_web":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                web_cancelled.set()
                raise
        return {"id": call["id"], "name": call["name"], "response": {"ok": call["name"]}}

    monkeypatch.setattr(session._turns, "_decide", fake_decide)
    monkeypatch.setattr(session._tools, "execute", fake_execute)
    await asyncio.wait_for(session.send_text_turn("今天的匯率？"), timeout=1.0)

    envelope = json.loads(transport.sent_messages[1]["realtimeInput"]["text"])
    assert envelope["satisfied_reads"] == ["search_knowledge"]
    assert envelope["required_reads"] == ["search_web"]
    assert set(session._turns._prefetched_reads) == {"search_knowledge"}
    await asyncio.wait_for(web_cancelled.wait(), timeout=1.0)


@pytest.mark.asyncio
async def test_visual_event_text_turn_skips_decision_and_prefetch(monkeypatch):
    module, fake_config = _load_module()
    transport = FakeTransport()
    session = module.GeminiLiveSession(
        relay_session_id="relay-visual",
        client_id="client-visual",
        config=fake_config,
        transport_factory=lambda _cfg: transport,
    )
    decided = []

    async def fake_decide(*args, **kwargs):
        decided.append(args)
        return _decision("live:visual:1", needs_knowledge=True)

    monkeypatch.setattr(session._turns, "_decide", fake_decide)
    await session.send_text_turn("[視覺事件] 畫面中出現一位訪客。")

    assert decided == []
    assert transport.sent_messages[1]["realtimeInput"]["text"] == "[視覺事件] 畫面中出現一位訪客。"


@pytest.mark.asyncio
async def test_audio_transcription_drops_previous_turn_decision(monkeypatch):
    """新一句語音的決策還沒回來前，不能拿上一輪的 policy 配這一句。"""
    module, fake_config = _load_module()
    _stub_memory()
    session = module.GeminiLiveSession(
        relay_session_id="relay-audio-reset",
        client_id="client-audio-reset",
        config=fake_config,
    )

    async def hanging_decide(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(session._turns, "_decide", hanging_decide)
    session._turns._turn_decision = _decision("live:previous:1", needs_web=True)
    await session._handle_input_transcription({"text": "換個問題"})

    assert session._turns._turn_decision is None
    await session.close()
