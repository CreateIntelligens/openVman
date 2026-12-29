"""The voice menu only offers voices the engine still has."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.providers import voice_catalog

_CFG = SimpleNamespace(
    tts_cosyvoice_url="http://cosy/v1", tts_cosyvoice_api_key="", tts_voxcpm_url="http://vox",
)


def _provider(provider: str, *voices: str, default: str = "") -> dict:
    return {
        "id": provider, "voices": list(voices), "default_voice": default,
        "voice_items": [{"id": voice, "label": voice} for voice in voices],
    }


@pytest.fixture()
def upstream(monkeypatch):
    """What CosyVoice answers, and how often it was asked."""
    monkeypatch.setattr(voice_catalog, "_live_voices", {})
    state = SimpleNamespace(voices=["a", "b"], calls=0)

    async def fetch(*_args):
        state.calls += 1
        return [(voice, voice) for voice in state.voices]

    monkeypatch.setattr(voice_catalog, "fetch_cosyvoice_voices", fetch)
    return state


@pytest.mark.asyncio
async def test_a_voice_the_engine_dropped_is_not_offered(upstream):
    shown = await voice_catalog.hide_missing_voices(
        [_provider("cosyvoice", "gone", "a", "b", default="gone"), _provider("edge-tts", "x")],
        _CFG,
    )
    assert shown[0]["voices"] == ["a", "b"]
    assert [item["id"] for item in shown[0]["voice_items"]] == ["a", "b"]
    assert shown[0]["default_voice"] == "a"
    assert shown[1]["voices"] == ["x"]


@pytest.mark.asyncio
@pytest.mark.parametrize("voices", [[], ["renamed"]])
async def test_an_engine_that_cannot_tell_keeps_its_menu(upstream, voices):
    upstream.voices = voices
    listed = [_provider("cosyvoice", "a", "b", default="a")]
    assert await voice_catalog.hide_missing_voices(listed, _CFG) == listed


@pytest.mark.asyncio
async def test_opening_the_menu_again_does_not_ask_again(upstream):
    for _ in range(3):
        await voice_catalog.hide_missing_voices([_provider("cosyvoice", "a", "gone")], _CFG)
    assert upstream.calls == 1
