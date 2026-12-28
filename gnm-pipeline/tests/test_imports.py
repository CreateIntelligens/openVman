"""Everything the pipeline imports late is there. Runs where the image's packages are: see the README."""

import importlib
import importlib.util

import pytest

LATE = (
    "cv2", "pymatting", "mediapipe.tasks.python.vision",
    "gnm.prediction.gnm_loader", "gnm.prediction.models.catalog", "gnm.prediction.predictors.gmr",
    "gnm.prediction.predictors.landmarks", "gnm.shape.gnm_jax", "gnm.shape.gnm_numpy",
    "gnm.prediction.fitter.first_order_fitter", "gnm.prediction.fitter.sample_data_loader",
    "gnm.prediction.fitter.losses.face_losses", "gnm.prediction.fitter.processors.pnp_initializer",
    "gnm.prediction.fitter.scenarios.presets", "gnm.prediction.predictors.detectors.iterative_detector",
)


@pytest.mark.parametrize("name", LATE)
def test_a_late_import_is_installed(name):
    # Skipped only where the package is not installed at all; one that is there but does not load is a failure.
    if importlib.util.find_spec(name.partition(".")[0]) is None:
        pytest.skip("not installed here")
    importlib.import_module(name)
