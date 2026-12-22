"""Rebuild a trial key's chat request from the few fields a visitor may set.

金鑰在瀏覽器裡，等於公開：陌生人可以自己組請求。只留白名單欄位，Brain 之後多收什麼
欄位，試用都不會跟著開放（例如 metadata 可以夾帶不受字數限制的原始訊息）。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any

from .errors import TrialError

# 訊息另外限字數；這裡擋的是整份請求。
CHAT_BODY_MAX_BYTES = 16 * 1024
_TEXT_FIELDS = ("project_id", "persona_id", "language", "preferred_language")
# Brain 的 session_id 格式與長度上限（safety/guardrails.py）。
_SESSION_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")


def visitor_chat_body(
    payload: dict[str, Any] | None, *, key_id: str, max_chars: int,
) -> bytes:
    message = payload.get("message") if payload is not None else None
    if payload is None or not isinstance(message, str):
        raise TrialError("INVALID_INPUT")
    if len(message) > max_chars:
        raise TrialError("MESSAGE_TOO_LONG", f"訊息最多 {max_chars} 字，請縮短後再送出。")
    fields = {
        name: payload[name] for name in _TEXT_FIELDS
        if isinstance(payload.get(name), str)
    }
    return json.dumps({
        **fields, "message": message, "session_id": _own_session(payload.get("session_id"), key_id),
    }).encode()


def _own_session(session_id: object, key_id: str) -> str:
    """Keep every visitor's conversations apart inside the shared company project.

    Brain 只認 session_id，不看是誰開的；上傳前所有訪客共用一個專案，帶別人的 session_id
    就會讀到別人的對話。前綴由金鑰算出，訪客換不掉；回傳給頁面的也是帶前綴的，原樣送回
    來時不再加一次。
    """
    prefix = f"t{hashlib.sha256(key_id.encode()).hexdigest()[:16]}-"
    if session_id is None or session_id == "":
        return prefix + uuid.uuid4().hex
    if not isinstance(session_id, str):
        raise TrialError("INVALID_INPUT")
    own = session_id if session_id.startswith(prefix) else prefix + session_id
    if not _SESSION_ID.fullmatch(own):
        raise TrialError("INVALID_INPUT", "session_id 格式不正確。")
    return own
