"""Cap the request body of a few routes before FastAPI parses it."""

from __future__ import annotations

from collections.abc import Callable

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import get_tts_config
from app.trial.errors import DOCUMENT_PATH, SPEECH_PATH, TrialError, is_trial_path

# 這兩個路由只收專案名稱或專案 ID；FastAPI 解析型別化 body 前會先把整份讀進來，
# 不先限制的話，一個超大的請求要等全部讀完才會被擋。
PROJECT_BODY_MAX_BYTES = 64 * 1024
# multipart 的邊界與欄位標頭；檔案本身的精確大小由路由再算一次。
_MULTIPART_OVERHEAD_BYTES = 64 * 1024


def _trial_document_limit() -> int:
    return get_tts_config().trial_upload_max_bytes + _MULTIPART_OVERHEAD_BYTES


def _trial_speech_limit() -> int:
    return get_tts_config().trial_speech_max_bytes + _MULTIPART_OVERHEAD_BYTES


_LIMITED: dict[tuple[str, str], Callable[[], int]] = {
    ("POST", "/api/v1/projects"): lambda: PROJECT_BODY_MAX_BYTES,
    ("DELETE", "/api/v1/projects"): lambda: PROJECT_BODY_MAX_BYTES,
    ("POST", DOCUMENT_PATH): _trial_document_limit,
    ("POST", SPEECH_PATH): _trial_speech_limit,
}


class ProjectBodyLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = (
            _LIMITED.get((scope["method"], scope["path"])) if scope["type"] == "http" else None
        )
        if limit is None:
            await self.app(scope, receive, send)
            return
        max_bytes = limit()
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > max_bytes:
            await _too_large(scope, receive, send)
            return
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > max_bytes:
                await _too_large(scope, receive, send)
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


async def _too_large(scope: Scope, receive: Receive, send: Send) -> None:
    content = {"detail": "request body too large"}
    if is_trial_path(scope["path"]):
        content = TrialError("FILE_TOO_LARGE").body()
    response = JSONResponse(status_code=413, content=content)
    await response(scope, receive, send)
