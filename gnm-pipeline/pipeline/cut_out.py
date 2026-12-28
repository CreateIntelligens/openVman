"""Cuts the person out of a portrait, so that they can move in front of a background that does not.

MediaPipe only says roughly where the person is; the strands of hair come from closed-form matting inside a band around
that outline, and the colours are freed from the background, so that no rim of it travels along with the hair.
"""

from __future__ import annotations

import numpy as np
from PIL import Image
from scipy import ndimage

from . import files
from .photo import UnsuitablePhoto

FRINGE = 2      # pixels next to the person that are no background yet, at least; see rim()
CALM_WIDTH = 540      # pixels the background is reduced to for the median


def outline(photo):
    """How sure MediaPipe is, per pixel, that it is not background."""
    import mediapipe as mp

    options = mp.tasks.vision.ImageSegmenterOptions(
        base_options=mp.tasks.BaseOptions(model_asset_path=str(files.get("person"))), output_confidence_masks=True)
    with mp.tasks.vision.ImageSegmenter.create_from_options(options) as segmenter:
        masks = segmenter.segment(
            mp.Image(image_format=mp.ImageFormat.SRGB, data=np.asarray(photo))).confidence_masks
    return 1 - np.squeeze(masks[0].numpy_view())          # class 0 is the background


def fill(image, known):
    """Smooth colours from the known pixels into the rest, coarse to fine (the backgrounds are out of focus)."""
    if min(known.shape) <= 2:
        weight = known.sum()
        return np.where(known[..., None] > 0, image, (image * known[..., None]).sum((0, 1)) / max(weight, 1e-6))
    height, width = known.shape
    pad = lambda a: np.pad(a, ((0, height % 2), (0, width % 2)) + ((0, 0),) * (a.ndim - 2), mode="edge")
    quarter = lambda a: (a[::2, ::2] + a[1::2, ::2] + a[::2, 1::2] + a[1::2, 1::2]) / 4
    weight, colour = quarter(pad(known)), quarter(pad(image * known[..., None]))
    coarse = fill(colour / np.maximum(weight, 1e-6)[..., None], np.minimum(1, weight * 4))
    zoom = np.stack([ndimage.zoom(coarse[..., c], 2, order=1, grid_mode=True, mode="nearest") for c in range(3)], -1)[:height, :width]
    return image * known[..., None] + zoom * (1 - known[..., None])


def rim(photo, alpha, reach=8, flat=2.0):
    """Width in photo pixels of a line drawn around the person, as pictures pasted together often have; 0 without one.

    Such a line is off the background's brightness right next to the person and on it a few pixels further. Hair and
    shadows fade over a longer way: those are part of the photo and stay.
    """
    scale = max(1.0, photo.width / 900)
    size = (round(photo.width / scale), round(photo.height / scale))
    image = np.asarray(photo.resize(size, Image.BICUBIC), dtype=np.float64) @ [0.3, 0.59, 0.11]
    matte = Image.fromarray((np.clip(alpha, 0, 1) * 255).astype(np.uint8)).resize(size, Image.BICUBIC)
    away = ndimage.distance_transform_edt(np.asarray(matte) < 5)
    far = 3 * reach
    beyond = ((away > far) & (away <= 2 * far)).astype(np.float64)
    weight = ndimage.gaussian_filter(beyond, far)
    off = image - ndimage.gaussian_filter(image * beyond, far) / np.maximum(weight, 1e-6)
    rings = [off[(away > k) & (away <= k + 1) & (weight > 0.02)] for k in range(2 * reach)]
    if min(map(len, rings)) < 50:
        return 0
    stray = [k + 1 for k, ring in enumerate(rings) if abs(np.median(ring)) >= flat]
    return round(max(stray) * scale) if stray and max(stray) <= reach else 0


def without_hairs(ground):
    """The background without what is thin and dark on it.

    It is out of focus, so a median wider than a hair takes them out and leaves the room as it is. Such a median takes
    minutes on a large photo; the result is smooth, so a small copy does as well.
    """
    height, width = ground.shape[:2]
    times = -(-width // CALM_WIDTH)
    padded = np.pad(ground, ((0, -height % times), (0, -width % times), (0, 0)), mode="edge")
    small = padded.reshape(padded.shape[0] // times, times, padded.shape[1] // times, times, 3).mean((1, 3))
    size = int(0.026 * width / times) | 1
    calm = [ndimage.median_filter(small[..., c], size) for c in range(3)]
    if times > 1:
        calm = [ndimage.zoom(one, times, order=1, grid_mode=True, mode="nearest")[:height, :width] for one in calm]
    return np.stack([ndimage.gaussian_filter(one, 2) for one in calm], -1)


def cut_out(photo):
    """(the person's own colours, how much of each pixel is them, the background filled in behind them)."""
    from pymatting import estimate_alpha_cf, estimate_foreground_ml

    rough = outline(photo).astype(np.float32)
    band = 0.030 * photo.width
    inside = ndimage.distance_transform_edt(rough > 0.5) > band * 0.7
    if not inside.any():
        raise UnsuitablePhoto("分不出照片裡的人物和背景，請換一張人物清楚的照片")
    reach = ndimage.distance_transform_edt(rough <= 0.5)
    outside = reach > band * 0.75
    if not outside.any():        # nothing to tell the background's colours from, and nothing to show behind the head
        raise UnsuitablePhoto("人物幾乎填滿整張照片，請換一張四周看得到背景的照片")
    image = np.asarray(photo, dtype=np.float64) / 255
    alpha = estimate_alpha_cf(image, np.where(inside, 1.0, np.where(outside, 0.0, 0.5)))
    alpha = np.clip((alpha - 0.08) / 0.86, 0, 1)        # a faint haze of background would sway with the hair
    # The band has an end, and compression left blocks in it: fade out before the one, drop the others.
    alpha *= np.clip((band * 0.75 - ndimage.gaussian_filter(reach, band * 0.15)) / (band * 0.4), 0, 1)
    pieces, _ = ndimage.label(alpha > 0.15)
    kept = np.isin(pieces, np.unique(pieces[inside & (pieces > 0)]))
    alpha *= ndimage.gaussian_filter(ndimage.binary_dilation(kept, iterations=3).astype(np.float64), 1.5)
    colour, ground = estimate_foreground_ml(image, alpha, return_background=True)
    line = rim(photo, alpha)
    away = ndimage.distance_transform_edt(alpha < 0.02)
    clear = (alpha < 0.02) & (away > max(FRINGE, line + 2 if line else 0))
    ground = fill(np.clip(ground, 0, 1), clear.astype(np.float64))
    # Single hairs further out than the matte reaches would stay behind when the head moves.
    calm = without_hairs(ground)
    near = np.clip((0.24 * photo.width - away) / (0.06 * photo.width), 0, 1)[..., None]
    ground = ground * (1 - near) + calm * near

    def picture(values):
        return Image.fromarray((np.clip(values, 0, 1) * 255).round().astype(np.uint8))

    return picture(colour), picture(alpha), picture(ground)
