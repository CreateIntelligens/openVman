"""The Redis queue behind the intranet speech API, against a real Redis.

    docker run -d --rm --name speech-slots-redis redis:7-alpine
    TEST_REDIS_URL=redis://<ip>:6379 python -m pytest tests/test_speech_slots.py

名額的規則全寫在 Lua 裡，用假的 Redis 測只是在測假的；沒給 TEST_REDIS_URL 就略過。
"""

from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio

from app import speech_slots
from app.speech_slots import (
    CallerGone,
    LimiterUnavailable,
    LiveSpeechMiddleware,
    QueueFull,
    speech_slot,
)

REDIS_URL = os.environ.get("TEST_REDIS_URL", "")
needs_redis = pytest.mark.skipif(not REDIS_URL, reason="set TEST_REDIS_URL")


@pytest_asyncio.fixture
async def redis(monkeypatch):
    import redis.asyncio as aioredis

    client = aioredis.from_url(REDIS_URL)
    # 測試會檢查「沒有留下任何 key」；裡面有東西就不是測試專用的，不能碰。
    if await client.dbsize():
        await client.aclose()
        pytest.fail("TEST_REDIS_URL is not empty; use a throwaway Redis")

    async def get():
        return client

    monkeypatch.setattr(speech_slots, "get_redis", get)
    yield client
    await client.delete(
        speech_slots._ACTIVE, speech_slots._WAITING, speech_slots._SEEN, speech_slots._LIVE,
    )
    await client.aclose()


@pytest.mark.asyncio
async def test_no_redis_means_no_slot(monkeypatch):
    async def down():
        return None

    monkeypatch.setattr(speech_slots, "get_redis", down)
    with pytest.raises(LimiterUnavailable):
        async with speech_slot(limit=2, wait_seconds=1):
            pytest.fail("ran without a shared count")


@needs_redis
@pytest.mark.asyncio
async def test_never_more_than_the_limit_and_first_come_first_served(redis):
    running = peak = 0
    order: list[int] = []

    async def job(index: int):
        nonlocal running, peak
        async with speech_slot(limit=2, wait_seconds=20):
            order.append(index)
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.15)
            running -= 1

    tasks = []
    for index in range(10):
        tasks.append(asyncio.create_task(job(index)))
        await asyncio.sleep(0.01)
    await asyncio.gather(*tasks)
    assert peak == 2
    assert order == sorted(order)
    assert await redis.keys("*") == []


@needs_redis
@pytest.mark.asyncio
async def test_waiting_ends_with_queue_full(redis):
    async with speech_slot(limit=1, wait_seconds=1):
        with pytest.raises(QueueFull):
            async with speech_slot(limit=1, wait_seconds=0.3):
                pytest.fail("got a second slot")
    # 等不到的人不能留在隊伍裡擋住後面的。
    async with speech_slot(limit=1, wait_seconds=0.3):
        pass


@needs_redis
@pytest.mark.asyncio
async def test_long_queue_is_refused_at_once(redis, monkeypatch):
    monkeypatch.setattr(speech_slots, "MAX_WAITING", 1)
    async with speech_slot(limit=1, wait_seconds=1):
        waiter = asyncio.create_task(_hold(wait_seconds=5))
        await asyncio.sleep(0.15)
        with pytest.raises(QueueFull):
            async with speech_slot(limit=1, wait_seconds=5):
                pytest.fail("joined a full queue")
    await waiter


async def _hold(*, wait_seconds: float, seconds: float = 0.0) -> None:
    async with speech_slot(limit=1, wait_seconds=wait_seconds):
        await asyncio.sleep(seconds)


@needs_redis
@pytest.mark.asyncio
async def test_caller_who_left_gives_up_its_place(redis):
    async with speech_slot(limit=1, wait_seconds=1):
        with pytest.raises(CallerGone):
            async with speech_slot(limit=1, wait_seconds=5, gone=lambda: True):
                pytest.fail("ran for nobody")
    assert await redis.keys("*") == []


@needs_redis
@pytest.mark.asyncio
async def test_slot_of_a_dead_worker_expires_but_a_live_one_is_renewed(redis, monkeypatch):
    monkeypatch.setattr(speech_slots, "LEASE_MS", 400)
    monkeypatch.setattr(speech_slots, "RENEW_SECONDS", 0.1)
    # 死掉的 worker：名額在，但沒有人續約。
    assert await redis.eval(
        speech_slots._ACQUIRE, 4, speech_slots._ACTIVE, speech_slots._WAITING,
        speech_slots._SEEN, speech_slots._LIVE, "dead", 1, 400, 5000, 64,
    ) == 1
    async with speech_slot(limit=1, wait_seconds=2) as waited:
        assert waited >= 0.2
        with pytest.raises(QueueFull):
            async with speech_slot(limit=1, wait_seconds=0.8):
                pytest.fail("the live holder lost its slot")


@needs_redis
@pytest.mark.asyncio
async def test_cancelled_request_returns_its_slot(redis):
    task = asyncio.create_task(_hold(wait_seconds=1, seconds=30))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _hold(wait_seconds=0.3)


@pytest.mark.asyncio
async def test_caller_already_gone_never_gets_a_free_slot(monkeypatch):
    class Free:
        async def eval(self, *_):
            return 1

    async def get():
        return Free()

    monkeypatch.setattr(speech_slots, "get_redis", get)
    with pytest.raises(CallerGone):
        async with speech_slot(limit=1, wait_seconds=1, gone=lambda: True):
            pytest.fail("ran for nobody")


def _live_app(seconds: float, path: str = "/api/v1/tts/stream"):
    async def app(scope, receive, send):
        await asyncio.sleep(seconds)

    async def request():
        await LiveSpeechMiddleware(app)(
            {"type": "http", "method": "POST", "path": path}, None, None,
        )

    return request


@needs_redis
@pytest.mark.asyncio
async def test_batch_waits_for_the_conversation_to_finish(redis):
    live = asyncio.create_task(_live_app(0.6)())
    await asyncio.sleep(0.1)
    async with speech_slot(limit=2, wait_seconds=5) as waited:
        assert live.done()
        assert waited >= 0.4
    await live


@needs_redis
@pytest.mark.asyncio
async def test_long_conversation_keeps_its_priority(redis, monkeypatch):
    monkeypatch.setattr(speech_slots, "LIVE_TTL_MS", 300)
    monkeypatch.setattr(speech_slots, "RENEW_SECONDS", 0.1)
    live = asyncio.create_task(_live_app(1.0)())
    await asyncio.sleep(0.1)
    async with speech_slot(limit=2, wait_seconds=5):
        assert live.done()
    await live


@needs_redis
@pytest.mark.asyncio
async def test_other_requests_do_not_hold_up_the_batch(redis):
    other = asyncio.create_task(_live_app(0.6, "/api/v1/projects")())
    await asyncio.sleep(0.1)
    async with speech_slot(limit=2, wait_seconds=5) as waited:
        assert waited < 0.3
    await other


@needs_redis
@pytest.mark.asyncio
async def test_instant_conversation_request_leaves_no_mark(redis):
    await asyncio.gather(*(_live_app(0)() for _ in range(20)))
    await asyncio.sleep(0.2)
    assert await redis.keys("*") == []


@pytest.mark.asyncio
async def test_conversation_never_waits_for_redis(monkeypatch):
    async def stuck():
        await asyncio.sleep(30)

    monkeypatch.setattr(speech_slots, "get_redis", stuck)
    async with asyncio.timeout(0.5):
        await _live_app(0)()
