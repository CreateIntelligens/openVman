"""CosyVoice sometimes stops halfway through a segment and still answers 200."""

import shutil
import subprocess

import httpx
import pytest

from app.config import TTSRouterConfig
from app.providers.base import SynthesizeRequest
from app.providers.cosyvoice_adapter import (
    MAX_TRUNCATED_RETRIES,
    CosyVoiceAdapter,
    CosyVoiceHTTPError,
)
from app.providers.cosyvoice_segments import (
    MAX_SEGMENT_CHARS,
    join_mp3,
    shortest_plausible_seconds,
    split_segments,
    spoken_units,
)

_SHORT = "醫生講，中風愛注意。"


def _adapter(monkeypatch, seconds):
    """Answer each request with the next duration; ``None`` leaves the header out."""
    adapter = CosyVoiceAdapter(TTSRouterConfig(
        _env_file=None, TTS_HANJI_CONVERT_ENABLED=False, tts_cosyvoice_url="http://cosy/v1",
    ))
    queue, sent = list(seconds), []

    def post(_url, *, json, headers, timeout):
        sent.append((json, timeout))
        value = queue.pop(0)
        if callable(value):
            value = value()
        extra = {} if value is None else {"X-Duration-Sec": f"{value:.2f}"}
        return httpx.Response(
            200, content=f"<{len(sent)}>".encode(), headers={"content-type": "audio/mpeg", **extra},
        )

    monkeypatch.setattr(adapter._client, "post", post)
    return adapter, sent


def test_a_half_read_sentence_is_read_again(monkeypatch):
    # 2026-12-29 實測：8 個字只有 1.26 秒，念完「醫生講」就停；換種子重念是 3.14 秒。
    adapter, sent = _adapter(monkeypatch, [1.26, 3.14])

    result = adapter.synthesize(SynthesizeRequest(text=_SHORT))

    assert result.audio_bytes == b"<2>"
    assert result.raw_metadata["truncated_retries"] == 1
    assert all("seed" not in payload for payload, _ in sent), "a fixed seed repeats the failure"


def test_audio_that_stays_short_fails_the_hop_instead_of_being_cached(monkeypatch):
    adapter, sent = _adapter(monkeypatch, [1.26] * 9)

    with pytest.raises(CosyVoiceHTTPError) as caught:
        adapter.synthesize(SynthesizeRequest(text=_SHORT))

    assert len(sent) == MAX_TRUNCATED_RETRIES + 1
    # 引擎沒壞：這一句換備援念，但不能讓後面的句子也跳過它。
    assert caught.value.breaker_exempt is True


