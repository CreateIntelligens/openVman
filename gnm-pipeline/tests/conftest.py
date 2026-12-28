"""A stand-in for the head: a dome of skin over a box of a mouth, with the vertex groups the pipeline asks for."""

import numpy as np
import pytest

from pipeline.channels import OPENXR_ORDER, load_channels
from pipeline.head import HeadModel


def sheet(rows, columns, place):
    r, c = np.meshgrid(np.linspace(-1, 1, rows), np.linspace(-1, 1, columns), indexing="ij")
    at = np.arange(rows * columns).reshape(rows, columns)
    a, b, d, e = (at[y:y + rows - 1, x:x + columns - 1].ravel() for y, x in ((0, 0), (0, 1), (1, 0), (1, 1)))
    return place(c.ravel(), -r.ravel()), np.concatenate([np.stack([a, d, b], 1), np.stack([b, d, e], 1)])


@pytest.fixture(scope="session")
def head():
    parts = {
        "skin": sheet(41, 33, lambda x, y: np.stack([0.075 * x, 0.11 * y, 0.05 * (1 - 0.6 * x**2 - 0.3 * y**2)], 1)),
        "upper": sheet(5, 25, lambda x, y: np.stack([0.022 * x, -0.045 + 0.004 * y, 0.030 - 0.012 * x**2], 1)),
        "lower": sheet(5, 25, lambda x, y: np.stack([0.020 * x, -0.055 + 0.004 * y, 0.028 - 0.012 * x**2], 1)),
        "gums": sheet(3, 9, lambda x, y: np.stack([0.020 * x, -0.062 + 0.003 * y, 0.022 - 0.01 * x**2], 1)),
        "tongue": sheet(5, 5, lambda x, y: np.stack([0.012 * x, -0.055 + 0.003 * y, 0.015 + 0 * x], 1)),
        "sock": sheet(5, 9, lambda x, y: np.stack([0.025 * x, -0.05 + 0.015 * y, 0.0 * x], 1)),
    }
    points, triangles, where, start = [], [], {}, 0
    for name, (vertices, faces) in parts.items():
        points.append(vertices)
        triangles.append(faces + start)
        where[name] = np.arange(start, start + len(vertices))
        start += len(vertices)
    points = np.concatenate(points)
    x, y, _ = points.T
    skin = np.isin(np.arange(start), where["skin"])
    lips = skin & (np.abs(x) < 0.027)
    groups = {
        "upper_teeth_and_gums": np.isin(np.arange(start), where["upper"]), "teeth": np.isin(np.arange(start), np.r_[where["upper"], where["lower"]]),
        "gums": np.isin(np.arange(start), where["gums"]), "tongue": np.isin(np.arange(start), where["tongue"]),
        "mouth_sock": np.isin(np.arange(start), where["sock"]), "skin_exterior": skin,
        "hockey_mask": skin & (np.abs(x) < 0.06) & (np.abs(y) < 0.09), "chin_region": skin & (y < -0.085) & (np.abs(x) < 0.02),
        "upper_lip": lips & (np.abs(y + 0.040) < 0.006), "lower_lip": lips & (np.abs(y + 0.060) < 0.006),
        "upper_lip_region": lips & (np.abs(y + 0.040) < 0.006), "lower_lip_region": lips & (np.abs(y + 0.060) < 0.006),
        "left_cheek_region": skin & (np.abs(x - 0.04) < 0.01) & (np.abs(y + 0.01) < 0.02),
        "right_cheek_region": skin & (np.abs(x + 0.04) < 0.01) & (np.abs(y + 0.01) < 0.02),
    }
    basis = np.zeros((len(OPENXR_ORDER), start, 3), np.float32)
    low = np.clip((-0.045 - y) / 0.04, 0, 1)
    basis[:, :, 1] = -0.004 * low * (skin | np.isin(np.arange(start), where["lower"]))
    basis[OPENXR_ORDER.index("jaw_drop"), :, 1] *= 5
    return HeadModel(points, basis, list(OPENXR_ORDER), np.concatenate(triangles), np.array(list(groups.values()), np.float32),
                     list(groups))


@pytest.fixture(scope="session")
def fitted(head):
    """That head in front of a camera, as fit.fit() returns it."""
    from pipeline.channels import channel_deltas

    size, focal = (320, 400), 700.0
    world_to_camera = np.diag([1.0, -1, -1, 1])
    world_to_camera[2, 3] = 0.55
    seen = head.template @ world_to_camera[:3, :3].T + world_to_camera[:3, 3]
    intrinsics = np.array([[focal, 0, size[0] / 2], [0, focal, size[1] / 2], [0, 0, 1]])
    uv = (seen @ intrinsics.T)[:, :2] / seen[:, 2:]
    channels = load_channels()
    return {"base": head.template, "deltas": channel_deltas(head, channels).astype(np.float32), "W": world_to_camera,
            "K": intrinsics, "uv": uv, "names": np.array([c["name"] for c in channels])}
