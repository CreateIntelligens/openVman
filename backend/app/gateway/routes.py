"""Gateway HTTP routes — upload, health, and admin endpoints."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import uuid
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from app import language_routes as language_routes_mod
from app.auth.dependencies import CurrentAccount, get_current_account, require_admin
from app.auth.models import ResourceType, is_at_least_admin
from app.auth.policy import is_vendor_account
from app.auth.resources import ResourceAccess, ResourceNotFoundError, resolve_resource
from app.auth.runtime import AuthRuntime, get_auth_runtime
from app.auth.vendor_access import VENDOR_HEADER
from app.brain_proxy import _http as _brain_http
from app.config import get_tts_config
from app.error_payloads import upload_failed_response, upload_rejected_response
from app.gateway.crawl_adapter import CrawlResult, fetch_page
from app.gateway.ingestion import ingest_document
from app.gateway.ingestion_youtube import (
    YouTubeTranscriptError,
    fetch_transcript,
    fetch_video_metadata,
    is_youtube_url,
)
from app.gateway.job_status import get_job_status, set_job_status
from app.gateway.queue import DLQ_KEY, enqueue_job
from app.gateway.redis_pool import get_redis
from app.gateway.temp_storage import get_temp_storage
from app.gateway.worker import process_media
from app.utils import media as media_mod
from app.utils.document_checks import check_document_upload, require_document_suffix
from app.utils.images import validate_image_file
from app.utils.log_safe import log_safe
from app.utils.upload import (
    MIB,
    UnsupportedUploadError,
    UploadLimitError,
    UploadTooLargeError,
    cleanup_temp_path,
    persist_upload_to_tempfile,
    read_upload_limited,
)

logger = logging.getLogger("gateway.routes")
router = APIRouter()

_KNOWLEDGE_PASSTHROUGH_SUFFIXES = frozenset({".md", ".txt", ".csv"})


def _trusted_brain_headers(
    current: CurrentAccount,
    project_id: str,
    internal_token: str,
) -> dict[str, str]:
    return {
        "X-Internal-Token": internal_token,
        "X-OpenVMan-User-ID": current.user.id,
        "X-OpenVMan-Role": current.user.role.value,
        "X-OpenVMan-Project-ID": project_id,
        **({VENDOR_HEADER: "1"} if is_vendor_account(current.user) else {}),
    }


def _require_project_edit(
    runtime: AuthRuntime,
    current: CurrentAccount,
    project_id: str,
) -> None:
    try:
        resolve_resource(
            runtime.resources,
            current.user,
            ResourceType.PROJECT,
            project_id,
            access=ResourceAccess.EDIT_KNOWLEDGE,
        )
    except ResourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Resource not found") from exc


_OFFICE_MIME_SUFFIXES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
}


def _validate_media_upload(path: str, mime_type: str, cfg: Any) -> str:
    """Check the stored upload's real content; return the MIME type to keep."""
    family = mime_type.split("/", 1)[0]
    if family == "image":
        return validate_image_file(path, max_side=cfg.upload_image_max_side_px)
    if family == "video":
        probe = media_mod.probe_media(path)
        if not probe.has_video:
            raise UnsupportedUploadError("影片裡沒有影像軌")
        media_mod.require_duration(
            probe, max_seconds=cfg.gateway_video_max_duration_seconds, what="影片",
        )
        return mime_type
    if family == "audio":
        probe = media_mod.probe_media(path)
        if not probe.has_audio:
            raise UnsupportedUploadError("音檔裡沒有音訊")
        media_mod.require_duration(
            probe, max_seconds=cfg.asr_max_duration_seconds, what="音檔",
        )
        return mime_type
    if mime_type == "application/pdf":
        check_document_upload(path, ".pdf", cfg=cfg)
    elif mime_type in _OFFICE_MIME_SUFFIXES:
        check_document_upload(path, _OFFICE_MIME_SUFFIXES[mime_type], cfg=cfg)
    return mime_type


async def _process_media_sync(data: dict[str, Any]) -> None:
    """Sync fallback: run process_media in-process when no queue is available."""
    await process_media({}, data)


