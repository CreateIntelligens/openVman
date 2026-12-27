"""Measured geometry validation, reproducibility and source independence."""

import gzip
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from pipeline import video_lips


@pytest.fixture
def landmarks():
    values = np.zeros((468, 2), dtype=float)
    angle = np.arange(20) * np.pi / 10 + np.pi
    values[list(video_lips.OUTER_LIP)] = np.column_stack([
        160 + 30 * np.cos(angle), 120 - 10 * np.sin(angle),
    ])
    values[list(video_lips.INNER_LIP)] = np.column_stack([
        160 + 25 * np.cos(angle), 120 - 4 * np.sin(angle),
    ])
    # Outer eye corners about twice the mouth width apart, above it.
    values[list(video_lips.OUTER_EYE_CORNERS)] = [[100, 60], [220, 60]]
    return values


def test_contours_preserve_fractional_positions_and_square_bounds(landmarks):
    landmarks += 0.123456789
    frame = video_lips.contours_from_landmarks(landmarks, 320, 240)
    left, top, right, bottom = frame["region"]
    assert right - left == pytest.approx(bottom - top)
    assert len(frame["outer"]) == len(frame["inner"]) == 40
    restored = np.array(frame["outer"]).reshape(20, 2)
    restored = restored * (right - left) / 180 + [left, top]
    np.testing.assert_allclose(restored, landmarks[list(video_lips.OUTER_LIP)])
    assert not np.equal(np.floor(restored), restored).all()
    # The lips, one face-scale number and the face around the mouth leave the tracker.
    assert set(frame) == {"region", "outer", "inner", "eyeSpan", "face"}
    assert len(frame["face"]) == 2 * video_lips.FACE_POINTS


@pytest.mark.parametrize("shape", [(0, 2), (468, 3), (415, 2), (936,)])
def test_bad_landmark_layout_is_rejected(shape):
    with pytest.raises(ValueError):
        video_lips.contours_from_landmarks(np.zeros(shape), 320, 240)


@pytest.mark.parametrize("bad", [np.nan, np.inf, -np.inf])
def test_nonfinite_landmarks_are_rejected(landmarks, bad):
    landmarks[61, 0] = bad
    with pytest.raises(ValueError):
        video_lips.contours_from_landmarks(landmarks, 320, 240)


def test_degenerate_mouth_is_rejected(landmarks):
    landmarks[291] = landmarks[61]
    with pytest.raises(ValueError, match="Degenerate"):
        video_lips.contours_from_landmarks(landmarks, 320, 240)


def test_edge_crop_remains_square_and_inside_video(landmarks):
    landmarks[:, 0] -= 120
    frame = video_lips.contours_from_landmarks(landmarks, 320, 240)
    left, top, right, bottom = frame["region"]
    assert left == 0
    assert 0 <= top < bottom <= 240
    assert right - left == pytest.approx(bottom - top)


def test_alpha_flattening_uses_neutral_background_and_preserves_opaque_pixels():
    pixels = np.array([[
        [255, 0, 33, 0], [20, 100, 240, 255], [255, 255, 255, 128],
    ]], dtype=np.uint8)
    result = video_lips._flatten_rgba(pixels)
    assert result.tolist() == [[[128, 128, 128], [20, 100, 240], [192, 192, 192]]]


def test_alpha_webm_forces_decoder_before_input_and_feeds_flattened_rgb(monkeypatch):
    monkeypatch.setattr(video_lips, "_video_stream", lambda *args: {
        "codec_name": "vp9", "tags": {"alpha_mode": "1"},
    })

    class Process:
        def __init__(self, command, **kwargs):
            assert command.index("libvpx-vp9") < command.index("-i")
            assert command[command.index("-pix_fmt") + 1] == "rgba"
            self.stdout = io.BytesIO(bytes([255, 0, 10, 0, 20, 100, 240, 255]))

        def wait(self):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(video_lips.subprocess, "Popen", Process)
    actual = list(video_lips._rgb_frames(Path("alpha.webm"), 2, 1))
    assert len(actual) == 1
    assert actual[0].tolist() == [[[128, 128, 128], [20, 100, 240]]]


