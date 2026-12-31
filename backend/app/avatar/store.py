"""Filesystem-backed store for Avatar character assets.

Layout (under base_dir):
    {char_id}/01.webm
    {char_id}/combined_data.json.gz
    {char_id}/render_data.json.gz  -> optional, v2 mouth engine only
    {char_id}/gnm_face.vman.gz     -> optional, gnm (one photo) engine only
    {char_id}/meta.json   -> {"label", "created_at", "updated_at", "mouth_engine"?}
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.avatar.gnm_sidecar import GNM_FILENAME, GnmDataError, normalize_gnm_data
from app.avatar.render_sidecar import (
    RENDER_FILENAME,
    RenderDataError,
    is_current_render_data,
    normalize_render_data,
    write_render_data,
)
from app.avatar.validation import InvalidCharId, normalize_char_id

logger = logging.getLogger(__name__)

VIDEO_FILENAME = "01.webm"
DATA_FILENAME = "combined_data.json.gz"
META_FILENAME = "meta.json"
MOUTH_ENGINE_ORIGINAL = "original"
MOUTH_ENGINE_V2 = "v2"
MOUTH_ENGINE_GNM = "gnm"
MOUTH_ENGINES = (MOUTH_ENGINE_ORIGINAL, MOUTH_ENGINE_V2, MOUTH_ENGINE_GNM)
# 2026-12-24 以前 v2 存成 experimental：舊的 meta.json 不改寫，讀到與收到時都當 v2。
_RENAMED_MOUTH_ENGINES = {"experimental": MOUTH_ENGINE_V2}
# 實際資料解壓後 800 格約 6 MB；JSON 解析成物件後記憶體會放大二十多倍，上限不能照影片檔的級數給。
RENDER_DATA_LIMIT = 32 * 1024 * 1024


class CharacterReplaced(RuntimeError):
    """The character was deleted and another one has its ID now."""


class CharacterExists(ValueError):
    """同名 char_id 已存在。"""


class CharacterNotFound(ValueError):
    """char_id 不存在。"""


class RenderDataMissing(ValueError):
    """角色沒有所選引擎需要的資料，不能切換。"""


def current_mouth_engine(engine: Any) -> Any:
    """The present name of an engine; anything unknown comes back unchanged."""
    return _RENAMED_MOUTH_ENGINES.get(engine, engine) if isinstance(engine, str) else engine


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class AvatarStore:
    def __init__(self, base_dir: str | Path) -> None:
        self._base = Path(base_dir)
        self._base.mkdir(parents=True, exist_ok=True)

    def _dir(self, char_id: str) -> Path:
        # ID 已先過白名單；這裡再確認組出的路徑仍在根目錄內，任何呼叫端漏了驗證也跳不出去。
        base = os.path.realpath(self._base)
        path = os.path.normpath(os.path.join(base, char_id))
        # startswith 是 CodeQL 認得的路徑檢查；dirname 再確認只有一層，ID 不能帶子目錄。
        if not path.startswith(base + os.sep) or os.path.dirname(path) != base:
            raise InvalidCharId("ID 超出素材目錄")
        return Path(path)

    def exists(self, char_id: str) -> bool:
        return self._dir(normalize_char_id(char_id)).is_dir()

    def list_characters(self) -> list[dict[str, Any]]:
        characters: list[dict[str, Any]] = []
        for path in sorted(self._base.iterdir()):
            if not path.is_dir() or path.name.startswith("."):
                continue
            characters.append(self._summary(path))
        return characters

    def list_public_characters(self) -> list[dict[str, str]]:
        """Return SDK summaries for characters with complete runtime assets."""
        return [
            {"char_id": summary["char_id"], "label": summary["label"]}
            for summary in self.list_characters()
            if summary["has_video"] and summary["has_data"]
        ]

    def get_character(self, char_id: str) -> dict[str, Any]:
        cid = normalize_char_id(char_id)
        path = self._dir(cid)
        if not path.is_dir():
            raise CharacterNotFound(f"角色不存在：{cid}")
        return self._summary(path)

    def create_character(
        self,
        *,
        char_id: str,
        label: str,
        video_bytes: bytes,
        data_bytes: bytes,
        render_data_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        cid = normalize_char_id(char_id)
        target = self._dir(cid)
        if target.exists():
            raise CharacterExists(f"角色已存在：{cid}")

        tmp = Path(tempfile.mkdtemp(dir=self._base, prefix=".upload.tmp."))
        try:
            (tmp / VIDEO_FILENAME).write_bytes(video_bytes)
            (tmp / DATA_FILENAME).write_bytes(data_bytes)
            if render_data_bytes is not None:
                self._keep_render_data(tmp, cid, render_data_bytes)
            now = _now()
            self._write_meta(
                tmp,
                {"label": label.strip() or cid, "created_at": now, "updated_at": now},
            )
            os.rename(tmp, target)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return self._summary(target)

    def delete_character(
        self, char_id: str, *, unregister: Callable[[], object] = lambda: None,
    ) -> None:
        """Remove the files and, through ``unregister``, the registration: both or neither.

        先把整個資料夾搬到隱藏的暫存位置再撤銷登錄，撤銷失敗就搬回來；刪檔放最後，
        刪不乾淨也只是占空間，人物已經不在了。
        """
        cid = normalize_char_id(char_id)
        path = self._dir(cid)
        if not path.is_dir():
            raise CharacterNotFound(f"角色不存在：{cid}")
        trash = Path(tempfile.mkdtemp(dir=self._base, prefix=".deleted.tmp."))
        moved = trash / "character"
        try:
            os.rename(path, moved)
        except OSError:
            trash.rmdir()
            raise
        try:
            unregister()
        except Exception:
            os.rename(moved, path)
            trash.rmdir()
            raise
        try:
            shutil.rmtree(trash)
        except OSError:
            logger.exception("character_files_left_behind folder=%s", trash.name)

    def rename_character(self, char_id: str, new_char_id: str) -> dict[str, Any]:
        cid = normalize_char_id(char_id)
        new_cid = normalize_char_id(new_char_id)
        src = self._dir(cid)
        dst = self._dir(new_cid)
        if not src.is_dir():
            raise CharacterNotFound(f"角色不存在：{cid}")
        if cid != new_cid and dst.exists():
            raise CharacterExists(f"角色已存在：{new_cid}")
        if cid != new_cid:
            os.rename(src, dst)
            self._touch_meta(dst)
        return self._summary(dst)

    def update_label(self, char_id: str, label: str) -> dict[str, Any]:
        cid = normalize_char_id(char_id)
        path = self._dir(cid)
        if not path.is_dir():
            raise CharacterNotFound(f"角色不存在：{cid}")
        meta = self._read_meta(path)
        meta["label"] = label.strip()
        meta["updated_at"] = _now()
        self._write_meta(path, meta)
        return self._summary(path)

    def set_mouth_engine(self, char_id: str, engine: str) -> dict[str, Any]:
        cid = normalize_char_id(char_id)
        engine = current_mouth_engine(engine)
        if engine not in MOUTH_ENGINES:
            raise ValueError(f"不支援的嘴型引擎：{engine}")
        path = self._dir(cid)
        if not path.is_dir():
            raise CharacterNotFound(f"角色不存在：{cid}")
        if engine == MOUTH_ENGINE_V2:
            # 產製 CLI 可能直接寫進目錄，所以切換時才是第一次驗證的機會。
            sidecar = path / RENDER_FILENAME
            if not sidecar.is_file():
                raise RenderDataMissing(f"角色沒有 v2 嘴型資料：{cid}")
            try:
                normalize_render_data(sidecar.read_bytes(), limit=RENDER_DATA_LIMIT)
            except RenderDataError as exc:
                raise RenderDataMissing(str(exc)) from exc
        elif engine == MOUTH_ENGINE_GNM:
            face = path / GNM_FILENAME
            if not face.is_file():
                raise RenderDataMissing(f"角色沒有 gnm 照片人物資料：{cid}")
            # 瀏覽器畫不出來，或嵌入網站沒開 gnm 時，都要有原版可以退。
            if not (path / VIDEO_FILENAME).is_file() or not (path / DATA_FILENAME).is_file():
                raise RenderDataMissing(f"角色沒有原版素材，不能改用 gnm：{cid}")
            try:
                normalize_gnm_data(face.read_bytes())
            except GnmDataError as exc:
                raise RenderDataMissing(str(exc)) from exc
        meta = self._read_meta(path)
        meta["mouth_engine"] = engine
        meta["updated_at"] = _now()
        self._write_meta(path, meta)
        return self._mouth_info(path)

    def made_at(self, char_id: str) -> str:
        """When this character was made: tells it from a later one with the same ID. Empty for files put there by hand."""
        cid = normalize_char_id(char_id)
        path = self._dir(cid)
        if not path.is_dir():
            raise CharacterNotFound(f"角色不存在：{cid}")
        return str(self._read_meta(path).get("created_at") or "")

    def save_gnm_data(self, char_id: str, data: bytes, *, made_at: str | None = None) -> dict[str, Any]:
        """Add or replace the photo character's file. Which engine is used does not change.

        With ``made_at``, only for the character that was made then.
        """
        cid = normalize_char_id(char_id)
        path = self._dir(cid)
        if not path.is_dir():
            raise CharacterNotFound(f"角色不存在：{cid}")
        checked = normalize_gnm_data(data)
        # 檢查檔案要一點時間，所以比對放在寫入的前一刻。
        if made_at is not None and self.made_at(cid) != made_at:
            raise CharacterReplaced("人物在產製期間被刪除並重新建立，這份資料沒有套用")
        write_render_data(path, checked, GNM_FILENAME)
        self._touch_meta(path)
        return self._mouth_info(path)

    def _keep_render_data(self, path: Path, cid: str, data: bytes) -> None:
        """Store a valid sidecar; an invalid one is dropped, never failing the character."""
        try:
            write_render_data(path, normalize_render_data(data, limit=RENDER_DATA_LIMIT))
        except RenderDataError:
            logger.warning("avatar_render_data_skipped char_id=%s", cid)

    def _summary(self, path: Path) -> dict[str, Any]:
        meta = self._read_meta(path)
        video = path / VIDEO_FILENAME
        data = path / DATA_FILENAME
        size = 0
        for f in (video, data):
            if f.exists():
                size += f.stat().st_size
        return {
            "char_id": path.name,
            "label": meta.get("label", path.name),
            "has_video": video.exists(),
            "has_data": data.exists(),
            "size_bytes": size,
            "updated_at": meta.get("updated_at", ""),
        }

    def mouth_info(self, char_id: str) -> dict[str, Any]:
        """The extra mouth-engine fields, kept out of the character summary on purpose.

        現有端點的回應格式不能動，所以這些欄位只由新端點 `/api/v1/avatar/mouth-engines` 提供。
        """
        cid = normalize_char_id(char_id)
        path = self._dir(cid)
        if not path.is_dir():
            raise CharacterNotFound(f"角色不存在：{cid}")
        return self._mouth_info(path)

    def list_mouth_info(self) -> dict[str, dict[str, Any]]:
        return {
            path.name: self._mouth_info(path)
            for path in sorted(self._base.iterdir())
            if path.is_dir() and not path.name.startswith(".")
        }

    def _mouth_info(self, path: Path) -> dict[str, Any]:
        ready = {
            # 舊格式的檔案 v2 引擎會拒收，當作沒有。
            MOUTH_ENGINE_V2: is_current_render_data(path / RENDER_FILENAME),
            MOUTH_ENGINE_GNM: (path / GNM_FILENAME).is_file(),
        }
        engine = current_mouth_engine(self._read_meta(path).get("mouth_engine"))
        return {
            "has_render_data": ready[MOUTH_ENGINE_V2],
            "has_gnm_data": ready[MOUTH_ENGINE_GNM],
            # 沒有附加檔時一律回原版，避免 meta 留著舊設定卻載不到資料。
            "mouth_engine": (
                engine if isinstance(engine, str) and ready.get(engine) else MOUTH_ENGINE_ORIGINAL
            ),
        }

    def _read_meta(self, path: Path) -> dict[str, Any]:
        meta_path = path / META_FILENAME
        if not meta_path.exists():
            return {}
        try:
            return json.loads(meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _touch_meta(self, path: Path) -> None:
        meta = self._read_meta(path)
        meta["updated_at"] = _now()
        meta.setdefault("label", path.name)
        self._write_meta(path, meta)

    def _write_meta(self, path: Path, meta: dict[str, Any]) -> None:
        (path / META_FILENAME).write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )
