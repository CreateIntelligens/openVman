"""Sliding windows for completed failures and in-flight reservations."""

from __future__ import annotations

import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from math import ceil
from threading import Lock


@dataclass(frozen=True, slots=True)
class Attempt:
    key: str
    member: str
    local: bool = True


class FailedAttemptLimiter:
    def __init__(
        self,
        *,
        max_failures: int = 5,
        window_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 100_000,
    ) -> None:
        if max_keys < 1:
            raise ValueError("max_keys must be positive")
        self._max_keys = max_keys
        self._max_failures = max_failures
        self._window_seconds = window_seconds
        self._clock = clock
        self._next_sweep = float("-inf")
        self._first_expiry = float("inf")
        self._failures: OrderedDict[str, deque[tuple[float, str]]] = OrderedDict()
        self._lock = Lock()

    def _prune(self, key: str, now: float) -> None:
        entries = self._failures.get(key)
        if entries is None:
            return
        while entries and now - entries[0][0] >= self._window_seconds:
            entries.popleft()
        if not entries:
            del self._failures[key]

    def _retry(self, key: str, now: float) -> int | None:
        self._prune(key, now)
        entries = self._failures.get(key)
        if not entries or len(entries) < self._max_failures:
            return None
        oldest = entries[-self._max_failures][0]
        return max(1, ceil(oldest + self._window_seconds - now))

    def retry_after(self, key: str) -> int | None:
        with self._lock:
            return self._retry(key, self._clock())

    def _reserve(self, key: str, *, check: bool) -> Attempt | int:
        with self._lock:
            now = self._clock()
            full = key not in self._failures and len(self._failures) >= self._max_keys
            # 釋放預留後，最近寫入的鍵可能只剩舊紀錄。依最早到期時間
            # 決定滿載時是否需清理，避免每次新增都掃十萬鍵。
            if now >= self._next_sweep or (full and now >= self._first_expiry):
                self._first_expiry = float("inf")
                for name in list(self._failures):
                    self._prune(name, now)
                    if entries := self._failures.get(name):
                        self._first_expiry = min(
                            self._first_expiry, entries[0][0] + self._window_seconds
                        )
                self._next_sweep = now + self._window_seconds
            wait = self._retry(key, now)
            if check and wait:
                return wait
            if full and len(self._failures) >= self._max_keys:
                self._failures.popitem(last=False)
            self._first_expiry = min(self._first_expiry, now + self._window_seconds)
            attempt = Attempt(key, uuid.uuid4().hex)
            self._failures.setdefault(key, deque()).append((now, attempt.member))
            self._failures.move_to_end(key)
            return attempt

    def acquire(self, key: str) -> Attempt | int:
        return self._reserve(key, check=True)

    def record_failure(self, key: str) -> None:
        self._reserve(key, check=False)

    def release(self, attempt: Attempt) -> None:
        with self._lock:
            entries = self._failures.get(attempt.key)
            if entries:
                remaining = deque(e for e in entries if e[1] != attempt.member)
                if remaining:
                    self._failures[attempt.key] = remaining
                else:
                    del self._failures[attempt.key]

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


_ACQUIRE = """
local key = KEYS[1]
local now, window, limit = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
if count >= limit then
    local i = count - limit
    local score = redis.call('ZRANGE', key, i, i, 'WITHSCORES')[2]
    return math.max(1, math.ceil(tonumber(score) + window - now))
end
redis.call('ZADD', key, ARGV[1], ARGV[4])
redis.call('EXPIRE', key, math.ceil(window) + 1)
return 0
"""


@dataclass
class RedisCircuit:
    # 登入三層共用，連線中斷時只承受一次逾時。
    retry_at: float = 0


class RedisAttemptLimiter:
    def __init__(
        self,
        client,
        namespace: str,
        *,
        max_failures: int = 5,
        window_seconds: float = 300.0,
        clock: Callable[[], float] = time.time,
        circuit: RedisCircuit | None = None,
    ) -> None:
        self._redis = client
        self._namespace = namespace
        self._max_failures = max_failures
        self._window_seconds = window_seconds
        self._clock = clock
        self._circuit = circuit or RedisCircuit()
        self._local = FailedAttemptLimiter(
            max_failures=max_failures,
            window_seconds=window_seconds,
            clock=clock,
        )

    def _key(self, key: str) -> str:
        return f"vman:attempts:{self._namespace}:{key}"

    def _run(self, operation: Callable[[], int]) -> int | None:
        if self._clock() < self._circuit.retry_at:
            return None
        try:
            return operation()
        except Exception:  # noqa: BLE001 - Redis 故障時保留本機防護。
            self._circuit.retry_at = self._clock() + 30
            return None

    def retry_after(self, key: str) -> int | None:
        now = self._clock()
        name = self._key(key)

        def read() -> int:
            pipe = self._redis.pipeline()
            pipe.zremrangebyscore(name, "-inf", now - self._window_seconds)
            pipe.zcard(name)
            _, count = pipe.execute()
            index = count - self._max_failures
            if index < 0:
                return 0
            rows = self._redis.zrange(name, index, index, withscores=True)
            return max(1, ceil(rows[0][1] + self._window_seconds - now)) if rows else 0

        return max(self._run(read) or 0, self._local.retry_after(key) or 0) or None

    def acquire(self, key: str) -> Attempt | int:
        attempt = Attempt(key, uuid.uuid4().hex, local=False)
        wait = self._run(
            lambda: self._redis.eval(
                _ACQUIRE,
                1,
                self._key(key),
                self._clock(),
                self._window_seconds,
                self._max_failures,
                attempt.member,
            )
        )
        if wait is None:
            return self._local.acquire(key)
        local_wait = self._local.retry_after(key) or 0
        if local_wait and not wait:
            self.release(attempt)
        return max(wait, local_wait) or attempt

    def release(self, attempt: Attempt) -> None:
        if attempt.local:
            self._local.release(attempt)
        else:
            self._run(lambda: self._redis.zrem(self._key(attempt.key), attempt.member))

    def record_failure(self, key: str) -> None:
        name = self._key(key)

        def write() -> int:
            pipe = self._redis.pipeline()
            pipe.zadd(name, {uuid.uuid4().hex: self._clock()})
            pipe.expire(name, ceil(self._window_seconds) + 1)
            pipe.execute()
            return 1

        if self._run(write) is None:
            self._local.record_failure(key)

    def reset(self, key: str) -> None:
        self._run(lambda: self._redis.delete(self._key(key)))
        self._local.reset(key)
