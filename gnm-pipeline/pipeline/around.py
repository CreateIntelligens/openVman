"""How the photo next to the face gives way when the jaw moves, for face.py.

The mesh covers only the face. When the jaw narrows or drops, the photo beside it still shows the
jaw where it was, and the person has two chin lines. `photo_flow` carries the movement of the
edge of the face on into the photo, fading out down the neck and into the hair, so that the photo's
own jaw line, its shadow and the neck go along.
"""

from __future__ import annotations

import numpy as np
from scipy import ndimage, sparse
from scipy.interpolate import LinearNDInterpolator, NearestNDInterpolator
from scipy.sparse.linalg import splu

from .mouth import depth_buffer, project

STEP = 5            # photo pixels between grid points
REACH = 0.19        # how far the movement carries, in photo heights


def spread(known, values, free):
    """Values at the known pixels, smoothly (harmonic) across the free ones, 0 everywhere else."""
    out = np.where(known[..., None], values, 0.0)
    number = np.full(known.shape, -1)
    number[free] = np.arange(free.sum())
    rows, columns = np.nonzero(free)
    entries, right = [], np.zeros((len(rows), values.shape[-1]))
    degree = np.zeros(len(rows))
    for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        r, c = rows + dr, columns + dc
        there = (r >= 0) & (r < known.shape[0]) & (c >= 0) & (c < known.shape[1])
        degree += 1                                  # past the frame counts as standing still
        r, c, me = r[there], c[there], np.flatnonzero(there)
        other = number[r, c]
        inner = other >= 0
        entries.append((me[inner], other[inner]))
        np.add.at(right, me[~inner], out[r[~inner], c[~inner]])
    i, j = (np.concatenate(e) for e in zip(*entries))
    n = len(rows)
    matrix = sparse.diags(degree) - sparse.csr_matrix((np.ones(len(i)), (i, j)), shape=(n, n))
    out[free] = splu(matrix.tocsc()).solve(right)
    return out


def photo_flow(base, moves, k, triangles, hidden, size, *, step=STEP, reach=REACH):
    """(channels, rows, columns, 2): where each grid point of the photo goes at full weight, in photo pixels.

    `triangles` are those of the face alone; `hidden` marks vertices the photo does not show.
    Grid point (r, c) is the photo pixel (c * width / (columns - 1), r * height / (rows - 1)).
    """
    width, height = size
    rows, columns = round(height / step) + 1, round(width / step) + 1
    uv = project(base, k)
    face = np.isfinite(depth_buffer(uv, base[:, 2], triangles, size))
    face = ndimage.binary_fill_holes(face)           # eyes and lips
    seen = np.unique(triangles)
    seen = seen[~hidden[seen]]
    flow = np.stack([project(base + move, k) - uv for move in moves])[:, seen]
    flow = flow.transpose(1, 0, 2).reshape(len(seen), -1)
    y, x = np.mgrid[0:height, 0:width] + 0.5
    at = np.stack([x[face], y[face]], -1)
    inner = LinearNDInterpolator(uv[seen], flow)(at)
    gone = np.isnan(inner).any(1)
    inner[gone] = NearestNDInterpolator(uv[seen], flow)(at[gone])
    values = np.zeros((height, width, flow.shape[1]))
    values[face] = inner
    free = ~face & (ndimage.distance_transform_edt(~face) < reach * height)
    field = spread(face, values, free)
    r = np.clip(np.linspace(0, height, rows) - 0.5, 0, height - 1)
    c = np.clip(np.linspace(0, width, columns) - 0.5, 0, width - 1)
    r, c = np.meshgrid(r, c, indexing="ij")
    grid = np.stack([ndimage.map_coordinates(field[..., i], [r, c], order=1) for i in range(field.shape[-1])], -1)
    grid[[0, -1]] = grid[:, [0, -1]] = 0             # the frame of the picture stays put
    return grid.reshape(rows, columns, len(moves), 2).transpose(2, 0, 1, 3)
