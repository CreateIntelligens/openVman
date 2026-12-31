"""In-process Taiwanese word tables, on tiny stand-ins: the real ones are not in the repo."""

import json
import logging
import os
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from app import taigi_words
from app.config import TTSRouterConfig
from app.taigi_words import UnknownVersion, convert, fingerprint, table_digest
from app.tts_hanji import (
    HanjiConverter,
    UnknownHanjiVersion,
    hanji_source,
    hanji_source_async,
)

BASE = {"您": "你", "請": "請", "偏高": "較懸", "低於": "無到"}
FILES = {
    "base_v1.json": {**BASE, "個人": "家己"},
    "base_v5.json": {"您": "您"},
    "base_v6.json": BASE,
    "words.json": ["血壓", "回診"],
    "overrides.json": {"請帶": {"hanji": "請紮", "why": "帶東西用紮"}},
    "overrides_v6.json": {"您好": "汝好"},
}


def write(path, value):
    """跟上線腳本一樣：先寫暫存檔再換。"""
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


@pytest.fixture
def data(tmp_path, monkeypatch):
    for name, value in FILES.items():
        write(tmp_path / name, value)
    monkeypatch.setenv("TAIGI_WORDS_DATA", str(tmp_path))
    return tmp_path


def config(**overrides):
    return TTSRouterConfig(**{
        "_env_file": None, "TTS_HANJI_CONVERT_ENABLED": True, "TTS_HANJI_LOCAL": True,
        "tts_cosyvoice_url": "http://cosy.test/v1", **overrides,
    })


@pytest.mark.parametrize(("text", "expected"), [
    ("您的血壓偏高", "你的血壓較懸"),
    ("請帶健保卡", "請紮健保卡"),
    ("血壓低於90請回診", "血壓無到90請回診"),
    ("個人", "家己"),
    ("六個人", "六個人"),
    ("  ", ""),
])
def test_v1(data, text, expected):
    assert convert(text, "v1") == expected


def test_v6_fixes_win_only_in_v6(data):
    assert convert("您好", "v6") == "汝好" and convert("您好", "v1") == "你好"


def test_unknown_version_lists_choices(data):
    with pytest.raises(UnknownVersion, match="v1、v5、v6"):
        convert("你好", "v9")


def test_new_words_work_without_restart_and_change_the_digest(data):
    before, digest = fingerprint(), table_digest("v1")
    assert convert("火星話", "v1") == "火星話"
    write(data / "overrides.json", {**FILES["overrides.json"], "火星話": "試驗詞"})
    assert convert("火星話", "v1") == "試驗詞"
    assert fingerprint() != before and table_digest("v1") != digest


@pytest.mark.parametrize("broken", [
    "", "{", "{}", "[]", '{"您": {"why": "漏了 hanji"}}', '{"您": 7}', '{"您": null}', '{"您": " "}',
])
def test_broken_file_keeps_the_last_good_one_and_says_so_once(data, caplog, broken):
    assert convert("您好", "v1") == "你好"
    digest = table_digest("v1")
    (data / "overrides.json").write_text(broken, encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        assert [convert("您好", "v1") for _ in range(3)] == ["你好"] * 3
    assert len(caplog.records) == 1
    # 指紋跟著實際在用的內容走，不然四個 worker 會共用錯的音檔。
    assert table_digest("v1") == digest
    write(data / "overrides.json", {"您": "汝"})
    assert convert("您好", "v1") == "汝好"


def test_replaced_file_with_the_same_time_and_size_is_noticed(data):
    path = data / "overrides.json"
    write(path, {"您": "甲"})
    assert convert("您", "v1") == "甲"
    stat = path.stat()
    replacement = data / "next.json"
    replacement.write_text(json.dumps({"您": "乙"}, ensure_ascii=False), encoding="utf-8")
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    os.replace(replacement, path)
    assert path.stat().st_size == stat.st_size and convert("您", "v1") == "乙"


def test_missing_table_fails_this_engine_only(data):
    """沒有詞表要報錯讓台語換下一家，不能默默念華語；別的引擎算快取鍵時不能跟著壞。"""
    (data / "overrides.json").unlink()
    with pytest.raises(OSError):
        convert("您好", "v1")
    with pytest.raises(RuntimeError):
        HanjiConverter(config()).convert("您好", "v1")
    assert hanji_source(config()) == "local-missing-missing"
    taigi_words.warm_up()


def test_one_missing_version_does_not_freeze_the_other_cache_key(data):
    (data / "base_v6.json").unlink()
    before = hanji_source(config())
    write(data / "overrides.json", {"您": "汝"})
    assert hanji_source(config()) != before


def test_concurrent_calls_during_updates(data):
    def look_up(i):
        if i % 40 == 0:
            write_lock.acquire()
            write(data / "words.json", ["血壓", "回診", f"詞{i}"])
            write_lock.release()
        version = ("v1", "v6")[i % 2]
        return version, convert("您好", version)

    write_lock = threading.Lock()
    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(look_up, range(400))) == {("v1", "你好"), ("v6", "汝好")}