async def _prepare_passthrough_upload(
    upload: UploadFile,
    *,
    max_bytes: int,
    cfg: Any,
) -> tuple[str, bytes, str]:
    try:
        suffix = require_document_suffix(upload.filename or "")
        content = await read_upload_limited(upload, max_bytes=max_bytes)
        check_document_upload(io.BytesIO(content), suffix, cfg=cfg)
        return (
            upload.filename or "",
            content,
            upload.content_type or "application/octet-stream",
        )
    finally:
        await upload.close()


def _should_passthrough_knowledge_upload(upload: UploadFile) -> bool:
    return Path(upload.filename or "").suffix.lower() in _KNOWLEDGE_PASSTHROUGH_SUFFIXES


async def _prepare_document_upload(
    upload: UploadFile,
    *,
    cfg: Any,
    brain_client: httpx.AsyncClient,
    brain_url: str,
    markdown_target_dir: str,
    project_id: str,
    max_bytes: int,
    headers: dict[str, str],
) -> tuple[str, bytes, str]:
    safe_stem = Path(upload.filename or "document").stem or "document"
    trace_id = uuid.uuid4().hex
    tmp_path: str | None = None

    try:
        suffix = require_document_suffix(upload.filename or "")
        tmp_path, _ = await persist_upload_to_tempfile(
            upload,
            suffix=suffix,
            max_bytes=max_bytes,
        )
        await asyncio.to_thread(check_document_upload, tmp_path, suffix, cfg=cfg)
        await _upload_raw_artifact(
            brain_client,
            brain_url=brain_url,
            file_path=tmp_path,
            original_filename=upload.filename or Path(tmp_path).name,
            target_dir=markdown_target_dir,
            project_id=project_id,
            headers=headers,
        )
        result = await asyncio.to_thread(
            ingest_document, tmp_path, trace_id=trace_id, cfg=cfg, project_id=project_id,
        )
        return (
            f"{safe_stem}.md",
            result.content.encode("utf-8"),
            "text/markdown",
        )
    finally:
        await upload.close()
        cleanup_temp_path(tmp_path)


class InvalidTargetDirError(ValueError):
    """target_dir 試圖跳出 knowledge／raw 區。"""


def _clean_target_dir(target_dir: str) -> list[str]:
    cleaned = target_dir.strip()
    if cleaned.startswith("/") or "\\" in cleaned or ":" in cleaned:
        raise InvalidTargetDirError("target_dir 必須是知識庫內的相對路徑")
    if not cleaned:
        return []
    parts = cleaned.rstrip("/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise InvalidTargetDirError("target_dir 不可包含 . 或 .. 片段")
    if parts[0] in ("knowledge", "raw"):
        return parts[1:]
    return parts


def _build_raw_target_dir(target_dir: str) -> str:
    parts = _clean_target_dir(target_dir)
    return "/".join(["raw", *parts]).rstrip("/") or "raw"


def _build_markdown_target_dir(target_dir: str) -> str:
    parts = _clean_target_dir(target_dir)
    return "/".join(["knowledge", *parts]).rstrip("/") or "knowledge/ingested"


def _swap_extension_for_markdown(client_relative: str, markdown_filename: str) -> str:
    """Re-attach the directory part of ``client_relative`` to a ``.md`` filename.

    ``client_relative`` carries the original folder structure (e.g.
    ``subdir/report.pdf``); ``markdown_filename`` is the converted leaf name
    (e.g. ``report.md``). The result preserves directories so the brain stores
    the markdown at ``subdir/report.md``.
    """
    if not client_relative:
        return markdown_filename
    parent = Path(client_relative).parent.as_posix()
    if parent in ("", "."):
        return markdown_filename
    return f"{parent}/{markdown_filename}"


async def _upload_raw_artifact(
    client: httpx.AsyncClient,
    *,
    brain_url: str,
    file_path: str,
    original_filename: str,
    target_dir: str,
    project_id: str,
    headers: dict[str, str],
) -> None:
    # 以檔案串流轉送，不再把整個原始檔讀回記憶體。
    with Path(file_path).open("rb") as raw_file:
        response = await client.post(
            f"{brain_url}/brain/knowledge/raw/upload",
            files={
                "files": (
                    Path(original_filename).name,
                    raw_file,
                    "application/octet-stream",
                )
            },
            data={
                "target_dir": _build_raw_target_dir(target_dir),
                "project_id": project_id,
            },
            headers=headers,
        )
    response.raise_for_status()


def _vendor_upload_failure(status_code: int) -> JSONResponse:
    detail = "沒有權限使用這個功能。" if status_code == 403 else "無法上傳檔案，請確認檔案後再試。"
    return JSONResponse(status_code=status_code, content={"detail": detail})


def _relay_brain_response(resp: httpx.Response, *, vendor: bool = False) -> Response:
    if vendor and resp.is_error:
        return _vendor_upload_failure(resp.status_code)
    content_type = resp.headers.get("content-type", "")
    if "application/json" in content_type:
        return JSONResponse(status_code=resp.status_code, content=resp.json())
    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=content_type or None,
    )


