from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect

from app.auth.dependencies import CurrentAccount, authenticate_websocket
from app.auth.models import ResourceType
from app.auth.policy import is_vendor_account
from app.auth.resources import ResourceNotFoundError, resolve_resource
from app.auth.runtime import get_auth_runtime
from app.gateway.brain_live_relay import (
    DEFAULT_VOICE_SOURCE,
    BrainLiveRelay,
    _normalize_voice_source,
)
from app.gateway.plugins.camera_live import InvalidFrameError, decode_frame_base64
from app.gateway.protocol_version import (
    PROTOCOL_VERSION,
    protocol_version_compatible,
)
from app.gateway.worker import get_camera_plugin
from app.guard_agent import GuardAgent
from app.observability import (
    record_interruption,
    record_ws_disconnect,
    record_ws_error,
    record_ws_reconnect,
    set_active_sessions,
)
from app.project_ids import DEFAULT_PROJECT_ALIAS, canonical_project_id
from app.session_manager import Session, SessionManager
from app.utils.log_safe import log_safe

logger = logging.getLogger("backend")
router = APIRouter()
_session_manager = SessionManager()
_guard_agent = GuardAgent()
LOCKED_LANGUAGES = frozenset({"zh", "en", "es", "ja", "ko"})
CLOSED_WEBSOCKET_MESSAGES = (
    "WebSocket is not connected",
    'Cannot call "receive" once a disconnect message has been received',
    'Cannot call "send" once a close message has been sent',
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _get_requested_voice_source(data: dict[str, object]) -> str:
    capabilities = data.get("capabilities")
    if not isinstance(capabilities, dict):
        return DEFAULT_VOICE_SOURCE
    return _normalize_voice_source(str(capabilities.get("voice_source", "")))


def _is_closed_websocket_runtime_error(exc: RuntimeError) -> bool:
    message = str(exc)
    return any(closed_message in message for closed_message in CLOSED_WEBSOCKET_MESSAGES)


@router.websocket("/api/v1/ws/{client_id}")
async def websocket_endpoint(websocket: WebSocket, client_id: str):
    try:
        current = authenticate_websocket(websocket, get_auth_runtime())
    except HTTPException:
        await websocket.close(code=1008, reason="authentication required")
        return
    await websocket.accept()
    is_reconnect = any(
        s.metadata.get("client_id") == client_id
        for s in _session_manager.active_sessions.values()
    )
    session = _session_manager.create_session(client_id, websocket=websocket)
    session.metadata["_current_account"] = current
    session.metadata["user_id"] = current.user.id
    session.metadata["user_role"] = current.user.role.value
    session.metadata["account_type"] = current.user.account_type.value
    if is_reconnect:
        record_ws_reconnect()
    set_active_sessions(len(_session_manager.active_sessions))
    logger.info(
        "WebSocket session created: %s for client: %s",
        log_safe(session.session_id), log_safe(client_id),
    )

    heartbeat_task = asyncio.create_task(_run_heartbeat(websocket, session.session_id))
    session.add_task(heartbeat_task, interruptible=False)

    try:
        while True:
            data = json.loads(await websocket.receive_text())
            event = data.get("event")
            if event == "pong":
                continue
            await _handle_websocket_event(event, data, session, websocket)
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected: %s", session.session_id)
        record_ws_disconnect(reason="client")
    except RuntimeError as exc:
        if not _is_closed_websocket_runtime_error(exc):
            logger.error("WebSocket error in %s: %s", session.session_id, exc, exc_info=True)
            record_ws_error(error_type=type(exc).__name__)
        else:
            logger.info("WebSocket disconnected: %s", session.session_id)
            record_ws_disconnect(reason="client")
    except Exception as exc:
        logger.error("WebSocket error in %s: %s", session.session_id, exc, exc_info=True)
        record_ws_error(error_type=type(exc).__name__)
    finally:
        await session.cancel_all_tasks()
        if session.brain_live_relay is not None:
            await session.brain_live_relay.close()
        try:
            await get_camera_plugin().cleanup(session.session_id)
        except Exception as exc:
            logger.warning("camera_cleanup_failed session_id=%s err=%s", session.session_id, exc)
        _session_manager.remove_session(session.session_id)
        set_active_sessions(len(_session_manager.active_sessions))


async def _run_heartbeat(websocket: WebSocket, session_id: str) -> None:
    try:
        while True:
            await asyncio.sleep(30)
            if websocket.client_state.name == "DISCONNECTED":
                break
            await websocket.send_json({"event": "ping", "timestamp": _now_ms()})
    except Exception as exc:
        logger.debug("Heartbeat stopped for %s: %s", session_id, exc)


async def _handle_websocket_event(
    event: str | None,
    data: dict,
    session: Session,
    websocket: WebSocket,
) -> None:
    current = session.metadata.get("_current_account")
    # 沒先 client_init 時 relay 不知道專案，Brain 會落到全站預設專案；只能碰自己
    # 專案的帳號（廠商、壓測）一律先初始化、通過專案授權才處理其他事件。
    if (
        isinstance(current, CurrentAccount)
        and (is_vendor_account(current.user) or current.user.loadtest)
        and event != "client_init"
        and not session.metadata.get("client_initialized")
    ):
        await websocket.close(code=1008, reason="project initialization required")
        return
    if (
        isinstance(current, CurrentAccount)
        and is_vendor_account(current.user)
        and event == "set_decision_debug"
    ):
        return
    if event == "client_init":
        await _handle_client_init(data, session, websocket)
    elif event == "client_interrupt":
        await _handle_client_interrupt(data, session, websocket)
    elif event == "set_lip_sync_mode":
        _handle_set_lip_sync_mode(data, session)
    elif event == "user_speak":
        await _handle_user_speak(data, session, websocket)
    elif event == "set_decision_debug":
        await _ensure_brain_relay(session, websocket)
        assert session.brain_live_relay is not None
        await session.brain_live_relay.send_event(data)
    elif event in ("client_audio_chunk", "client_audio_end"):
        await _handle_client_audio_event(data, session, websocket)
    elif event == "client_video_frame":
        await _handle_client_video_frame(data, session, websocket)
    elif event == "client_camera_reset":
        _handle_client_camera_reset(session)
    elif event:
        logger.warning("Unhandled WebSocket event: %s", log_safe(event))


async def _handle_client_init(data: dict, session: Session, websocket: WebSocket) -> None:
    previous_voice_source = session.metadata.get("voice_source", DEFAULT_VOICE_SOURCE)
    previous_chat_session_id = str(session.metadata.get("chat_session_id", "")).strip()
    previous_persona_id = str(session.metadata.get("persona_id", "default")).strip()
    previous_project_id = session.metadata.get("project_id")
    previous_language = str(session.metadata.get("language", ""))

    current = session.metadata.get("_current_account")
    if not isinstance(current, CurrentAccount):
        await websocket.close(code=1008, reason="authentication required")
        return

    client_version = data.get("protocol_version")
    if not protocol_version_compatible(client_version):
        # 主版本不同代表事件格式不相容：明確回 version_mismatch 再關，不要讓前端以為連上了。
        await websocket.send_json(
            {
                "event": "server_init_ack",
                "session_id": session.session_id,
                "server_version": PROTOCOL_VERSION,
                "status": "version_mismatch",
                "message": (
                    f"Client protocol {client_version!s} is not compatible with "
                    f"server protocol {PROTOCOL_VERSION}; reload the client."
                ),
                "timestamp": _now_ms(),
            }
        )
        await websocket.close(code=1008, reason="protocol version mismatch")
        return

    session.metadata["client_id"] = data.get("client_id", session.session_id)
    session.metadata["voice_source"] = _get_requested_voice_source(data)
    capabilities = data.get("capabilities") or {}
    chat_session_id = str(capabilities.get("session_id", "")).strip()
    if chat_session_id:
        session.metadata["chat_session_id"] = chat_session_id

    persona_id = str(capabilities.get("persona_id", "default")).strip() or "default"
    session.metadata["persona_id"] = persona_id

    # 只收 Brain 認得的鎖定語言；其他值當作沒帶，行為與以前一致。
    language = str(capabilities.get("language", "")).strip().lower()
    language = language if language in LOCKED_LANGUAGES else ""
    session.metadata["language"] = language

    chat_mode = str(capabilities.get("chat_mode", "live")).strip() or "live"
    session.metadata["chat_mode"] = chat_mode

    runtime = get_auth_runtime()
    requested_project_id = canonical_project_id(str(capabilities.get("project_id", "")))
    if requested_project_id:
        project_id = requested_project_id
    else:
        defaults = runtime.account_access.get_defaults(current.user.id)
        project_id = canonical_project_id(
            defaults.project_id if defaults is not None else DEFAULT_PROJECT_ALIAS
        )
    try:
        if not project_id:
            raise ResourceNotFoundError
        resolve_resource(
            runtime.resources,
            current.user,
            ResourceType.PROJECT,
            project_id,
        )
    except ResourceNotFoundError:
        await websocket.send_json(
            {
                "event": "server_error",
                "error": "resource_not_found",
                "message": "Resource not found",
                "timestamp": _now_ms(),
            }
        )
        await websocket.close(code=1008, reason="resource not found")
        return
    session.metadata["project_id"] = project_id
    session.metadata["client_initialized"] = True

    await websocket.send_json(
        {
            "event": "server_init_ack",
            "session_id": session.session_id,
            "server_version": PROTOCOL_VERSION,
            "status": "ok",
            "timestamp": _now_ms(),
        }
    )

    existing_relay = getattr(session, "brain_live_relay", None)
    relay_needs_refresh = existing_relay is not None and (
        session.metadata["voice_source"] != previous_voice_source
        or chat_session_id != previous_chat_session_id
        or persona_id != previous_persona_id
        or language != previous_language
        or project_id != previous_project_id
    )
    if relay_needs_refresh and existing_relay is not None:
        await existing_relay.close()
        session.brain_live_relay = None


async def _handle_client_interrupt(data: dict, session: Session, websocket: WebSocket) -> None:
    text = data.get("partial_asr")
    if text is not None and not isinstance(text, str):
        logger.debug("Ignoring interruption with a non-string transcript")
        return
    text = text or ""
    # A control event without a transcript is the UI's explicit stop request.
    action = await _guard_agent.classify(text) if text.strip() else "STOP"
    if action != "STOP":
        logger.debug("Ignoring potential interruption: %s", log_safe(text))
        return

    cancelled = await session.interrupt_tasks()
    record_interruption(reason="user")
    if cancelled > 0:
        logger.info("Interrupted %s tasks for session %s", cancelled, session.session_id)

    if session.brain_live_relay is not None:
        await session.brain_live_relay.send_event(
            {
                "event": "client_interrupt",
                "partial_asr": text,
                "timestamp": _now_ms(),
            }
        )

    await websocket.send_json(
        {
            "event": "server_stop_audio",
            "session_id": session.session_id,
            "timestamp": _now_ms(),
            "reason": "user_interruption",
        }
    )


def _handle_set_lip_sync_mode(data: dict, session: Session) -> None:
    mode = data.get("mode")
    if mode in {"dinet", "wav2lip", "webgl"}:
        session.lip_sync_mode = mode
        logger.info("Session %s lip-sync mode set to %s", session.session_id, mode)
    else:
        logger.warning("Invalid lip-sync mode: %s", log_safe(mode))


async def _handle_user_speak(data: dict, session: Session, websocket: WebSocket) -> None:
    text = data.get("text")
    if not text:
        logger.warning("user_speak received with no text")
        return

    logger.info("[LIVE CHAT] User: %r", log_safe(text))
    await _ensure_brain_relay(session, websocket)
    assert session.brain_live_relay is not None
    await session.brain_live_relay.send_event(
        {
            "event": "user_speak",
            **({"turn_id": data["turn_id"]} if isinstance(data.get("turn_id"), str) else {}),
            "text": text,
            "timestamp": _now_ms(),
        }
    )


async def _handle_client_audio_event(data: dict, session: Session, websocket: WebSocket) -> None:
    if session.brain_live_relay is None and not session.metadata.get("client_initialized"):
        logger.debug(
            "Dropping %s before client_init for session %s",
            log_safe(data.get("event")), log_safe(session.session_id),
        )
        return
    await _ensure_brain_relay(session, websocket)
    assert session.brain_live_relay is not None
    await session.brain_live_relay.send_event(data)


async def _handle_client_video_frame(data: dict, session: Session, websocket: WebSocket) -> None:
    frame_base64 = str(data.get("frame_base64") or "")
    mime_type = str(data.get("mime_type") or "image/jpeg").strip() or "image/jpeg"
    frame_timestamp = _client_frame_timestamp(data.get("timestamp"))
    if not frame_base64:
        logger.warning("client_video_frame_missing session_id=%s", session.session_id)
        await _send_camera_frame_status(
            websocket,
            session.session_id,
            "invalid",
            frame_timestamp=frame_timestamp,
            message="影像資料缺失",
        )
        return

    try:
        image_bytes = decode_frame_base64(frame_base64)
    except InvalidFrameError as exc:
        logger.warning("client_video_frame_decode_err session_id=%s err=%s", session.session_id, exc)
        await _send_camera_frame_status(
            websocket,
            session.session_id,
            "invalid",
            frame_timestamp=frame_timestamp,
            message=str(exc),
        )
        return

    await _send_camera_frame_status(
        websocket,
        session.session_id,
        "received",
        frame_timestamp=frame_timestamp,
    )
    try:
        result = await get_camera_plugin().describe_frame(
            image_bytes,
            mime_type,
            session.session_id,
        )
    except Exception as exc:
        logger.warning("client_video_frame_err session_id=%s err=%s", session.session_id, exc)
        await _send_camera_frame_status(
            websocket,
            session.session_id,
            "error",
            frame_timestamp=frame_timestamp,
            message=str(exc) or "影像分析失敗",
        )
        return

    events = result.get("events") or []
    if result.get("status") == "processed" and events:
        context_text = str(events[0].get("context_text") or "").strip()
        if context_text:
            await _ensure_brain_relay(session, websocket)
            await session.brain_live_relay.send_event(
                {
                    "event": "user_speak",
                    "text": context_text,
                    "ephemeral": True,
                    "timestamp": _now_ms(),
                }
            )

    status = _camera_frame_status(result)
    message = str(result.get("error") or "") if isinstance(result, dict) else ""
    visual_state = result.get("visual_state") if isinstance(result, dict) else None
    await _send_camera_frame_status(
        websocket,
        session.session_id,
        status,
        frame_timestamp=frame_timestamp,
        message=message or None,
        visual_state=visual_state if isinstance(visual_state, dict) else None,
    )


def _handle_client_camera_reset(session: Session) -> None:
    get_camera_plugin().reset_session_events(session.session_id)


def _client_frame_timestamp(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _camera_frame_status(result: object) -> str:
    if not isinstance(result, dict):
        return "processed"
    status = result.get("status")
    if status in {"busy", "processed", "error"}:
        return str(status)
    return "processed"


async def _send_camera_frame_status(
    websocket: WebSocket,
    session_id: str,
    status: str,
    *,
    frame_timestamp: int | None,
    message: str | None = None,
    visual_state: dict[str, object] | None = None,
) -> None:
    payload: dict[str, object] = {
        "event": "server_camera_frame_status",
        "session_id": session_id,
        "status": status,
        "timestamp": _now_ms(),
    }
    if frame_timestamp is not None:
        payload["frame_timestamp"] = frame_timestamp
    if message:
        payload["message"] = message
    if visual_state:
        payload["visual_state"] = visual_state
    try:
        await websocket.send_json(payload)
    except RuntimeError as exc:
        if _is_closed_websocket_runtime_error(exc):
            logger.info("WebSocket camera status dropped after close: %s", session_id)
            return
        raise


async def _ensure_brain_relay(session: Session, websocket: WebSocket) -> None:
    if session.brain_live_relay is None:
        session.brain_live_relay = BrainLiveRelay(
            session,
            event_sink=websocket.send_json,
        )
