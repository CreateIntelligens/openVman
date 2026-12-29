"""Assemble the Backend FastAPI application and run its ASGI server."""

from fastapi import FastAPI

from app import turn_timing as turn_timing_routes
from app.auth.api_key_routes import router as api_key_router
from app.auth.embed_key_routes import router as embed_key_router
from app.auth.model_provider_routes import router as model_provider_router
from app.auth.middleware import FailClosedAuthMiddleware
from app.auth.project_gemini_credential_routes import (
    router as project_gemini_credential_router,
)
from app.auth.routes import auth_router
from app.auth.settings_routes import settings_router
from app.auth.temporary_accounts_routes import temporary_accounts_router
from app.auth.users_routes import account_presets_router, users_router
from app.brain_proxy import router as brain_proxy_router
from app.client_disconnect import ClientDisconnectMiddleware
from app.config import get_tts_config
from app.cors import record_request_origin
from app.gateway import asr_stream as asr_stream_routes
from app.gateway import websocket as websocket_routes
from app.gateway.routes import router as gateway_router
from app.gateway.routes_vision import router as vision_router
from app.http_metrics import http_metrics_middleware
from app.internal_routes import router as internal_router
from app.lifecycle import lifespan
from app.loadtest.routes import loadtest_router
from app.openapi import BackendOpenAPI
from app.project_body_limit import ProjectBodyLimitMiddleware
from app.project_routes import router as project_router
from app.routes import admin as admin_routes
from app.routes import asr as asr_routes
from app.routes import avatar as avatar_routes
from app.routes import backgrounds as background_routes
from app.routes import capabilities as capabilities_routes
from app.routes import documents as document_routes
from app.routes import interrupt as interrupt_routes
from app.routes import public_characters as public_characters_routes
from app.routes import speech_api as speech_api_routes
from app.routes import static_assets as static_assets_routes
from app.routes import tts as tts_routes
from app.trial.routes import admin_router as trial_admin_router
from app.trial.routes import public_router as trial_router
from app.server_logging import _UVICORN_LOG_CONFIG, configure_server_logging
from app.speech_slots import LiveSpeechMiddleware
from app.upstream_guard import RequestIdMiddleware

configure_server_logging()
app = FastAPI(title="openVman Backend", lifespan=lifespan)
app.add_middleware(ProjectBodyLimitMiddleware)
app.add_middleware(FailClosedAuthMiddleware)
app.middleware("http")(http_metrics_middleware)
app.middleware("http")(record_request_origin)
# 對話請求進行中，內網語音 API 的批次先不開始。
app.add_middleware(LiveSpeechMiddleware)
# 每個請求一個 X-Request-ID，上游嘗試紀錄（upstream_attempt）都帶它。
app.add_middleware(RequestIdMiddleware)
# 最後加的在最外層：要在 BaseHTTPMiddleware 吞掉斷線訊息之前先看到它。
app.add_middleware(ClientDisconnectMiddleware)
app.state.openapi_builder = BackendOpenAPI(app)
app.openapi = app.state.openapi_builder.schema

app.include_router(gateway_router)
app.include_router(vision_router)
app.include_router(internal_router)
app.include_router(auth_router)
app.include_router(api_key_router)
app.include_router(users_router)
app.include_router(account_presets_router)
app.include_router(settings_router)
app.include_router(model_provider_router)
app.include_router(project_gemini_credential_router)
app.include_router(embed_key_router)
app.include_router(temporary_accounts_router)
app.include_router(loadtest_router)
app.include_router(trial_router)
app.include_router(trial_admin_router)
app.include_router(admin_routes.router)
app.include_router(avatar_routes.router)
app.include_router(public_characters_routes.router)
app.include_router(background_routes.router)
app.include_router(static_assets_routes.router)
app.include_router(project_router)
app.include_router(websocket_routes.router)
app.include_router(asr_stream_routes.router)
app.include_router(turn_timing_routes.router)
app.include_router(interrupt_routes.router)
app.include_router(tts_routes.router)
app.include_router(document_routes.router)
app.include_router(asr_routes.router)
app.include_router(speech_api_routes.router)
app.include_router(capabilities_routes.router)

# The Brain proxy owns the `/api/v1/{path:path}` catch-all, so it must be the
# last router registered — Starlette matches routes in declaration order and
# an earlier catch-all would shadow the local endpoints registered above.
app.include_router(brain_proxy_router)


def run_server() -> None:
    import uvicorn

    cfg = get_tts_config()
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=cfg.backend_port,
        reload=cfg.is_dev,
        log_config=_UVICORN_LOG_CONFIG,
    )


if __name__ == "__main__":
    run_server()
