import numpy as np
import pytest
from PIL import Image

from pipeline import photo


def face(x, y, wide):
    around = np.random.default_rng(0).uniform(-0.5, 0.5, (478, 2)) * [wide, wide * 1.3] + [x, y]
    around[0], around[1] = [x - wide / 2, y], [x + wide / 2, y]
    return around


@pytest.mark.parametrize("size, at", [((1080, 1920), (540, 340, 240)), ((880, 1184), (440, 560, 520)), ((300, 300), (20, 20, 200))])
def test_the_crop_is_four_by_five_and_inside(size, at):
    x, y, width, height = photo.crop_around(face(*at), size)
    assert width * 5 == height * 4
    assert 0 <= x and x + width <= size[0] and 0 <= y and y + height <= size[1]


@pytest.mark.parametrize("found, jaw, why", [
    ([], 0, "找不到臉"), ([face(300, 300, 200)] * 2, 0, "不只一張臉"),
    ([face(300, 300, 80)], 0, "臉太小"), ([face(300, 300, 200)], 0.6, "嘴是張開的"),
])
def test_a_photo_that_will_not_do_says_why(tmp_path, monkeypatch, found, jaw, why):
    Image.new("RGB", (600, 800)).save(tmp_path / "a.png")
    monkeypatch.setattr(photo, "detect", lambda _: (found, jaw))
    with pytest.raises(photo.UnsuitablePhoto, match=why):
        photo.read(tmp_path / "a.png")


def test_a_phone_photo_is_turned_upright_and_kept_to_size(tmp_path, monkeypatch):
    sideways = Image.new("RGB", (4000, 3000))
    exif = sideways.getexif()
    exif[274] = 6
    sideways.save(tmp_path / "a.jpg", exif=exif)
    monkeypatch.setattr(photo, "detect", lambda image: ([face(image.width / 2, image.height / 2, 600)], 0))
    assert photo.read(tmp_path / "a.jpg").image.size == (1920, 2560)
