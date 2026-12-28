"""Everything that is downloaded: fixed versions, checked against their SHA-256, kept in one folder.

Nothing here is part of the repository or the image. A file that is there and right is not fetched again, so
the container needs no network once `python -m pipeline fetch` has run.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

GNM_COMMIT = "69a73d4e70c0daacdb2af9e71cc8e52260868781"
_HF = "https://huggingface.co/google/{repo}/resolve/{revision}/{path}"
_MEDIAPIPE = "https://storage.googleapis.com/mediapipe-models/"
_SAMPLES = (
    f"https://raw.githubusercontent.com/google/GNM/{GNM_COMMIT}/gnm/prediction/fitter/sample_data/video/"
)
_GLR = {"repo": "glr-v4", "revision": "e7139c988ea7c1c6f0fc481fc0a5d7198f0f217a"}
_GMR = {"repo": "gmr-v4", "revision": "d035e2875e132e7b82924862c5e05974b041364c"}
_GNM = {"repo": "gnm-v4", "revision": "8d61589a34a9d2edbaf29a36bf280421f3aab632"}


@dataclass(frozen=True)
class Download:
    path: str          # inside the models folder; below gnm/ it is where Google's package looks
    url: str
    sha256: str


FILES = {
    "head": Download("gnm_openxr_head.npz", _HF.format(**_GNM, path="v4_0/gnm_openxr_head.npz"),
                     "92b12b276fa9612c529ff58ff68847691ba31ec3551f498f8f7e32a5dc544229"),
    "fit_head": Download("gnm/models/v4_0/gnm_head.npz", _HF.format(**_GNM, path="v4_0/gnm_head.npz"),
                         "89bfb586614cf9baf7afbbe552877d6e96ea9d1877117fb8d01ebca0b0a2fc44"),
    "landmarks_info": Download("gnm/prediction/v4_0/landmarks/head/vit_large/metadata.json",
                               _HF.format(**_GLR, path="v4_0/tflite/glr_head_large/metadata.json"),
                               "6e3426d4e9d84eeef0fc6fd29b00ed01ce7ea57d7da85e729a00c16bf41102b2"),
    "landmarks": Download("gnm/prediction/v4_0/landmarks/head/vit_large/model.tflite",
                          _HF.format(**_GLR, path="v4_0/tflite/glr_head_large/model.tflite"),
                          "78a9d416fa61f290d0c1a22be8a60626e0b6ce4befab048b8f8ba0e5039459cc"),
    "mesh_info": Download("gnm/prediction/v4_0/gmr/head/vit_large/metadata.json",
                          _HF.format(**_GMR, path="v4_0/tflite/gmr_head/metadata.json"),
                          "2f5a27643cbf29a6d534668f2228aa8b86e2d701e61c9c78d19225025dad15e8"),
    "mesh": Download("gnm/prediction/v4_0/gmr/head/vit_large/model.tflite",
                     _HF.format(**_GMR, path="v4_0/tflite/gmr_head/model.tflite"),
                     "6ad55f8ce0404940b7ac1da758ec7a663f7b433de20f6d3146c41506ddf7e877"),
    "face": Download("face_landmarker.task",
                     _MEDIAPIPE + "face_landmarker/face_landmarker/float16/1/face_landmarker.task",
                     "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff"),
    "person": Download("selfie_multiclass_256x256.tflite",
                       _MEDIAPIPE + "image_segmenter/selfie_multiclass_256x256/float32/1/selfie_multiclass_256x256.tflite",
                       "c6748b1253a99067ef71f7e26ca71096cd449baefa8f101900ea23016507e0e0"),
    # Four people who do not exist, made with Google Veo (sample_data/README.md there; Apache 2.0). Their teeth are lent.
    "clip1": Download("clips/set_01.mp4", _SAMPLES + "set_01/clip_01.mp4",
                      "d956a3e23cd7ead4bb032182ff119a0dbf415ed803c93e6246f96b3c85bcc9e3"),
    "clip2": Download("clips/set_02.mp4", _SAMPLES + "set_02/clip_01.mp4",
                      "69db0a093568a01890af4e23d10c3853a9cd1d22f852ec1437dd6a094f2a48b7"),
    "clip3": Download("clips/set_03.mp4", _SAMPLES + "set_03/clip_01.mp4",
                      "de9e5a2e562ea67d542d807e345967a6355f0b3bb501c1a22353d946722c59c5"),
    "clip4": Download("clips/set_04.mp4", _SAMPLES + "set_04/clip_01.mp4",
                      "048f054b804fb68205739d21621ea324876a7bc59ee4731bbce05717edaf3940"),
}


def folder() -> Path:
    return Path(os.environ.get("GNM_MODELS_DIR", "/models"))


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def get(name: str) -> Path:
    """The file, which has to be there already."""
    path = folder() / FILES[name].path
    if not path.is_file():
        raise FileNotFoundError(f"{path} is missing; run `python -m pipeline fetch` once with a network")
    return path


def fetch(name: str, opener=urllib.request.urlopen) -> bool:
    """Download one file unless the right one is there; True if it was downloaded."""
    item = FILES[name]
    path = folder() / item.path
    if path.is_file() and digest(path) == item.sha256:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".download.", delete=False) as part:
        temporary = Path(part.name)
    try:
        with opener(item.url) as answer, temporary.open("wb") as out:
            shutil.copyfileobj(answer, out, 1 << 20)
        found = digest(temporary)
        if found != item.sha256:
            raise ValueError(f"{item.url} is not the expected file: SHA-256 {found}, wanted {item.sha256}")
        temporary.chmod(0o644)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return True
