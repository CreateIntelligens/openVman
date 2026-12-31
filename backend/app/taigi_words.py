"""華語 → 台語漢字。v1、v5、v6 是固定詞表，v7 是看前後文的實驗版。

    from app.taigi_words import convert, UnknownVersion
    convert("您的血壓偏高", "v1")  # → 你的血壓較懸

詞表與 v7 的程式不在程式庫裡：部分語料不能對外散布，而這個程式庫與映像是公開的。都放在
``TAIGI_WORDS_DATA`` 指的目錄，檔案換掉後下一次呼叫就生效，不用重啟；新檔壞掉時沿用
舊的，不會讓整句失敗。輸入要先把日期寫開，輸出再改寫數字（見 ``app.tts_hanji``）。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_DATA_DIR = "/app/data/taigi-words"

#: 固定詞表的版本 → 底表檔名。人工修正（overrides.json）對每一版都生效。
TABLES = {"v1": "base_v1.json", "v5": "base_v5.json", "v6": "base_v6.json"}
#: 只對某一版生效、蓋過共用修正的檔。
OWN_OVERRIDES = {"v6": "overrides_v6.json"}
EXPERIMENTAL = "v7"
#: 實驗版的程式，跟詞表放同一個目錄；沒放就沒有這一版。
EXPERIMENTAL_FILE = "v7.py"

MAX_WORD = 6
#: 數詞後面的量詞不跟後面的字黏成詞：「六個人」不可切成 六／個人。
NUMERALS = frozenset("0123456789一七三九二五兩八六十千四百萬零")
CLASSIFIERS = frozenset("个件份位個分台塊年床張把日月本杯條次歲盤碗秒組間隻顆點")


class UnknownVersion(ValueError):
    """沒有這個版本。"""

    def __init__(self, version: str) -> None:
        super().__init__(f"沒有詞表版本 {version!r}，可用的是 {'、'.join(versions())}")


def data_dir() -> Path:
    return Path(os.environ.get("TAIGI_WORDS_DATA") or DEFAULT_DATA_DIR)


def versions() -> tuple[str, ...]:
    """這台部署現在有哪幾版。"""
    return (*TABLES, EXPERIMENTAL) if (data_dir() / EXPERIMENTAL_FILE).is_file() else tuple(TABLES)


@dataclass(frozen=True, slots=True)
class _Table:
    words: dict[str, str]
    vocabulary: frozenset[str]
    digest: str


#: 檔案換過沒有：改名換檔時 inode 一定不同，時間與大小相同也看得出來。
_Identity = tuple[int, int, int, int]


def _identity(stat: os.stat_result) -> _Identity:
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def _spellings(name: str, entries: Any) -> dict[str, str]:
    """詞 → 台語寫法。缺欄位、空白、不是文字都算壞檔，不然會默默念出華語原文。"""
    if not entries or not isinstance(entries, dict):
        raise ValueError(f"{name} 不是詞表或是空的")
    spellings = {w: v.get("hanji") if isinstance(v, dict) else v for w, v in entries.items()}
    bad = [w for w, h in spellings.items() if not isinstance(h, str) or not h.strip()]
    if bad:
        raise ValueError(f"{name} 有 {len(bad)} 個詞沒有寫法，例如 {bad[0]!r}")
    return spellings


def _load(paths: list[Path]) -> tuple[tuple[_Identity, ...], _Table]:
    """整組讀進來並檢查完才算數。``paths``：底表、詞庫，然後是後面蓋過前面的人工修正。"""
    identities, contents, digest = [], [], hashlib.sha256()
    for path in paths:
        with path.open("rb") as file:
            identities.append(_identity(os.fstat(file.fileno())))
            raw = file.read()
        digest.update(hashlib.sha256(raw).digest())
        contents.append(json.loads(raw))
    base, words, *fixes = contents
    if not words or not isinstance(words, list) or not all(isinstance(w, str) for w in words):
        raise ValueError(f"{paths[1].name} 不是詞庫或是空的")
    merged = _spellings(paths[0].name, base)
    for path, layer in zip(paths[2:], fixes, strict=True):
        merged.update(_spellings(path.name, layer))
    table = {w: h for w, h in merged.items() if h != w}
    return tuple(identities), _Table(table, frozenset(words) | table.keys(), digest.hexdigest()[:8])


class _Tables:
    """每一版目前在用的詞表；檔案換過才重讀，新的一組有問題就整組沿用舊的。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: dict[tuple[Path, str], tuple[tuple[_Identity, ...], _Table]] = {}
        self._rejected: dict[tuple[Path, str], object] = {}

    def get(self, version: str) -> _Table:
        directory = data_dir()
        key = (directory, version)
        names = [TABLES[version], "words.json", "overrides.json"]
        if version in OWN_OVERRIDES:
            names.append(OWN_OVERRIDES[version])
        paths = [directory / name for name in names]
        with self._lock:
            current = self._current.get(key)
            found: object = None
            try:
                found = tuple(_identity(path.stat()) for path in paths)
                if current and found in (current[0], self._rejected.get(key)):
                    return current[1]
                self._current[key] = _load(paths)
            except (OSError, ValueError) as exc:
                if not current:
                    raise
                if key not in self._rejected or self._rejected[key] != found:
                    logger.error("taigi_words: %s 的新檔不能用，沿用舊的：%s", version, exc)
                    self._rejected[key] = found
                return current[1]
            self._rejected.pop(key, None)
            return self._current[key][1]


