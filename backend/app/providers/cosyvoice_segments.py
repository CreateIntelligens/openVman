"""Split Taiwanese text for CosyVoice and spot segments it stopped reading early.

CosyVoice 約 1% 的段落會念到一半就停，HTTP 照樣回 200。整篇一起送時服務端自己切段，
只看整篇的平均長度會漏掉其中一段，所以由這裡先切好、逐段送、逐段核對秒數。
"""

from __future__ import annotations

import re
import unicodedata

#: 服務端一段的上限（TTS_API_CHUNK_CHARS）；不超過它就不會再被切開。
MAX_SEGMENT_CHARS = 80

_CLOSERS = "”’」』）)》〉】\""
#: 句末：中文句號類、換行，以及後面有空白的英文句點（小數點不算）。
_SENTENCE_END = re.compile(rf"(?:[。！？!?…\n]|\.(?=\s))+[{_CLOSERS}]*")
#: 一句就超過上限時再用這些切，跟服務端的做法一樣；數字裡的逗號不切。
_CLAUSE_END = re.compile(r"[；;，、：:]|,(?!\d)")
_NUMBER = re.compile(r"\d+(?:,\d{3})*")
_LATIN_SYLLABLES = re.compile(r"[A-Za-z\u00c0-\u024f\u1e00-\u1eff\u0300-\u036f]+")

#: 每個字至少該有幾秒，音檔含頭尾靜音。2026-12-29 實測：念完整的最短 0.278
#: （短句 360 段加真實問答逐句合成），念一半的 0.158～0.224；正常語速約 0.4，所以念不到
#: 一半的都抓得到，只少最後幾個字的抓不到。
MIN_SECONDS_PER_UNIT = 0.24


def split_segments(text: str, limit: int = MAX_SEGMENT_CHARS) -> list[str]:
    """Cut at sentence ends and merge neighbours up to ``limit``.

    單句就超過上限時改在逗號切；連逗號都沒有才原樣保留，交給服務端處理。
    """
    if len(text) <= limit:
        return [text]
    pieces: list[str] = []
    for sentence in _cut_after(_SENTENCE_END, text):
        pieces.extend([sentence] if len(sentence) <= limit else _cut_after(_CLAUSE_END, sentence))
    merged: list[str] = []
    lead = ""
    for piece in pieces:
        if not spoken_units(piece):
            # 只有標點或空白的片段不能單獨送去合成。
            if merged:
                merged[-1] += piece
            else:
                lead += piece
        elif merged and len(merged[-1]) + len(piece) <= limit:
            merged[-1] += piece
        else:
            merged.append(lead + piece)
            lead = ""
    return merged or [text]


def _cut_after(pattern: re.Pattern[str], text: str) -> list[str]:
    cuts = [0, *(match.end() for match in pattern.finditer(text)), len(text)]
    return [text[start:end] for start, end in zip(cuts, cuts[1:]) if start < end]


def spoken_units(text: str) -> int:
    """A deliberately low count of the syllables needed to read ``text``.

    漢字一個算一個，外文以一個單字（羅馬字以連字號隔開的一個音節）算一個。
    """
    ideographs = sum(
        1 for char in text
        if ord(char) >= 0x2E80 and unicodedata.category(char)[0] == "L"
    )
    # 結尾的零不會一個一個念：100,000 是「十萬」，1000 是「一千」。
    numbers = 0
    for match in _NUMBER.findall(text):
        digits = match.replace(",", "")
        significant = digits.rstrip("0")
        numbers += len(significant) + (len(significant) < len(digits))
    return ideographs + numbers + len(_LATIN_SYLLABLES.findall(text))


def shortest_plausible_seconds(text: str) -> float:
    """Audio shorter than this means the engine stopped before the end of ``text``."""
    return spoken_units(text) * MIN_SECONDS_PER_UNIT


def join_mp3(parts: list[bytes]) -> bytes:
    """Concatenate MP3 files into one stream a player reads to the end.

    每個檔案開頭的 ID3 與 Xing／Info 資訊只描述自己那一段；留著的話播放器會以為
    整段就這麼長，念完第一段就停。
    """
    if len(parts) == 1:
        return parts[0]
    return b"".join(_audio_frames(part) for part in parts)


def _audio_frames(data: bytes) -> bytes:
    start = 0
    if data[:3] == b"ID3" and len(data) >= 10:
        size = 0
        for byte in data[6:10]:
            size = (size << 7) | (byte & 0x7F)
        start = 10 + size
    frame = _frame_length(data, start)
    if frame and re.search(rb"Xing|Info", data[start:start + min(frame, 64)]):
        start += frame
    return data[start:]


#: Layer III 的位元率（kbps）：MPEG-1，以及 MPEG-2／2.5。
_BITRATES = {
    True: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    False: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_SAMPLE_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def _frame_length(data: bytes, at: int) -> int:
    header = data[at:at + 4]
    if len(header) < 4 or header[0] != 0xFF or header[1] & 0xE0 != 0xE0:
        return 0
    version, layer = (header[1] >> 3) & 3, (header[1] >> 1) & 3
    bitrate_index, rate_index = header[2] >> 4, (header[2] >> 2) & 3
    if layer != 1 or version not in _SAMPLE_RATES or bitrate_index in (0, 15) or rate_index == 3:
        return 0
    samples = 144 if version == 3 else 72
    bitrate = _BITRATES[version == 3][bitrate_index] * 1000
    return samples * bitrate // _SAMPLE_RATES[version][rate_index] + ((header[2] >> 1) & 1)
