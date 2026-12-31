"""The account the host nginx uses for key-less intranet speech calls.

金鑰放在主機 nginx，內網誰都等於拿著它，所以這個帳號只能打語音 API：不看它被授權了
什麼，其他路徑（含 WebSocket）一律 403。
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from starlette.requests import HTTPConnection

from .models import UserRecord

SPEECH_API_PREFIX = "/api/speech/v1"
SPEECH_API_PATHS = frozenset({
    f"{SPEECH_API_PREFIX}/audio/transcriptions",
    f"{SPEECH_API_PREFIX}/audio/speech",
    f"{SPEECH_API_PREFIX}/models",
    f"{SPEECH_API_PREFIX}/voices",
})


def is_speech_service(user: UserRecord, config: Any) -> bool:
    name = getattr(config, "speech_api_service_username", "")
    if not isinstance(name, str) or not name.strip():
        return False
    return user.username_normalized == name.strip().casefold()


def ensure_speech_service_route(
    user: UserRecord, config: Any, connection: HTTPConnection,
) -> None:
    if is_speech_service(user, config) and connection.scope["path"] not in SPEECH_API_PATHS:
        raise HTTPException(status_code=403, detail="這個帳號只能使用語音 API。")
