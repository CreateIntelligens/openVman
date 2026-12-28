import os

from PIL import Image

from pipeline import fit


def where(_image):
    return {"pid": os.getpid()}


def test_a_fit_leaves_its_memory_behind(monkeypatch):
    monkeypatch.setattr(fit, "_fit", where)
    first, second = (fit.fit(Image.new("RGB", (4, 5)))["pid"] for _ in range(2))
    assert len({os.getpid(), first, second}) == 3
