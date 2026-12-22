"""Split documents into the chunks that get embedded.

從 indexer.py 搬出來的，行為未改。這裡只管「一份文件要切成哪些塊」：純文字、
Markdown 標題、QA 問答、程式碼、CSV 各有各的切法。

切完之後的 embedding 與寫入 LanceDB 仍由 indexer.py 負責——切塊不需要知道
資料要存到哪裡去。
"""

from __future__ import annotations

import ast
import csv
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from typing import Any

from config import get_settings
from knowledge.fingerprint import fingerprint_document
from knowledge.qa_csv import _QA_METADATA_RE, extract_image_id, normalize_row_language
from knowledge.workspace import ALLOWED_CODE_SUFFIXES, ensure_workspace_scaffold
from memory.embedder import get_embedder
from personas.personas import extract_persona_id_from_relative_path


@dataclass(slots=True)
class ChunkSpec:
    text: str
    metadata: dict[str, Any]
    embed_text: str | None = None


_CSV_FIELD_ALIASES: dict[str, list[str]] = {
    "q": ["q", "question", "問題", "问题", "題目", "题目", "項目", "项目"],
    "a": ["a", "answer", "答案", "回答", "回覆", "解答", "說明", "内容", "內容"],
    "img": ["img", "image", "圖片", "图片"],
    "url": ["url", "link", "網址", "网址", "連結", "链接"],
    "index": ["index", "i", "順序", "id"],
    "language": ["language", "lang", "語言", "语言"],
}

_QUESTION_RE = re.compile(
    r"^(?:question|問題|问题|題目|题目|項目|项目|問|Q)\s*\d*\s*[：:.\s]?\s*(.+)$",
    re.IGNORECASE,
)
_ANSWER_RE = re.compile(
    r"^(?:answer|答案|回答|回覆|解答|說明|说明|内容|內容|答|A)\s*\d*\s*[：:.\s]?\s*(.+)$",
    re.IGNORECASE,
)
_MIN_QA_PAIRS_FOR_DETECTION = 1
_KNOWLEDGE_INDEX_FORMAT_VERSION = "2"


def _extract_qa_metadata(text: str) -> tuple[str, str, str]:
    """Extract ``(cleaned_text, image_id, url)`` from ``<!-- qa_metadata: ... -->`` comments."""
    match = _QA_METADATA_RE.search(text)
    if not match:
        return text, "", ""
    image_id = ""
    url = ""
    try:
        meta = json.loads(match.group(1))
    except json.JSONDecodeError:
        meta = None
    if isinstance(meta, dict):
        image_id = extract_image_id(str(meta.get("img") or ""))
        url = str(meta.get("url") or "").strip()
    cleaned = _QA_METADATA_RE.sub("", text).strip()
    return cleaned, image_id, url


def _extract_text_chunks(path: Path, workspace_root: Path | None = None) -> list[ChunkSpec]:
    # 指紋先算、內容後讀：兩步之間檔案被換掉時，最多是下次再索引一次，不會漏掉新內容。
    fingerprint = fingerprint_document(path)
    content = path.read_text(encoding="utf-8-sig")
    title = path.stem
    ws = workspace_root or ensure_workspace_scaffold()
    relative_path = path.relative_to(ws).as_posix()
    persona_id = extract_persona_id_from_relative_path(relative_path)

    # Code files: skip heading parsing, chunk by line groups with overlap
    if path.suffix.lower() in _CODE_EXTENSIONS:
        return _chunk_code_file(content, title, relative_path, fingerprint, persona_id)

    cleaned = _clean_text(content)

    # Mixed documents are common: concept prose first, a FAQ at the end. Split
    # into QA vs freeform regions so each is chunked appropriately, instead of
    # forcing the whole file through QA mode (which drops the prose) the moment
    # one Q&A pair appears.
    chunks: list[ChunkSpec] = []
    for kind, region in _partition_qa_and_freeform(cleaned):
        if kind == "qa":
            stripped = re.sub(r"^#{1,6}\s*", "", region, flags=re.MULTILINE)
            chunks.extend(
                _extract_markdown_qa_chunks(
                    stripped, title, relative_path, fingerprint, persona_id
                )
            )
        else:
            chunks.extend(
                _chunk_by_headings(region, title, relative_path, fingerprint, persona_id)
            )

    _renumber_chunk_indices(chunks)
    if relative_path.startswith("knowledge/qa/"):
        for chunk in chunks:
            heading_path = chunk.metadata.get("heading_path") or []
            if heading_path and chunk.embed_text is None:
                chunk.embed_text = _format_qa_embed_text(title, str(heading_path[-1]))
    return chunks


