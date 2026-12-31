"""The caller's own ASR engine choice and front-end settings.

前台設定（`/my-preferences`）跟著帳號存，換電腦、換瀏覽器也在；只收白名單內的欄位。

沒選過的人用部署設定的 ASR_PROVIDER（.env）。以前後台還有一個「全站預設引擎」
可以蓋過它，2026-09-24 拔掉：一個人的選擇不該由後台替所有人決定，要換引擎就
自己選（管理者在帳號頁決定每個帳號能選哪些）。

白名單一律在後端比對：前端送什麼都要對照管理者開放的清單，否則使用者改一
個請求就能繞過後台設定。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.config import get_tts_config
from app.engine_availability import offline_engines

from .asr_selection import (
    asr_user_choices as _asr_user_choices,
    permitted_asr_preference,
)
from .dependencies import CurrentAccount, get_current_account
from .models import has_mouth_engine_access
from .runtime import AuthRuntime, get_auth_runtime

settings_router = APIRouter(prefix="/api/v1/settings", tags=["Settings"])


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MyAsrProviderProfile(_StrictModel):
    """The caller's own engine choice."""

    # 空字串代表沒選過，用部署預設（effective 會是那個引擎）。
    value: str
    effective: str
    allowed: list[str]
    # allowed 裡目前探測離線或斷路器冷卻中的引擎 id；留在 allowed 讓前台顯示為停用。
    offline: list[str] = Field(default_factory=list)


class UpdateMyAsrProviderRequest(_StrictModel):
    value: str


@settings_router.get("/my-asr-provider", response_model=MyAsrProviderProfile)
def get_my_asr_provider(
    account: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> MyAsrProviderProfile:
    """Any signed-in user may read their own choice."""
    allowed = _asr_user_choices(runtime, account.user)
    stored = runtime.account_access.get_asr_provider(account.user.id)
    # 選過但之後被管理者關閉的引擎不該繼續生效，否則關閉形同虛設。
    effective = (
        permitted_asr_preference(runtime, account.user, stored)
        or get_tts_config().asr_provider
    )
    offline = offline_engines("asr", allowed)
    return MyAsrProviderProfile(
        value=stored, effective=effective, allowed=allowed, offline=offline,
    )


@settings_router.put("/my-asr-provider", response_model=MyAsrProviderProfile)
def set_my_asr_provider(
    body: UpdateMyAsrProviderRequest,
    account: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> MyAsrProviderProfile:
    """Pick an engine for this account's own chat.

    白名單在後端把關：前端送什麼都要對照管理者開放的清單，否則使用者改一
    個 API 請求就能繞過後台設定。空字串代表改回部署預設。
    """
    allowed = _asr_user_choices(runtime, account.user)
    if body.value and body.value not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"asr provider must be one of: {', '.join(allowed)}",
        )
    # 壓測帳號是掃 QR 的人輪流共用的：選擇不落地，不會帶給下一位（同 _shared_by_visitors；
    # 嵌入金鑰碰不到這條路由）。從沒存過，讀回來就是部署預設。
    if not account.user.loadtest:
        runtime.account_access.set_asr_provider(account.user.id, body.value)
    return get_my_asr_provider(account=account, runtime=runtime)


# 前台設定視窗能存的欄位，對應 frontend/app/src/stores/useSettingsStore.ts 的 SettingsState。
# 只收這些：這張表每個帳號都能寫，不能變成任意資料的儲存空間。
MOUTH_ENGINE_PREFERENCE = "mouthEngine"
#: 空字串是照人物設定。
MOUTH_ENGINE_PREFERENCES = frozenset({"", "original", "v2"})
PREFERENCE_KEYS = frozenset({
    "ttsProvider", "characterId", "projectId", "personaId", "voiceMode",
    "ttsVoice", "backgroundId", "backgroundUrl", "backgroundFit",
    "cameraPreviewScale", "replyMode", "lockedLanguage", MOUTH_ENGINE_PREFERENCE,
})
# 前台拿掉 3D 模式後不再用的欄位。舊版前台快取可能還會送，寫入時直接丟掉，
# 不回 422，免得整份設定存不進去。
_RETIRED_PREFERENCE_KEYS = frozenset({"renderMode", "vrmAvatarId"})
_PREFERENCE_VALUE_MAX_CHARS = 2048


class MyPreferences(_StrictModel):
    """Front-end settings saved for this account, keyed like the settings store."""

    values: dict[str, str]


def _shared_by_visitors(account: CurrentAccount) -> bool:
    # 嵌入金鑰是很多訪客共用一個帳號，壓測的 5 個帳號也是掃 QR 的人輪流共用；
    # 存下來會把上一位訪客的選擇帶給下一位。不回 403：前台遇到 403 會把整頁換成
    # 「權限不足」，這裡只是不存而已。
    return account.embed_key is not None or account.user.loadtest


@settings_router.get("/my-preferences", response_model=MyPreferences)
def get_my_preferences(
    account: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> MyPreferences:
    """Settings this account saved on any device."""
    if _shared_by_visitors(account):
        return MyPreferences(values={})
    stored = runtime.account_access.get_preferences(account.user.id)
    # 白名單縮過的欄位可能還留在舊資料裡，回傳時一併濾掉。
    return MyPreferences(values={
        key: str(value) for key, value in stored.items()
        # 權限收回後，以前存的嘴型引擎不能繼續生效。
        if key in PREFERENCE_KEYS and (key != MOUTH_ENGINE_PREFERENCE or has_mouth_engine_access(account.user))
    })


@settings_router.put("/my-preferences", response_model=MyPreferences)
def update_my_preferences(
    body: MyPreferences,
    account: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> MyPreferences:
    """Merge the fields the user just applied; fields not sent are kept."""
    if _shared_by_visitors(account):
        return MyPreferences(values={})
    values = {
        key: value for key, value in body.values.items()
        if key not in _RETIRED_PREFERENCE_KEYS
    }
    unknown = sorted(set(values) - PREFERENCE_KEYS)
    if unknown:
        raise HTTPException(status_code=422, detail=f"unknown preference keys: {', '.join(unknown)}")
    engine = values.get(MOUTH_ENGINE_PREFERENCE, "")
    if engine not in MOUTH_ENGINE_PREFERENCES:
        raise HTTPException(status_code=422, detail="mouthEngine must be original, v2 or empty")
    if engine and not has_mouth_engine_access(account.user):
        # 不回 403：前台遇到 403 會把整頁換成「權限不足」。不存就不會生效，其他欄位照存。
        del values[MOUTH_ENGINE_PREFERENCE]
    too_long = sorted(k for k, v in values.items() if len(v) > _PREFERENCE_VALUE_MAX_CHARS)
    if too_long:
        raise HTTPException(status_code=422, detail=f"preference values too long: {', '.join(too_long)}")
    merged = runtime.account_access.merge_preferences(account.user.id, values)
    return MyPreferences(values={
        key: str(value) for key, value in merged.items() if key in PREFERENCE_KEYS
    })
