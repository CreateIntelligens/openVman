"""Only the engines that misread digits get them spelled out beforehand."""

from __future__ import annotations

import pytest

from app.tts_spoken_text import spoken_text


@pytest.mark.parametrize(("provider", "spelled_out"), [
    ("gemini-tts", False),
    ("edge-tts", False),
    ("voxcpm", False),
    ("cosyvoice", False),
    ("indextts", True),
    ("indextts-nurse", True),
    ("", True),
])
def test_only_listed_engines_get_digits_spelled_out(provider, spelled_out):
    result = spoken_text("**門診**08:30-12:00", provider, taiwanese=False)
    assert result == ("门诊八点半到十二点" if spelled_out else "門診08:30-12:00")


@pytest.mark.parametrize("provider", ["", "indextts", "cosyvoice"])
def test_taiwanese_keeps_digits_for_the_word_table(provider):
    """國字數字過台語詞表會被換壞，要等查完表才改。"""
    assert spoken_text("**費用**28,650元", provider, taiwanese=True) == "費用28,650元"


def test_english_is_left_alone():
    assert spoken_text("Open 08:30 to 12:00", "indextts", taiwanese=False) == "Open 08:30 to 12:00"


@pytest.mark.parametrize(("text", "entry", "spoken"), [
    ("每次.125mg", ("mg", "毫克"), "每次零点一二五毫克"),
    ("按比例1:10配製", ("比例", "比率"), "按比率一比十配制"),
    ("血壓130/80 mmHg", ("mmHg", "水銀柱毫米"), "血压一百三十，八十 水銀柱毫米"),
    ("回診1/2", ("回診", "回來看診"), "回來看診一月二日"),
    ("型號 ACM 65-160 系列", ("ACM", "欸西艾姆"), "型号 欸西艾姆 65-160 系列"),
])
def test_replaced_words_still_give_context_to_the_digits(text, entry, spoken):
    assert spoken_text(text, "indextts", taiwanese=False, spoken_entries=(entry,)) == spoken


@pytest.mark.parametrize("provider", ["edge-tts", "gemini-tts"])
def test_comparisons_are_spoken_by_every_engine(provider):
    text = "血糖<70或>250請聯絡醫師"
    assert spoken_text(text, provider, taiwanese=False) == "血糖小於70或大於250請聯絡醫師"
    assert spoken_text(text, provider, taiwanese=False, spoken_entries=(("血糖", "血醣"),)) == (
        "血醣小於70或大於250請聯絡醫師"
    )


def test_a_sentence_of_only_digits_is_read_in_mandarin():
    """逐句合成時電話可能自己一句。"""
    assert spoken_text("02-1234-5678", "indextts", taiwanese=False) == "零二，一二三四，五六七八"
    assert spoken_text("Call 02-1234-5678", "indextts", taiwanese=False) == "Call 02-1234-5678"


def test_replaced_words_are_matched_before_comparisons_are_rewritten():
    entries = (("血糖<70", "低血糖"),)
    assert spoken_text("血糖<70或>250", "edge-tts", taiwanese=False, spoken_entries=entries) == "低血糖或大於250"
    assert spoken_text("血糖<70或>250", "indextts", taiwanese=False, spoken_entries=entries) == "低血糖或大于两百五十"