def test_gzip_encoding_is_deterministic_and_failed_encoding_preserves_previous(tmp_path):
    output = tmp_path / "render_data.json.gz"
    payload = {"schema": "openvman.render.v2", "frames": [0.123456789]}
    video_lips.write_video_lips(output, payload)
    before = output.read_bytes()
    video_lips.write_video_lips(output, payload)
    assert output.read_bytes() == before
    assert json.loads(gzip.decompress(before)) == payload
    with pytest.raises(ValueError):
        video_lips.write_video_lips(output, {"frames": [float("nan")]})
    assert output.read_bytes() == before


def test_sidecar_permissions_are_readable_by_other_service_users(tmp_path):
    output = tmp_path / "render_data.json.gz"
    video_lips.write_video_lips(output, {"schema": "openvman.render.v2"})
    assert output.stat().st_mode & 0o777 == 0o644
    output.chmod(0o600)
    video_lips.write_video_lips(output, {"schema": "openvman.render.v2"})
    assert output.stat().st_mode & 0o777 == 0o644


def _roi_detector_fixture(*, local_face=True, detected_face=True):
    events = []
    normalized = np.tile([0.25, 0.75], (468, 1))
    normalized[1] = [0.2, 0.3]
    normalized[2] = [0.8, 0.7]
    points = [SimpleNamespace(x=x, y=y) for x, y in normalized]

    class Mesh:
        count = 0

        def __init__(self, **options):
            self.name = "full" if self.count == 0 else "local"
            Mesh.count += 1

        def __enter__(self):
            events.append(("enter", self.name))
            return self

        def __exit__(self, *args):
            events.append(("close", self.name))

        def process(self, rgb):
            events.append(("process", self.name, rgb.shape[:2]))
            faces = [SimpleNamespace(landmark=points)]
            if self.name == "full" or not local_face:
                faces = []
            return SimpleNamespace(multi_face_landmarks=faces)

    class LongRange:
        def __init__(self, **options):
            assert options["model_selection"] == 1

        def __enter__(self):
            events.append(("enter", "long"))
            return self

        def __exit__(self, *args):
            events.append(("close", "long"))

        def process(self, rgb):
            rect = SimpleNamespace(xmin=0.4, ymin=0.2, width=0.2, height=0.3)
            face = SimpleNamespace(location_data=SimpleNamespace(
                relative_bounding_box=rect,
            ))
            return SimpleNamespace(detections=[face] if detected_face else [])

    mp = SimpleNamespace(solutions=SimpleNamespace(
        face_mesh=SimpleNamespace(FaceMesh=Mesh),
        face_detection=SimpleNamespace(FaceDetection=LongRange),
    ))
    return mp, events


def test_long_range_roi_restores_original_xy_and_closes_all_graphs():
    mp, events = _roi_detector_fixture()
    tracking = {"fullFrameFrames": 0, "roiFrames": 0, "relocations": 0}
    frames = iter([np.zeros((240, 320, 3), np.uint8)])
    points = list(video_lips._tracked_landmarks(mp, frames, 320, 240, tracking))
    # Normalized box [0.4,0.2,0.2,0.3] -> [128,48,192,120], with
    # an independently padded 108-square ROI starting at [106,30].
    np.testing.assert_allclose(points[0][0], [133, 111])
    assert ("process", "local", (108, 108)) in events
    assert tracking == {"fullFrameFrames": 0, "roiFrames": 1, "relocations": 1}
    assert events[-3:] == [("close", "local"), ("close", "long"), ("close", "full")]


