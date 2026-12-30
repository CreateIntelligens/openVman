"""Reply text turned into what a Mandarin engine reads aloud."""

from __future__ import annotations

from app.tts_text import prepare_tts_text


def test_markdown_and_emoji_are_not_read_out():
    prepared = prepare_tts_text("**重要**：請造訪 [官網](https://example.com)！\n# 標題 1\n`code` 😊🎉", simplified=False)
    assert "重要" in prepared
    assert "官網" in prepared
    assert "標題 一" in prepared
    assert not any(mark in prepared for mark in ("https://example.com", "#", "**", "😊", "🎉"))


def test_digits_are_spelled_out_in_traditional_or_simplified():
    text = "**三立**在 2030年 預計省下 162 萬元，請打02-1234-5678！"
    assert prepare_tts_text(text, simplified=False) == (
        "三立在 二零三零年 預計省下 一百六十二 萬元，請打零二，一二三四，五六七八！"
    )
    assert prepare_tts_text(text) == "三立在 二零三零年 预计省下 一百六十二 万元，请打零二，一二三四，五六七八！"


def test_other_languages_keep_their_digits():
    text = "We are open from 08:30 to 12:00. The fee is 28,650 dollars."
    assert prepare_tts_text(text) == text
