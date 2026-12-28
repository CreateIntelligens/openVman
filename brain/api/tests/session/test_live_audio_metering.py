"""Metering a visitor's audio must never stop it, and must not fail in silence."""

from __future__ import annotations

import base64
from types import SimpleNamespace

from live.gemini_audio import GeminiLiveAudio


def _audio(session_id: str) -> GeminiLiveAudio:
    context = SimpleNamespace(session_id=session_id, project_id="p")
    return GeminiLiveAudio(context, audio_language_id=False)


def test_a_metering_failure_is_logged_once_per_conversation(caplog):
    first, second = _audio("one"), _audio("two")
    with caplog.at_level("WARNING", logger="brain.live.gemini_live"):
        for _ in range(3):
            first.track_input("a", "audio/pcm;rate=16000")  # 不是合法的 base64
        second.track_input("a", "audio/pcm;rate=16000")
    messages = [record.getMessage() for record in caplog.records]
    assert [m.split()[1] for m in messages] == ["session=one", "session=two"]

    first.track_input(base64.b64encode(bytes(32_000)).decode(), "audio/pcm;rate=16000")
    assert first._input_audio_seconds == 1.0
