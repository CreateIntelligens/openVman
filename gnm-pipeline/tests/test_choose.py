import numpy as np
import pytest

from pipeline.choose import lender, soften, turn


@pytest.mark.parametrize("degrees", [0, 7, -20, 22])
def test_the_turn_is_read_back_whatever_the_tilt(degrees):
    head = np.random.default_rng(0).normal(size=(500, 3)) * [0.08, 0.12, 0.1]
    y, x = np.radians(degrees), np.radians(10)
    turned = np.array([[np.cos(y), 0, np.sin(y)], [0, 1, 0], [-np.sin(y), 0, np.cos(y)]])
    nodded = np.array([[1, 0, 0], [0, np.cos(x), -np.sin(x)], [0, np.sin(x), np.cos(x)]])
    # An OpenCV camera looks along z with y down; the head faces it.
    camera = np.diag([1.0, -1, -1, 1])
    assert turn(head, head @ (nodded @ turned).T, camera) == pytest.approx(abs(degrees), abs=1.5)


def test_only_a_turned_face_is_held_back():
    assert soften(0) == soften(18.1) == {}
    assert soften(22) == soften(22.3) == {"mouthPucker": 0.5, "mouthFrown": 0.4}
    assert soften(20.25) == {"mouthPucker": 0.75, "mouthFrown": 0.7}
    with pytest.raises(ValueError, match="looks at the camera"):
        soften(24)


def test_teeth_come_from_the_closest_skin():
    assert lender((200, 170, 150), {"dark": (90, 60, 50), "light": (190, 165, 150)}) == "light"
    assert lender((100, 65, 50), {"dark": (90, 60, 50), "light": (190, 165, 150)}) == "dark"
