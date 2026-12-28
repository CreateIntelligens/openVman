import numpy as np

from pipeline.around import photo_flow
from pipeline.mouth import project

K = np.array([[100.0, 0, 50], [0, 100.0, 60], [0, 0, 1]])
SIZE = (100, 120)


def face(rows=9, columns=9):
    """A flat face of 40 x 40 pixels around (50, 50), one metre from the camera."""
    x, y = np.meshgrid(np.linspace(30, 70, columns), np.linspace(30, 70, rows))
    points = np.stack([(x - 50) / 100, (y - 60) / 100, np.ones_like(x)], -1).reshape(-1, 3)
    i = (np.arange(rows - 1)[:, None] * columns + np.arange(columns - 1)).ravel()
    triangles = np.concatenate([np.stack([i, i + 1, i + columns], 1), np.stack([i + 1, i + columns + 1, i + columns], 1)])
    return points, triangles


def test_the_photo_beside_the_face_goes_along_and_the_frame_stays():
    points, triangles = face()
    moves = np.zeros((2, len(points), 3))
    moves[0, :, 1] = 0.05                                        # 5 pixels down
    moves[1, :, 0] = np.where(points[:, 0] > 0, -0.03, 0.03)     # the jaw narrows by 3
    flow = photo_flow(points, moves, K, triangles, np.zeros(len(points), bool), SIZE, step=2, reach=0.25)
    assert flow.shape == (2, 61, 51, 2)
    down, narrow = flow[0, :, 25, 1], flow[1, 25, :, 0]
    assert np.allclose(down[17:34], 5, atol=0.05)                # rows 34..66 px, on the face
    under = down[35:60]
    assert 4 < under[0] < 5 and (np.diff(under) <= 1e-9).all()   # no step at the edge: a step is a second chin line
    assert np.abs(np.diff(under)).max() < 0.9
    assert under[-1] == 0 and not flow[:, [0, -1]].any() and not flow[:, :, [0, -1]].any()
    assert narrow[36] < -2 and narrow[14] > 2                    # just outside either edge


def test_hidden_vertices_do_not_lead_the_photo():
    points, triangles = face()
    moves = np.zeros((1, len(points), 3))
    moves[0, 40, 1] = 1.0                                        # one that something covers in the photo
    hidden = np.zeros(len(points), bool)
    hidden[40] = True
    assert not photo_flow(points, moves, K, triangles, hidden, SIZE).any()


def test_projection_is_the_photos():
    points, _ = face()
    assert np.allclose(project(points, K)[0], [30, 30])
