import json
from unittest.mock import ANY, MagicMock
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import ValidationError

from app import tts_pronunciation
from app.config import TTSRouterConfig
from app.providers.base import SynthesizeRequest
from app.providers.error_mapping import (
    REASON_AUTH_ERROR,
    REASON_BAD_REQUEST,
    REASON_NETWORK_ERROR,
    REASON_PROVIDER_UNAVAILABLE,
    REASON_RATE_LIMITED,
    classify_voxcpm_error,
)
from app.providers.voxcpm_adapter import (
    VOXCPM_DEFAULT_VOICE,
    VoxCPMAdapter,
    VoxCPMHTTPError,
)

_VOXCPM_URL = "http://voxcpm:8800"
_REAL_CACHED_HEALTH = VoxCPMAdapter._cached_health


@pytest.fixture(autouse=True)
def _healthy_voxcpm(monkeypatch):
    """其他測試只管合成本身：health 一律當作正常。health 的行為在下面另外測。"""
    monkeypatch.setattr(VoxCPMAdapter, "_cached_health", lambda self: "")


def test_voxcpm_adapter_disabled_by_default():
    config = TTSRouterConfig(_env_file=None, tts_voxcpm_url="")
    adapter = VoxCPMAdapter(config)
    assert adapter.enabled is False
    assert adapter.provider_name == "voxcpm"


@pytest.mark.parametrize("value", ["0.4", "2.5"])
def test_voxcpm_speed_env_rejects_invalid_values(monkeypatch, value):
    monkeypatch.setenv("TTS_VOXCPM_SPEED", value)
    with pytest.raises(ValidationError, match="TTS_VOXCPM_SPEED"):
        TTSRouterConfig(_env_file=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("speed", [1.0, 0.8])
@pytest.mark.parametrize("brain_offline", [False, True])
async def test_voxcpm_applies_speed_and_pronunciation_before_hanji(
    monkeypatch, speed, brain_offline,
):
    if speed == 1.0:
        monkeypatch.delenv("TTS_VOXCPM_SPEED", raising=False)
    else:
        monkeypatch.setenv("TTS_VOXCPM_SPEED", str(speed))
    monkeypatch.setattr(tts_pronunciation, "_cache", {})
    cfg = TTSRouterConfig(
        _env_file=None,
        tts_voxcpm_url="http://vox.invalid",
        brain_chat_url="http://brain.invalid",
        gateway_internal_token="mock-token",
        TTS_HANJI_CONVERT_URL="http://hanji.invalid/convert",
        TTS_HANJI_CONVERT_ENABLED=True,
    )
    sent = {}
    hanji_input = []
    sync_client, async_client = httpx.Client, httpx.AsyncClient

    def handle(request):
        if request.url.host == "brain.invalid":
            assert request.url.params["project_id"] == "p"
            if brain_offline:
                raise httpx.ConnectError("offline", request=request)
            return httpx.Response(200, json={
                "entries": [{"word": "哺乳室", "lomaji": "tshī-ling-sik"}],
                "version": "a" * 12,
            })
        if request.url.host == "hanji.invalid":
            text = request.url.params["text"]
            hanji_input.append(text)
            return httpx.Response(200, json={
                "converted": text.replace("哺乳室", "飼奶室"),
                "version": request.url.params["version"],
            })
        assert request.url.host == "vox.invalid"
        sent[request.url.path] = request.content
        return httpx.Response(200, content=b"audio")

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "Client", lambda **kw: sync_client(transport=transport, **kw))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(transport=transport, **kw))
    adapter = VoxCPMAdapter(cfg)
    request = SynthesizeRequest(text="哺乳室", usage_scope={"project_id": "p"})
    assert adapter.synthesize(request).audio_bytes == b"audio"
    stream = await adapter.open_stream(request)
    assert b"".join([chunk async for chunk in stream]) == b"audio"

    expected = "哺乳室" if brain_offline else "{哺乳室|tshī-ling-sik}"
    assert hanji_input == [expected, expected]
    assert request.text == "哺乳室"
    converted = expected.replace("哺乳室", "飼奶室")
    payload = json.loads(sent["/api/v1/tts/synthesize"])
    assert payload["text"] == converted
    if speed == 1.0:
        assert "speed" not in payload
    else:
        assert payload["speed"] == speed
    form = parse_qs(sent["/api/v1/synthesize/stream"].decode())
    assert form["text"] == [converted]
    assert form["speed"] == [str(speed)]


