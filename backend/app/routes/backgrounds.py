"""Avatar stage background asset management API."""

from __future__ import annotations

import logging

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
)
from pydantic import BaseModel, Field

from app.auth.dependencies import (
    CurrentAccount,
    get_current_account,
    require_admin,
)
from app.auth.models import AccountRole, ResourceType, ResourceVisibility
from app.auth.project_resources import (
    effective_project_resources,
    unscoped_resource_sources,
)
from app.auth.resources import (
    ResourceAccess,
    ResourceNotFoundError,
    ensure_admin_may_change,
    require_upload_project,
    resolve_resource,
)
from app.auth.runtime import AuthRuntime, get_auth_runtime
from app.avatar.background_store import (
    AvatarBackgroundStore,
    BackgroundExists,
    BackgroundNotFound,
)
from app.avatar.background_validation import (
    InvalidBackgroundId,
    InvalidBackgroundUpload,
    normalize_background_id,
)
from app.config import get_tts_config
from app.utils.images import validate_image
from app.utils.log_safe import log_safe
from app.utils.upload import UploadLimitError, as_http_exception, read_upload_limited

logger = logging.getLogger("backend.backgrounds")
router = APIRouter()

_store: AvatarBackgroundStore | None = None


def get_store() -> AvatarBackgroundStore:
    global _store
    if _store is None:
        cfg = get_tts_config()
        _store = AvatarBackgroundStore(base_dir=cfg.avatar_backgrounds_dir)
    return _store


def reset_store() -> None:
    global _store
    _store = None


class UpdateLabelRequest(BaseModel):
    label: str = Field(..., min_length=1)


def _normalize_background_id_or_400(background_id: str) -> str:
    try:
        return normalize_background_id(background_id)
    except InvalidBackgroundId as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/v1/backgrounds", summary="列出 Avatar 背景")
