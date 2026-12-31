"""Validation for the v2 mouth engine's ``render_data.json.gz``.

The sidecar (``openvman.render.v2``) is tracked by avatar-pipeline from a
character's own ``01.webm``. It is optional: characters without one, or with
one that fails validation, keep using the original engine.
"""

from __future__ import annotations

import gzip
import io
import json
import math
import tempfile
import zlib
from functools import lru_cache
from pathlib import Path
from typing import Any

RENDER_FILENAME = "render_data.json.gz"
RENDER_SCHEMA = "openvman.render.v2"
MAX_FRAMES = 100_000
MAX_FRAME_SIDE = 8192
ERROR_MESSAGE = "v2 嘴型資料無效，請從人物影片重新產生"


class RenderDataError(ValueError):
    """A render payload cannot be accepted safely."""


def _reject_constant(_value: str) -> None:
    raise RenderDataError(ERROR_MESSAGE)


def _json(payload: bytes) -> Any:
    try:
        return json.loads(payload, parse_constant=_reject_constant)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise RenderDataError(ERROR_MESSAGE) from exc


def _decompress(data: bytes, limit: int) -> bytes:
    if len(data) > limit:
        raise RenderDataError(ERROR_MESSAGE)
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            payload = stream.read(limit + 1)
    except (EOFError, OSError, zlib.error) as exc:
        raise RenderDataError(ERROR_MESSAGE) from exc
    if len(payload) > limit:
        raise RenderDataError(ERROR_MESSAGE)
    return payload


def _numbers(value: Any, count: int) -> list:
    if not isinstance(value, list) or len(value) != count:
        raise RenderDataError(ERROR_MESSAGE)
    for number in value:
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise RenderDataError(ERROR_MESSAGE)
        try:
            finite = math.isfinite(number)
        except OverflowError:
            finite = False
        if not finite:
            raise RenderDataError(ERROR_MESSAGE)
    return value


def _size(value: Any) -> list[int]:
    if not isinstance(value, list) or len(value) != 2:
        raise RenderDataError(ERROR_MESSAGE)
    if any(type(side) is not int or not 0 < side <= MAX_FRAME_SIDE for side in value):
        raise RenderDataError(ERROR_MESSAGE)
    return value


# Every MediaPipe FaceMesh point, xy, in the frame's local units (avatar-pipeline video_lips.py).
FACE_VALUES = 936


def _validate_video_geometry(payload: dict) -> dict:
    """Accept independently tracked lips without restoring a legacy template."""
    if (
        type(payload.get("frameRate")) is not int
        or payload["frameRate"] != 25
        or payload.get("geometrySource") != "mediapipe-video"
    ):
        raise RenderDataError(ERROR_MESSAGE)
    width, height = _size(payload.get("frameSize"))
    frames = payload.get("frames")
    if not isinstance(frames, list) or not 0 < len(frames) <= MAX_FRAMES:
        raise RenderDataError(ERROR_MESSAGE)
    clean_frames = []
    for frame in frames:
        if not isinstance(frame, dict):
            raise RenderDataError(ERROR_MESSAGE)
        left, top, right, bottom = _numbers(frame.get("region"), 4)
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            raise RenderDataError(ERROR_MESSAGE)
        # The engine draws the mouth with one scale for both axes.
        if abs((right - left) - (bottom - top)) >= 0.5:
            raise RenderDataError(ERROR_MESSAGE)
        for name in ("outer", "inner"):
            points = _numbers(frame.get(name), 40)
            if any(not 0 <= point <= 180 for point in points):
                raise RenderDataError(ERROR_MESSAGE)
            width_squared = (
                (points[20] - points[0]) ** 2
                + (points[21] - points[1]) ** 2
            )
            if not 1 <= width_squared <= 180 ** 2:
                raise RenderDataError(ERROR_MESSAGE)
        _validate_outer_rays(frame["outer"])
        clean = {name: frame[name] for name in ("region", "outer", "inner")}
        # Optional face scale: the distance between the outer eye corners, in the
        # same local units. Older sidecars lack it and remain valid.
        if "eyeSpan" in frame:
            (eye_span,) = _numbers([frame["eyeSpan"]], 1)
            if not 1 <= eye_span <= 4 * 180:
                raise RenderDataError(ERROR_MESSAGE)
            clean["eyeSpan"] = eye_span
        # Optional whole-face points in local units; the forehead and jaw reach well
        # beyond the mouth crop.
        if "face" in frame:
            face = _numbers(frame["face"], FACE_VALUES)
            if any(not -540 <= value <= 720 for value in face):
                raise RenderDataError(ERROR_MESSAGE)
            clean["face"] = face
        if "mouthWeight" in frame:
            (weight,) = _numbers([frame["mouthWeight"]], 1)
            if not 0 <= weight <= 1:
                raise RenderDataError(ERROR_MESSAGE)
            clean["mouthWeight"] = weight
        if frame.get("motionFromPrevious") is True:
            clean["motionFromPrevious"] = True
        clean_frames.append(clean)
    result = {
        "schema": "openvman.render.v2",
        "frameRate": 25,
        "frameSize": [width, height],
        "geometrySource": "mediapipe-video",
        "frames": clean_frames,
    }
    # Provenance is metadata, never a claim established by accepting an upload.
    source = payload.get("provenance")
    if isinstance(source, dict):
        result["provenance"] = {
            name: value for name, value in source.items()
            if name in (
                "videoSha256", "generator", "implementationSha256",
                "coordinateSpace", "mediapipeVersion",
            )
            and isinstance(value, str) and len(value) <= 256
        }
        detector = source.get("detector")
        if isinstance(detector, dict):
            models = detector.get("models", {})
            result["provenance"]["detector"] = {
                name: value for name, value in detector.items()
                if name in ("package", "version")
                and isinstance(value, str) and len(value) <= 64
            }
            if isinstance(models, dict):
                result["provenance"]["detector"]["models"] = {
                    name: value for name, value in models.items()
                    if name in (
                        "modules/face_detection/face_detection_short_range.tflite",
                        "modules/face_detection/face_detection_full_range_sparse.tflite",
                        "modules/face_landmark/face_landmark.tflite",
                    )
                    and isinstance(value, str) and len(value) == 64
                    and all(char in "0123456789abcdef" for char in value)
                }
    return result


