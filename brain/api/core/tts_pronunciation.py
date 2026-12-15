"""Project pronunciation overrides for VoxCPM."""

from __future__ import annotations

import logging
from hashlib import sha256

logger = logging.getLogger(__name__)

PRONUNCIATION_FILENAME = "TTS_PRONUNCIATION.md"
SPOKEN_FILENAME = "TTS_SPOKEN.md"
_MAX_ENTRIES = 500
_MARKUP_CHARS = frozenset("{}｛｝|｜")


def _parse(content: str, *, reject_markup: bool = True) -> list[tuple[str, str]]:
    entries: dict[str, str] = {}
    valid_lines = 0
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not key or not value:
            continue
        if reject_markup and not _MARKUP_CHARS.isdisjoint(key + value):
            continue
        entries[key] = value
        valid_lines += 1
        if valid_lines == _MAX_ENTRIES:
            break
    return list(entries.items())


def _load_workspace_table(
    project_id: str, filename: str, *, reject_markup: bool,
) -> tuple[list[tuple[str, str]], str]:
    """Read entries and version from a single snapshot of a workspace lookup file."""
    from infra.project_context import resolve_project_context

    try:
        root = resolve_project_context(project_id).workspace_root.resolve()
        path = (root / filename).resolve()
        if not path.is_relative_to(root):
            return [], ""
        raw = path.read_bytes()
        content = raw.decode("utf-8-sig")
    except UnicodeError as exc:
        logger.warning("TTS pronunciation unavailable: %s", type(exc).__name__)
        return [], ""
    except (FileNotFoundError, ValueError):
        return [], ""
    except (OSError, RuntimeError) as exc:
        logger.warning("TTS pronunciation unavailable: %s", type(exc).__name__)
        return [], ""
    return _parse(content, reject_markup=reject_markup), sha256(raw).hexdigest()[:12]


def load_pronunciation(project_id: str) -> tuple[list[tuple[str, str]], str]:
    """Read entries and version from a single snapshot of TTS_PRONUNCIATION.md."""
    return _load_workspace_table(project_id, PRONUNCIATION_FILENAME, reject_markup=True)


def pronunciation_entries(project_id: str) -> list[tuple[str, str]]:
    return load_pronunciation(project_id)[0]


def load_spoken(project_id: str) -> tuple[list[tuple[str, str]], str]:
    """Read entries and version from a single snapshot of TTS_SPOKEN.md."""
    return _load_workspace_table(project_id, SPOKEN_FILENAME, reject_markup=True)


def spoken_entries(project_id: str) -> list[tuple[str, str]]:
    return load_spoken(project_id)[0]
