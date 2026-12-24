"""Which quick question the visitor tapped, told from the text the front ends send.

前台、後台、官網聊天與展示機點快速問題時，送出的是「分類 題目」（例如「污水泵 EG」），不帶題目代碼。
分類名稱會把檢索帶去同分類的別題，所以先照原文認出是哪一題，檢索與附件都用那一題。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from knowledge.qa_nodes import _get_nodes_file_path, list_nodes


@dataclass(frozen=True, slots=True)
class TappedQuestion:
    question: str
    source_path: str


_Index = dict[str, TappedQuestion]
# 每一輪都會查，分類檔有好幾百 KB；檔案沒被寫過就用上次整理好的對照。
_cache: dict[str, tuple[tuple[int, int, int], _Index]] = {}


def _build_index(nodes: dict[str, dict[str, Any]]) -> _Index:
    index: _Index = {}
    for node in nodes.values():
        label = str(node.get("label") or "").strip()
        for entry in node.get("qa_entries", []):
            question = str(entry.get("question") or "").strip()
            if question:
                index.setdefault(f"{label} {question}", TappedQuestion(question, str(entry.get("source_path") or "")))
    return index


def tapped_question(text: str, project_id: str = "default") -> TappedQuestion | None:
    """The question *text* was sent for by a tap, or None for anything typed or spoken."""
    try:
        stat = _get_nodes_file_path(project_id).stat()
        signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        cached = _cache.get(project_id)
        if cached is None or cached[0] != signature:
            cached = _cache[project_id] = (signature, _build_index(list_nodes(project_id)))
    except (OSError, ValueError):  # 沒有分類檔或檔案損壞：當成一般問題，不影響回答
        return None
    return cached[1].get(text.strip())