def _validate_outer_rays(ring: list) -> None:
    """Keep every interpolated support ray away from its undefined origin.

    The client uses these same Catmull-Rom samples to reach the ROI boundary.
    Checking just the measured points misses a curve crossing the mouth centre.
    """
    centre = [(ring[axis] + ring[20 + axis]) / 2 for axis in range(2)]
    for sample in range(80):
        index, quarter = divmod(sample, 4)
        t = quarter / 4
        point = []
        for axis in range(2):
            p0, p1, p2, p3 = (
                ring[((index + offset) % 20) * 2 + axis]
                for offset in (-1, 0, 1, 2)
            )
            point.append(0.5 * (
                2 * p1 + (-p0 + p2) * t
                + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t ** 2
                + (-p0 + 3 * p1 - 3 * p2 + p3) * t ** 3
            ))
        if sum((point[axis] - centre[axis]) ** 2 for axis in range(2)) < 1e-12:
            raise RenderDataError(ERROR_MESSAGE)


def _encode(payload: dict, limit: int) -> bytes:
    try:
        raw = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
    except (OverflowError, ValueError) as exc:
        raise RenderDataError(ERROR_MESSAGE) from exc
    if len(raw) > limit:
        raise RenderDataError(ERROR_MESSAGE)
    compressed = gzip.compress(raw, mtime=0)
    if len(compressed) > limit:
        raise RenderDataError(ERROR_MESSAGE)
    return compressed



def validate_render_data(payload: Any) -> dict:
    if not isinstance(payload, dict) or payload.get("schema") != RENDER_SCHEMA:
        raise RenderDataError(ERROR_MESSAGE)
    return _validate_video_geometry(payload)


_HEAD_BYTES = 4096


@lru_cache(maxsize=1024)
def _head_has_schema(path: Path, _mtime_ns: int, _size: int) -> bool:
    try:
        with gzip.open(path) as stream:
            head = stream.read(_HEAD_BYTES)
    except (EOFError, OSError, zlib.error):
        return False
    return f'"{RENDER_SCHEMA}"'.encode() in head


def is_current_render_data(path: Path) -> bool:
    """Whether the sidecar is in the format the v2 engine reads (older ones it refuses).

    只看檔頭，不做完整驗證：人物清單每次開頁都會問，一份解開要處理幾 MB。
    """
    try:
        stat = path.stat()
    except OSError:
        return False
    return _head_has_schema(path, stat.st_mtime_ns, stat.st_size)


def normalize_render_data(data: bytes, *, limit: int) -> bytes:
    """Validate a gzip sidecar and return its canonical compressed bytes."""
    return _encode(validate_render_data(_json(_decompress(data, limit))), limit)


def write_render_data(character_dir: Path, data: bytes, filename: str = RENDER_FILENAME) -> Path:
    """Replace the sidecar atomically so a reader never sees half a file."""
    target = Path(character_dir) / filename
    with tempfile.NamedTemporaryFile(dir=character_dir, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(data)
    try:
        temporary.chmod(0o644)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target
