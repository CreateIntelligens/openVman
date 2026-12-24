"""A character made from one photo: its file, and switching to it."""

import base64
import gzip
import io
import json
import struct
from pathlib import Path

import pytest
from PIL import Image

from app.avatar.gnm_sidecar import GNM_FILENAME, GnmDataError, normalize_gnm_data
from app.avatar.store import RenderDataMissing
from app.routes import avatar as avatar_routes

from tests.avatar.test_mouth_engine import _make, client, sidecar, store  # noqa: F401

# 前端引擎跑同一份案例（tests/gnm-files.test.mjs），兩邊收與拒的檔案必須一致。
CASES = json.loads(
    (Path(__file__).resolve().parents[3] / "frontend/shared/avatar-engine/tests/fixtures/gnm-files.json")
    .read_text(encoding="utf-8")
)
GOOD = base64.b64decode(next(case["gzip"] for case in CASES if case["accepted"]))


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_the_backend_takes_exactly_what_the_page_can_show(case):
    data = base64.b64decode(case["gzip"])
    if case["accepted"]:
        assert gzip.decompress(normalize_gnm_data(data)) == gzip.decompress(data)
    else:
        with pytest.raises(GnmDataError):
            normalize_gnm_data(data)


def _with_picture(data: bytes) -> bytes:
    """GOOD with its first picture replaced."""
    raw = gzip.decompress(GOOD)
    size = struct.unpack("<I", raw[:4])[0]
    info = json.loads(raw[4:4 + size])
    lengths = [picture["bytes"] for picture in info["pictures"]]
    body, rest = raw[4 + size:len(raw) - sum(lengths)], raw[len(raw) - sum(lengths) + lengths[0]:]
    info["pictures"][0]["bytes"] = len(data)
    header = json.dumps(info).encode()
    header += b" " * (-len(header) % 4)
    return gzip.compress(struct.pack("<I", len(header)) + header + body + data + rest)


def test_a_number_python_will_not_read_is_refused_not_an_error():
    raw = gzip.decompress(GOOD)
    size = struct.unpack("<I", raw[:4])[0]
    header = raw[4:4 + size].replace(b'"moveScale":0.5', b'"moveScale":' + b"9" * 5000)
    header += b" " * (-len(header) % 4)
    with pytest.raises(GnmDataError):
        normalize_gnm_data(gzip.compress(struct.pack("<I", len(header)) + header + raw[4 + size:]))


def _image(kind: str, size: tuple[int, int]) -> bytes:
    out = io.BytesIO()
    Image.new("L", size).save(out, kind)
    return out.getvalue()


def test_pictures_are_what_they_say_and_of_a_size_a_page_can_open():
    normalize_gnm_data(_with_picture(_image("JPEG", (40, 50))))
    for bad in (b"<svg/>", _image("PNG", (4, 4)), _image("JPEG", (8200, 1)), b"\xff\xd8\xff\xe0broken"):
        with pytest.raises(GnmDataError):
            normalize_gnm_data(_with_picture(bad))


@pytest.mark.parametrize("data", [b"", b"plain", GOOD[:-9], gzip.decompress(GOOD)])
def test_a_file_that_is_not_gzip_is_refused(data):
    with pytest.raises(GnmDataError):
        normalize_gnm_data(data)


def test_saving_the_file_does_not_change_the_engine(store, tmp_path):  # noqa: F811
    _make(store, render_data=sidecar())
    store.set_mouth_engine("008", "v2")
    info = store.save_gnm_data("008", GOOD)
    assert info == {"has_render_data": True, "has_gnm_data": True, "mouth_engine": "v2"}
    assert (tmp_path / "008" / "01.webm").read_bytes() == b"video"
    with pytest.raises(GnmDataError):
        store.save_gnm_data("008", b"broken")
    assert store.mouth_info("008")["has_gnm_data"] is True, "a refused file leaves the good one"


def test_switching_to_gnm_and_back(store, tmp_path):  # noqa: F811
    _make(store)
    with pytest.raises(RenderDataMissing):
        store.set_mouth_engine("008", "gnm")
    store.save_gnm_data("008", GOOD)
    assert store.set_mouth_engine("008", "gnm")["mouth_engine"] == "gnm"
    assert store.list_mouth_info()["008"]["mouth_engine"] == "gnm"
    with pytest.raises(RenderDataMissing):
        store.set_mouth_engine("008", "v2")
    assert store.set_mouth_engine("008", "original")["mouth_engine"] == "original"
    store.set_mouth_engine("008", "gnm")
    (tmp_path / "008" / GNM_FILENAME).unlink()
    assert store.mouth_info("008")["mouth_engine"] == "original"


def test_a_file_written_straight_into_the_folder_is_checked_when_switching(store, tmp_path):  # noqa: F811
    _make(store)
    (tmp_path / "008" / GNM_FILENAME).write_bytes(b"\x1f\x8bnot-gzip")
    with pytest.raises(RenderDataMissing):
        store.set_mouth_engine("008", "gnm")


@pytest.mark.parametrize("name", ["01.webm", "combined_data.json.gz"])
def test_gnm_needs_an_original_to_fall_back_to(store, tmp_path, name):  # noqa: F811
    _make(store)
    store.save_gnm_data("008", GOOD)
    (tmp_path / "008" / name).unlink()
    with pytest.raises(RenderDataMissing):
        store.set_mouth_engine("008", "gnm")


def _put(client, data, char_id="008"):  # noqa: F811
    return client.put(
        f"/api/v1/avatar/{char_id}/gnm-data", files={"data": (GNM_FILENAME, io.BytesIO(data), "application/gzip")},
    )


def test_route_takes_the_file_then_the_switch(client):  # noqa: F811
    before = client.get("/api/v1/avatar").json()["characters"][0]
    answer = _put(client, GOOD)
    assert (answer.status_code, answer.json()) == (
        200, {"status": "ok", "char_id": "008", "has_render_data": False, "has_gnm_data": True, "mouth_engine": "original"},
    )
    assert client.put("/api/v1/avatar/008/mouth-engine", json={"engine": "gnm"}).json()["mouth_engine"] == "gnm"
    after = client.get("/api/v1/avatar").json()["characters"][0]
    assert {**after, "updated_at": ""} == {**before, "updated_at": ""}, "the list of characters does not tell"


def test_route_refuses_bad_large_and_lost_files(client, monkeypatch):  # noqa: F811
    assert _put(client, b"broken").status_code == 415
    assert _put(client, GOOD, "nobody").status_code == 404
    monkeypatch.setattr(avatar_routes, "GNM_MAX_UPLOAD_BYTES", len(GOOD) - 1)
    assert _put(client, GOOD).status_code == 413


def test_only_administrators_may_upload(client):  # noqa: F811
    from fastapi import HTTPException

    from app.auth.dependencies import require_admin

    def refuse():
        raise HTTPException(status_code=403)

    client.app.dependency_overrides[require_admin] = refuse
    assert _put(client, GOOD).status_code == 403
