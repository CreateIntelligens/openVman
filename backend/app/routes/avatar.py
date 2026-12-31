"""Avatar character asset management API (prefix /api/v1/avatar)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.auth.dependencies import CurrentAccount, get_current_account, require_admin
from app.auth.models import (
    AccountRole,
    ResourceType,
    ResourceVisibility,
    has_mouth_engine_access,
)
from app.auth.project_resources import (
    effective_project_resources,
    unscoped_resource_sources,
)
from app.auth.resources import (
    ResourceAccess,
    ResourceNotFoundError,
    ensure_admin_may_change,
    require_upload_project,
    resolve_admin_scope,
    resolve_resource,
)
from app.auth.repository_errors import ResourceConflictError
from app.auth.runtime import AuthRuntime, get_auth_runtime
from app.avatar import jobs as avatar_jobs
from app.avatar.gnm_sidecar import GnmDataError
from app.avatar.store import (
    MOUTH_ENGINE_ORIGINAL,
    MOUTH_ENGINE_V2,
    MOUTH_ENGINES,
    AvatarStore,
    CharacterExists,
    CharacterNotFound,
    RenderDataMissing,
    current_mouth_engine,
)
from app.avatar.validation import (
    InvalidCharId,
    InvalidUpload,
    normalize_char_id,
    validate_data_bytes,
    validate_video_bytes,
)
from app.config import get_tts_config
from app.utils.log_safe import log_safe
from app.utils.upload import (
    UploadLimitError,
    as_http_exception,
    cleanup_temp_path,
    format_limit,
    persist_upload_to_tempfile,
    read_upload_limited,
)

logger = logging.getLogger("backend.avatar")
router = APIRouter()

_store: AvatarStore | None = None


def get_store() -> AvatarStore:
    global _store
    if _store is None:
        cfg = get_tts_config()
        _store = AvatarStore(base_dir=cfg.avatar_assets_dir)
    return _store


def reset_store() -> None:
    """Test hook — drop the cached store so a new base_dir takes effect."""
    global _store
    _store = None


class RenameRequest(BaseModel):
    new_char_id: str = Field(..., min_length=1)


class UpdateLabelRequest(BaseModel):
    label: str = Field(..., min_length=1)


class UpdateMouthEngineRequest(BaseModel):
    engine: str = Field(..., description="original（預設）、v2 或 gnm；舊名稱 experimental 等同 v2")


def _normalize_char_id_or_400(char_id: str) -> str:
    try:
        return normalize_char_id(char_id)
    except InvalidCharId as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _read_upload_pair(
    video: UploadFile, data: UploadFile, *, max_bytes: int,
) -> tuple[bytes, bytes]:
    """Read both files against one shared budget, stopping as soon as it runs out."""
    try:
        video_bytes = await read_upload_limited(video, max_bytes=max_bytes)
        data_bytes = await read_upload_limited(
            data, max_bytes=max_bytes - len(video_bytes),
        )
    except UploadLimitError as exc:
        raise HTTPException(
            status_code=413,
            detail=f"上傳檔案過大（影片與驅動資料合計上限 {format_limit(max_bytes)}）",
        ) from exc
    return video_bytes, data_bytes


def _resolve_upload_project(
    runtime: AuthRuntime, admin: CurrentAccount, project_id: str | None,
) -> str | None:
    """Normalize the target project and check the admin may write to it."""
    norm_project_id = project_id.strip() if project_id and project_id.strip() else None
    try:
        require_upload_project(admin.user, norm_project_id, runtime.admin_scopes)
    except PermissionError:
        raise HTTPException(status_code=403, detail="受限管理員上傳時必須指定專案")
    if not norm_project_id:
        return None
    if runtime.resources.get(ResourceType.PROJECT, norm_project_id) is None:
        raise HTTPException(status_code=404, detail=f"專案不存在：{norm_project_id}")
    if admin.user.role is not AccountRole.ROOT:
        try:
            resolve_resource(
                runtime.resources,
                admin.user,
                ResourceType.PROJECT,
                norm_project_id,
                access=ResourceAccess.MUTATE,
            )
        except ResourceNotFoundError:
            raise HTTPException(
                status_code=403,
                detail=f"您沒有專案 {norm_project_id} 的管理權限",
            )
    return norm_project_id


def _ensure_may_change_character(
    runtime: AuthRuntime, admin: CurrentAccount, char_id: str,
) -> None:
    try:
        ensure_admin_may_change(
            admin.user,
            runtime.resources,
            ResourceType.AVATAR_CHARACTER,
            char_id,
            runtime.admin_scopes,
        )
    except ResourceNotFoundError:
        raise HTTPException(status_code=404, detail=f"角色不存在：{char_id}")


def _refuse_foreign_row(
    runtime: AuthRuntime, char_id: str, project_id: str | None,
) -> None:
    """Refuse to take over a leftover resource row of another project.

    檔案沒了但資源列還在（例如刪除時撤銷登錄失敗）時，新角色會沿用那一列的
    歸屬，等於把角色放進別的專案。
    """
    existing = runtime.resources.get(ResourceType.AVATAR_CHARACTER, char_id)
    if existing is not None and existing.owner_project_id != project_id:
        raise HTTPException(status_code=409, detail=f"角色 ID 已被使用：{char_id}")


def _register_new_character(
    runtime: AuthRuntime, char_id: str, label: str, project_id: str | None,
) -> None:
    """Register an uploaded character; a leftover row is reused only when it is the same."""
    visibility = ResourceVisibility.PROJECT if project_id else ResourceVisibility.SYSTEM_PUBLIC
    metadata: dict[str, object] = {"label": label} if label else {}
    try:
        runtime.resources.register(
            resource_type=ResourceType.AVATAR_CHARACTER,
            resource_id=char_id,
            owner_user_id=None,
            visibility=visibility,
            owner_project_id=project_id,
            metadata=metadata,
        )
    except ResourceConflictError:
        row = runtime.resources.get(ResourceType.AVATAR_CHARACTER, char_id)
        if row is None or (row.owner_project_id, row.visibility) != (project_id, visibility):
            raise
        logger.warning("character reuses a leftover registration char_id=%s", log_safe(char_id))
        runtime.resources.update_metadata(ResourceType.AVATAR_CHARACTER, char_id, metadata)


def _job_in_scope(
    runtime: AuthRuntime, admin: CurrentAccount, job: dict,
) -> bool:
    scope = resolve_admin_scope(admin.user, runtime.admin_scopes)
    if not scope.scoped:
        return True
    project_id = job.get("project_id")
    return bool(project_id) and scope.allows(ResourceType.PROJECT, project_id)


def _personas_bound_to(char_id: str) -> list[str]:
    """Ask brain which personas are bound to this char_id.

    Fail safe: on brain error we raise (503) so we never delete a
    possibly-bound character silently.
    """
    cfg = get_tts_config()
    url = f"{cfg.brain_url}/brain/personas"
    try:
        resp = httpx.get(
            url,
            params={"project_id": "default"},
            headers={"X-Internal-Token": cfg.gateway_internal_token},
            timeout=5.0,
        )
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"無法向 brain 確認 persona 綁定，操作中止：{exc}",
        ) from exc
    personas = resp.json().get("personas", [])
    return [p["persona_id"] for p in personas if p.get("avatar_char_id") == char_id]


def _guard_not_bound(char_id: str) -> None:
    bound = _personas_bound_to(char_id)
    if bound:
        raise HTTPException(
            status_code=409,
            detail=f"角色 {char_id} 仍被以下 persona 綁定，請先解除綁定：{', '.join(bound)}",
        )


@router.get("/api/v1/avatar", summary="列出 Avatar 角色")
async def list_characters(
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
            runtime, current.user, project_id, ResourceType.AVATAR_CHARACTER
        )
        entry_by_id = {e.resource_id: e for e in entries}
        characters = []
        for character in get_store().list_characters():
            cid = character.get("char_id")
            if cid in entry_by_id:
                entry = entry_by_id[cid]
                characters.append({
                    **character,
                    "source": entry.source,
                    "in_project_scope": entry.in_project_scope,
                })
        return {"characters": characters}

    sources = unscoped_resource_sources(
        runtime, current.user, ResourceType.AVATAR_CHARACTER,
    )
    return {
        "characters": [
            {
                **character,
                "source": sources[character["char_id"]][0],
                "owner_project_id": sources[character["char_id"]][1],
            }
            for character in get_store().list_characters()
            if character.get("char_id") in sources
        ]
    }


@router.post("/api/v1/avatar", summary="上傳新 Avatar 角色")
async def create_character(
    char_id: str = Form(...),
    label: str = Form(""),
    video: UploadFile = File(...),
    data: UploadFile = File(...),
    project_id: str | None = Form(default=None),
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    cfg = get_tts_config()
    cid = _normalize_char_id_or_400(char_id)
    norm_project_id = _resolve_upload_project(runtime, _admin, project_id)
    _refuse_foreign_row(runtime, cid, norm_project_id)

    video_bytes, data_bytes = await _read_upload_pair(
        video, data, max_bytes=cfg.avatar_max_upload_bytes,
    )

    try:
        validate_video_bytes(video_bytes, filename=video.filename or "")
        validate_data_bytes(data_bytes, filename=data.filename or "")
    except InvalidUpload as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from exc

    store = get_store()
    try:
        character = store.create_character(
            char_id=cid, label=label, video_bytes=video_bytes, data_bytes=data_bytes
        )
    except CharacterExists as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        _register_new_character(runtime, cid, label, norm_project_id)
    except Exception as exc:
        # 沒登錄的人物誰都讀不到：把檔案收回，同一個 ID 才能重新上傳。
        logger.exception("character_register_failed char_id=%s", log_safe(cid))
        store.delete_character(cid)
        if isinstance(exc, ResourceConflictError):
            raise HTTPException(status_code=409, detail=f"角色 ID 已被使用：{cid}") from exc
        raise HTTPException(status_code=500, detail="角色登錄失敗，沒有建立，請再上傳一次") from exc
    return {"status": "ok", "character": character}


@router.post("/api/v1/avatar/jobs", summary="從影片產生 Avatar 角色")
async def create_character_job(
    char_id: str = Form(...),
    label: str = Form(""),
    video: UploadFile = File(...),
    project_id: str | None = Form(default=None),
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    """把一段無聲正面影片或一張正面人像交給 avatar-pipeline，轉好後自動建成角色。

    影片（mp4／mov／m4v／webm）上限 AVATAR_SOURCE_MAX_UPLOAD_BYTES、長度上限
    AVATAR_SOURCE_MAX_DURATION_SECONDS；圖片（png／jpg／webp，依 magic bytes 判斷）
    上限 AVATAR_SOURCE_IMAGE_MAX_UPLOAD_BYTES，不檢查時長。過大 413、格式不符 415。

    回傳 job_id；用 GET /api/v1/avatar/jobs/{job_id} 追進度，state 變成 done
    時角色已經建好並登錄到指定專案。
    """
    cfg = get_tts_config()
    cid = _normalize_char_id_or_400(char_id)
    norm_project_id = _resolve_upload_project(runtime, _admin, project_id)
    if get_store().exists(cid):
        raise HTTPException(status_code=409, detail=f"角色已存在：{cid}")

    source_name = video.filename or "source.mp4"
    # 暫存檔直接放在工作目錄，驗完搬進 job 資料夾不必跨檔案系統複製。
    jobs_dir = Path(cfg.avatar_jobs_dir)
    jobs_dir.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    max_bytes, kind_label = avatar_jobs.source_upload_limit(source_name, cfg)
    try:
        tmp_path, _ = await persist_upload_to_tempfile(
            video,
            suffix=".upload",
            max_bytes=max_bytes,
            dir=str(jobs_dir),
            label=kind_label,
        )
        suffix = await asyncio.to_thread(
            avatar_jobs.validate_source_file, tmp_path, filename=source_name, cfg=cfg,
        )
        job = await avatar_jobs.submit_job(
            char_id=cid,
            label=label,
            project_id=norm_project_id,
            visibility=(
                ResourceVisibility.PROJECT
                if norm_project_id
                else ResourceVisibility.SYSTEM_PUBLIC
            ),
            created_by=_admin.user.id,
            source_name=source_name,
            source_path=tmp_path,
            suffix=suffix,
        )
        tmp_path = None
    except UploadLimitError as exc:
        raise as_http_exception(exc) from exc
    except avatar_jobs.InvalidSource as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from exc
    except avatar_jobs.QueueUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    finally:
        await video.close()
        cleanup_temp_path(tmp_path)
    return {"status": "queued", "job": job}


@router.get("/api/v1/avatar/jobs", summary="列出影片轉換工作")
async def list_character_jobs(
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    try:
        jobs = await avatar_jobs.list_jobs(store=get_store(), runtime=runtime)
        gnm_available = await avatar_jobs.gnm_available()
    except avatar_jobs.QueueUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "jobs": [job for job in jobs if _job_in_scope(runtime, _admin, job)],
        "gnm_available": gnm_available,
    }


@router.get("/api/v1/avatar/jobs/{job_id}", summary="查詢影片轉換工作")
async def get_character_job(
    job_id: str,
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    try:
        job = await avatar_jobs.get_job(job_id, store=get_store(), runtime=runtime)
    except avatar_jobs.QueueUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if job is None or not _job_in_scope(runtime, _admin, job):
        raise HTTPException(status_code=404, detail=f"工作不存在：{job_id}")
    return {"job": job}


@router.post("/api/v1/avatar/jobs/{job_id}/retry", summary="重跑失敗的 gnm 產製")
async def retry_gnm_job(
    job_id: str,
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    try:
        job = await avatar_jobs.get_job(job_id, store=get_store(), runtime=runtime)
        if job is None or not _job_in_scope(runtime, _admin, job):
            raise HTTPException(status_code=404, detail=f"工作不存在：{job_id}")
        _ensure_may_change_character(runtime, _admin, job["char_id"])
        retried = await avatar_jobs.retry_gnm_job(job_id, store=get_store())
    except avatar_jobs.QueueUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except avatar_jobs.JobPending as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if retried is None:
        raise HTTPException(status_code=404, detail=f"工作不存在：{job_id}")
    return {"status": "ok", "job": retried}


@router.delete("/api/v1/avatar/jobs/{job_id}", summary="刪除影片轉換工作紀錄")
async def delete_character_job(
    job_id: str,
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    try:
        job = await avatar_jobs.get_job(job_id, store=get_store(), runtime=runtime)
        if job is None or not _job_in_scope(runtime, _admin, job):
            raise HTTPException(status_code=404, detail=f"工作不存在：{job_id}")
        removed = await avatar_jobs.delete_job(job_id)
    except avatar_jobs.QueueUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail=f"工作不存在：{job_id}")
    return {"status": "ok"}


@router.delete("/api/v1/avatar/{char_id}", summary="刪除 Avatar 角色")
async def delete_character(
    char_id: str,
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    cid = _normalize_char_id_or_400(char_id)
    _ensure_may_change_character(runtime, _admin, cid)
    store = get_store()
    if not store.exists(cid):
        raise HTTPException(status_code=404, detail=f"角色不存在：{cid}")
    _guard_not_bound(cid)
    try:
        store.delete_character(
            cid,
            unregister=lambda: runtime.resources.unregister(ResourceType.AVATAR_CHARACTER, cid),
        )
    except CharacterNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("character_delete_failed char_id=%s", log_safe(cid))
        raise HTTPException(status_code=500, detail="角色刪除失敗，角色還在，請再試一次") from exc
    return {"status": "ok", "char_id": cid}


@router.patch("/api/v1/avatar/{char_id}", summary="更新 Avatar 角色顯示名稱")
async def update_character_label(
    char_id: str,
    payload: UpdateLabelRequest,
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    cid = _normalize_char_id_or_400(char_id)
    _ensure_may_change_character(runtime, _admin, cid)
    label = payload.label.strip()
    if not label:
        raise HTTPException(status_code=400, detail="label 不可為空")
    try:
        character = get_store().update_label(cid, label)
    except CharacterNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "ok", "character": character}


def _visible_character_ids(
    runtime: AuthRuntime, current: CurrentAccount, project_id: str | None,
) -> set[str]:
    """Same visibility as `GET /api/v1/avatar`, so this endpoint never shows more."""
    if project_id:
        try:
            resolve_resource(
                runtime.resources, current.user, ResourceType.PROJECT, project_id,
                access=ResourceAccess.READ,
            )
        except ResourceNotFoundError:
            raise HTTPException(
                status_code=404, detail=f"專案不存在或無權限存取：{project_id}",
            )
        return {
            entry.resource_id
            for entry in effective_project_resources(
                runtime, current.user, project_id, ResourceType.AVATAR_CHARACTER
            )
        }
    return set(unscoped_resource_sources(runtime, current.user, ResourceType.AVATAR_CHARACTER))


def _mouth_engine_choices(info: dict[str, Any]) -> list[str]:
    # gnm 還沒開放給前台自己選；人物本來就設成 gnm 時照人物設定即可。
    return [MOUTH_ENGINE_ORIGINAL, *([MOUTH_ENGINE_V2] if info["has_render_data"] else [])]


@router.get("/api/v1/avatar/mouth-engines", summary="列出各 Avatar 角色的嘴型引擎設定")
async def list_mouth_engines(
    project_id: str | None = None,
    current: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    """每個看得到的角色用哪個嘴型引擎。

    獨立端點：`GET /api/v1/avatar` 的回應格式不變，舊的呼叫方不受影響。
    `mouth_engine` 是管理員替人物設的；有切換權限的帳號另外拿到 `choices`，是這個人物
    可以自己改用的引擎。沒有 `choices` 就只能照人物設定。
    """
    visible = _visible_character_ids(runtime, current, project_id)
    can_choose = current.embed_key is None and has_mouth_engine_access(current.user)
    return {
        "engines": {
            char_id: {**info, "choices": _mouth_engine_choices(info)} if can_choose else info
            for char_id, info in get_store().list_mouth_info().items()
            if char_id in visible
        }
    }


@router.put("/api/v1/avatar/{char_id}/mouth-engine", summary="切換 Avatar 角色嘴型引擎")
def update_character_mouth_engine(
    char_id: str,
    payload: UpdateMouthEngineRequest,
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    cid = _normalize_char_id_or_400(char_id)
    _ensure_may_change_character(runtime, _admin, cid)
    if current_mouth_engine(payload.engine) not in MOUTH_ENGINES:
        raise HTTPException(status_code=400, detail=f"engine 只能是 {', '.join(MOUTH_ENGINES)}")
    try:
        info = get_store().set_mouth_engine(cid, payload.engine)
    except CharacterNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RenderDataMissing as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "ok", "char_id": cid, **info}


# 實際檔案約 1～1.3 MB。
GNM_MAX_UPLOAD_BYTES = 8 * 1024 * 1024


@router.put("/api/v1/avatar/{char_id}/gnm-data", summary="上傳 Avatar 角色的照片人物資料（gnm）")
async def upload_character_gnm_data(
    char_id: str,
    data: UploadFile = File(...),
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    """只存檔，不切換引擎；切換另外用 `mouth-engine`。"""
    cid = _normalize_char_id_or_400(char_id)
    _ensure_may_change_character(runtime, _admin, cid)
    try:
        payload = await read_upload_limited(data, max_bytes=GNM_MAX_UPLOAD_BYTES, label="照片人物資料")
        # 解壓與檢查會佔 CPU，不能卡住同一個 worker 上的對話。
        info = await asyncio.to_thread(get_store().save_gnm_data, cid, payload)
    except UploadLimitError as exc:
        raise as_http_exception(exc) from exc
    except CharacterNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GnmDataError as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from exc
    return {"status": "ok", "char_id": cid, **info}


@router.post("/api/v1/avatar/{char_id}/gnm-jobs", summary="用一張照片為 Avatar 角色產生 gnm 資料")
async def create_gnm_job(
    char_id: str,
    photo: UploadFile = File(...),
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    """排一件 gnm 產製，約 7～12 分鐘；用 GET /api/v1/avatar/jobs/{job_id} 追進度。

    只產生資料，不切換引擎，失敗也不影響原版。照片限 png／jpg／webp，上限同圖片來源。
    """
    cfg = get_tts_config()
    cid = _normalize_char_id_or_400(char_id)
    _ensure_may_change_character(runtime, _admin, cid)
    store = get_store()
    if not store.exists(cid):
        raise HTTPException(status_code=404, detail=f"角色不存在：{cid}")
    made_at = store.made_at(cid)
    resource = runtime.resources.get(ResourceType.AVATAR_CHARACTER, cid)
    jobs_dir = Path(cfg.avatar_jobs_dir)
    jobs_dir.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        tmp_path, _ = await persist_upload_to_tempfile(
            photo, suffix=".upload", max_bytes=cfg.avatar_source_image_max_upload_bytes,
            dir=str(jobs_dir), label="圖片",
        )
        suffix = await asyncio.to_thread(avatar_jobs.validate_photo_file, tmp_path, cfg=cfg)
        job = await avatar_jobs.submit_gnm_job(
            char_id=cid,
            label=store.get_character(cid)["label"],
            project_id=resource.owner_project_id if resource else None,
            created_by=_admin.user.id,
            source_name=photo.filename or "photo",
            source_path=tmp_path,
            suffix=suffix,
            made_at=made_at,
        )
        tmp_path = None
    except UploadLimitError as exc:
        raise as_http_exception(exc) from exc
    except avatar_jobs.QueueUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except avatar_jobs.JobPending as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        cleanup_temp_path(tmp_path)
    return {"status": "ok", "job": job}


@router.post("/api/v1/avatar/{char_id}/rename", summary="重命名 Avatar 角色")
async def rename_character(
    char_id: str,
    payload: RenameRequest,
    _admin: CurrentAccount = Depends(require_admin),
    runtime: AuthRuntime = Depends(get_auth_runtime),
):
    cid = _normalize_char_id_or_400(char_id)
    new_cid = _normalize_char_id_or_400(payload.new_char_id)
    _ensure_may_change_character(runtime, _admin, cid)
    store = get_store()
    if not store.exists(cid):
        raise HTTPException(status_code=404, detail=f"角色不存在：{cid}")
    _guard_not_bound(cid)
    if runtime.resources.get(ResourceType.AVATAR_CHARACTER, new_cid) is not None:
        raise HTTPException(status_code=409, detail=f"角色 ID 已被使用：{new_cid}")
    try:
        character = store.rename_character(cid, new_cid)
    except CharacterExists as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CharacterNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        # 就地改 ID，授權、管理員上限、專案指派跟著搬，歸屬不變。
        moved = runtime.resources.rename(ResourceType.AVATAR_CHARACTER, cid, new_cid)
    except Exception as exc:
        # 資源列搬不過去就把檔案改回來，不留下沒有登錄的角色。
        store.rename_character(new_cid, cid)
        logger.warning("character rename rolled back: %s", exc)
        raise HTTPException(status_code=500, detail="角色改名失敗，已還原") from exc
    if not moved:
        # 從沒登錄過的舊角色，照舊登錄成全域素材。
        try:
            runtime.resources.register(
                resource_type=ResourceType.AVATAR_CHARACTER,
                resource_id=new_cid,
                owner_user_id=None,
                visibility=ResourceVisibility.SYSTEM_PUBLIC,
            )
        except Exception as exc:
            store.rename_character(new_cid, cid)
            if isinstance(exc, ResourceConflictError):
                logger.warning("character rename lost its new id to another char_id=%s", log_safe(new_cid))
                raise HTTPException(
                    status_code=409, detail=f"角色 ID 已被使用：{new_cid}",
                ) from exc
            logger.exception("character_register_failed char_id=%s", log_safe(new_cid))
            raise HTTPException(status_code=500, detail="角色改名失敗，已還原") from exc
    return {"status": "ok", "character": character}
