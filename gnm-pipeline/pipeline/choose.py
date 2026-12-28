"""What used to be set by hand for every new person: how much a turned face may purse its lips, and whose teeth it borrows."""

import numpy as np

# Degrees the face is turned, as turn() measures it: up to LEVEL nothing changes, from TURNED on the full reduction,
# beyond TOO_FAR no character. Judged by eye (README): two people at 18 degrees look right as they are, one at 22
# needs the reduction, and nobody has looked at more.
LEVEL, TURNED, TOO_FAR = 18.5, 22.0, 23.0
REDUCED = {"mouthPucker": 0.5, "mouthFrown": 0.4}


def turn(template, base, world_to_camera):
    """Degrees between where the face looks and the camera, sideways, from the fitted head and the one it was made from."""
    seen = np.asarray(base) @ np.asarray(world_to_camera)[:3, :3].T
    a, b = np.asarray(template) - np.mean(template, 0), seen - seen.mean(0)
    u, _, v = np.linalg.svd(a.T @ b)
    rotation = v.T @ np.diag([1, 1, np.sign(np.linalg.det(v.T @ u.T))]) @ u.T
    looks = rotation @ [0.0, 0.0, 1.0]
    return float(np.degrees(np.arctan2(abs(looks[0]), abs(looks[2]))))


def soften(degrees):
    """Channels to hold back. On a turned face the far corner of the mouth is drawn too far by the full movement."""
    if degrees > TOO_FAR:
        raise ValueError(f"the face is turned {degrees:.0f} degrees; use a photo that looks at the camera")
    share = min(1.0, max(0.0, (degrees - LEVEL) / (TURNED - LEVEL)))
    return {name: round(1 - share * (1 - least), 2) for name, least in REDUCED.items()} if share else {}


def lender(own, others):
    """The name in others ({name: skin}) whose skin is closest: teeth photographed on it are lit most alike."""
    return min(sorted(others), key=lambda name: np.linalg.norm(np.asarray(others[name], float) - np.asarray(own, float)))
