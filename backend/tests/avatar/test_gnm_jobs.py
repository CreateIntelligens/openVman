"""Adding gnm data to a character from one photo, by way of the queue."""

import asyncio
import io
import json
import os
import time

import pytest
from PIL import Image

from app.avatar import jobs as avatar_jobs
from app.avatar.gnm_sidecar import GNM_FILENAME
from app.routes import avatar as avatar_routes

from tests.avatar.test_gnm_sidecar import GOOD
from tests.avatar.test_jobs import env  # noqa: F401


def photo(kind="PNG", size=(60, 80)):
    out = io.BytesIO()
    Image.new("RGB", size, (200, 180, 160)).save(out, kind)
    return out.getvalue()


@pytest.fixture
def ready(env):  # noqa: F811
    client, redis, pool, tmp_path = env
    redis.store[avatar_jobs.GNM_HEALTH_KEY] = "alive"
    redis.queued = queued = set()

    async def zscore(key, name):
        assert key == avatar_jobs.GNM_QUEUE_NAME
        return 1.0 if name in queued else None

    redis.zscore = zscore
    enqueue = pool.enqueue_job

    async def enqueue_job(*args, **options):
        await enqueue(*args, **options)
        queued.add(options["_job_id"])

    pool.enqueue_job = enqueue_job
    client.post(
        "/api/v1/avatar", data={"char_id": "hero", "label": "主角"},
        files={"video": ("01.webm", io.BytesIO(b"\x1a\x45\xdf\xa3v"), "video/webm"),
               "data": ("combined_data.json.gz", io.BytesIO(b"\x1f\x8bd"), "application/gzip")},
    ).raise_for_status()
    return client, redis, pool, tmp_path


def ask(client, char_id="hero", data=None, name="me.png"):
    return client.post(f"/api/v1/avatar/{char_id}/gnm-jobs", files={"photo": (name, io.BytesIO(data or photo()), "image/png")})


def kept(tmp_path):
    return [path for path in (tmp_path / "jobs").rglob("*") if path.is_file()]


def worker(redis, job, made=GOOD, **fields):
    """What gnm-pipeline does with a job."""
    key = avatar_jobs.JOB_KEY_PREFIX + job["job_id"]
    record = json.loads(redis.store[key])
    if made is not None:
        from pathlib import Path

        (Path(record["output_dir"]) / GNM_FILENAME).write_bytes(made)
    redis.store[key] = json.dumps(record | {"state": "done", "stage": "done"} | fields)


def test_a_photo_becomes_gnm_data_and_the_engine_stays(ready):
    client, redis, pool, tmp_path = ready
    answer = ask(client)
    assert answer.status_code == 200, answer.text
    job = answer.json()["job"]
    assert (job["kind"], job["state"], job["char_id"], job["label"]) == ("gnm", "queued", "hero", "主角")
    assert not {"input_path", "output_dir", "created_by"} & set(job)
    (function, payload, options), = pool.calls
    assert function == "build_gnm_face" and options["_queue_name"] == "vman:gnm-pipeline"
    assert payload["input_path"].endswith("source.png")

    worker(redis, job)
    assert client.get(f"/api/v1/avatar/jobs/{job['job_id']}").json()["job"]["state"] == "done"
    engines = client.get("/api/v1/avatar/mouth-engines").json()["engines"]["hero"]
    assert (engines["has_gnm_data"], engines["mouth_engine"]) == (True, "original")
    assert (tmp_path / "avatar/hero/01.webm").read_bytes() == b"\x1a\x45\xdf\xa3v"
    assert not kept(tmp_path), "the photo is not kept"


def test_a_bad_result_does_not_reach_the_character_and_can_be_run_again(ready):
    client, redis, pool, tmp_path = ready
    job = ask(client).json()["job"]
    worker(redis, job, made=b"broken")
    failed = client.get(f"/api/v1/avatar/jobs/{job['job_id']}").json()["job"]
    assert failed["state"] == "failed" and "無效" in failed["error"]
    assert not (tmp_path / "avatar/hero" / GNM_FILENAME).exists()

    again = client.post(f"/api/v1/avatar/jobs/{job['job_id']}/retry")
    assert again.status_code == 200 and again.json()["job"]["state"] == "queued" and "error" not in again.json()["job"]
    first, second = (options["_job_id"] for _, _, options in pool.calls)
    assert first != second, "arq skips an id it has seen"
    worker(redis, job)
    assert client.get(f"/api/v1/avatar/jobs/{job['job_id']}").json()["job"]["state"] == "done"
    assert client.post(f"/api/v1/avatar/jobs/{job['job_id']}/retry").status_code == 409


def test_one_at_a_time_for_a_character(ready):
    client, redis, _, _ = ready
    job = ask(client).json()["job"]
    assert ask(client).status_code == 409
    worker(redis, job, made=None, state="failed", error="照片裡找不到臉")
    assert client.get("/api/v1/avatar/jobs").json()["jobs"][0]["error"] == "照片裡找不到臉"
    assert ask(client).status_code == 200