def _error_response(status_code: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": error, **extra})


@router.post(
    "/api/v1/uploads",
    tags=["Uploads"],
    summary="上傳檔案",
    description="上傳圖文、語音等檔案至暫存區，並排入背景處理隊列。\n\n**所需欄位**：\n- `file` (Form, UploadFile): 欲上傳的檔案\n- `session_id` (Query, str): 指派歸屬的 Session ID\n- `project_id` (Query, str, 選填): 語音轉寫套用這個專案的 ASR 限制；Embed key 一律用金鑰綁定的專案",
)
async def upload(
    file: UploadFile = File(...),
    session_id: str = Query(...),
    project_id: str = Query(""),
    current: CurrentAccount = Depends(get_current_account),
) -> JSONResponse:
    cfg = get_tts_config()
    storage = get_temp_storage()
    job_id = uuid.uuid4().hex
    trace_id = uuid.uuid4().hex

    # 1-3. Quota, MIME, and Size checks
    quota = storage.check_quota()
    mime_type = file.content_type or "application/octet-stream"

    if not quota.ok:
        return upload_failed_response(status_code=413, error="storage_quota_exceeded", usage_mb=quota.usage_mb, limit_mb=quota.limit_mb)
    if mime_type not in cfg.supported_mime_types:
        return upload_failed_response(
            status_code=415,
            error="unsupported_mime_type",
            detail="不支援的檔案類型",
            mime_type=mime_type,
        )

    # 4. 邊收邊數，超過上限立刻停；再依實際內容（不是 Content-Type）驗格式與時長。
    tmp_path: str | None = None
    try:
        tmp_path, _size = await persist_upload_to_tempfile(
            file,
            suffix="",
            max_bytes=cfg.gateway_max_file_size_mb * MIB,
            dir=storage.base_dir,
        )
        mime_type = await asyncio.to_thread(_validate_media_upload, tmp_path, mime_type, cfg)
        file_path = storage.store_file(session_id, tmp_path, mime_type)
        tmp_path = None
    except UploadTooLargeError as exc:
        return upload_rejected_response(exc, error="file_too_large")
    except UnsupportedUploadError as exc:
        return upload_rejected_response(exc, error="unsupported_content")
    except ValueError as exc:
        return upload_failed_response(
            status_code=400,
            error=str(exc),
        )
    finally:
        await file.close()
        cleanup_temp_path(tmp_path)

    # 5. enqueue job
    job_data = {
        "file_path": file_path,
        "mime_type": mime_type,
        "session_id": session_id,
        "trace_id": trace_id,
        "owner_user_id": current.user.id,
    }
    # 背景工作只拿得到 job 資料，專案在這裡先依呼叫者權限解析好（讀不到就當沒帶）。
    resolved_project = language_routes_mod.resolve_project(current, project_id)
    if resolved_project:
        job_data["project_id"] = resolved_project
    if current.embed_key is not None:
        job_data["embed_key_id"] = current.embed_key.key_id

    await set_job_status(
        job_id,
        "accepted",
        session_id=session_id,
        trace_id=trace_id,
        owner_user_id=current.user.id,
    )

    result = await enqueue_job("process_media", job_data, job_id=job_id, sync_fallback=_process_media_sync)

    return JSONResponse(
        status_code=202,
        content={
            "status": "accepted",
            "job_id": result.job_id,
            "mode": result.mode,
            "session_id": session_id,
            "trace_id": trace_id,
            "status_url": f"/api/v1/jobs/{result.job_id}",
        },
    )


@router.get(
    "/api/v1/jobs/{job_id}",
    tags=["Uploads"],
    summary="取得上傳進度",
    description="查詢上傳或非同步處理任務的狀態。\n\n**所需欄位**：\n- `job_id` (Path, str): 處理任務的 ID",
)
async def get_job(
    job_id: str,
    current: CurrentAccount = Depends(get_current_account),
) -> JSONResponse:
    payload = await get_job_status(job_id)
    if payload is None:
        return JSONResponse(status_code=404, content={"error": "job_not_found"})

    # Job IDs are opaque but status records may contain paths, session IDs,
    # and processing errors.  Only the submitting account (or an admin) may
    # read one.  Existing records without an owner are intentionally hidden
    # from regular accounts.
    owner_user_id = payload.get("owner_user_id")
    if not is_at_least_admin(current.user.role) and owner_user_id != current.user.id:
        return JSONResponse(status_code=404, content={"error": "job_not_found"})

    return JSONResponse(content=payload)



@router.get(
    "/api/v1/dlq",
    tags=["Admin"],
    summary="取得死信佇列",
    description="讀取因為錯誤而未被處理的任務清單 (DLQ)。\n\n**所需欄位**：\n- `limit` (Query, int, 預設 20): 最多顯示的數量限制",
)
async def get_dlq(
    limit: int = Query(default=20, ge=1, le=100),
    _current: CurrentAccount = Depends(require_admin),
) -> JSONResponse:
    """Return dead-letter queue entries from Redis."""
    redis = await get_redis()
    if redis is None:
        return JSONResponse(
            status_code=503,
            content={"error": "redis_unavailable"},
        )

    try:
        raw_entries = await redis.lrange(DLQ_KEY, 0, limit - 1)
        entries = []
        for raw in raw_entries:
            try:
                entries.append(json.loads(raw))
            except (json.JSONDecodeError, TypeError):
                text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                entries.append({"raw": text})

        return JSONResponse(content={"count": len(entries), "entries": entries})
    except Exception as exc:
        logger.error("dlq_read_error err=%s", exc)
        return JSONResponse(status_code=500, content={"error": "dlq_read_failed"})


# ---------------------------------------------------------------------------
# Knowledge: URL Crawl + Ingest
# ---------------------------------------------------------------------------

class CrawlIngestRequest(BaseModel):
    url: str = Field(..., min_length=1)
    project_id: str = "default"


class YouTubeIngestRequest(BaseModel):
    url: str = Field(..., min_length=1)
    project_id: str = "default"
    save_to_knowledge: bool = False
    target_dir: str = ""


async def _fetch_youtube_transcript(
    url: str,
    *,
    fallback_to_metadata: bool = False,
) -> dict[str, Any] | JSONResponse:
    """Fetch YouTube transcript. Returns dict on success, JSONResponse on error."""
    trace_id = uuid.uuid4().hex
    try:
        result = await asyncio.to_thread(fetch_transcript, url, trace_id)
        return {
            "status": "ok",
            "title": result.title,
            "source_url": f"https://www.youtube.com/watch?v={result.video_id}",
            "language": result.language,
            "video_id": result.video_id,
            "content": result.content,
        }
    except ValueError as exc:
        return _error_response(400, str(exc))
    except YouTubeTranscriptError as exc:
        if fallback_to_metadata:
            return await _fetch_youtube_metadata_fallback(url, str(exc))
        return _error_response(422, str(exc))
    except Exception as exc:
        logger.error(
            "yt_transcript_failed url=%s err=%s", log_safe(url), log_safe(exc),
        )
        # 非預期例外可能帶內部細節，只記在 log。
        return _error_response(500, "YouTube 字幕擷取失敗")


async def _fetch_youtube_metadata_fallback(url: str, transcript_error: str) -> dict[str, Any] | JSONResponse:
    try:
        metadata = await asyncio.to_thread(fetch_video_metadata, url)
    except ValueError as exc:
        return _error_response(400, str(exc))
    except YouTubeTranscriptError as exc:
        return _error_response(422, transcript_error, metadata_error=str(exc))

    content_lines = [
        "這是 YouTube 影片 metadata。",
        "此影片沒有可用字幕，search_web 無法提供逐字稿內容。",
        f"標題：{metadata.title}",
    ]
    if metadata.author_name:
        content_lines.append(f"頻道：{metadata.author_name}")
    content_lines.append(f"字幕狀態：{transcript_error}")

    return {
        "status": "ok",
        "title": metadata.title,
        "source_url": metadata.source_url,
        "video_id": metadata.video_id,
        "author_name": metadata.author_name,
        "language": "",
        "transcript_available": False,
        "transcript_error": transcript_error,
        "content": "\n".join(content_lines),
    }


async def _safe_fetch_page(url: str) -> CrawlResult | JSONResponse:
    """Fetch a page, returning CrawlResult on success or JSONResponse on error."""
    try:
        return await fetch_page(url)
    except ValueError as exc:
        return _error_response(400, str(exc))
    except httpx.TimeoutException:
        return _error_response(504, "抓取逾時", url=url)
    except httpx.HTTPStatusError as exc:
        return _error_response(502, f"網頁回傳錯誤：{exc.response.status_code}", url=url)
    except RuntimeError as exc:
        return _error_response(422, str(exc))



@router.get(
    "/api/v1/uploads/limits",
    tags=["Knowledge"],
    summary="取得知識文件每檔上傳上限",
)
async def get_upload_limits(
    _current: CurrentAccount = Depends(get_current_account),
) -> dict[str, int | float]:
    cfg = get_tts_config()
    if is_vendor_account(_current.user):
        return {"document_max_upload_bytes": cfg.document_max_upload_bytes}
    # 後台上傳畫面據此顯示上限並先擋過大的檔案；伺服器端仍會再驗一次。
    return {
        "document_max_upload_bytes": cfg.document_max_upload_bytes,
        "asr_max_upload_bytes": cfg.asr_max_upload_bytes,
        "asr_max_duration_seconds": cfg.asr_max_duration_seconds,
        "avatar_max_upload_bytes": cfg.avatar_max_upload_bytes,
        "avatar_background_max_upload_bytes": cfg.avatar_background_max_upload_bytes,
        "avatar_source_max_upload_bytes": cfg.avatar_source_max_upload_bytes,
        "avatar_source_max_duration_seconds": cfg.avatar_source_max_duration_seconds,
        "avatar_source_image_max_upload_bytes": cfg.avatar_source_image_max_upload_bytes,
        "image_max_side_px": cfg.upload_image_max_side_px,
    }


@router.post(
    "/api/v1/knowledge/raw/upload",
    tags=["Knowledge"],
    summary="上傳原始檔案至 raw 區",
)
async def upload_raw_knowledge_documents(
    files: list[UploadFile] = File(...),
    target_dir: str = Form("raw"),
    project_id: str = Form("default"),
    relative_paths: list[str] = Form(default_factory=list),
    current: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> Response:
    cfg = get_tts_config()
    _require_project_edit(runtime, current, project_id)
    vendor = is_vendor_account(current.user)
    try:
        # raw 區只收原始文件；target_dir 一律正規化成 raw/ 底下，不能指到 personas/、memory/ 等。
        raw_target_dir = _build_raw_target_dir(target_dir)
        forwarded_files = [
            (
                "files",
                await _prepare_passthrough_upload(
                    upload, max_bytes=cfg.document_max_upload_bytes, cfg=cfg,
                ),
            )
            for upload in files
        ]
        response = await _brain_http.get().post(
            f"{cfg.brain_url}/brain/knowledge/raw/upload",
            files=forwarded_files,
            data={
                "target_dir": raw_target_dir,
                "project_id": project_id,
                "relative_paths": relative_paths,
            },
            headers=_trusted_brain_headers(
                current, project_id, cfg.gateway_internal_token,
            ),
        )
        return _relay_brain_response(response, vendor=vendor)
    except InvalidTargetDirError as exc:
        if vendor:
            return _vendor_upload_failure(400)
        return upload_failed_response(status_code=400, error=str(exc), detail=str(exc))
    except UploadLimitError as exc:
        if vendor:
            return _vendor_upload_failure(413 if isinstance(exc, UploadTooLargeError) else 415)
        return upload_rejected_response(exc)
    except httpx.TimeoutException:
        if vendor:
            return _vendor_upload_failure(504)
        return _error_response(504, "brain request timeout")
    except httpx.RequestError:
        if vendor:
            return _vendor_upload_failure(502)
        return _error_response(502, "brain service unavailable")
    except Exception:
        if vendor:
            logger.exception("knowledge_raw_upload_failed project_id=%s", log_safe(project_id))
            return _vendor_upload_failure(500)
        raise
    finally:
        for upload in files:
            await upload.close()


@router.post(
    "/api/v1/knowledge/upload",
    tags=["Knowledge"],
    summary="上傳知識文件",
    description="上傳文件到知識庫。`.md`、`.txt`、`.csv` 直接轉發；PDF 先嘗試 pdf-inspector fast path，掃描頁由 Gemini 讀，其他 PDF / Office 文件由 Docling 轉成 Markdown，失敗時回退 AnyDoc，再交由 Brain 存檔與重整索引。\n\n**所需欄位 (Form)**：\n- `files` (Form, list[UploadFile]): 要上傳的檔案\n- `target_dir` (Form, str, 預設 ''): 目標資料夾\n- `project_id` (Form, str, 預設 'default'): 專案 ID",
)
async def upload_knowledge_documents(
    files: list[UploadFile] = File(...),
    target_dir: str = Form(""),
    project_id: str = Form("default"),
    relative_paths: list[str] = Form(default_factory=list),
    current: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> Response:
    cfg = get_tts_config()
    client = _brain_http.get()
    _require_project_edit(runtime, current, project_id)
    vendor = is_vendor_account(current.user)
    trusted_headers = _trusted_brain_headers(
        current,
        project_id,
        cfg.gateway_internal_token,
    )

    try:
        markdown_target_dir = _build_markdown_target_dir(target_dir)
        forwarded_files: list[tuple[str, tuple[str, bytes, str]]] = []
        forwarded_relative_paths: list[str] = []
        for index, upload in enumerate(files):
            client_relative = relative_paths[index] if index < len(relative_paths) else ""
            if _should_passthrough_knowledge_upload(upload):
                forwarded = await _prepare_passthrough_upload(
                    upload, max_bytes=cfg.document_max_upload_bytes, cfg=cfg,
                )
                forwarded_relative_path = client_relative or (upload.filename or "")
            else:
                forwarded = await _prepare_document_upload(
                    upload,
                    cfg=cfg,
                    brain_client=client,
                    brain_url=cfg.brain_url,
                    markdown_target_dir=markdown_target_dir,
                    project_id=project_id,
                    max_bytes=cfg.document_max_upload_bytes,
                    headers=trusted_headers,
                )
                forwarded_relative_path = _swap_extension_for_markdown(client_relative, forwarded[0])
            forwarded_files.append(("files", forwarded))
            forwarded_relative_paths.append(forwarded_relative_path)

        post_data: dict[str, Any] = {
            "target_dir": markdown_target_dir,
            "project_id": project_id,
            "relative_paths": forwarded_relative_paths,
        }
        resp = await client.post(
            f"{cfg.brain_url}/brain/knowledge/upload",
            files=forwarded_files,
            data=post_data,
            headers=trusted_headers,
        )
        return _relay_brain_response(resp, vendor=vendor)
    except InvalidTargetDirError as exc:
        if vendor:
            return _vendor_upload_failure(400)
        return upload_failed_response(status_code=400, error=str(exc), detail=str(exc))
    except UploadLimitError as exc:
        if vendor:
            return _vendor_upload_failure(413 if isinstance(exc, UploadTooLargeError) else 415)
        return upload_rejected_response(exc)
    except httpx.ConnectError:
        logger.warning(
            "knowledge_upload_brain_unreachable target_dir=%s project_id=%s",
            log_safe(target_dir), log_safe(project_id),
        )
        if vendor:
            return _vendor_upload_failure(502)
        return _error_response(502, "brain service unavailable")
    except Exception as exc:
        logger.error(
            "knowledge_upload_failed target_dir=%s project_id=%s err=%s",
            log_safe(target_dir), log_safe(project_id), log_safe(exc),
        )
        if vendor:
            return _vendor_upload_failure(500)
        return upload_failed_response(
            status_code=500,
            error=str(exc),
        )
    finally:
        for upload in files:
            await upload.close()


@router.post(
    "/api/v1/knowledge/fetch",
    tags=["Knowledge"],
    summary="即時抓取頁面內容",
    description="抓取網址頁面內容並回傳，不存入知識庫。本端點供給 AI Tool 當作即時爬蟲功能使用。支援一般網頁及 YouTube 連結（自動擷取字幕）。\n\n**所需欄位**：\n- `url` (Body, str): 要抓取的網址\n- `project_id` (Body, str, 預設 'default'): 專案 ID",
)
async def fetch_web_content(req: CrawlIngestRequest, request: Request = None) -> JSONResponse:
    """抓取網址內容但不存入知識庫，供 agent tool 即時查詢使用。"""
    current = getattr(request.state, "current_account", None) if request else None
    vendor = current is not None and is_vendor_account(current.user)
    if vendor:
        _require_project_edit(get_auth_runtime(), current, req.project_id)
    if is_youtube_url(req.url):
        yt = await _fetch_youtube_transcript(req.url, fallback_to_metadata=True)
        if vendor:
            if isinstance(yt, JSONResponse):
                return JSONResponse(status_code=yt.status_code, content={"detail": "無法讀取這個網址。"})
            yt = {key: yt[key] for key in ("status", "title", "source_url", "content") if key in yt}
        return yt if isinstance(yt, JSONResponse) else JSONResponse(content=yt)

    result = await _safe_fetch_page(req.url)
    if isinstance(result, JSONResponse):
        if vendor:
            return JSONResponse(status_code=result.status_code, content={"detail": "無法讀取這個網址。"})
        return result

    return JSONResponse(content={
        "status": "ok",
        "title": result.title,
        "source_url": result.source_url,
        "content": result.content,
    })


@router.post(
    "/api/v1/knowledge/youtube",
    tags=["Knowledge"],
    summary="擷取 YouTube 字幕",
    description="從 YouTube 影片擷取字幕文字，可選擇存入知識庫。\n\n**所需欄位**：\n- `url` (Body, str): YouTube 影片網址\n- `project_id` (Body, str, 預設 'default'): 專案 ID\n- `save_to_knowledge` (Body, bool, 預設 false): 是否存入知識庫\n- `target_dir` (Body, str, 預設 ''): 知識庫目標資料夾",
)
async def ingest_youtube_transcript(
    req: YouTubeIngestRequest,
    current: CurrentAccount = Depends(get_current_account),
    runtime: AuthRuntime = Depends(get_auth_runtime),
) -> JSONResponse:
    """擷取 YouTube 字幕，可選存入知識庫。"""
    if req.save_to_knowledge:
        _require_project_edit(runtime, current, req.project_id)
    result = await _fetch_youtube_transcript(req.url)
    if isinstance(result, JSONResponse):
        return result

    if not req.save_to_knowledge:
        return JSONResponse(content=result)

    filename = f"{result['title']}.md"
    markdown_bytes = f"# {result['title']}\n\n{result['content']}".encode("utf-8")

    client = _brain_http.get()
    cfg = get_tts_config()
    try:
        target_dir = _build_markdown_target_dir(req.target_dir)
    except InvalidTargetDirError as exc:
        return _error_response(400, str(exc))

    try:
        resp = await client.post(
            f"{cfg.brain_url}/brain/knowledge/upload",
            files=[("files", (filename, markdown_bytes, "text/markdown"))],
            data={"target_dir": target_dir, "project_id": req.project_id},
            headers=_trusted_brain_headers(
                current,
                req.project_id,
                cfg.gateway_internal_token,
            ),
        )
        resp.raise_for_status()
    except Exception as exc:
        logger.error(
            "yt_knowledge_upload_failed url=%s err=%s",
            log_safe(req.url), log_safe(exc),
        )
        return _error_response(502, f"字幕擷取成功但存入知識庫失敗: {exc}")

    result["saved_to_knowledge"] = True
    result["target_dir"] = target_dir
    return JSONResponse(content=result)
