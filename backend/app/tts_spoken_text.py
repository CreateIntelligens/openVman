"""Turn reply text into what the chosen TTS engine reads aloud."""

from __future__ import annotations

import asyncio

from app.config import TTSRouterConfig, get_tts_config
from app.tts_pronunciation import apply_spoken_overrides, split_spoken_overrides
from app.tts_text import _prepare_with_regex, prepare_tts_text_async
from app.tts_text_cleaner import clean_for_tts


def _split_edge_spaces(segment: str) -> tuple[str, str, str]:
    stripped = segment.strip()
    if not stripped:
        return segment, "", ""
    start = len(segment) - len(segment.lstrip())
    end = len(segment.rstrip())
    return segment[:start], stripped, segment[end:]


async def spoken_text(
    text: str,
    provider: str,
    *,
    taiwanese: bool,
    spoken_entries: tuple[tuple[str, str], ...] = (),
    local_only: bool = False,
) -> str:
    """Text the chosen engine will read; only engines that need it get normalized.

    沒指定引擎（auto）時可能落到自架引擎，照舊正規化。若有設定 ``TTS_SPOKEN.md``，
    命中的詞改寫後不進外部 normalize API，免得空格被吃掉或英文型號的數字被改寫。
    ``local_only`` 只用本機規則：那支 API 會把每一句記下來排審核，不能存內容的呼叫端用。
    """
    raw = getattr(
        get_tts_config(), "tts_normalize_providers",
        TTSRouterConfig.model_fields["tts_normalize_providers"].default,
    )
    names = {name.strip() for name in raw.split(",") if name.strip()}
    needs_normalize = not (provider and provider not in names)
    if not spoken_entries:
        if not needs_normalize:
            return clean_for_tts(text) or ""
        if local_only:
            return (await prepare_tts_text_async(
                text, simplified=not taiwanese, normalize_url="",
            )) or ""
        return (await prepare_tts_text_async(text, simplified=not taiwanese)) or ""

    cleaned = clean_for_tts(text) or ""
    if not cleaned:
        return ""
    if not needs_normalize:
        return apply_spoken_overrides(cleaned, spoken_entries)

    parts = split_spoken_overrides(cleaned, spoken_entries)
    if not any(is_override for is_override, _ in parts):
        return (await prepare_tts_text_async(cleaned, simplified=not taiwanese)) or ""

    simplified = not taiwanese
    digit_tasks: list[tuple[int, str, str, str]] = []
    rendered = [""] * len(parts)
    for idx, (is_override, seg) in enumerate(parts):
        if is_override or not seg:
            rendered[idx] = seg
            continue
        lead, core, trail = _split_edge_spaces(seg)
        if not core:
            rendered[idx] = seg
        elif any(ch.isascii() and ch.isdigit() for ch in core):
            digit_tasks.append((idx, lead, core, trail))
        else:
            rendered[idx] = lead + _prepare_with_regex(core, simplified=simplified) + trail

    if digit_tasks:
        normalized = await asyncio.gather(
            *(prepare_tts_text_async(core, simplified=simplified) for _, _, core, _ in digit_tasks)
        )
        for (idx, lead, core, trail), norm in zip(digit_tasks, normalized):
            rendered[idx] = lead + (norm or core) + trail

    return "".join(rendered).strip()