_tables = _Tables()
_experimental_lock = threading.Lock()
_experimental: dict[Path, ModuleType] = {}


def _experimental_module() -> ModuleType:
    """載入一次就留著，換檔要重啟；載入失敗不留，下次再試。"""
    path = data_dir() / EXPERIMENTAL_FILE
    with _experimental_lock:
        if path not in _experimental:
            spec = importlib.util.spec_from_file_location("taigi_words_v7", path)
            if spec is None or spec.loader is None:
                raise OSError(f"{path} 不能載入")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _experimental[path] = module
        return _experimental[path]


def _segment(text: str, vocabulary: frozenset[str]) -> list[str]:
    """最長詞優先切詞；詞庫沒有的字各自成一段。"""
    out, i = [], 0
    while i < len(text):
        after_number = i > 0 and text[i - 1] in NUMERALS
        for size in range(min(MAX_WORD, len(text) - i), 0, -1):
            word = text[i : i + size]
            if size > 1 and after_number and word[0] in CLASSIFIERS:
                continue
            if size == 1 or word in vocabulary:
                out.append(word)
                i += size
                break
    return out


def convert(text: str, version: str = "v1") -> str:
    """把華語句子換成台語漢字；查不到的詞留原字。"""
    text = text.strip()
    if version not in versions():
        raise UnknownVersion(version)
    if version == EXPERIMENTAL:
        return _experimental_module().convert(text)[0]
    table = _tables.get(version)
    return "".join(table.words.get(word) or word for word in _segment(text, table.vocabulary))


def table_digest(version: str) -> str:
    """這一版實際在用的詞表內容的指紋，給音檔快取的鍵用；換上任何一個新檔都會變。"""
    if version not in TABLES:
        raise UnknownVersion(version)
    return _tables.get(version).digest


def fingerprint() -> str:
    """人工修正檔的指紋（前 8 碼），用來對回是哪一批詞表。"""
    return hashlib.sha256((data_dir() / "overrides.json").read_bytes()).hexdigest()[:8]


def warm_up() -> None:
    """啟動時先載入；v7 第一次要約 2 秒。讀不到只記錄：台語會換下一家，其他語言照常。"""
    for version in versions():
        try:
            convert("測試", version)
        except Exception:  # noqa: BLE001 - 少一版詞表不能擋住後端啟動
            logger.exception("taigi_words: %s 載入失敗，資料目錄 %s", version, data_dir())
    try:
        logger.warning("taigi_words: 詞表 %s 已載入（%s）", fingerprint(), data_dir())
    except OSError:
        pass
