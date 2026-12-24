"""Which quick question the visitor tapped, told from the text the front ends send.

前台、後台、官網聊天與展示機點快速問題時，送出的是「分類 題目」（例如「污水泵 EG」），不帶題目代碼。
分類名稱會把檢索帶去同分類的別題，所以先照原文認出是哪一題，檢索與附件都用那一題。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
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
    ambiguous: set[str] = set()
    for node in nodes.values():
        label = str(node.get("label") or "").strip()
        for entry in node.get("qa_entries", []):
            question = str(entry.get("question") or "").strip()
            if not question:
                continue
            sent, tapped = f"{label} {question}", TappedQuestion(question, str(entry.get("source_path") or ""))
            if index.setdefault(sent, tapped) != tapped:
                ambiguous.add(sent)
    # 兩個同名分類各有一題同名、來自不同文件時，光看文字分不出是哪一題，照一般問題處理。
    return {sent: tapped for sent, tapped in index.items() if sent not in ambiguous}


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


def tapped_record(text: str, project_id: str = "default") -> dict[str, Any] | None:
    """The tapped question's own row, shaped like a search result, or None for any other turn.

    題名很短（「DPI」）或跟別題相近時，語意檢索會查到別題而漏掉它自己；已經知道是哪一題，就直接讀文件。
    """
    tapped = tapped_question(text, project_id)
    if tapped is None or not tapped.source_path:
        return None
    from knowledge.chunking import _format_qa_chunk
    from knowledge.doc_meta import list_disabled_document_paths
    from knowledge.qa_csv import extract_image_id
    from knowledge.qa_merged import MergedSaveError, read_question

    if tapped.source_path in list_disabled_document_paths(project_id):
        return None
    try:
        row = read_question(tapped.source_path, tapped.question, project_id)
    except (MergedSaveError, OSError, ValueError):  # 文件剛被改掉或刪掉：照一般檢索
        return None
    title = PurePosixPath(tapped.source_path).stem
    record = {
        "text": _format_qa_chunk(title, tapped.question, str(row.get("a") or "").splitlines()),
        "path": tapped.source_path,
        "title": title,
        "chunk_id": f"tapped:{tapped.source_path}:{tapped.question}",
        "_distance": 0.0,
    }
    if image_id := extract_image_id(row.get("img") or ""):
        record["image_id"] = image_id
    if url := str(row.get("url") or "").strip():
        record["url"] = url
    return record