@pytest.mark.parametrize("local_face,detected_face", [(False, True), (True, False)])
def test_roi_failure_stays_fail_closed_and_releases_all_graphs(
    local_face, detected_face,
):
    mp, events = _roi_detector_fixture(
        local_face=local_face, detected_face=detected_face,
    )
    tracking = {"fullFrameFrames": 0, "roiFrames": 0, "relocations": 0}
    frames = iter([np.zeros((240, 320, 3), np.uint8)])
    with pytest.raises(ValueError):
        list(video_lips._tracked_landmarks(mp, frames, 320, 240, tracking))
    assert events[-3:] == [("close", "local"), ("close", "long"), ("close", "full")]
    assert tracking["roiFrames"] == 0


def test_generator_reads_only_video_detector_and_own_implementation(
    tmp_path, monkeypatch, landmarks,
):
    video = tmp_path / "01.webm"
    video.write_bytes(b"own-video")
    normalized = [
        SimpleNamespace(x=point[0] / 320, y=point[1] / 240)
        for point in landmarks
    ]

    class Detector:
        def __init__(self, **options):
            assert options["refine_landmarks"] is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def process(self, rgb):
            return SimpleNamespace(multi_face_landmarks=[
                SimpleNamespace(landmark=normalized),
            ])

    mp = SimpleNamespace(solutions=SimpleNamespace(
        face_mesh=SimpleNamespace(FaceMesh=Detector),
    ))
    monkeypatch.setitem(sys.modules, "mediapipe", mp)
    monkeypatch.setattr(video_lips, "_video_dimensions", lambda *args: (320, 240))
    monkeypatch.setattr(video_lips, "_rgb_frames", lambda *args: iter([
        np.zeros((240, 320, 3), dtype=np.uint8),
    ]))
    monkeypatch.setattr(video_lips, "_detector_provenance", lambda mp: {"package": "mediapipe"})
    payload = video_lips.generate_video_lips(video)
    assert payload["schema"] == "openvman.render.v2"
    assert payload["geometrySource"] == "mediapipe-video"
    assert len(payload["frames"]) == 1
    assert payload["provenance"]["videoSha256"] == video_lips.sha256_file(video)
    assert payload["provenance"]["inputs"] == ["input-video", "MediaPipe FaceMesh"]
    assert "template" not in payload


def test_lips_on_the_crop_edge_stay_within_the_local_range(landmarks):
    # A lip on the video's edge sits exactly on the crop boundary; scaling it back
    # must not round past 180, which the backend rejects.
    for step in range(40):
        values = landmarks.copy()
        values[:, 0] *= 1 + step * 0.0137
        values[:, 0] += 320 - values[list(video_lips.OUTER_LIP), 0].max()
        frame = video_lips.contours_from_landmarks(values, 320, 240)
        for name in ("outer", "inner"):
            assert all(0 <= value <= video_lips.LOCAL_SIZE for value in frame[name]), (step, name)


def test_eye_span_is_reported_in_the_same_local_units(landmarks):
    frame = video_lips.contours_from_landmarks(landmarks, 320, 240)
    side = frame["region"][2] - frame["region"][0]
    assert frame["eyeSpan"] == pytest.approx(120 * video_lips.LOCAL_SIZE / side)


def _mouth_frame(landmarks, inside):
    """Skin, lip-red inside the fixture's outer ellipse, `inside` within the inner one."""
    ys, xs = np.mgrid[0:240, 0:320] + 0.5
    frame = np.empty((240, 320, 3), np.uint8)
    frame[:] = (230, 190, 170)
    frame[((xs - 160) / 30) ** 2 + ((ys - 120) / 10) ** 2 < 1] = (200, 90, 90)
    inside(frame, ((xs - 160) / 25) ** 2 + ((ys - 120) / 4) ** 2 < 1)
    return frame


