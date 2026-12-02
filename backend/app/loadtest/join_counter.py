"""Count how many times people entered a load test, without writing the auth DB.

join 刻意整支只讀 auth DB（一百支手機同時掃不能變成一百個寫入交易），所以進場次數
放在 Redis（多個 worker 共用）或單一 process 的記憶體。計不到只是主持頁看不到數字，
不能因此擋人進場。

數的是「進場次數」，不是人數：同一支手機重掃且沿用原本帳號不算，換帳號（replace_existing）
或清掉 cookie 再掃會再算一次。帳號只有五個、大家共用，人數本來就不可能從帳號推回去。
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Protocol

logger = logging.getLogger("backend.loadtest")

_KEY_PREFIX = "openvman:loadtest:joins:"


class JoinCounter(Protocol):
    def add(self, session_id: str, *, ttl_seconds: int) -> None: ...

    def get(self, session_id: str) -> int | None: ...


class MemoryJoinCounter:
    """One process only (BACKEND_WORKERS=1, tests)."""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}
        self._lock = threading.Lock()

    def add(self, session_id: str, *, ttl_seconds: int) -> None:
        with self._lock:
            self._counts[session_id] = self._counts.get(session_id, 0) + 1

    def get(self, session_id: str) -> int | None:
        with self._lock:
            return self._counts.get(session_id, 0)


class RedisJoinCounter:
    def __init__(self, client: Any) -> None:
        self._client = client

    def add(self, session_id: str, *, ttl_seconds: int) -> None:
        key = _KEY_PREFIX + session_id
        try:
            pipe = self._client.pipeline()
            pipe.incr(key)
            pipe.expire(key, max(1, ttl_seconds))
            pipe.execute()
        except Exception:  # noqa: BLE001 - 計數失敗不能擋人進場
            logger.warning("loadtest_join_count_failed session_id=%s", session_id, exc_info=True)

    def get(self, session_id: str) -> int | None:
        try:
            value = self._client.get(_KEY_PREFIX + session_id)
            return int(value) if value is not None else 0
        except Exception:  # noqa: BLE001 - 讀不到或值壞掉就讓主持頁顯示「不明」
            logger.warning("loadtest_join_count_read_failed session_id=%s", session_id, exc_info=True)
            return None
