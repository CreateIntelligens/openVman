"""HTTP routes a load test account may call: the official frontend's Q&A flow, nothing else.

壓測帳號的工作階段是掃 QR 的任何人都拿得到的；就算只授權測試專案，專案讀權限
也能匯出整個專案的對話、讀知識文件原文。所以跟廠商帳號一樣改成白名單：只放官方
前台（frontend/app/src、frontend/shared）問答流程實際會打的路徑，其餘一律 403。
前台把 403 換成整頁「權限不足」，漏放前台會打的路徑整頁就壞掉，加路徑前先查前台。

WebSocket 不經 HTTP middleware：即時語音（/api/v1/ws/{client_id}）與串流辨識
（/api/v1/asr/stream）各自在連線時驗身分與專案授權，見 app/gateway。
"""

from __future__ import annotations

import re

LOADTEST_DENIED_DETAIL = "壓測帳號只能使用前台問答。"

_EXACT: frozenset[tuple[str, str]] = frozenset({
    # 自己的帳號：auth/session 是公開路徑，不經這裡；登出在 src/api/auth.ts。
    ("GET", "/api/v1/auth/me"),
    ("POST", "/api/v1/auth/logout"),
    # 規格要求放行的唯讀能力查詢；官方前台目前沒有呼叫。
    ("GET", "/api/v1/me/capabilities"),
    # 前台設定跟帳號走（src/stores/useSettingsStore.ts 讀與存）。壓測帳號當共用訪客：
    # 讀回空的、存了不落地，見 settings_routes._shared_by_visitors。
    ("GET", "/api/v1/settings/my-preferences"),
    ("PUT", "/api/v1/settings/my-preferences"),
    # 辨識引擎選擇（shared/speech/asr/client.ts），同樣不落地。
    ("GET", "/api/v1/settings/my-asr-provider"),
    ("PUT", "/api/v1/settings/my-asr-provider"),
    # 開場載入（src/composables/useAvatarBootstrap.ts）：專案、人設、聲音、背景。
    ("GET", "/api/v1/projects"),
    ("GET", "/api/v1/personas"),
    ("GET", "/api/v1/tts/providers"),
    ("GET", "/api/v1/backgrounds"),
    # 人物清單（src/composables/useAvatarCatalogCore.ts）。
    ("GET", "/api/v1/avatar"),
    # 各人物的嘴型引擎（src/composables/useAvatarCatalog.ts），跟人物清單一起取。
    ("GET", "/api/v1/avatar/mouth-engines"),
    # 開場白（src/composables/greeting.ts）。
    ("GET", "/api/v1/personas/greeting"),
    # 語言分流上限（src/composables/useLanguageRoutes.ts）。
    ("GET", "/api/v1/language-routes"),
    # 建議問題與快速問答（src/composables/useSuggestedQuestions.ts、
    # src/components/controls/QuickQaPanel.vue）。
    ("GET", "/api/v1/knowledge/qa/nodes"),
    # 文字問答（src/composables/useAvatarTextTurn.ts）。
    ("POST", "/api/v1/chat"),
    ("POST", "/api/v1/chat/stream"),
    # 回答送達確認（src/composables/useAvatarTextTurn.ts 以 `${chatEndpoint}/accept` 組出，
    # 字串 grep 不到）；被擋前台會把這輪當成中斷、不出聲。
    ("POST", "/api/v1/chat/accept"),
    # 語音合成（src/composables/useTtsStreamer.ts：IndexTTS 串流與其他引擎整段）。
    ("POST", "/api/v1/tts/stream"),
    ("POST", "/v1/audio/speech"),
    # 整段辨識（shared/speech/asr/client.ts）。
    ("POST", "/api/v1/asr/transcribe"),
    # 講話打斷判斷（src/composables/useAvatarVoiceInput.ts）。
    ("POST", "/api/v1/voice/interrupt"),
    # 鏡頭（src/composables/useAvatarCamera.ts、useAvatarVisualInput.ts）。
    ("GET", "/api/v1/vision/health"),
    ("POST", "/api/v1/vision/describe"),
    ("POST", "/api/v1/vision/reset"),
    # 每輪耗時與前台事件（src/composables/useTurnTiming.ts、useClientDiagnostics.ts）。
    ("POST", "/api/v1/metrics/turn"),
    ("POST", "/api/v1/metrics/client-event"),
})

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 專案可用的人物、聲音、背景（src/composables/useAvatarBootstrap.ts）。
    ("GET", re.compile(r"/api/v1/projects/[^/]+/resources")),
    # 快速問答展開一個節點（src/components/controls/QuickQaPanel.vue）。
    ("GET", re.compile(r"/api/v1/knowledge/qa/nodes/[^/]+/merged")),
    # 回答裡附的圖片（src/components/chat/ChatPanel.vue）。
    ("GET", re.compile(r"/api/v1/knowledge/qa/images/[^/]+")),
    # 背景圖檔（/api/v1/backgrounds 回的網址；src/api/http.ts 的 LOCAL_FORBIDDEN_PREFIXES）。
    ("GET", re.compile(r"/static/backgrounds/[^/]+/.+")),
)


def loadtest_route_allowed(method: str, path: str) -> bool:
    method = method.upper()
    if (method, path) in _EXACT:
        return True
    if any(segment in {".", ".."} for segment in path.split("/")):
        return False
    return any(
        method == allowed and pattern.fullmatch(path)
        for allowed, pattern in _PATTERNS
    )
