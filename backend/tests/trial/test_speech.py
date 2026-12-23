"""A visitor's recording becomes text, inside the same limits as the rest of the trial."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from app.auth.embed import RedisDailyCounter, get_rate_limiter
from app.auth.runtime import get_auth_runtime
from app.gateway import ingestion_audio
from app.routes import asr
from app.trial import routes, speech
from tests.trial.test_trial import (  # noqa: F401 - fixtures
    _DEFAULT,
    _SITE,
    _bearer,
    _chat,
    _code,
    _create,
    _key,
    _sql,
    _upload,
    _wait,
    brain,
    client,
    configure,
    start,
)

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

_PATH = "/api/v1/trial/speech"
# 瀏覽器實際的錄法：iPhone Safari 是分段的 mp4／AAC，Chrome 是沒有長度的 webm／Opus。
_FORMATS = {
    "iphone.mp4": ("-c:a", "aac", "-movflags", "empty_moov+frag_keyframe", "-f", "mp4"),
    "chrome.webm": ("-c:a", "libopus", "-f", "webm", "-live", "1"),
    "firefox.ogg": ("-c:a", "libopus", "-f", "ogg"),
    "plain.wav": ("-c:a", "pcm_s16le", "-f", "wav"),
}


def _record(seconds: float, *output: str, source: str = "sine=frequency=300") -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, "-t", str(seconds),
         "-ar", "48000", *output, "pipe:1"],
        capture_output=True, check=True,
    ).stdout


def _say(client, key, content, name="speech.webm"):  # noqa: F811
    return client.post(_PATH, headers=key, files={"file": (name, content)})


@pytest.fixture(scope="module")
def webm() -> bytes:
    return _record(1, *_FORMATS["chrome.webm"])


@pytest.fixture()
def engine(monkeypatch):
    """Stand in for the recognizers; records what each call was given."""
    calls: list[SimpleNamespace] = []
    state = SimpleNamespace(calls=calls, text="你們有哪些服務", provider="breeze", error=None)

    async def transcribe(path, trace_id, preferred=None, **options):
        with open(path, "rb") as handle:
            calls.append(SimpleNamespace(
                path=path, audio=handle.read(), preferred=preferred, **options,
            ))
        if state.error:
            raise state.error
        return SimpleNamespace(content=state.text, provider=state.provider)

    async def routes(*_args):
        return ["zh"]

    async def prompt(*_args):
        return ""

    monkeypatch.setattr(ingestion_audio, "transcribe", transcribe)
    monkeypatch.setattr(asr.language_routes_mod, "effective_routes", routes)
    monkeypatch.setattr(asr.asr_glossary_mod, "project_asr_prompt", prompt)
    state.usage = []
    monkeypatch.setattr(asr, "record_usage_event", lambda **kw: state.usage.append(kw))
    return state


@pytest.mark.parametrize("name", _FORMATS)
def test_every_browser_recording_reaches_the_engine_as_a_short_wav(client, engine, name):  # noqa: F811
    answer = _say(client, _key(_create(client)), _record(2, *_FORMATS[name]), name)
    assert (answer.status_code, answer.json()) == (200, {"text": "你們有哪些服務"})
    assert answer.headers["cache-control"] == "no-store"
    assert answer.headers["access-control-allow-origin"] == _SITE
    [call] = engine.calls
    assert call.audio.startswith(b"RIFF") and 60_000 < len(call.audio) < 70_000
    assert engine.usage[0]["units"] == pytest.approx(2, abs=0.1)


def test_the_file_name_does_not_matter(client, engine, webm):  # noqa: F811
    assert _say(client, _key(_create(client)), webm, "blob").status_code == 200


def test_nothing_is_kept_after_the_answer(client, engine, webm, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(speech, "_MEMORY_DIR", str(tmp_path))
    key = _key(_create(client))
    assert _say(client, key, webm).status_code == 200
    engine.error = RuntimeError("boom")
    assert _code(_say(client, key, webm)) == (503, "SPEECH_UNAVAILABLE")
    assert _code(_say(client, key, b"not audio")) == (415, "UNSUPPORTED_AUDIO")
    assert engine.calls and list(tmp_path.iterdir()) == []


def test_speech_uses_the_project_the_key_points_at(client, brain, engine, webm):  # noqa: F811
    key = _key(_create(client))
    _say(client, key, webm)
    _upload(client, key)
    _wait(client, key, "ready")
    # 頁面自己帶的專案、語言、引擎都不看。
    client.post(_PATH, headers=key, files={"file": ("a.webm", webm)}, data={
        "project_id": _DEFAULT, "provider": "openai", "language_routes": "nan",
    })
    assert [call.project_id for call in engine.calls] == [_DEFAULT, "proj-1"]
    assert engine.calls[0].allowed_providers == engine.calls[1].allowed_providers == {"breeze"}


def test_too_long_or_too_big(start, engine):  # noqa: F811
    client = start(TRIAL_SPEECH_MAX_SECONDS="3", TRIAL_SPEECH_MAX_BYTES="600000")  # noqa: F811
    key = _key(_create(client))
    webm = _FORMATS["chrome.webm"]
    assert _say(client, key, _record(4, *webm)).status_code == 200
    answer = _say(client, key, _record(8, *webm))
    assert _code(answer) == (413, "SPEECH_TOO_LONG") and "3 秒" in answer.json()["detail"]
    # 十分鐘的聲音壓成很小的檔案：只解到超過為止。
    assert _code(_say(client, key, _record(600, "-ac", "1", "-b:a", "6k", *webm, source="anullsrc"))) == (
        413, "SPEECH_TOO_LONG",
    )
    for size in (600_001, 700_000):
        assert _code(_say(client, key, b"\x1aE\xdf\xa3" + b"0" * size)) == (413, "FILE_TOO_LARGE")
    assert len(engine.calls) == 1


@pytest.mark.parametrize(("content", "expected"), [
    (b"", (422, "NO_SPEECH")),
    (b"hello", (415, "UNSUPPORTED_AUDIO")),
    (b"\x1aE\xdf\xa3 broken", (415, "UNSUPPORTED_AUDIO")),
    (b"\x00\x00\x00\x18ftypisom broken", (415, "UNSUPPORTED_AUDIO")),
    (b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n", (415, "UNSUPPORTED_AUDIO")),
    (b"ffconcat version 1.0\nfile /etc/passwd\n", (415, "UNSUPPORTED_AUDIO")),
])
def test_what_is_not_a_recording_never_reaches_an_engine(client, engine, content, expected):  # noqa: F811
    assert _code(_say(client, _key(_create(client)), content)) == expected
    assert engine.calls == []


def test_a_video_or_an_unlisted_codec_is_refused(client, engine):  # noqa: F811
    key = _key(_create(client))
    video = _record(1, "-c:v", "mpeg4", "-f", "matroska", source="testsrc=size=64x64:rate=5")
    flac = _record(1, "-c:a", "flac", "-f", "matroska")
    for content in (video, flac):
        assert _code(_say(client, key, content)) == (415, "UNSUPPORTED_AUDIO")
    assert engine.calls == []


def test_silence_and_a_tap_are_not_sent(client, engine):  # noqa: F811
    key = _key(_create(client))
    for content in (
        _record(2, *_FORMATS["plain.wav"], source="anullsrc"),
        _record(0.1, *_FORMATS["plain.wav"]),
    ):
        assert _code(_say(client, key, content)) == (422, "NO_SPEECH")
    assert engine.calls == []


def test_an_engine_failure_is_never_returned_as_words(client, engine, webm):  # noqa: F811
    key = _key(_create(client))
    engine.text, engine.provider = "（音訊轉錄失敗）", ""
    assert _code(_say(client, key, webm)) == (503, "SPEECH_UNAVAILABLE")
    engine.text, engine.provider = "  ", "breeze"
    assert _code(_say(client, key, webm)) == (422, "NO_SPEECH")
    engine.text = "亂碼\ufffd"
    assert _code(_say(client, key, webm)) == (422, "NO_SPEECH")


def test_daily_limit_counts_only_what_was_recognized(start, engine, webm):  # noqa: F811
    client = start(TRIAL_SPEECH_DAILY_LIMIT="2", TRIAL_RATE_LIMIT_PER_MINUTE="1")  # noqa: F811
    key, other = _key(_create(client, 1)), _key(_create(client, 2))
    assert client.get("/api/v1/trial", headers=key).json()["speech"] == {
        "enabled": True, "max_seconds": 30,
    }
    _say(client, key, b"broken")
    assert [_say(client, key, webm).status_code for _ in range(2)] == [200, 200]
    refused = _say(client, key, webm)
    assert _code(refused) == (429, "SPEECH_LIMIT_REACHED")
    assert int(refused.headers["retry-after"]) > 0
    assert refused.headers["access-control-expose-headers"] == "Retry-After"
    assert len(engine.calls) == 2
    # 別人的次數與自己的對話次數都不受影響。
    assert _say(client, other, webm).status_code == 200
    assert _chat(client, key).status_code == 200


def test_a_broken_counter_never_logs_the_key(client, engine, webm, monkeypatch, caplog):  # noqa: F811
    class Redis:
        def eval(self, *_args):
            raise TimeoutError

    monkeypatch.setattr(routes, "get_daily_counter", lambda: RedisDailyCounter(Redis()))
    key = _key(_create(client))
    assert _say(client, key, webm).status_code == 200
    assert "redis_failed" in caplog.text and key["X-Embed-Key"] not in caplog.text


def test_per_minute_limit(client, engine):  # noqa: F811
    key = _key(_create(client))
    codes = [_code(_say(client, key, b"broken"))[0] for _ in range(11)]
    assert codes == [415] * 10 + [429]


def test_speech_can_be_turned_off_alone(start, engine, webm):  # noqa: F811
    client = start(TRIAL_SPEECH_DAILY_LIMIT="0")  # noqa: F811
    created = _create(client)
    assert created.json()["speech"]["enabled"] is False
    assert _code(_say(client, _key(created), webm)) == (503, "SPEECH_UNAVAILABLE")
    assert _chat(client, _key(created)).status_code == 200
    assert engine.calls == []


def test_the_same_gates_as_the_other_trial_routes(client, engine, webm):  # noqa: F811
    key = _key(_create(client))
    assert _code(_say(client, {**key, "Origin": "https://evil.example"}, webm)) == (
        403, "ORIGIN_NOT_ALLOWED",
    )
    assert _code(_say(client, {"Origin": _SITE}, webm)) == (401, "INVALID_KEY")
    assert _code(_say(client, {**key, "X-Embed-Key": "ovk_nope"}, webm)) == (401, "INVALID_KEY")
    client.put("/api/v1/trial-projects/settings", headers=_bearer("admin"), json={"open": False})
    assert _code(_say(client, key, webm)) == (503, "TRIAL_CLOSED")
    client.put("/api/v1/trial-projects/settings", headers=_bearer("admin"), json={"open": True})
    _sql("UPDATE embed_keys SET expires_at = '2000-01-01T00:00:00+00:00'")
    assert _code(_say(client, key, webm)) == (410, "TRIAL_EXPIRED")
    assert engine.calls == []


def test_ordinary_embed_keys_still_have_no_speech_recognition(client, engine, webm):  # noqa: F811
    record = get_auth_runtime().embed_keys.create(
        label="", project_id=_DEFAULT, allowed_origins=[_SITE],
    )
    key = {"X-Embed-Key": record.key_id, "Origin": _SITE}
    assert _code(_say(client, key, webm)) == (403, "NOT_A_TRIAL")
    trial = _key(_create(client))
    for headers in (key, trial):
        get_rate_limiter().reset()
        assert client.post(
            "/api/v1/asr/transcribe", headers=headers, files={"file": ("a.webm", webm)},
        ).status_code == 403
    assert engine.calls == []


def test_preflight_covers_the_speech_route(client):  # noqa: F811
    _create(client)
    answer = client.options(_PATH, headers={
        "Origin": _SITE, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-embed-key",
    })
    assert answer.status_code == 204
    assert answer.headers["access-control-allow-origin"] == _SITE


def test_a_stuck_decoder_is_stopped(client, engine, webm, monkeypatch):  # noqa: F811
    monkeypatch.setattr(speech, "_TIMEOUT_SECONDS", 0)
    assert _code(_say(client, _key(_create(client)), webm)) == (503, "SPEECH_UNAVAILABLE")
    assert engine.calls == []


def test_recordings_stay_off_the_disk(client, engine, webm, tmp_path, monkeypatch):  # noqa: F811
    memory = tmp_path / "shm"
    memory.mkdir()
    monkeypatch.setattr(speech, "_MEMORY_DIR", str(memory))
    key = _key(_create(client))
    assert _say(client, key, webm).status_code == 200
    assert engine.calls[-1].path.startswith(str(memory))

    # 記憶體快滿時改用硬碟，不能讓語音跟著壞掉。
    monkeypatch.setattr(speech, "_MEMORY_SPARE_BYTES", 1 << 62)
    assert _say(client, key, webm).status_code == 200
    assert not engine.calls[-1].path.startswith(str(memory))
    monkeypatch.setattr(speech, "_MEMORY_SPARE_BYTES", 1)

    # 沒有 /dev/shm 的環境退回一般暫存目錄，不能因此不能用。
    monkeypatch.setattr(speech, "_MEMORY_DIR", str(tmp_path / "missing"))
    assert _say(client, key, webm).status_code == 200
    assert not engine.calls[-1].path.startswith(str(tmp_path / "missing"))


def test_the_log_shows_the_time_spent_before_recognition(client, engine, webm, caplog):  # noqa: F811
    with caplog.at_level(logging.INFO):
        assert _say(client, _key(_create(client)), webm).status_code == 200
    events = [json.loads(r.message) for r in caplog.records if '"trial_speech"' in r.message]
    assert len(events) == 1 and 0 < events[0]["prepare_seconds"] < 30


def test_the_decoder_is_kept_loaded_and_survives_a_failure(monkeypatch):
    tries: list[str] = []
    decoded: list[bytes] = []
    decode = speech._decode

    async def flaky(source, demuxer, seconds):
        tries.append(demuxer)
        if len(tries) == 1:
            raise speech.TrialError("SPEECH_UNAVAILABLE")
        pcm = await decode(source, demuxer, seconds)
        decoded.append(pcm)
        return pcm

    monkeypatch.setattr(speech, "_decode", flaky)

    async def run():
        task = asyncio.create_task(speech.keep_decoder_loaded(0.01))
        for _ in range(500):
            if len(decoded) >= 2:
                break
            await asyncio.sleep(0.02)
        assert not task.done()
        task.cancel()

    asyncio.run(run())
    # 背景工作會吞掉例外，所以數成功解出聲音的次數，不能只數試了幾次。
    assert len(decoded) >= 2 and all(decoded) and set(tries) == {"matroska"}