def test_voxcpm_adapter_synthesis_success(monkeypatch):
    config = TTSRouterConfig(
        _env_file=None,
        tts_voxcpm_url="http://10.9.0.37:8800/",
        tts_voxcpm_api_key="secret",
    )
    adapter = VoxCPMAdapter(config)

    mock_response = httpx.Response(
        status_code=200,
        content=b"mock-mp3-bytes",
        headers={"content-type": "audio/mpeg", "X-Request-ID": "abc"},
    )
    mock_post = MagicMock(return_value=mock_response)
    monkeypatch.setattr(adapter._client, "post", mock_post)

    res = adapter.synthesize(
        SynthesizeRequest(text="你好", voice_hint="voxcpm2-cosy-teen-female-01")
    )

    assert res.audio_bytes == b"mock-mp3-bytes"
    assert res.content_type == "audio/mpeg"
    assert res.provider == "voxcpm"
    assert res.route_target == "voxcpm"
    assert res.raw_metadata["request_id"] == "abc"

    # CastVoice 端點收 JSON 且 voice_id 保留 voxcpm2- 前綴；studio 的
    # /api/v1/synthesize 收 multipart 並固定回 48 kHz WAV，同一句 49 字
    # 實測 1.38 MB 對 155 KB，差 9 倍，所以整段合成不走那邊。
    mock_post.assert_called_once_with(
        "http://10.9.0.37:8800/api/v1/tts/synthesize",
        json={
            "text": "你好",
            "voice_id": "voxcpm2-cosy-teen-female-01",
        },
        headers={"Authorization": "Bearer secret"},
        timeout=ANY,
    )
    timeout = mock_post.call_args.kwargs["timeout"]
    # 連線 2 秒；兩個字的整站預算約 10 秒（base 10 + 每字 0.1），httpx 多留 1 秒收尾。
    assert timeout.connect == 2.0
    assert 10.0 < timeout.read < 12.0


def test_voxcpm_adapter_default_voice_and_no_auth_header(monkeypatch):
    config = TTSRouterConfig(
        _env_file=None,
        tts_voxcpm_url=_VOXCPM_URL,
        tts_voxcpm_api_key="",
    )
    adapter = VoxCPMAdapter(config)
    mock_post = MagicMock(
        return_value=httpx.Response(status_code=200, content=b"x"),
    )
    monkeypatch.setattr(adapter._client, "post", mock_post)

    adapter.synthesize(SynthesizeRequest(text="你好"))

    assert mock_post.call_args.kwargs["json"]["voice_id"] == VOXCPM_DEFAULT_VOICE
    assert mock_post.call_args.kwargs["headers"] == {}


def test_voxcpm_adapter_env_default_voice(monkeypatch):
    config = TTSRouterConfig(
        _env_file=None,
        tts_voxcpm_url=_VOXCPM_URL,
        tts_voxcpm_default_voice="barbet-hung-yi-lee",
    )
    adapter = VoxCPMAdapter(config)
    mock_post = MagicMock(
        return_value=httpx.Response(status_code=200, content=b"x"),
    )
    monkeypatch.setattr(adapter._client, "post", mock_post)

    adapter.synthesize(SynthesizeRequest(text="你好"))

    assert mock_post.call_args.kwargs["json"]["voice_id"] == "barbet-hung-yi-lee"


def test_voxcpm_adapter_synthesis_http_error(monkeypatch):
    config = TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL)
    adapter = VoxCPMAdapter(config)

    mock_response = httpx.Response(
        status_code=400,
        json={"error": "voice_not_found", "message": "找不到語音 nope"},
    )
    monkeypatch.setattr(adapter._client, "post", MagicMock(return_value=mock_response))

    with pytest.raises(VoxCPMHTTPError) as exc_info:
        adapter.synthesize(SynthesizeRequest(text="你好", voice_hint="nope"))

    assert exc_info.value.status_code == 400
    assert "voice_not_found" in exc_info.value.detail