def test_shut_lips_drawn_open_by_the_tracker_meet_on_their_crease(landmarks):
    # A full, smiling mouth that is shut: lip all the way through, one thin crease.
    def crease(frame, _inner):
        frame[121:123, 135:186] = (110, 50, 50)

    refined = video_lips.refine_inner_lips(landmarks, _mouth_frame(landmarks, crease))
    inner = refined[list(video_lips.INNER_LIP)]
    for upper, lower in video_lips.INNER_PAIRS:
        assert np.allclose(inner[upper], inner[lower])
    assert abs(inner[5][1] - 122) < 1
    # Corners and everything else stay as measured.
    assert np.allclose(inner[[0, 10]], landmarks[list(video_lips.INNER_LIP)][[0, 10]])
    unchanged = np.ones(len(landmarks), bool)
    unchanged[list(video_lips.INNER_LIP)] = False
    assert np.array_equal(refined[unchanged], landmarks[unchanged])


@pytest.mark.parametrize("colour", [(240, 235, 225), (40, 20, 20)], ids=["teeth", "dark"])
def test_a_mouth_showing_teeth_or_its_inside_keeps_the_measured_line(landmarks, colour):
    def opening(frame, inner):
        frame[inner] = colour

    refined = video_lips.refine_inner_lips(landmarks, _mouth_frame(landmarks, opening))
    assert np.array_equal(refined, landmarks)


def test_teeth_in_warm_light_are_an_opening_right_across_the_mouth(landmarks):
    # Warm teeth keep more than half the lips' redness on one side of the mouth, less on the other.
    def warm_teeth(frame, inner):
        columns = np.arange(frame.shape[1])[None, :]
        frame[inner & (columns < 165)] = (225, 165, 150)
        frame[inner & (columns >= 165)] = (225, 150, 140)

    frame = _mouth_frame(landmarks, warm_teeth)
    assert video_lips.measure_inner_creases(landmarks, frame)[0] == len(video_lips.INNER_PAIRS)
    assert np.array_equal(video_lips.refine_inner_lips(landmarks, frame), landmarks)


def test_without_a_frame_the_measured_line_is_kept(landmarks):
    assert np.array_equal(video_lips.refine_inner_lips(landmarks, None), landmarks)


def test_a_clip_holds_its_shut_line_still_and_ignores_one_flickering_frame(landmarks):
    def crease(frame, _inner):
        frame[121:123, 135:186] = (110, 50, 50)

    def teeth(frame, inner):
        frame[inner] = (240, 235, 225)

    shut, open_ = _mouth_frame(landmarks, crease), _mouth_frame(landmarks, teeth)
    clip = [shut, shut, shut, open_, shut, shut, shut]
    track = [landmarks.copy() for _ in clip]
    refined = video_lips.refine_inner_track(
        track, [video_lips.measure_inner_creases(points, rgb) for points, rgb in zip(track, clip)],
    )
    inner = [points[list(video_lips.INNER_LIP)] for points in refined]
    # The lone open frame is outvoted by its neighbours and closes with them.
    for frame in inner:
        for upper, lower in video_lips.INNER_PAIRS:
            assert np.allclose(frame[upper], frame[lower])
    assert max(abs(frame[5][1] - inner[0][5][1]) for frame in inner) < 0.2


def test_a_clip_that_stays_open_keeps_every_measured_frame(landmarks):
    def teeth(frame, inner):
        frame[inner] = (240, 235, 225)

    clip = [_mouth_frame(landmarks, teeth)] * 5
    track = [landmarks.copy() for _ in clip]
    refined = video_lips.refine_inner_track(
        track, [video_lips.measure_inner_creases(points, rgb) for points, rgb in zip(track, clip)],
    )
    assert all(np.array_equal(points, landmarks) for points in refined)


def test_a_clip_mostly_showing_teeth_is_left_as_measured(landmarks):
    def crease(frame, _inner):
        frame[121:123, 135:186] = (110, 50, 50)

    def teeth(frame, inner):
        frame[inner] = (240, 235, 225)

    shut, open_ = _mouth_frame(landmarks, crease), _mouth_frame(landmarks, teeth)
    clip = [open_] * 8 + [shut] * 3 + [open_] * 4
    track = [landmarks.copy() for _ in clip]
    refined = video_lips.refine_inner_track(
        track, [video_lips.measure_inner_creases(points, rgb) for points, rgb in zip(track, clip)],
    )
    assert all(np.array_equal(points, landmarks) for points in refined)