@pytest.mark.asyncio
async def test_converter_reads_dates_and_numbers_around_the_table(data, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("本機查表不能打網路")

    monkeypatch.setattr("httpx.Client.send", no_network)
    monkeypatch.setattr("httpx.AsyncClient.send", no_network)
    converter = HanjiConverter(config())
    assert converter.convert("您1/5回診", "v1") == await converter.convert_async("您1/5回診", "v1") == "你一月五號回診"
    with pytest.raises(UnknownHanjiVersion, match="v1、v5、v6"):
        converter.convert("你好", "v9")


@pytest.mark.asyncio
async def test_reloading_happens_off_the_event_loop(data, monkeypatch):
    """換檔後第一次重讀要幾十毫秒，v7 要一秒多；不能讓同一個 worker 的其他連線一起停。"""
    threads = []
    monkeypatch.setattr(
        taigi_words, "convert", lambda text, version: threads.append(threading.get_ident()) or text,
    )
    monkeypatch.setattr(
        taigi_words, "table_digest", lambda version: threads.append(threading.get_ident()) or "x",
    )
    await HanjiConverter(config()).convert_async("您好", "v1")
    await hanji_source_async(config())
    assert threads and threading.get_ident() not in threads


@pytest.mark.asyncio
async def test_a_stuck_lookup_gives_up_like_the_remote_one(data, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(taigi_words, "convert", lambda text, version: release.wait(5) and text)
    try:
        with pytest.raises(httpx.TimeoutException):
            await HanjiConverter(config(TTS_HANJI_TIMEOUT_SECONDS=0.05)).convert_async("您好", "v1")
    finally:
        release.set()


@pytest.mark.parametrize("code", ["import no_such_module", "CNT = {}['cnt']", "def convert(text): return None"])
def test_broken_v7_is_a_word_table_failure(data, code):
    (data / "v7.py").write_text(code, encoding="utf-8")
    with pytest.raises(RuntimeError, match="unusable"):
        HanjiConverter(config()).convert("您好", "v7")
    taigi_words.warm_up()


def test_v7_exists_only_where_its_private_file_does(data):
    """v7 的程式不公開：沒放檔案的部署當作沒有這一版，放了才能用。"""
    with pytest.raises(UnknownHanjiVersion) as missing:
        HanjiConverter(config()).convert("您好", "v7")
    assert "可用的是 v1、v5、v6" in str(missing.value) and "v6、v7" not in str(missing.value)
    (data / "v7.py").write_text("def convert(text):\n    return f'實驗{text}', []\n", encoding="utf-8")
    assert HanjiConverter(config()).convert("您好", "v7") == "實驗您好"
    with pytest.raises(UnknownVersion, match="v1、v5、v6、v7"):
        convert("您好", "v9")


def test_switches(data):
    off = HanjiConverter(config(TTS_HANJI_CONVERT_ENABLED=False))
    assert not off.enabled and off.convert("您好", "v1") == "您好"
    assert hanji_source(config(TTS_HANJI_CONVERT_ENABLED=False)) == ""
    remote = config(TTS_HANJI_LOCAL=False)
    assert not HanjiConverter(remote).local
    assert hanji_source(remote) == "http://cosy.test/api/convert"


def test_cache_key_follows_the_table_content(data):
    before = hanji_source(config())
    assert hanji_source(config()) == before
    write(data / "overrides_v6.json", {"您好": "恁好"})
    assert hanji_source(config()) != before


@pytest.mark.parametrize("name", ["TTS_VOXCPM_HANJI_VERSION", "TTS_COSYVOICE_HANJI_VERSION"])
@pytest.mark.parametrize("value", ["v7", " V7 "])
def test_experimental_table_cannot_become_the_default(name, value):
    with pytest.raises(ValidationError, match="實驗用"):
        config(**{name: value})


@pytest.mark.requires_repo_root
def test_word_tables_never_enter_the_public_repo():
    """程式庫與映像都是公開的，詞表、語料統計與 v7 的程式不能進來。"""
    root = Path(__file__).resolve().parents[3]
    if not shutil.which("git"):
        pytest.skip("no git here")
    listed = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "*overrides*.json", "*base_v*.json",
         "*v7_stat.json", "*words.json", "backend/**/v7.py"],
        cwd=root, capture_output=True, text=True,
    )
    if listed.returncode:
        pytest.skip("not a git checkout")
    assert listed.stdout.split() == []
