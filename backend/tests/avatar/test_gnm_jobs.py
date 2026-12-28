"""Adding gnm data to a character from one photo, by way of the queue."""

import io
import json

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
    client.post(
        "/api/v1/avatar", data={"char_id": "hero", "label": "主角"},
        files={"video": ("01.webm", io.BytesIO(b"\x1a\x45\xdf\xa3v"), "video/webm"),
               "data": ("combined_data.json.gz", io.BytesIO(b"\x1f\x8bd"), "application/gzip")},
    ).raise_for_status()
    return client, redis, pool, tmp_path


def ask(client, char_id="hero", data=None, name="me.png"):
    return client.post(f"/api/v1/avatar/{char_id}/gnm-jobs", files={"photo": (name, io.BytesIO(data or photo()), "image/png")})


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
    assert not (tmp_path / "jobs" / job["job_id"]).exists(), "the photo is not kept"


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


def test_nobody_to_do_it_is_said_at_once(ready):
    client, redis, pool, tmp_path = ready
    del redis.store[avatar_jobs.GNM_HEALTH_KEY]
    answer = ask(client)
    assert answer.status_code == 503 and "沒有啟動" in answer.json()["detail"]
    assert not pool.calls and not list((tmp_path / "jobs").iterdir())


def test_a_queue_that_fails_leaves_nothing(ready):
    client, redis, pool, tmp_path = ready
    pool.fail = True
    assert ask(client).status_code == 503
    assert not list((tmp_path / "jobs").iterdir())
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


