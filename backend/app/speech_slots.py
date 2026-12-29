"""Shared concurrency limit for the intranet speech API, with a first-come queue.

批次流量與正式站對話用同一台 GPU，所以整個入口同時只放行幾個，其餘排隊。名額放 Redis，
全部 worker 共用一份；持有者定期續約，worker 中途死掉時名額幾十秒內自己釋出。排隊照先來
後到，否則人多時運氣差的請求會等滿上限還輪不到。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from time import monotonic

from app.gateway.redis_pool import get_redis

logger = logging.getLogger("backend.speech_slots")

_ACTIVE = "openvman:speech:active"
_WAITING = "openvman:speech:waiting"
_SEEN = "openvman:speech:seen"

LEASE_MS = 30_000
RENEW_SECONDS = 10.0
POLL_SECONDS = 0.1
# 排隊的人每次輪詢都會更新；超過這麼久沒更新就是走了，不能讓它卡在隊伍前面。
WAITER_TTL_MS = 5_000
# 名額兩個、一句一兩秒時，60 秒內消化不了更多；再排只是占著連線與上傳檔。
MAX_WAITING = 64
RETRY_AFTER_SECONDS = 10

# 時間用 Redis 自己的，各 worker 才不會各算各的。
_ACQUIRE = """
local active, waiting, seen = KEYS[1], KEYS[2], KEYS[3]
local member, limit = ARGV[1], tonumber(ARGV[2])
local lease, ttl, max_waiting = tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', active, '-inf', now)
for _, gone in ipairs(redis.call('ZRANGEBYSCORE', seen, '-inf', now)) do
    redis.call('ZREM', waiting, gone)
    redis.call('ZREM', seen, gone)
end
if not redis.call('ZSCORE', waiting, member) then
    if redis.call('ZCARD', waiting) >= max_waiting then return -1 end
    redis.call('ZADD', waiting, now, member)
end
redis.call('ZADD', seen, now + ttl, member)
if redis.call('ZRANK', waiting, member) < limit - redis.call('ZCARD', active) then
    redis.call('ZREM', waiting, member)
    redis.call('ZREM', seen, member)
    redis.call('ZADD', active, now + lease, member)
    return 1
end
return 0
"""

_RENEW = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
return redis.call('ZADD', KEYS[1], 'XX', now + tonumber(ARGV[2]), ARGV[1])
"""


class SlotError(Exception):
    """No slot for this request."""


class QueueFull(SlotError):
    """Too many already waiting, or the wait ran out."""


class LimiterUnavailable(SlotError):
    """Redis is down: the shared count is unknown, so nothing may run."""


class CallerGone(SlotError):
    """The caller hung up while waiting."""


async def _release(redis, member: str) -> None:
    with suppress(Exception):  # 釋放失敗就等租約過期
        pipe = redis.pipeline()
        for key in (_ACTIVE, _WAITING, _SEEN):
            pipe.zrem(key, member)
        await pipe.execute()


async def _renew(redis, member: str) -> None:
    while True:
        await asyncio.sleep(RENEW_SECONDS)
        try:
            await redis.eval(_RENEW, 1, _ACTIVE, member, LEASE_MS)
        except Exception as exc:  # noqa: BLE001 - 下一輪再續
            logger.warning("speech_slot_renew_failed error=%s", type(exc).__name__)


@asynccontextmanager
async def speech_slot(
    *, limit: int, wait_seconds: float, gone: Callable[[], bool] = lambda: False,
) -> AsyncIterator[float]:
    """Hold one slot; yields the seconds spent waiting for it.

    Redis 不通時不放行：不知道別的 worker 放了幾個，放行就可能把正式站的 GPU 塞滿。
    """
    redis = await get_redis()
    if redis is None:
        raise LimiterUnavailable
    member = uuid.uuid4().hex
    started = monotonic()
    renewal: asyncio.Task[None] | None = None
    try:
        while True:
            try:
                state = await redis.eval(
                    _ACQUIRE, 3, _ACTIVE, _WAITING, _SEEN,
                    member, limit, LEASE_MS, WAITER_TTL_MS, MAX_WAITING,
                )
            except Exception as exc:
                raise LimiterUnavailable from exc
            if state == 1:
                break
            if state < 0 or monotonic() - started >= wait_seconds:
                raise QueueFull
            if gone():
                raise CallerGone
            await asyncio.sleep(POLL_SECONDS)
        waited = monotonic() - started
        renewal = asyncio.create_task(_renew(redis, member))
        yield waited
    finally:
        if renewal is not None:
            renewal.cancel()
        # 請求被取消時也要還；shield 讓還名額這一步跑完。
        await asyncio.shield(_release(redis, member))
