"""Writes gnm_face.vman.gz: what is drawn and nothing else, in small numbers.

The layout is described in frontend/shared/avatar-engine/gnm/README.md; the page (data.mjs there) and the backend
(app/avatar/gnm_sidecar.py) both refuse a file that departs from it.
"""

from __future__ import annotations

import gzip
import io
import json

import numpy as np
from scipy.ndimage import gaussian_filter, map_coordinates

from .face import Face
from .photo import UnsuitablePhoto

SCHEMA = "openvman.gnm.v1"
UNSEEN = ("back", "neck")                 # behind the photo
GRID = (97, 78)                           # the flow is smooth: a large photo needs no finer one
STILL = 2e-6                              # metres; a vertex that moves less is not stored as moving
MOST_PACKED = 8 * 1024 * 1024            # what the backend takes as an upload, and unpacked
MOST_UNPACKED = 32 * 1024 * 1024
QUALITIES = (94, 88, 80, 70)              # of the JPEGs; the first that fits
SMOOTH = 1.2                              # the outline of the mesh is a staircase on the flow's grid


def smooth_flow(flow):
    rows, columns = min(flow.shape[1], GRID[0]), min(flow.shape[2], GRID[1])
    if (rows, columns) != flow.shape[1:3]:
        at = np.meshgrid(np.linspace(0, flow.shape[1] - 1, rows), np.linspace(0, flow.shape[2] - 1, columns), indexing="ij")
        flow = np.stack([np.stack([map_coordinates(one[..., axis], at, order=1) for axis in (0, 1)], -1) for one in flow])
    flow = gaussian_filter(flow, (0, SMOOTH, SMOOTH, 0), mode="nearest")
    flow[:, [0, -1]] = flow[:, :, [0, -1]] = 0       # the photo around this part does not move: no seam
    return flow


def whole_numbers(values):
    """int16 values and the scale that turns them back."""
    scale = float(np.abs(values).max() / 32767) or 1.0
    return np.round(values / scale).astype("<i2"), scale


def encoded(image, kind, quality):
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True) if kind == "image/png" else image.save(out, "JPEG", quality=quality)
    return out.getvalue()


def pack(face: Face, *, person, matte, ground, eyes, soften) -> bytes:
    """The file, with the photo as good as the limits of the backend allow."""
    for quality in QUALITIES:
        raw = _unpacked(face, person, matte, ground, eyes, soften, quality)
        data = gzip.compress(raw, mtime=0)
        if len(raw) <= MOST_UNPACKED and len(data) <= MOST_PACKED:
            return data
    raise UnsuitablePhoto("照片的細節太多，做出來的檔案超過上限，請換一張解析度低一點的照片")


def _unpacked(face, person, matte, ground, eyes, soften, quality) -> bytes:
    triangles = {name: part for name, part in face.triangles.items()
                 if name not in UNSEEN and not (name == "upper" and face.teeth)}
    used, renumbered = np.unique(np.concatenate([part.ravel() for part in triangles.values()]), return_inverse=True)
    groups, start = {}, 0
    for name, part in triangles.items():
        groups[name] = {"start": start, "count": int(part.size)}
        start += part.size
    moves = face.moves[:, used]
    moving = np.flatnonzero(np.abs(moves).max((0, 2)) > STILL)
    steps, move_scale = whole_numbers(moves[:, moving])
    flow = smooth_flow(face.flow)
    shifts, flow_scale = whole_numbers(flow)
    pictures = [("person", "image/jpeg", person), ("matte", "image/png", matte), ("teeth", "image/png", face.texture),
                ("ground", "image/jpeg", ground)]
    contents = [encoded(image, kind, quality) for _, kind, image in pictures]
    header = {
        "schema": SCHEMA, "channels": face.channels, "size": list(face.size), "vertices": len(used),
        "moving": len(moving), "indices": int(start), "groups": groups, "moveScale": move_scale,
        "flowScale": flow_scale, "head": [round(float(v), 5) for v in face.oval],
        "around": {"channels": flow.shape[0], "rows": flow.shape[1], "columns": flow.shape[2], "box": face.box},
        "intrinsics": face.intrinsics.tolist(), "skin": np.round(face.skin).tolist(), "teeth": face.teeth,
        "eyes": eyes, **({"soften": soften} if soften else {}),
        "pictures": [{"name": name, "type": kind, "bytes": len(data)}
                     for (name, kind, _), data in zip(pictures, contents)],
    }
    text = json.dumps(header, separators=(",", ":"), allow_nan=False).encode()
    text += b" " * (-len(text) % 4)
    arrays = (face.positions[used].astype("<f4"), face.uv[used].astype("<f4"), steps, shifts, moving.astype("<u2"),
              renumbered.astype("<u2"), np.round(face.shade[used] * 255).astype("u1"))
    return b"".join([np.uint32(len(text)).tobytes(), text, *(a.tobytes() for a in arrays), *contents])
