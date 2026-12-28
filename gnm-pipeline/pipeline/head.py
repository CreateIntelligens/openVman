"""The GNM head as plain numpy arrays, whichever way it was loaded.

GNM (Google's parametric head model, github.com/google/GNM, Apache 2.0)
is a linear model: vertices = template + sum(identity * identity_basis)
+ sum(expression * expression_basis), then skinning over 4 joints (neck, head and
the two eyes). There is no jaw joint: the jaw opens through the expression basis,
so a bind-pose mesh plus morph targets is enough for lip sync.

Only numpy is needed here; the official `gnm` package is used by fit.py alone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# Legacy vertex group names that the gnm package also accepts.
GROUP_ALIASES = {
    "upper_teeth_and_gums": ("upper_teeth",),
    "lower_teeth_and_gums": ("lower_teeth",),
    "eye_interiors": ("eyeball_interior",),
    "eye_exteriors": ("eyeball_exterior",),
    "scleras": ("sclera",),
    "irises": ("iris",),
    "pupils": ("pupil",),
}


@dataclass
class HeadModel:
    template: np.ndarray                 # (V, 3)
    expression_basis: np.ndarray         # (E, V, 3)
    expression_names: list
    triangles: np.ndarray                # (T, 3) int
    vertex_groups: np.ndarray            # (G, V) float
    vertex_group_names: list
    identity_basis: np.ndarray | None = None   # (I, V, 3)
    source: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def num_vertices(self):
        return self.template.shape[0]

    def group(self, name: str, threshold: float = 1e-6):
        """Boolean vertex mask of a vertex group (or one of its legacy names); None if absent."""
        names = list(self.vertex_group_names)
        for candidate in (name, *GROUP_ALIASES.get(name, ())):
            if candidate in names:
                return self.vertex_groups[names.index(candidate)] > threshold
        return None

    def neutral(self, identity=None):
        vertices = self.template.astype(np.float64).copy()
        if identity is not None:
            if self.identity_basis is None:
                raise ValueError("This model file has no identity basis")
            identity = np.asarray(identity, dtype=np.float64)
            vertices += np.tensordot(identity, self.identity_basis[: len(identity)], axes=1)
        return vertices


def split_quads(quads):
    quads = np.asarray(quads, dtype=np.int64).reshape(-1, 4)
    return np.concatenate([quads[:, [0, 1, 2]], quads[:, [0, 2, 3]]])


def _from_dict(data, source):
    names = [str(n) for n in np.asarray(data["expression_names"]).tolist()]
    # `triangles` is GNM's own triangulation of the whole mesh; quads only as a fallback.
    if "triangles" in data and np.size(data["triangles"]):
        faces = np.asarray(data["triangles"], dtype=np.int64).reshape(-1, 3)
    elif "quads" in data and np.size(data["quads"]):
        faces = split_quads(data["quads"])
    else:
        raise ValueError("Model has no faces")
    groups = np.asarray(data.get("vertex_groups", np.zeros((0, len(data["template_vertex_positions"])))), dtype=np.float32)
    group_names = [str(n) for n in np.asarray(data.get("vertex_group_names", [])).tolist()]
    identity = data.get("vertex_identity_basis")
    return HeadModel(
        template=np.asarray(data["template_vertex_positions"], dtype=np.float64),
        expression_basis=np.asarray(data["expression_basis"], dtype=np.float32),
        expression_names=names,
        triangles=faces,
        vertex_groups=groups,
        vertex_group_names=group_names,
        identity_basis=None if identity is None else np.asarray(identity, dtype=np.float32),
        source=source,
    )


def load_head(path) -> HeadModel:
    """Read a GNM .npz file, such as v4_0/gnm_openxr_head.npz from huggingface.co/google/gnm-v4."""
    with np.load(path, allow_pickle=False) as npz:
        return _from_dict({key: npz[key] for key in npz.files}, str(path))
