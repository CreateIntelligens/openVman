"""Turn reply text into what the chosen TTS engine reads aloud."""

from __future__ import annotations

from app.config import TTSRouterConfig, get_tts_config
from app.tts_pronunciation import apply_spoken_overrides, split_spoken_overrides
from app.tts_text import is_chinese, verbalize
from app.tts_text_cleaner import clean_for_tts


def spoken_text(
    text: str,
    provider: str,
    *,
    taiwanese: bool,
    spoken_entries: tuple[tuple[str, str], ...] = (),
) -> str:
    """Text the chosen engine will read; only engines that need it get digits spelled out.

    沒指定引擎（auto）時可能落到自架引擎，照樣改寫。台語不在這裡改：國字數字過台語詞表會被
    換壞，要等查完表才改（``tts_hanji``）。``TTS_SPOKEN.md`` 命中的詞原樣保留，型號裡的數字
    才不會被改寫。
    """
    cleaned = clean_for_tts(text) or ""
    raw = getattr(
        get_tts_config(), "tts_normalize_providers",
        TTSRouterConfig.model_fields["tts_normalize_providers"].default,
    )
    names = {name.strip() for name in raw.split(",") if name.strip()}
    if taiwanese or (provider and provider not in names) or not is_chinese(cleaned):
        return apply_spoken_overrides(cleaned, spoken_entries) if spoken_entries else cleaned
    if not spoken_entries:
        return verbalize(cleaned)
    return "".join(
        part if is_override else verbalize(part)
        for is_override, part in split_spoken_overrides(cleaned, spoken_entries)
    ).strip()
