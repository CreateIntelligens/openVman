"""Whose upper teeth a character borrows.

A closed mouth does not show any. Google's GNM repository has four people who do not exist, made with Veo and under the
Apache licence; each smiles somewhere in their clip. Fitting that one frame takes as long as fitting the photo, so the
result is kept next to the models.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from . import choose, files, fit

KEPT = ("base", "W", "K", "uv")


@dataclass(frozen=True)
class Lender:
    clip: str
    frame: int                       # shows the upper teeth
    skin: tuple[int, int, int]       # of the cheeks, where the mouth is shut


LENDERS = {
    "set_01": Lender("clip1", 62, (150, 106, 77)),
    "set_02": Lender("clip2", 69, (94, 69, 52)),
    "set_03": Lender("clip3", 96, (124, 90, 68)),
    "set_04": Lender("clip4", 69, (142, 100, 70)),
}


def frame(path, number) -> Image.Image:
    import cv2

    clip = cv2.VideoCapture(str(path))
    try:
        for _ in range(number + 1):          # seeking lands on a neighbour in some builds of the decoder
            ok, picture = clip.read()
            if not ok:
                raise RuntimeError(f"{path} has no frame {number}")
    finally:
        clip.release()
    return Image.fromarray(picture[..., ::-1])


def smile(name):
    """(fitted head, photo) of a lender."""
    who = LENDERS[name]
    photo = frame(files.get(who.clip), who.frame)
    kept = files.folder() / "teeth" / f"{name}-{who.frame}-{files.FILES[who.clip].sha256[:12]}.npz"
    if kept.is_file():
        with np.load(kept) as data:
            return {key: data[key] for key in KEPT}, photo
    fitted = {key: value for key, value in fit.fit(photo).items() if key in KEPT}
    kept.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=kept.parent, suffix=".npz", delete=False) as part:
        np.savez(part, **fitted)
    Path(part.name).chmod(0o644)
    Path(part.name).replace(kept)
    return fitted, photo


def for_skin(skin):
    return choose.lender(skin, {name: who.skin for name, who in LENDERS.items()})


def tint(texture: Image.Image, skin, name) -> Image.Image:
    """Lean the lender's tint towards the borrower's: the two photos were lit differently."""
    light = np.array([0.3, 0.59, 0.11])
    own = np.maximum(np.asarray(skin, float), 8)     # black cheeks have no tint to lean towards
    theirs = np.asarray(LENDERS[name].skin, float)
    shift = ((own / (own @ light)) / (theirs / (theirs @ light))) ** 0.15
    pixels = np.asarray(texture, dtype=float).copy()
    pixels[..., :3] = (pixels[..., :3] * shift).clip(0, 255)
    return Image.fromarray(pixels.round().astype(np.uint8), "RGBA")
