"""Finds the face in a photo and refuses photos that cannot become a character."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageOps

from . import files

SMALLEST_FACE = 120          # pixels between the ears; below that the mouth is a few pixels high
LARGEST_SIDE = 2560


class UnsuitablePhoto(ValueError):
    """The photo itself is the problem; the message is meant for the person who chose it."""


@dataclass
class Portrait:
    image: Image.Image
    landmarks: np.ndarray              # (478, 2) pixels of the photo
    crop: tuple[int, int, int, int]    # x, y, width, height of the part the face is fitted in

    @property
    def face(self) -> Image.Image:
        x, y, width, height = self.crop
        return self.image.crop((x, y, x + width, y + height))


def crop_around(landmarks, size):
    """A 4:5 window around the face, inside the photo, with room for the hair."""
    width, height = size
    wide = min(width, int(np.ptp(landmarks[:, 0]) * 1.9)) // 4 * 4
    high = wide * 5 // 4
    if high > height:
        high = height // 5 * 5
        wide = high * 4 // 5
    middle = (landmarks.min(0) + landmarks.max(0)) / 2
    x = int(np.clip(middle[0] - wide / 2, 0, width - wide))
    y = int(np.clip(middle[1] - high * 0.52, 0, height - high))
    return x, y, wide, high


def detect(image: Image.Image):
    """MediaPipe's face landmarks in pixels, one array per face, and how open the mouth of the first one is."""
    import mediapipe as mp
    from mediapipe.tasks.python import BaseOptions, vision

    options = vision.FaceLandmarkerOptions(
        base_options=BaseOptions(model_asset_path=str(files.get("face"))), output_face_blendshapes=True, num_faces=2)
    with vision.FaceLandmarker.create_from_options(options) as landmarker:
        found = landmarker.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=np.asarray(image)))
    faces = [np.array([(p.x * image.width, p.y * image.height) for p in face]) for face in found.face_landmarks]
    shapes = {c.category_name: c.score for c in found.face_blendshapes[0]} if faces else {}
    return faces, shapes.get("jawOpen", 0.0)


def read(source) -> Portrait:
    image = ImageOps.exif_transpose(Image.open(source)).convert("RGB")
    if max(image.size) > LARGEST_SIDE:
        image.thumbnail((LARGEST_SIDE, LARGEST_SIDE), Image.LANCZOS)
    faces, jaw = detect(image)
    if not faces:
        raise UnsuitablePhoto("照片裡找不到臉，請換一張臉部清楚的正面照")
    if len(faces) > 1:
        raise UnsuitablePhoto("照片裡不只一張臉，請換一張只有一個人的照片")
    if np.ptp(faces[0][:, 0]) < SMALLEST_FACE:
        raise UnsuitablePhoto(f"臉太小（寬不到 {SMALLEST_FACE} 像素），請換一張臉更大或更清楚的照片")
    if jaw > 0.25:
        raise UnsuitablePhoto("照片裡的嘴是張開的，請換一張閉嘴、表情自然的照片")
    return Portrait(image, faces[0], crop_around(faces[0], image.size))