def test_no_retry_starts_when_the_time_left_cannot_fit_one(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("app.providers.cosyvoice_adapter.monotonic", lambda: clock[0])

    def slow():
        clock[0] += 6.0
        return 1.26

    adapter, sent = _adapter(monkeypatch, [slow] * 9)
    with pytest.raises(CosyVoiceHTTPError):
        adapter.synthesize(SynthesizeRequest(text=_SHORT, timeout_seconds=10.0))
    assert len(sent) == 1


def test_only_the_broken_segment_of_a_long_answer_is_read_again(monkeypatch):
    first, second = "一" * 60 + "。", "二" * 50 + "。"
    adapter, sent = _adapter(monkeypatch, [20.0, 6.0, 18.0])

    result = adapter.synthesize(SynthesizeRequest(text=first + second))

    assert [payload["text"] for payload, _ in sent] == [first, second, second]
    assert result.audio_bytes == b"<1><3>"
    # 各段共用同一份時間額度，不是每段各拿一份。
    assert sent[1][1].read <= sent[0][1].read


def test_an_empty_segment_is_not_dropped_from_the_answer(monkeypatch):
    adapter, _ = _adapter(monkeypatch, [])
    bodies = [b"<1>", b"", b"<2>"]
    monkeypatch.setattr(adapter._client, "post", lambda *_, **__: httpx.Response(200, content=bodies.pop(0)))
    result = adapter.synthesize(SynthesizeRequest(text="一" * 60 + "。" + "二" * 50 + "。"))
    assert result.audio_bytes == b"<1><2>"


def test_segments_after_the_time_budget_are_not_sent(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("app.providers.cosyvoice_adapter.monotonic", lambda: clock[0])

    def slow():
        clock[0] += 6.0
        return 30.0

    adapter, sent = _adapter(monkeypatch, [slow] * 9)
    with pytest.raises(CosyVoiceHTTPError):
        adapter.synthesize(SynthesizeRequest(text=("字" * 70 + "。") * 5, timeout_seconds=10.0))
    assert len(sent) == 2


def test_an_engine_that_reports_no_duration_is_trusted(monkeypatch):
    adapter, sent = _adapter(monkeypatch, [None])
    assert adapter.synthesize(SynthesizeRequest(text=_SHORT)).audio_bytes == b"<1>"
    assert len(sent) == 1


@pytest.mark.parametrize(("text", "units"), [
    ("醫生講，中風愛注意。", 8),
    ("血壓 120，DPC 控制器", 9),
    ("𪜶欲食藥仔", 5),
    ("……！？", 0),
    # 念成「十萬元」「一千」「兩千空二十六年」，比數字的個數少。
    ("100,000元", 3),
    ("1000", 2),
    ("2026年", 5),
    # 羅馬字的聲調有的是獨立的組合符號，不能把一個音節拆成兩個。
    ("Tsi̍t ji̍t tsia̍h sann tǹg.", 5),
    ("加入LINE", 3),
])
def test_spoken_units_never_overcounts(text, units):
    assert spoken_units(text) == units


# 實測的正常最短秒數與念一半的秒數（字數、秒數）；換門檻時這些都要還分得開。
_COMPLETE = [(8, 2.33), (10, 2.78), (11, 3.58), (13, 3.82), (24, 7.9), (31, 9.58)]
_HALF_READ = [(8, 1.26), (38, 5.6), (36, 8.06), (31, 9.58 / 2)]


def test_the_threshold_separates_measured_audio():
    for units, seconds in _COMPLETE:
        assert seconds >= shortest_plausible_seconds("字" * units), (units, seconds)
    for units, seconds in _HALF_READ:
        assert seconds < shortest_plausible_seconds("字" * units), (units, seconds)


def test_split_keeps_every_character_and_the_engines_limit():
    text = "頭一句。" * 30 + "「引號內底嘛有句點。」" + "無句點的尾溜"
    parts = split_segments(text)
    assert "".join(parts) == text
    assert len(parts) > 1
    assert all(len(part) <= MAX_SEGMENT_CHARS for part in parts)
    assert not any(part.startswith("」") for part in parts)
    assert split_segments("短句。") == ["短句。"]
    # 一整句就超過上限：原樣送，由引擎用逗號切。
    assert split_segments("長" * 120) == ["長" * 120]


def test_long_text_without_full_stops_is_still_split():
    listing = "\n".join("第一項服務內容包含門診與住院" for _ in range(12))
    clauses = "這一句很長一直沒有句號，" * 12
    english = "This sentence is here. " * 8
    for text in (listing, clauses, english):
        parts = split_segments(text)
        assert "".join(parts) == text
        assert max(map(len, parts)) <= MAX_SEGMENT_CHARS
    numbers = "最大流量 3.5 立方米，價格 100,000 元，" * 5
    assert not any(part.startswith(("5", "000")) for part in split_segments(numbers))


def test_punctuation_alone_is_never_sent_as_a_segment():
    parts = split_segments("一" * 80 + "。" + "！！！" + "二" * 30)
    assert all(spoken_units(part) for part in parts)


def _mp3(folder, seconds):
    # 要寫成檔案：輸出到管線時 ffmpeg 不會補上 Xing／Info 資訊，就測不到去掉它的程式。
    path = folder / f"{seconds}.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", f"sine=440:sample_rate=24000:duration={seconds}",
         "-ac", "1", "-b:a", "32k", str(path)], check=True,
    )
    data = path.read_bytes()
    assert b"ID3" in data[:3] and (b"Xing" in data or b"Info" in data)
    return data


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_joined_mp3_plays_to_the_end(tmp_path):
    joined = join_mp3([_mp3(tmp_path, 1), _mp3(tmp_path, 2), _mp3(tmp_path, 1)])
    assert joined.count(b"ID3") == 0
    assert b"Xing" not in joined and b"Info" not in joined
    pcm = subprocess.run(
        ["ffmpeg", "-xerror", "-loglevel", "error", "-i", "pipe:0", "-f", "s16le", "-ar", "24000", "pipe:1"],
        input=joined, check=True, capture_output=True,
    ).stdout
    assert len(pcm) / 48000 == pytest.approx(4, abs=0.25)