def test_voxcpm_adapter_request_error_maps_to_503(monkeypatch):
    config = TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL)
    adapter = VoxCPMAdapter(config)
    monkeypatch.setattr(
        adapter._client,
        "post",
        MagicMock(side_effect=httpx.ConnectError("refused")),
    )

    with pytest.raises(VoxCPMHTTPError) as exc_info:
        adapter.synthesize(SynthesizeRequest(text="你好"))

    assert exc_info.value.status_code == 503


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (400, REASON_BAD_REQUEST),
        (401, REASON_AUTH_ERROR),
        (429, REASON_RATE_LIMITED),
        (503, REASON_PROVIDER_UNAVAILABLE),
    ],
)
def test_classify_voxcpm_error_by_status(status_code, expected):
    assert classify_voxcpm_error(VoxCPMHTTPError(status_code, "x")) == expected


def test_classify_voxcpm_error_network():
    assert classify_voxcpm_error(httpx.ConnectError("refused")) == REASON_NETWORK_ERROR


@pytest.mark.asyncio
async def test_voxcpm_adapter_open_stream_success(monkeypatch):
    config = TTSRouterConfig(
        _env_file=None,
        tts_voxcpm_url="http://10.9.0.37:8800/",
        tts_voxcpm_api_key="secret",
    )
    adapter = VoxCPMAdapter(config)

    class FakeResponse:
        status_code = 200

        async def aiter_bytes(self):
            yield b"RIFF-header"
            yield b"pcm-chunk-1"
            yield b"pcm-chunk-2"

        async def aclose(self):
            pass

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            self.closed = False

        def build_request(self, method, url, data=None, headers=None):
            return {"method": method, "url": url, "data": data, "headers": headers}

        async def send(self, req, stream=False):
            assert req["method"] == "POST"
            assert req["url"] == "http://10.9.0.37:8800/api/v1/synthesize/stream"
            assert req["data"]["engine_id"] == "voxcpm2"
            assert req["data"]["text"] == "你好"
            assert req["data"]["reference_preset_id"] == "cosy-teen-female-01"
            assert req["headers"] == {"Authorization": "Bearer secret"}
            assert stream is True
            return FakeResponse()

        async def aclose(self):
            self.closed = True

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    stream = await adapter.open_stream(
        SynthesizeRequest(text="你好", voice_hint="voxcpm2-cosy-teen-female-01")
    )
    chunks = [chunk async for chunk in stream]
    assert chunks == [b"RIFF-header", b"pcm-chunk-1", b"pcm-chunk-2"]


@pytest.mark.asyncio
async def test_voxcpm_adapter_open_stream_http_error(monkeypatch):
    config = TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL)
    adapter = VoxCPMAdapter(config)

    class FakeErrorResponse:
        status_code = 400

        async def aread(self):
            return b"preset not found"

        async def aclose(self):
            pass

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        def build_request(self, method, url, **kwargs):
            return {}

        async def send(self, req, stream=False):
            return FakeErrorResponse()

        async def aclose(self):
            pass

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    with pytest.raises(VoxCPMHTTPError) as exc_info:
        await adapter.open_stream(SynthesizeRequest(text="你好"))

    assert exc_info.value.status_code == 400
    assert "preset not found" in exc_info.value.detail


@pytest.mark.asyncio
async def test_voxcpm_adapter_open_stream_network_error(monkeypatch):
    config = TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL)
    adapter = VoxCPMAdapter(config)

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        def build_request(self, method, url, **kwargs):
            return {}

        async def send(self, req, stream=False):
            raise httpx.ConnectError("network down")

        async def aclose(self):
            pass

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    with pytest.raises(VoxCPMHTTPError) as exc_info:
        await adapter.open_stream(SynthesizeRequest(text="你好"))

    assert exc_info.value.status_code == 503


