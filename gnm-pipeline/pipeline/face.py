"""A fitted head and its photo -> the mesh that is drawn over the photo.

The mesh stays in the photo's camera space, and every skin and eye vertex takes the photo pixel it projects to as its
texture coordinate: at rest the drawing equals the photo, and it departs from it only where speech moves the skin; the
photo around the face gives way with it (around.py). What a closed mouth hides gets plain materials instead, except
the upper teeth, which are lent by someone smiling (mouth.py, teeth.py).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .around import photo_flow
from .channels import load_channels
from .mouth import camera_space, hidden_vertices, lip_shade, teeth_sheet

EXTRA = ("eyeBlinkLeft", "eyeBlinkRight", "browInnerUp", "browOuterUp", "eyeSquint")
# First match wins; a face belongs to a part when all three vertices do.
INSIDE = (("upper", "upper_teeth_and_gums"), ("teeth", "teeth"), ("gums", "gums"), ("tongue", "tongue"), ("mouth", "mouth_sock"))


def parts(head, base):
    """{part: triangles}; the face seen from the camera is "photo", ears and neck "neck", the rest of the skin "back"."""
    triangles = np.asarray(head.triangles)
    left = np.ones(len(triangles), dtype=bool)
    out = {}
    for name, group in INSIDE:
        mask = head.group(group)
        if mask is None:
            raise ValueError(f"The head has no {group} vertex group")
        mine = left & mask[triangles].all(1)
        out[name], left = triangles[mine], left & ~mine
    a, b, c = (base[triangles[:, i]] for i in range(3))
    normal = np.cross(b - a, c - a)
    normal /= np.linalg.norm(normal, axis=1, keepdims=True) + 1e-12
    view = (a + b + c) / 3
    view /= np.linalg.norm(view, axis=1, keepdims=True)
    facing = -(normal * view).sum(1)
    # Lip and eyelid folds face away at rest and turn to the camera in speech: they keep the photo.
    front = head.group("hockey_mask")[triangles].any(1) | (facing > 0.12)
    # The neck runs on behind the jaw, where its photo colour is the jaw's: seen past a jaw that has
    # moved, that is a second chin line. Over the photo it is left out, the photo has a neck.
    around = ~head.group("hockey_mask")[triangles].any(1) & head.group("skin_exterior")[triangles].all(1)
    out["photo"], out["back"] = triangles[left & front & ~around], triangles[left & ~front]
    out["neck"] = triangles[left & front & around]
    return out


def mouth_shade(head, base):
    """How lit each vertex is as part of the inside of the mouth, 0.3..1.

    The lips let light in from the front only, so it falls off towards the corners and
    with depth. Without this the teeth glow, most of all at the corners of the mouth.
    """
    lips = base[head.group("upper_lip") | head.group("lower_lip")]
    centre = (lips.min(0) + lips.max(0)) / 2
    half = np.ptp(lips[:, 0]) / 2
    across = np.abs(base[:, 0] - centre[0]) / half
    depth = np.clip((base[:, 2] - lips[:, 2].min()) / half, 0, None)
    # Never black: light scattered by the lips and cheeks leaves the corners a dark red-brown.
    return np.maximum(0.3, np.clip(1 - (across / 0.85) ** 2, 0, 1) * np.exp(-0.9 * depth))


def head_oval(head, uv, size):
    """The face and scalp in the photo, chin to crown: centre and radii as fractions of its width and height.

    web code sways the whole head by it, hair included, so it is only a rough outline.
    """
    chin = uv[head.group("chin_region")][:, 1].max()
    skull = uv[head.group("skin_exterior")]
    skull = skull[skull[:, 1] <= chin]
    low, high = skull.min(0), skull.max(0)
    return np.concatenate([(low + high) / 2 / size, (high - low) / 2 / size]).round(4).tolist()


FLIP = np.array([1.0, -1.0, -1.0])            # OpenCV camera space to WebGL's
LIGHT = np.array([0.3, 0.59, 0.11])


@dataclass
class Face:
    """Lengths in metres in WebGL camera space; uv and flow as fractions of the picture, y up."""

    channels: list
    positions: np.ndarray          # (V, 3)
    uv: np.ndarray                 # (V, 2)
    moves: np.ndarray              # (channels, V, 3)
    shade: np.ndarray              # (V,) how lit, 0..1
    triangles: dict                # part -> (T, 3)
    flow: np.ndarray               # (mouth channels, rows, columns, 2)
    box: list                      # the part of the picture the flow covers: x, y, width, height
    intrinsics: np.ndarray
    size: tuple
    oval: list                     # chin to crown: centre and radii, y down
    skin: np.ndarray
    teeth: dict | None = None
    texture: object = None


def cheek_colour(head, image, uv):
    cheeks = head.group("left_cheek_region") | head.group("right_cheek_region")
    pixels = np.asarray(image.convert("RGB"))
    column, row = np.clip(uv[cheeks].astype(int), 0, [image.width - 1, image.height - 1]).T
    return np.median(pixels[row, column], axis=0)


def build(head, fitted, image, lend=None) -> Face:
    """lend(skin) gives (fitted head, photo) of someone smiling, chosen by this person's skin."""
    size = image.size
    base = camera_space(fitted)
    names = [str(name) for name in fitted["names"]]
    wanted = [c["name"] for c in load_channels() if c.get("fit")] + list(EXTRA)
    moves = fitted["deltas"][[names.index(name) for name in wanted]] @ fitted["W"][:3, :3].T
    uv = fitted["uv"] / size
    uv[:, 1] = 1 - uv[:, 1]
    pieces = parts(head, base)
    skin_faces = np.concatenate([pieces["photo"], pieces["neck"], pieces["back"]])
    inside_faces = np.concatenate([pieces[name] for name, _ in INSIDE])
    lips = head.group("upper_lip_region") | head.group("lower_lip_region") | head.group("mouth_sock")
    hidden = hidden_vertices(fitted["uv"], base[:, 2], skin_faces, size)
    shade = mouth_shade(head, base)
    skin_vertices = np.unique(skin_faces)
    shade[skin_vertices] = lip_shade(skin_faces, lips, hidden)[skin_vertices]
    spoken = [i for i, name in enumerate(wanted) if name not in EXTRA]
    face_only = pieces["photo"][head.group("hockey_mask")[pieces["photo"]].any(1)]
    flow = photo_flow(base, moves[spoken], fitted["K"], face_only, hidden, size) / [size[0], -size[1]]
    skin = cheek_colour(head, image, fitted["uv"])
    face = Face(wanted, base * FLIP, uv, moves * FLIP, shade, pieces, flow, [0.0, 0.0, 1.0, 1.0],
                np.array(fitted["K"], dtype=float), size, head_oval(head, fitted["uv"], np.array(size)), skin)
    if lend:
        smile, photo = lend(skin)
        theirs = cheek_colour(head, photo, smile["uv"])
        gain = np.clip(skin @ LIGHT / (theirs @ LIGHT), 0.7, 1.15)
        grid, face.texture = teeth_sheet(head, base, smile, photo, skin_faces, inside_faces, gain=gain)
        face.teeth = {"rows": grid.shape[0], "columns": grid.shape[1],
                      "points": (grid * FLIP).round(5).ravel().tolist()}
    return face