def test_an_old_photo_is_not_run_again_while_a_new_one_is_made(ready):
    client, redis, pool, _ = ready
    old = ask(client).json()["job"]
    worker(redis, old, made=None, state="failed", error="照片裡找不到臉")
    new = ask(client).json()["job"]
    assert client.post(f"/api/v1/avatar/jobs/{old['job_id']}/retry").status_code == 409
    # Done, but nobody has looked yet, so the character does not have it.
    worker(redis, new)
    assert client.post(f"/api/v1/avatar/jobs/{old['job_id']}/retry").status_code == 409
    assert client.get(f"/api/v1/avatar/jobs/{new['job_id']}").json()["job"]["state"] == "done"
    assert client.post(f"/api/v1/avatar/jobs/{old['job_id']}/retry").status_code == 200
    assert len(pool.calls) == 3


def test_two_requests_at_the_same_moment_make_one_job(ready, monkeypatch):
    _, redis, pool, tmp_path = ready
    for name in ("get", "set"):                      # a real Redis lets the other request go on here
        plain = getattr(redis, name)

        async def slow(*args, _plain=plain, **options):
            await asyncio.sleep(0)
            return await _plain(*args, **options)

        monkeypatch.setattr(redis, name, slow)

    async def both():
        photos = [tmp_path / f"{n}.png" for n in range(2)]
        for path in photos:
            path.write_bytes(photo())
        return await asyncio.gather(*(avatar_jobs.submit_gnm_job(
            char_id="hero", label="主角", project_id=None, created_by="a", source_name="me.png",
            source_path=str(path), suffix=".png", made_at="") for path in photos), return_exceptions=True)

    answers = asyncio.run(both())
    assert [type(answer) for answer in answers].count(avatar_jobs.JobPending) == 1, answers
    assert len(pool.calls) == 1


def test_a_character_made_anew_under_the_same_name_does_not_get_it(ready, monkeypatch):
    client, redis, _, tmp_path = ready
    job = ask(client).json()["job"]
    store = avatar_routes.get_store()
    store.delete_character("hero")
    monkeypatch.setattr("app.avatar.store._now", lambda: "2099-01-01T00:00:00Z")
    store.create_character(char_id="hero", label="別人", video_bytes=b"v", data_bytes=b"d")
    worker(redis, job)
    done = client.get(f"/api/v1/avatar/jobs/{job['job_id']}").json()["job"]
    assert done["state"] == "failed" and "重新建立" in done["error"]
    assert not (tmp_path / "avatar/hero" / GNM_FILENAME).exists()


def test_a_character_that_was_only_changed_still_gets_it(ready):
    client, redis, _, tmp_path = ready
    job = ask(client).json()["job"]
    avatar_routes.get_store().update_label("hero", "新名字")
    worker(redis, job)
    assert client.get(f"/api/v1/avatar/jobs/{job['job_id']}").json()["job"]["state"] == "done"
    assert (tmp_path / "avatar/hero" / GNM_FILENAME).exists()


def test_a_backend_that_stops_while_it_hands_over_the_file_can_do_it_again(ready, monkeypatch):
    client, redis, _, tmp_path = ready
    job = ask(client).json()["job"]
    worker(redis, job)
    plain = avatar_jobs._write

    async def stopped(*args):
        raise RuntimeError("the process ended here")

    monkeypatch.setattr(avatar_jobs, "_write", stopped)
    with pytest.raises(RuntimeError):
        client.get(f"/api/v1/avatar/jobs/{job['job_id']}")
    assert kept(tmp_path)
    monkeypatch.setattr(avatar_jobs, "_write", plain)
    assert client.get(f"/api/v1/avatar/jobs/{job['job_id']}").json()["job"]["state"] == "done"
    assert not kept(tmp_path)


def test_a_photo_does_not_outlive_its_record(ready):
    client, redis, _, tmp_path = ready
    old, recent = ask(client).json()["job"], None
    worker(redis, old, made=None, state="failed", error="照片裡找不到臉")
    recent = ask(client).json()["job"]
    video = tmp_path / "jobs" / ("a" * 32) / "source.mp4"      # the other pipeline's
    video.parent.mkdir()
    video.write_bytes(b"v")
    for name in list(redis.store):
        if name.startswith(avatar_jobs.JOB_KEY_PREFIX):
            del redis.store[name]
    two_days_ago = time.time() - 2 * avatar_jobs.JOB_TTL_SECONDS
    for path in (video.parent, avatar_jobs.gnm_job_paths(old["job_id"], ".png").root):
        os.utime(path, (two_days_ago, two_days_ago))
    client.get("/api/v1/avatar/jobs").raise_for_status()
    # Without a record but new: it may be on its way in.
    assert sorted(kept(tmp_path)) == sorted([video, avatar_jobs.gnm_job_paths(recent["job_id"], ".png").source])


