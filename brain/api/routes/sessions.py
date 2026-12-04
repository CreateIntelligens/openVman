from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from infra.datetime_utils import utc_now_iso
from memory.memory import (
    delete_session_for_project,
    get_session_store,
    list_sessions_for_project,
)
from protocol.history import serialize_history_messages
from safety.vendor_access import VendorRequest, vendor_chat_history, vendor_session_summary
from safety.internal_auth import require_internal_token
from safety.observability import log_event, log_exception

router = APIRouter(
    prefix="/brain",
    tags=["Memory & Sessions"],
    dependencies=[Depends(require_internal_token)],
)


# 對話紀錄的保存期限，跟 JTAI 的後台一致：查得到半年，只載得回三個月。
# 兩個數字不同是刻意的——看是為了查問題，下載是把資料帶離系統。
_HISTORY_MAX_MONTHS = 6
_EXPORT_MAX_MONTHS = 3
# 一次查詢的起迄最長幾個月（VH-453）。
_HISTORY_RANGE_MONTHS = 3
# 日期以台北時間判斷。用 UTC 會讓早上八點前的「今天」算成昨天，使用者選了
# 今天卻查不到剛剛的對話。
_TZ_TAIPEI = timezone(timedelta(hours=8))


def _shift_months(day: date, months: int) -> date:
    """Same day-of-month N months later (negative: earlier), clamped to month length.

    3/31 往回一個月沒有 2/31，取當月最後一天。直接加減 30*N 天會讓界線隨月份
    長度漂移，使用者看到的「半年」「三個月」會前後差好幾天。
    """
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _today() -> date:
    return datetime.now(_TZ_TAIPEI).date()


def _months_ago(months: int, base: datetime | None = None) -> date:
    """Return the same day-of-month N months back, clamped to month length."""
    return _shift_months((base or datetime.now(_TZ_TAIPEI)).date(), -months)


