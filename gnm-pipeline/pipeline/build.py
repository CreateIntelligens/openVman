"""The whole way from a photo to a character's file."""

from __future__ import annotations

import time

from . import choose, files, teeth
from .cut_out import cut_out
from .face import build as build_face
from .face import eyelids, place
from .fit import fit
from .head import load_head
from .pack import pack
from .photo import UnsuitablePhoto, read

FILENAME = "gnm_face.vman.gz"


def make(source, say=lambda step, seconds: None, *, fitted=None) -> bytes:
    """fitted: a result of fit() for this photo, to leave out the long step."""
    started = time.monotonic()

    def done(step):
        nonlocal started
        now = time.monotonic()
        say(step, now - started)
        started = now

    portrait = read(source)
    done("photo")
    # Before the long step: a photo that cannot be cut out is known after a minute or two.
    person, matte, ground = cut_out(portrait.image)
    done("cut out")
    fitted = fitted or fit(portrait.face)
    head = load_head(files.get("head"))
    turned = choose.turn(head.template, fitted["base"], fitted["W"])
    if turned > choose.TOO_FAR:
        raise UnsuitablePhoto(f"臉轉了約 {turned:.0f} 度，請換一張正面看鏡頭的照片")
    done("face")
    lender = None

    def lend(skin):
        nonlocal lender
        lender = teeth.for_skin(skin)
        return teeth.smile(lender)

    face = build_face(head, fitted, portrait.face, lend)
    face.texture = teeth.tint(face.texture, face.skin, lender)
    done("teeth")
    data = pack(place(face, portrait.crop, portrait.image.size), person=person, matte=matte, ground=ground,
                eyes=eyelids(portrait.landmarks, portrait.image.size), soften=choose.soften(turned))
    done("pack")
    return data