def test_a_photo_with_a_record_stays_however_old(ready):
    client, redis, _, tmp_path = ready
    job = ask(client).json()["job"]
    os.utime(avatar_jobs.gnm_job_paths(job["job_id"], ".png").root, (0, 0))
    client.get("/api/v1/avatar/jobs").raise_for_status()
    assert kept(tmp_path)


def test_a_job_that_never_reached_the_queue_can_be_run_again(ready):
    client, redis, pool, _ = ready
    job = ask(client).json()["job"]
    address = f"/api/v1/avatar/jobs/{job['job_id']}"
    key = avatar_jobs.JOB_KEY_PREFIX + job["job_id"]
    later = json.loads(redis.store[key]) | {"updated_at": time.time() - 120}
    redis.store[key] = json.dumps(later)
    assert client.get(address).json()["job"]["state"] == "queued", "it waits for its turn"
    redis.queued.clear()                             # the backend stopped between the record and the queue
    lost = client.get(address).json()["job"]
    assert lost["state"] == "failed" and "重跑" in lost["error"]
    assert client.post(f"{address}/retry").status_code == 200
    redis.queued.clear()
    assert client.get(address).json()["job"]["state"] == "queued", "just now it may still be on its way"


@pytest.mark.parametrize("again", [True, False], ids=["made anew", "deleted"])
def test_a_job_whose_character_is_gone_is_not_run_again(ready, monkeypatch, again):
    client, redis, pool, _ = ready
    job = ask(client).json()["job"]
    worker(redis, job, made=None, state="failed", error="x")
    store = avatar_routes.get_store()
    store.delete_character("hero")
    if again:
        monkeypatch.setattr("app.avatar.store._now", lambda: "2099-01-01T00:00:00Z")
        store.create_character(char_id="hero", label="別人", video_bytes=b"v", data_bytes=b"d")
    answer = client.post(f"/api/v1/avatar/jobs/{job['job_id']}/retry")
    assert answer.status_code == 409 and "人物" in answer.json()["detail"]
    assert len(pool.calls) == 1


def test_the_list_says_whether_there_is_anybody_to_do_it_and_keeps_what_was_sent(ready):
    client, redis, _, _ = ready
    job = ask(client).json()["job"]
    worker(redis, job, made=None, state="failed", error="照片裡找不到臉")
    listed = client.get("/api/v1/avatar/jobs").json()
    assert listed["gnm_available"] is True
    del redis.store[avatar_jobs.GNM_HEALTH_KEY]
    listed = client.get("/api/v1/avatar/jobs").json()
    assert listed["gnm_available"] is False
    assert [(one["job_id"], one["error"]) for one in listed["jobs"]] == [(job["job_id"], "照片裡找不到臉")]


def test_nobody_to_do_it_is_said_at_once(ready):
    client, redis, pool, tmp_path = ready
    del redis.store[avatar_jobs.GNM_HEALTH_KEY]
    answer = ask(client)
    assert answer.status_code == 503 and "沒有啟動" in answer.json()["detail"]
    assert not pool.calls and not kept(tmp_path)


def test_a_queue_that_fails_leaves_nothing(ready):
    client, redis, pool, tmp_path = ready
    pool.fail = True
    assert ask(client).status_code == 503
    assert not kept(tmp_path)
    assert not [key for key in redis.store if key.startswith(avatar_jobs.JOB_KEY_PREFIX)]


def test_what_cannot_be_a_photo_of_a_character(ready, monkeypatch):
    client, _, pool, _ = ready
    assert ask(client, "nobody").status_code == 404
    assert ask(client, data=b"\x1a\x45\xdf\xa3 a video").status_code == 415
    monkeypatch.setenv("AVATAR_SOURCE_IMAGE_MAX_UPLOAD_BYTES", "20")
    from app.config import get_tts_config

    get_tts_config.cache_clear()
    assert ask(client).status_code == 413
    assert not pool.calls


def test_the_character_may_be_gone_when_it_is_done(ready):
    client, redis, _, tmp_path = ready
    job = ask(client).json()["job"]
    avatar_routes.get_store().delete_character("hero")
    worker(redis, job)
    done = client.get(f"/api/v1/avatar/jobs/{job['job_id']}").json()["job"]
    assert done["state"] == "failed" and "不存在" in done["error"]
    assert not (tmp_path / "avatar/hero").exists()


def test_the_names_shared_with_the_worker():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[3] / "gnm-pipeline/pipeline/worker.py").read_text(encoding="utf-8")
    assert f'QUEUE_NAME = "{avatar_jobs.GNM_QUEUE_NAME}"' in source
    assert f'name="{avatar_jobs.GNM_JOB_FUNCTION}"' in source
    assert f'JOB_KEY_PREFIX = "{avatar_jobs.JOB_KEY_PREFIX}"' in source