# 後台的起訖欄位是日期時間（datetime-local），送來的是 2026-11-27T00:00 或帶秒數；
# 儲存層本來就會照時分秒篩，這裡只負責擋掉格式錯的值與超出保留期的日期。
_BOUNDARY_FORMATS = ("%Y-%m-%d", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S")


def _parse_boundary(value: str) -> date | None:
    """Date part of a date or local datetime boundary, None when the format is invalid."""
    text = value.strip().replace(" ", "T")
    for fmt in _BOUNDARY_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _validate_date_range(
    date_from: str | None,
    date_to: str | None,
    *,
    max_months: int,
    limit_msg: str,
) -> None:
    """Reject ranges that reach past the retention window."""
    minimum = _months_ago(max_months)
    parsed_from: date | None = None
    if date_from:
        parsed_from = _parse_boundary(date_from)
        if parsed_from is None:
            raise HTTPException(
                status_code=400,
                detail="無效的開始日期格式，請使用 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM[:SS]",
            )
        if parsed_from < minimum:
            raise HTTPException(status_code=400, detail=limit_msg)
    if date_to:
        parsed_to = _parse_boundary(date_to)
        if parsed_to is None:
            raise HTTPException(
                status_code=400,
                detail="無效的結束日期格式，請使用 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM[:SS]",
            )
        if parsed_from and parsed_to < parsed_from:
            raise HTTPException(
                status_code=400, detail="結束日期不能早於開始日期",
            )


def _history_range(date_from: str | None, date_to: str | None) -> tuple[str, str]:
    """Validated query range for the session list: within 6 months, at most 3 months long.

    VH-453：起迄都要在近半年內，區間最長三個月，前後端都要擋。少給的那一端照
    「最長三個月」補上，不給就是最近三個月，讓沒帶日期的呼叫端（聊天頁的對話清單、
    剛打開的對話紀錄頁）照常拿得到資料，又不會一次撈出超過三個月。
    """
    _validate_date_range(
        date_from, date_to,
        max_months=_HISTORY_MAX_MONTHS,
        limit_msg="查詢區間限制為近 6 個月內",
    )
    today = _today()
    minimum = _shift_months(today, -_HISTORY_MAX_MONTHS)
    parsed_from = _parse_boundary(date_from) if date_from else None
    parsed_to = _parse_boundary(date_to) if date_to else None
    if parsed_to is not None and (parsed_to < minimum or parsed_to > today):
        raise HTTPException(status_code=400, detail="查詢區間限制為近 6 個月內")
    if parsed_from is not None and parsed_from > today:
        raise HTTPException(status_code=400, detail="查詢區間限制為近 6 個月內")
    if parsed_from is not None and parsed_to is not None:
        if parsed_to > _shift_months(parsed_from, _HISTORY_RANGE_MONTHS):
            raise HTTPException(status_code=400, detail="查詢起迄最長 3 個月")
        return date_from or "", date_to or ""
    if parsed_from is not None:
        end = min(_shift_months(parsed_from, _HISTORY_RANGE_MONTHS), today)
        return date_from or "", end.isoformat()
    if parsed_to is not None:
        start = max(_shift_months(parsed_to, -_HISTORY_RANGE_MONTHS), minimum)
        return start.isoformat(), date_to or ""
    return _shift_months(today, -_HISTORY_RANGE_MONTHS).isoformat(), today.isoformat()


@router.get("/sessions", summary="列出對話 Session")
async def list_sessions(
    project_id: str = "default",
    persona_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    search: str | None = None,
    language: str | None = None,
    vendor: VendorRequest = False,
):
    date_from, date_to = _history_range(date_from, date_to)
    try:
        sessions = list_sessions_for_project(
            project_id=project_id,
            persona_id=persona_id,
            date_from=date_from,
            date_to=date_to,
            search=search,
            language=language,
        )
    except Exception as exc:
        log_exception("list_sessions_error", exc)
        raise HTTPException(status_code=500, detail="無法讀取 session 列表") from exc
    if vendor:
        sessions = [vendor_session_summary(session) for session in sessions]
    return {"sessions": sessions, "session_count": len(sessions)}


def _parse_session_ids(raw_session_ids: str | None) -> set[str] | None:
    if raw_session_ids is None:
        return None
    return {
        session_id
        for value in raw_session_ids.split(",")
        if (session_id := value.strip())
    }


@router.get("/sessions/export", summary="匯出對話 Session")
def export_sessions(
    project_id: str = "default",
    persona_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    search: str | None = None,
    session_ids: str | None = None,
    simple: bool = False,
    language: str | None = None,
    vendor: VendorRequest = False,
) -> dict[str, Any]:
    _validate_date_range(
        date_from, date_to,
        max_months=_EXPORT_MAX_MONTHS,
        limit_msg="下載區間限制為近三個月內",
    )
    # 不填起始日就等於從頭撈，那會讓限制形同虛設，所以補上界線。
    date_from = date_from or _months_ago(_EXPORT_MAX_MONTHS).isoformat()
    try:
        store = get_session_store(project_id=project_id)
        summaries = store.list_sessions(
            persona_id=persona_id,
            date_from=date_from,
            date_to=date_to,
            search=search,
            language=language,
        )
        selected_ids = _parse_session_ids(session_ids)
        if selected_ids is not None:
            summaries = [
                summary
                for summary in summaries
                if str(summary["session_id"]) in selected_ids
            ]

        exported_sessions: list[dict[str, Any]] = []
        total_messages = 0
        for summary in summaries:
            summary_persona_id = str(summary["persona_id"])
            raw_messages = store.list_conversation_messages(
                str(summary["session_id"]), persona_id=summary_persona_id,
            )
            messages = vendor_chat_history(raw_messages) if vendor else serialize_history_messages(raw_messages)
            if simple:
                # 給人看或匯入試算表用：只留誰、說了什麼、何時說。
                messages = [
                    {
                        "role": message.get("role"),
                        "content": message.get("content"),
                        "created_at": message.get("created_at"),
                    }
                    for message in messages
                ]
            total_messages += len(messages)
            exported_sessions.append(
                {
                    **(vendor_session_summary(summary) if vendor else summary),
                    "messages": messages,
                }
            )
    except Exception as exc:
        log_exception("export_sessions_error", exc)
        raise HTTPException(status_code=500, detail="無法匯出 session") from exc

    return {
        "exported_at": utc_now_iso(),
        "project_id": project_id,
        "persona_id": persona_id,
        "sessions": exported_sessions,
        "total_messages": total_messages,
        "total_sessions": len(exported_sessions),
    }


@router.delete("/sessions/{session_id}", summary="刪除對話 Session")
async def delete_session(session_id: str, project_id: str = "default"):
    deleted = delete_session_for_project(project_id=project_id, session_id=session_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Session 不存在")
    log_event("session_deleted", session_id=session_id, project_id=project_id)
    return {"status": "ok", "session_id": session_id}


class BatchDeleteBody(BaseModel):
    session_ids: list[str] = Field(..., min_length=1, max_length=500)


@router.post("/sessions/batch-delete", summary="一次刪除多筆對話 Session")
async def batch_delete_sessions(body: BatchDeleteBody, project_id: str = "default"):
    # 逐筆刪、逐筆回報：部分不存在不該讓整批失敗，前端才能只移除真的刪掉的列。
    deleted: list[str] = []
    missing: list[str] = []
    for session_id in dict.fromkeys(sid.strip() for sid in body.session_ids if sid.strip()):
        if delete_session_for_project(project_id=project_id, session_id=session_id):
            deleted.append(session_id)
        else:
            missing.append(session_id)
    log_event(
        "sessions_batch_deleted", project_id=project_id,
        deleted=len(deleted), missing=len(missing),
    )
    return {"status": "ok", "deleted": deleted, "missing": missing}


class RecallToggleBody(BaseModel):
    disabled: bool


@router.post(
    "/sessions/{session_id}/recall-toggle", summary="切換 Session 的 Auto Recall 開關"
)
async def recall_toggle(
    session_id: str, body: RecallToggleBody, project_id: str = "default"
):
    store = get_session_store(project_id=project_id)
    store.set_recall_disabled(session_id, body.disabled)
    log_event(
        "recall_toggled",
        session_id=session_id,
        project_id=project_id,
        disabled=body.disabled,
    )
    return {"session_id": session_id, "recall_disabled": body.disabled}
