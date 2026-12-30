"""Turn reply text into what the chosen TTS engine reads aloud."""

from __future__ import annotations

import re

from app.config import TTSRouterConfig, get_tts_config
from app.tts_pronunciation import apply_spoken_overrides, split_spoken_overrides
from app.tts_spoken_numbers import speak_comparisons, speak_edge_numbers
from app.tts_text import is_chinese, to_simplified_chinese, verbalize
from app.tts_text_cleaner import clean_for_tts


def _speak_for_edge(text: str) -> str:
    return speak_edge_numbers(speak_comparisons(text))


def _touched_by_rules(source: str) -> bool:
    return bool(re.search(r"\d", source)) or source not in verbalize(f"1{source}", simplified=False)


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
    # 逐句送來時，電話或時間可能自己一句，沒有漢字也沒有英文字母，照華語念。
    mandarin = not taiwanese and (is_chinese(cleaned) or not re.search(r"[^\W\d_]", cleaned))
    if not mandarin:
        return apply_spoken_overrides(cleaned, spoken_entries)
    if provider and provider not in names:
        rewrite = _speak_for_edge if provider == "edge-tts" else speak_comparisons
        return "".join(
            part if is_override else rewrite(part)
            for is_override, part in split_spoken_overrides(cleaned, spoken_entries)
        )
    if not spoken_entries:
        return verbalize(cleaned)
    # 來源帶數字的詞（型號）與規則自己會改寫的單位（mmHg）先拿掉再改寫數字；其餘的詞留在原句裡，改寫時才看得到前後文
    # （「.125mg」的 mg、「比例1:10」的比例），改寫完再換成讀法。
    numbered = tuple(entry for entry in spoken_entries if _touched_by_rules(entry[0]))
    others = tuple(entry for entry in spoken_entries if entry not in numbered)
    spoken = []
    for is_override, part in split_spoken_overrides(cleaned, numbered):
        if is_override:
            spoken.append(part)
            continue
        spoken += [
            word if replaced else to_simplified_chinese(word)
            for replaced, word in split_spoken_overrides(verbalize(part, simplified=False), others)
        ]
    return "".join(spoken).strip()
