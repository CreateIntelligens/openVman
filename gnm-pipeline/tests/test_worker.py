import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("arq")

from arq import Retry  # noqa: E402

from pipeline import worker  # noqa: E402


class FakeRedis:
    def __init__(self, record=None):
        self.store = {} if record is None else {worker.JOB_KEY_PREFIX + "j1": json.dumps(record)}
        self.seen = []

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value
        self.seen.append(json.loads(value))

    @property
    def record(self):
        return json.loads(self.store[worker.JOB_KEY_PREFIX + "j1"])


@pytest.fixture
def job(monkeypatch):
    redis = FakeRedis({"job_id": "j1", "kind": "gnm", "char_id": "hero", "state": "queued"})
    memory = {"gb": 60.0}
    monkeypatch.setattr(worker, "available_gb", lambda: memory["gb"])
    monkeypatch.setattr(worker, "WATCH_SECONDS", 0.05)

    def start(script, **ctx):
        monkeypatch.setattr(worker, "_command", lambda data: [sys.executable, "-u", "-c", script])
        return asyncio.run(worker.run({"status_redis": redis, **ctx}, {"job_id": "j1", "input_path": "a", "output_dir": "b"}))

    return start, redis, memory


def test_progress_and_the_end(job):
    start, redis, _ = job
    start("print('W0000 noise'); print('photo: 2 s'); print('cut out: 90 s'); print('pack: 2 s')")
    assert [(r["stage"], r["done"]) for r in redis.seen[:4]] == [("photo", 0), ("cut out", 1), ("face", 2), ("pack", 5)]
    assert redis.record["state"] == "done" and redis.record["char_id"] == "hero"


def test_the_steps_are_the_ones_the_work_reports():
    source = (Path(__file__).resolve().parents[1] / "pipeline/build.py").read_text(encoding="utf-8")
    assert tuple(re.findall(r'done\("([^"]+)"\)', source)) == worker.STEPS


def test_the_photo_s_fault_is_told_and_other_faults_are_not_quoted(job):
    start, redis, _ = job
    start("print('unsuitable: 照片裡找不到臉'); raise SystemExit(2)")
    assert (redis.record["state"], redis.record["error"]) == ("failed", "照片裡找不到臉")
    start("raise RuntimeError('/secret/path')")
    assert redis.record["state"] == "failed" and "secret" not in redis.record["error"]


def test_it_waits_for_memory_and_gives_up_in_the_end(job):
    start, redis, memory = job
    memory["gb"] = worker.START_GB - 1
    with pytest.raises(Retry):
        start("raise SystemExit('must not run')", job_try=1)
    assert (redis.record["state"], redis.record["stage"]) == ("queued", "waiting_memory")
    start("", job_try=worker.MOST_WAITS)
    assert redis.record["state"] == "failed"


def spawn(marker):
    """A job with a child of its own, as the fit has one."""
    return ("import subprocess, sys, time; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open({str(marker)!r}, 'w').write(str(c.pid)); time.sleep(60)")


def gone(marker, within=2.0):
    """A killed process takes a moment to go."""
    stat = Path(f"/proc/{int(marker.read_text())}/stat")
    until = time.monotonic() + within
    while time.monotonic() < until:
        try:
            if stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except (FileNotFoundError, ProcessLookupError):
            return True
        time.sleep(0.02)
    return False


def test_a_host_short_of_memory_ends_the_job_and_its_children(job, tmp_path):
    start, redis, memory = job
    marker = tmp_path / "pid"
    readings = iter([60.0] * 30)
    memory["gb"] = 60.0
    worker.available_gb = lambda: next(readings, 1.0) if marker.exists() else 60.0
    start(spawn(marker))
    assert "記憶體不足" in redis.record["error"] and gone(marker)


def test_a_job_that_takes_too_long_is_ended_and_said_so(job, tmp_path, monkeypatch):
    start, redis, _ = job
    monkeypatch.setattr(worker, "JOB_SECONDS", 2)
    marker = tmp_path / "pid"
    start(spawn(marker))
    assert "時間上限" in redis.record["error"] and gone(marker)