def _partition_qa_and_freeform(content: str) -> list[tuple[str, str]]:
    """Split markdown into ordered ("qa"|"free", text) regions.

    A QA region starts at the first ``Q`` line and runs through its answer and
    continuation lines; a heading line closes it back to freeform so prose under
    later headings stays freeform. Empty regions are dropped.
    """
    regions: list[tuple[str, list[str]]] = []

    def _append(kind: str, line: str) -> None:
        if regions and regions[-1][0] == kind:
            regions[-1][1].append(line)
        else:
            regions.append((kind, [line]))

    in_qa = False
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if _HEADING_LEVEL_RE.match(line):
            in_qa = False
            _append("free", raw_line)
            continue
        if line and _match_question(line):
            in_qa = True
        _append("qa" if in_qa else "free", raw_line)

    return [
        (kind, "\n".join(lines))
        for kind, lines in regions
        if "\n".join(lines).strip()
    ]


def _renumber_chunk_indices(chunks: list[ChunkSpec]) -> None:
    """Make chunk_index/chunk_id contiguous across mixed regions."""
    for index, chunk in enumerate(chunks):
        chunk.metadata["chunk_index"] = index
        path = chunk.metadata.get("path", "")
        chunk.metadata["chunk_id"] = f"{path}::{index}"


def _match_question(line: str) -> str | None:
    m = _QUESTION_RE.match(line)
    return m.group(1).strip() if m else None


def _match_answer(line: str) -> str | None:
    m = _ANSWER_RE.match(line)
    return m.group(1).strip() if m else None


def _extract_markdown_qa_chunks(
    content: str,
    title: str,
    relative_path: str,
    fingerprint: str,
    persona_id: str,
) -> list[ChunkSpec]:
    chunks: list[ChunkSpec] = []
    question: str | None = None
    answer_lines: list[str] = []
    chunk_index = 0

    def _flush_qa() -> None:
        nonlocal chunk_index
        if question and answer_lines:
            cleaned_answer, image_id, url = _extract_qa_metadata("\n".join(answer_lines))
            text = _format_qa_chunk(title, question, cleaned_answer.splitlines())
            metadata: dict[str, Any] = {
                "path": relative_path,
                "title": title,
                "heading_path": [],
                "chunk_index": chunk_index,
                "kind": "qa_markdown",
                "question": question,
                "persona_id": persona_id,
                "fingerprint": fingerprint,
                "chunk_id": f"{relative_path}::{chunk_index}",
                "char_count": len(text),
            }
            if image_id:
                metadata["image_id"] = image_id
            if url:
                metadata["url"] = url
            chunks.append(
                ChunkSpec(
                    text=text,
                    metadata=metadata,
                    embed_text=_format_qa_embed_text(title, question),
                )
            )
            chunk_index += 1

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        q_text = _match_question(line)
        if q_text:
            _flush_qa()
            question = q_text
            answer_lines = []
            continue

        a_text = _match_answer(line)
        if a_text:
            answer_lines.append(a_text)
            continue

        if question:
            answer_lines.append(line)

    _flush_qa()

    if len(chunks) < _MIN_QA_PAIRS_FOR_DETECTION:
        return []
    return chunks


# 標題會抄進底下每一塊的內容與 metadata。超過 200 字的多半是整段文字誤標成標題，當一般
# 段落處理：382 KB 的檔案配一個超長標題，曾讓重建索引用到 12 GB 記憶體。
_HEADING_LEVEL_RE = re.compile(r"^(#{1,6})\s+(\S.{0,199})$")

def _chunk_settings() -> tuple[int, int]:
    """Return (char_limit, overlap_chars) from config."""
    cfg = get_settings()
    overlap_chars = int(cfg.chunk_char_limit * cfg.chunk_overlap_ratio)
    return cfg.chunk_char_limit, overlap_chars