def test_the_two_endpoints_use_their_own_naming_and_transport():
    """兩個端點是兩套 API，各自的欄位名與命名空間不能混用。

    CastVoice 收 JSON + voice_id（帶 voxcpm2- 前綴），studio 收 multipart +
    reference_preset_id（不帶前綴）。拿錯一邊的名字會 voice_not_found。
    """
    config = TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL)
    adapter = VoxCPMAdapter(config)
    request = SynthesizeRequest(text="你好", voice_hint="voxcpm2-cosy-teen-female-01")

    assert adapter._build_payload(request) == {
        "text": "你好",
        "voice_id": "voxcpm2-cosy-teen-female-01",
    }
    stream_form = adapter._build_stream_form(request)
    assert stream_form["engine_id"] == "voxcpm2"
    assert stream_form["reference_preset_id"] == "cosy-teen-female-01"

    assert adapter._url.endswith("/api/v1/tts/synthesize")
    assert adapter._stream_url.endswith("/api/v1/synthesize/stream")


class TestInferenceTimesteps:
    """去噪步數直接決定合成時間，不該寫死在 adapter 裡。"""

    def test_defaults_to_the_deployment_value(self):
        adapter = VoxCPMAdapter(TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL))
        form = adapter._build_stream_form(SynthesizeRequest(text="你好"))
        # 非部署預設值會退出 CUDA graph 走 eager，比多算幾步還貴。
        assert form["inference_timesteps"] == "10"

    def test_config_overrides_the_default(self):
        adapter = VoxCPMAdapter(TTSRouterConfig(
            _env_file=None, tts_voxcpm_url=_VOXCPM_URL,
            tts_voxcpm_inference_timesteps=30,
        ))
        form = adapter._build_stream_form(SynthesizeRequest(text="你好"))
        assert form["inference_timesteps"] == "30"

    def test_only_the_streaming_endpoint_takes_this_field(self):
        """CastVoice 端點不吃 inference_timesteps，送過去也沒用。"""
        adapter = VoxCPMAdapter(TTSRouterConfig(
            _env_file=None, tts_voxcpm_url=_VOXCPM_URL,
            tts_voxcpm_inference_timesteps=20,
        ))
        assert adapter._build_stream_form(
            SynthesizeRequest(text="你好"),
        )["inference_timesteps"] == "20"
        assert "inference_timesteps" not in adapter._build_payload(
            SynthesizeRequest(text="你好"),
        )


class TestHealthGate:
    """推論 worker 死掉時 health 回 503：直接失敗退到 Edge，不等合成逾時 120 秒。"""

    @pytest.fixture(autouse=True)
    def _real_health(self, monkeypatch):
        monkeypatch.setattr(VoxCPMAdapter, "_cached_health", _REAL_CACHED_HEALTH)

    def _adapter(self):
        return VoxCPMAdapter(TTSRouterConfig(tts_voxcpm_url=_VOXCPM_URL))

    def test_dead_worker_fails_fast_without_synthesizing(self, monkeypatch):
        adapter = self._adapter()
        monkeypatch.setattr(httpx, "get", MagicMock(return_value=httpx.Response(
            503, json={"status": "worker_dead", "worker": {"alive": False}},
        )))
        post = MagicMock()
        monkeypatch.setattr(adapter._client, "post", post)

        with pytest.raises(VoxCPMHTTPError) as exc:
            adapter.synthesize(SynthesizeRequest(text="你好"))

        assert exc.value.status_code == 503
        post.assert_not_called()

    def test_unreachable_health_fails_fast(self, monkeypatch):
        adapter = self._adapter()
        monkeypatch.setattr(httpx, "get", MagicMock(side_effect=httpx.ConnectError("refused")))
        with pytest.raises(VoxCPMHTTPError):
            adapter.synthesize(SynthesizeRequest(text="你好"))

    def test_healthy_result_is_cached(self, monkeypatch):
        adapter = self._adapter()
        get = MagicMock(return_value=httpx.Response(200, json={"status": "ok"}))
        monkeypatch.setattr(httpx, "get", get)
        monkeypatch.setattr(adapter._client, "post", MagicMock(return_value=httpx.Response(200, content=b"mp3")))

        adapter.synthesize(SynthesizeRequest(text="一"))
        adapter.synthesize(SynthesizeRequest(text="二"))

        assert get.call_count == 1

    @pytest.mark.asyncio
    async def test_stream_checks_health_too(self, monkeypatch):
        adapter = self._adapter()

        class DeadHealthClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, *args, **kwargs):
                return httpx.Response(503, json={"status": "worker_dead"})

        monkeypatch.setattr(httpx, "AsyncClient", DeadHealthClient)
        with pytest.raises(VoxCPMHTTPError) as exc:
            await adapter.open_stream(SynthesizeRequest(text="你好"))
        assert exc.value.status_code == 503


