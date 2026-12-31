"""Spell out digits the way they are said, for the engines that misread them.

華語（IndexTTS）與台語（CosyVoice、VoxCPM）用同一套規則，只差 ``_Words`` 裡的幾個詞。

台語引擎念不好阿拉伯數字：「08:30-12:00」CosyVoice、VoxCPM 各念 3 段都沒聽對，先寫成
「八點半到十二點」就全對（2026-12-30 Breeze 聽寫）。

台語一定要在查詞表**之後**做。國字數字過詞表會被換壞（一一零→數個仔空、一點十五分→淡薄
十五分、十一點半→十點半），阿拉伯數字則原樣通過。所以台語看到的前後文已經是台語用字
（下晡、暗時、拍），輸出也直接用台語用字。

認不出來的寫法一律原樣留著，不猜：念得怪好過念錯數字。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

#: 規則改了就加一，TTS 快取才不會繼續播舊念法。
RULES_VERSION = 8

_DIGITS = "零一二三四五六七八九"
_Match = re.Match[str]


@dataclass(frozen=True)
class _Words:
    """The few words that differ between the two languages."""

    afternoon: str
    evening: str
    midnight: str
    dollar: str
    weekday: str
    sunday: str
    #: 台語引擎念不出 mmHg（聽成「元氣」「毫米H」），拿掉反而每次都聽對。
    mmhg: str


_TAIWANESE = _Words("下晡", "暗時", "半暝", "箍", "拜", "禮拜日", "")
_MANDARIN = _Words("下午", "晚上", "半夜", "元", "星期", "星期日", "毫米汞柱")

# ── 共用的片段 ─────────────────────────────────────────────────────────

# 只收同一行的空白：清單的下一行也常是數字，跨行接起來就變成一個範圍。
_GAP = r"[ \t\u00a0\u3000]?"
_DASH = rf"{_GAP}[-‐‑–—−~～〜]{_GAP}"
_UNTIL = rf"(?:{_DASH}|{_GAP}[至到]{_GAP})"
_NUMBER = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_UNITS = (
    r"(?:mmHg|mmol|mol|mEq|mcg|kcal|cal|mg|MG|ml|mL|ML|cc|CC|kg|KG|km|cm|mm|μg|µg|ug|ng|pg|dL|bpm|IU|U|g|m|L"
    r"|kW|KW|kVA|W|kV|V|mA|Hz|HZ|HP|hp|rpm|RPM|kPa|MPa|psi|bar|dB)"
    r"(?:/[A-Za-zμµ]{1,5})?(?![A-Za-z])"
)
# 英文字母黏著的數字是編號或型號（A1、B-1、COVID-19、3D），不當數量念；常見單位例外。
# 「SpO2:98%」的冒號前面是項目名稱，不是另一個數字。
_START = r"(?:(?<=[A-Za-z][0-9]:)|(?<![0-9A-Za-z])(?<![0-9][.,:/])(?<![A-Za-z][-_]))"
_END = rf"(?![0-9²³⁰-⁹])(?![.,:/][0-9])(?![-–][0-9A-Za-z])(?!(?!{_GAP}{_UNITS})[A-Za-z])"
_MEASURE = (
    rf"{_GAP}(?:[%％°℃公元箍塊萬千百億單人位名次遍擺個項種件張天日工年月週歲分秒點度毫克升顆粒錠片包床間號樓倍頁多幾]"
    rf"|下(?![午晡中])|{_UNITS})"
)

_PILLS = "[顆粒錠片包匙杯碗]"
# 日期後面接的不是數量：「1/5張醫師」的張是姓，「1/1元旦」不是錢。
_AFTER_DATE = (
    rf"(?!{_GAP}(?:[張萬包單樓種項][\u4e00-\u9fff]{{0,2}}(?:醫[師生]|主任|院長|教授|護理師|藥師|治療師)"
    rf"|元[旦宵]|天[候氣]|公共|日[間班]))"
    rf"{_MEASURE}"
)

# 網址與信箱整段不動；發音標記 {字|讀音} 由 VoxCPM 自己處理。
_KEEP = re.compile(
    r"(?:https?://|www\.)[^\s/)\u0080-\uffff]+(?:/[^\s)，。、；：！？「」『』（）【】《》]*)?"
    r"|(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+"
    r"|[{｛][^{}｛｝]*[}｝]"
    # 「ACM 65-160 系列」是型號；「LDL 100-130」才是範圍。
    r"|(?<![A-Za-z])[A-Z]{2,} \d{1,4}-\d{1,4}(?=[ \u3000]?(?:系列|機型|型號|款))"
    r"|(?:型號|機型)[為是：: ]{0,3}[A-Z]{2,} \d{1,4}-\d{1,4}(?!\d)"
    rf"|(?<![\d-])7-(?:11|ELEVEN)(?![\d-]|{_MEASURE})"
)


def _digits(text: str) -> str:
    return "".join(_DIGITS[int(char)] for char in text if char.isdigit())


def _each(speak: Callable[[str], str], text: str) -> str:
    return re.sub(r"\d+", lambda number: speak(number[0]), text)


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
    out, skipped = "", False
    for unit, name in ((10**8, "億"), (10**4, "萬"), (1, "")):
        group, value = divmod(value, unit)
        if not group:
            skipped = True
            continue
        if out and (group < 1000 or skipped):
            out += "零"
        part = _under_ten_thousand(group)
        out += ("兩" if part == "二" and name else part) + name
        skipped = False
    return out[1:] if out.startswith("一十") else out


def _quantity(text: str) -> str:
    """A number as an amount; anything with a leading zero or too long is an ID."""
    whole, _, fraction = text.replace(",", "").partition(".")
    if len(whole) > 12 or (len(whole) > 1 and whole.startswith("0")):
        return text
    spoken = _cardinal(int(whole))
    return f"{spoken}點{_digits(fraction)}" if fraction else spoken


# ── 寫法整理：全形、省略的零、斜線兩邊的空白 ─────────────────────────────

_FULLWIDTH = str.maketrans("０１２３４５６７８９", "0123456789")
_TIDY = (
    (re.compile(r"(?<=[0-9０-９])．(?=[0-9０-９])"), "."),
    # 只認全形數字之間的：半形的「血糖100，120是飯後」是兩個數。
    (re.compile(r"(?<=[０-９])，(?=[０-９]{3}(?![０-９]))"), ","),
)
_SLASHES = (
    (re.compile(r"(?<!\d)(\d{4}|1\d\d|(?<=民國)\d\d)[ \u3000]?[/／][ \u3000]?(\d{1,2})[ \u3000]?[/／][ \u3000]?(?=\d)"), r"\1/\2/"),
    (re.compile(r"(?<=\d)[ \u3000]?/[ \u3000]?(?=\d)"), "/"),
    # 「1/2／1/5」的全形斜線是隔開兩個日期。
    (re.compile(r"(?<![\d/])(\d+)[ \u3000]?／[ \u3000]?(\d+)(?!\d)"), r"\1/\2"),
)
_TIDY_DIGITS = (
    (re.compile(r"[－‐‑–−─](?=\d)"), "-"),
    (re.compile(r"(?<=[0-9A-Za-z])－(?=[A-Za-z])"), "-"),
    *_SLASHES,
    (re.compile(rf"(?<![0-9A-Za-z.])\.(?=\d+{_GAP}(?:[%％毫公微克倍度]|{_UNITS}))"), "0."),
    (re.compile(r"(?<=\d)\s?(?:℃|°\s?C)"), "度"),
)
_MMHG = re.compile(r"(?<=\d)[ \u3000]?(?i:mmhg)(?![A-Za-z/])")


# 引擎不念比較符號，「血糖<70」會少掉「小於」。箭頭（->5、=>5）不算。
_COMPARISONS = (
    (re.compile(r"(?<![-=<>])(?:<=|[≤≦])[ \u3000]?(?=[-−]?\d)"), "小於等於"),
    (re.compile(r"(?<![-=<>])(?:>=|[≥≧])[ \u3000]?(?=[-−]?\d)"), "大於等於"),
    (re.compile(r"(?<![-=<>])[<＜][ \u3000]?(?=[-−]?\d)"), "小於"),
    (re.compile(r"(?<![-=<>])[>＞][ \u3000]?(?=[-−]?\d)"), "大於"),
)


def speak_comparisons(text: str) -> str:
    """「<70」→「小於70」; every engine needs it, also those that read digits themselves."""
    for pattern, plain in _COMPARISONS:
        text = pattern.sub(plain, text)
    return text


_AM_PM = re.compile(r"(?<![0-9:])(\d{1,2})([:：][0-5]\d)\s?([AaPp])\.?[Mm](?![A-Za-z0-9])\.?")


def _to_24_hours(match: _Match) -> str:
    hour, afternoon = int(match[1]), match[3] in "Pp"
    if hour <= 12:
        hour = hour % 12 + (12 if afternoon else 0)
    return f"{hour}{match[2]}"


def _tidy(text: str, words: _Words) -> str:
    for pattern, plain in _TIDY:
        text = pattern.sub(plain, text)
    text = text.translate(_FULLWIDTH)
    for pattern, plain in _TIDY_DIGITS:
        text = pattern.sub(plain, text)
    text = _MMHG.sub(words.mmhg, text)
    text = speak_comparisons(text)
    return _AM_PM.sub(_to_24_hours, text)


# ── 時間 ───────────────────────────────────────────────────────────────

_CLOCK = r"(?:(?:[01]?\d|2[0-3])[:：][0-5]\d|24[:：]00)"
# 「門診時間：08:30」的冒號不算時間的一部分。
_CLOCK_START = r"(?<![0-9A-Za-z])(?<![0-9][:：])"
# 「步驟1：30秒」「條件2：18歲以上」是標號加數量，不是時刻。
_CLOCK_END = rf"(?![0-9:：])(?!{_GAP}(?:秒|元|塊|歲|次|顆|粒|錠|包|公[斤分克里]|毫|度|(?:週|禮拜)(?![一二三四五六日天])|個月|小時|點鐘|[%％]|{_UNITS}))"
# 前面已經講了哪個時段就不再加；「下午」有時會原樣留著，「下午時段」則被換成「下中晝段」。
_PERIODS = {
    "下晡": "afternoon", "下午": "afternoon", "下中晝": "afternoon", "午後": "afternoon",
    "暗時": "evening", "暗頭仔": "evening", "暝時": "evening", "晚上": "evening", "晚間": "evening",
    "夜間": "evening", "傍晚": "evening", "今晚": "evening", "明晚": "evening", "當晚": "evening",
    "半暝": "midnight", "半夜": "midnight", "凌晨": "midnight", "午夜": "midnight",
}
_PERIOD_BEFORE = re.compile(
    rf"({'|'.join(_PERIODS)})(?:時段|時間|門診|看診|段|的|是|為|有|[ ：:（(【「，從於自對約])*"
    # 「下晡兩點到17:30」：前半已經是國字。
    r"(?:[一二兩三四五六七八九十零]+點(?:半|[一二三四五六七八九十零]+分)?[到至])?$"
)


def _period(hour: int) -> str:
    if hour in (0, 24):
        return "midnight"
    if 13 <= hour < 18:
        return "afternoon"
    return "evening" if hour >= 18 else ""


def _clock(words: _Words, text: str, said: str = "") -> tuple[str, str]:
    """``("下晡兩點半", "afternoon")``; the period is left out when ``said`` already covers it."""
    hour, minute = (int(part) for part in re.split("[:：]", text))
    period = _period(hour)
    # 「下午18:00」「晚上17:30」照原文的說法，不再加一個。
    covered = said == period or (said, hour) in (("afternoon", 18), ("evening", 17))
    prefix = "" if covered or not period else getattr(words, period)
    twelve = (hour - 1) % 12 + 1
    spoken = f"{prefix}{'兩' if twelve == 2 else _cardinal(twelve)}點"
    if minute == 30:
        spoken += "半"
    elif minute:
        spoken += f"{'零' if minute < 10 else ''}{_cardinal(minute)}分"
    return spoken, period


def _said_before(match: _Match) -> str:
    found = _PERIOD_BEFORE.search(match.string, max(0, match.start() - 16), match.start())
    return _PERIODS[found[1]] if found else ""


def _clock_range(words: _Words, match: _Match) -> str:
    said = _said_before(match)
    start, period = _clock(words, match["start"], said)
    end, end_period = _clock(words, match["end"])
    # 同一個時段只講一次：下晡兩點到五點半；跨到晚上才再講：下晡五點半到暗時九點。
    if end_period and end_period in (period, said):
        end = end.removeprefix(getattr(words, end_period))
    return f"{start}到{end}"


_RATIO = r"\d+(?:\.\d+)?[:：]\d+(?:\.\d+)?"


def _ratio(match: _Match) -> str:
    return match["lead"] + re.sub(
        _UNTIL, "到",
        re.sub(r"([\d.]+)[:：]([\d.]+)", lambda m: f"{_quantity(m[1])}比{_quantity(m[2])}", match["ratio"]),
    )


# ── 日期 ───────────────────────────────────────────────────────────────

_YEAR = r"(?:19|20)\d\d"
_WEEK = r"(?:星期|禮拜|週|周|拜)"
_DAY = rf"{_WEEK}?[一二三四五六日天]"
_GAPS = r"[ \t\u00a0\u3000]{0,8}"
_OPEN, _CLOSE = r"[(（\[［【〔]", r"[)）\]］】〕]"
# （三）、（三、五）、（一至五）、【三】；只有接在日期或「每週」後面才算星期，「（三）復健項目」是編號。
_DAY_JOIN = r"(?:或是|抑是|[、／/和及與佮跟或至到\-‐−－—–~～〜])"
_DAYS = rf"{_OPEN}{_GAP}{_DAY}(?:{_GAP}(?:{_DAY_JOIN}|[，,]){_GAP}{_DAY}){{0,8}}{_GAP}{_CLOSE}"
# 括號與括號之間不收逗號：「1/7（三），（二）抽血」的（二）是下一項。
_DAY_GROUPS = rf"{_DAYS}(?:{_GAP}{_DAY_JOIN}?{_GAP}{_DAYS}){{0,6}}"
# 日期後面括號裡第一個字是星期就認得出是日期；「1/2（一次）」「1/2【一日三次】」是數量。
_WEEKDAY = (
    rf"{_GAPS}(?:{_WEEK}(?:[一二三四五六日天]|{_GAPS}{_DAYS})"
    rf"|{_OPEN}{_GAP}(?:{_WEEK}[一二三四五六日天]|(?!一(?:早(?!上)|晚(?![上間])|半|上(?!午)|中(?![午晝])|下(?![午晡])))[一二三四五六日天](?={_GAP}(?:{_CLOSE}|{_DAY_JOIN}|[，,：:\d休停公補早上中下午晚暗夜凌半門看]|[ \u3000]))))"
)
# 「1/2」只有旁邊看得出是日期時才當日期，其餘是分數（半顆、三分之二的病人）。
_DATE_BEFORE = r"(?:(?:日期|門診|看診|預約|掛號|回診|休診|停診|開診|開放|報到|截止|活動|今年|明年|(?<![每一隔半])日|於)[ ：:為是]{0,2}|(?:時間|期間)[：:][ \u3000]?)"
_DATE_AFTER = (
    rf"(?:{_WEEKDAY}|{_GAP}(?:休診|停診|開診|看診|門診|回診|報到|截止|開始|結束|除外|公休|放假|補班|照常|停止|暫停|改到|改至|不看診|沒有看診|有看診|無看診|止|前(?:完成|報到|繳|寄|回|掛號|預約)|起|早起|早上|早診|午診|晚診|夜診|夜間|上午|中晝|中午|下晡|下午|暗時|晚上"
    rf"|{_CLOCK})|的(?:上午|早上|早起|中午|中晝|下午|下晡|晚上|暗時))"
)
# 「1/5王醫師休診」：中間隔著字，同一個子句後面有講到門診異動就是日期；是分數的由 _loose_dates 擋。
_DATE_LATER = (
    r"[^，,。；;：:！!？?\n/／才再]{0,16}?(?:休診|停診|代診|補診|開診|公休|休假|請假|放假|補班"
    r"|(?:停止|暫停|恢復|照常|改由[^，,。；;：:！!？?\n/／]{1,8}?)(?:看診|門診)|(?:看診|門診)(?:停止|暫停|恢復|照常|取消|異動|時間))"
)
_MONTH_DAYS = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_MONTH_DAY = r"\d{1,2}/\d{1,2}(?![0-9/])"


def _weekdays(words: _Words, text: str) -> str:
    """「（一）（三、五）」→「拜一、拜三、拜五」；「（一至五）」→「拜一到拜五」。"""
    spoken = ""
    for between, day in re.findall(rf"(.*?){_WEEK}?([一二三四五六日天])", text):
        if spoken:
            chosen = re.search(r"抑是|或", between)
            spoken += "到" if re.search(r"[至到\-‐−－—–~～〜]", between) else chosen[0] if chosen else "、"
        spoken += words.sunday if day in "日天" else words.weekday + day
    return spoken


def _rank(day: str) -> int:
    return "一二三四五六日天".index(day)


def _day_of(text: str, which: int) -> str:
    return re.findall(r"[一二三四五六日天](?![期])", text)[which]


def _line_before(match: _Match) -> str:
    text, start = match.string, match.start()
    return text[max(text.rfind("\n", 0, start) + 1, start - 120):start]


def _is_list_item(match: _Match, days: str) -> bool:
    """同一行前面出現過同一種括號的（一），後面的（二）就是編號，不是星期二。"""
    day = _day_of(days, 0)
    if day not in "二三四五六":
        return False
    before = "一二三四五六"[_rank(day) - 1]
    opening = re.search(_OPEN, days)[0]
    return bool(re.search(
        rf"(?<![週周拜期日號]){re.escape(opening)}{_GAP}{before}{_GAP}{_CLOSE}", _line_before(match),
    ))


# 「拜五八點半」會聽成五十八點半、「拜三萬步」會聽成三萬步，後面是數字就停一下。
_DIGIT_NEXT = re.compile(rf"{_GAPS}[0-9零一二兩三四五六七八九十百千萬億半]")


def _pause(match: _Match) -> str:
    return "，" if _DIGIT_NEXT.match(match.string, match.end()) else ""


def _every_week(words: _Words, match: _Match) -> str:
    days = match["days"]
    end = re.match(_DAYS, days).end()
    # 沒有連接詞的下一個括號，要由小到大才是同一串：「每週（日） （二）門診」的（二）是編號。
    for group in re.finditer(rf"({_GAP}{_DAY_JOIN}?{_GAP})({_DAYS})", days[end:]):
        day = _day_of(group[2], 0)
        if not group[1].strip() and (
            _rank(day) <= _rank(_day_of(days[:end], -1))
            or _is_list_item(match, group[2])
        ):
            break
        end += len(group[0])
    rest = days[end:]
    # 「每兩週（三）」要留著「每兩週」；「每週（三）」直接念每星期三。
    lead = f"{match['every']}，" if match["every"] else match["lead"] or ""
    return f"{lead}{_weekdays(words, days[:end])}{rest or _pause(match)}"


def _next_session(words: _Words, match: _Match) -> str:
    """「拜三，八點、（五）十點」的（五）：同一行前面講過更早的星期才算。"""
    line = _line_before(match)
    said = re.findall(rf"{_WEEK}([一二三四五六日天])", line)
    day = _day_of(match["days"], 0)
    if not said or _rank(day) <= _rank(said[-1]) or _is_list_item(match, match["days"]):
        return match[0]
    return f"{match['join']}{_weekdays(words, match['days'])}{_pause(match)}"


# 沒講月份的「三日（二）」多半是天數加編號（住院三日（二）復健），前文看得出是日期才算。
_BARE_DATE = re.compile(r"(?:^|預約|回診|複診|看診|門診|掛號|日期|改[到至為]|[\s，。、；：:;,！？於在至到～~\-）)]|月[^，。；]{0,20}[、至到和及與])$")
_DURATION = re.compile(r"(?:院|藥|假|休養|觀察|術後|隔離|療程|連續|[服用吃食共滿第每達需要後前]|(?<!預)約)[ \u3000]?$")
_DAY_NUMBER = r"[一二三四五六七八九十]{1,3}"
_LINE_GOES_ON = r"(?P<stop>$|(?=[，。、；！？,;!?\n)）]))"


def _date_weekday(words: _Words, match: _Match) -> str:
    # 後面沒有內容或緊接時間的，不會是下一項：「（一）回診：1/6（二）」。
    if match["stop"] is None and not _DIGIT_NEXT.match(match.string, match.end()) and _is_list_item(match, match["days"]):
        return match[0]
    if not match["month"]:
        line = _line_before(match)
        if (
            _DURATION.search(line) or not _BARE_DATE.search(line)
            or (match["unit"] == "號" and "月" not in line)
        ):
            return match[0]
    comma = "" if match["stop"] is not None else "，"
    return f"{match['date']}，{_weekdays(words, match['days'])}{comma}"


def _to(match: _Match) -> str:
    return "到"


def _date_note(words: _Words, match: _Match) -> str:
    """「一月七日（三 八點半）」、「（星期三休診）」：括號裡還有別的字。"""
    comma = "" if match["stop"] is not None else "，"
    return f"{match['date']}，{_weekdays(words, match['days'])}，{match['rest']}{comma}"


_DATE_HEADING = re.compile(r"日期|時間|期間|休診|停診|看診|門診|回診|活動")


def _more_dates(match: _Match) -> str:
    """「一月二日、1/3」：前一個是日期，後面並列的也是。"""
    dates = [_month_day(date) for date in re.findall(r"\d+/\d+", match["dates"])]
    # 「一月五日，1/2的病人」：逗號後面要前面有日期標題才算。
    comma = re.search(r"[，,]", match["lead"][-3:] + match["dates"])
    if None in dates or (comma and not _DATE_HEADING.search(_line_before(match))):
        return match[0]
    spoken = iter(dates)
    return match["lead"] + re.sub(r"\d+/\d+", lambda _: next(spoken), match["dates"])


def _month_day(text: str) -> str | None:
    month, day = (int(part) for part in re.findall(r"\d+", text))
    if not (1 <= month <= 12 and 1 <= day <= _MONTH_DAYS[month - 1]):
        return None
    return f"{_cardinal(month)}月{_cardinal(day)}日"


def _full_date(text: str) -> str | None:
    year, month, day = re.findall(r"\d+", text)
    rest = _month_day(f"{month}/{day}")
    # 民國年念數量（一百一十五年），西元年逐字念。
    return rest and f"{_digits(year) if len(year) == 4 else _cardinal(int(year))}年{rest}"


def _dates(match: _Match) -> str:
    """One date or a range; all of it or nothing, never half."""
    spoken = []
    for part in (match["start"], match.groupdict().get("end")):
        if part:
            numbers = len(re.findall(r"\d+", part))
            spoken.append(_full_date(part) if numbers == 3 else _month_day(part))
    if None in spoken:
        return match[0]
    return match.groupdict().get("lead", "") + "到".join(spoken)


# 前面是「約、有、佔、每次」，或後面接的是人數、份量，就是分數：「約1/3醫師休診」「1/3病患停診後」。
_SHARE_BEFORE = re.compile(
    r"(?:(?<!預)約|近|逾|達|完成|[占佔]|超過|不到|不足|每[次日天]|[減降縮][為成到至]|[服使]用|[吃食剩]|剩下)[ \u3000]?$"
)
# 「有1/3醫師停診」是比例，「只有1/5王醫師休診」是日期：看後面是不是一群人或單位。
_SOME_BEFORE = re.compile(r"(?:有|僅|只|至少|最多)[ \u3000]?$")
_GROUP_AFTER = re.compile(rf"{_GAP}(?:醫[師護]|護理|診所|醫院|門診|診間|科別|院所|[\u4e00-\u9fff]{1,3}者)")
_SHARE_AFTER = re.compile(
    rf"{_GAP}(?:的|以[上下]|左右|[病患民個]|人|(?:候診|就診|受試|受訪)者|員工|學生|同學|醫師(?:會|都|皆|已)|劑|藥|[份量成圈湯茶吋英]|小匙|大匙|小時|點鐘|{_PILLS})"
)
# 緊接在「比例為、佔、剩餘」後面的範圍是分數；「劑量調整期間為」說的是日期。
_SHARE_RANGE = re.compile(
    r"(?:比例|比率|機率|[占佔]|濃度|劑量|用量|藥量|份量|剩餘?|剩下|縮短|減少|增加|減)[ \u3000]?(?:約|大約|[為是至到成])?[ \u3000：:]?$"
)


def _loose_dates(match: _Match) -> str:
    """Dates recognized without a date word right next to them; give way to a fraction when in doubt."""
    before = _line_before(match)
    if match.groupdict().get("end"):
        # 日期範圍往後走，分數範圍由小到大：「1/5-1/9」當分數是倒的，「1/4-1/2」當日期是倒的。
        # 兩種都說得通的（1/2-2/3）才看前面的字；月份變小是跨年（12/30-1/2）。
        (month, day), (last_month, last_day) = (map(int, match[name].split("/")) for name in ("start", "end"))
        proper = 0 < month < day <= 10 and 0 < last_month < last_day <= 10
        rising = proper and month * last_day < last_month * day
        if rising and ((month == last_month and day >= last_day) or _SHARE_RANGE.search(before)):
            return match[0]
    elif (
        _SHARE_BEFORE.search(before) or _SHARE_AFTER.match(match.string, match.end())
        or (_SOME_BEFORE.search(before) and _GROUP_AFTER.match(match.string, match.end()))
    ):
        return match[0]
    return _dates(match)


# ── 電話、分機、編號 ───────────────────────────────────────────────────

# 三、四碼區碼；其餘市話區碼兩碼。分段與 VoxCPM 服務自己的規則一致。
_LONG_AREA_CODES = ("0826", "0836", "037", "049", "082", "089")
_SEP = r"[-—\s]"
_PHONE = (
    r"(?<![0-9A-Za-z])(?:"
    rf"080[09]{_SEP}?\d{{3}}{_SEP}?\d{{3}}"
    rf"|09\d{{2}}{_SEP}?\d{{3}}{_SEP}?\d{{3}}"
    rf"|[(（]0\d{{1,3}}[)）]\s?\d{{3,4}}{_SEP}?\d{{3,4}}"
    rf"|0[2-8]\d{{0,2}}{_SEP}\d{{3,4}}{_SEP}?\d{{3,4}}"
    r"|0[2-8]\d{7,8}"
    r")(?![0-9A-Za-z])"
)
# 沒有分隔的正號數字（+100度）是數量；只有台灣國碼連寫時才認得。
_FOREIGN_PHONE = (
    # 市話號碼可能整段連寫：+886-4-26233556。
    rf"[+＋](886{_SEP}\d{{1,2}}{_SEP}\d{{7,8}}|\d{{1,3}}(?:{_SEP}[(（]?\d{{1,4}}[)）]?){{2,5}}|886\d{{8,9}})(?![0-9A-Za-z])"
)
_CALL = r"(?:電話|手機|專線|熱線|傳真|撥拍|撥打|撥|拍|打)[ ：:是為]*"
_LIST = (
    rf"\d{{1,6}}(?:{_GAP}(?:[、，,]|或是|抑是|或|和|佮|至|到|-){_GAP}\d{{1,6}}(?![0-9])"
    # 「分機123，24小時服務」：後面接的是時間或人數，不是另一支分機。
    rf"(?!{_GAP}(?:個?小時|天|日|年|月|點|分鐘|人|元|折|[:：/]\d)))*(?![0-9])"
)
_CITY = (
    r"(?:[台臺][北中南東]|新北|桃園|高雄|基隆|新竹|苗栗|彰化|南投|雲林|嘉義|屏東|宜蘭|花蓮|澎湖|金門|連江)[市縣]"
)
_ROOM = r"(?:診間|診室|病房|號房|教室|會議室)"


def _phone(match: _Match) -> str:
    groups = re.findall(r"\d+", match[0])
    if len(groups) == 1:
        number = groups[0]
        mobile = number.startswith(("09", "0800", "0809"))
        area = 4 if mobile else next(
            (len(code) for code in _LONG_AREA_CODES if number.startswith(code)), 2,
        )
        groups = [number[:area], number[area:]]
    if len(groups) == 2 and len(groups[1]) > 4:
        middle = 4 if len(groups[1]) == 8 else 3
        groups = [groups[0], groups[1][:middle], groups[1][middle:]]
    return "，".join(_digits(group) for group in groups)


def _extensions(text: str) -> str:
    """「100、101」→「一零零，或是一零一」: a plain pause ran the two together."""
    head, comma, last = re.sub(rf"{_GAP}[、，,]{_GAP}", "，", text).rpartition("，")
    return _each(_digits, f"{head}，或是{last}" if comma else last)


def _spaced(match: _Match) -> str:
    return f"{match[0]} "


def _groups(text: str) -> str:
    return "，".join(_digits(group) for group in re.findall(r"\d+", text))


# 同一個子句講到打電話或求助才當專線：「血糖110以下」念成一一零就變成別的數字了。
_HOTLINES = "110|113|119|165|1922|1925|1955|1966|1995"
_HELP = re.compile(r"電話|專線|熱線|撥|拍|打|報警|報案|救護車|急救|求助|通報|反詐")
_CLAUSE = re.compile(r"[，,。；;、！？\n]")
_READING = re.compile(r"(?:血糖|血壓|心跳|脈搏|體重|膽固醇|指數|數值|收縮壓|舒張壓|尿酸|身懸|身高)[^，。；\d]{0,4}$")
# 不能把「是」單獨列進來：「或是」就有兩種拆法，重複多次時比對時間會倍增。
_JUST_ANOTHER = re.compile(r"^(?:或[是者]?|抑是|和|佮|還有|及)*$")


def _hotline(match: _Match) -> str:
    before = _CLAUSE.split(match.string[max(0, match.start() - 30):match.start()])
    after = _CLAUSE.split(match.string[match.end():match.end() + 20], maxsplit=1)[0]
    if _READING.search(before[-1]):
        return match[0]
    if _HELP.search(before[-1] + after):
        return _digits(match[1])
    # 「請拍110，或是119，抑是1922」：只有連接詞的子句往前看，直到講到打電話的那一句。
    for clause in reversed(before[:-1] if _JUST_ANOTHER.match(before[-1]) else []):
        if _HELP.search(clause):
            return _digits(match[1])
        if not _JUST_ANOTHER.match(clause.rstrip("0123456789")):
            break
    return match[0]


# ── 分數、範圍、數量 ───────────────────────────────────────────────────

def _is_blood_pressure(match: _Match, top: int, bottom: int) -> bool:
    if not (60 <= top <= 260 and 30 <= bottom <= 160 and top > bottom):
        return False
    # 「ACM 100-200/55T」是型號。
    before = match.string[max(0, match.start() - 8):match.start()]
    model = re.search(r"[0-9A-Za-z]-$", before) and not re.search(r"(?<!\d)\d{2,3}/\d{2,3}-$", before)
    return not model and not re.match(r"(?!mmhg)[a-z]", match.string[match.end():match.end() + 4], re.IGNORECASE)


_HALF_OF = re.compile(rf"{_GAP}{_PILLS}")


def _ordinal_pair(match: _Match) -> str:
    """「第2/3劑」：共三劑還是第二、三劑看不出來，照字面念；原樣送出引擎會念成三分之二。"""
    first, second = _cardinal(int(match[1])), int(match[2])
    if re.match(rf"{_GAP}(?:各|分別|都|皆|均)", match.string[match.end():match.end() + 4]):
        return f"第{first}、第{_cardinal(second)}{match[3] or ''}"  # 「第2/3頁各有一張圖」是兩頁
    if match[3] == "頁":
        return f"第{first}頁，共{'兩' if second == 2 else _cardinal(second)}頁"
    return f"第{first}斜線{_cardinal(second)}{match[3] or ''}"


def _and_a_half(words: _Words, whole: int, unit: str) -> str:
    if not whole:
        return f"半{unit}"
    amount = "兩" if whole == 2 else _cardinal(whole)
    return f"{amount}{unit}閣半{unit}" if words is _TAIWANESE else f"{amount}{unit}半"


_EACH_TIME = re.compile(r"[每逐一](?:次|擺|遍|回|日|天|工|餐|頓)")
_DOSE = r"(?:\d{1,2}[ \u3000]1/2|1/2|\d{1,2}(?:\.[05]0?)?)(?![\d./])"


def _dose_range(words: _Words, match: _Match) -> str:
    """「1.5-2顆」「1/2-1顆」：有半顆的範圍，兩邊都帶單位念才清楚。"""
    unit = match["unit"]
    spoken, amounts = [], []
    for dose in (match["low"], match["high"]):
        whole, half = re.fullmatch(r"(?:(\d+)(?:\.0+)?(?=$|[ \u3000]|\.5))?[ \u3000]?(1/2|\.50?)?", dose).groups()
        count = int(whole or 0)
        amounts.append(count + (0.5 if half else 0))
        spoken.append(_and_a_half(words, count, unit) if half else f"{'兩' if count == 2 else _cardinal(count)}{unit}")
    if amounts[0] >= amounts[1] or all(amount % 1 == 0 for amount in amounts):
        return match[0]
    if words is not _TAIWANESE or amounts[0] < 1 or amounts[0] % 1 == 0:
        return "到".join(spoken)
    # 台語「一粒閣半粒到兩粒」的「到」常聽成「再」，藥量變多；「上濟」（最多）22 段全對，「抑是」21 段
    # （2026-12-30 Breeze 聽寫）。「一粒到兩粒」「半粒到一粒」聽得清楚，不改。
    # 前面沒講「每次、每日」時，單說「上濟兩粒」會像一天的上限：只差半顆的念「抑是」，
    # 更寬的念「至少…，上濟…」，「1.5-3粒」說成二選一會漏掉中間的兩粒。
    clause = re.split(r"[，,。；;！？!?]", _line_before(match))[-1]
    if _EACH_TIME.search(clause):
        return "，上濟".join(spoken)
    return "，抑是".join(spoken) if amounts[1] - amounts[0] == 0.5 else f"至少{spoken[0]}，上濟{spoken[1]}"


def _mixed_number(words: _Words, match: _Match) -> str:
    """「1 1/2粒」→「一粒閣半粒」（一二分之一、一粒半都聽不清楚）；「1 1/4吋」→「一又四分之一吋」。"""
    whole = "兩" if match[1] == "2" else _cardinal(int(match[1]))
    top, bottom, unit = int(match[2]), int(match[3]), match[4]
    if not 0 < top < bottom:
        return match[0]
    if (top, bottom) == (1, 2) and re.fullmatch(_PILLS, unit):
        return _and_a_half(words, int(match[1]), unit)
    return f"{whole}又{_cardinal(bottom)}分之{_cardinal(top)}{unit}"


def _fraction(match: _Match) -> str:
    before = match.string[max(0, match.start() - 2):match.start()].rstrip()
    if match[1].startswith("0") or match[2].startswith("0"):
        return match[0]
    top, bottom = int(match[1]), int(match[2])
    if (top, bottom) == (1, 2) and _HALF_OF.match(match.string, match.end()) and not re.search(r"[0-9零一二兩三四五六七八九十又]$", before):
        return "半"
    if 0 < top < bottom <= 10:
        return f"{_cardinal(bottom)}分之{_cardinal(top)}"
    if _is_blood_pressure(match, top, bottom):
        return f"{_cardinal(top)}，{_cardinal(bottom)}"
    return match[0]


def _fraction_range(match: _Match) -> str:
    """「1/4-1/2」→「四分之一到二分之一」。"""
    top, bottom, last_top, last_bottom = (int(match[i]) for i in range(1, 5))
    if not (0 < top < bottom <= 10 and 0 < last_top < last_bottom <= 10):
        return match[0]
    return f"{_cardinal(bottom)}分之{_cardinal(top)}到{_cardinal(last_bottom)}分之{_cardinal(last_top)}"


# 「2」在量詞前面念兩（兩次、兩個月）；順序、日期、型號（第二次、二月、二樓）念二。
_COUNTED = re.compile(
    rf"{_GAP}(?:[個次遍擺位人名天工週點分秒歲顆粒錠片包床間種項件張倍頁杯碗匙支組隻條度坪箍成層處側邊節家份瓶罐盒台本單萬千百億劑針滴管口餐頓胎段班元塊]"
    rf"|年(?![級度])|小時|[大小茶湯]匙|公[斤克分里尺升]|毫[克升]|禮拜|星期|{_UNITS})"
)
_NUMERALS = frozenset("零一二兩三四五六七八九十百千")


def _amount(text: str, match: _Match) -> str:
    before = match.string[max(0, match.start() - 1):match.start()]
    after = match.string[match.end():match.end() + 8]
    if text == "2" and before != "第" and before not in _NUMERALS and _COUNTED.match(after):
        return "兩"
    return _quantity(text)


def _range(match: _Match) -> str:
    low, high = match[1], match[2]
    if float(low.replace(",", "")) >= float(high.replace(",", "")):
        return match[0]
    line = match.string.rfind("\n", 0, match.start()) + 1
    if line == match.start() and re.match(r"\.\s", match.string[match.end():match.end() + 2]):
        return match[0]  # 「1-2. 看診」是條號
    percent = "百分之" if "%" in match[0] or "％" in match[0] else ""
    # 兩邊都講百分之：「百分之二到十」CosyVoice 三次都沒聽對。
    return f"{percent}{_amount(low, match)}到{percent}{_amount(high, match)}"


_SCALE = {"": 1, "百": 100, "千": 1000, "萬": 10**4, "億": 10**8}


def _money(words: _Words, match: _Match) -> str:
    found = re.findall(rf"({_NUMBER}){_GAP}([萬千百億]?)", match[0])
    amounts = [f"{_quantity(number)}{unit}" for number, unit in found]
    values = [float(number.replace(",", "")) * _SCALE[unit] for number, unit in found]
    # 「$500-$100」是減，不是範圍；兩個金額各自念對就好。
    joined = "到" if values == sorted(values) else f"{words.dollar}-"
    return re.sub("二點(?=.+萬)", "兩點", joined.join(amounts)) + words.dollar


_NOT_MONEY = r"(?!旦|件|素|氣|宵|首|老|電池|配)"
_DOLLAR = rf"(?:NT|TWD|台幣)?{_GAP}[$＄]{_GAP}"
_SUM = rf"(?:{_NUMBER}){_GAP}[萬千百億]?"

# ── 規則表：特定的寫法在前，一般數量在最後 ──────────────────────────────

_Rule = tuple[re.Pattern[str], Callable[[_Match], str]]

# 台語的「元」念箍，兩百元常被聽成 250、220；華語照原字念。
_TAIWANESE_DOLLARS = (
    (rf"(?<=\d)({_GAP}[萬千百億]?){_GAP}(?:元{_NOT_MONEY}|塊錢)", lambda m: f"{m[1]}箍"),
    (rf"(?<=[十百千萬億])元{_NOT_MONEY}", lambda m: "箍"),
    # 「食2塊」是蛋糕，「押金200塊」才是錢。
    (r"(?<=\d\d)塊(?=$|[^\u4e00-\u9fff])", lambda m: "箍"),
)


def _rules(words: _Words) -> tuple[_Rule, ...]:
    return tuple((re.compile(pattern, re.MULTILINE), speak) for pattern, speak in (
        # LLM 的清單常漏掉序號後的空白：「1.2樓報到」不是 1.2 樓。
        (r"^(\d{1,2})\.(?=\d{1,3}(?:樓|月|號|診)|\d{3,}\s?元)", lambda m: f"{_cardinal(int(m[1]))}，"),
        # 比例要在時間之前。
        (rf"(?P<lead>(?:比例|稀釋|混合|調配|濃度比|配比|漂白水|原液|兌水)[^\d，。；\n]{{0,4}})(?P<ratio>{_RATIO}(?:{_UNTIL}{_RATIO})?){_CLOCK_END}",
         _ratio),
        (rf"(?P<lead>)(?<![0-9:：.])(?P<ratio>{_RATIO})(?={_GAP}(?:的)?(?:比例|稀釋|混合|調配|配比|兌水))", _ratio),
        # 「門診時間 0800-1200」：先補冒號，後面照時間念。
        (rf"((?:時間|時段|門診|看診|營業|{_WEEK}[一二三四五六日天]|(?:{_WEEK}|\d/\d{{1,2}}|日){_GAPS}{_DAYS})[ \u3000：:，,為是]{{0,3}})"
         rf"([01]\d|2[0-3])([0-5]\d)({_UNTIL})([01]\d|2[0-3])([0-5]\d)(?![0-9,.:：/-])(?!{_MEASURE})",
         lambda m: f"{m[1]}{m[2]}:{m[3]}{m[4]}{m[5]}:{m[6]}"),
        (rf"第{_GAP}(\d{{1,2}}){_GAP}/{_GAP}(\d{{1,2}})(?![0-9/]){_GAP}(階段|[劑頁次針期]?)", _ordinal_pair),
        (rf"{_START}(?P<low>{_DOSE}){_GAP}(?:(?P<same>{_PILLS}))?{_UNTIL}(?P<high>{_DOSE}){_GAP}(?P<unit>{_PILLS})(?(same)(?<=(?P=same)))",
         partial(_dose_range, words)),
        # 「1.5顆-2顆」先認出範圍，兩邊再各自念成一顆半、兩顆。
        (rf"(?<=\d){_GAP}({_PILLS}){_DASH}(?=\d[\d ./]{{0,5}}{_GAP}\1)", lambda m: f"{m[1]}到"),
        (rf"{_START}(\d{{1,2}})(?:[ \u3000]|{_GAP}又{_GAP})(\d)/(\d{{1,2}})(?![0-9/]){_GAP}({_PILLS}|吋|英[寸吋]|小時|點鐘)",
         partial(_mixed_number, words)),
        # 「1.5顆」跟「1 1/2顆」是同一個量，念法也要一樣。
        (rf"{_START}(\d{{1,2}})\.50?{_GAP}({_PILLS})", lambda m: _and_a_half(words, int(m[1]), m[2])),
        # 日期要在分數與範圍之前。
        (rf"(?P<lead>{_WEEK}{_GAPS}{_DAYS}{_GAPS}[：:，,]?{_GAP})(?P<start>{_MONTH_DAY})(?!{_AFTER_DATE}|{_GAP}的)", _dates),
        (rf"{_START}(?P<start>{_YEAR}([-/.])\d{{1,2}}\2\d{{1,2}}){_UNTIL}"
         rf"(?P<end>{_YEAR}\2\d{{1,2}}\2\d{{1,2}}|{_MONTH_DAY})(?![0-9/-])", _dates),
        (rf"{_START}(?P<start>{_YEAR}([-/.])\d{{1,2}}\2\d{{1,2}})(?![0-9/-])", _dates),
        (rf"(?P<lead>民國{_GAP})(?P<start>\d{{2,3}}([-/.])\d{{1,2}}\3\d{{1,2}})(?![0-9/-])", _dates),
        (rf"{_START}(?P<start>1[0-4]\d(?:/\d{{1,2}}/\d{{1,2}}|-(?:0\d|1[0-2])-\d\d))(?![0-9/-])", _dates),
        (rf"(?P<lead>{_DATE_BEFORE})(?P<start>{_MONTH_DAY})(?:{_UNTIL}(?P<end>{_MONTH_DAY}))?(?!{_AFTER_DATE}|{_GAP}的(?!上午|早上|早起|中午|中晝|下午|下晡|晚上|暗時)|{_UNTIL}\d)",
         _dates),
        (rf"{_START}(?P<start>{_MONTH_DAY})(?:{_UNTIL}(?P<end>{_MONTH_DAY}))?"
         # 「1/2、1/3休診」每個都是日期。
         rf"(?=(?:{_GAP}(?:或是|抑是|[、，,及和與佮跟或／]){_GAP}{_MONTH_DAY}){{0,20}}{_DATE_AFTER})", _dates),
        # 「1/5-1/9」兩邊都是合理的月日、後面不是數量，就是日期；「1/4-1/2顆」才是分數。
        (rf"{_START}(?P<start>{_MONTH_DAY}){_UNTIL}(?P<end>{_MONTH_DAY})(?!{_AFTER_DATE}|{_GAP}(?:的|{_PILLS}|劑|吋|英|成|圈|湯|茶|小匙|大匙|小時|點鐘))", _loose_dates),
        (rf"{_START}(?P<start>{_MONTH_DAY})(?!{_AFTER_DATE})"
         rf"(?=(?:{_GAP}(?:或是|抑是|[、及和與佮跟或]){_GAP}{_MONTH_DAY}){{0,20}}{_DATE_LATER})", _loose_dates),
        (rf"(?P<lead>月(?:{_DAY_NUMBER}|\d{{1,2}})日(?:{_GAPS}{_DAYS})?{_GAP}(?:或是|抑是|[、，,及和與佮跟或／至到]|{_DASH}){_GAP})"
         rf"(?P<dates>{_MONTH_DAY}(?:{_GAP}(?:或是|抑是|[、，,及和與佮跟或／]){_GAP}{_MONTH_DAY}){{0,20}})(?!{_AFTER_DATE}|{_GAP}的)",
         _more_dates),
        # 時間。
        (rf"{_CLOCK_START}(?P<start>{_CLOCK}){_UNTIL}(?P<end>{_CLOCK}){_CLOCK_END}", partial(_clock_range, words)),
        (rf"{_CLOCK_START}({_CLOCK}){_CLOCK_END}", lambda m: _clock(words, m[1], _said_before(m))[0]),
        # 編號要在電話之前：02 開頭的病歷號不是市話。
        (r"((?:編號|病歷號碼?|序號|單號|代碼|帳號|統編|(?<!電話)(?<!手機)號碼)[ ：:是為]*)[#＃]?(\d+(?:-\d+)*)(?![0-9A-Za-z])",
         lambda m: m[1] + _groups(m[2])),
        # 材質與標準的編號：AISI 304、ISO 9001、316 不鏽鋼。
        (r"((?<![A-Za-z])(?:AISI|SUS|SAE|JIS|ISO|IEC|ASTM|CNS|EN)[ \u3000]|不[鏽銹]鋼[ \u3000]?)(\d{3,5})(?![0-9A-Za-z.,/])"
         rf"(?!{_MEASURE}|{_UNTIL}\d)", lambda m: m[1] + _digits(m[2])),
        (rf"{_START}(3\d\d|4[1-4]0)(?=[ \u3000]?不[鏽銹]鋼)", lambda m: _digits(m[1])),
        # 電話、分機、專線。
        (_FOREIGN_PHONE, lambda m: f"加{_groups(re.sub(r'^886(?=[0-9])|(?<=-[0-9]{4})(?=[0-9]{4}$)|(?<=-[0-9]{3})(?=[0-9]{4}$)', _spaced, m[1]))}"),
        (_PHONE, _phone),
        (rf"({_CALL})(\d{{3,4}}){_SEP}(\d{{4}})(?![0-9-])", lambda m: f"{m[1]}{_digits(m[2])}，{_digits(m[3])}"),
        (rf"(分機[ ：:]*)({_LIST})", lambda m: m[1] + _extensions(m[2])),
        (rf"(?<=[零一二三四五六七八九]){_GAP}(?:[#＃]|[,，]?{_GAP}(?i:ext)\.?){_GAP}({_LIST})",
         lambda m: f"分機{_extensions(m[1])}"),
        (r"[#＃](\d+)(?![0-9A-Za-z])", lambda m: _digits(m[1]) if len(m[1]) > 2 else _quantity(m[1])),
        # 前面剛念完電話的「轉100、101」是分機。
        (rf"(?<=[零一二三四五六七八九]){_GAP}轉{_GAP}({_LIST})", lambda m: f"，轉{_extensions(m[1])}"),
        (r"(?<=[零一二三四五六七八九])\s?(?=分機)", lambda m: "，"),
        (rf"({_CALL})(\d{{3,4}})(?![0-9,.:/-])(?!{_MEASURE}|折)", lambda m: m[1] + _digits(m[2])),
        (rf"{_START}({_HOTLINES})(?![0-9A-Za-z,.:/-])(?!{_MEASURE})", _hotline),
        # 編號。
        (rf"{_START}(\d{{3,4}}(?:{_GAP}(?:[、，,及和佮與或到至-]|或是){_GAP}\d{{3,4}}){{0,8}})(?=\s?號?{_ROOM})",
         lambda m: _each(_digits, m[1]).replace("-", "到")),
        (rf"{_START}(\d{{3}}(?:\d{{2,3}})?)(?={_CITY})", lambda m: _digits(m[1])),
        (rf"({_ROOM}[ ：:]?)(\d{{3,4}})(?![0-9])(?!{_MEASURE})", lambda m: m[1] + _digits(m[2])),
        (rf"{_START}(\d{{1,2}})F{_UNTIL}(\d{{1,2}})F?(?![A-Za-z0-9])",
         lambda m: f"{_cardinal(int(m[1]))}樓到{_cardinal(int(m[2]))}樓"),
        (rf"{_START}(?<![溫氏])([1-3]?\d)F(?![A-Za-z0-9])", lambda m: f"{_cardinal(int(m[1]))}樓"),
        (r"(?<=[路街段巷弄])(\d{1,4})-(\d{1,3})(?=號)", lambda m: f"{_cardinal(int(m[1]))}之{_cardinal(int(m[2]))}"),
        (rf"{_START}({_YEAR})(?=\s?(?:年|元旦|新年))", lambda m: _digits(m[1])),
        # 沒有千分位、後面也不是量詞的長數字是統編、病歷號這類編號。
        (rf"{_START}(\d{{7,12}})(?<!000)(?![0-9A-Za-z,.:/-])(?!{_MEASURE})", lambda m: _digits(m[1])),
        # 補零的月日時分：05月03日、08點05分。
        (rf"(?<![0-9])0(\d)(?={_GAP}[月日點時])", lambda m: _DIGITS[int(m[1])]),
        (r"(?<=月)0(\d)(?=號)", lambda m: _DIGITS[int(m[1])]),
        (rf"(?<=點){_GAP}0([1-9])(?={_GAP}分)", lambda m: f"零{_DIGITS[int(m[1])]}"),
        # 折數逐字念：85折是八五折。
        (rf"{_START}(\d\d)(?={_GAP}折)", lambda m: _digits(m[1]) if m[1][1] != "0" else _DIGITS[int(m[1][0])]),
        (rf"{_DOLLAR}{_SUM}(?:{_UNTIL}(?:{_DOLLAR})?{_SUM})?(?:{_GAP}元)?(?![0-9])", partial(_money, words)),
        *(_TAIWANESE_DOLLARS if words is _TAIWANESE else ()),
        # 兩邊都帶同一個單位的範圍：5mg-10mg、1粒-2粒、8點-12點。不列單位：詞表會換字（顆→粒、天→工），列了會漏。
        (rf"(?<=\d)({_GAP}(?:{_UNITS}|[%％]|[\u4e00-\u9fff]{{1,2}})){_DASH}(?=第?(?:{_NUMBER})\1)", lambda m: f"{m[1]}到"),
        # 日期與時刻的兩邊單位不一定相同：1月1日-1月3日、8點30分-12點。
        (rf"(?<=\d)([日號點分]){_DASH}(?=(?:[\d零一二三四五六七八九十百]{{2,8}}年)?\d{{1,2}}[月日號點])", lambda m: f"{m[1]}到"),
        # 負數只認溫度與百分比；「體溫-38.5度」的橫線是隔開，不是負號。
        # 「0.5 -1%」是表格複製來的範圍，也不是負號。
        (rf"(?<!\d )(?<![0-9A-Za-z{re.escape('-–−)）')}])-(\d{{1,3}}(?:\.\d+)?)(?={_GAP}(度|[%％]|公[斤分]|kg|cm)|{_GAP}[~～〜至到]{_GAP}[-−]?\d+(?:\.\d+)?{_GAP}度)",
         lambda m: m[0] if m[2] == "度" and 30 <= float(m[1]) <= 45 else f"負{m[1]}"),
        (rf"(?<=\d/\d){_DASH}(?=\d/\d{{1,2}}{_GAP}{_PILLS})", lambda m: "到"),
        (rf"{_START}(\d)/(\d{{1,2}}){_DASH}(\d)/(\d{{1,2}})(?![0-9/-])", _fraction_range),
        # 分數與血壓、範圍、百分比，最後才是一般數量。
        (rf"{_START}(\d{{2,3}})-(\d{{2,3}})/(\d{{2,3}})-(\d{{2,3}})(?![0-9/-])",
         lambda m: "{}到{}，{}到{}".format(*(_quantity(m[i]) for i in range(1, 5)))),
        (rf"{_START}(\d{{1,3}})/(\d{{1,3}})(?![0-9/])", _fraction),
        (rf"{_START}(?<![0-9]-)({_NUMBER})(?:{_GAP}[%％])?{_UNTIL}({_NUMBER})(?:{_GAP}[%％])?{_END}", _range),
        (rf"{_START}({_NUMBER}){_GAP}[%％]", lambda m: f"百分之{_quantity(m[1])}"),
        # 「腰椎5-1」不是範圍，兩邊都留著，不要只改一半。
        (rf"{_START}(?<![0-9][-–])({_NUMBER}){_END}", lambda m: _amount(m[1], m)),
        # 括號裡的星期不會被念出來，日期都轉完才處理：十二月三十日，拜三，下晡兩點。
        (rf"(?P<date>(?P<month>月)?{_DAY_NUMBER}(?P<unit>[日號])){_GAPS}(?P<days>{_DAYS})(?:{_GAP}{_LINE_GOES_ON}|{_GAP})",
         partial(_date_weekday, words)),
        (rf"(?P<date>月{_DAY_NUMBER}[日號]){_GAPS}{_OPEN}{_GAP}(?P<days>{_DAY}(?:{_GAP}{_DAY_JOIN}{_GAP}{_DAY}){{0,6}})"
         rf"(?:{_GAP}[，,、：:]{_GAP}|[ \u3000]|(?=[休停公補早上中下午晚暗夜門看]))"
         # 「（一、二期工程）」不是星期一加一段說明。
         rf"(?P<rest>(?![零一二兩三四五六七八九十]{{1,3}}(?![點零一二兩三四五六七八九十]))[^()（）\[\]［］【】〔〕\n]{{1,30}}){_CLOSE}"
         rf"(?:{_GAP}{_LINE_GOES_ON}|{_GAP})", partial(_date_note, words)),
        # 「一月五日，星期一，-一月九日」：去掉括號後，中間的橫線要念「到」。
        (rf"(?<=[一二三四五六日])，{_DASH}(?={_DAY_NUMBER}月)", _to),
        # 「牙周（一）洗牙」「休養數週（一）」不是星期：要有「每、本」這類字，或自己獨立成詞。
        (rf"(?:(?P<every>[每隔][兩二三四五六七八九十]{{1,2}}個?{_WEEK})|(?:(?P<lead>[每逐]個?|(?<![0-9零一二兩三四五六七八九十])[本這上下]個?)"
         rf"|(?<![^\s，。、；：:;,！？!?日號])){_WEEK}){_GAPS}(?P<days>{_DAY_GROUPS})",
         partial(_every_week, words)),
        # 一次接一個時段：（三）…、（四）…、（五）… 前一個念出來了，下一個才認得出不是編號。
        *([(
            rf"(?P<join>[、，,；;與和及佮]{_GAP})(?P<days>{_DAYS}(?:{_GAP}{_DAYS}){{0,3}}){_GAP}"
            rf"(?=[早上中下午晚暗夜休停公看門]|[零一二兩三四五六七八九十]{{1,3}}點)", partial(_next_session, words),
        )] * 6),
    ))


# 台語日期的「日」會黏到前面的數字：「三十日」VoxCPM 8 段有 5 段被聽成三十一、三十二日，病人會來錯天；
# 改「號」8 段全對（2026-12-30 Breeze 聽寫）。「三日後、每日、住院三日」是天數，不改。
_DAY_AFTER = r"(?:，(?:拜[一二三四五六]|禮拜日))?"
# 「一月五號到九日」「十五日、二十日」：直接接在日期後面的也是日期。
_LINKED_DATES = re.compile(
    # 「下個月三日」是日期，「一個月三日」是天數。
    rf"(?:(?<!個)|(?<=[這下上後頂]個))月{_GAP}{_DAY_NUMBER}[日號]{_DAY_AFTER}"
    rf"(?:，?{_GAP}(?:或是|抑是|[、到至和佮及或]){_GAP}(?:{_DAY_NUMBER}月)?{_DAY_NUMBER}[日號](?![後內份用]){_DAY_AFTER}){{0,30}}"
)
# 沒講月份的，後面接著星期才確定是日期。
_WEEKDAY_DATE = re.compile(rf"(?<![一二三四五六七八九十]){_DAY_NUMBER}日(?=，(?:拜[一二三四五六]|禮拜日))")


def _say_hao(match: _Match) -> str:
    return re.sub(r"(?<=[一二三四五六七八九十])日", "號", match[0])


# 「食至少一粒閣半粒」CosyVoice 會把「至少」念到後面去（4 段錯 3 段），「至少食」才穩（2026-12-31 Breeze 聽寫）。
# 只動 _dose_range 念出來的「幾粒閣半粒」，而且「食」要自己是一個詞（睏前食、逐擺食）；
# 禁食、餵食、進食這種詞列不完，前面不是停頓或時間就不動。
_EAT_AT_LEAST = re.compile(
    rf"(?<![^\s，。、；：:前後時擺次遍工日天頓餐請])(食|吃|服用)至少(?=[兩{_DIGITS}十]{{1,3}}({_PILLS})閣半\2，上濟)"
)

_TAIWANESE_RULES = (
    *_rules(_TAIWANESE), (_LINKED_DATES, _say_hao), (_WEEKDAY_DATE, _say_hao),
    (_EAT_AT_LEAST, lambda m: f"至少{m[1]}"),
)
_MANDARIN_RULES = _rules(_MANDARIN)


def _blood_pressure(match: _Match) -> str:
    top, bottom = int(match[1]), int(match[2])
    return f"{top}，{bottom}" if _is_blood_pressure(match, top, bottom) else match[0]


# Edge 的金額、時間、電話、單位自己念得對，「5.5kW」還會念千瓦；念錯的只有這幾種
# （12/30→十二斜線三十、（三）→三、119→一百一十九、130/80→斜線，2026-12-30 Breeze 聽寫）。
_SPOKEN_FOR_EDGE = frozenset({
    _dates, _loose_dates, _more_dates, _fraction_range, _date_weekday, _date_note, _to, _every_week, _next_session, _hotline, _ordinal_pair,
})
_EDGE_RULES = (
    # 後面的星期規則認國字日期。
    (re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})(?=[日號])"), lambda m: f"{_cardinal(int(m[1]))}月{_cardinal(int(m[2]))}"),
    *(rule for rule in _MANDARIN_RULES if getattr(rule[1], "func", rule[1]) in _SPOKEN_FOR_EDGE),
    (re.compile(rf"{_START}(\d{{2,3}})/(\d{{2,3}})(?![0-9/])"), _blood_pressure),
)


def _tidy_slashes(text: str, words: _Words) -> str:
    text = text.translate(_FULLWIDTH)
    for pattern, plain in _SLASHES:
        text = pattern.sub(plain, text)
    return text


_DIGITS_AND_SLASHES = re.compile(r"[\d/／ \u3000]+")


def _tidy_slash_dates(text: str, words: _Words) -> str:
    """只整理有斜線的數字，「型號１２３」照原樣送去查詞表。"""
    return _DIGITS_AND_SLASHES.sub(
        lambda run: _tidy_slashes(run[0], words) if re.search("[/／]", run[0]) else run[0], text,
    )


def speak_edge_numbers(text: str) -> str:
    """Rewrite only what Edge misreads; everything else keeps its digits."""
    return _speak_outside_kept(text, _MANDARIN, _EDGE_RULES, tidy=_tidy_slashes)


def _dates_keep_digits(speak: Callable[[_Match], str], match: _Match) -> str:
    """「1/5」→「1月5日」：認得出是日期才改，數字留著給詞表。"""
    if speak(match) == match[0]:
        return match[0]
    text = re.sub(r"(?<!\d)(\d{2,4})([-/.])(\d{1,2})\2(\d{1,2})(?!\d)", r"\1年\3月\4日", match[0])
    return re.sub(r"(?<!\d)(\d{1,2})/(\d{1,2})(?!\d)", r"\1月\2日", text)


_SLASH_DATE_RULES = tuple(
    (pattern, partial(_dates_keep_digits, speak)) for pattern, speak in _MANDARIN_RULES if speak in (_dates, _loose_dates, _more_dates)
)


def write_out_dates(text: str) -> str:
    """Turn slash dates into 「1月5日」 before the Taiwanese word table sees the text.

    是不是日期要看旁邊的字（休診、回診），而詞表會換掉那些字：2026-12-30「休診」改成「無看診」，
    「1/5休診」就念成「五分之一無看診」。先在原文認好，詞表怎麼改都不影響。
    """
    return _speak_outside_kept(text, _MANDARIN, _SLASH_DATE_RULES, tidy=_tidy_slash_dates)


def speak_taiwanese_numbers(text: str) -> str:
    """Rewrite the digits in converted Taiwanese ``text`` the way they are said."""
    return _speak_outside_kept(text, _TAIWANESE, _TAIWANESE_RULES)


def speak_mandarin_numbers(text: str) -> str:
    """Rewrite the digits in Mandarin ``text`` (Traditional characters) the way they are said."""
    return _speak_outside_kept(text, _MANDARIN, _MANDARIN_RULES)


def _speak_outside_kept(text: str, words: _Words, rules: tuple[_Rule, ...], *, tidy: Callable[[str, _Words], str] = _tidy) -> str:
    if not re.search(rf"\d|[十百千萬億]元|{_WEEK}{_GAPS}{_OPEN}|月{_GAP}[一二三四五六七八九十]|[一二三四五六七八九十][日號]{_GAPS}{_OPEN}", text):
        return text
    out, position = [], 0
    for kept in _KEEP.finditer(text):
        out += [_speak(text[position:kept.start()], words, rules, tidy), kept[0]]
        position = kept.end()
    return "".join([*out, _speak(text[position:], words, rules, tidy)])


def _speak(text: str, words: _Words, rules: tuple[_Rule, ...], tidy: Callable[[str, _Words], str]) -> str:
    text = tidy(text, words)
    for pattern, speak in rules:
        text = pattern.sub(partial(_apart, speak), text)
    return text


_WEEKDAY_BEFORE = re.compile(r"(?:拜|週|周|期)[一二三四五六]$")


def _apart(speak: Callable[[_Match], str], match: _Match) -> str:
    """Keep 「拜六11點」 from becoming 「拜六十一點」, which is heard as 60."""
    spoken = speak(match)
    if (
        spoken != match[0] and spoken[:1] in _NUMERALS
        and _WEEKDAY_BEFORE.search(match.string, max(0, match.start() - 2), match.start())
    ):
        return f"，{spoken}"
    return spoken
