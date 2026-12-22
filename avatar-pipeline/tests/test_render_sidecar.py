"""The experimental sidecar is an extra step that never breaks the original bundle."""

import gzip
import json

from pipeline import bundle


def test_sidecar_failure_is_swallowed_and_leaves_no_file(tmp_path, monkeypatch):
    def broken(video, progress=None):
        raise ValueError("no face")

    monkeypatch.setattr(bundle, "generate_video_lips", broken)
    (tmp_path / "render_data.json.gz").write_bytes(b"stale")
    assert bundle.write_render_sidecar(tmp_path / "01.webm", tmp_path) is None
    assert not (tmp_path / "render_data.json.gz").exists()


def test_sidecar_is_written_from_the_finished_video(tmp_path, monkeypatch):
    seen = {}

    def track(video, progress=None):
        seen["video"] = video
        return {"schema": "openvman.render.v2", "frames": []}

    monkeypatch.setattr(bundle, "generate_video_lips", track)
    stages = []
    path = bundle.write_render_sidecar(
        tmp_path / "01.webm", tmp_path, lambda *event: stages.append(event[0]),
    )
    assert seen["video"] == tmp_path / "01.webm"
    assert path == tmp_path / bundle.RENDER_DATA_FILENAME
    assert json.loads(gzip.decompress(path.read_bytes()))["schema"] == "openvman.render.v2"
    assert stages[0] == "render_data"


def test_the_default_bundle_does_not_track_a_sidecar():
    import inspect

    assert inspect.signature(bundle.build_bundle).parameters["render_data"].default is False
