"""Validate identity context injected by the trusted Backend facade."""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import Header, HTTPException

from config import get_settings

INTERNAL_TOKEN_HEADER = "X-Internal-Token"
USER_ID_HEADER = "X-OpenVMan-User-ID"
USER_ROLE_HEADER = "X-OpenVMan-Role"
PROJECT_ID_HEADER = "X-OpenVMan-Project-ID"
WEB_SEARCH_HEADER = "X-OpenVMan-Web-Search"
PRINCIPAL_TYPE_HEADER = "X-Principal-Type"
PRINCIPAL_ID_HEADER = "X-Principal-Id"


@dataclass(frozen=True, slots=True)
class TrustedRequestContext:
    user_id: str
    role: str
    project_id: str
    # Backend 沒帶主體標頭時（舊版本或內部呼叫）退回帳號主體，
    # 這樣帳本欄位永遠有值，不必在查詢端處理空字串。
    principal_type: str = "user"
    principal_id: str = ""
    web_search_allowed: bool | None = None


def require_internal_token(
    token: str = Header("", alias=INTERNAL_TOKEN_HEADER),
) -> None:
    expected = get_settings().gateway_internal_token
    if not expected or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=403, detail="invalid internal token")


def trusted_request_context(
    token: str = Header("", alias=INTERNAL_TOKEN_HEADER),
    user_id: str = Header("", alias=USER_ID_HEADER),
    role: str = Header("", alias=USER_ROLE_HEADER),
    project_id: str = Header("", alias=PROJECT_ID_HEADER),
    principal_type: str = Header("", alias=PRINCIPAL_TYPE_HEADER),
    principal_id: str = Header("", alias=PRINCIPAL_ID_HEADER),
    web_search: str | None = Header(None, alias=WEB_SEARCH_HEADER),
) -> TrustedRequestContext:
    require_internal_token(token)
    if not user_id or not role or not project_id:
        raise HTTPException(status_code=403, detail="missing trusted request context")
    return TrustedRequestContext(
        user_id=user_id,
        role=role,
        project_id=project_id,
        principal_type=_header_value(principal_type) or "user",
        principal_id=_header_value(principal_id) or user_id,
        web_search_allowed=trusted_web_search_allowed(
            web_search if isinstance(web_search, str) else None,
        ),
    )


def trusted_web_search_allowed(value: str | None) -> bool | None:
    """Read the Backend capability after validating the internal token."""
    # 舊版 Backend 與內部呼叫未帶標頭時，沿用原本的廠商限制與 Brain 全域開關。
    return None if value is None else value == "1"


def _header_value(value: object) -> str:
    """Tolerate direct calls that omit the optional principal headers.

    FastAPI 只有在解析請求時才會把 Header() 預設值換成字串；程式碼直接
    呼叫這個函式時拿到的是 Header 物件本身，當成空值處理。
    """
    return value if isinstance(value, str) else ""


def principal_key(principal_type: str, principal_id: str, user_id: str = "") -> str:
    """The caller as ``<type>:<id>`` (``user:<id>``, ``api_key:<id>``…), or "" when unknown.

    文字問答、回合確認與即時語音都用這一個寫法記對話的開啟者；壓測關閉時
    Backend 照同樣的字串（``user:<帳號 id>``）請 Brain 刪對話，寫法不同就刪不到。
    """
    resolved_id = (principal_id or user_id).strip()
    if not resolved_id:
        return ""
    return f"{(principal_type or 'user').strip()}:{resolved_id}"


def may_see_decision_debug(role: str, principal_type: str) -> bool:
    """判讀面板（情緒機率、模型名稱、檢索判斷）只給管理者的正式登入。

    Embed／API 金鑰帶的是擁有者的角色，公開嵌入的訪客不能因此看到；臨時與一般帳號
    多半是展場訪客。前台照同一規則不顯示按鈕，這裡是不信任前端的那一道。
    """
    return role in {"admin", "root"} and (principal_type or "user") == "user"
