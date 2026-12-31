"""HTTP routes a load test account may call: the official frontend's Q&A flow, nothing else.

壓測帳號的工作階段是掃 QR 的任何人都拿得到的；就算只授權測試專案，專案讀權限
也能匯出整個專案的對話、讀知識文件原文。所以只放官方前台問答流程會打的路徑
（frontend_access），其餘一律 403。
"""

from __future__ import annotations

from .frontend_access import frontend_route

LOADTEST_DENIED_DETAIL = "壓測帳號只能使用前台問答。"


def loadtest_route_allowed(method: str, path: str) -> bool:
    return frontend_route(method, path)
