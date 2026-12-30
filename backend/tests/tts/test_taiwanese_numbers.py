"""How digits are read by the Taiwanese engines; input is text after the word table."""

import httpx
import pytest

from app.tts_hanji import HanjiConverter
from app.tts_taiwanese_numbers import speak_numbers

CASES = {
    # 時間：原文沒講時段才補，同一個時段只講一次。
    "門診時間：08:30-12:00": "門診時間：八點半到十二點",
    "早起（08:30-12:00）看診": "早起（八點半到十二點）看診",
    "14:00至17:30": "下晡兩點到五點半",
    "下晡14:00開始": "下晡兩點開始",
    "下晡（14:00-17:30）": "下晡（兩點到五點半）",
    "下午1:30開始": "下午一點半開始",
    "17:30-21:00": "下晡五點半到暗時九點",
    "下晡（13:00-21:30）": "下晡（一點到暗時九點半）",
    "08:30-17:30": "八點半到下晡五點半",
    "暗時18:00到21:00": "暗時六點到九點",
    "12:00-13:30": "十二點到下晡一點半",
    "9:05，1:15": "九點零五分，一點十五分",
    "00:30": "半暝十二點半",
    "拜六11:50前": "拜六，十一點五十分前",
    "2點30分": "兩點三十分",
    "比例1:15": "比例1:15",
    "8:30:15": "8:30:15",
    # 金額念箍：「兩百元」常被聽成 250、220。
    "28,650元": "兩萬八千六百五十箍",
    "200元、150元、1100元": "兩百箍、一百五十箍、一千一百箍",
    "$1,520": "一千五百二十箍",
    "NT$1520元": "一千五百二十箍",
    "200塊錢、200塊": "兩百箍、兩百箍",
    "3塊雞卵糕": "三塊雞卵糕",
    "$200至$500元": "兩百到五百箍",
    "3萬元、100000元、10020元": "三萬箍、十萬箍、一萬零二十箍",
    "120000人": "十二萬人",
    # 範圍、分數、血壓、百分比。
    "2000-3000下": "兩千到三千下",
    "參考值100-125": "參考值一百到一百二十五",
    "5-10分鐘": "五到十分鐘",
    "2到3天": "兩到三天",
    "138/88": "一百三十八，八十八",
    "2/3的病人": "三分之二的病人",
    "12/25": "12/25",
    "10%、2-10%": "百分之十、百分之二到十",
    "38.5度": "三十八點五度",
    "腰椎5-1": "腰椎5-1",
    # 電話、分機、專線。
    "02-1234-5678": "零二，一二三四，五六七八",
    "(02) 8792-8888轉100、101": "零二，八七九二，八八八八轉一零零、一零一",
    "(02)87928888": "零二，八七九二，八八八八",
    "電話：8792-8888": "電話：八七九二，八八八八",
    "0912-345-678": "零九一二，三四五，六七八",
    "0912345678": "零九一二，三四五，六七八",
    "0800-000-123": "零八零零，零零零，一二三",
    "分機123": "分機一二三",
    "請拍110，或是119": "請拍一一零，或是一一九",
    "專線1925": "專線一九二五",
    "110公斤、119人、113年": "一百一十公斤、一百一十九人、一百一十三年",
    "空腹血糖110以下": "空腹血糖一百一十以下",
    # 日期、編號、順序。
    "2026年12月30日": "二零二六年十二月三十日",
    "2026/12/30": "二零二六年十二月三十日",
    "12/30（二）": "十二月三十日（二）",
    "205診間": "二零五診間",
    "159號、3樓、3F": "一百五十九號、三樓、三樓",
    "統編12345678": "統編一二三四五六七八",
    "2位、2週、2年": "兩位、兩週、兩年",
    "第2次、2月2日、2樓": "第二次、二月二日、二樓",
    # 英文型號、網址、發音標記不動。
    "A1、B-1、COVID-19、HbA1c、L4-L5、3D": "A1、B-1、COVID-19、HbA1c、L4-L5、3D",
    "80 mmHg、0.5cc": "八十 mmHg、零點五cc",
    "https://a.tw/1:30?x=205": "https://a.tw/1:30?x=205",
    "{行|hing5}2次": "{行|hing5}兩次",
    "５點": "五點",
    "沒有數字": "沒有數字",
}


@pytest.mark.parametrize(("text", "spoken"), CASES.items())
def test_reading(text, spoken):
    assert speak_numbers(text) == spoken


@pytest.mark.parametrize("text", CASES)
def test_reading_twice_changes_nothing(text):
    once = speak_numbers(text)
    assert speak_numbers(once) == once


def test_word_table_sees_the_original_digits(monkeypatch):
    """國字數字過詞表會被換壞（一一零→數個仔空），所以查表時一定要還是阿拉伯數字。"""
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["text"])
        return httpx.Response(200, json={"version": "v1", "converted": "請拍110"})

    real = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kwargs: real(transport=httpx.MockTransport(answer), **kwargs),
    )
    config = type("Config", (), {"effective_tts_hanji_convert_url": "http://table.test"})()
    assert HanjiConverter(config).convert("請打110", "v1") == "請拍一一零"
    assert asked == ["請打110"]
