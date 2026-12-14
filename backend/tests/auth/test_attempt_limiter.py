"""Failed-attempt limits shared across Backend processes through Redis."""

from __future__ import annotations

from math import ceil
from threading import Lock
from types import SimpleNamespace

from app.auth.attempt_limiter import FailedAttemptLimiter, RedisAttemptLimiter
from app.auth.runtime import _limiter


class _SortedSets:
    """Just the Redis sorted-set calls the limiter makes, shared like one server."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.sets: dict[str, dict[str, float]] = {}

    def zremrangebyscore(self, name, low, high):
        members = self.sets.get(name, {})
        for member, score in list(members.items()):
            if score <= high:
                del members[member]

    def zcard(self, name):
        return len(self.sets.get(name, {}))

    def zrange(self, name, start, end, withscores=False):
        ordered = sorted(self.sets.get(name, {}).items(), key=lambda item: item[1])
        return ordered[start : end + 1]

    def zadd(self, name, mapping):
        self.sets.setdefault(name, {}).update(mapping)

    def zrem(self, name, member):
        return int(self.sets[name].pop(member, None) is not None)

    def eval(self, script, count, name, now, window, limit, member):
        # 模擬單次 EVAL 的不可分割性，不執行 Lua。
        with self.lock:
            self.zremrangebyscore(name, "-inf", now - window)
            index = self.zcard(name) - limit
            if index >= 0:
                return max(
                    1, ceil(self.zrange(name, index, index)[0][1] + window - now)
                )
            self.zadd(name, {member: now})
            self.expire(name, ceil(window) + 1)
            return 0

    def expire(self, name, seconds):
        pass

    def delete(self, name):
        self.sets.pop(name, None)

    def pipeline(self):
        server = self

        class _Pipe:
            def __init__(self):
                self.calls = []

            def __getattr__(self, attr):
                return lambda *a, **kw: self.calls.append((attr, a, kw))

            def execute(self):
                return [getattr(server, attr)(*a, **kw) for attr, a, kw in self.calls]

        return _Pipe()


def test_two_processes_share_one_lockout():
    server = _SortedSets()
    now = [1000.0]
    first, second = (
        RedisAttemptLimiter(
            server, "password", max_failures=3, window_seconds=60, clock=lambda: now[0]
        )
        for _ in range(2)
    )
    first.record_failure("kiosk")
    second.record_failure("kiosk")
    assert first.retry_after("kiosk") is None
    first.record_failure("kiosk")
    # 三次失敗分散在兩個 process，任一個都要擋。
    assert second.retry_after("kiosk") == 60
    now[0] += 30
    assert first.retry_after("kiosk") == 30
    now[0] += 31
    assert second.retry_after("kiosk") is None


def test_reset_clears_the_shared_count():
    server = _SortedSets()
    limiter = RedisAttemptLimiter(
        server, "password", max_failures=1, window_seconds=60, clock=lambda: 5.0
    )
    limiter.record_failure("kiosk")
    assert limiter.retry_after("kiosk") == 60
    limiter.reset("kiosk")
    assert limiter.retry_after("kiosk") is None


def test_redis_outage_still_limits_locally():
    class _Down:
        def __getattr__(self, attr):
            def fail(*a, **kw):
                raise ConnectionError("redis down")

            return fail

    limiter = RedisAttemptLimiter(
        _Down(), "password", max_failures=2, window_seconds=60
    )
    limiter.record_failure("kiosk")
    limiter.record_failure("kiosk")
    assert limiter.retry_after("kiosk") is not None


def test_single_process_keeps_the_in_memory_limiter():
    config = SimpleNamespace(backend_workers=1, redis_url="redis://redis:6379")
    assert isinstance(_limiter(config, "password"), FailedAttemptLimiter)
    config.backend_workers = 4
    assert isinstance(_limiter(config, "password"), RedisAttemptLimiter)


def test_expired_idle_keys_are_collected():
    now = [0]
    limiter = FailedAttemptLimiter(clock=lambda: now[0])
    limiter.record_failure("idle")
    now[0] = 301
    limiter.record_failure("active")
    assert set(limiter._failures) == {"active"}


def test_capacity_discards_oldest():
    limiter = FailedAttemptLimiter(max_keys=2)
    for key in "abc":
        limiter.acquire(key)
    assert list(limiter._failures) == ["b", "c"]


def test_redis_reservations_are_shared_and_released_individually():
    server = _SortedSets()
    a, b = [
        RedisAttemptLimiter(server, "test", max_failures=2, clock=lambda: 1)
        for _ in range(2)
    ]
    first = a.acquire("k")
    b.acquire("k")
    assert a.acquire("k") == 300
    a.release(first)
    assert b.retry_after("k") is None
    assert not isinstance(b.acquire("k"), int)
    assert a.retry_after("k") == 300


def test_circuit_breaker_and_recovery():
    from time import sleep
    from unittest.mock import Mock

    now = [0]
    server = _SortedSets()

    def unavailable():
        sleep(0.01)
        raise ConnectionError

    original = server.pipeline
    server.pipeline = Mock(side_effect=unavailable)
    limiter = RedisAttemptLimiter(server, "test", max_failures=1, clock=lambda: now[0])
    limiter.record_failure("k")
    assert limiter.retry_after("k") == 300
    assert server.pipeline.call_count == 1
    server.pipeline = original
    now[0] = 31
    assert limiter.retry_after("k") == 269
    assert limiter.acquire("k") == 269
    assert server.zcard(limiter._key("k")) == 0
    now[0] = 301
    assert limiter.retry_after("k") is None


def test_login_circuit_shared_by_layers(monkeypatch, tmp_path):
    from time import sleep
    from unittest.mock import Mock

    from app.auth.runtime import build_auth_runtime
    from app.config import TTSRouterConfig

    def unavailable(*args):
        sleep(0.01)
        raise ConnectionError

    client = Mock()
    client.eval.side_effect = unavailable
    monkeypatch.setattr("redis.Redis.from_url", lambda *a, **kw: client)
    runtime = build_auth_runtime(
        TTSRouterConfig(
            _env_file=None,
            env="dev",
            backend_workers=4,
            auth_database_path=str(tmp_path / "test.db"),
        )
    )
    for _ in range(2):
        runtime.login_throttle.begin("x", "192.0.2.1", limit_account=True).abandon()
    assert client.eval.call_count == 1
    assert len(client.method_calls) == 1


def test_capacity_prefers_expired_key_after_release():
    now = [0]
    limiter = FailedAttemptLimiter(max_keys=2, clock=lambda: now[0])
    limiter.record_failure("first")
    now[0] = 200
    limiter.record_failure("idle")
    now[0] = 301
    limiter.record_failure("active")
    limiter.release(limiter.acquire("idle"))
    now[0] = 501
    limiter.record_failure("new")
    assert set(limiter._failures) == {"active", "new"}
