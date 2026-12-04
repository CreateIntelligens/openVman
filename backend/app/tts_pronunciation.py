"""Read and apply the project's VoxCPM pronunciation overrides."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from threading import Lock
from time import monotonic

import httpx

from app.config import TTSRouterConfig

logger = logging.getLogger(__name__)

_CACHE_SECONDS = 60.0
_TIMEOUT_SECONDS = 0.8
_BRACES = re.compile(r"([{}｛｝])")


@dataclass(frozen=True, slots=True)
class PronunciationTable:
    entries: tuple[tuple[str, str], ...] = ()
    # None 代表查詢失敗，避免將這次照原文合成的音檔存進正常快取。
    version: str | None = None


_UNAVAILABLE = PronunciationTable()
_EMPTY = PronunciationTable(version="")
_cache: dict[str, tuple[float, PronunciationTable]] = {}
_cache_lock = Lock()


def _cached(project_id: str, now: float) -> PronunciationTable | None:
    cached = _cache.get(project_id)
    if cached and now - cached[0] < _CACHE_SECONDS:
        return cached[1]
    return None


def _remember(
    project_id: str, started: float, response: httpx.Response,
) -> PronunciationTable:
    response.raise_for_status()
    body = response.json()
    version = body["version"]
    entries = tuple((entry["word"], entry["lomaji"]) for entry in body["entries"])
    if (
        not isinstance(version, str)
        or (version and not re.fullmatch(r"[0-9a-f]{12}", version))
        or (entries and not version)
        or any(not isinstance(word, str) or not isinstance(lomaji, str) for word, lomaji in entries)
    ):
        raise ValueError("Invalid TTS pronunciation response")
    table = PronunciationTable(entries=entries, version=version)
    with _cache_lock:
        previous = _cache.get(project_id)
        # 同步與非同步可能同時刷新，較早發出的請求不能蓋掉較新的版本。
        if previous and previous[0] > started:
            return previous[1]
        _cache[project_id] = (started, table)
    return table


def _endpoint(config: TTSRouterConfig) -> str:
    return f"{config.resolved_brain_chat_url.rstrip('/')}/brain/internal/tts-pronunciation"


def project_pronunciation(project_id: str, config: TTSRouterConfig) -> PronunciationTable:
    if not project_id:
        return _EMPTY
    if not config.gateway_internal_token:
        return _UNAVAILABLE
    started = monotonic()
    cached = _cached(project_id, started)
    if cached is not None:
        return cached
    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS) as client:
            response = client.get(
                _endpoint(config),
                params={"project_id": project_id},
                headers={"X-Internal-Token": config.gateway_internal_token},
            )
        return _remember(project_id, started, response)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        logger.warning("TTS pronunciation unavailable: %s", type(exc).__name__)
        return _UNAVAILABLE


async def project_pronunciation_async(
    project_id: str, config: TTSRouterConfig,
) -> PronunciationTable:
    if not project_id:
        return _EMPTY
    if not config.gateway_internal_token:
        return _UNAVAILABLE
    started = monotonic()
    cached = _cached(project_id, started)
    if cached is not None:
        return cached
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS), httpx.AsyncClient(
            timeout=_TIMEOUT_SECONDS,
        ) as client:
            response = await client.get(
                _endpoint(config),
                params={"project_id": project_id},
                headers={"X-Internal-Token": config.gateway_internal_token},
            )
        return _remember(project_id, started, response)
    except (TimeoutError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        logger.warning("TTS pronunciation unavailable: %s", type(exc).__name__)
        return _UNAVAILABLE


def apply_pronunciation(text: str, entries: list[tuple[str, str]]) -> str:
    if not entries:
        return text
    words = dict(entries)
    pattern = re.compile("|".join(map(re.escape, sorted(words, key=len, reverse=True))))

    parts = _BRACES.split(text)
    depth = 0
    for index, part in enumerate(parts):
        if index % 2:
            depth = depth + 1 if part in "{｛" else max(depth - 1, 0)
        elif not depth:
            parts[index] = pattern.sub(
                lambda match: f"{{{match[0]}|{words[match[0]]}}}", part,
            )
    return "".join(parts)