_CODE_EXTENSIONS = ALLOWED_CODE_SUFFIXES

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？\n])")


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two vectors."""
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def _split_into_sentences(text: str) -> list[str]:
    """Split text into sentences using Chinese/English punctuation boundaries."""
    parts = _SENTENCE_SPLIT_RE.split(text)
    return [s.strip() for s in parts if s.strip()]


def _semantic_split_sentences(sentences: list[str], threshold: float) -> list[list[str]]:
    """Group sentences into semantic chunks by embedding similarity.

    Adjacent sentences with cosine similarity >= *threshold* stay together.
    When similarity drops below threshold, a new group starts.
    """
    if len(sentences) <= 1:
        return [sentences] if sentences else []

    embedder = get_embedder()
    vectors = embedder.encode(sentences)

    groups: list[list[str]] = [[sentences[0]]]
    for i in range(1, len(sentences)):
        sim = _cosine_similarity(vectors[i - 1], vectors[i])
        if sim >= threshold:
            groups[-1].append(sentences[i])
        else:
            groups.append([sentences[i]])
    return groups


def _semantic_chunk_text(content: str, char_limit: int) -> list[str]:
    """Split content into semantically coherent segments respecting char_limit.

    1. Split into sentences
    2. Group by semantic similarity
    3. Merge small groups / split large groups to stay within char_limit
    """
    cfg = get_settings()
    sentences = _split_into_sentences(content)
    if not sentences:
        return []

    groups = _semantic_split_sentences(sentences, cfg.similarity_thresholds().chunk_split)

    # Merge/split groups to respect char_limit
    segments: list[str] = []
    buffer: list[str] = []
    buffer_len = 0

    for group in groups:
        group_text = "".join(group)
        # If single group exceeds limit, flush buffer first, then add group as-is
        # (it will be further split by _split_oversized_segment later)
        if len(group_text) > char_limit:
            if buffer:
                segments.append("".join(buffer))
                buffer = []
                buffer_len = 0
            segments.append(group_text)
            continue

        if buffer_len + len(group_text) > char_limit:
            segments.append("".join(buffer))
            buffer = list(group)
            buffer_len = len(group_text)
        else:
            buffer.extend(group)
            buffer_len += len(group_text)

    if buffer:
        segments.append("".join(buffer))

    return segments


@dataclass(slots=True, frozen=True)
class _HeadingBlock:
    """A contiguous block of paragraphs under one heading."""

    heading_path: tuple[str, ...]
    paragraphs: tuple[str, ...]


def _parse_heading_blocks(content: str) -> list[_HeadingBlock]:
    """Split markdown into heading-delimited blocks preserving heading hierarchy."""
    heading_stack: list[tuple[int, str]] = []
    blocks: list[_HeadingBlock] = []
    current_paragraphs: list[str] = []

    def _flush() -> None:
        path = tuple(h for _, h in heading_stack)
        text_paragraphs = [p for p in current_paragraphs if p.strip()]
        if text_paragraphs:
            blocks.append(
                _HeadingBlock(
                    heading_path=path,
                    paragraphs=tuple(text_paragraphs),
                )
            )

    for raw_line in content.split("\n"):
        match = _HEADING_LEVEL_RE.match(raw_line.strip())
        if match:
            _flush()
            current_paragraphs = []
            level = len(match.group(1))
            heading_text = match.group(2).strip()
            # Pop headings at same or deeper level
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, heading_text))
        else:
            current_paragraphs.append(raw_line)

    _flush()
    return blocks


def _extract_python_ast_blocks(content: str) -> list[str]:
    """Extract top-level functions and classes from Python source using AST.

    Returns a list of source code blocks.  If AST parsing fails, returns an
    empty list so the caller can fall back to blank-line splitting.
    """
    import ast
    import textwrap

    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []

    lines = content.splitlines(keepends=True)
    blocks: list[str] = []
    covered: set[int] = set()

    for node in ast.iter_child_nodes(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        start = node.lineno - 1  # 0-indexed
        end = node.end_lineno or (start + 1)
        block = "".join(lines[start:end]).rstrip()
        if block:
            blocks.append(block)
            covered.update(range(start, end))

    # Collect non-covered top-level lines (imports, constants, etc.)
    top_lines: list[str] = []
    for i, line in enumerate(lines):
        if i not in covered:
            top_lines.append(line)

    top_block = "".join(top_lines).strip()
    if top_block:
        blocks.insert(0, top_block)

    return blocks


def _chunk_code_file(
    content: str,
    title: str,
    relative_path: str,
    fingerprint: str,
    persona_id: str,
) -> list[ChunkSpec]:
    """Chunk a code file using AST (Python) or blank-line boundaries (others).

    Python files are split by top-level functions and classes via AST.
    Other code files fall back to blank-line splitting.
    Oversized blocks are further split to stay within char_limit.
    """
    suffix = Path(relative_path).suffix.lower()
    char_limit, overlap_chars = _chunk_settings()

    # Try AST splitting for Python files
    if suffix == ".py":
        ast_blocks = _extract_python_ast_blocks(content)
        if ast_blocks:
            return _assemble_code_chunks(
                ast_blocks, title, relative_path, fingerprint, persona_id, char_limit
            )

    # Fallback: blank-line splitting with overlap
    return _chunk_paragraphs(
        content,
        title,
        relative_path,
        fingerprint,
        persona_id,
        heading_path=(),
        chunk_index_start=0,
        is_code=True,
    )


def _assemble_code_chunks(
    blocks: list[str],
    title: str,
    relative_path: str,
    fingerprint: str,
    persona_id: str,
    char_limit: int,
) -> list[ChunkSpec]:
    """Assemble AST blocks into ChunkSpecs, merging small blocks and splitting large ones."""
    chunks: list[ChunkSpec] = []
    buffer: list[str] = []
    buffer_len = 0
    chunk_index = 0

    def _flush() -> None:
        nonlocal chunk_index
        if not buffer:
            return
        chunk_text = "\n\n".join(buffer)
        full_text = f"檔案：{relative_path}\n{chunk_text}"
        chunks.append(
            ChunkSpec(
                text=full_text,
                metadata={
                    "path": relative_path,
                    "title": title,
                    "heading_path": [],
                    "chunk_index": chunk_index,
                    "kind": "code",
                    "persona_id": persona_id,
                    "fingerprint": fingerprint,
                    "chunk_id": f"{relative_path}::{chunk_index}",
                    "char_count": len(full_text),
                },
            )
        )
        chunk_index += 1

    for block in blocks:
        if len(block) > char_limit:
            _flush()
            for piece in _split_oversized_segment(block, char_limit):
                buffer = [piece]
                _flush()
                buffer = []
            buffer_len = 0
            continue

        if buffer and buffer_len + len(block) + 2 > char_limit:
            _flush()
            buffer = [block]
            buffer_len = len(block)
        else:
            buffer.append(block)
            buffer_len += len(block) + (2 if len(buffer) > 1 else 0)

    _flush()
    return chunks


def _chunk_by_headings(
    content: str,
    title: str,
    relative_path: str,
    fingerprint: str,
    persona_id: str,
) -> list[ChunkSpec]:
    blocks = _parse_heading_blocks(content)
    if not blocks:
        # No headings found — fall back to plain paragraph splitting
        return _chunk_paragraphs(
            content, title, relative_path, fingerprint, persona_id, heading_path=()
        )

    chunks: list[ChunkSpec] = []
    for block in blocks:
        body, image_id, url = _extract_qa_metadata("\n\n".join(block.paragraphs))
        block_chunks = _chunk_paragraphs(
            body,
            title,
            relative_path,
            fingerprint,
            persona_id,
            heading_path=block.heading_path,
            chunk_index_start=len(chunks),
        )
        for chunk in block_chunks:
            if image_id:
                chunk.metadata["image_id"] = image_id
            if url:
                chunk.metadata["url"] = url
        chunks.extend(block_chunks)
    return chunks


def _split_oversized_segment(segment: str, char_limit: int) -> list[str]:
    """Split a single segment that exceeds char_limit into smaller pieces.

    Tries to split on sentence boundaries (。！？\n) first, falls back to
    hard character splits at *char_limit* intervals.
    """
    if len(segment) <= char_limit:
        return [segment]

    pieces: list[str] = []
    sentence_re = re.compile(r"(?<=[。！？\n])")
    sentences = [s for s in sentence_re.split(segment) if s.strip()]

    buf: list[str] = []
    buf_len = 0
    for sentence in sentences:
        if buf and buf_len + len(sentence) > char_limit:
            pieces.append("".join(buf))
            buf = [sentence]
            buf_len = len(sentence)
        else:
            buf.append(sentence)
            buf_len += len(sentence)
    if buf:
        pieces.append("".join(buf))

    # If sentence splitting still left oversized pieces, hard-split them
    final: list[str] = []
    for piece in pieces:
        while len(piece) > char_limit:
            final.append(piece[:char_limit])
            piece = piece[char_limit:]
        if piece.strip():
            final.append(piece)
    return final


def _chunk_paragraphs(
    content: str,
    title: str,
    relative_path: str,
    fingerprint: str,
    persona_id: str,
    *,
    heading_path: tuple[str, ...] = (),
    chunk_index_start: int = 0,
    is_code: bool = False,
) -> list[ChunkSpec]:
    char_limit, overlap_chars = _chunk_settings()
    kind = "code" if is_code else "freeform_markdown"

    if is_code:
        # Code files: split by blank lines (natural function/class boundaries)
        raw_segments = [s.strip() for s in content.split("\n\n") if s.strip()]
        segments: list[str] = []
        for seg in raw_segments:
            segments.extend(_split_oversized_segment(seg, char_limit))
    else:
        # Markdown/text: use semantic chunking for coherent segments
        segments = _semantic_chunk_text(content, char_limit)
        # Further split any oversized semantic segments
        final_segments: list[str] = []
        for seg in segments:
            final_segments.extend(_split_oversized_segment(seg, char_limit))
        segments = final_segments

    if not segments:
        return []

    chunks: list[ChunkSpec] = []
    buffer: list[str] = []
    current_length = 0
    chunk_index = chunk_index_start

    heading_label = " > ".join(heading_path) if heading_path else ""

    def _make_chunk(chunk_text: str) -> ChunkSpec:
        if is_code:
            full_text = f"檔案：{relative_path}\n{chunk_text}"
        else:
            prefix = f"主題：{title}"
            if heading_label:
                prefix += f"\n章節：{heading_label}"
            full_text = f"{prefix}\n內容：{chunk_text}"
        return ChunkSpec(
            text=full_text,
            metadata={
                "path": relative_path,
                "title": title,
                "heading_path": list(heading_path),
                "chunk_index": chunk_index,
                "kind": kind,
                "persona_id": persona_id,
                "fingerprint": fingerprint,
                "chunk_id": f"{relative_path}::{chunk_index}",
                "char_count": len(full_text),
            },
        )

    def _flush_buffer() -> list[str]:
        """Flush buffer into a chunk and return overlap segments for next chunk."""
        nonlocal chunk_index
        if not buffer:
            return []
        chunk_text = "\n\n".join(buffer)
        chunks.append(_make_chunk(chunk_text))
        chunk_index += 1
        return _calculate_overlap(buffer, overlap_chars)

    for segment in segments:
        additional = len(segment) + (2 if buffer else 0)
        if buffer and current_length + additional > char_limit:
            overlap_segs = _flush_buffer()
            buffer = overlap_segs + [segment]
            current_length = sum(len(s) for s in buffer) + 2 * max(len(buffer) - 1, 0)
            continue

        buffer.append(segment)
        current_length += additional

    _flush_buffer()
    return chunks


def _normalize_csv_fieldname(raw: str) -> str:
    key = raw.strip().lower()
    for canonical, aliases in _CSV_FIELD_ALIASES.items():
        if key in aliases:
            return canonical
    for canonical, aliases in _CSV_FIELD_ALIASES.items():
        if any(len(alias) >= 2 and alias in key for alias in aliases):
            return canonical
    return raw.strip()


def _extract_csv_chunks(path: Path, workspace_root: Path | None = None) -> list[ChunkSpec]:
    ws = workspace_root or ensure_workspace_scaffold()
    relative_path = path.relative_to(ws).as_posix()
    title = path.stem
    fingerprint = fingerprint_document(path)
    persona_id = extract_persona_id_from_relative_path(relative_path)

    chunks: list[ChunkSpec] = []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        try:
            header = next(reader)
        except StopIteration:
            return []

        alias_map: dict[str, int] = {}
        for index, raw_field in enumerate(header):
            canonical = _normalize_csv_fieldname(raw_field)
            if canonical not in alias_map:
                alias_map[canonical] = index

        if "q" not in alias_map and "a" not in alias_map:
            return []

        q_index = alias_map.get("q")
        a_index = alias_map.get("a")
        img_index = alias_map.get("img")
        url_index = alias_map.get("url")
        row_id_index = alias_map.get("index")
        language_index = alias_map.get("language")

        def _cell(row: list[str], index: int | None) -> str:
            return row[index].strip() if index is not None and index < len(row) else ""

        for row_number, row in enumerate(reader, start=2):
            question = _cell(row, q_index)
            answer = _cell(row, a_index)
            if not question and not answer:
                continue

            text = _format_qa_chunk(title, question or "未命名問題", [answer or ""])
            language = normalize_row_language(_cell(row, language_index))
            chunks.append(
                ChunkSpec(
                    text=text,
                    metadata={
                        **({"language": language} if language else {}),
                        "path": relative_path,
                        "title": title,
                        "heading_path": [],
                        "chunk_index": row_number,
                        "kind": "qa_csv",
                        "question": question,
                        "persona_id": persona_id,
                        "row_number": row_number,
                        "row_index": _cell(row, row_id_index),
                        "image_id": extract_image_id(_cell(row, img_index)),
                        "url": _cell(row, url_index),
                        "fingerprint": fingerprint,
                        "chunk_id": f"{relative_path}::{row_number}",
                        "char_count": len(text),
                    },
                    embed_text=_format_qa_embed_text(title, question or "未命名問題"),
                )
            )

    return chunks


def _format_qa_embed_text(title: str, question: str) -> str:
    """QA 檢索以問題為主：長答案會稀釋向量，embedding 只吃主題+問題，完整答案留在 text 供檢索後回填。"""
    return f"主題：{title}\n問題：{question.strip()}"


def _strip_images(line: str) -> str:
    """Remove every ``![alt](target)`` in one pass over the line.

    不用正則：碰到一長串沒有結尾的 ``![`` 時，每個起點都要掃到行尾，200 KB 就要十幾秒，
    而且全程佔著 GIL，整個服務跟著停。
    """
    parts: list[str] = []
    kept = start = 0
    bracket = paren = -1
    while (start := line.find("![", start)) >= 0:
        if bracket < start + 2 and (bracket := line.find("]", start + 2)) < 0:
            break
        if line[bracket + 1:bracket + 2] != "(":
            start += 2
            continue
        if paren < bracket + 2 and (paren := line.find(")", bracket + 2)) < 0:
            break
        parts.append(line[kept:start])
        kept = start = paren + 1
    parts.append(line[kept:])
    return "".join(parts)


def _clean_text(content: str) -> str:
    """Remove image markdown but preserve headings for heading-aware chunking."""
    return "\n".join(_strip_images(line) for line in content.splitlines()).strip()


def _format_qa_chunk(title: str, question: str, answer_lines: list[str]) -> str:
    answer = "\n".join(line.strip() for line in answer_lines if line.strip())
    return f"主題：{title}\n問題：{question.strip()}\n回答：{answer}"


def _calculate_overlap(buffer: list[str], overlap_chars: int) -> list[str]:
    """Collect trailing segments from buffer that fit within overlap_chars."""
    if overlap_chars <= 0 or not buffer:
        return []

    overlap_segs: list[str] = []
    overlap_len = 0
    for seg in reversed(buffer):
        candidate = len(seg) + (2 if overlap_segs else 0)
        # Always include at least the last segment for continuity
        if overlap_segs and overlap_len + candidate > overlap_chars:
            break
        overlap_segs.insert(0, seg)
        overlap_len += candidate
    return overlap_segs


def _pick_first(row: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if value is not None:
            text = str(value).strip()
            if text:
                return text
    return ""
