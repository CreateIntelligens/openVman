"""Project-scoped context: paths, DB connections, and session stores."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from threading import Lock
from typing import TYPE_CHECKING, Any

from config import get_settings

if TYPE_CHECKING:
    import lancedb

_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_DATA_ROOT = Path(__file__).resolve().parent.parent.parent / "data" / "projects"


@dataclass(frozen=True, slots=True)
class ProjectContext:
    """Immutable resolved paths for a single project."""

    project_id: str
    project_root: Path
    workspace_root: Path
    lancedb_path: Path
    session_db_path: Path
    index_state_path: Path


DEFAULT_PROJECT_ALIAS = "default"


def default_project_id() -> str:
    """部署的預設專案；沒設 ``DEFAULT_PROJECT_ID`` 時就是 "default" 本身。"""
    configured = (get_settings().default_project_id or "").strip()
    if not configured or not _PROJECT_ID_RE.match(configured):
        return DEFAULT_PROJECT_ALIAS
    return configured


def normalize_project_id(project_id: str | None) -> str:
    """Validate and normalize a project ID.

    空值與保留別名 "default" 都解析成部署的預設專案（``DEFAULT_PROJECT_ID``）。
    程式裡大量以 "default" 當預設參數，靠這裡統一導向，不必逐一改寫。
    """
    text = (project_id or "").strip() or DEFAULT_PROJECT_ALIAS
    if text == DEFAULT_PROJECT_ALIAS:
        text = default_project_id()
    if not _PROJECT_ID_RE.match(text):
        raise ValueError("project_id 格式不合法 (僅允許英數字、點、底線、連字號，1-64 字元)")
    return text


def resolve_project_context(project_id: str | None = None) -> ProjectContext:
    """Resolve all paths for a given project."""
    pid = normalize_project_id(project_id)
    root = _DATA_ROOT / pid
    return ProjectContext(
        project_id=pid,
        project_root=root,
        workspace_root=root / "workspace",
        lancedb_path=root / "lancedb",
        session_db_path=root / "sessions.db",
        index_state_path=root / "knowledge_index_state.json",
    )


def resolve_embedding_index_state_path(
    project_id: str | None = None,
    embedding_version: str | None = None,
) -> Path:
    """Return the per-project knowledge index state path for an embedding version."""
    ctx = resolve_project_context(project_id)
    cfg = get_settings()
    version = (
        embedding_version
        or getattr(cfg, "resolved_embedding_write_identity", "")
        or cfg.resolved_embedding_active_version
    ).strip()
    aliases = getattr(cfg, "resolved_embedding_identity_aliases", {})
    canonical = aliases.get(version.lower(), version)
    for alias, identity in aliases.items():
        if canonical == identity:
            return ctx.project_root / f"knowledge_index_state__{alias}.json"
    if ":" not in canonical:
        return ctx.project_root / f"knowledge_index_state__{version.lower()}.json"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return ctx.project_root / f"knowledge_index_state__emb_{digest}.json"


PROJECT_LABEL_FILENAME = "project.label"


def project_generation(ctx: ProjectContext) -> tuple[int, int] | None:
    """Tell a project apart from an earlier, deleted one with the same ID.

    專案 ID 由名稱算出，刪掉後用同名重建會拿到同一個 ID 與路徑；刪除又只發生在其中一個
    process，別的 process 仍握著舊專案的連線。名稱檔在建立時最先寫入，用它的 inode 與
    時間分辨。沒有名稱檔的專案（預設專案）回 None，跟以前一樣只看路徑。
    """
    try:
        stat = (ctx.project_root / PROJECT_LABEL_FILENAME).stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_mtime_ns


# ---------------------------------------------------------------------------
# Per-project LanceDB connection cache
# ---------------------------------------------------------------------------

# 專案 ID → (專案世代, 連線)；世代不同就換掉，不會越積越多。
_db_cache: dict[str, tuple[Any, Any]] = {}
_db_lock = Lock()


def get_project_db(ctx: ProjectContext) -> Any:
    """Return a cached LanceDB connection for the given project."""
    generation = project_generation(ctx)
    cached = _db_cache.get(ctx.project_id)
    if cached is not None and cached[0] == generation:
        return cached[1]

    with _db_lock:
        cached = _db_cache.get(ctx.project_id)
        if cached is not None and cached[0] == generation:
            return cached[1]

        import lancedb

        ctx.lancedb_path.parent.mkdir(parents=True, exist_ok=True)
        conn = lancedb.connect(str(ctx.lancedb_path))
        _db_cache[ctx.project_id] = (generation, conn)
        return conn


# ---------------------------------------------------------------------------
# Per-project SessionStore cache
# ---------------------------------------------------------------------------

_session_store_cache: dict[Path, tuple[Any, Any]] = {}
_session_store_lock = Lock()


def get_project_session_store(ctx: ProjectContext):
    """Return a cached SessionStore for the given project."""
    path = ctx.session_db_path
    generation = project_generation(ctx)
    cached = _session_store_cache.get(path)
    if cached is not None and cached[0] == generation:
        return cached[1]

    with _session_store_lock:
        cached = _session_store_cache.get(path)
        if cached is not None and cached[0] == generation:
            return cached[1]

        from memory.session_store import SessionStore

        store = SessionStore(db_path=str(path))
        _session_store_cache[path] = (generation, store)
        return store


def generate_project_id(label: str) -> str:
    """從用戶輸入的名稱自動產生 project_id。"""
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower().strip()).strip("-")
    suffix = hashlib.sha256(label.encode()).hexdigest()[:10]
    if slug and len(slug) <= 50:
        return f"{slug}-{suffix}"
    return f"proj-{suffix}"


def get_data_root() -> Path:
    """Return the data/projects root directory."""
    return _DATA_ROOT


def reset_caches() -> None:
    """Clear all cached connections and stores. For testing only."""
    global _db_cache, _session_store_cache
    with _db_lock:
        _db_cache = {}
    with _session_store_lock:
        _session_store_cache = {}
