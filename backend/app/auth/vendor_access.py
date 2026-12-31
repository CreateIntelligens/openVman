"""HTTP routes exposed to a vendor account, after authentication."""

import re
from collections.abc import Mapping
from typing import Any

from .dependencies import AuthTransport, CurrentAccount
from .frontend_access import frontend_route

VENDOR_HEADER = "X-OpenVMan-Vendor"

#: 用帳密登入的工作階段；API 金鑰不算。
_SIGNED_IN = frozenset({AuthTransport.COOKIE, AuthTransport.BEARER})

# File operations from the knowledge page use a separate URL namespace.
# The upstream can share its implementation because it also checks the resolved path.
KNOWLEDGE_DOCUMENT_ROUTES = {
    "/knowledge/base/document": "/knowledge/document",
    "/knowledge/base/document/meta": "/knowledge/document/meta",
    "/knowledge/base/directory": "/knowledge/directory",
    "/knowledge/base/move": "/knowledge/move",
}

_GET = frozenset({
    "/auth/me", "/auth/admin-me", "/projects", "/uploads/limits",
    "/personas", "/personas/soul", "/personas/agents", "/personas/guardrails",
    "/chat/history", "/chat/modes", "/sessions", "/sessions/export",
    "/knowledge/base/documents", "/knowledge/base/document", "/knowledge/qa",
    "/knowledge/qa/questions", "/knowledge/qa/nodes", "/knowledge/qa/sync-status",
    "/knowledge/qa/export",
    "/knowledge/settings", "/knowledge/raw/pending", "/knowledge/raw/commit/status",
})
_POST = frozenset({
    "/auth/logout", "/auth/password",
    "/chat", "/chat/stream", "/chat/accept",
    "/knowledge/base/directory", "/knowledge/base/move", "/knowledge/note",
    "/knowledge/upload", "/knowledge/raw/upload", "/knowledge/raw/preview", "/knowledge/raw/commit",
    "/knowledge/fetch",
    "/knowledge/qa/nodes", "/knowledge/qa/nodes/adopt-source",
    "/knowledge/qa/questions/move",
    "/knowledge/qa/images",
})
# 廠商可改個性與說話方式（SOUL.md）與工作規則（AGENTS.md）；保護規則只讀。
_PUT = frozenset({
    "/personas/soul", "/personas/agents", "/knowledge/base/document", "/knowledge/settings",
    "/knowledge/qa/questions",
})
_DELETE = frozenset({
    "/knowledge/base/document", "/knowledge/base/directory", "/knowledge/raw/pending",
})
_ROUTES: Mapping[str, frozenset[str]] = {
    "GET": _GET,
    "POST": _POST,
    "PUT": _PUT,
    "PATCH": frozenset({"/knowledge/base/document/meta"}),
    "DELETE": _DELETE,
}
_PROJECT_DETAIL = re.compile(r"/projects/[^/]+")
_QA_RESOURCE = re.compile(r"/knowledge/qa/(nodes|images)/([^/]+)(?:/([^/]+))?")
_QA_METHODS = {
    ("nodes", None): frozenset({"PATCH", "DELETE"}),
    ("nodes", "merged"): frozenset({"GET", "PUT"}),
    ("nodes", "entries"): frozenset({"POST", "DELETE"}),
    ("nodes", "move"): frozenset({"POST"}),
    ("nodes", "reorder"): frozenset({"POST"}),
    ("nodes", "ingest-source"): frozenset({"POST"}),
    ("images", None): frozenset({"GET", "DELETE"}),
}


def vendor_route_allowed(method: str, path: str) -> bool:
    if not path.startswith("/api/v1/"):
        return False
    path = path.removeprefix("/api/v1")
    if method == "GET" and _PROJECT_DETAIL.fullmatch(path):
        return True
    if path in _ROUTES.get(method, ()):
        return True
    match = _QA_RESOURCE.fullmatch(path)
    if match is None:
        return False
    kind, identifier, action = match.groups()
    return identifier not in {".", ".."} and method in _QA_METHODS.get((kind, action), ())


def vendor_request_allowed(current: CurrentAccount, method: str, path: str) -> bool:
    """The vendor's admin pages, plus the frontend for a person who signed in.

    代發的 API 金鑰只有後台四頁的端點：語音合成、辨識這些會花資源的端點不能跟著金鑰流出去。
    """
    if vendor_route_allowed(method, path):
        return True
    if current.transport not in _SIGNED_IN:
        return False
    # 前台沒有用到，會列出引擎設定與專案限制。
    if path == "/api/v1/me/capabilities":
        return False
    # 離開展示模式要再輸入一次自己的密碼（src/api/auth.ts）。
    return (method, path) == ("POST", "/api/v1/auth/verify-password") or frontend_route(method, path)


def is_vendor_knowledge_path(value: Any) -> bool:
    if not isinstance(value, str) or value != value.strip():
        return False
    parts = value.split("/")
    return len(parts) >= 2 and parts[0] == "knowledge" and all(
        part and not part.startswith(".") and part not in {"graphify-out", "_catalog.yaml"}
        for part in parts[1:]
    )