def test_each_frame_is_read_against_its_own_points(tmp_path, monkeypatch, landmarks):
    # The tracker pulls frames lazily; every measurement must see the frame its
    # points came from, not the first or the next one.
    video = tmp_path / "01.webm"
    video.write_bytes(b"own-video")
    normalized = [SimpleNamespace(x=p[0] / 320, y=p[1] / 240) for p in landmarks]

    class Detector:
        def __init__(self, **options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def process(self, rgb):
            return SimpleNamespace(multi_face_landmarks=[SimpleNamespace(landmark=normalized)])

    frames = [np.full((240, 320, 3), index * 10, dtype=np.uint8) for index in range(5)]
    seen = []
    measure = video_lips.measure_inner_creases

    def recording(points, rgb):
        seen.append(int(rgb[0, 0, 0]))
        return measure(points, rgb)

    monkeypatch.setitem(sys.modules, "mediapipe", SimpleNamespace(
        solutions=SimpleNamespace(face_mesh=SimpleNamespace(FaceMesh=Detector))))
    monkeypatch.setattr(video_lips, "_video_dimensions", lambda *args: (320, 240))
    monkeypatch.setattr(video_lips, "_rgb_frames", lambda *args: iter(frames))
    monkeypatch.setattr(video_lips, "_detector_provenance", lambda mp: {"package": "mediapipe"})
    monkeypatch.setattr(video_lips, "measure_inner_creases", recording)
    payload = video_lips.generate_video_lips(video)
    assert len(payload["frames"]) == 5
    assert seen == [0, 10, 20, 30, 40]


def test_teeth_in_grey_footage_still_read_as_open(landmarks):
    # No lip red to compare against: teeth are told apart by being brighter.
    ys, xs = np.mgrid[0:240, 0:320] + 0.5
    frame = np.empty((240, 320, 3), np.uint8)
    frame[:] = (190, 190, 190)
    frame[((xs - 160) / 30) ** 2 + ((ys - 120) / 10) ** 2 < 1] = (140, 140, 140)
    frame[((xs - 160) / 25) ** 2 + ((ys - 120) / 4) ** 2 < 1] = (240, 240, 240)
    opened, _ = video_lips.measure_inner_creases(landmarks, frame)
    assert opened >= video_lips.OPEN_PAIRS
    assert np.array_equal(video_lips.refine_inner_lips(landmarks, frame), landmarks)


def _footage(landmarks, *, scale=1.0, nose=160, opened=(0,)):
    points = landmarks.copy()
    points[[*video_lips.FACE_SIDES, video_lips.NOSE_TIP]] = [[90, 100], [230, 100], [nose, 100]]
    count = 20
    offsets = np.full((len(video_lips.INNER_PAIRS), 2), np.nan)
    return (
        [points * scale] * count,
        [(9 if index in opened else 0, offsets) for index in range(count)],
    )


def test_good_footage_draws_no_warning(landmarks):
    assert video_lips.footage_warnings(*_footage(landmarks)) == []
    assert video_lips.footage_warnings([], []) == []


@pytest.mark.parametrize("change, said", [
    ({"scale": 0.5}, "30 像素"),
    ({"nose": 205}, "側向"),
    ({"opened": range(20)}, "整段"),
    ({"opened": range(5)}, "25%"),
])
def test_each_footage_problem_is_named_on_its_own(landmarks, change, said):
    (warning,) = video_lips.footage_warnings(*_footage(landmarks, **change))
    assert said in warning


def _mouth_picture():
    """皮膚上一張有唇縫的嘴，明暗分布跟真的嘴一樣有高有低。"""
    rgb = np.full((240, 320, 3), [205, 160, 140], dtype=np.uint8)
    rgb[110:130, 125:195] = [170, 85, 85]
    rgb[118:122, 130:190] = [70, 30, 30]
    return rgb


def _guarded(landmarks, pictures):
    return video_lips.mouth_weights([
        video_lips.mouth_sample(landmarks, picture) for picture in pictures
    ])


@pytest.fixture
def facing(landmarks):
    landmarks[[1, 234, 454]] = [[160, 90], [60, 90], [260, 90]]
    return landmarks


@pytest.mark.parametrize("cover", ["flat", "mesh", "print", "red band"])
def test_a_covered_mouth_closes_before_it_is_touched(facing, cover):
    """單色、金屬網、印字的東西，和剛好像嘴唇的紅色橫紋，都不能把嘴畫在上面。"""
    clear = _mouth_picture()
    blocked = clear.copy()
    area = blocked[95:145, 100:220]
    rows, columns = np.indices(area.shape[:2])
    area[:] = {
        "flat": np.full(area.shape, 200),
        "mesh": np.where(((rows // 3 + columns // 3) % 2)[..., None], 170, 60),
        "print": np.where((columns // 4 % 3 == 0)[..., None], 40, 235),
        "red band": np.where((np.abs(rows - 25) < 8)[..., None], [170, 40, 50], [245, 245, 242]),
    }[cover]
    # 遮擋跨過循環接縫：最後兩格和開頭兩格。
    weights = _guarded(facing, [blocked] * 2 + [clear] * 36 + [blocked] * 2)
    assert weights[0] == weights[8] == weights[-9] == 0
    assert weights[18] == 1
    assert max(abs(np.diff(weights + weights[:1]))) <= 0.2 + 1e-9


def test_ordinary_changes_do_not_close_the_mouth(facing):
    clear = _mouth_picture()
    brighter = np.clip(clear * 1.2, 0, 255).astype(np.uint8)
    dimmer = (clear * 0.6).astype(np.uint8)
    opened = clear.copy()
    opened[116:128, 135:185] = [60, 20, 20]
    pictures = [clear] * 20 + [brighter] * 6 + [dimmer] * 6 + [opened] * 6
    assert _guarded(facing, pictures) == [1] * len(pictures)


@pytest.mark.parametrize("contrast", [0.25, 0.1, 0.02])
def test_dark_or_flat_footage_keeps_its_mouth(facing, contrast):
    """對比很低的影片，每格都跟平常一樣，不能整段被當成擋住。"""
    noise = np.random.default_rng(1).normal(0, 1, (24, 240, 320, 1))
    pictures = np.clip(60 + (_mouth_picture() - 150.0) * contrast + noise, 0, 255).astype(np.uint8)
    assert _guarded(facing, pictures) == [1] * 24


def test_a_drop_in_exposure_is_not_an_occlusion(facing):
    clear = _mouth_picture()
    darker = (clear * 0.35).astype(np.uint8)
    assert _guarded(facing, [clear] * 20 + [darker] * 8) == [1] * 28


def test_a_clip_mostly_in_profile_speaks_again_when_facing_forward(facing):
    front = video_lips.mouth_sample(facing, _mouth_picture())[1]
    side = np.random.default_rng(2).integers(0, 255, front.shape, dtype=np.uint8)
    weights = video_lips.mouth_weights([(0, front)] * 30 + [(55, side)] * 60)
    assert weights[15] == 1
    assert weights[60] == 0


def test_one_wrongly_tracked_frame_is_not_an_occlusion(facing):
    clear = _mouth_picture()
    assert _guarded(facing, [clear * 0 + 90] * 2 + [clear] * 20) == [1] * 22


def _turned(degrees):
    patch = video_lips.mouth_sample(np.zeros((468, 2)) + np.arange(468)[:, None], _mouth_picture())[1]
    return video_lips.mouth_weights([(angle, patch) for angle in degrees])


def test_the_mouth_closes_with_the_turn_and_stays_closed_until_the_head_is_back():
    assert _turned([0, 20, 39, -39] * 3) == [1] * 12
    turn = [*range(0, 61, 2), *range(60, -1, -2)] + [0] * 6
    weights = _turned(turn)
    assert all(weight == 0 for angle, weight in zip(turn, weights) if angle >= video_lips.CLOSED_YAW)
    assert weights[0] == weights[-1] == 1
    # 過了 60 度估出的角度會倒退；還沒真的轉回來，嘴不能又張開。
    deeper = [*range(0, 61, 2), 55, 48, 42, 36, 36, 42, 48, 55, *range(60, -1, -2)] + [0] * 6
    closed = _turned(deeper)[30:40]
    assert closed == [0] * 10


def test_ordinary_footage_gets_no_weights(tmp_path, monkeypatch, facing):
    video = tmp_path / "clip.webm"
    video.write_bytes(b"synthetic")
    pictures = [_mouth_picture()] * 12
    monkeypatch.setitem(sys.modules, "mediapipe", SimpleNamespace())
    monkeypatch.setattr(video_lips, "_video_dimensions", lambda path: (320, 240))
    monkeypatch.setattr(video_lips, "_rgb_frames", lambda *args: iter(pictures))
    monkeypatch.setattr(video_lips, "_tracked_landmarks", lambda mp, frames, *args: (facing for _ in frames))
    monkeypatch.setattr(video_lips, "_detector_provenance", lambda mp: {})
    assert not any("mouthWeight" in frame for frame in video_lips.generate_video_lips(video)["frames"])
    pictures[4:8] = [_mouth_picture() * 0 + 90] * 4
    assert all("mouthWeight" in frame for frame in video_lips.generate_video_lips(video)["frames"])


def test_motion_requires_matching_pixels(landmarks):
    rgb = np.full((240, 320, 3), 180, dtype=np.uint8)
    rgb[114:126, 130:190] = 40
    moved = landmarks + [0, 32]
    shifted = np.roll(rgb, 32, axis=0)
    matches = video_lips._motion_matches
    assert matches(rgb, shifted, landmarks, moved)
    assert matches(shifted, rgb, moved, landmarks)
    assert not matches(rgb, rgb, moved, landmarks)
    assert not matches(rgb, rgb, landmarks, moved)


def test_short_turn_and_fast_motion_have_times(landmarks):
    track, measurements = _footage(landmarks)
    turned, _ = _footage(landmarks, nose=205)
    track[5:10] = turned[:5]
    track[15] = track[15] + [10, 0]
    turn, motion = video_lips.footage_warnings(track, measurements)
    assert "0.2 秒" in turn and "轉頭" in turn
    assert "0.6 秒" in motion and "太快" in motion
    track[6:10] = track[:4]
    track[15] = track[0]
    assert video_lips.footage_warnings(track, measurements) == []


def test_generated_motion_distinguishes_chin_lock_from_return(
    tmp_path, monkeypatch, landmarks,
):
    video = tmp_path / "clip.webm"
    video.write_bytes(b"synthetic")
    rgb = np.full((240, 320, 3), 180, dtype=np.uint8)
    rgb[114:126, 130:190] = 40
    images = [rgb] * 18
    images[8:10] = [np.roll(rgb, 32, axis=0)] * 2
    shifted = landmarks + [0, 32]

    def track(mp, iterator, *args):
        for index, _ in enumerate(iterator):
            yield shifted if index in (0, 1, 8, 9) else landmarks

    monkeypatch.setitem(sys.modules, "mediapipe", SimpleNamespace())
    monkeypatch.setattr(video_lips, "_video_dimensions", lambda path: (320, 240))
    monkeypatch.setattr(video_lips, "_rgb_frames", lambda *args: iter(images))
    monkeypatch.setattr(video_lips, "_tracked_landmarks", track)
    monkeypatch.setattr(video_lips, "_detector_provenance", lambda mp: {})
    warnings = []
    frames = video_lips.generate_video_lips(video, warnings=warnings)["frames"]
    assert [
        i for i, frame in enumerate(frames) if frame.get("motionFromPrevious")
    ] == [8, 10]
    assert any("0.3 秒" in warning for warning in warnings)


@pytest.mark.parametrize("single_finds_face", [True, False])
def test_fast_motion_is_measured_without_the_lagging_tracker(landmarks, single_finds_face):
    """接續追蹤每格只追上一半的距離；快速移動的那幾格要改用單張偵測。"""
    height, width = 240, 320
    truth = [0] * 5 + [40, 40] + [0] * 5
    images = [np.full((height, width, 3), 180 + step % 7, np.uint8) for step in truth]
    modes = []

    class Mesh:
        def __init__(self, **options):
            self.single = options["static_image_mode"]
            self.position, self.index = 0.0, 0
            modes.append(self.single)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def process(self, rgb):
            if self.single:
                # 裁切過的畫面：從位址算回左上角，才能回報裁切座標裡的位置。
                index = next(i for i, image in enumerate(images) if image is current[0])
                if not single_finds_face:
                    return SimpleNamespace(multi_face_landmarks=None)
                points = (landmarks + [0, truth[index]] - crop[0]) / [rgb.shape[1], rgb.shape[0]]
            else:
                self.position += (truth[self.index] - self.position) / 2
                self.index += 1
                points = (landmarks + [0, self.position]) / [width, height]
            return SimpleNamespace(multi_face_landmarks=[SimpleNamespace(
                landmark=[SimpleNamespace(x=x, y=y) for x, y in points],
            )])

    current, crop = [None], [None]

    def feed():
        for image in images:
            current[0] = image
            yield image

    region = video_lips._square_face_region

    def remembered_region(bounds, *size):
        found = region(bounds, *size)
        crop[0] = np.array(found[:2])
        return found

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(video_lips, "_square_face_region", remembered_region)
        tracking = {"fullFrameFrames": 0, "roiFrames": 0, "relocations": 0}
        mp = SimpleNamespace(solutions=SimpleNamespace(
            face_mesh=SimpleNamespace(FaceMesh=Mesh), face_detection=None,
        ))
        tracked = list(video_lips._tracked_landmarks(mp, feed(), width, height, tracking))
    error = [abs((points - landmarks)[:, 1].mean() - step) for points, step in zip(tracked, truth)]
    assert modes == [False, True]
    if single_finds_face:
        # 剩下的落差都在「兩種偵測本來就有的誤差」以內。
        mouth = np.linalg.norm(landmarks[291] - landmarks[61])
        assert max(error) <= video_lips.TRACKER_LAG * mouth
        assert tracking["redetected"] >= 3
    else:
        assert max(error) > 10  # 找不到臉就沿用原本的追蹤，不中止
        assert "redetected" not in tracking


def test_a_still_face_never_starts_the_second_detector(landmarks):
    modes = []

    class Mesh:
        def __init__(self, **options):
            modes.append(options["static_image_mode"])

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def process(self, rgb):
            face = SimpleNamespace(landmark=[
                SimpleNamespace(x=x, y=y) for x, y in landmarks / [320, 240]
            ])
            return SimpleNamespace(multi_face_landmarks=[face])

    mp = SimpleNamespace(solutions=SimpleNamespace(
        face_mesh=SimpleNamespace(FaceMesh=Mesh), face_detection=None,
    ))
    tracking = {"fullFrameFrames": 0, "roiFrames": 0, "relocations": 0}
    frames = iter([np.zeros((240, 320, 3), np.uint8)] * 4)
    points = list(video_lips._tracked_landmarks(mp, frames, 320, 240, tracking))
    np.testing.assert_allclose(points, [landmarks] * 4)
    assert modes == [False]
