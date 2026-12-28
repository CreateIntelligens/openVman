"""One face photo -> a GNM head in the photo's camera, with Google's fitting suite (github.com/google/GNM, Apache 2.0).

By far the largest step: about five minutes on 8 cores and 10 GB of memory. It finds 729 landmarks, fits identity,
expression, pose and camera to them, and works out what every channel of channels.json does to the vertices in that
pose. Speech is added on top of the photo's own expression, so the mouth should be shut.
"""

from __future__ import annotations

import multiprocessing
import os
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from . import files
from .channels import channel_deltas, load_channels
from .head import load_head


def fit(image) -> dict:
    """base, deltas, W, K, uv and names: see face.py for what they are used for.

    In a process of its own: the models hold on to several gigabytes, which the next fit or the cut-out would need
    on top of its own.
    """
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as apart:
        return apart.submit(_fit, image).result()


def _suite():
    for name in ("fit_head", "landmarks_info", "landmarks", "mesh_info", "mesh"):
        files.get(name)                  # the suite itself would go and download what is missing, unchecked
    os.environ["GNM_CACHE_DIR"] = str(files.folder() / "gnm")
    from gnm.prediction import gnm_loader
    from gnm.prediction.models import catalog
    from gnm.prediction.predictors import gmr, landmarks
    from gnm.shape import gnm_jax, gnm_numpy

    which = {"version": gnm_numpy.GNMMajorVersion.V4, "variant": gnm_numpy.GNMVariant.HEAD}
    head = gnm_loader.load_gnm_from_remote(gnm_numpy.GNM, **which)
    return (
        landmarks.LandmarkModel.from_remote(**which, preset=catalog.LandmarkModelPreset.VIT_LARGE),
        gmr.GMRModel.from_remote(**which, preset=catalog.GMRModelPreset.VIT_LARGE,
                                 signature="inference_with_camera_to_image"),
        head,
        gnm_jax.GNM.from_gnm(head),
    )


def _fit(image) -> dict:
    from gnm.prediction.fitter import (
        collection,
        first_order_fitter,
        forward,
        parameters,
        sample_data_loader,
    )
    from gnm.prediction.fitter.losses import face_losses
    from gnm.prediction.fitter.processors import (
        box,
        gmr,
        intrinsics,
        landmark_weights,
        landmarks,
        pipeline,
        pnp_initializer,
    )
    from gnm.prediction.fitter.scenarios import collection_builder, presets, scenario
    from gnm.prediction.predictors.detectors import iterative_detector

    landmark_model, mesh_model, head, jax_head = _suite()
    target = load_head(files.get("head"))
    channels = load_channels()
    deltas = channel_deltas(target, channels)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "face.png"
        image.save(path)
        sample = sample_data_loader.load_sample(str(path))
    builder = collection_builder.CollectionBuilder.from_scenario(
        scenario.Scenario.SINGLE_PERSON_IMAGE, gnm_np=head, image_processor=sample.image_processor)
    fitter = first_order_fitter.FirstOrderFitter(
        stages=presets.single_image_preset(), losses=face_losses.build_face_loss(gnm_np=head), verbose=False,
        forward_fn=lambda parameters, collection: forward.landmark_fitting_forward(
            gnm_jnp=jax_head, parameters=parameters, collection=collection))
    _, found = pipeline.ProcessorPipeline(processors=(
        builder.processors[0],
        box.IndependentImageBoxProcessor(detector=iterative_detector.IterativeDetector(model=landmark_model)),
        landmarks.DenseLandmarksProcessor(model=landmark_model, refinement_steps=0),
        *builder.processors[1:],
        landmark_weights.OutOfFrameWeightsProcessor(),
        intrinsics.IntrinsicsFromImageSizeProcessor(),
        gmr.GMRProcessor(model=mesh_model, gnm_np=head),
        pnp_initializer.GNMPnPInitializer(gnm_np=head),
        fitter,
    )).process(collection.Collection(), parameters.FittingParameters())
    shape = {k: np.asarray(v).reshape(v.shape[3:]) for k, v in found.gnm.as_dict().items()}
    bind = (np.asarray(jax_head.vertex_positions_bind_pose(shape["identity"], shape["expression"]))
            + np.asarray(jax_head.compute_pose_correctives(shape["rotations"])))
    joints = np.asarray(jax_head.joint_positions_bind_pose(shape["identity"]))

    def world(vertices):
        return np.asarray(jax_head.vertex_positions_world(vertices, joints, shape["rotations"], shape["translation"]))

    base = world(bind)
    if base.shape != target.template.shape:
        raise RuntimeError(f"the fitted head has another mesh: {base.shape}, not {target.template.shape}")
    camera = found.camera.broadcast_to((1, 1, 1))
    return {
        "base": base,
        "deltas": np.stack([world(bind + delta) - base for delta in deltas]).astype(np.float32),
        "W": np.asarray(camera.world_to_camera_matrix).reshape(4, 4),
        "K": np.asarray(camera.intrinsic_matrix).reshape(3, 3),
        "uv": np.asarray(camera.project(base[None, None, None])).reshape(-1, 2),
        "names": np.array([channel["name"] for channel in channels]),
    }
