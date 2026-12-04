"""Quick Q&A as a public page may show it, for principals that sit in a browser.

網站嵌入金鑰放在第三方網頁裡，任何人都拿得到。後台編輯器用的題目樹與展開結果
含隱藏的分類、隱藏的題目與答案（例如匯入時「兩題都留」的待整理題），以及來源檔路徑、
版本這些編輯用欄位，不能原樣給出去。這裡只留前台會顯示的部分：隱藏分類連同底下
只掛在它下面的分類一起拿掉，隱藏題目拿掉，欄位只留顯示需要的。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from knowledge.qa_csv import extract_image_id
from knowledge.qa_images import resolve_qa_image_path
from knowledge.qa_merged import _rows_of
from knowledge.qa_nodes import _get_nodes_file_path, get_node, get_node_tree

PUBLIC_PRINCIPAL_TYPES = frozenset({"embed_key"})

_ENTRY_FIELDS = ("question", "full_question", "image_id")
_ROW_FIELDS = ("index", "q", "a", "img", "url", "image_kind")
# 算一次要讀過每個分類的 QA 文件（鶴記約 5 秒），每張圖都重算頁面會卡死。
# 題目樹檔案一改就重算；只改 QA 文件的顯示欄時，最多晚這麼久才生效。
_IMAGE_CACHE_SECONDS = 60.0
_image_cache: dict[str, tuple[float, int, frozenset[Path]]] = {}
_image_cache_lock = threading.Lock()


def is_public_principal(principal_type: str) -> bool:
    return principal_type.strip() in PUBLIC_PRINCIPAL_TYPES


def _visible_tree(tree: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # 樹是從根往下展開的，同一個分類掛在多個父分類下會出現多次；
    # 只要有一條路徑沒經過隱藏分類，它就看得到。
    return [node for node in tree if not node.get("hidden")]


def _public_node(node: dict[str, Any]) -> dict[str, Any]:
    children = [_public_node(child) for child in _visible_tree(node.get("children", []))]
    visible_child_ids = {child["node_id"] for child in children}
    return {
        "node_id": node["node_id"],
        "label": node.get("label", ""),
        "order": node.get("order", 1.0),
        "child_ids": [cid for cid in node.get("child_ids", []) if cid in visible_child_ids],
        "qa_entries": [
            {field: entry.get(field) for field in _ENTRY_FIELDS}
            for entry in node.get("qa_entries", [])
            if not entry.get("hidden")
        ],
        "children": children,
    }


def public_node_tree(project_id: str) -> list[dict[str, Any]]:
    return [_public_node(node) for node in _visible_tree(get_node_tree(project_id))]


def _walk(nodes: list[dict[str, Any]]):
    for node in nodes:
        yield node
        yield from _walk(node.get("children", []))


def visible_node_ids(project_id: str) -> set[str]:
    return {node["node_id"] for node in _walk(public_node_tree(project_id))}


def _shown_rows(
    node: dict[str, Any],
    project_id: str,
    parsed_by_path: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    return [
        {field: row[field] for field in _ROW_FIELDS if field in row}
        for row in _rows_of(node, project_id, parsed_by_path)
        if not row.get("hidden")
    ]


def public_merged_rows(node_id: str, project_id: str) -> list[dict[str, Any]] | None:
    """The node's shown rows, or None when the node is missing or hidden."""
    if node_id not in visible_node_ids(project_id):
        return None
    node = get_node(node_id, project_id=project_id)
    return _shown_rows(node, project_id) if node else None


def _compute_visible_image_paths(project_id: str) -> frozenset[Path]:
    image_ids: set[str] = set()
    parsed_by_path: dict[str, dict[str, dict[str, Any]]] = {}
    for node in _walk(public_node_tree(project_id)):
        stored = get_node(node["node_id"], project_id=project_id)
        for row in _shown_rows(stored, project_id, parsed_by_path) if stored else []:
            if image_id := extract_image_id(row.get("img", "")):
                image_ids.add(image_id)
    resolved = (resolve_qa_image_path(image_id, project_id) for image_id in image_ids)
    return frozenset(path for path in resolved if path is not None)


def _nodes_signature(project_id: str) -> int:
    try:
        return _get_nodes_file_path(project_id).stat().st_mtime_ns
    except OSError:
        return 0


def visible_image_paths(project_id: str, *, now: float | None = None) -> frozenset[Path]:
    """Files that some shown question points at; orphans and hidden-only images stay private."""
    moment = time.monotonic() if now is None else now
    signature = _nodes_signature(project_id)
    with _image_cache_lock:
        cached = _image_cache.get(project_id)
        if cached and cached[0] > moment and cached[1] == signature:
            return cached[2]
    paths = _compute_visible_image_paths(project_id)
    with _image_cache_lock:
        _image_cache[project_id] = (moment + _IMAGE_CACHE_SECONDS, signature, paths)
    return paths


def clear_visible_image_cache() -> None:
    with _image_cache_lock:
        _image_cache.clear()
