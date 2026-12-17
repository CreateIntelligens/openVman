"""Live availability lookup for ASR and TTS engines from existing breakers."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from app.upstream_guard import ASR_BREAKER, TTS_BREAKER

# Catalog / API uses short cloud ids ("gcp", "aws"), while TTSRouterService uses
# "gcp-tts" / "aws-polly". Self-hosted probed TTS nodes in upstream_probe.py
# ("voxcpm", "cosyvoice", "indextts", "indextts-nurse", "gemini-tts") match 1:1.
_TTS_NODE_ALIASES: dict[str, str] = {
    "gcp": "gcp-tts",
    "aws": "aws-polly",
}

# Streaming R2T2 endpoints run on the same hosts probed under "r2t2" / "r2t2-dev",
# so marking the host down disables both batch and stream entries in the menu.
_ASR_NODE_ALIASES: dict[str, str] = {
    "r2t2-live": "r2t2",
    "r2t2-dev-live": "r2t2-dev",
}


def breaker_node_for(kind: Literal["asr", "tts"], engine_id: str) -> str | None:
    """Return the breaker node key for *engine_id*, or None for non-probed virtual ids."""
    cleaned = engine_id.strip()
    if not cleaned:
        return None
    if kind == "tts":
        if cleaned == "auto":
            return None
        return _TTS_NODE_ALIASES.get(cleaned, cleaned)
    if kind == "asr":
        if cleaned == "browser":
            return None
        return _ASR_NODE_ALIASES.get(cleaned, cleaned)
    raise ValueError(f"unsupported engine kind: {kind}")


def is_engine_available(kind: Literal["asr", "tts"], engine_id: str) -> bool:
    """True unless the background probe marked the node down or its breaker is cooling.

    Nodes with no probe or breaker state (e.g. cloud APIs) default to available.
    """
    node = breaker_node_for(kind, engine_id)
    if node is None:
        return True
    breaker = TTS_BREAKER if kind == "tts" else ASR_BREAKER
    return not (breaker.probe_down(node) or breaker.cooling(node) > 0)


def offline_engines(kind: Literal["asr", "tts"], engine_ids: Iterable[str]) -> list[str]:
    """Return the subset of *engine_ids* currently offline or cooling, preserving order."""
    return [engine_id for engine_id in engine_ids if not is_engine_available(kind, engine_id)]