class Queue(FakeRedis):
    def __init__(self, *waiting):
        super().__init__({"job_id": "j1", "state": "running", "stage": "face"})
        self.waiting = list(waiting)

    async def zrange(self, key, first, last):
        assert (key, first, last) == (worker.QUEUE_NAME, 0, -1)
        return [name.encode() for name in self.waiting]

    async def zrem(self, key, name):
        self.waiting.remove(name)

    async def delete(self, *keys):
        for key in keys:
            self.store.pop(key, None)


@pytest.mark.parametrize("marked", [True, False], ids=["at once", "after arq's mark ran out"])
def test_a_job_the_last_worker_died_on_is_failed_and_the_waiting_ones_stay(marked):
    redis = Queue("j1:2", "j2:1")
    redis.store[worker.JOB_KEY_PREFIX + "j2"] = json.dumps({"job_id": "j2", "state": "queued"})
    if marked:
        redis.store[worker.in_progress_key_prefix + "j1:2"] = "1"
    asyncio.run(worker.fail_interrupted(redis))
    assert redis.record["state"] == "failed" and "中斷" in redis.record["error"]
    assert redis.waiting == ["j2:1"] and not [key for key in redis.store if key.startswith("arq:")]


def test_a_worker_that_dies_again_while_it_tidies_up_leaves_no_job_running():
    redis = Queue("j1:1")

    async def dies(*args):
        raise ConnectionError

    redis.zrem = dies
    with pytest.raises(ConnectionError):
        asyncio.run(worker.fail_interrupted(redis))
    assert redis.record["state"] == "failed"


@pytest.mark.parametrize("state", ["done", "failed"])
def test_a_job_that_had_ended_when_the_worker_died_keeps_its_end(state):
    redis = Queue("j1:1")
    redis.store = {worker.JOB_KEY_PREFIX + "j1": json.dumps({"job_id": "j1", "state": state, "error": "x"}),
                   worker.in_progress_key_prefix + "j1:1": "1"}
    asyncio.run(worker.fail_interrupted(redis))
    assert redis.record["state"] == state and redis.record["error"] == "x" and redis.waiting == []


def test_a_job_handed_back_in_order_waits_again(job, monkeypatch):
    _, redis, _ = job
    monkeypatch.setattr(worker, "_command", lambda data: [sys.executable, "-c", "import time; time.sleep(60)"])

    async def stopped():
        task = asyncio.create_task(worker.run({"status_redis": redis}, {"job_id": "j1", "input_path": "a", "output_dir": "b"}))
        while redis.record["state"] != "running":
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(stopped())
    assert (redis.record["state"], redis.record["stage"], redis.record["done"]) == ("queued", "queued", 0)
    queue = Queue("j1:1")
    queue.store = redis.store
    asyncio.run(worker.fail_interrupted(queue))
    assert queue.waiting == ["j1:1"] and queue.record["state"] == "queued"


def test_a_job_that_cannot_even_start_is_failed_and_the_reason_kept_for_the_log(job, monkeypatch, caplog):
    start, redis, _ = job

    async def refuse(*args, **options):
        raise OSError(11, "Resource temporarily unavailable")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    start("")
    assert redis.record["state"] == "failed" and "unavailable" not in redis.record["error"]
    assert "unavailable" in caplog.text


def test_a_deleted_job_is_not_brought_back(job, tmp_path):
    start, redis, memory = job
    redis.store.clear()
    ran = tmp_path / "ran"
    start(f"open({str(ran)!r}, 'w')")
    assert redis.store == {} and not ran.exists()
    memory["gb"] = 1.0
    start("", job_try=1)                             # nor does it wait for memory


def test_a_child_that_outlives_the_work_is_ended_too(job, tmp_path, monkeypatch):
    start, redis, _ = job
    monkeypatch.setattr(worker, "JOB_SECONDS", 2)
    marker = tmp_path / "pid"
    start(spawn(marker).removesuffix("time.sleep(60)"))     # the child holds on to the output
    assert "時間上限" in redis.record["error"] and gone(marker)


def test_the_numbers_read_are_the_host_s(tmp_path):
    (tmp_path / "meminfo").write_text("MemTotal: 98304000 kB\nMemAvailable:   26214400 kB\n")
    assert worker.available_gb(str(tmp_path / "meminfo")) == 25
    assert os.path.exists("/proc/meminfo")