def place(face: Face, crop, size) -> Face:
    """The same face in the whole picture, of which it was fitted in the part `crop` (x, y, width, height)."""
    (x, y, width, height), (across, down) = crop, size
    scale = np.array([width / across, height / down])
    corner = np.array([x / across, 1 - (y + height) / down])
    face.uv = face.uv * scale + corner
    face.flow = face.flow * scale
    face.box = [*corner.tolist(), *scale.tolist()]
    face.intrinsics[0, 2] += x
    face.intrinsics[1, 2] += y
    middle, radii = np.array(face.oval[:2]), np.array(face.oval[2:])
    face.oval = [*(middle * scale + [x / across, y / down]).tolist(), *(radii * scale).tolist()]
    face.size = (across, down)
    return face


EYES = (([33, 246, 161, 160, 159, 158, 157, 173, 133], [33, 7, 163, 144, 145, 153, 154, 155, 133]),
        ([362, 398, 384, 385, 386, 387, 388, 466, 263], [362, 382, 381, 380, 374, 373, 390, 249, 263]))


def eyelids(landmarks, size):
    """Both edges of both lids as curves over the width of the eye (-1..1), for the blink."""
    width, height = size
    weights = np.r_[30, np.ones(7), 30]          # the corners hold, the lashes in between may be noisy
    out = []
    for upper, lower in EYES:
        a, b = landmarks[upper], landmarks[lower]
        left, right = a[0, 0], a[-1, 0]

        def curve(points):
            along = (points[:, 0] - left) / (right - left) * 2 - 1
            return np.polyfit(along, 1 - points[:, 1] / height, 4, w=weights)[::-1].round(6).tolist()

        out.append({"x": [left / width, right / width], "upper": curve(a), "lower": curve(b),
                    "lash": round((right - left) * 0.085 / height, 6),
                    "lid": round((right - left) * 0.20 / height, 6)})
    return out
