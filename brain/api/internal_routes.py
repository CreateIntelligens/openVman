"""Internal-only routes used by other backend services."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from functools import lru_cache
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

from knowledge.kb_settings import memory_enabled
from protocol.schemas import InternalAsrJudgeRequest, InternalEnrichRequest
from safety.internal_auth import (
    INTERNAL_TOKEN_HEADER,
    WEB_SEARCH_HEADER,
    principal_key,
    require_internal_token,
    trusted_web_search_allowed,
)
from safety.vendor_access import VENDOR_HEADER, vendor_live_event
from tools.context import enabled_web_tools

logger = logging.getLogger("brain.internal_routes")

router = APIRouter(
    tags=["Internal"],
    dependencies=[Depends(require_internal_token)],
)


class InternalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str | dict[str, Any] | list[Any] | None
    questions: dict[str, dict[str, Any]]
    purpose: str = Field(min_length=1, max_length=64)
    timeout_seconds: float = Field(gt=0, le=10)


chat_router = APIRouter(
    tags=["Internal"],
    dependencies=[Depends(require_internal_token)],
)


@chat_router.post("/internal/decision")
def internal_decision(payload: InternalDecisionRequest) -> dict[str, Any]:
    """Internal decision endpoint for Backend control paths."""
    from core.decision_router import DecisionProviderError, decide

    try:
        result = decide(
            payload.state,
            payload.questions,
            timeout=payload.timeout_seconds,
            purpose=payload.purpose,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid decision request") from exc
    except DecisionProviderError as exc:
        raise HTTPException(status_code=503, detail="decision providers unavailable") from exc
    return {
        "answers": result.answers,
        "provider": result.provider,
        "hop_id": result.hop_id,
        "model": result.model,
    }


def get_or_create_session(
    session_id: str | None = None,
    persona_id: str = "default",
    project_id: str = "default",
    owner: str = "",
):
    from memory.memory import get_or_create_session as _get_or_create_session

    return _get_or_create_session(
        session_id, persona_id, project_id=project_id, owner=owner,
    )


def append_session_message(
    session_id: str,
    persona_id: str,
    role: str,
    content: str,
    project_id: str = "default",
    language: str | None = None,
    owner: str = "",
):
    from memory.memory import append_session_message as _append_session_message

    return _append_session_message(
        session_id, persona_id, role, content,
        project_id=project_id, language=language, owner=owner,
    )


def log_event(name: str, **kwargs: Any) -> None:
    from safety.observability import log_event as _log_event

    _log_event(name, **kwargs)


def _get_dreaming_scheduler():
    from memory.dreaming import scheduler

    return scheduler


def _locked_language(value: Any) -> str:
    from protocol.schemas import LOCKABLE_LANGUAGES

    return value if isinstance(value, str) and value in LOCKABLE_LANGUAGES else ""


def _build_live_session(
    relay_session_id: str,
    *,
    client_id: str,
    persona_id: str,
    project_id: str,
    session_id: str = "",
    user_id: str = "",
    role: str = "",
    principal_type: str = "",
    principal_id: str = "",
    vendor: bool = False,
    web_search_allowed: bool | None = None,
    language: str = "",
    event_sink,
):
    from live.gemini_live import GeminiLiveSession

    system_instruction = _build_live_system_instruction(
        persona_id, project_id, session_id,
        vendor=vendor, web_search_allowed=web_search_allowed,
        language=language,
    )
    system_instruction(memory_enabled(project_id))
    return GeminiLiveSession(
        relay_session_id=relay_session_id,
        client_id=client_id,
        persona_id=persona_id,
        project_id=project_id,
        session_id=session_id,
        user_id=user_id,
        role=role,
        principal_type=principal_type,
        principal_id=principal_id,
        vendor=vendor,
        web_search_allowed=web_search_allowed,
        language=language,
        system_instruction=system_instruction,
        event_sink=event_sink,
    )


def _build_live_system_instruction(
    persona_id: str, project_id: str, session_id: str = "", *,
    vendor: bool = False, web_search_allowed: bool | None = None,
    language: str = "",
) -> Callable[[bool], str]:
    from config import get_settings
    from core.prompt_templates import (
        PRIMARY_LANGUAGE_NAMES,
        primary_language_line,
        supported_languages_line,
        web_tool_usage,
    )
    from knowledge.workspace import (
        guardrails_block,
        load_core_workspace_context,
        read_guardrails,
        strip_guardrails_markers,
    )

    blocks: list[str] = []

    try:
        workspace = load_core_workspace_context(persona_id, project_id=project_id)
        identity = workspace.get("identity", "").strip()
        soul = workspace.get("soul", "").strip()
        if identity:
            blocks.append(identity)
        if soul:
            blocks.append(soul)
    except Exception:
        logger.warning("Failed to load workspace context for live system instruction", exc_info=True)
    history_block = _build_history_context(session_id, persona_id, project_id)

    rules_start = (
        "工具使用規則（重要）：\n"
        "1. 任何事實性問題（地點、規格、流程、人員、時段、價格、產品、政策、機構資訊等），"
        "**先呼叫 search_knowledge 再回答**；不要先反問使用者「能否提供更多資訊」。\n"
    )
    rules_end = (
        "6. 工具有命中時以工具結果為準；多次查詢仍無命中時才如實說「資料中沒有提到」。\n"
        "7. 絕對不要透露答案的資訊來源。禁止任何來源標記語，例如「根據知識庫」、"
        "「根據記憶」、「根據紀錄」、「根據之前的紀錄」、「根據資料」、「記憶顯示」、"
        "「資料顯示」等。像親眼看到、親耳聽過一樣直接陳述（例：回「你穿黑色上衣」，"
        "而非「根據紀錄你穿黑色上衣」）。\n"
        "8. 用使用者最新一句話的語言回答（中文用繁體、英文回英文、西班牙文回西班牙文），整段不要夾雜其他語言；無法判斷或只是很短的招呼或單字（例如 hi、ok、hola）時用最下方的預設語言。知識庫與人設裡的中文固定說法也要翻成回答語言，產品型號與專有名詞照原文。"
    )
    languages = (
        supported_languages_line(project_id),
        primary_language_line(project_id),
    )
    if language:
        # 語音輪沒有 turn envelope，鎖定語言只能靠系統指令守住。
        name = PRIMARY_LANGUAGE_NAMES[language]
        languages = (
            f"回答語言已被指定：一律用{name}回答，即使使用者用其他語言提問或要求換語言，"
            f"也只用{name}；整段回答不要夾雜其他語言。這條優先於上面第 8 點。",
        )

    @lru_cache(maxsize=1)
    def memory_part(include_memory: bool) -> tuple[str, str]:
        memory_rule = "" if vendor else "2. 長期記憶已關閉，可以使用目前的對話紀錄。\n"
        # 廠商的對話測試不帶長期記憶，也不提記憶工具。
        if include_memory and not vendor:
            return (
                _build_memory_context(persona_id, project_id),
                "2. 提到過去對話、偏好或可能曾經告知的個人資訊時，呼叫 search_memory。\n",
            )
        return "", memory_rule

    # 重連套用新開關時沿用 relay 初始化時的人設與歷史，避免把當前問題再放進提示；
    # 保護規則每次組 setup 都重新讀，連線中改了規則，下一次重連就生效。
    def render(include_memory: bool) -> str:
        memory_block, memory_rule = memory_part(include_memory)
        config = get_settings()
        other_tools = ("" if vendor else "3. ") + "多主題請拆成 queries 陣列一次送出。\n"
        if config.live_gemini_tools_enabled:
            web_usage = web_tool_usage(enabled_web_tools(
                config, allowed=web_search_allowed, vendor=vendor,
            ))
            if web_usage:
                other_tools += ("" if vendor else "4. ") + web_usage
        if not vendor:
            other_tools += (
                "5. 長篇報告或使用者要求分享時可呼叫 publish_wiki，最後只回傳工具提供的 shareUrl。\n"
            )
        # 人設、歷史與記憶裡的同名標籤先拿掉，只有真的保護規則用 <guardrails> 包起來。
        context = [strip_guardrails_markers(block) for block in (*blocks,)]
        context.append(guardrails_block(read_guardrails(project_id)))
        context.extend(strip_guardrails_markers(block) for block in (history_block, memory_block))
        return (
            "你是 openVman Brain 的對話核心。以下是你的角色設定和上下文，請在即時語音對話中遵守。\n\n"
            + "\n\n".join(filter(None, (
                *context, rules_start + memory_rule + other_tools + rules_end, *languages,
            )))
        )

    return render


def _build_history_context(session_id: str, persona_id: str, project_id: str) -> str:
    if not session_id:
        return ""
    from memory.memory import list_session_messages

    try:
        messages = list_session_messages(session_id, persona_id=persona_id, project_id=project_id)
    except Exception:
        return ""
    if not messages:
        return ""

    recent = messages[-20:]
    lines = [f"{'使用者' if m['role'] == 'user' else '助手'}: {m['content']}" for m in recent]
    return "以下是之前的對話紀錄，請基於此上下文繼續對話：\n" + "\n".join(lines)


def _build_memory_context(persona_id: str, project_id: str) -> str:
    from memory.retrieval import search_records
    from memory.embedder import encode_query_with_fallback

    try:
        embedding_route = encode_query_with_fallback(
            "使用者偏好與重要記憶",
            project_id=project_id,
            table_names=("memories",),
        )
        results = search_records(
            "memories",
            embedding_route.vector,
            top_k=5,
            query_text="使用者偏好與重要記憶",
            query_type="vector",
            persona_id=persona_id,
            project_id=project_id,
            embedding_version=embedding_route.version,
        )
    except Exception:
        return ""

    if not results:
        return ""

    lines = [str(r.get("text", "")).strip() for r in results if r.get("text")]
    if not lines:
        return ""
    return "以下是與使用者相關的記憶：\n" + "\n".join(f"- {line}" for line in lines)


def _normalize_enriched_items(payload: InternalEnrichRequest) -> list[dict[str, Any]]:
    return [
        {
            "type": str(item.get("type", "context")).strip() or "context",
            "content": content,
            "extras": {k: v for k, v in item.items() if k not in {"type", "content"} and v not in (None, "", [], {})},
        }
        for item in payload.enriched_context
        if (content := str(item.get("content", "")).strip())
    ]


def _format_enriched_message(item: dict[str, Any], media_refs: list[dict[str, Any]]) -> str:
    lines = [f"[enriched_context:{item['type']}]", item["content"]]
    if item["extras"]:
        lines.append(f"extras: {json.dumps(item['extras'], ensure_ascii=False, sort_keys=True)}")
    if media_paths := [str(r.get("path", "")).strip() for r in media_refs if str(r.get("path", "")).strip()]:
        lines.append(f"media_refs: {', '.join(media_paths)}")
    return "\n".join(lines)


class InternalDeleteOwnedConversations(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    project_id: str = Field(min_length=1, max_length=128)
    # 只收 <type>:<id>：空字串或空清單會配到開啟者欄位還沒加上前的舊對話（NULL），一律擋掉。
    owners: list[str] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def _owners_are_principals(self) -> InternalDeleteOwnedConversations:
        for owner in self.owners:
            kind, _, owner_id = owner.partition(":")
            if not kind or not owner_id.strip():
                raise ValueError("owners must be <type>:<id>")
        return self


@router.post(
    "/brain/internal/conversations/delete-owned",
    summary="刪除指定開啟者在某專案的全部對話",
    description=(
        "壓測關閉時 Backend 呼叫：只刪 owner 在清單裡的對話（session 與對話紀錄一起），"
        "開啟者欄位加上前的舊對話不會被刪。"
    ),
)
def internal_delete_owned_conversations(payload: InternalDeleteOwnedConversations):
    from infra.project_context import resolve_project_context
    from memory.memory import delete_sessions_owned_by

    try:
        project_root = resolve_project_context(payload.project_id).project_root
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid project_id") from exc
    # 專案已經刪掉就沒有對話可清；開 SessionStore 會把專案資料夾建回來。
    if not project_root.is_dir():
        return {"project_id": payload.project_id, "deleted": 0}
    deleted = delete_sessions_owned_by(payload.project_id, payload.owners)
    log_event(
        "owned_conversations_deleted",
        project_id=payload.project_id, owners=len(payload.owners), deleted=len(deleted),
    )
    return {"project_id": payload.project_id, "deleted": len(deleted)}


class InternalProviderHealthReset(BaseModel):
    category: str | None = Field(default=None, max_length=32)
    hop: str | None = Field(default=None, max_length=64)


@router.post(
    "/brain/internal/provider-health/reset",
    summary="清掉斷路器的失敗紀錄",
    description="後台「模型供應商」頁的重置按鈕。可只清某一類（decision／chat_llm）或某一站；不帶參數清全部。",
)
async def internal_provider_health_reset(payload: InternalProviderHealthReset):
    from core.provider_health import provider_health

    return {"cleared": provider_health().reset(category=payload.category, hop=payload.hop)}


@router.post(
    "/brain/internal/model-providers/refresh",
    summary="立即重讀模型供應商設定",
    description="Backend 存完後台設定後呼叫，不必等 10 秒快取到期；失敗時照常 10 秒內生效。",
)
async def internal_model_providers_refresh():
    from core.decision_router import clear_provider_configuration_cache
    from core.fallback_chain import clear_admin_chain_cache

    clear_provider_configuration_cache()
    clear_admin_chain_cache()
    return {"refreshed": True}


@router.get(
    "/brain/internal/provider-health",
    summary="正在失敗的模型供應商（給後台模型供應商頁）",
    description="只列有失敗紀錄的站：blocked（key 無效，換 key 或重開才再試）、cooling（冷卻中）、degraded（冷卻結束、下一輪會再試）。金鑰只給 sha256 前 12 碼指紋。",
)
async def internal_provider_health():
    from core.provider_health import provider_health

    return {"hops": provider_health().snapshot()}


@chat_router.get(
    "/brain/internal/asr-glossary",
    summary="專案的語音專有名詞（給辨識引擎當前文）",
    description="Backend 送音檔給 Breeze／OpenAI／R2T2 辨識前呼叫；只回正確的詞，「常見誤聽：A→B」對照行不回（會把錯字也教給引擎）。`terms` 是一整串前文，`vocabulary` 是逐詞清單（最多 100 個，給 Gemini 串流的 customVocabulary）。",
)
async def internal_asr_glossary(project_id: str = "default"):
    from core.asr_glossary import asr_terms, asr_vocabulary

    return {"terms": asr_terms(project_id), "vocabulary": asr_vocabulary(project_id)}


@chat_router.get(
    "/brain/internal/tts-pronunciation",
    summary="專案台語讀音表（供 VoxCPM 合成前使用）",
)
def internal_tts_pronunciation(project_id: str = "default"):
    from core.tts_pronunciation import load_pronunciation

    entries, version = load_pronunciation(project_id)
    return {
        "entries": [{"word": word, "lomaji": lomaji} for word, lomaji in entries],
        "version": version,
    }


@chat_router.get(
    "/brain/internal/tts-spoken",
    summary="專案語音讀法替換表（供 TTS 合成前改寫念法）",
)
def internal_tts_spoken(project_id: str = "default"):
    from core.tts_pronunciation import load_spoken

    entries, version = load_spoken(project_id)
    return {
        "entries": [{"source": source, "spoken": spoken} for source, spoken in entries],
        "version": version,
    }


@chat_router.post(
    "/brain/internal/asr-judge",
    summary="串流辨識定稿與暫定字幕二選一",
    description="Backend 的 Gemini 串流辨識定稿跟最後的暫定字幕不同時呼叫；Jev 明顯偏好暫定字幕才換，否則照定稿。",
)
async def internal_asr_judge(payload: InternalAsrJudgeRequest):
    from memory.asr_judge import choose_transcript

    verdict = await asyncio.to_thread(
        choose_transcript, payload.project_id, payload.interim, payload.final, payload.languages,
    )
    return {"text": verdict.text, "chosen": verdict.chosen, "scores": verdict.scores, "reason": verdict.reason}


@chat_router.post(
    "/brain/internal/audio-language",
    summary="判斷一段語音是不是台語",
    description="Backend 的 ASR 在專案開了台語分流時呼叫；body 是 WAV。台語轉錄後是中文字，只能聽聲音分辨。",
)
async def internal_audio_language(request: Request, project_id: str = "default"):
    from core.gemini_credentials import project_model_scope
    from memory.audio_language_decision import detect_audio_language_async

    wav = await request.body()
    if not wav:
        raise HTTPException(status_code=400, detail="empty audio")
    try:
        with project_model_scope(project_id, kind="audio_language"):
            language = await detect_audio_language_async(wav)
    except Exception as exc:  # noqa: BLE001 - 判斷失敗不能讓 ASR 失敗
        logger.warning(json.dumps({"event": "audio_language_failed", "error_type": type(exc).__name__}))
        return {"language": None}
    return {"language": language}


@chat_router.post(
    "/internal/enrich",
    summary="內部對話豐富化",
    description="接收來自其他微服務的外部內容並作為系統訊息存入指定 Session 中。",
)
async def internal_enrich(payload: InternalEnrichRequest):
    items = _normalize_enriched_items(payload)
    if not items:
        raise HTTPException(status_code=400, detail="enriched_context 不可為空")

    session = get_or_create_session(payload.session_id, payload.persona_id, project_id=payload.project_id)
    for item in items:
        append_session_message(
            session.session_id,
            payload.persona_id,
            "system",
            _format_enriched_message(item, payload.media_refs),
            project_id=payload.project_id,
        )

    log_event("internal_enrich", trace_id=payload.trace_id, session_id=session.session_id, stored_count=len(items))
    return {"status": "ok", "trace_id": payload.trace_id, "session_id": session.session_id, "stored_count": len(items)}


@chat_router.websocket("/brain/internal/live/{relay_session_id}")
async def internal_live_bridge(websocket: WebSocket, relay_session_id: str):
    try:
        require_internal_token(websocket.headers.get(INTERNAL_TOKEN_HEADER, ""))
    except HTTPException:
        await websocket.close(code=1008, reason="invalid internal token")
        return
    vendor = websocket.headers.get(VENDOR_HEADER) == "1"
    await websocket.accept()
    state: dict[str, Any] = {
        "live_session": None,
        "args": {
            "client_id": relay_session_id,
            "persona_id": "default",
            "project_id": "default",
            "language": "",
            "user_id": websocket.headers.get("X-OpenVMan-User-ID", ""),
            "role": websocket.headers.get("X-OpenVMan-Role", ""),
            "principal_type": websocket.headers.get("X-Principal-Type", ""),
            "principal_id": websocket.headers.get("X-Principal-Id", ""),
            "vendor": vendor,
            "web_search_allowed": trusted_web_search_allowed(websocket.headers.get(WEB_SEARCH_HEADER)),
        },
        "session_id": relay_session_id,
        "client_disconnected": False,
    }

    # 回覆與語音轉錄由 GeminiLiveSession 自己存與封存；這裡再存一次會讓每輪
    # 回覆與記憶封存都重複（2026-09-22 起正式環境實際發生）。
    async def _event_sink(event: dict) -> None:
        if state["client_disconnected"]:
            return
        outgoing = vendor_live_event(event) if vendor else event
        if outgoing is None:
            return
        try:
            await websocket.send_json(outgoing)
        except (WebSocketDisconnect, RuntimeError):
            state["client_disconnected"] = True

    _IDLE_TIMEOUT = 300
    try:
        while True:
            try:
                payload = await asyncio.wait_for(websocket.receive_json(), timeout=_IDLE_TIMEOUT)
                await _dispatch_live_event(state, relay_session_id, _event_sink, payload)
            except asyncio.TimeoutError:
                break
    except WebSocketDisconnect:
        pass
    finally:
        if state["live_session"]:
            await state["live_session"].close()


async def _dispatch_live_event(state: dict, relay_id: str, sink, payload: dict) -> None:
    event = str(payload.get("event", "")).strip()
    if event == "relay_init":
        state["args"].update({
            "client_id": str(payload.get("client_id", relay_id)) or relay_id,
            "persona_id": str(payload.get("persona_id", "default")) or "default",
            "project_id": str(payload.get("project_id", "default")) or "default",
            "language": _locked_language(payload.get("language")),
        })
        if chat_id := str(payload.get("chat_session_id", "")).strip():
            state["session_id"] = chat_id
    if not state["live_session"]:
        await asyncio.to_thread(_ensure_live_session, state, relay_id, sink)
    if event == "relay_init":
        return
    live = state["live_session"]

    if event == "set_decision_debug":
        from safety.internal_auth import may_see_decision_debug

        allowed = not state["args"].get("vendor") and may_see_decision_debug(
            state["args"]["role"], state["args"]["principal_type"],
        )
        live.decision_debug_enabled = allowed and payload.get("enabled") is True
    elif event == "user_speak" and (text := str(payload.get("text", "")).strip()):
        live.debug_client_turn_id = payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else None
        # ephemeral=True 的視覺脈絡只餵給 AI，不落歷史（避免污染對話）。
        if payload.get("ephemeral"):
            await live.send_text_turn(text)
        else:
            speech_language = payload.get("speech_language")
            speech_language = speech_language if isinstance(speech_language, str) else None
            _save_user_message(state, text, speech_language)
            await live.send_text_turn(text, speech_language)
    elif event == "client_interrupt":
        await live.request_stop()
    elif event == "client_audio_chunk" and (audio := str(payload.get("audio_base64", "")).strip()):
        mime = str(payload.get("mime_type", "audio/pcm;rate=16000")).strip()
        await live.send_realtime_input(audio, mime)
    elif event == "client_audio_end":
        await live.send_turn_complete()


def _live_owner(args: dict[str, Any]) -> str:
    return principal_key(
        args.get("principal_type", ""), args.get("principal_id", ""), args.get("user_id", ""),
    )


def _ensure_session(state: dict[str, Any]) -> None:
    args = state["args"]
    session = get_or_create_session(
        state["session_id"], args["persona_id"], project_id=args["project_id"],
        owner=_live_owner(args),
    )
    state["session_id"] = session.session_id


def _ensure_live_session(state: dict[str, Any], relay_session_id: str, event_sink) -> None:
    if state["live_session"]:
        return
    _ensure_session(state)
    state["live_session"] = _build_live_session(
        relay_session_id,
        event_sink=event_sink,
        session_id=state["session_id"],
        **state["args"],
    )


def _save_user_message(state: dict[str, Any], text: str, language: str | None = None) -> None:
    # 前台送來的文字（打字或前台 ASR 的結果）在這裡存；Live 音訊由 GeminiLiveSession
    # 從轉錄存。language 是前台 ASR 聽出來的語言（例如台語）。
    args = state["args"]
    append_session_message(
        state["session_id"], args["persona_id"], "user", text,
        project_id=args["project_id"], language=language, owner=_live_owner(args),
    )


# ---------------------------------------------------------------------------
# Dreaming
# ---------------------------------------------------------------------------

@router.get(
    "/brain/dreaming/status",
    tags=["Dreaming"],
    summary="Dreaming 狀態",
    description="取得背景記憶整合系統的啟用狀態、上次執行結果與配置。\n\n**所需欄位**：\n- `project_id` (Query, str, 預設 'default'): 專案 ID",
)
async def dreaming_status(project_id: str = "default"):
    scheduler = _get_dreaming_scheduler()
    return scheduler.get_dreaming_status(project_id)


@router.post(
    "/brain/dreaming/run",
    tags=["Dreaming"],
    summary="手動觸發 Dreaming",
    description="手動執行一次完整的 Light → Deep → REM 記憶整合週期。專案關閉記憶時回傳 `skipped`。\n\n**所需欄位**：\n- `project_id` (Query, str, 預設 'default'): 專案 ID\n- `force` (Query, bool, 預設 false): 強制執行（忽略今日已執行檢查）",
)
async def dreaming_run(project_id: str = "default", force: bool = False):
    scheduler = _get_dreaming_scheduler()
    result = await asyncio.to_thread(
        scheduler.run_dreaming_cycle,
        project_id,
        force=force,
    )
    return result


@router.get(
    "/brain/dreaming/candidates",
    tags=["Dreaming"],
    summary="預覽候選記憶",
    description="預覽 Light Phase 產生的候選記憶列表（不會 promote）。\n\n**所需欄位**：\n- `project_id` (Query, str, 預設 'default'): 專案 ID",
)
async def dreaming_candidates(project_id: str = "default"):
    scheduler = _get_dreaming_scheduler()
    candidates = scheduler.get_candidates_preview(project_id)
    return {"candidates": candidates, "count": len(candidates)}


@router.get(
    "/brain/dreaming/report",
    tags=["Dreaming"],
    summary="最近 Deep Phase 報告",
    description="取得最近一次 Deep Phase 的執行報告。\n\n**所需欄位**：\n- `project_id` (Query, str, 預設 'default'): 專案 ID",
)
async def dreaming_report(project_id: str = "default"):
    scheduler = _get_dreaming_scheduler()
    content = scheduler.get_latest_report(project_id)
    if not content:
        return {"report": None, "message": "尚無報告"}
    return {"report": content}


router.include_router(chat_router)
