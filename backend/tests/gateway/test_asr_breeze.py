"""Breeze sometimes returns the whole sentence two or three times."""

import pytest

from app.gateway.ingestion_audio import breeze_discard_reasons, collapse_repeated_transcript


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 真人台語朗讀實測（scripts/experiments/taigi/real.json：tat_17、tat_00）。
        ("買米先看品質 不要光貪圖便宜 買米先看品質 不要光貪圖便宜", "買米先看品質 不要光貪圖便宜"),
        ("去玩又不用一大早撿紙錢 去玩又不用一大早撿紙錢 去玩又不用一大早撿紙錢", "去玩又不用一大早撿紙錢"),
        ("請問門診幾點請問門診幾點", "請問門診幾點"),
    ],
)
def test_whole_sentence_repeats_collapse_to_one(raw, expected):
    assert collapse_repeated_transcript(raw) == expected


@pytest.mark.parametrize(
    "text",
    [
        "好 好",  # 太短，可能真的這樣講
        "對對",
        "我要吵死 我也要吵死",  # 相似但不相同
        "愛透… 愛透過技術與設備的翻身",  # 部分重複不動
        "我現在頭很痛 要掛哪一科",
        "",
    ],
)
def test_other_transcripts_are_left_alone(text):
    assert collapse_repeated_transcript(text) == text


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        # 舊版 Breeze 沒有可疑欄位：照用。
        ({"text": "請問門診幾點"}, []),
        ({"text": "請問門診幾點", "suspect": False, "reasons": [], "repaired": False}, []),
        # 12 秒靜音的幻覺（Breeze 實測）：擋掉。
        ({"text": "我會在這裡等你", "suspect": True, "reasons": ["low_logprob"]}, ["low_logprob"]),
        ({"suspect": True, "reasons": ["hit_token_cap", "high_compression"]}, ["hit_token_cap", "high_compression"]),
        # 修過又被標可疑：壓完只剩殘渣（Breeze 校準「我們去帝君廟那裡絕交」→「唯有」），照樣擋。
        ({"suspect": True, "reasons": ["high_compression"], "repaired": True}, ["high_compression"]),
        ({"suspect": True, "reasons": ["hit_token_cap", "high_compression"], "repaired": True}, ["hit_token_cap", "high_compression"]),
        # 小跳針修好、沒被標可疑：照用。
        ({"text": "症狀", "suspect": False, "reasons": [], "repaired": True}, []),
        # 標了可疑卻沒給原因：也擋。
        ({"suspect": True, "reasons": []}, ["suspect"]),
    ],
)
def test_breeze_suspect_flags_decide_what_reaches_the_conversation(payload, expected):
    assert breeze_discard_reasons(payload) == expected


def test_a_suspect_breeze_transcript_comes_back_empty(tmp_path, monkeypatch):
    import asyncio

    import httpx

    from app.gateway import ingestion_audio

    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFF0000WAVE")
    replies = iter([
        {"text": "我會在這裡等你", "suspect": True, "reasons": ["low_logprob"], "repaired": False},
        {"text": "症狀", "suspect": False, "reasons": [], "repaired": True},
    ])

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(replies))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(ingestion_audio._http, "get", lambda: client)
    monkeypatch.setattr(ingestion_audio, "_as_wav", lambda path: (path, None))
    monkeypatch.setattr(
        ingestion_audio, "get_tts_config",
        lambda: type("Cfg", (), {"asr_breeze_url": "http://breeze.test"})(),
    )

    assert asyncio.run(ingestion_audio._transcribe_breeze(str(audio), "t1")) == ""
    assert asyncio.run(ingestion_audio._transcribe_breeze(str(audio), "t2")) == "症狀"
