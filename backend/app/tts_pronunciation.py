"""Read and apply the project's VoxCPM pronunciation overrides."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from threading import Lock
from time import monotonic

import httpx

from app.config import TTSRouterConfig

logger = logging.getLogger("backend")

_CACHE_SECONDS = 60.0
# 查表失敗（Brain 慢或掛掉）只記一小段時間，免得每次合成都再付一次逾時。
_FAILURE_SECONDS = 10.0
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
_spoken_cache: dict[str, tuple[float, PronunciationTable]] = {}
_spoken_cache_lock = Lock()


def _cached_from(
    cache: dict[str, tuple[float, PronunciationTable]],
    project_id: str,
    now: float,
) -> PronunciationTable | None:
    cached = cache.get(project_id)
    if cached and now - cached[0] < _CACHE_SECONDS:
        return cached[1]
    return None


def _remember_into(
    cache: dict[str, tuple[float, PronunciationTable]],
    lock: Lock,
    project_id: str,
    started: float,
    response: httpx.Response,
    key_field: str,
    value_field: str,
) -> PronunciationTable:
    response.raise_for_status()
    body = response.json()
    version = body["version"]
    entries = tuple((entry[key_field], entry[value_field]) for entry in body["entries"])
    if (
        not isinstance(version, str)
        or (version and not re.fullmatch(r"[0-9a-f]{12}", version))
        or (entries and not version)
        or any(not isinstance(word, str) or not isinstance(lomaji, str) for word, lomaji in entries)
    ):
        raise ValueError("Invalid TTS pronunciation response")
    table = PronunciationTable(entries=entries, version=version)
    with lock:
        previous = cache.get(project_id)
        # 同步與非同步可能同時刷新，較早發出的請求不能蓋掉較新的版本。
        if previous and previous[0] > started:
            return previous[1]
        cache[project_id] = (started, table)
    return table


def _endpoint(config: TTSRouterConfig) -> str:
    return f"{config.resolved_brain_chat_url.rstrip('/')}/brain/internal/tts-pronunciation"


def _spoken_endpoint(config: TTSRouterConfig) -> str:
    return f"{config.resolved_brain_chat_url.rstrip('/')}/brain/internal/tts-spoken"


def project_pronunciation(project_id: str, config: TTSRouterConfig) -> PronunciationTable:
    if not project_id:
        return _EMPTY
    if not config.gateway_internal_token:
        return _UNAVAILABLE
    started = monotonic()
    cached = _cached_from(_cache, project_id, started)
    if cached is not None:
        return cached
    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS) as client:
            response = client.get(
                _endpoint(config),
                params={"project_id": project_id},
                headers={"X-Internal-Token": config.gateway_internal_token},
            )
        return _remember_into(_cache, _cache_lock, project_id, started, response, "word", "lomaji")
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
    cached = _cached_from(_cache, project_id, started)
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
        return _remember_into(_cache, _cache_lock, project_id, started, response, "word", "lomaji")
    except (TimeoutError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        logger.warning("TTS pronunciation unavailable: %s", type(exc).__name__)
        return _UNAVAILABLE


async def project_spoken_async(
    project_id: str, config: TTSRouterConfig,
) -> PronunciationTable:
    """Fetch and cache the project's general spoken rewrite table (``TTS_SPOKEN.md``)."""
    if not project_id or not config.gateway_internal_token:
        return _EMPTY
    started = monotonic()
    cached = _cached_from(_spoken_cache, project_id, started)
    if cached is not None:
        return cached
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS), httpx.AsyncClient(
            timeout=_TIMEOUT_SECONDS,
        ) as client:
            response = await client.get(
                _spoken_endpoint(config),
                params={"project_id": project_id},
                headers={"X-Internal-Token": config.gateway_internal_token},
            )
        return _remember_into(
            _spoken_cache, _spoken_cache_lock, project_id, started, response, "source", "spoken",
        )
    except (TimeoutError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        logger.warning("TTS spoken overrides unavailable: %s", type(exc).__name__)
        with _spoken_cache_lock:
            previous = _spoken_cache.get(project_id)
            if previous and previous[0] > started:
                # 等待期間別的請求已經存了較新的結果。
                return previous[1]
            # 上次取到的表比原文接近正確念法，Brain 一時逾時就繼續用它。
            fallback = (
                previous[1] if previous and previous[1].version is not None else _UNAVAILABLE
            )
            # 時間戳往前挪，讓這筆結果只剩 _FAILURE_SECONDS 的壽命，之後再重試。
            _spoken_cache[project_id] = (
                started - (_CACHE_SECONDS - _FAILURE_SECONDS), fallback,
            )
        return fallback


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


def _spoken_token_pattern(source: str) -> str:
    """Build an ASCII-boundary-aware regex for a spoken override key."""
    left = (
        "(?<![A-Za-z])"
        if source[0].isascii() and source[0].isalpha()
        else "(?<![A-Za-z0-9])"
        if source[0].isascii() and source[0].isdigit()
        else ""
    )
    right = (
        "(?![A-Za-z])"
        if source[-1].isascii() and source[-1].isalpha()
        else "(?![A-Za-z0-9])"
        if source[-1].isascii() and source[-1].isdigit()
        else ""
    )
    return f"{left}{re.escape(source)}{right}"


def split_spoken_overrides(
    text: str, entries: Sequence[tuple[str, str]],
) -> list[tuple[bool, str]]:
    """Split text into ``(is_override, segment)`` pairs, matching longest keys first."""
    if not text:
        return []
    words = {source: spoken for source, spoken in entries if source and spoken}
    if not words:
        return [(False, text)]
    sorted_keys = sorted(words, key=len, reverse=True)
    pattern = re.compile("|".join(_spoken_token_pattern(key) for key in sorted_keys))
    segments: list[tuple[bool, str]] = []
    cursor = 0
    for match in pattern.finditer(text):
        start, end = match.span()
        if start > cursor:
            segments.append((False, text[cursor:start]))
        segments.append((True, words[match.group(0)]))
        cursor = end
    if cursor < len(text):
        segments.append((False, text[cursor:]))
    return segments


def apply_spoken_overrides(text: str, entries: Sequence[tuple[str, str]]) -> str:
    """Replace matching terms in ``text`` with their configured spoken forms."""
    return "".join(seg for _, seg in split_spoken_overrides(text, entries))
