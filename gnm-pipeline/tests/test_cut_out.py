"""Finding the line around a person who was pasted onto a background."""

import numpy as np
import pytest
from PIL import Image
from scipy import ndimage

from pipeline import cut_out
from pipeline.cut_out import rim
from pipeline.photo import UnsuitablePhoto


def scene(line=0, shade=0.0, width=600):
    """A dark figure before a wall that gets brighter to the right, with some grain."""
    height = width * 5 // 4
    y, x = np.mgrid[:height, :width]
    figure = ((x - width / 2) / (width * 0.22)) ** 2 + ((y - height / 2) / (height * 0.3)) ** 2 < 1
    away = ndimage.distance_transform_edt(~figure)
    wall = 170 + 40 * x / width + np.random.default_rng(0).normal(0, 3, figure.shape)
    wall = wall + 35 * ((away > 0) & (away <= line)) - shade * np.exp(-away / 25)
    image = np.where(figure, 90, wall).clip(0, 255).astype(np.uint8)
    return Image.fromarray(np.stack([image] * 3, -1)), figure.astype(float)


@pytest.mark.parametrize("line", [2, 4, 6])
def test_a_line_is_measured(line):
    assert abs(rim(*scene(line)) - line) <= 1


def test_a_line_is_measured_in_a_large_photo():
    assert abs(rim(*scene(8, width=1800)) - 8) <= 2


def test_a_plain_photo_and_a_soft_shadow_have_none():
    assert rim(*scene()) == 0
    assert rim(*scene(shade=40.0)) == 0


def test_a_person_who_fills_the_picture_has_none():
    photo, matte = scene()
    assert rim(photo, np.ones_like(matte)) == 0


def test_the_line_does_not_stay_in_the_background(monkeypatch):
    photo, figure = scene(5, width=400)
    monkeypatch.setattr(cut_out, "outline", lambda _: figure)
    person, matte, ground = (np.asarray(image, dtype=float) for image in cut_out.cut_out(photo))
    away = ndimage.distance_transform_edt(figure < 0.5)
    near, far = (away > 1) & (away <= 5), (away > 14) & (away <= 24)
    # Seen when the head moves aside: as bright as the wall further out, and nothing of the figure.
    assert abs(ground[near].mean() - ground[far].mean()) < 4
    assert ground[figure > 0.5].mean() > 150
    assert matte[figure > 0.5].mean() > 240 and matte[away > 14].max() < 5


@pytest.mark.parametrize("radii", [(400, 500), (212, 262)])
def test_a_photo_without_background_is_refused(monkeypatch, radii):
    y, x = np.mgrid[:500, :400]
    figure = (((x - 200) / radii[0]) ** 2 + ((y - 250) / radii[1]) ** 2 < 1).astype(float)
    figure[:, 6:394] = 1             # at most a few columns are left at the sides
    monkeypatch.setattr(cut_out, "outline", lambda _: figure)
    with pytest.raises(UnsuitablePhoto, match="背景"):
        cut_out.cut_out(Image.new("RGB", (400, 500), (150, 110, 90)))


def test_single_hairs_go_from_a_large_background_without_a_large_median(monkeypatch):
    seen = []
    whole = ndimage.median_filter
    monkeypatch.setattr(ndimage, "median_filter", lambda image, size: seen.append((image.shape, size)) or whole(image, size))
    width = 1801                                     # no multiple of the reduction
    y, x = np.mgrid[:900, :width]
    room = 0.4 + 0.3 * x / width + 0.1 * y / 900
    hairs = np.where((x + y // 3) % 60 < 3, 0.05, room)
    calm = cut_out.without_hairs(np.stack([hairs, hairs, hairs], -1))
    assert calm.shape == (900, width, 3)
    assert np.abs(calm[..., 0] - room).max() < 0.03
    assert all(shape[1] <= cut_out.CALM_WIDTH and size <= 15 for shape, size in seen)


def test_a_corner_of_background_is_enough(monkeypatch):
    y, x = np.mgrid[:500, :400]
    figure = (((x - 230) / 300) ** 2 + ((y - 290) / 370) ** 2 < 1).astype(float)
    photo = Image.fromarray(np.where(figure[..., None] > 0, [150, 110, 90], [200, 205, 210]).astype(np.uint8))
    monkeypatch.setattr(cut_out, "outline", lambda _: figure)
    assert np.asarray(cut_out.cut_out(photo)[2], dtype=float).mean() > 190
