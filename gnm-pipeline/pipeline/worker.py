"""arq worker: one ``build_gnm_face`` job at a time, for the backend's "產生 gnm".

The backend enqueues ``{"job_id", "input_path", "output_dir"}`` on ``vman:gnm-pipeline`` and owns the record under
``vman:avatar-pipeline:job:<id>`` (backend/app/avatar/jobs.py); this side only merges progress into it. The work runs
in a process of its own, so that a crash, a timeout or the memory guard ends that job and not the worker.

This shares a host with production services. A job waits while less than START_GB is available, and is stopped when
less than STOP_GB is left: the container's own limit protects the host from this job, not the others from each other.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any

from arq import Retry
from arq.connections import RedisSettings
from arq.constants import in_progress_key_prefix, job_key_prefix, retry_key_prefix
from arq.worker import func
from redis.asyncio import Redis

from . import files

logger = logging.getLogger("gnm_pipeline.worker")

QUEUE_NAME = "vman:gnm-pipeline"
JOB_KEY_PREFIX = "vman:avatar-pipeline:job:"
JOB_TTL_SECONDS = 24 * 60 * 60
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379")
START_GB = float(os.environ.get("GNM_START_AVAILABLE_GB", "25"))
STOP_GB = float(os.environ.get("GNM_STOP_AVAILABLE_GB", "14"))
WAIT_SECONDS = 120
MOST_WAITS = 180                     # six hours
JOB_SECONDS = int(os.environ.get("GNM_JOB_TIMEOUT", "1800"))
WATCH_SECONDS = 3
LOW_READINGS = 3                     # a short dip does not end a job
STEPS = ("photo", "cut out", "face", "teeth", "pack")
FINISHED = re.compile(rf"({'|'.join(STEPS)}): \d+ s$")
UNSUITABLE = "unsuitable: "
BROKEN = "產製失敗，請重跑；仍然失敗就換一張照片"


def available_gb(path: str = "/proc/meminfo") -> float:
    """Memory the host can still give out; a container reads the host's numbers here."""
    for line in Path(path).read_text(encoding="ascii").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) / 1024**2
    raise RuntimeError(f"{path} has no MemAvailable")


async def write_status(redis: Redis, job_id: str, **fields: Any) -> None:
    raw = await redis.get(JOB_KEY_PREFIX + job_id)
    if raw is None:                  # deleted or expired: do not bring back half a record
        return
    record = json.loads(raw) | fields | {"updated_at": time.time()}
    await redis.set(JOB_KEY_PREFIX + job_id, json.dumps(record), ex=JOB_TTL_SECONDS)


def _command(data: dict[str, Any]) -> list[str]:
    return [sys.executable, "-m", "pipeline", "make", str(data["input_path"]), str(data["output_dir"])]


def _end(process: asyncio.subprocess.Process) -> None:
    # The fit has a process of its own below this one: end the whole group.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


async def _guard(process: asyncio.subprocess.Process) -> str:
    low = 0
    while True:
        await asyncio.sleep(WATCH_SECONDS)
        low = low + 1 if available_gb() < STOP_GB else 0
        if low >= LOW_READINGS:
            _end(process)
            return "主機記憶體不足，已停止產製，請稍後重跑"


