"""Turn reply text into the words a Mandarin engine reads aloud, all on this machine."""

from __future__ import annotations

import re

try:
    from opencc import OpenCC  # type: ignore
except Exception:  # pragma: no cover
    OpenCC = None  # type: ignore

from app.tts_spoken_numbers import speak_mandarin_numbers
from app.tts_text_cleaner import clean_for_tts

_T2S_CONVERTER = OpenCC("t2s") if OpenCC else None
_CJK = re.compile(r"[\u3400-\u9fff]")


def _to_simplified_chinese(text: str) -> str:
    if _T2S_CONVERTER:
        try:
            return _T2S_CONVERTER.convert(text)
        except Exception:
            pass
    return text


def is_chinese(text: str) -> bool:
    """英文句子裡的數字留給引擎自己念，改成國字反而變成「call 零八零零」。"""
    return bool(_CJK.search(text))


def verbalize(text: str, *, simplified: bool = True) -> str:
    """Spell out the digits in cleaned Chinese ``text``."""
    spoken = speak_mandarin_numbers(text)
    return _to_simplified_chinese(spoken) if simplified else spoken


def prepare_tts_text(text: str, *, simplified: bool = True) -> str:
    """Strip markdown and emoji, then spell out the digits."""
    cleaned = clean_for_tts(text) or ""
    return verbalize(cleaned, simplified=simplified) if is_chinese(cleaned) else cleaned
