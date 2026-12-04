"""Project pronunciation overrides for VoxCPM."""

from __future__ import annotations

import logging
from hashlib import sha256

logger = logging.getLogger(__name__)

PRONUNCIATION_FILENAME = "TTS_PRONUNCIATION.md"
_MAX_ENTRIES = 500
_MARKUP_CHARS = frozenset("{}｛｝|｜")


def _parse(content: str) -> list[tuple[str, str]]:
    entries: dict[str, str] = {}
    valid_lines = 0
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        word, _, lomaji = line.partition("=")
        word, lomaji = word.strip(), lomaji.strip()
        if not word or not lomaji or not _MARKUP_CHARS.isdisjoint(word + lomaji):
            continue
        entries[word] = lomaji
        valid_lines += 1
        if valid_lines == _MAX_ENTRIES:
            break
    return list(entries.items())


def load_pronunciation(project_id: str) -> tuple[list[tuple[str, str]], str]:
    """Read entries and version from a single snapshot of the workspace file."""
    from infra.project_context import resolve_project_context

    try:
        root = resolve_project_context(project_id).workspace_root.resolve()
        path = (root / PRONUNCIATION_FILENAME).resolve()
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
    return _parse(content), sha256(raw).hexdigest()[:12]


def pronunciation_entries(project_id: str) -> list[tuple[str, str]]:
    return load_pronunciation(project_id)[0]