def _recording_client(statuses, error_body=b"unknown field sample_rate"):
    sent = []

    class FakeResponse:
        def __init__(self, status):
            self.status_code = status

        async def aiter_bytes(self):
            yield b"RIFF"

        async def aread(self):
            return error_body

        async def aclose(self):
            pass

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        def build_request(self, method, url, data=None, headers=None):
            return {"data": dict(data)}

        async def send(self, req, stream=False):
            sent.append(req["data"])
            return FakeResponse(statuses[len(sent) - 1])

        async def aclose(self):
            pass

    return FakeAsyncClient, sent


@pytest.mark.asyncio
async def test_open_stream_asks_voxcpm_for_16k(monkeypatch):
    # 2026-10-14 GB10 起可直接輸出 16 kHz，format=pcm16k 時就不用我們這端重採樣。
    adapter = VoxCPMAdapter(TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL))
    client, sent = _recording_client([200])
    monkeypatch.setattr(httpx, "AsyncClient", client)

    stream = await adapter.open_stream(SynthesizeRequest(text="你好"), sample_rate=16000)
    assert [c async for c in stream] == [b"RIFF"]
    assert sent[0]["sample_rate"] == "16000"


@pytest.mark.asyncio
async def test_node_without_16k_support_falls_back_to_48k(monkeypatch):
    adapter = VoxCPMAdapter(TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL))
    client, sent = _recording_client([422, 200])
    monkeypatch.setattr(httpx, "AsyncClient", client)

    stream = await adapter.open_stream(SynthesizeRequest(text="你好"), sample_rate=16000)
    assert [c async for c in stream] == [b"RIFF"]
    assert "sample_rate" in sent[0] and "sample_rate" not in sent[1]


@pytest.mark.asyncio
async def test_default_stream_does_not_send_sample_rate(monkeypatch):
    adapter = VoxCPMAdapter(TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL))
    client, sent = _recording_client([200])
    monkeypatch.setattr(httpx, "AsyncClient", client)

    stream = await adapter.open_stream(SynthesizeRequest(text="你好"))
    [c async for c in stream]
    assert "sample_rate" not in sent[0]


@pytest.mark.asyncio
async def test_other_validation_errors_are_not_retried(monkeypatch):
    # PR Agent 2026-10-14：422 也可能是別的欄位錯，那時重送只是多等一次、錯誤照舊。
    adapter = VoxCPMAdapter(TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL))
    client, sent = _recording_client([422, 200], error_body=b"reference_preset_id not found")
    monkeypatch.setattr(httpx, "AsyncClient", client)

    with pytest.raises(VoxCPMHTTPError) as exc_info:
        await adapter.open_stream(SynthesizeRequest(text="你好"), sample_rate=16000)
    assert exc_info.value.status_code == 422
    assert len(sent) == 1


def test_voxcpm_adapter_sends_model_id_only_when_chosen(monkeypatch):
    adapter = VoxCPMAdapter(TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL))
    mock_post = MagicMock(return_value=httpx.Response(status_code=200, content=b"x"))
    monkeypatch.setattr(adapter._client, "post", mock_post)

    adapter.synthesize(SynthesizeRequest(text="你好"))
    assert "model_id" not in mock_post.call_args.kwargs["json"]

    adapter.synthesize(SynthesizeRequest(text="你好", model_id="lora::vh387-hayley-mix"))
    assert mock_post.call_args.kwargs["json"]["model_id"] == "lora::vh387-hayley-mix"


