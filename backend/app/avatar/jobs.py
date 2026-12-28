"""Video-to-bundle jobs: hand a silent clip to the avatar-pipeline worker.

The backend owns the job record (who asked, which char_id, which project)
and the pipeline merges progress into the same Redis document. Both
containers mount ``./data`` at ``/data`` so the source and output paths in
the record mean the same thing on either side. Finalization — turning the
finished bundle into a character — happens here, lazily, when an admin
reads a job that the worker has marked done.

A second kind of job adds ``gnm_face.vman.gz`` to a character that exists
already, from one photo. It shares the record, so listing, progress and
deletion are the same, but has its own queue and worker (gnm-pipeline):
those take minutes and must not hold up the conversion of videos.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.auth.models import ResourceType, ResourceVisibility
from app.auth.runtime import AuthRuntime
from app.avatar.gnm_sidecar import GNM_FILENAME, GnmDataError
from app.avatar.store import AvatarStore, CharacterExists, CharacterNotFound, CharacterReplaced
from app.config import get_tts_config
from app.gateway.queue import get_arq_pool
from app.gateway.redis_pool import get_redis
from app.utils import media as media_mod
from app.utils.images import IMAGE_EXTENSIONS, sniff_image_mime, validate_image_file
from app.utils.log_safe import log_safe
from app.utils.upload import UploadTooLargeError, format_limit

logger = logging.getLogger("backend.avatar.jobs")

# 與 avatar-pipeline/pipeline/status.py、worker.py 共用；改這裡要一起改那邊。
JOB_KEY_PREFIX = "vman:avatar-pipeline:job:"
JOB_TTL_SECONDS = 24 * 60 * 60
QUEUE_NAME = "vman:avatar-pipeline"
JOB_FUNCTION = "build_avatar_bundle"
# 與 gnm-pipeline/pipeline/worker.py 共用；狀態寫在同一種 key，佇列分開。
GNM_QUEUE_NAME = "vman:gnm-pipeline"
GNM_JOB_FUNCTION = "build_gnm_face"
# worker 活著時每 30 秒更新一次、會自己過期；沒有這個 key 就沒有人會來做。
GNM_HEALTH_KEY = GNM_QUEUE_NAME + ":health-check"
GNM_LOCK_PREFIX = "vman:avatar-pipeline:gnm-lock:"
GNM_ENQUEUE_SECONDS = 60     # longer than the record can be ahead of the queue
KIND_GNM = "gnm"

STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_FAILED = "failed"

SOURCE_EXTENSIONS = (".mp4", ".mov", ".m4v", ".webm")
# 靜態人像：素材管線靠副檔名判斷是圖片，做成 10 秒靜止影片。
IMAGE_SOURCE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
_EBML_MAGIC = b"\x1a\x45\xdf\xa3"
_PUBLIC_FIELDS = (
    "job_id", "state", "stage", "done", "total", "error",
    "kind", "char_id", "label", "project_id", "source_name",
    "created_at", "updated_at", "frame_count", "width", "height",
    "character",
)


class JobPending(RuntimeError):
    """The job cannot be started now because of the state another run, or this one, is in."""


class InvalidSource(ValueError):
    """The uploaded clip is not a container the pipeline can read."""


class QueueUnavailable(RuntimeError):
    """Redis or the arq pool is down; the job cannot be accepted."""


def source_upload_limit(filename: str, cfg: Any) -> tuple[int, str]:
    """Byte limit (and label) to stream with, picked from the claimed extension."""
    if Path(filename).suffix.lower() in IMAGE_SOURCE_EXTENSIONS:
        return cfg.avatar_source_image_max_upload_bytes, "圖片"
    return cfg.avatar_source_max_upload_bytes, "影片"


def validate_source_file(path: str, *, filename: str, cfg: Any) -> str:
    """Check a streamed source by content; return the suffix to store it under.

    Images are recognised by magic bytes (the stored suffix follows the real
    format, not the client's name); videos must match their container magic
    and pass ffprobe within the duration limit.
    """
    with open(path, "rb") as handle:
        head = handle.read(16)
    image_mime = sniff_image_mime(head)
    if image_mime is not None:
        limit = cfg.avatar_source_image_max_upload_bytes
        if Path(path).stat().st_size > limit:
            raise UploadTooLargeError(limit, f"圖片超過大小上限（{format_limit(limit)}）")
        validate_image_file(path, max_side=cfg.upload_image_max_side_px)
        return IMAGE_EXTENSIONS[image_mime]

    suffix = Path(filename).suffix.lower()
    if suffix in IMAGE_SOURCE_EXTENSIONS:
        raise InvalidSource("圖片內容不是有效的 PNG、JPEG 或 WebP")
    if suffix not in SOURCE_EXTENSIONS:
        raise InvalidSource("來源必須是 .mp4、.mov、.m4v、.webm 影片或 .png、.jpg、.webp 圖片")
    if suffix == ".webm":
        if not head.startswith(_EBML_MAGIC):
            raise InvalidSource("影片內容不是有效的 webm")
    elif head[4:8] != b"ftyp":
        raise InvalidSource("影片內容不是有效的 MP4／MOV")
    probe = media_mod.probe_media(path)
    if not probe.has_video:
        raise InvalidSource("影片裡沒有影像軌")
    media_mod.require_duration(
        probe, max_seconds=cfg.avatar_source_max_duration_seconds, what="影片",
    )
    return suffix


def validate_photo_file(path: str, *, cfg: Any) -> str:
    """Check an uploaded photo by content; return the suffix to store it under."""
    return IMAGE_EXTENSIONS[validate_image_file(path, max_side=cfg.upload_image_max_side_px)]


def _job_key(job_id: str) -> str:
    return f"{JOB_KEY_PREFIX}{job_id}"


def _public(record: dict[str, Any]) -> dict[str, Any]:
    return {k: record[k] for k in _PUBLIC_FIELDS if k in record}


@dataclass(frozen=True)
class JobPaths:
    root: Path
    source: Path
    output: Path


def job_paths(job_id: str, suffix: str = ".mp4") -> JobPaths:
    root = Path(get_tts_config().avatar_jobs_dir) / job_id
    return JobPaths(root=root, source=root / f"source{suffix}", output=root / "out")


def _gnm_jobs_dir() -> Path:
    # 和原版的轉檔分開放：清理只認這個資料夾，不會動到別人的檔。
    return Path(get_tts_config().avatar_jobs_dir) / "gnm"


def gnm_job_paths(job_id: str, suffix: str) -> JobPaths:
    root = _gnm_jobs_dir() / job_id
    return JobPaths(root=root, source=root / f"source{suffix}", output=root / "out")


async def _drop_forgotten_photos(redis: Any) -> None:
    """Delete the photos of gnm jobs whose record ran out: nobody could run or delete those any more."""
    folder = _gnm_jobs_dir()
    if not folder.is_dir():
        return
    before = time.time() - JOB_TTL_SECONDS
    for path in list(folder.iterdir()):
        try:
            if path.is_symlink() or not path.is_dir() or path.stat().st_mtime > before:
                continue
        except FileNotFoundError:    # another backend process was first
            continue
        if await redis.get(_job_key(path.name)) is None:
            await asyncio.to_thread(shutil.rmtree, path, ignore_errors=True)
            logger.info("gnm_job_photo_dropped job_id=%s", log_safe(path.name))


async def _read(redis: Any, job_id: str) -> dict[str, Any] | None:
    raw = await redis.get(_job_key(job_id))
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


async def _write(redis: Any, record: dict[str, Any]) -> None:
    record["updated_at"] = time.time()
    await redis.set(_job_key(record["job_id"]), json.dumps(record), ex=JOB_TTL_SECONDS)


async def submit_job(
    *,
    char_id: str,
    label: str,
    project_id: str | None,
    visibility: ResourceVisibility,
    created_by: str,
    source_name: str,
    source_path: str,
    suffix: str,
) -> dict[str, Any]:
    """Move the validated source into place, record the job and enqueue it."""
    redis = await get_redis()
    pool = await get_arq_pool()
    if redis is None or pool is None:
        raise QueueUnavailable("素材包轉換佇列目前無法使用")

    job_id = uuid.uuid4().hex
    paths = job_paths(job_id, suffix)
    paths.output.mkdir(parents=True, exist_ok=False)
    shutil.move(source_path, paths.source)

    record = {
        "job_id": job_id,
        "state": STATE_QUEUED,
        "stage": STATE_QUEUED,
        "char_id": char_id,
        "label": label,
        "project_id": project_id,
        "visibility": visibility.value,
        "created_by": created_by,
        "source_name": Path(source_name).name,
        "created_at": time.time(),
        "input_path": str(paths.source),
        "output_dir": str(paths.output),
    }
    await _write(redis, record)
    try:
        await pool.enqueue_job(
            JOB_FUNCTION,
            {"job_id": job_id, "input_path": record["input_path"], "output_dir": record["output_dir"]},
            _job_id=job_id,
            _queue_name=QUEUE_NAME,
        )
    except Exception as exc:
        shutil.rmtree(paths.root, ignore_errors=True)
        await redis.delete(_job_key(job_id))
        raise QueueUnavailable(f"無法排入轉換佇列：{exc}") from exc
    logger.info(
        "avatar_job_enqueued job_id=%s char_id=%s",
        log_safe(job_id), log_safe(char_id),
    )
    return _public(record)


def _gnm_queue_id(record: dict[str, Any]) -> str:
    return f"{record['job_id']}:{record['attempt']}"


async def _enqueue_gnm(record: dict[str, Any], pool: Any) -> None:
    # 重跑時 arq 會記得舊的 job id 而略過，所以每次用不同的。
    await pool.enqueue_job(
        GNM_JOB_FUNCTION,
        {"job_id": record["job_id"], "input_path": record["input_path"], "output_dir": record["output_dir"]},
        _job_id=_gnm_queue_id(record),
        _queue_name=GNM_QUEUE_NAME,
    )


async def _fail_if_never_queued(redis: Any, record: dict[str, Any]) -> dict[str, Any]:
    """The record is written before the queue entry. A backend that stopped in between left a job nobody will take."""
    if time.time() - float(record.get("updated_at") or 0) < GNM_ENQUEUE_SECONDS:
        return record
    # 排隊、執行中與等記憶體的都還在佇列裡，做完才會移除。
    if await redis.zscore(GNM_QUEUE_NAME, _gnm_queue_id(record)) is not None:
        return record
    latest = await _read(redis, record["job_id"])
    if latest != record:
        return latest or record
    failed = record | {"state": STATE_FAILED, "error": "這一件沒有排進佇列，請重跑"}
    await _write(redis, failed)
    return failed


async def gnm_available() -> bool:
    """Whether the gnm service runs now; it is optional, and the admin offers nothing that nobody would do."""
    redis = await get_redis()
    return redis is not None and await redis.get(GNM_HEALTH_KEY) is not None


async def _gnm_queue() -> tuple[Any, Any]:
    redis = await get_redis()
    pool = await get_arq_pool()
    if redis is None or pool is None:
        raise QueueUnavailable("gnm 產製佇列目前無法使用")
    if await redis.get(GNM_HEALTH_KEY) is None:
        raise QueueUnavailable("gnm 產製服務沒有啟動，請聯絡系統管理者")
    return redis, pool


@asynccontextmanager
async def _only_job(redis: Any, char_id: str) -> AsyncIterator[None]:
    """Queue a job inside this: nobody else can for the character, and none that could still write to it is left."""
    lock = GNM_LOCK_PREFIX + char_id
    if not await redis.set(lock, b"1", nx=True, ex=60):
        raise JobPending("這個人物已經有一件 gnm 產製在進行")
    try:
        async for key in redis.scan_iter(match=f"{JOB_KEY_PREFIX}*"):
            other = await _read(redis, (key.decode("utf-8") if isinstance(key, bytes) else key)[len(JOB_KEY_PREFIX):])
            if not other or other.get("kind") != KIND_GNM or other.get("char_id") != char_id:
                continue
            # 做完但還沒掛到人物上的也算：它之後才寫入，會蓋掉新的。
            if other.get("state") in (STATE_QUEUED, STATE_RUNNING) or (
                other.get("state") == STATE_DONE and not other.get("registered")
            ):
                raise JobPending("這個人物已經有一件 gnm 產製在進行")
        yield
    finally:
        await redis.delete(lock)


async def submit_gnm_job(
    *,
    char_id: str,
    label: str,
    project_id: str | None,
    created_by: str,
    source_name: str,
    source_path: str,
    suffix: str,
    made_at: str,
) -> dict[str, Any]:
    """Queue one photo for the character made at ``made_at``; its engine is not switched when it is done."""
    redis, pool = await _gnm_queue()
    async with _only_job(redis, char_id):
        job_id = uuid.uuid4().hex
        paths = gnm_job_paths(job_id, suffix)
        paths.output.mkdir(parents=True, exist_ok=False)
        shutil.move(source_path, paths.source)
        record = {
            "job_id": job_id, "kind": KIND_GNM, "state": STATE_QUEUED, "stage": STATE_QUEUED, "attempt": 1,
            "char_id": char_id, "char_made_at": made_at, "label": label, "project_id": project_id,
            "created_by": created_by, "source_name": Path(source_name).name, "created_at": time.time(),
            "input_path": str(paths.source), "output_dir": str(paths.output),
        }
        await _write(redis, record)
        try:
            await _enqueue_gnm(record, pool)
        except Exception as exc:
            shutil.rmtree(paths.root, ignore_errors=True)
            await redis.delete(_job_key(job_id))
            raise QueueUnavailable(f"無法排入 gnm 產製佇列：{exc}") from exc
    logger.info("gnm_job_enqueued job_id=%s char_id=%s", log_safe(job_id), log_safe(char_id))
    return _public(record)


async def retry_gnm_job(job_id: str, *, store: AvatarStore) -> dict[str, Any] | None:
    """Run a failed gnm job once more on the photo it already has."""
    redis, pool = await _gnm_queue()
    record = await _read(redis, job_id)
    if record is None:
        return None
    if record.get("kind") != KIND_GNM or record.get("state") != STATE_FAILED:
        raise JobPending("只有失敗的 gnm 產製可以重跑")
    async with _only_job(redis, record["char_id"]):
        failed = await _read(redis, job_id)          # 拿到鎖之前可能已經被別人重跑或刪除
        if failed is None:
            return None
        if failed.get("state") != STATE_FAILED:
            raise JobPending("只有失敗的 gnm 產製可以重跑")
        if not Path(failed["input_path"]).is_file():
            raise JobPending("原本的照片已經不在，請重新上傳")
        char_id = failed["char_id"]
        if not store.exists(char_id) or store.made_at(char_id) != failed["char_made_at"]:
            raise JobPending("人物已經刪除或重新建立，這一件不能重跑；要做請在現在的人物卡片重新選照片")
        record = failed | {
            "state": STATE_QUEUED, "stage": STATE_QUEUED, "done": 0, "total": 0,
            "attempt": int(failed.get("attempt", 1)) + 1,
        }
        record.pop("error", None)
        await _write(redis, record)
        try:
            await _enqueue_gnm(record, pool)
        except Exception as exc:
            await _write(redis, failed)
            raise QueueUnavailable(f"無法排入 gnm 產製佇列：{exc}") from exc
    return _public(record)


def _finalize_gnm(record: dict[str, Any], store: AvatarStore) -> dict[str, Any]:
    """Check the finished file and give it to the character; done twice, it comes to the same.

    The caller deletes the photo once the record says so.
    """
    made = Path(record["output_dir"]) / GNM_FILENAME
    try:
        if not made.is_file():
            raise GnmDataError("產製完成但找不到輸出檔")
        store.save_gnm_data(record["char_id"], made.read_bytes(), made_at=record["char_made_at"])
    except (GnmDataError, CharacterNotFound, CharacterReplaced) as exc:
        record["state"] = STATE_FAILED
        record["error"] = str(exc)
        return record
    record["registered"] = True
    return record


def _finalize(
    record: dict[str, Any], store: AvatarStore, runtime: AuthRuntime,
) -> dict[str, Any]:
    """Move a finished bundle into the character store and register it."""
    output = Path(record["output_dir"])
    video = output / "01.webm"
    data = output / "combined_data.json.gz"
    render_data = output / "render_data.json.gz"
    if not (video.is_file() and data.is_file()):
        record["state"] = STATE_FAILED
        record["error"] = "轉換完成但找不到輸出檔"
        return record
    try:
        character = store.create_character(
            char_id=record["char_id"],
            label=record.get("label") or "",
            video_bytes=video.read_bytes(),
            data_bytes=data.read_bytes(),
            render_data_bytes=render_data.read_bytes() if render_data.is_file() else None,
        )
    except CharacterExists as exc:
        record["state"] = STATE_FAILED
        record["error"] = str(exc)
        return record
    project_id = record.get("project_id") or None
    try:
        runtime.resources.register(
            resource_type=ResourceType.AVATAR_CHARACTER,
            resource_id=record["char_id"],
            owner_user_id=None,
            visibility=ResourceVisibility(record.get("visibility") or ResourceVisibility.SYSTEM_PUBLIC.value),
            owner_project_id=project_id,
            metadata={"label": record["label"]} if record.get("label") else {},
        )
    except Exception:  # noqa: BLE001 - 登錄失敗不該讓已建好的角色消失
        logger.exception("avatar_job_register_failed job_id=%s", record["job_id"])
    record["character"] = character
    record["registered"] = True
    shutil.rmtree(Path(record["output_dir"]).parent, ignore_errors=True)
    return record


async def get_job(
    job_id: str, *, store: AvatarStore, runtime: AuthRuntime,
) -> dict[str, Any] | None:
    redis = await get_redis()
    if redis is None:
        raise QueueUnavailable("素材包轉換佇列目前無法使用")
    record = await _read(redis, job_id)
    if record is None:
        return None
    if record.get("kind") == KIND_GNM and record.get("state") == STATE_QUEUED:
        record = await _fail_if_never_queued(redis, record)
    if record.get("state") == STATE_DONE and not record.get("registered"):
        # 列表與單筆輪詢可能同時落在不同 Backend process；只讓拿到鎖的那個登錄，
        # 另一個會撞到 CharacterExists，把已成功的工作改寫成失敗。
        lock = _job_key(job_id) + ":finalize"
        if await redis.set(lock, b"1", nx=True, ex=120):
            try:
                latest = await _read(redis, job_id)
                if latest is not None and latest.get("state") == STATE_DONE and not latest.get("registered"):
                    if latest.get("kind") == KIND_GNM:
                        # 解壓與檢查檔案會佔 CPU，不能卡住同一個 worker 上的對話。
                        latest = await asyncio.to_thread(_finalize_gnm, latest, store)
                    else:
                        latest = _finalize(latest, store, runtime)
                    await _write(redis, latest)
                    if latest.get("kind") == KIND_GNM and latest.get("registered"):
                        shutil.rmtree(Path(latest["output_dir"]).parent, ignore_errors=True)
                record = latest or record
            finally:
                await redis.delete(lock)
    return _public(record)


async def list_jobs(*, store: AvatarStore, runtime: AuthRuntime) -> list[dict[str, Any]]:
    redis = await get_redis()
    if redis is None:
        raise QueueUnavailable("素材包轉換佇列目前無法使用")
    jobs: list[dict[str, Any]] = []
    async for key in redis.scan_iter(match=f"{JOB_KEY_PREFIX}*"):
        if isinstance(key, bytes):
            key = key.decode("utf-8")
        job_id = key[len(JOB_KEY_PREFIX):]
        record = await get_job(job_id, store=store, runtime=runtime)
        if record is not None:
            jobs.append(record)
    await _drop_forgotten_photos(redis)
    jobs.sort(key=lambda item: item.get("created_at") or 0, reverse=True)
    return jobs


async def delete_job(job_id: str) -> bool:
    """Drop the record and any leftover files once the worker is done with it.

    A queued job is still in the arq queue; deleting its files now would make
    the worker fail later and recreate a record with no char_id.
    """
    redis = await get_redis()
    if redis is None:
        raise QueueUnavailable("素材包轉換佇列目前無法使用")
    record = await _read(redis, job_id)
    if record is None:
        return False
    if record.get("state") in (STATE_QUEUED, STATE_RUNNING):
        raise RuntimeError("工作還沒跑完，無法刪除")
    if record.get("output_dir"):
        shutil.rmtree(Path(record["output_dir"]).parent, ignore_errors=True)
    await redis.delete(_job_key(job_id))
    return True