async def list_backgrounds(
    project_id: str | None = None,
    current: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    if project_id:
        try:
            resolve_resource(
                runtime.resources,
                current.user,
                ResourceType.PROJECT,
                project_id,
                access=ResourceAccess.READ,
            )
        except ResourceNotFoundError:
            raise HTTPException(
                status_code=404,
                detail=f"專案不存在或無權限存取：{project_id}",
            )
        entries = effective_project_resources(
            runtime, current.user, project_id, ResourceType.AVATAR_BACKGROUND
        )
        entry_by_id = {e.resource_id: e for e in entries}
        backgrounds = []
        for bg in get_store().list_backgrounds():
            bid = bg.get("background_id")
            if bid in entry_by_id:
                entry = entry_by_id[bid]
                backgrounds.append({
                    **bg,
                    "source": entry.source,
                    "in_project_scope": entry.in_project_scope,
                })
        return {"backgrounds": backgrounds}

    sources = unscoped_resource_sources(
        runtime, current.user, ResourceType.AVATAR_BACKGROUND,
    )
    return {
        "backgrounds": [
            {
                **bg,
                "source": sources[bg["background_id"]][0],
                "owner_project_id": sources[bg["background_id"]][1],
            }
            for bg in get_store().list_backgrounds()
            if bg.get("background_id") in sources
        ]
    }


@router.post("/api/v1/backgrounds", summary="上傳 Avatar 背景")
async def create_background(
    background_id: str = Form(...),
    label: str = Form(""),
    image: UploadFile = File(...),
    project_id: str | None = Form(default=None),
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    cfg = get_tts_config()
    bid = _normalize_background_id_or_400(background_id)
    norm_project_id = project_id.strip() if project_id and project_id.strip() else None
    try:
        require_upload_project(_admin.user, norm_project_id, runtime.admin_scopes)
    except PermissionError:
        raise HTTPException(status_code=403, detail="受限管理員上傳時必須指定專案")
    if norm_project_id:
        project = runtime.resources.get(ResourceType.PROJECT, norm_project_id)
        if project is None:
            raise HTTPException(
                status_code=404,
                detail=f"專案不存在：{norm_project_id}",
            )
        if _admin.user.role is not AccountRole.ROOT:
            try:
                resolve_resource(
                    runtime.resources,
                    _admin.user,
                    ResourceType.PROJECT,
                    norm_project_id,
                    access=ResourceAccess.MUTATE,
                )
            except ResourceNotFoundError:
                raise HTTPException(
                    status_code=403,
                    detail=f"您沒有專案 {norm_project_id} 的管理權限",
                )

    existing = runtime.resources.get(ResourceType.AVATAR_BACKGROUND, bid)
    if existing is not None:
        if existing.owner_project_id is None:
            raise HTTPException(
                status_code=409,
                detail=f"背景 {bid} 已存在且為全域資源",
            )
        if existing.owner_project_id != norm_project_id:
            raise HTTPException(
                status_code=409,
                detail=f"背景 {bid} 已存在於其他專案",
            )

    try:
        image_bytes = await read_upload_limited(
            image, max_bytes=cfg.avatar_background_max_upload_bytes, label="背景圖",
        )
        validate_image(image_bytes, max_side=cfg.upload_image_max_side_px)
    except UploadLimitError as exc:
        raise as_http_exception(exc) from exc

    try:
        background = get_store().create_background(
            background_id=bid,
            label=label,
            image_bytes=image_bytes,
            filename=image.filename or "",
        )
        if existing is not None:
            runtime.resources.update_metadata(
                ResourceType.AVATAR_BACKGROUND,
                bid,
                {"label": label or bid},
            )
        else:
            visibility = (
                ResourceVisibility.PROJECT
                if norm_project_id
                else ResourceVisibility.SYSTEM_PUBLIC
            )
            runtime.resources.register(
                resource_type=ResourceType.AVATAR_BACKGROUND,
                resource_id=bid,
                owner_user_id=None,
                visibility=visibility,
                owner_project_id=norm_project_id,
                metadata={"label": label or bid},
            )
    except InvalidBackgroundUpload as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from exc
    except BackgroundExists as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "ok", "background": background}



def _ensure_may_change_background(
    runtime: AuthRuntime, admin: CurrentAccount, background_id: str,
) -> None:
    try:
        ensure_admin_may_change(
            admin.user,
            runtime.resources,
            ResourceType.AVATAR_BACKGROUND,
            background_id,
            runtime.admin_scopes,
        )
    except ResourceNotFoundError:
        raise HTTPException(status_code=404, detail=f"背景不存在：{background_id}")


@router.delete("/api/v1/backgrounds/{background_id}", summary="刪除 Avatar 背景")
async def delete_background(
    background_id: str,
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    bid = _normalize_background_id_or_400(background_id)
    _ensure_may_change_background(runtime, _admin, bid)
    try:
        get_store().delete_background(bid)
        try:
            runtime.resources.unregister(ResourceType.AVATAR_BACKGROUND, bid)
        except Exception as exc:
            logger.warning(
                "failed to unregister background resource %s: %s",
                log_safe(bid), log_safe(exc),
            )
    except BackgroundNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "ok", "background_id": bid}


@router.patch("/api/v1/backgrounds/{background_id}", summary="更新 Avatar 背景顯示名稱")
async def update_background_label(
    background_id: str,
    payload: UpdateLabelRequest,
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    bid = _normalize_background_id_or_400(background_id)
    _ensure_may_change_background(runtime, _admin, bid)
    label = payload.label.strip()
    if not label:
        raise HTTPException(status_code=400, detail="label 不可為空")
    try:
        background = get_store().update_label(bid, label)
        try:
            runtime.resources.upsert_system_resource(
                resource_type=ResourceType.AVATAR_BACKGROUND,
                resource_id=bid,
                metadata={"label": label},
            )
        except Exception as exc:
            logger.warning(
                "failed to update background metadata %s: %s",
                log_safe(bid), log_safe(exc),
            )
    except BackgroundNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "ok", "background": background}
