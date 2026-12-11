"""Standalone dense embedding service for EmbeddingGemma 2."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import logging
import os
import time
from typing import Any, AsyncIterator, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from identity import EmbeddingSpec
from local_providers import GemmaLocalProvider
from registry import ProviderRegistry

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("embedding_service")
for _noisy_logger in ("httpx", "httpcore"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)

_ACCESS_LOG_SILENT_PATHS = frozenset({"/health", "/health/ready"})


class _SilentHealthAccessFilter(logging.Filter):
    """Drop uvicorn access log lines for liveness/readiness polling."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn access log: args = (client, method, path, http_version, status)
        if not isinstance(args, tuple) or len(args) < 5:
            return True
        path = str(args[2]).split("?")[0]
        return not (args[4] == 200 and path in _ACCESS_LOG_SILENT_PATHS)


logging.getLogger("uvicorn.access").addFilter(_SilentHealthAccessFilter())

# --- Service Environment Configuration ---
BEARER_TOKEN = (os.getenv("EMBEDDING_BEARER_TOKEN") or os.getenv("GATEWAY_INTERNAL_TOKEN") or "").strip()
# 同一台主機的 dev stack 共用這個服務時用的第二把 token。跟正式站那把分開，
# 正式站輪替時 dev 不會跟著失效，要切斷 dev 只要清空這個值。
DEV_BEARER_TOKEN = os.getenv("EMBEDDING_DEV_BEARER_TOKEN", "").strip()
SERVICE_REVISION = "1.0.0"

DEVICE = os.getenv("EMBEDDING_DEVICE", "cuda")
MAX_CONCURRENCY = int(os.getenv("EMBEDDING_MAX_CONCURRENCY", "1"))
COOLDOWN_SECONDS = float(os.getenv("EMBEDDING_COOLDOWN_SECONDS", "60.0"))

# EmbeddingGemma 2：前綴與 revision 共用端點的呼叫端（jtai 自架的副本）逐字對齊，改了要先通知對方。
GEMMA_MODEL = os.getenv("EMBEDDING_GEMMA_MODEL", "google/embeddinggemma-2")
GEMMA_REVISION = os.getenv("EMBEDDING_GEMMA_REVISION", "914f7f89142e33e77833254d9c9b90c3cef7303b")
GEMMA_BATCH_SIZE = int(os.getenv("EMBEDDING_GEMMA_BATCH_SIZE", "16"))
GEMMA_MAX_LENGTH = int(os.getenv("EMBEDDING_GEMMA_MAX_LENGTH", "2048"))

MAX_REQUEST_TEXTS = 512

# --- Global Registry Lifecycle ---
_registry: ProviderRegistry | None = None


def _get_registry() -> ProviderRegistry:
    global _registry
    if _registry is None:
        reg = ProviderRegistry(cooldown_seconds=COOLDOWN_SECONDS, fallback_order=["gemma"])
        reg.register(
            "gemma",
            GemmaLocalProvider(
                model_name=GEMMA_MODEL,
                model_revision=GEMMA_REVISION,
                device=DEVICE,
                batch_size=GEMMA_BATCH_SIZE,
                max_length=GEMMA_MAX_LENGTH,
                max_concurrency=MAX_CONCURRENCY,
            ),
        )
        _registry = reg
    return _registry


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.info("Starting embedding-service gateway (revision %s)", SERVICE_REVISION)
    reg = _get_registry()
    # 啟動就在背景載入模型並預熱，第一個請求不用等載入（EmbeddingGemma 從磁碟載入要幾十秒，
    # 會超過呼叫端的逾時）。原本只靠 compose healthcheck 打 /health/ready 觸發。
    warmup = asyncio.create_task(reg.inspect_readiness())
    yield
    if not warmup.done():
        warmup.cancel()
    logger.info("Shutting down embedding-service gateway...")
    await reg.shutdown()
    logger.info("Embedding service stopped cleanly.")


