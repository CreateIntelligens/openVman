import re
from pathlib import Path

from pipeline import files


def test_the_image_and_the_clips_come_from_the_same_commit():
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"ARG GNM_COMMIT=(\w+)", dockerfile)[1] == files.GNM_COMMIT
