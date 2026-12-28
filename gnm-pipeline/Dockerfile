# syntax=docker/dockerfile:1
FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /usr/local/bin/uv

# The commit is also in pipeline/files.py, for the clips; tests/test_image.py compares the two.
ARG GNM_COMMIT=69a73d4e70c0daacdb2af9e71cc8e52260868781
WORKDIR /build
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv pip install --prefix=/install -r requirements.txt \
    && UV_LINK_MODE=copy uv pip install --prefix=/install --no-deps mediapipe==1.5.0 \
        "google-gnm @ https://github.com/google/GNM/archive/${GNM_COMMIT}.tar.gz"

FROM python:3.12-slim AS runner

# MediaPipe's task API loads EGL and GLES even when it runs on the CPU.
RUN apt-get update && apt-get install -y --no-install-recommends libegl1 libgles2 libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /install /usr/local

WORKDIR /app
COPY pipeline ./pipeline

# Models are not in the image: mount a folder at /models and run `python -m pipeline fetch` once.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GNM_MODELS_DIR=/models \
    HOME=/tmp \
    MPLCONFIGDIR=/tmp/matplotlib \
    NUMBA_CACHE_DIR=/tmp/numba

USER 1000:1000
ENTRYPOINT ["python", "-m", "pipeline"]
