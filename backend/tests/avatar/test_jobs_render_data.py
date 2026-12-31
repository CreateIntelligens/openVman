"""A finished job keeps the v2 sidecar when the pipeline produced one."""

import json
from pathlib import Path

from tests.avatar.test_jobs import WEBM_BYTES, _submit, env  # noqa: F401 - pytest fixture
from tests.avatar.test_mouth_engine import sidecar


def _finish(client, redis, pool, *, with_sidecar):
    job_id = _submit(client).json()["job"]["job_id"]
    out = Path(pool.calls[0][1]["output_dir"])
    (out / "01.webm").write_bytes(WEBM_BYTES)
    (out / "combined_data.json.gz").write_bytes(b"\x1f\x8bdata")
    if with_sidecar:
        (out / "render_data.json.gz").write_bytes(sidecar())
    key = f"vman:avatar-pipeline:job:{job_id}"
    record = json.loads(redis.store[key])
    record.update({"state": "done", "stage": "done"})
    redis.store[key] = json.dumps(record)
    return client.get(f"/api/v1/avatar/jobs/{job_id}").json()["job"]


def test_job_with_sidecar_stores_it_and_stays_on_the_original_engine(env):  # noqa: F811
    client, redis, pool, tmp_path = env
    job = _finish(client, redis, pool, with_sidecar=True)
    assert job["state"] == "done"
    assert not {"has_render_data", "mouth_engine"} & set(job["character"])
    engines = client.get("/api/v1/avatar/mouth-engines").json()["engines"]
    assert engines["hero"] == {
        "has_render_data": True, "has_gnm_data": False, "mouth_engine": "original",
        "choices": ["original", "v2"],
    }
    assert (tmp_path / "avatar" / "hero" / "render_data.json.gz").is_file()


def test_job_without_sidecar_still_creates_the_character(env):  # noqa: F811
    client, redis, pool, tmp_path = env
    job = _finish(client, redis, pool, with_sidecar=False)
    assert job["state"] == "done"
    assert client.get("/api/v1/avatar/mouth-engines").json()["engines"]["hero"]["has_render_data"] is False
