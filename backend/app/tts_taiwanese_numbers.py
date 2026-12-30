"""Spell out digits for the Taiwanese engines, after the word table has run.

台語引擎念不好阿拉伯數字：「08:30-12:00」CosyVoice、VoxCPM 各念 3 段都沒聽對，先寫成
「八點半到十二點」就全對（2026-12-30 Breeze 聽寫）。

一定要在查台語詞表**之後**做。國字數字過詞表會被換壞（一一零→數個仔空、一點十五分→淡薄
十五分、十一點半→十點半），阿拉伯數字則原樣通過。所以這裡看到的前後文已經是台語用字
（下晡、暗時、拍），輸出也直接用台語用字。

認不出來的寫法一律原樣留著，不猜：念得怪好過念錯數字。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial

#: 規則改了就加一，TTS 快取才不會繼續播舊念法。
RULES_VERSION = 1

_DIGITS = "零一二三四五六七八九"
_NUMERALS = frozenset("零一二兩三四五六七八九十")
_FULLWIDTH = str.maketrans("０１２３４５６７８９", "0123456789")

# 網址與信箱整段不動；發音標記 {字|讀音} 由 VoxCPM 自己處理。
_KEEP = re.compile(r"https?://[^\s，。、；）)]+|www\.[^\s，。、；）)]+|[\w.+-]+@[\w.-]+|[{｛][^{}｛｝]*[}｝]")

# 英文字母黏著的數字是編號或型號（A1、B-1、COVID-19、3D），不當數量念；常見單位例外。
_START = r"(?<![0-9A-Za-z])(?<![0-9][.,:/])(?<![A-Za-z][-_])"
_UNITS = r"(?:mmHg|mg|ml|mL|cc|kg|km|cm|mm|kcal|IU|g|m|L)(?![A-Za-z])"
_END = rf"(?![0-9])(?![.,:/][0-9])(?![-–][0-9A-Za-z])(?!(?!\s?{_UNITS})[A-Za-z])"
_NUMBER = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_DASH = r"\s?[-–—~～〜]\s?"
_UNTIL = rf"(?:{_DASH}|\s?[至到]\s?)"


def _digits(text: str) -> str:
    return "".join(_DIGITS[int(char)] for char in text if char.isdigit())


def _under_ten_thousand(value: int) -> str:
    out = ""
    pending_zero = False
    for unit, name in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        digit, value = divmod(value, unit)
        if not digit:
            pending_zero = bool(out)
            continue
        if pending_zero:
            out += "零"
            pending_zero = False
        out += ("兩" if digit == 2 and unit >= 100 else _DIGITS[digit]) + name
    return out


def _cardinal(value: int) -> str:
    """28650 → 兩萬八千六百五十。"""
    if value == 0:
        return "零"
    out = ""
    for unit, name in ((10**8, "億"), (10**4, "萬"), (1, "")):
        group, value = divmod(value, unit)
        if not group:
            continue
        if out and group < 1000:
            out += "零"
        part = _under_ten_thousand(group)
        out += ("兩" if part == "二" and name else part) + name
    return out[1:] if out.startswith("一十") else out


def _quantity(text: str) -> str:
    """A number as an amount; anything with a leading zero or too long is an ID."""
    whole, _, fraction = text.replace(",", "").partition(".")
    if len(whole) > 12 or (len(whole) > 1 and whole.startswith("0")):
        return text
    spoken = _cardinal(int(whole))
    return f"{spoken}點{_digits(fraction)}" if fraction else spoken


# ── 時間 ───────────────────────────────────────────────────────────────

_CLOCK = r"(?:[01]?\d|2[0-4])[:：][0-5]\d"
# 「門診時間：08:30」的冒號不算時間的一部分。
_CLOCK_START = r"(?<![0-9A-Za-z])(?<![0-9][:：])"
# 前面已經講了哪個時段就不再加；「下午」有時會原樣留著，「下午時段」則被換成「下中晝段」。
_PERIODS = {
    "下晡": "下晡", "下午": "下晡", "下中晝": "下晡", "暗時": "暗時", "晚上": "暗時",
    "暗頭仔": "暗時", "暝時": "暗時", "半暝": "半暝",
}
_PERIOD_BEFORE = re.compile(rf"({'|'.join(_PERIODS)})(?:時段|時間|門診|看診|段|的|是|為|有|[\s：:（(])*$")


def _period(hour: int) -> str:
    if hour in (0, 24):
        return "半暝"
    if 13 <= hour < 18:
        return "下晡"
    return "暗時" if hour >= 18 else ""


def _clock(text: str, said: str = "") -> tuple[str, str]:
    """``("下晡兩點半", "下晡")``; the period is left out when ``said`` already covers it."""
    hour, minute = (int(part) for part in re.split("[:：]", text))
    period = _period(hour)
    # 「下午18:00」「晚上17:30」前面已經講過時段，照原文的說法，不再加一個。
    prefix = "" if said and period else period
    twelve = (hour - 1) % 12 + 1
    spoken = f"{prefix}{'兩' if twelve == 2 else _cardinal(twelve)}點"
    if minute == 30:
        spoken += "半"
    elif minute:
        spoken += f"{'零' if minute < 10 else ''}{_cardinal(minute)}分"
    return spoken, period


def _said_before(match: re.Match[str]) -> str:
    found = _PERIOD_BEFORE.search(match.string[:match.start()])
    return _PERIODS[found.group(1)] if found else ""


def _clock_range(match: re.Match[str]) -> str:
    said = _said_before(match)
    start, period = _clock(match["start"], said)
    end, end_period = _clock(match["end"])
    # 同一個時段只講一次：下晡兩點到五點半；跨到晚上才再講：下晡五點半到暗時九點。
    if end_period and end_period in (period, said):
        end = end.removeprefix(end_period)
    return f"{start}到{end}"


# ── 日期 ───────────────────────────────────────────────────────────────

def _valid_date(month: str, day: str) -> bool:
    return 1 <= int(month) <= 12 and 1 <= int(day) <= 31


def _date(match: re.Match[str]) -> str:
    year = match.groupdict().get("year")
    if not _valid_date(match["month"], match["day"]):
        return match[0]
    spoken = f"{_cardinal(int(match['month']))}月{_cardinal(int(match['day']))}日"
    return f"{_digits(year)}年{spoken}" if year else spoken


# ── 電話與編號 ─────────────────────────────────────────────────────────

# 三、四碼區碼；其餘市話區碼兩碼。分段與 VoxCPM 服務自己的規則一致。
_LONG_AREA_CODES = ("0826", "0836", "037", "049", "082", "089")
_PHONE = (
    r"(?<![0-9A-Za-z])(?:"
    r"0800[-\s]?\d{3}[-\s]?\d{3}"
    r"|09\d{2}[-\s]?\d{3}[-\s]?\d{3}"
    r"|[(（]0\d{1,3}[)）]\s?\d{3,4}[-\s]?\d{3,4}"
    r"|0[2-8]\d{0,2}[-\s]\d{3,4}[-\s]?\d{3,4}"
    r"|0[2-8]\d{7,8}"
    r")(?![0-9A-Za-z])"
)
_CALL = r"(?:電話|專線|傳真|撥拍|撥打|撥|拍|打)[\s：:是為]*"


def _phone(match: re.Match[str]) -> str:
    groups = re.findall(r"\d+", match[0])
    if len(groups) == 1:
        number = groups[0]
        mobile = number.startswith(("09", "0800"))
        area = 4 if mobile else next(
            (len(code) for code in _LONG_AREA_CODES if number.startswith(code)), 2,
        )
        groups = [number[:area], number[area:]]
    if len(groups) == 2 and len(groups[1]) > 4:
        middle = 4 if len(groups[1]) == 8 else 3
        groups = [groups[0], groups[1][:middle], groups[1][middle:]]
    return "，".join(_digits(group) for group in groups)


# 附近講到打電話或求助才當專線：「血糖110以下」念成一一零就變成別的數字了。
_HOTLINES = "110|113|119|165|1922|1925|1955|1966|1995"
_MEASURE = (
    r"\s?(?:[%％°℃公元箍塊萬千百億人位名次遍擺個項種件張天日工年月週歲分秒點度毫克升顆粒片包床間號樓倍頁多幾]"
    rf"|{_UNITS})"
)


_HELP = re.compile(r"電話|專線|熱線|撥|拍|打|報警|報案|救護車|急救|求助|通報|反詐")


def _hotline(match: re.Match[str]) -> str:
    nearby = match.string[max(0, match.start() - 12):match.end() + 8]
    return _digits(match[1]) if _HELP.search(nearby) else match[0]


def _fraction(match: re.Match[str]) -> str:
    top, bottom = int(match[1]), int(match[2])
    if 0 < top < bottom <= 10:
        return f"{_cardinal(bottom)}分之{_cardinal(top)}"
    if 60 <= top <= 260 and 30 <= bottom <= 160 and top > bottom:
        return f"{_cardinal(top)}，{_cardinal(bottom)}"  # 血壓
    return match[0]


def _range(match: re.Match[str]) -> str:
    low, high = match[1], match[2]
    if float(low.replace(",", "")) >= float(high.replace(",", "")):
        return match[0]
    percent = "百分之" if match["percent"] else ""
    return f"{percent}{_amount(low, match)}到{_amount(high, match)}"


# 「2」在量詞前面念兩（兩次、兩個月）；順序、日期、型號（第二次、二月、二樓）念二。
_COUNTED = re.compile(
    r"\s?(?:[個次遍擺位人名天工週點分秒歲顆粒片包床間種項件張倍頁杯碗匙支組隻條度坪箍成層處側邊節家份瓶罐盒台本萬千百億]"
    rf"|年(?![級度])|小時|公[斤克分里尺升]|毫[克升]|禮拜|星期|{_UNITS})"
)


def _amount(text: str, match: re.Match[str]) -> str:
    before, after = match.string[:match.start()], match.string[match.end():]
    if text == "2" and not before.endswith("第") and _COUNTED.match(after):
        return "兩"
    return _quantity(text)


_RULES: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], str]], ...] = tuple(
    (re.compile(pattern), speak) for pattern, speak in (
        # 日期要在分數與範圍之前。
        (rf"{_START}(?P<year>(?:19|20)\d\d)(?P<sep>[/-])(?P<month>\d{{1,2}})(?P=sep)(?P<day>\d{{1,2}})(?![0-9/-])", _date),
        (rf"{_START}(?P<month>\d{{1,2}})/(?P<day>\d{{1,2}})(?=\s?[(（](?:星期|週|拜|禮拜)?[一二三四五六日])", _date),
        # 時間。比例 1:15 的分鐘也是兩位數，靠前面的字分辨。
        (rf"{_CLOCK_START}(?P<start>{_CLOCK}){_UNTIL}(?P<end>{_CLOCK})(?![0-9:：])", _clock_range),
        (rf"{_CLOCK_START}(?<!比例)(?<!比例是)(?<!比)({_CLOCK})(?![0-9:：])",
         lambda m: _clock(m[1], _said_before(m))[0]),
        # 電話、分機、專線。
        (_PHONE, _phone),
        (r"(?<=電話)([\s：:是為]*)(\d{4})-(\d{4})(?![0-9-])",
         lambda m: f"{m[1]}{_digits(m[2])}，{_digits(m[3])}"),
        (r"(分機[\s：:]*|[#＃])(\d{1,6})(?![0-9])", lambda m: f"{'分機' if m[1] in '#＃' else m[1]}{_digits(m[2])}"),
        # 前面剛念完電話的「轉100、101」是分機。
        (r"(?<=[零一二三四五六七八九])(轉\s?)(\d{2,6}(?:\s?[、，,或]\s?\d{2,6})*)(?![0-9])",
         lambda m: m[1] + re.sub(r"\d+", lambda n: _digits(n[0]), m[2])),
        (rf"({_CALL})(\d{{3,4}})(?![0-9,.:/-])(?!{_MEASURE})", lambda m: m[1] + _digits(m[2])),
        (rf"{_START}({_HOTLINES})(?![0-9A-Za-z,.:/-])(?!{_MEASURE})", _hotline),
        # 編號。
        (rf"{_START}(\d{{3,4}})(?=\s?(?:診間|診室|病房|號房|教室|會議室))", lambda m: _digits(m[1])),
        (rf"{_START}(\d{{1,2}})F(?![A-Za-z0-9])", lambda m: f"{_cardinal(int(m[1]))}樓"),
        (rf"{_START}((?:19|20)\d\d)(?=\s?年)", lambda m: _digits(m[1])),
        # 沒有千分位、後面也不是量詞的長數字是統編、病歷號這類編號。
        (rf"{_START}(\d{{7,12}})(?![0-9A-Za-z,.:/-])(?!{_MEASURE})", lambda m: _digits(m[1])),
        # 金額：「元」念箍，兩百元常被聽成 250、220。
        (rf"(?:NT|TWD)?[$＄]\s?({_NUMBER}){_UNTIL}(?:(?:NT|TWD)?[$＄]\s?)?({_NUMBER})(?:\s?元)?(?![0-9])",
         lambda m: f"{_quantity(m[1])}到{_quantity(m[2])}箍"),
        (rf"(?:NT|TWD)?[$＄]\s?({_NUMBER})(?:\s?元)?(?![0-9])", lambda m: f"{_quantity(m[1])}箍"),
        (r"(?<=\d)(\s?[萬千百億]?)\s?(?:元|塊錢|塊(?=$|[^\u4e00-\u9fff]))", lambda m: f"{m[1]}箍"),
        # 分數與血壓、範圍、百分比，最後才是一般數量。
        (rf"{_START}(\d{{1,3}})/(\d{{1,3}})(?![0-9/])", _fraction),
        (rf"{_START}({_NUMBER})[%％]?{_UNTIL}({_NUMBER})(?P<percent>[%％])?{_END}", _range),
        (rf"{_START}({_NUMBER})\s?[%％]", lambda m: f"百分之{_quantity(m[1])}"),
        # 「腰椎5-1」不是範圍，兩邊都留著，不要只改一半。
        (rf"{_START}(?<![0-9][-–])({_NUMBER}){_END}", lambda m: _amount(m[1], m)),
    )
)


def speak_numbers(text: str) -> str:
    """Rewrite the digits in converted Taiwanese ``text`` the way they are said."""
    out, position = [], 0
    for kept in _KEEP.finditer(text):
        out += [_speak(text[position:kept.start()]), kept[0]]
        position = kept.end()
    return "".join([*out, _speak(text[position:])])


def _speak(text: str) -> str:
    text = text.translate(_FULLWIDTH)
    if not re.search(r"\d", text):
        return text
    for pattern, speak in _RULES:
        text = pattern.sub(partial(_apart, speak), text)
    return text


def _apart(speak: Callable[[re.Match[str]], str], match: re.Match[str]) -> str:
    """Keep 「拜六11點」 from becoming 「拜六十一點」, which is heard as 60."""
    spoken = speak(match)
    before = match.string[match.start() - 1:match.start()]
    if spoken != match[0] and before in _NUMERALS and spoken[0] in _NUMERALS:
        return f"，{spoken}"
    return spoken
