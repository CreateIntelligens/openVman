"""Turn Mandarin text into Taiwanese wording, in process or through CosyVoice's word tables."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from app import taigi_words
from app.config import TTSRouterConfig
from app.tts_spoken_numbers import speak_taiwanese_numbers, write_out_dates

#: 詞表查詢實測中位數 25 ms、最慢 44 ms；查不到就讓這一站失敗換下一家，
#: 不能讓一個查表把整句 TTS 卡住數秒。
DEFAULT_HANJI_TIMEOUT_SECONDS = 0.8

logger = logging.getLogger("backend")


class UnknownHanjiVersion(RuntimeError):
    """指定的詞表版本不存在；訊息列出可用的版本。"""


def _local(config: Any) -> bool:
    # 測試替身的屬性可能是 MagicMock，只認真正的 True。
    return getattr(config, "tts_hanji_local", False) is True


def _digest(version: str) -> str:
    try:
        return taigi_words.table_digest(version)
    except (OSError, ValueError):
        # 讀不到詞表時用它的那一站自己會失敗，不能連累同一條路上的其他引擎。
        return "missing"


def hanji_source(config: Any) -> str:
    """音檔快取的鍵用：詞表從哪裡來；本機查表時內容一換就變。沒有詞表時是空字串。"""
    if not _local(config):
        return getattr(
            config, "effective_tts_hanji_convert_url",
            getattr(config, "tts_hanji_convert_url", ""),
        )
    if not config.tts_hanji_convert_enabled:
        return ""
    return "-".join((
        "local",
        _digest(config.tts_voxcpm_hanji_version),
        _digest(config.tts_cosyvoice_hanji_version),
    ))


async def hanji_source_async(config: Any) -> str:
    """``hanji_source`` 給事件迴圈用：換檔後要重讀約 1 MB，不能在迴圈裡做。"""
    if _local(config):
        return await asyncio.to_thread(hanji_source, config)
    return hanji_source(config)


class HanjiConverter:
    """Convert independently for each engine so fallback keeps its source text.

    查完詞表才把阿拉伯數字改成讀法，順序不能反：國字數字過詞表會被換壞。
    """

    def __init__(self, config: TTSRouterConfig) -> None:
        self.url = getattr(
            config, "effective_tts_hanji_convert_url",
            getattr(config, "tts_hanji_convert_url", ""),
        ).strip()
        value = getattr(config, "tts_hanji_timeout_seconds", None)
        self.timeout = (
            float(value) if isinstance(value, (int, float)) and value > 0
            else DEFAULT_HANJI_TIMEOUT_SECONDS
        )
        self.local = _local(config) and config.tts_hanji_convert_enabled
        self.enabled = self.local or bool(self.url)

    @staticmethod
    def _result(response: httpx.Response, version: str) -> str:
        response.raise_for_status()
        try:
            data = response.json()
        except ValueError as exc:
            raise RuntimeError("Invalid Taiwanese word table response") from exc
        if (
            not isinstance(data, dict)
            or data.get("version") != version
            or not isinstance(data.get("converted"), str)
            or not data["converted"].strip()
        ):
            raise RuntimeError("Invalid Taiwanese word table response")
        return data["converted"]

    @staticmethod
    def _convert_locally(text: str, version: str) -> str:
        try:
            converted = taigi_words.convert(write_out_dates(text), version)
        except taigi_words.UnknownVersion as exc:
            raise UnknownHanjiVersion(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - v7 載入時什麼都可能丟；一律讓這一站失敗換下一家
            logger.error("taigi_words: %s 查表失敗：%r", version, exc)
            raise RuntimeError("Taiwanese word table unusable") from exc
        if not converted.strip():
            raise RuntimeError("Empty Taiwanese word table result")
        return speak_taiwanese_numbers(converted)

    def convert(self, text: str, version: str) -> str:
        if not self.enabled:
            return text
        if self.local:
            return self._convert_locally(text, version)
        # 同步路徑沒有外層牆鐘：每個階段各 timeout 秒，實際最壞約兩倍。
        with httpx.Client(timeout=self.timeout) as client:
            response = client.get(
                self.url,
                params={"text": write_out_dates(text), "version": version, "log_unknown": "false"},
            )
        return speak_taiwanese_numbers(self._result(response, version))

    async def convert_async(self, text: str, version: str) -> str:
        if not self.enabled:
            return text
        try:
            async with asyncio.timeout(self.timeout):
                if self.local:
                    return await asyncio.to_thread(self._convert_locally, text, version)
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.get(
                        self.url,
                        params={"text": write_out_dates(text), "version": version, "log_unknown": "false"},
                    )
        except TimeoutError as exc:
            # 呼叫端只認 httpx.HTTPError／RuntimeError，換成 httpx 的逾時。
            raise httpx.TimeoutException(
                f"word table timed out after {self.timeout:.1f}s",
            ) from exc
        return speak_taiwanese_numbers(self._result(response, version))