app = FastAPI(
    title="openVman Embedding Gateway",
    version=SERVICE_REVISION,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in os.getenv("EMBEDDING_ALLOWED_ORIGINS", "").split(",")
        if origin.strip()
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Authentication Dependency ---
def _matches_a_token(presented: str) -> bool:
    # 兩把都比對，不提早結束，回應時間不會透露是哪一把對上。
    matches = [
        hmac.compare_digest(presented, token)
        for token in (BEARER_TOKEN, DEV_BEARER_TOKEN)
        if token
    ]
    return any(matches)


def verify_bearer_token(authorization: str | None = Header(None)) -> None:
    if not BEARER_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Embedding service authentication is not configured",
        )
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header",
        )
    parts = authorization.split()
    if (
        len(parts) != 2
        or parts[0].lower() != "bearer"
        or not _matches_a_token(parts[1])
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Bearer token",
        )


# --- Request/Response Schemas ---
class JtaiEmbedRequest(BaseModel):
    texts: list[str] = Field(..., description="List of strings to embed")
    input_type: Literal["document", "query", "search_query", "symmetric"] = Field(
        "document",
        description="Embedding input semantics; EmbeddingGemma prefixes query with question answering and search_query with search result",
    )
    acceptable_identities: list[str] | None = Field(
        None, description="List of canonical identities the caller can accept"
    )
    identity: str | None = Field(
        None, description="Explicitly requested canonical identity (for multi-chunk locking)"
    )
    titles: list[str] | None = Field(
        None,
        description="Optional per-text document titles, same length as texts; used by providers that embed titles (EmbeddingGemma)",
    )


class JtaiEmbedResponse(BaseModel):
    vectors: list[list[float]]
    model: str
    embedding_spec: dict[str, Any]
    attempts: list[dict[str, Any]]


class OpenAIEmbeddingsRequest(BaseModel):
    input: str | list[str]
    model: str | None = None
    encoding_format: str | None = "float"
    dimensions: int | None = None
    user: str | None = None


class OpenAIEmbeddingObject(BaseModel):
    object: str = "embedding"
    index: int
    embedding: list[float]


class OpenAIEmbeddingsResponse(BaseModel):
    object: str = "list"
    data: list[OpenAIEmbeddingObject]
    model: str
    usage: dict[str, int]
    openvman_embedding_spec: dict[str, Any] | None = None
    attempts: list[dict[str, Any]] | None = None


# --- Endpoints ---
@app.get("/health")
async def health_liveness() -> dict[str, str]:
    return {"status": "ok", "service": "embedding-service"}


@app.get("/health/ready")
async def health_readiness(
    _: None = Depends(verify_bearer_token),
) -> dict[str, Any]:
    reg = _get_registry()
    report = await reg.inspect_readiness()

    if report["status"] == "unavailable":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "status": "unavailable",
                "error": report.get("detail", "No embedding providers available"),
                "providers": report.get("providers", {}),
            },
        )

    ready_specs = [
        provider["spec"]
        for provider in report.get("providers", {}).values()
        if provider.get("status") == "ready" and provider.get("spec")
    ]
    preferred_spec = ready_specs[0] if ready_specs else {}

    return {
        "status": report["status"],
        "service": "embedding-service",
        "service_revision": SERVICE_REVISION,
        "model": preferred_spec.get("model", ""),
        "dimension": preferred_spec.get("dimensions", 0),
        "normalization": preferred_spec.get("normalization", "l2"),
        "embedding_spec": preferred_spec,
        "available_providers": list(report.get("providers", {}).keys()),
        "providers_status": report.get("providers", {}),
    }