class TestStreamQueuePolicy:
    """即時串流遇到滿載就換下一家，不在 VoxCPM 排隊白等首音逾時。"""

    def test_stream_asks_voxcpm_not_to_queue_by_default(self):
        adapter = VoxCPMAdapter(TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL))
        form = adapter._build_stream_form(SynthesizeRequest(text="你好"))
        assert form["queue"] == "reject"

    def test_config_can_restore_queueing(self):
        adapter = VoxCPMAdapter(TTSRouterConfig(
            _env_file=None, tts_voxcpm_url=_VOXCPM_URL, tts_voxcpm_stream_queue="wait",
        ))
        assert adapter._build_stream_form(SynthesizeRequest(text="你好"))["queue"] == "wait"

    def test_whole_sentence_synthesis_keeps_the_server_default(self):
        adapter = VoxCPMAdapter(TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL))
        assert "queue" not in adapter._build_payload(SynthesizeRequest(text="你好"))


class TestBusyRetry:
    """reject 回 429 時先等一下重試，常常只差一句就有空位，不要馬上換掉聲音。"""

    def _adapter(self, **overrides):
        return VoxCPMAdapter(TTSRouterConfig(
            _env_file=None, tts_voxcpm_url=_VOXCPM_URL,
            tts_voxcpm_busy_retry_seconds=0, **overrides,
        ))

    def test_does_not_retry_by_default(self):
        adapter = VoxCPMAdapter(TTSRouterConfig(_env_file=None, tts_voxcpm_url=_VOXCPM_URL))
        assert adapter._config.tts_voxcpm_busy_retries == 0

    @pytest.mark.asyncio
    async def test_busy_then_free_succeeds_without_switching_engine(self, monkeypatch):
        adapter = self._adapter(tts_voxcpm_busy_retries=2)
        attempts = []

        async def fake_send(form):
            attempts.append(form)
            if len(attempts) < 3:
                raise VoxCPMHTTPError(429, "busy")
            return "stream"

        monkeypatch.setattr(adapter, "_send_stream", fake_send)
        assert await adapter._send_stream_retrying_busy({"queue": "reject"}) == "stream"
        assert len(attempts) == 3

    @pytest.mark.asyncio
    async def test_gives_up_after_the_configured_retries(self, monkeypatch):
        adapter = self._adapter(tts_voxcpm_busy_retries=2)
        attempts = []

        async def fake_send(form):
            attempts.append(form)
            raise VoxCPMHTTPError(429, "busy")

        monkeypatch.setattr(adapter, "_send_stream", fake_send)
        with pytest.raises(VoxCPMHTTPError):
            await adapter._send_stream_retrying_busy({})
        assert len(attempts) == 3

    @pytest.mark.asyncio
    async def test_other_errors_are_not_retried(self, monkeypatch):
        adapter = self._adapter(tts_voxcpm_busy_retries=2)
        attempts = []

        async def fake_send(form):
            attempts.append(form)
            raise VoxCPMHTTPError(503, "down")

        monkeypatch.setattr(adapter, "_send_stream", fake_send)
        with pytest.raises(VoxCPMHTTPError):
            await adapter._send_stream_retrying_busy({})
        assert len(attempts) == 1

    @pytest.mark.asyncio
    async def test_retries_stop_before_the_first_audio_deadline(self, monkeypatch):
        adapter = VoxCPMAdapter(TTSRouterConfig(
            _env_file=None, tts_voxcpm_url=_VOXCPM_URL,
            tts_voxcpm_busy_retries=10, tts_voxcpm_busy_retry_seconds=3,
            tts_stream_first_byte_seconds=5,
        ))
        attempts = []

        async def fake_send(form):
            attempts.append(form)
            raise VoxCPMHTTPError(429, "busy")

        clock = [100.0]

        async def fake_sleep(seconds):
            clock[0] += seconds

        monkeypatch.setattr(adapter, "_send_stream", fake_send)
        monkeypatch.setattr("app.providers.voxcpm_adapter.asyncio.sleep", fake_sleep)
        monkeypatch.setattr("app.providers.voxcpm_adapter.monotonic", lambda: clock[0])
        with pytest.raises(VoxCPMHTTPError):
            await adapter._send_stream_retrying_busy({})
        # 3 秒等待＋1 秒保留：5 秒上限內只能再試一次。
        assert len(attempts) == 2
