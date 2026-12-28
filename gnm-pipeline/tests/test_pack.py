"""What comes out is what the page and the backend read."""

import gzip
import json
import re
import sys
import types
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from pipeline.face import build, eyelids, place
from pipeline import pack as packing
from pipeline.pack import SCHEMA, pack
from pipeline.photo import UnsuitablePhoto

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def backend_check():
    """The backend's own validator, so that the two cannot drift apart."""
    if not (REPO / "backend/app/avatar/gnm_sidecar.py").is_file():
        pytest.skip("needs the whole repository")
    with pytest.MonkeyPatch.context() as patch:
        if "fastapi" not in sys.modules:         # only named there, for uploads
            patch.setitem(sys.modules, "fastapi", types.SimpleNamespace(HTTPException=Exception, UploadFile=object))
        patch.syspath_prepend(str(REPO / "backend"))
        from app.avatar.gnm_sidecar import normalize_gnm_data
    return normalize_gnm_data


@pytest.fixture(scope="module")
def made(head, fitted):
    photo = Image.new("RGB", (320, 400), (190, 160, 140))
    chosen = []

    def lend(skin):
        chosen.append(np.round(skin).tolist())
        return fitted, photo

    face = build(head, {key: np.array(value) for key, value in fitted.items()}, photo, lend)
    assert chosen == [[190, 160, 140]]
    marks = np.random.default_rng(0).uniform(100, 200, (478, 2))
    for at in ((33, 133), (362, 263)):
        marks[list(at), 0] = 120, 160
    face = place(face, (40, 60, 320, 400), (480, 640))
    whole = Image.new("RGB", (480, 640), (120, 130, 140))
    return face, pack(face, person=whole, matte=whole.convert("L"), ground=whole, eyes=eyelids(marks, (480, 640)),
                      soften={"mouthPucker": 0.5})


def unpack(data):
    raw = gzip.decompress(data)
    size = int.from_bytes(raw[:4], "little")
    return json.loads(raw[4:4 + size]), raw[4 + size:]


def test_the_backend_takes_it(made, backend_check):
    assert gzip.decompress(backend_check(made[1])) == gzip.decompress(made[1])


def test_the_numbers_come_back(made):
    face, data = made
    info, body = unpack(data)
    assert info["schema"] == SCHEMA and info["size"] == [480, 640]
    assert not {"back", "neck", "upper"} & set(info["groups"]), "what is not drawn is not sent"
    count, moving, channels = info["vertices"], info["moving"], len(info["channels"])
    positions = np.frombuffer(body, "<f4", count * 3).reshape(-1, 3)
    uv = np.frombuffer(body, "<f4", count * 2, count * 12).reshape(-1, 2)
    steps = np.frombuffer(body, "<i2", channels * moving * 3, count * 20).reshape(channels, moving, 3)
    # Where a vertex is and where the photo shows it agree through the camera of the whole picture.
    k = np.array(info["intrinsics"])
    seen = positions * [1, -1, -1]
    pixels = (seen @ k.T)[:, :2] / seen[:, 2:]
    assert np.abs(pixels / [480, 640] - (uv * [1, -1] + [0, 1])).max() < 1e-4
    jaw = info["channels"].index("jawOpen")
    assert np.abs(steps[jaw]).max() * info["moveScale"] == pytest.approx(np.abs(face.moves[jaw]).max(), rel=1e-3)


def test_the_crop_is_put_back_where_it_was(made):
    assert made[0].box == pytest.approx([40 / 480, 1 - 460 / 640, 320 / 480, 400 / 640])


def test_a_photo_at_rest_is_not_moved(made):
    assert np.abs(made[0].uv).max() <= 1
    assert made[0].flow.shape[0] == len(made[0].channels) - 5


def test_the_edge_of_the_moving_part_stays_put_after_smoothing():
    flow = np.zeros((1, 200, 160, 2))
    flow[0, 120:199, 1:159] = 20.0                   # a chin close to the lower edge
    for grid in (flow, flow[:, 110:, :70]):          # one is made coarser, the other is small enough
        grid = grid.copy()
        grid[:, [0, -1]] = grid[:, :, [0, -1]] = 0
        smooth = packing.smooth_flow(grid)
        assert not smooth[:, [0, -1]].any() and not smooth[:, :, [0, -1]].any()
        assert np.abs(smooth).max() > 15


def test_the_stand_in_for_fastapi_is_gone_again(backend_check):
    assert getattr(sys.modules.get("fastapi"), "HTTPException", None) is not Exception


def noisy(size):
    return Image.fromarray(np.random.default_rng(0).integers(0, 256, (*size[::-1], 3), np.uint8))


def test_a_file_too_large_is_packed_again_with_less_detail(made, monkeypatch):
    face, whole = made[0], noisy((480, 640))
    parts = {"person": whole, "matte": Image.new("L", whole.size), "ground": whole, "eyes": unpack(made[1])[0]["eyes"], "soften": {}}
    best = pack(face, **parts)
    monkeypatch.setattr(packing, "MOST_PACKED", len(best) - 1)
    smaller = pack(face, **parts)
    assert len(smaller) < len(best) and unpack(smaller)[0]["size"] == [480, 640]
    monkeypatch.setattr(packing, "MOST_UNPACKED", 1000)
    with pytest.raises(UnsuitablePhoto, match="超過上限"):
        pack(face, **parts)


def test_the_limits_are_the_backend_s():
    def limit(path, name):
        found = re.search(rf"^{name} = ([\d *]+)$", (REPO / path).read_text(encoding="utf-8"), re.M)
        return int(np.prod([int(n) for n in found[1].split("*")]))

    if not (REPO / "backend").is_dir():
        pytest.skip("needs the whole repository")
    assert packing.MOST_PACKED == limit("backend/app/routes/avatar.py", "GNM_MAX_UPLOAD_BYTES")
    assert packing.MOST_UNPACKED == limit("backend/app/avatar/gnm_sidecar.py", "GNM_DATA_LIMIT")
