"""Validation for ``gnm_face.vman.gz``, a character made from one photo.

The layout is written down in frontend/shared/avatar-engine/gnm/README.md and read
by ``gnm/data.mjs`` there. Both sides run the same cases
(``tests/fixtures/gnm-files.json`` next to the engine), so neither accepts what the
other refuses.
"""

from __future__ import annotations

import gzip
import json
import math
from array import array
from typing import Any

from app.avatar.render_sidecar import RenderDataError, _decompress
from app.utils.images import validate_image
from app.utils.upload import UploadLimitError

GNM_FILENAME = "gnm_face.vman.gz"
GNM_SCHEMA = "openvman.gnm.v1"
# 解壓後的上限，跟瀏覽器端（gnm/data.mjs 的 LIMIT）一致；實際檔案約 2 MB。
GNM_DATA_LIMIT = 32 * 1024 * 1024
MAX_SIDE = 8192
PARTS = ("photo", "mouth", "teeth", "gums", "tongue")
PICTURES = ("person", "matte", "ground", "teeth")


class GnmDataError(ValueError):
    """A photo character's file cannot be used."""


def _refuse(why: str) -> None:
    raise GnmDataError(f"照片人物資料無效（{why}），請重新產生")


def _number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _whole(value: Any, most: int) -> bool:
    return _number(value) and value == int(value) and 0 <= value <= most


def _numbers(value: Any, count: int) -> bool:
    return isinstance(value, list) and len(value) == count and all(map(_number, value))


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _check_shape(info: dict, around: dict) -> None:
    if not (
        _numbers(info.get("head"), 4) and _numbers(info.get("skin"), 3)
        and _number(info.get("moveScale")) and _number(info.get("flowScale"))
    ):
        _refuse("臉部位置")
    rows = info.get("intrinsics")
    if not isinstance(rows, list) or len(rows) != 3 or not all(_numbers(row, 3) for row in rows):
        _refuse("相機")
    groups, indices = _dict(info.get("groups")), info["indices"]
    if any(name not in groups for name in PARTS):
        _refuse("網格分組")
    for name, span in groups.items():
        start, count = _dict(span).get("start"), _dict(span).get("count")
        if not (
            _whole(start, indices) and _whole(count, indices - start)
            and start % 3 == 0 and count % 3 == 0 and (count > 0 or name not in PARTS)
        ):
            _refuse("網格分組")
    teeth = _dict(info.get("teeth"))
    if not (
        _whole(teeth.get("rows"), 256) and _whole(teeth.get("columns"), 256)
        and _numbers(teeth.get("points"), int(teeth["rows"] * teeth["columns"] * 3))
    ):
        _refuse("牙齒")
    if "box" in around and not _numbers(around["box"], 4):
        _refuse("位移表")
    if "eyes" in info:
        eyes = info["eyes"]
        if not isinstance(eyes, list) or len(eyes) != 2 or not all(
            _numbers(_dict(eye).get("x"), 2) and _numbers(eye.get("upper"), 5)
            and _numbers(eye.get("lower"), 5) and _number(eye.get("lash")) and _number(eye.get("lid"))
            for eye in eyes
        ):
            _refuse("眼瞼")
    if "soften" in info:
        soften = info["soften"]
        if not isinstance(soften, dict) or not all(_number(v) and 0 <= v <= 1 for v in soften.values()):
            _refuse("通道比例")


def validate_gnm(payload: bytes) -> None:
    """Check an unpacked file the way the browser does before it draws anything."""
    if not 8 <= len(payload) <= GNM_DATA_LIMIT:
        _refuse("檔案大小")
    size = int.from_bytes(payload[:4], "little")
    if size % 4 or size > len(payload) - 4:
        _refuse("檔頭")
    try:
        # NaN 與 Infinity 不是 JSON，瀏覽器會拒絕，Python 預設會收。
        info = json.loads(payload[4:4 + size].decode("utf-8"), parse_constant=lambda _: _refuse("檔頭"))
    except (ValueError, RecursionError):  # 也包含位數多到 Python 不肯轉換的整數
        _refuse("檔頭")
    if not isinstance(info, dict) or info.get("schema") != GNM_SCHEMA:
        _refuse("版本")
    vertices, moving, indices = info.get("vertices"), info.get("moving"), info.get("indices")
    if not (_whole(vertices, 65535) and _whole(moving, vertices) and _whole(indices, 1_000_000) and indices % 3 == 0):
        _refuse("網格")
    channels = info.get("channels")
    if not isinstance(channels, list) or not 0 < len(channels) <= 64:
        _refuse("通道")
    if not isinstance(info.get("size"), list) or len(info["size"]) != 2 or not all(
        _whole(side, MAX_SIDE) and side > 0 for side in info["size"]
    ):
        _refuse("尺寸")
    around = _dict(info.get("around"))
    if not (_whole(around.get("rows"), 512) and _whole(around.get("columns"), 512) and _whole(around.get("channels"), len(channels))):
        _refuse("位移表")
    _check_shape(info, around)

    offset = 4 + size

    def take(kind: str, count: float) -> array:
        nonlocal offset
        values = array(kind)
        end = offset + int(count) * values.itemsize
        if end > len(payload):
            _refuse("長度")
        values.frombytes(payload[offset:end])
        offset = end
        return values

    positions, uvs = take("f", vertices * 3), take("f", vertices * 2)
    take("h", len(channels) * moving * 3)
    take("h", around["channels"] * around["rows"] * around["columns"] * 2)
    moved, triangles = take("H", moving), take("H", indices)
    take("B", vertices)
    if max(moved, default=-1) >= vertices or max(triangles, default=-1) >= vertices:
        _refuse("網格")
    if not all(map(math.isfinite, positions)) or not all(map(math.isfinite, uvs)):
        _refuse("網格")

    pictures = info.get("pictures")
    seen = set()
    for picture in pictures if isinstance(pictures, list) else []:
        name, kind, length = (_dict(picture).get(key) for key in ("name", "type", "bytes"))
        if name not in PICTURES or kind not in ("image/jpeg", "image/png") or not _whole(length, GNM_DATA_LIMIT):
            _refuse("圖片")
        seen.add(name)
        _check_picture(take("B", length).tobytes(), kind)
    if not {"person", "matte", "teeth"} <= seen:
        _refuse("圖片")
    if offset != len(payload):
        _refuse("長度")


def _check_picture(data: bytes, kind: str) -> None:
    """The browser learns this only when it decodes; a picture of 30,000 pixels a side must not get that far."""
    try:
        if validate_image(data, max_side=MAX_SIDE) != kind:
            _refuse("圖片")
    except UploadLimitError as exc:
        raise GnmDataError(f"照片人物資料無效（圖片：{exc}），請重新產生") from exc


def normalize_gnm_data(data: bytes) -> bytes:
    """Validate a file and return it packed as one gzip member, which is all a browser reads."""
    try:
        payload = _decompress(data, GNM_DATA_LIMIT)
    except RenderDataError as exc:
        raise GnmDataError("照片人物資料無效（檔案大小或壓縮格式），請重新產生") from exc
    validate_gnm(payload)
    return gzip.compress(payload, mtime=0)
