"""Build renderer geometry directly from a supplied video and MediaPipe.

The renderer receives measured lip contours rather than a shared face template,
extracted mesh, blendshape texture or encrypted avatar bundle. MediaPipe is a
third-party detector; its model identities are retained in the provenance.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path

import numpy as np

FRAME_RATE = 25
LOCAL_SIZE = 180
OUTER_LIP = (
    61, 185, 40, 39, 37, 0, 267, 269, 270, 409,
    291, 375, 321, 405, 314, 17, 84, 181, 91, 146,
)
INNER_LIP = (
    78, 191, 80, 81, 82, 13, 312, 311, 310, 415,
    308, 324, 318, 402, 317, 14, 87, 178, 88, 95,
)


# MediaPipe FaceMesh outer eye corners (right, left).
OUTER_EYE_CORNERS = (33, 263)
# Every FaceMesh point is kept, in the same local units, so the renderer can follow
# this person's own chin, jaw line, folds and nose without regenerating data each
# time it uses another point. Rounded to 0.01 units, far below a pixel.
FACE_POINTS = 468


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def contours_from_landmarks(points, width: int, height: int):
    """Map measured pixel coordinates to a square local mouth region.

    A lip-width-scaled region keeps the boundary well outside the moving lips.
    Clipping translates the square rather than distorting its aspect ratio.
    No shared canonical coordinates or pose-fitting data enter this operation.
    """
    if (
        type(width) is not int or type(height) is not int
        or not (0 < width <= 8192 and 0 < height <= 8192)
    ):
        raise ValueError("Invalid video dimensions")
    values = np.asarray(points, dtype=np.float64)
    if (
        values.ndim != 2 or values.shape[0] < FACE_POINTS
        or values.shape[1] != 2 or not np.isfinite(values).all()
    ):
        raise ValueError("Expected finite measured face xy coordinates")
    outer = values[list(OUTER_LIP)]
    inner = values[list(INNER_LIP)]
    mouth_width = np.linalg.norm(outer[10] - outer[0])
    if mouth_width < 2:
        raise ValueError("Degenerate measured mouth")
    side = min(max(mouth_width * 2.4, 32), width, height)
    centre = (outer[0] + outer[10]) / 2
    top_left = np.clip(centre - side / 2, 0, [width - side, height - side])
    bottom_right = top_left + side
    lips = np.concatenate([outer, inner])
    if np.any(lips < top_left) or np.any(lips > bottom_right):
        raise ValueError("Mouth extends beyond its video crop")
    scale = LOCAL_SIZE / side
    # A lip exactly on the crop edge can round a hair past LOCAL_SIZE when scaled.
    local = lambda contour: np.clip((contour - top_left) * scale, 0, LOCAL_SIZE)
    # Openings are sized by the face, not the mouth: a smile widens the mouth but
    # leaves the eyes where they were.
    eye_span = float(np.linalg.norm(values[OUTER_EYE_CORNERS[1]] - values[OUTER_EYE_CORNERS[0]]))
    if not eye_span > 0:
        raise ValueError("Degenerate measured eyes")
    return {
        "region": [*top_left.tolist(), *bottom_right.tolist()],
        "outer": local(outer).reshape(-1).tolist(),
        "inner": local(inner).reshape(-1).tolist(),
        "eyeSpan": eye_span * scale,
        "face": np.round((values[:FACE_POINTS] - top_left) * scale, 2).reshape(-1).tolist(),
    }


# Inner-lip pairs (upper, lower) between the two corners, as INNER_LIP positions.
INNER_PAIRS = tuple((k, 20 - k) for k in range(1, 10))
# A parting narrower than this share of the mouth width is the shut lips' own crease.
SEAM_WIDTH = 0.04
# This many inner pairs showing an opening make the whole mouth open.
OPEN_PAIRS = 3
# Between shut lips the middle is redder than the lips themselves (1.0 to 2.1 times over 23
# characters); between lips parted over teeth it is about half as red, warm light included.
PALE_MIDDLE = 0.75
MIDDLE_PAIRS = slice(2, 7)
# Frames voting on whether the mouth is open, and the crease's smoothing in frames.
OPEN_WINDOW = 5
CREASE_SMOOTHING = 2.5
# A clip open in at least this share of its frames is left as measured.
OPEN_CLIP = 0.7


def _luma(rgb):
    return rgb[..., 0] * 0.3 + rgb[..., 1] * 0.59 + rgb[..., 2] * 0.11


def _sample(rgb, points):
    """Bilinear RGB at subpixel points (n, 2), clamped to the frame."""
    height, width = rgb.shape[:2]
    x = np.clip(points[:, 0], 0, width - 1.001)
    y = np.clip(points[:, 1], 0, height - 1.001)
    x0, y0 = np.floor(x).astype(int), np.floor(y).astype(int)
    fx, fy = (x - x0)[:, None], (y - y0)[:, None]
    # 只有取到的點才轉成浮點數（乘上小數權重時）；整張先轉，1080p 每取一次就多複製 50 MB。
    top = rgb[y0, x0] * (1 - fx) + rgb[y0, x0 + 1] * fx
    bottom = rgb[y0 + 1, x0] * (1 - fx) + rgb[y0 + 1, x0 + 1] * fx
    return top * (1 - fy) + bottom * fy


def _redness(colour):
    return (colour[..., 0] - colour[..., 1]) / np.maximum(colour[..., 0], 1)


def measure_inner_creases(points, rgb):
    """Read one frame between each pair of inner lip points.

    FaceMesh often draws a smiling, shut mouth as slightly open, its inner line
    running through the middle of full lips. Dark mouth or teeth (pale, not
    lip-red) between a pair is a real opening; only lip with a thin crease means the
    lips touch there. Returns how many pairs are open and, for each pair that reads
    shut, where its crease lies relative to the pair's midpoint (NaN otherwise).
    """
    values = np.asarray(points, dtype=np.float64)
    offsets = np.full((len(INNER_PAIRS), 2), np.nan)
    if rgb is None:
        return len(INNER_PAIRS), offsets
    outer = values[list(OUTER_LIP)]
    inner = values[list(INNER_LIP)]
    mouth_width = np.linalg.norm(outer[10] - outer[0])
    steps = 96
    fractions = np.linspace(0, 1, steps)[:, None]
    opened_pairs = 0
    lengths, paleness = np.zeros(len(INNER_PAIRS)), np.ones(len(INNER_PAIRS))
    for pair, (upper_k, lower_k) in enumerate(INNER_PAIRS):
        upper, lower = inner[upper_k], inner[lower_k]
        span = lower - upper
        length = np.linalg.norm(span)
        if not length > 0:
            offsets[pair] = 0
            continue
        # The lips themselves, between each outer edge and its inner line.
        lip = np.concatenate([
            _sample(rgb, outer[upper_k] + (upper - outer[upper_k]) * fractions),
            _sample(rgb, lower + (outer[lower_k] - lower) * fractions),
        ])
        lip_luma = np.median(_luma(lip))
        lip_red = np.median(_redness(lip))
        colour = _sample(rgb, upper + span * fractions)
        luma = _luma(colour)
        lengths[pair] = length
        if lip_red > 0.1:
            paleness[pair] = np.median(_redness(colour)) / lip_red
        dark = luma < 0.6 * lip_luma
        if lip_red > 0.1:
            teeth = (luma > 0.6 * lip_luma) & (_redness(colour) < 0.5 * lip_red)
        else:
            # Lips with no red to tell them from teeth (grey or pale footage): teeth
            # are then simply clearly brighter than the lips.
            teeth = luma > 1.15 * lip_luma
        if (dark | teeth).sum() * length / (steps - 1) >= SEAM_WIDTH * mouth_width:
            opened_pairs += 1
            continue
        # The darkest line, to a fraction of a sample: whole samples stepped the
        # crease up and down from frame to frame, and the lip shook with it.
        darkest = int(np.argmin(luma))
        position = float(darkest)
        if 0 < darkest < steps - 1:
            left, middle, right = luma[darkest - 1:darkest + 2]
            curve = left - 2 * middle + right
            if curve > 0:
                position += 0.5 * (left - right) / curve
        offsets[pair] = span * (position / (steps - 1) - 0.5)
    # Teeth in warm light keep some red, so pair by pair a bared row read half open and half
    # shut, and closing only the shut half drew the lip as a zigzag. Seen as a whole it is plain.
    if (
        np.median(paleness[MIDDLE_PAIRS]) < PALE_MIDDLE
        and np.median(lengths[MIDDLE_PAIRS]) >= SEAM_WIDTH * mouth_width
    ):
        opened_pairs = len(INNER_PAIRS)
    return opened_pairs, offsets


def _apply_creases(points, offsets):
    values = np.array(points, dtype=np.float64)
    inner_index = np.array(INNER_LIP)
    for pair, (upper_k, lower_k) in enumerate(INNER_PAIRS):
        if np.isnan(offsets[pair]).any():
            continue
        middle = (values[inner_index[upper_k]] + values[inner_index[lower_k]]) / 2
        values[inner_index[upper_k]] = middle + offsets[pair]
        values[inner_index[lower_k]] = middle + offsets[pair]
    return values


def refine_inner_lips(points, rgb):
    """One frame on its own: shut pairs move onto their crease, corners stay.

    A mouth showing teeth or its inside across several pairs is open: a pair that
    reads shut there sits on one tooth, and closing it alone would zigzag the line.
    """
    opened, offsets = measure_inner_creases(points, rgb)
    if opened >= OPEN_PAIRS:
        return np.array(points, dtype=np.float64)
    return _apply_creases(points, offsets)


def refine_inner_track(track, measurements):
    """Refine a whole clip, so the line holds still from frame to frame.

    Whether the mouth is open is decided by the frames around each one, and each
    crease is averaged with its neighbours while the mouth stays shut: decided one
    frame at a time, a smile flickered between open and shut, and the measured
    crease wandered by a pixel, which shook the upper lip.
    """
    count = len(track)
    opened = np.array([measured[0] >= OPEN_PAIRS for measured in measurements])
    # A clip that shows its teeth most of the time is an open smile: the few frames
    # that read shut there are teeth in shadow, and closing them jumped the line.
    if count and opened.mean() >= OPEN_CLIP:
        return [np.array(points, dtype=np.float64) for points in track]
    half = OPEN_WINDOW // 2
    shut = np.array([
        opened[max(0, index - half):index + half + 1].mean() < 0.5
        for index in range(count)
    ])
    offsets = np.array([measured[1] for measured in measurements])
    refined = []
    for index in range(count):
        if not shut[index]:
            refined.append(np.array(track[index], dtype=np.float64))
            continue
        # Neighbours in the same shut stretch, weighted by distance in time.
        start = index
        while start > 0 and shut[start - 1] and index - start < 3 * CREASE_SMOOTHING:
            start -= 1
        end = index
        while end < count - 1 and shut[end + 1] and end - index < 3 * CREASE_SMOOTHING:
            end += 1
        window = offsets[start:end + 1]
        weights = np.exp(-0.5 * ((np.arange(start, end + 1) - index) / CREASE_SMOOTHING) ** 2)
        smoothed = np.full((len(INNER_PAIRS), 2), np.nan)
        for pair in range(len(INNER_PAIRS)):
            valid = ~np.isnan(window[:, pair, 0])
            # A frame outvoted to shut borrows its neighbours' crease.
            if valid.any():
                smoothed[pair] = (window[valid, pair] * weights[valid, None]).sum(0) / weights[valid].sum()
        refined.append(_apply_creases(track[index], smoothed))
    return refined


# Footage the engine can play but not play well, by what 24 characters looked like in it.
SMALL_MOUTH_PIXELS = 40
TURNED_HEAD = 0.25
MIXED_MOUTH = (0.1, OPEN_CLIP)
# FaceMesh outline points beside each ear, and the nose tip between them.
FACE_SIDES = (234, 454)
NOSE_TIP = 1


FAST_STEP = 0.08
TURN_FRAMES = 5


def _mouth_position(points):
    corners = points[[61, 291]]
    return corners.mean(axis=0), np.linalg.norm(corners[1] - corners[0])


def _motion_matches(previous, current, before, after):
    """只有跟著追蹤點移動比留在原地更像原圖，才保留短暫跳動。"""
    if previous is None or current is None:
        return False
    start, width = _mouth_position(before)
    end, new_width = _mouth_position(after)
    width = min(width, new_width)
    if np.linalg.norm(end - start) <= 0.25 * width:
        return False

    # 固定取樣數，避免高解析度影片為了比對再複製整張圖。
    offsets = np.mgrid[-8:9, -12:13].reshape(2, -1).T * (width / 20)

    def patch(image, centre):
        y, x = np.rint(offsets + centre[::-1]).astype(int).T
        return image[y.clip(0, image.shape[0] - 1),
                     x.clip(0, image.shape[1] - 1)].astype(float)

    original = patch(previous, start)
    moved = patch(current, end)
    error = np.abs(original - moved).mean()
    stationary = np.abs(original - patch(current, start)).mean()
    return bool(error + 2 < 0.75 * stationary)


def footage_warnings(track, measurements, motion=None):
    """What to tell the person who chose this clip, before the character is in use."""
    points = np.asarray(track, dtype=np.float64)
    if not len(points):
        return []
    found = []
    mouth = np.median(np.linalg.norm(points[:, OUTER_LIP[10]] - points[:, OUTER_LIP[0]], axis=1))
    if mouth < SMALL_MOUTH_PIXELS:
        found.append(f"嘴巴在畫面裡只有約 {mouth:.0f} 像素寬，說話時會糊，請用臉更大或解析度更高的影片")
    left, right = (np.linalg.norm(points[:, side] - points[:, NOSE_TIP], axis=1) for side in FACE_SIDES)
    turn = np.abs(left - right) / np.maximum(left + right, 1e-6)
    if np.median(turn) > TURNED_HEAD:
        found.append("臉大部分時間側向一邊，嘴型會歪，請用正面的影片")
    elif len(turn) >= TURN_FRAMES:
        sustained = np.convolve(
            turn > TURNED_HEAD, np.ones(TURN_FRAMES), mode="valid",
        )
        starts = np.flatnonzero(sustained == TURN_FRAMES)
        if starts.size:
            found.append(
                f"約第 {starts[0] / FRAME_RATE:.1f} 秒有轉頭，嘴型可能歪掉，"
                "建議選用全程面向鏡頭的影片"
            )
    centres = points[:, [61, 291]].mean(axis=1)
    widths = np.linalg.norm(points[:, 61] - points[:, 291], axis=1)
    speed = np.linalg.norm(np.diff(centres, axis=0), axis=1)
    speed /= np.maximum(np.minimum(widths[:-1], widths[1:]), 1e-6)
    # 片頭鎖錯也會突然跳動，沒有畫面佐證就不拿這種跳點警告使用者。
    if motion is not None:
        speed[(speed > 0.25) & ~np.asarray(motion[1:], dtype=bool)] = 0
    if speed.size and speed.max() > FAST_STEP:
        seconds = (speed.argmax() + 1) / FRAME_RATE
        found.append(
            f"約第 {seconds:.1f} 秒臉移動太快，嘴型可能跟不上，"
            "建議選用頭部移動較慢的影片"
        )
    parted = np.mean([opened >= OPEN_PAIRS for opened, _ in measurements])
    if parted >= MIXED_MOUTH[1]:
        found.append("整段影片都露齒或張嘴，說話時表情會和待機時不同，建議改用閉嘴的影片")
    elif parted >= MIXED_MOUTH[0]:
        found.append(f"影片有 {parted:.0%} 的時間露齒或張嘴、其他時間閉著，說話時嘴唇容易變形，建議整段閉嘴")
    return found


def _video_stream(video: Path):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries",
            "stream=width,height,codec_name:stream_tags=alpha_mode",
            "-of", "json", str(video),
        ],
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout)["streams"][0]


def _video_dimensions(video: Path):
    stream = _video_stream(video)
    width, height = stream["width"], stream["height"]
    if not (0 < width <= 8192 and 0 < height <= 8192):
        raise ValueError("Unsupported video dimensions")
    return width, height


def _rgb_frames(video: Path, width: int, height: int):
    stream = _video_stream(video)
    codec = stream.get("codec_name")
    has_alpha = str(stream.get("tags", {}).get("alpha_mode", "")) == "1"
    # Native VP8/VP9 decoding silently drops WebM's separate alpha plane.
    # Detection receives a neutral background; the source video is untouched.
    decoder = {"vp8": "libvpx", "vp9": "libvpx-vp9"}.get(codec)
    decode_options = ["-c:v", decoder] if has_alpha and decoder else []
    channels = 4 if has_alpha else 3
    command = [
        "ffmpeg", "-v", "error", "-threads", "2", *decode_options,
        "-i", str(video),
        "-an", "-vf", f"fps={FRAME_RATE}", "-f", "rawvideo",
        "-pix_fmt", "rgba" if has_alpha else "rgb24",
        "-threads", "2", "pipe:1",
    ]
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors)
        try:
            frame_bytes = width * height * channels
            while True:
                data = process.stdout.read(frame_bytes)
                if not data:
                    break
                if len(data) != frame_bytes:
                    raise ValueError("Truncated decoded video frame")
                pixels = np.frombuffer(data, np.uint8).reshape(
                    height, width, channels,
                )
                yield _flatten_rgba(pixels) if has_alpha else pixels
            if process.wait() != 0:
                errors.seek(0)
                raise ValueError(errors.read().decode(errors="replace")[-1000:])
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.terminate()
                process.wait()


def _flatten_rgba(pixels):
    values = pixels.astype(np.uint16)
    alpha = values[..., 3:4]
    return ((
        values[..., :3] * alpha + 128 * (255 - alpha) + 127
    ) // 255).astype(np.uint8)


def _detector_provenance(mp):
    root = Path(mp.__file__).parent
    models = {}
    for relative in (
        "modules/face_detection/face_detection_short_range.tflite",
        "modules/face_detection/face_detection_full_range_sparse.tflite",
        "modules/face_landmark/face_landmark.tflite",
    ):
        model = root / relative
        if not model.is_file():
            raise ValueError(f"Detector model identity missing: {relative}")
        models[relative] = sha256_file(model)
    return {"package": "mediapipe", "version": mp.__version__, "models": models}


def _square_face_region(bounds, width: int, height: int):
    values = np.asarray(bounds, dtype=float)
    if (
        values.shape != (4,) or not np.isfinite(values).all()
        or values[2] <= values[0] or values[3] <= values[1]
    ):
        raise ValueError("Invalid detected face bounds")
    extent = values[2:] - values[:2]
    side = min(int(np.ceil(extent.max() * 1.5)), width, height)
    if side < 8:
        raise ValueError("Detected face is too small")
    centre = (values[:2] + values[2:]) / 2
    origin = np.rint(np.clip(
        centre - side / 2, 0, [width - side, height - side],
    )).astype(int)
    return (*origin.tolist(), *(origin + side).tolist())


def _long_range_region(detector, rgb, width: int, height: int):
    result = detector.process(rgb)
    faces = result.detections or []
    if len(faces) != 1:
        raise ValueError("Long-range localization requires exactly one face")
    face = faces[0]
    rect = face.location_data.relative_bounding_box
    bounds = np.array([
        rect.xmin * width,
        rect.ymin * height,
        (rect.xmin + rect.width) * width,
        (rect.ymin + rect.height) * height,
    ])
    return _square_face_region(bounds, width, height)


# 接續追蹤跟不上的落差，以嘴寬計；小於這個值是兩種偵測方式本來就有的誤差。
TRACKER_LAG = 0.08


def _redetected(mesh, rgb, points, width, height):
    """不靠前一格，只看這一格重新找臉；找不到剛好一張臉就回 None。"""
    left, top, right, bottom = _square_face_region(
        [*points.min(axis=0), *points.max(axis=0)], width, height,
    )
    result = mesh.process(np.ascontiguousarray(rgb[top:bottom, left:right]))
    faces = result.multi_face_landmarks or []
    if len(faces) != 1:
        return None
    found = np.array([[point.x, point.y] for point in faces[0].landmark])
    found = found * [right - left, bottom - top] + [left, top]
    return found if np.isfinite(found).all() else None


def _tracked_landmarks(mp, iterator, width, height, tracking):
    options = {
        "static_image_mode": False,
        "max_num_faces": 1,
        "refine_landmarks": False,
        "min_detection_confidence": 0.5,
        "min_tracking_confidence": 0.5,
    }
    # A separate local graph prevents the failed full-frame track state from
    # leaking into a new coordinate system. All graphs close on any failure.
    with ExitStack() as resources:
        full = resources.enter_context(
            mp.solutions.face_mesh.FaceMesh(**options),
        )
        local = long_range = region = single = previous = None
        lagging = False
        for index, rgb in enumerate(iterator):
            origin = np.zeros(2)
            scale = np.array([width, height])
            if region is None:
                result = full.process(rgb)
            else:
                left, top, right, bottom = region
                result = local.process(np.ascontiguousarray(rgb[top:bottom, left:right]))
                origin = np.array([left, top])
                scale = np.array([right - left, bottom - top])
            faces = result.multi_face_landmarks or []
            if len(faces) != 1:
                if long_range is None:
                    long_range = resources.enter_context(
                        mp.solutions.face_detection.FaceDetection(
                            model_selection=1, min_detection_confidence=0.5,
                        ),
                    )
                    local = resources.enter_context(
                        mp.solutions.face_mesh.FaceMesh(**options),
                    )
                region = _long_range_region(long_range, rgb, width, height)
                left, top, right, bottom = region
                result = local.process(np.ascontiguousarray(rgb[top:bottom, left:right]))
                faces = result.multi_face_landmarks or []
                origin = np.array([left, top])
                scale = np.array([right - left, bottom - top])
                tracking["relocations"] += 1
            if len(faces) != 1:
                raise ValueError(f"Frame {index}: exactly one face required")
            points = np.array([
                [point.x, point.y] for point in faces[0].landmark
            ]) * scale + origin
            if not np.isfinite(points).all():
                raise ValueError(f"Frame {index}: nonfinite measured face")
            if region is None:
                tracking["fullFrameFrames"] += 1
            else:
                tracking["roiFrames"] += 1
                # Follow the measured face rather than locking a frame-zero box.
                minimum = points.min(axis=0)
                maximum = points.max(axis=0)
                region = _square_face_region(
                    [*minimum, *maximum], width, height,
                )
            # 接續追蹤在臉快速移動時會落後（快速點頭可差到一個嘴寬），停下來後還要幾格才追上。
            moved = False
            if previous is not None:
                (start, _), (end, mouth) = map(_mouth_position, (previous, points))
                moved = np.linalg.norm(end - start) > FAST_STEP * mouth
            previous = points
            if moved or lagging:
                if single is None:
                    single = resources.enter_context(mp.solutions.face_mesh.FaceMesh(
                        **{**options, "static_image_mode": True},
                    ))
                found = _redetected(single, rgb, points, width, height)
                # 這一格找不到臉就先用追蹤的點；已知落後的話，下一格還要再試。
                if found is not None:
                    (tracked, _), (actual, mouth) = map(_mouth_position, (points, found))
                    lagging = np.linalg.norm(actual - tracked) > TRACKER_LAG * mouth
                    if lagging:
                        points = found
                        tracking["redetected"] = tracking.get("redetected", 0) + 1
            yield points


# 轉頭到這個角度開始收嘴，到第二個角度完全閉上（使用者看過對照影片後選的）。
CLOSING_YAW, CLOSED_YAW = 40, 48
# 過了 60 度，追蹤到的臉反而會往正面縮，估出的角度跟著變小；轉回這個角度以內才算真的回來。
RETURNED_YAW = 30


def _still_turned(yaw):
    """閉嘴之後到真的轉回來之前的每一格；影片會循環，所以走兩圈。"""
    turned = np.zeros(len(yaw), dtype=bool)
    closed = False
    for index in [*range(len(yaw))] * 2:
        angle = abs(yaw[index])
        closed = angle >= CLOSED_YAW or (closed and angle > RETURNED_YAW)
        turned[index] = closed
    return turned


def mouth_sample(points, rgb):
    """這一格的左右轉角度（以眼距換算，不受遠近影響），和嘴巴連同嘴角外側的取樣。"""
    eyes = points[263] - points[33]
    span = max(float(np.linalg.norm(eyes)), 1)
    cheeks = (points[234] + points[454]) / 2
    yaw = np.degrees(np.arctan((points[1] - cheeks) @ eyes / span**2 / 1.1))
    axis = points[291] - points[61]
    centre = (points[291] + points[61]) / 2
    u, v = np.meshgrid(np.linspace(-0.55, 0.55, 23), np.linspace(-0.2, 0.2, 9))
    xy = centre + u.reshape(-1, 1) * axis + v.reshape(-1, 1) * [-axis[1], axis[0]]
    x, y = np.rint(xy).astype(int).T
    patch = rgb[y.clip(0, len(rgb)-1), x.clip(0, rgb.shape[1]-1), :3]
    return yaw, patch


# 嘴部明暗分布跟這個人平常的相似度（1 是一模一樣）。43 支正常影片連續三格最低 0.5，手、麥克風、布擋住時多半在 0.3 以下。
BLOCKED_LIKENESS = 0.4
# 嘴角外側皮膚的色調跟平常差多少。只看色調不看亮度；補上明暗分布剛好像嘴唇的東西，例如有紅色橫紋的杯子。
BLOCKED_TINT = 0.1
# 嘴部平常的明暗差（標準差）至少要這麼多，比相似度才有意義。
READABLE_CONTRAST = 3
# 追蹤器鎖錯只有一兩格，真的被擋住不會這麼短。
BLOCKED_FRAMES = 3


def _blocked(patches, facing):
    """哪些格的嘴被擋住。主要比明暗分布而不是顏色：光線變了嘴的結構還在，被擋住就不在了，手跟臉同色也一樣。"""
    # 平常的樣子只看臉朝前的格子，側臉佔多數的影片轉回正面時才不會被當成擋住。
    if facing.sum() < BLOCKED_FRAMES:
        return np.zeros(len(patches), dtype=bool)
    patches = patches.astype(float)
    typical = np.median(patches[facing], axis=0)
    grey, usual = patches.mean(axis=2), typical.mean(axis=1)

    def standard(values):
        values = values - values.mean(axis=-1, keepdims=True)
        # 下限只防除以零：暗或對比低的影片，跟平常一樣時相似度仍要是 1。
        return values / np.maximum(values.std(axis=-1, keepdims=True), 1)

    def tint(values):
        # 取樣是 9 列 23 欄，左右各三欄在嘴角外側。
        beside = values.reshape(*values.shape[:-2], 9, 23, 3)[..., [0, 1, 2, 20, 21, 22], :]
        # 太暗的點看不出色調，分母的下限讓它接近 0；其餘只看比例，變暗不算換了顏色。
        return beside / np.maximum(beside.sum(axis=-1, keepdims=True), 60)

    unlike = (standard(grey) * standard(usual)).mean(axis=1) < BLOCKED_LIKENESS
    # 平常就看不出嘴的明暗，相似度只剩雜訊，改由膚色判斷。
    unlike &= usual.std() >= READABLE_CONTRAST
    unlike |= np.abs(tint(patches) - tint(typical)).sum(axis=-1).mean(axis=(1, 2)) > BLOCKED_TINT
    # 每一格都看包含它的連續三格是不是全中；影片會循環，頭尾相連。
    runs = [np.all([np.roll(unlike, -start - k) for k in range(BLOCKED_FRAMES)], axis=0)
            for start in range(-BLOCKED_FRAMES + 1, 1)]
    return np.any(runs, axis=0)


def mouth_weights(samples):
    """預看危險格，讓嘴先收完，並把循環接縫視為相鄰兩格。"""
    if not samples:
        return []
    yaw, patches = zip(*samples)
    weights = np.clip((CLOSED_YAW - np.abs(yaw)) / (CLOSED_YAW - CLOSING_YAW), 0, 1)
    weights[_still_turned(yaw)] = 0
    blocked = _blocked(np.asarray(patches), np.abs(yaw) < CLOSING_YAW)
    # 物件邊緣會先碰到嘴角，前後多停幾格。
    for offset in range(-7, 8):
        weights[np.roll(blocked, offset)] = 0
    limit = weights.copy()
    for distance in range(1, 5):
        for offset in (-distance, distance):
            limit = np.minimum(limit, np.roll(weights, offset) + distance / 5)
    return np.round(limit, 4).tolist()


def generate_video_lips(video: Path, *, progress=None, warnings: list | None = None):
    """Track every 25 fps frame; a missing face fails the complete operation.

    Advice about the footage is appended to ``warnings``; it never stops the work.
    """
    import mediapipe as mp

    video = Path(video)
    video_hash = sha256_file(video)
    width, height = _video_dimensions(video)
    frames = []
    tracking = {"fullFrameFrames": 0, "roiFrames": 0, "relocations": 0}
    iterator = _rgb_frames(video, width, height)
    latest = {}

    def remembered():
        # The tracker yields each frame's points before pulling the next frame, so
        # the frame kept here is the one those points were measured on.
        for rgb in iterator:
            latest["rgb"] = rgb
            yield rgb

    track, measurements, motion, samples = [], [], [], []
    previous = None
    try:
        measured = _tracked_landmarks(mp, remembered(), width, height, tracking)
        try:
            for index, points in enumerate(measured):
                # Each frame is checked as it is measured, so a bad one fails at once.
                contours_from_landmarks(points, width, height)
                rgb = latest.get("rgb")
                motion.append(index > 0 and _motion_matches(
                    previous, rgb, track[-1], points,
                ))
                previous = rgb
                track.append(points)
                samples.append(mouth_sample(points, rgb))
                measurements.append(measure_inner_creases(points, rgb))
                if progress:
                    progress(index + 1)
        finally:
            measured.close()
    finally:
        close = getattr(iterator, "close", None)
        if close is not None:
            close()
    if warnings is not None:
        warnings.extend(footage_warnings(track, measurements, motion))
    weights = mouth_weights(samples)
    # 整段都不必收嘴就不寫，正常人物的資料跟沒有這個功能時一樣。
    guarded = min(weights, default=1) < 1
    for points, moved, weight in zip(
        refine_inner_track(track, measurements), motion, weights, strict=True,
    ):
        frame = contours_from_landmarks(points, width, height)
        if moved:
            frame["motionFromPrevious"] = True
        if guarded:
            frame["mouthWeight"] = weight
        frames.append(frame)
    if not frames:
        raise ValueError("Video has no decodable frames")
    if sha256_file(video) != video_hash:
        raise ValueError("Video changed while tracking")
    return {
        "schema": "openvman.render.v2",
        "frameRate": FRAME_RATE,
        "frameSize": [width, height],
        "geometrySource": "mediapipe-video",
        "frames": frames,
        "provenance": {
            "videoSha256": video_hash,
            "generator": "openvman.video-lips.v2",
            "implementationSha256": sha256_file(Path(__file__)),
            "detector": _detector_provenance(mp),
            "tracking": tracking,
            "coordinateSpace": "local-180-xy",
            "inputs": ["input-video", "MediaPipe FaceMesh"],
        },
    }


def write_video_lips(output: Path, payload):
    """Publish deterministic compressed bytes only after complete encoding."""
    output = Path(output)
    data = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()
    compressed = gzip.compress(data, mtime=0)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(compressed)
    try:
        temporary.chmod(0o644)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.video.resolve() == args.output.resolve():
        parser.error("Output must not overwrite the input video")
    warnings: list[str] = []
    payload = generate_video_lips(args.video, warnings=warnings)
    write_video_lips(args.output, payload)
    print(json.dumps({
        "schema": payload["schema"],
        "frames": len(payload["frames"]),
        "frameSize": payload["frameSize"],
        "provenance": payload["provenance"],
        "output": str(args.output),
        "warnings": warnings,
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
