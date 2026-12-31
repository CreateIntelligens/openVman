"""Backend startup and shutdown of shared clients and gateway resources."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import taigi_words
from app.auth.runtime import AuthRuntime, get_auth_runtime
from app.brain_proxy import _http as _brain_proxy_http
from app.config import get_tts_config
from app.gateway.a2a_bridge import get_a2a_bridge_daemon
from app.gateway.crawl_adapter import _http as _crawl_http
from app.gateway.forward import _http as _forward_http
from app.gateway.ingestion_audio import _http as _asr_http
from app.gateway.redis_pool import close_redis, get_redis
from app.gateway.routes_vision import _http as _vision_http
from app.gateway.temp_storage import get_temp_storage, reset_temp_storage
from app.gateway.worker import (
    get_api_tool_plugin,
    get_camera_plugin,
    get_web_crawler_plugin,
    reset_plugins,
)
from app.internal_routes import _http as _internal_http
from app.loop_lag import run_loop_lag_monitor
from app.openapi import _health_http
from app.providers.edge_tts_probe import run_edge_tts_probe_loop
from app.upstream_guard import knob
from app.upstream_probe import run_upstream_probe_loop
from app.providers.voice_catalog import _http as _voice_catalog_http
from app.routes import admin as admin_routes
from app.system_resources import sync_asr_engines, sync_system_resources
from app.trial import brain as trial_brain
from app.trial.service import is_configured as trial_configured
from app.trial.service import purge_contacts_loop
from app.trial.service import stop_running as stop_trial_uploads
from app.trial.speech import keep_decoder_loaded

# 量事件迴圈延遲的間隔；門檻在設定裡（event_loop_lag_threshold_seconds）。
LOOP_LAG_INTERVAL_SECONDS = 0.25

logger = logging.getLogger("backend")


async def _startup_gateway_resources() -> None:
    storage = get_temp_storage()
    await storage.start_cleanup_loop()
    await get_redis()
    get_camera_plugin()
    get_api_tool_plugin()
    get_web_crawler_plugin()


async def _shutdown_gateway_resources() -> None:
    storage = get_temp_storage()
    await storage.stop_cleanup_loop()
    from app.gateway.queue import close_arq_pool

    await close_arq_pool()
    await close_redis()
    reset_temp_storage()
    reset_plugins()


def _warn_unreadable_model_keys(runtime: AuthRuntime) -> None:
    try:
        unreadable = runtime.model_providers.unreadable_credentials()
    except Exception as exc:  # noqa: BLE001 - 診斷不能擋住啟動
        logger.warning("model provider key check failed: %s", exc)
        return
    if unreadable:
        # 多半是 MODEL_PROVIDER_ENCRYPTION_SECRET 被換掉；這些家暫用 .env 的 key 運作。
        logger.error(
            "model provider keys cannot be decrypted (encryption secret changed?): %s; "
            "falling back to environment keys until re-entered in the Admin",
            ", ".join(unreadable),
        )


def _purge_revoked_api_keys(runtime: AuthRuntime) -> None:
    """清不掉只是清單長一點，不該擋住服務啟動。"""
    try:
        runtime.api_keys.purge_revoked()
    except Exception as exc:  # noqa: BLE001
        logger.warning("revoked API key purge failed: %s", exc)



@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    runtime = get_auth_runtime()
    await _startup_gateway_resources()
    await _app.state.openapi_builder.build()
    sync_asr_engines(runtime)
    _warn_unreadable_model_keys(runtime)
    _purge_revoked_api_keys(runtime)
    await sync_system_resources(runtime, get_tts_config())
    cfg = get_tts_config()
    if getattr(cfg, "tts_hanji_local", False) is True:
        await asyncio.to_thread(taigi_words.warm_up)
    a2a_daemon = get_a2a_bridge_daemon() if cfg.a2a_enabled else None
    if a2a_daemon:
        a2a_daemon.start()
    edge_probe = (
        asyncio.create_task(
            run_edge_tts_probe_loop(cfg.edge_tts_probe_interval_seconds),
            name="edge-tts-probe",
        )
        if cfg.edge_tts_enabled and cfg.edge_tts_probe_interval_seconds > 0
        else None
    )
    probe_interval = knob(cfg, "upstream_probe_interval_seconds")
    upstream_probe = (
        asyncio.create_task(
            run_upstream_probe_loop(probe_interval), name="upstream-probe",
        )
        if probe_interval > 0
        else None
    )
    lag_threshold = knob(cfg, "event_loop_lag_threshold_seconds")
    loop_lag = (
        asyncio.create_task(
            run_loop_lag_monitor(LOOP_LAG_INTERVAL_SECONDS, lag_threshold), name="loop-lag",
        )
        if lag_threshold > 0
        else None
    )
    # 沒開試用或關掉語音的部署不用預熱。
    speech_decoder = (
        asyncio.create_task(keep_decoder_loaded(), name="trial-speech-decoder")
        if getattr(cfg, "trial_speech_daily_limit", 0) > 0 and trial_configured(cfg)
        else None
    )
    # 沒開試用也要跑：關掉功能之後，留下的聯絡資料一樣要到期刪除。
    contact_purge = asyncio.create_task(
        purge_contacts_loop(runtime), name="trial-contact-purge",
    )
    logger.info("backend startup complete")
    try:
        yield
    finally:
        if edge_probe:
            edge_probe.cancel()
        if upstream_probe:
            upstream_probe.cancel()
        if loop_lag:
            loop_lag.cancel()
        if speech_decoder:
            speech_decoder.cancel()
        contact_purge.cancel()
        if a2a_daemon:
            await a2a_daemon.stop()
        # 還在處理的試用文件先標成失敗，訪客才能馬上重傳；要在關資料庫之前。
        await stop_trial_uploads()
        # 背景還沒寫進去的 embed key 記帳先寫完再關（最多等 3 秒）。
        from app.auth.embed import get_bookkeeper

        await asyncio.to_thread(get_bookkeeper().drain, 3.0)
        # 記帳寫完才關：把 Auth DB 的 WAL 寫回主檔，停機後拿備份還原才不會被舊 WAL 蓋回去。
        # 失敗不能擋住後面的收尾。
        try:
            runtime.database.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("auth database close failed: %s", exc)
        clients = [
            _brain_proxy_http, _internal_http, _forward_http,
            _crawl_http, _health_http, _vision_http, _asr_http,
            _voice_catalog_http,
        ]
        await asyncio.gather(*(c.close() for c in clients), admin_routes.close_http(), trial_brain.close_http())
        await _shutdown_gateway_resources()
        logger.info("backend shutdown complete")