@app.get("/v1/models")
async def list_models(
    _: None = Depends(verify_bearer_token),
) -> dict[str, Any]:
    reg = _get_registry()
    specs = reg.get_available_specs()
    model_data = [
        {
            "id": spec.model,
            "object": "model",
            "created": int(time.time()),
            "owned_by": f"openvman-{spec.provider}",
            "dimensions": spec.dimensions,
            "identity": spec.identity,
            "normalization": spec.normalization,
            "input_semantics": spec.input_semantics,
            "model_revision": spec.model_revision,
        }
        for spec in specs
    ]
    return {"object": "list", "data": model_data}


@app.post("/embed", response_model=JtaiEmbedResponse)
async def jtai_embed(
    payload: JtaiEmbedRequest,
    _: None = Depends(verify_bearer_token),
) -> JtaiEmbedResponse:
    if len(payload.texts) > MAX_REQUEST_TEXTS:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Batch size {len(payload.texts)} exceeds maximum {MAX_REQUEST_TEXTS}",
        )

    if payload.titles is not None and len(payload.titles) != len(payload.texts):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="titles must have the same length as texts",
        )

    reg = _get_registry()

    # Handle empty batch
    if not payload.texts:
        available_specs = reg.get_available_specs(input_semantics=payload.input_type)
        if not available_specs:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="No embedding providers available",
            )
        target_spec = available_specs[0]
        if payload.identity:
            matched = [s for s in available_specs if s.identity == payload.identity.strip()]
            if not matched:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Requested identity '{payload.identity}' is not configured or served",
                )
            target_spec = matched[0]

        return JtaiEmbedResponse(
            vectors=[],
            model=target_spec.model,
            embedding_spec=target_spec.to_dict(),
            attempts=[],
        )

    try:
        vectors, spec, attempts = await reg.resolve_and_encode(
            payload.texts,
            input_type=payload.input_type,
            acceptable_identities=payload.acceptable_identities,
            requested_identity=payload.identity,
            titles=payload.titles,
        )
        return JtaiEmbedResponse(
            vectors=vectors,
            model=spec.model,
            embedding_spec=spec.to_dict(),
            attempts=attempts,
        )
    except Exception as exc:
        logger.error("Embedding request failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None


@app.post("/v1/embeddings", response_model=OpenAIEmbeddingsResponse)
async def openai_embeddings(
    payload: OpenAIEmbeddingsRequest,
    _: None = Depends(verify_bearer_token),
) -> OpenAIEmbeddingsResponse:
    texts = [payload.input] if isinstance(payload.input, str) else list(payload.input)
    if len(texts) > MAX_REQUEST_TEXTS:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Batch size {len(texts)} exceeds maximum {MAX_REQUEST_TEXTS}",
        )

    reg = _get_registry()
    available_specs = reg.get_available_specs(input_semantics="document")

    # Match requested model
    requested_model = (payload.model or "").strip()
    requested_identity = None

    if requested_model:
        matched = [
            s for s in available_specs
            if s.model == requested_model or s.identity == requested_model
        ]
        if not matched:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"The model '{requested_model}' does not exist or is not served/configured",
            )
        requested_identity = matched[0].identity

    if not texts:
        spec = matched[0] if requested_model else available_specs[0]
        return OpenAIEmbeddingsResponse(
            object="list",
            data=[],
            model=spec.model,
            usage={"prompt_tokens": 0, "total_tokens": 0},
            openvman_embedding_spec=spec.to_dict(),
            attempts=[],
        )

    try:
        vectors, spec, attempts = await reg.resolve_and_encode(
            texts,
            input_type="document",
            requested_identity=requested_identity,
        )
        total_tokens = sum(len(t.split()) for t in texts)
        data = [
            OpenAIEmbeddingObject(object="embedding", index=idx, embedding=vec)
            for idx, vec in enumerate(vectors)
        ]
        return OpenAIEmbeddingsResponse(
            object="list",
            data=data,
            model=spec.model,
            usage={"prompt_tokens": total_tokens, "total_tokens": total_tokens},
            openvman_embedding_spec=spec.to_dict(),
            attempts=attempts,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("OpenAI embeddings request failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None