async def build_gnm_face(ctx: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    redis: Redis = ctx["status_redis"]
    job_id = str(data["job_id"])
    if await redis.get(JOB_KEY_PREFIX + job_id) is None:
        logger.info("job_without_record job_id=%s", job_id)      # deleted or expired: nobody would get the result
        return {"state": "gone"}
    if available_gb() < START_GB:
        if ctx.get("job_try", 1) >= MOST_WAITS:
            await write_status(redis, job_id, state="failed", error="等了很久主機記憶體仍然不足，請稍後重跑")
            return {"state": "failed"}
        await write_status(redis, job_id, stage="waiting_memory")
        raise Retry(defer=WAIT_SECONDS)

    await write_status(redis, job_id, state="running", stage=STEPS[0], done=0, total=len(STEPS))
    process = await asyncio.create_subprocess_exec(
        *_command(data), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    guard = asyncio.create_task(_guard(process))
    reason, noise = "", deque(maxlen=20)
    try:
        async for line in process.stdout:
            text = line.decode("utf-8", errors="ignore").strip()
            if text.startswith(UNSUITABLE):
                reason = text.removeprefix(UNSUITABLE)
            elif found := FINISHED.match(text):
                done = STEPS.index(found[1]) + 1
                await write_status(redis, job_id, stage=STEPS[min(done, len(STEPS) - 1)], done=done, total=len(STEPS))
            elif text:
                noise.append(text)
        code = await process.wait()
    finally:                         # also when arq cancels the job for taking too long
        _end(process)                # a child may hold on after the first process has gone
        await process.wait()
        guard.cancel()
    stopped = guard.result() if guard.done() and not guard.cancelled() and guard.exception() is None else ""
    if code == 0 and not stopped:
        logger.info("job_done job_id=%s", job_id)
        await write_status(redis, job_id, state="done", stage="done")
        return {"state": "done"}
    # What the photo's owner can act on is shown; anything else goes to the log.
    logger.error("job_failed job_id=%s code=%s output=%s", job_id, code, "\n".join(noise)[-2000:])
    error = stopped or reason or BROKEN
    await write_status(redis, job_id, state="failed", error=error)
    return {"state": "failed", "error": error}


async def run(ctx: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """build_gnm_face with its time limit; arq's own would leave the record saying "running" for ever."""
    try:
        return await asyncio.wait_for(build_gnm_face(ctx, data), JOB_SECONDS)
    except Retry:                    # waiting for memory
        raise
    except asyncio.CancelledError:   # stopped in order: arq hands the job back and it starts anew
        await write_status(ctx["status_redis"], str(data["job_id"]), state="queued", stage="queued", done=0, total=0)
        raise
    except TimeoutError:
        error = "產製超過時間上限，已停止，請重跑"
    except Exception:                # e.g. no process could be started: the record must not stay "running"
        logger.exception("job_crashed job_id=%s", data["job_id"])
        error = BROKEN
    await write_status(ctx["status_redis"], str(data["job_id"]), state="failed", error=error)
    return {"state": "failed"}


async def fail_interrupted(redis: Redis) -> None:
    """End what a killed worker left half done; one that is stopped in order hands its job back as "queued".

    arq would run it again by itself, but only after half an hour of "running", and if this job is what brought the
    host down it would do so again. There is one worker for this queue, so one that is "running" at the start is a
    dead one's. The record tells, and not arq's own mark, which runs out.
    """
    for name in await redis.zrange(QUEUE_NAME, 0, -1):
        name = name.decode("utf-8") if isinstance(name, bytes) else name
        job_id = name.rsplit(":", 1)[0]
        raw = await redis.get(JOB_KEY_PREFIX + job_id)
        state = json.loads(raw).get("state") if raw else None
        await redis.delete(in_progress_key_prefix + name)
        if state == "queued":
            continue
        if state == "running":       # said first: once it is out of the queue, nobody finds it here again
            await write_status(redis, job_id, state="failed", error="產製服務中斷，這一件沒有做完，請重跑")
            logger.error("job_interrupted job_id=%s", job_id)
        # Done, failed or deleted by now: only arq has not heard of it yet.
        await redis.zrem(QUEUE_NAME, name)
        await redis.delete(job_key_prefix + name, retry_key_prefix + name)


async def startup(ctx: dict[str, Any]) -> None:
    ctx["status_redis"] = Redis.from_url(REDIS_URL)
    await fail_interrupted(ctx["status_redis"])
    # Before the first job is taken: 3.6 GB the first time, a check of the hashes later.
    for name, item in files.FILES.items():
        if await asyncio.to_thread(files.fetch, name):
            logger.info("downloaded %s", item.path)


async def shutdown(ctx: dict[str, Any]) -> None:
    if redis := ctx.get("status_redis"):
        await redis.aclose()


class WorkerSettings:
    functions = [func(run, name="build_gnm_face")]
    queue_name = QUEUE_NAME
    redis_settings = RedisSettings.from_dsn(REDIS_URL)
    on_startup = startup
    on_shutdown = shutdown
    max_jobs = 1
    job_timeout = JOB_SECONDS + 60
    max_tries = MOST_WAITS
    # The backend refuses new jobs when this key is gone, instead of queueing them for nobody.
    health_check_interval = 30
