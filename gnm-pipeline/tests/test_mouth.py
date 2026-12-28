import numpy as np
import pytest

from pipeline import mouth


def test_covered_vertices_are_found_and_visible_ones_are_not():
    # A square at depth 1 in front of one point at depth 1.1; another point beside it.
    uv = np.array([[2, 2], [12, 2], [12, 12], [2, 12], [7, 7], [17, 17]], dtype=float)
    depth = np.array([1, 1, 1, 1, 1.1, 1.1])
    triangles = np.array([[0, 1, 2], [0, 2, 3]])
    assert mouth.hidden_vertices(uv, depth, triangles, (20, 20)).tolist() == [False] * 4 + [True, False]


def test_lip_shade_leaves_the_photo_alone_and_darkens_inwards():
    # A strip 0-1-2-3-4: 0 and 1 show in the photo, the rest is folded into the mouth.
    triangles = np.array([[0, 1, 1], [1, 2, 2], [2, 3, 3], [3, 4, 4]])
    hidden = np.array([False, False, True, True, True])
    shade = mouth.lip_shade(triangles, np.ones(5, dtype=bool), hidden)
    assert shade[0] == shade[1] == 1
    assert 1 > shade[2] > shade[3] > shade[4]
    # Hidden skin away from the lips (behind an ear, say) is not the mouth's business.
    assert mouth.lip_shade(triangles, np.zeros(5, dtype=bool), hidden).min() == 1


def test_carry_follows_the_teeth_to_another_pose():
    rng = np.random.default_rng(0)
    teeth, points = rng.normal(size=(40, 3)), rng.normal(size=(2, 5, 3))
    matrix, shift = np.array([[0.9, 0.1, 0], [-0.1, 1.1, 0.2], [0, -0.2, 1]]), np.array([1, 2, 3])
    assert mouth.carry(teeth, teeth @ matrix + shift, points) == pytest.approx(points @ matrix + shift)


def test_bilinear_reads_pixel_centres():
    image = np.arange(12, dtype=float).reshape(3, 4, 1)
    assert mouth.bilinear(image, np.array([1.5, 1.5]))[0] == pytest.approx(5)
    assert mouth.bilinear(image, np.array([2.0, 1.5]))[0] == pytest.approx(5.5)


def test_arch_runs_in_front_of_the_teeth():
    x = np.repeat(np.linspace(-0.03, 0.03, 61), 2)
    teeth = np.stack([x, np.tile([0.23, 0.24], 61), 0.12 - 20 * x ** 2], 1)
    grid = mouth.arch_grid(teeth)
    assert grid.shape == (mouth.DOWN, mouth.ACROSS, 3)
    assert grid[0, mouth.ACROSS // 2, 2] == pytest.approx(0.12, abs=0.001)
    assert grid[0, 0, 2] < 0.105
    assert grid[0, 0, 1] > 0.24 > 0.23 > grid[-1, 0, 1]


def test_head_oval_runs_from_chin_to_crown_and_leaves_out_the_neck():
    from pipeline.face import head_oval

    # Crown, ears, chin, then a shoulder far below and to the side.
    uv = np.array([[50, 10], [20, 50], [80, 50], [50, 90], [5, 150]], dtype=float)
    groups = {"chin_region": [0, 0, 0, 1, 0], "skin_exterior": [1, 1, 1, 1, 1]}

    class Head:
        def group(self, name):
            return np.array(groups[name], dtype=bool)

    assert head_oval(Head(), uv, np.array([100, 200])) == pytest.approx([0.5, 0.25, 0.3, 0.2])


def test_the_sheet_ends_tooth_by_tooth_without_the_lip_under_it():
    height, width, end = 224, 400, 150
    lip, enamel = np.array([170.0, 95, 85]), np.array([215.0, 205, 175])
    colour = np.tile(lip, (height, width, 1))
    colour[:140] = enamel
    colour[:140, 200:] *= [0.60, 0.50, 0.42]         # the shaded side is darker and browner, but still teeth
    for gap in (100, 300):
        colour[128:140, gap - 6:gap + 6] = lip       # where two teeth meet
    colour[140:149, 50:58] = enamel                  # the tip of a lower tooth
    keep = mouth.biting_edge(colour, end)
    assert keep[120].min() > 0.95                    # no tooth goes missing on either side
    assert keep[146:].max() < 0.05                   # neither the lip nor the tip stays on
    for gap, tooth in ((100, 150), (300, 250)):
        assert keep[134, gap] < 0.3 < 0.9 < keep[134, tooth]
