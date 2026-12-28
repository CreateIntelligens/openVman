"""Channels: the morph targets the runtime drives, defined in channels.json.

A channel is a weighted sum of the head model's expression parameters, named as in
XR_ANDROID_face_tracking (GNM's OPENXR_HEAD variant). Names are matched loosely
(case, separators, "left"/"l", an "XR_FACE_PARAMETER_INDICES_" prefix and an
"_ANDROID" suffix are ignored). If the model's names cannot be read but it has
exactly 68 expression parameters, they are taken in the specification's order.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np

DEFAULT_FILE = Path(__file__).with_name("channels.json")

# XR_ANDROID_face_tracking parameter order (68 parameters).
OPENXR_ORDER = (
    "brow_lowerer_l", "brow_lowerer_r", "cheek_puff_l", "cheek_puff_r", "cheek_raiser_l",
    "cheek_raiser_r", "cheek_suck_l", "cheek_suck_r", "chin_raiser_b", "chin_raiser_t",
    "dimpler_l", "dimpler_r", "eyes_closed_l", "eyes_closed_r", "eyes_look_down_l",
    "eyes_look_down_r", "eyes_look_left_l", "eyes_look_left_r", "eyes_look_right_l",
    "eyes_look_right_r", "eyes_look_up_l", "eyes_look_up_r", "inner_brow_raiser_l",
    "inner_brow_raiser_r", "jaw_drop", "jaw_sideways_l", "jaw_sideways_r", "jaw_thrust",
    "lid_tightener_l", "lid_tightener_r", "lip_corner_depressor_l", "lip_corner_depressor_r",
    "lip_corner_puller_l", "lip_corner_puller_r", "lip_funneler_lb", "lip_funneler_lt",
    "lip_funneler_rb", "lip_funneler_rt", "lip_pressor_l", "lip_pressor_r", "lip_pucker_l",
    "lip_pucker_r", "lip_stretcher_l", "lip_stretcher_r", "lip_suck_lb", "lip_suck_lt",
    "lip_suck_rb", "lip_suck_rt", "lip_tightener_l", "lip_tightener_r", "lips_toward",
    "lower_lip_depressor_l", "lower_lip_depressor_r", "mouth_left", "mouth_right",
    "nose_wrinkler_l", "nose_wrinkler_r", "outer_brow_raiser_l", "outer_brow_raiser_r",
    "upper_lid_raiser_l", "upper_lid_raiser_r", "upper_lip_raiser_l", "upper_lip_raiser_r",
    "tongue_out", "tongue_left", "tongue_right", "tongue_up", "tongue_down",
)


def normalise_name(name: str) -> str:
    key = re.sub(r"[^a-z0-9]", "", str(name).lower())
    key = key.removeprefix("xrfaceparameterindices").removesuffix("android")
    key = re.sub(r"left$", "l", key)
    key = re.sub(r"right$", "r", key)
    return key


def load_channels(path=None):
    data = json.loads(Path(path or DEFAULT_FILE).read_text(encoding="utf-8"))
    if data.get("format") != "openvman.gnm-channels":
        raise ValueError("Not a channels file")
    names = [c["name"] for c in data["channels"]]
    if len(set(names)) != len(names):
        raise ValueError("Duplicate channel names")
    return data["channels"]


def resolve_sources(channels, expression_names):
    """For each channel, a list of (expression index, gain). Raises listing what is missing."""
    lookup = {}
    for index, name in enumerate(expression_names):
        lookup.setdefault(normalise_name(name), index)
    known = {normalise_name(n) for n in OPENXR_ORDER}
    # Unreadable names (none of them a known parameter) but the right count: use the spec order.
    by_order = len(expression_names) == len(OPENXR_ORDER) and not known & set(lookup)
    resolved, missing = [], []
    for channel in channels:
        pairs = []
        for source, gain in channel["sources"].items():
            key = normalise_name(source)
            if key in lookup:
                pairs.append((lookup[key], float(gain)))
            elif by_order and source in OPENXR_ORDER:
                pairs.append((OPENXR_ORDER.index(source), float(gain)))
            else:
                missing.append(f"{channel['name']}: {source}")
        resolved.append(pairs)
    if missing:
        sample = ", ".join(list(expression_names)[:12])
        raise ValueError(
            "Expression parameters not found in this model (is it the OPENXR_HEAD variant?): "
            + "; ".join(missing) + f". The model's first names are: {sample}")
    return resolved


def channel_deltas(head, channels):
    """Vertex offsets of every channel at weight 1, shape (C, V, 3), float64."""
    resolved = resolve_sources(channels, head.expression_names)
    deltas = np.zeros((len(channels), head.num_vertices, 3))
    for c, pairs in enumerate(resolved):
        for index, gain in pairs:
            deltas[c] += gain * head.expression_basis[index].astype(np.float64)
    return deltas
