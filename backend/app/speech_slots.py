"""Shared concurrency limit for the intranet speech API, yielding to live conversations.

批次流量與正式站對話用同一台 GPU，所以整個入口同時只放行幾個，其餘排隊。名額放 Redis，
全部 worker 共用一份；持有者定期續約，worker 中途死掉時名額幾十秒內自己釋出。排隊照先來
後到，否則人多時運氣差的請求會等滿上限還輪不到。

只限同時數不夠：2026-12-29 實測，辨識只要一直有一個在跑，台語合成就從 2.3 秒變 4.5 秒。
所以對話請求進行中（LiveSpeechMiddleware 標記）不放新的批次，已經在跑的一兩句讓它跑完。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from time import monotonic
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

from app.gateway.redis_pool import get_redis
from app.trial.errors import SPEECH_PATH as TRIAL_SPEECH_PATH

logger = logging.getLogger("backend.speech_slots")

_ACTIVE = "openvman:speech:active"
_WAITING = "openvman:speech:waiting"
_SEEN = "openvman:speech:seen"
_LIVE = "openvman:speech:live"

LEASE_MS = 30_000
RENEW_SECONDS = 10.0
POLL_SECONDS = 0.1
# 排隊的人每次輪詢都會更新；超過這麼久沒更新就是走了，不能讓它卡在隊伍前面。
WAITER_TTL_MS = 5_000
# 名額兩個、一句一兩秒時，60 秒內消化不了更多；再排只是占著連線與上傳檔。
MAX_WAITING = 64
# 對話請求的標記；worker 中途死掉沒清到時，最多擋批次這麼久。
LIVE_TTL_MS = 30_000
RETRY_AFTER_SECONDS = 10

# 時間用 Redis 自己的，各 worker 才不會各算各的。
_ACQUIRE = """
local active, waiting, seen, live = KEYS[1], KEYS[2], KEYS[3], KEYS[4]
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
redis.call('ZREMRANGEBYSCORE', live, '-inf', now)
if redis.call('ZCARD', live) > 0 then return 0 end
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


_MARK_LIVE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
return redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[1])
"""

# 一輪對話會打到的端點。chat 也算：回答一寫完就要合成，先讓 GPU 空出來。
LIVE_PATHS = frozenset({
    "/api/v1/asr/transcribe",
    "/api/v1/chat",
    "/api/v1/chat/stream",
    "/api/v1/tts/stream",
    "/v1/audio/speech",
    TRIAL_SPEECH_PATH,
})


async def _mark_live(member: str) -> None:
    with suppress(Exception):
        redis = await get_redis()
        if redis is not None:
            await redis.eval(_MARK_LIVE, 1, _LIVE, member, LIVE_TTL_MS)


async def _unmark_live(marked: asyncio.Task[None], member: str) -> None:
    # 等標記寫完才刪，不然先刪後寫會留下一個擋批次 30 秒的幽靈。
    await marked
    with suppress(Exception):
        redis = await get_redis()
        if redis is not None:
            await redis.zrem(_LIVE, member)


class LiveSpeechMiddleware:
    """Tell the batch queue that a conversation request is running.

    對話不等 Redis：標記在背景寫，Redis 慢或不通時對話照常。串流回應算到送完為止。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        # 事件迴圈只對 task 留弱參考，不存著會跑到一半被回收。
        self._tasks: set[asyncio.Task[None]] = set()

    def _background(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http" or scope["method"] != "POST"
            or scope["path"] not in LIVE_PATHS
        ):
            await self.app(scope, receive, send)
            return
        member = uuid.uuid4().hex
        marked = self._background(_mark_live(member))
        try:
            await self.app(scope, receive, send)
        finally:
            self._background(_unmark_live(marked, member))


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
            if gone():
                raise CallerGone
            try:
                state = await redis.eval(
                    _ACQUIRE, 4, _ACTIVE, _WAITING, _SEEN, _LIVE,
                    member, limit, LEASE_MS, WAITER_TTL_MS, MAX_WAITING,
                )
            except Exception as exc:
                raise LimiterUnavailable from exc
            if state == 1:
                break
            if state < 0 or monotonic() - started >= wait_seconds:
                raise QueueFull
            await asyncio.sleep(POLL_SECONDS)
        waited = monotonic() - started
        renewal = asyncio.create_task(_renew(redis, member))
        yield waited
    finally:
        if renewal is not None:
            renewal.cancel()
        # 請求被取消時也要還；shield 讓還名額這一步跑完。
        await asyncio.shield(_release(redis, member))
