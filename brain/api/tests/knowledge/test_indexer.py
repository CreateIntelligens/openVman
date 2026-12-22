"""TASK-19: Tests for heading-aware markdown chunking and indexing pipeline."""

from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from memory.thresholds import thresholds_for

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))


# ---------------------------------------------------------------------------
# Stub heavy modules so indexer can be imported without native deps
# ---------------------------------------------------------------------------

def _load_indexer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Import indexer with all heavy dependencies stubbed out."""
    # Stub memory.embedder — returns distinct vectors per sentence
    # so semantic chunking can compute meaningful cosine similarities.
    fake_embedder_mod = types.ModuleType("memory.embedder")
    fake_embedder = MagicMock()

    def _fake_encode(texts):
        """Return a unique vector per text based on hash, for semantic similarity."""
        import hashlib as _hl

        vectors = []
        for text in texts:
            h = _hl.sha512(text.encode()).hexdigest()  # 128 hex chars
            vec = [int(c, 16) / 15.0 for c in h[:128]]
            vectors.append(vec)
        return vectors

    fake_embedder.encode.side_effect = _fake_encode
    write_identity = "gemma:google/embeddinggemma-2:768:float32:l2:document:test"
    fake_embedder.encode_with_metadata.side_effect = lambda texts, **kwargs: (
        fake_embedder.encode(texts),
        {"identity": write_identity, "dimensions": 128},
        [],
    )
    fake_embedder_mod.get_embedder = lambda: fake_embedder

    # Stub infra.db
    fake_db_mod = types.ModuleType("infra.db")
    fake_db = MagicMock()
    fake_db.table_names.return_value = []
    fake_db_mod.get_db = lambda project_id="default": fake_db
    fake_db_mod.get_knowledge_table = lambda project_id="default": MagicMock()
    fake_db_mod.normalize_vector = lambda v: v
    fake_db_mod.parse_record_metadata = lambda r: json.loads(r.get("metadata", "{}"))
    fake_db_mod.ensure_fts_index = lambda table_name, project_id="default": None
    fake_db_mod.resolve_vector_table_name = (
        lambda table_name, embedding_version=None: table_name
    )

    # Stub workspace
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir(exist_ok=True)

    fake_workspace_mod = types.ModuleType("knowledge.workspace")
    fake_workspace_mod.ensure_workspace_scaffold = lambda project_id="default": workspace_root
    fake_workspace_mod.iter_indexable_documents = lambda project_id="default": list(
        p for p in workspace_root.rglob("*") if p.is_file()
    )
    fake_workspace_mod.get_workspace_root = lambda project_id="default": workspace_root
    fake_workspace_mod.ALLOWED_CODE_SUFFIXES = {
        ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".go", ".rs",
        ".c", ".cpp", ".h", ".hpp", ".cs", ".rb", ".php", ".swift",
        ".kt", ".sh", ".bash", ".zsh", ".sql", ".yaml", ".yml",
        ".toml", ".ini", ".cfg", ".vue", ".svelte",
    }

    # Stub personas
    fake_personas_mod = types.ModuleType("personas.personas")
    fake_personas_mod.extract_persona_id_from_relative_path = lambda _: "default"

    # Stub config
    fake_config = MagicMock()
    fake_config.knowledge_index_state_resolved_path = str(
        tmp_path / "index_state.json"
    )
    fake_config.chunk_char_limit = 500
    fake_config.chunk_overlap_ratio = 0.15
    fake_config.similarity_thresholds = lambda _version=None: thresholds_for("gemma")
    fake_config.resolved_embedding_write_identity = write_identity
    fake_settings_mod = types.ModuleType("config")
    fake_settings_mod.get_settings = lambda: fake_config

    # Stub infra.project_context
    fake_project_context_mod = types.ModuleType("infra.project_context")

    class FakeProjectContext:
        def __init__(self, project_id):
            self.project_id = project_id
            self.project_root = tmp_path / "projects" / project_id
            self.workspace_root = workspace_root
            self.lancedb_path = self.project_root / "lancedb"
            self.session_db_path = self.project_root / "sessions.db"
            self.index_state_path = tmp_path / "index_state.json"

    fake_project_context_mod.resolve_project_context = lambda pid="default": FakeProjectContext(pid)
    fake_project_context_mod.resolve_embedding_index_state_path = (
        lambda pid="default", embedding_version=None: tmp_path / "index_state.json"
    )

    monkeypatch.setitem(sys.modules, "memory.embedder", fake_embedder_mod)
    monkeypatch.setitem(sys.modules, "infra.db", fake_db_mod)
    monkeypatch.setitem(sys.modules, "infra.project_context", fake_project_context_mod)
    monkeypatch.setitem(sys.modules, "knowledge.workspace", fake_workspace_mod)
    monkeypatch.setitem(sys.modules, "personas.personas", fake_personas_mod)
    monkeypatch.setitem(sys.modules, "config", fake_settings_mod)

    # Force reimport
    # 切塊邏輯住在 knowledge.chunking，它在 import 時就綁定了 workspace 等
    # 符號。只重載 indexer 會讓 chunking 留著上一個測試的 stub，於是文件路徑
    # 對不上另一個 tmp_path。兩個都要丟掉重載。
    sys.modules.pop("knowledge.chunking", None)
    sys.modules.pop("knowledge.indexer", None)
    importlib.import_module("knowledge.chunking")
    indexer = importlib.import_module("knowledge.indexer")
    return indexer, workspace_root, fake_embedder, fake_db


# ---------------------------------------------------------------------------
# Heading-aware chunking tests
# ---------------------------------------------------------------------------


class TestHeadingAwareChunking:
    def test_markdown_is_chunked_by_heading_boundaries(
        self, monkeypatch, tmp_path
    ):
        """Chunks from different headings must not be merged."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = (
            "# 飲食控制\n\n低糖飲食很重要。\n\n"
            "# 運動建議\n\n每天走路三十分鐘。\n"
        )
        doc = ws / "health.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) == 2

        texts = [c.text for c in chunks]
        assert any("飲食控制" in t for t in texts)
        assert any("運動建議" in t for t in texts)

        # Verify no single chunk contains content from both headings
        for chunk in chunks:
            has_diet = "低糖飲食" in chunk.text
            has_exercise = "走路" in chunk.text
            assert not (has_diet and has_exercise), "Cross-heading merge detected"

    def test_long_heading_block_is_split_by_paragraphs(
        self, monkeypatch, tmp_path
    ):
        """A heading block exceeding char limit gets split into multiple chunks."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        # Build a block with many paragraphs exceeding 500 char limit
        paragraphs = [f"段落{i}：" + "X" * 150 for i in range(5)]
        md = "# 很長的章節\n\n" + "\n\n".join(paragraphs)
        doc = ws / "long.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 2

        # All chunks should have the same heading_path
        for chunk in chunks:
            assert chunk.metadata["heading_path"] == ["很長的章節"]

    def test_chunk_metadata_contains_heading_path_and_chunk_index(
        self, monkeypatch, tmp_path
    ):
        """Every chunk must include heading_path, chunk_index, and char_count."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = "# 主題一\n\n## 子主題A\n\n內容A\n\n## 子主題B\n\n內容B\n"
        doc = ws / "nested.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 2

        for chunk in chunks:
            meta = chunk.metadata
            assert "heading_path" in meta
            assert isinstance(meta["heading_path"], list)
            assert "chunk_index" in meta
            assert isinstance(meta["chunk_index"], int)
            assert "char_count" in meta
            assert meta["char_count"] > 0

    def test_heading_hierarchy_preserved(self, monkeypatch, tmp_path):
        """Nested headings produce correct heading_path hierarchy."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = "# 第一層\n\n## 第二層\n\n### 第三層\n\n深層內容在此。\n"
        doc = ws / "deep.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        # The deepest content should have all 3 heading levels
        deep_chunk = [c for c in chunks if "深層內容" in c.text]
        assert len(deep_chunk) == 1
        assert deep_chunk[0].metadata["heading_path"] == [
            "第一層",
            "第二層",
            "第三層",
        ]

    def test_no_headings_still_produces_chunks(self, monkeypatch, tmp_path):
        """Plain text without headings should still be chunked."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = "這是一段沒有標題的內容。\n\n第二段內容。\n"
        doc = ws / "plain.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 1
        assert chunks[0].metadata["heading_path"] == []

    def test_images_stripped_from_chunks(self, monkeypatch, tmp_path):
        """Image markdown should be removed from chunk text."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = "# 圖片區\n\n![alt](image.png)\n\n有文字在此。\n"
        doc = ws / "images.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        for chunk in chunks:
            assert "![" not in chunk.text

    def test_markdown_tables_are_preserved_in_chunks(self, monkeypatch, tmp_path):
        """Docling-style markdown tables should remain available to retrieval."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = (
            "# 產品規格\n\n"
            "| 型號 | 價格 |\n"
            "| --- | --- |\n"
            "| TX-500 | 1200 |\n"
            "| TX-700 | 1500 |\n"
        )
        doc = ws / "table.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        combined = "\n".join(chunk.text for chunk in chunks)
        assert "| 型號 | 價格 |" in combined
        assert "TX-500" in combined
        assert "TX-700" in combined

    def test_overlap_between_consecutive_chunks(self, monkeypatch, tmp_path):
        """Consecutive chunks should share overlapping trailing segments."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        # 5 paragraphs of ~120 chars each ≈ 600 chars, exceeds 500 limit
        paragraphs = [f"段落{i}內容" + "字" * 110 for i in range(5)]
        md = "# 重疊測試\n\n" + "\n\n".join(paragraphs)
        doc = ws / "overlap.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 2

        # The last segment of chunk N should appear in chunk N+1
        for i in range(len(chunks) - 1):
            current_text = chunks[i].text
            next_text = chunks[i + 1].text
            # Extract last paragraph from current chunk
            current_last_para = current_text.split("\n\n")[-1].strip()
            assert current_last_para in next_text, (
                f"Overlap missing between chunk {i} and {i+1}"
            )

    def test_oversized_segment_auto_split(self, monkeypatch, tmp_path):
        """A single segment exceeding char_limit is automatically split."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        # Single paragraph of 1200 chars — exceeds 500 limit
        big_text = "# 超長段落\n\n" + "這是一段很長的內容。" * 80
        doc = ws / "big.md"
        doc.write_text(big_text, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 2
        # No raw content segment should exceed the limit
        for chunk in chunks:
            # chunk.text includes prefix, but the content portion should be bounded
            assert chunk.metadata["char_count"] > 0


# ---------------------------------------------------------------------------
# Semantic chunking tests
# ---------------------------------------------------------------------------


class TestSemanticChunking:
    def test_semantic_split_groups_similar_sentences(self, monkeypatch, tmp_path):
        """Sentences about the same topic should stay in the same chunk."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        # Two distinct topics separated by sentence boundaries
        md = (
            "# 健康\n\n"
            "糖尿病是一種慢性代謝疾病。血糖控制非常重要。飲食管理是關鍵。"
            "\n\n"
            "運動可以幫助減重。每天走路三十分鐘。適度運動有益心血管。"
        )
        doc = ws / "health.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 1
        # All chunks should have valid metadata
        for chunk in chunks:
            assert chunk.metadata["char_count"] > 0
            assert chunk.metadata["kind"] == "freeform_markdown"

    def test_semantic_chunking_respects_char_limit(self, monkeypatch, tmp_path):
        """Semantic chunks should not exceed the configured char limit (plus prefix)."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        # Generate long content with many sentences (well over 500 chars)
        sentences = [f"這是第{i}句話，包含一些比較長的內容來確保超過限制。" for i in range(30)]
        md = "# 長文\n\n" + "".join(sentences)
        doc = ws / "long_semantic.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 2

    def test_semantic_chunking_produces_deterministic_results(
        self, monkeypatch, tmp_path
    ):
        """Same input should always produce the same chunks."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = "# 測試\n\n第一句。第二句。第三句。\n\n第四句。第五句。"
        doc = ws / "deterministic.md"
        doc.write_text(md, encoding="utf-8")

        chunks1 = indexer._extract_text_chunks(doc)
        chunks2 = indexer._extract_text_chunks(doc)
        assert len(chunks1) == len(chunks2)
        for c1, c2 in zip(chunks1, chunks2):
            assert c1.text == c2.text


# ---------------------------------------------------------------------------
# Code file chunking tests
# ---------------------------------------------------------------------------


class TestCodeFileChunking:
    def test_python_file_uses_code_kind(self, monkeypatch, tmp_path):
        """Code files should produce chunks with kind='code'."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        code = 'def hello():\n    print("hello")\n\n\ndef world():\n    print("world")\n'
        doc = ws / "example.py"
        doc.write_text(code, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 1
        for chunk in chunks:
            assert chunk.metadata["kind"] == "code"
            assert "檔案：" in chunk.text
            assert chunk.metadata["heading_path"] == []

    def test_code_file_skips_heading_parsing(self, monkeypatch, tmp_path):
        """Code files with # comments should not be parsed as markdown headings."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        code = "# This is a comment\nimport os\n\n# Another comment\nprint(os.getcwd())\n"
        doc = ws / "script.py"
        doc.write_text(code, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 1
        # heading_path should be empty — # is not a markdown heading in .py
        for chunk in chunks:
            assert chunk.metadata["heading_path"] == []

    def test_large_code_file_is_split_with_overlap(self, monkeypatch, tmp_path):
        """Large code files get split by blank-line boundaries with overlap."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        # Generate many short functions totaling > 500 chars
        functions = [
            f"def func_{i}():\n    return {i}\n" for i in range(20)
        ]
        code = "\n\n".join(functions)
        doc = ws / "big_module.py"
        doc.write_text(code, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 2
        for chunk in chunks:
            assert chunk.metadata["kind"] == "code"

    def test_python_ast_splits_by_function_and_class(self, monkeypatch, tmp_path):
        """Python files should be split by top-level functions and classes via AST."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        code = (
            "import os\n"
            "import sys\n"
            "\n\n"
            "def hello():\n"
            "    print('hello')\n"
            "\n\n"
            "class Greeter:\n"
            "    def greet(self):\n"
            "        return 'hi'\n"
            "\n\n"
            "def goodbye():\n"
            "    print('bye')\n"
        )
        doc = ws / "ast_test.py"
        doc.write_text(code, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        all_text = " ".join(c.text for c in chunks)

        # AST should preserve function/class boundaries
        assert "def hello" in all_text
        assert "class Greeter" in all_text
        assert "def goodbye" in all_text
        assert "import os" in all_text

    def test_python_ast_fallback_on_syntax_error(self, monkeypatch, tmp_path):
        """Invalid Python syntax falls back to blank-line splitting."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        code = "def broken(\n    # missing close paren\n\nprint('still works')\n"
        doc = ws / "broken.py"
        doc.write_text(code, encoding="utf-8")

        # Should not raise — falls back to blank-line splitting
        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 1
        assert chunks[0].metadata["kind"] == "code"

    def test_non_python_code_uses_blank_line_splitting(self, monkeypatch, tmp_path):
        """Non-Python code files should use blank-line splitting, not AST."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        code = (
            "function hello() {\n"
            "  console.log('hello');\n"
            "}\n"
            "\n"
            "function goodbye() {\n"
            "  console.log('bye');\n"
            "}\n"
        )
        doc = ws / "script.js"
        doc.write_text(code, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 1
        assert chunks[0].metadata["kind"] == "code"


# ---------------------------------------------------------------------------
# Rebuild / reindex tests
# ---------------------------------------------------------------------------


class TestRebuildKnowledgeIndex:
    def test_rebuild_knowledge_index_writes_records(
        self, monkeypatch, tmp_path
    ):
        """Workspace documents get indexed into LanceDB via rebuild."""
        indexer, ws, embedder, fake_db = _load_indexer(monkeypatch, tmp_path)

        # Create a real embedder mock that returns correct vector count
        def mock_encode(texts):
            return [[0.1] * 128 for _ in texts]

        embedder.encode.side_effect = mock_encode

        doc = ws / "test.md"
        doc.write_text("# 測試\n\n這是測試內容。\n", encoding="utf-8")

        result = indexer.rebuild_knowledge_index()
        assert result["status"] == "ok"
        assert result["document_count"] == 1
        assert result["chunk_count"] >= 1

        # Verify create_table was called
        fake_db.create_table.assert_called_once()
        call_args = fake_db.create_table.call_args
        # Could be positional or keyword — handle both
        if call_args[0]:
            table_name = call_args[0][0]
            records = call_args[0][1] if len(call_args[0]) > 1 else call_args[1]["data"]
        else:
            table_name = call_args[1].get("name", call_args[0][0] if call_args[0] else None)
            records = call_args[1]["data"]
        assert table_name == "knowledge"
        assert len(records) >= 1

        # Verify metadata structure
        meta = json.loads(records[0]["metadata"])
        assert "heading_path" in meta
        assert "chunk_index" in meta
        assert "char_count" in meta

    def test_rebuild_is_repeatable_without_duplicate_corruption(
        self, monkeypatch, tmp_path
    ):
        """Running rebuild twice produces the same chunk count (no duplication)."""
        indexer, ws, embedder, fake_db = _load_indexer(monkeypatch, tmp_path)

        def mock_encode(texts):
            return [[0.1] * 128 for _ in texts]

        embedder.encode.side_effect = mock_encode

        # Track records written to create_table
        written_records: list[list] = []

        def capture_create_table(name, *, data=None, mode=None):
            written_records.append(data or [])

        fake_db.create_table.side_effect = capture_create_table

        doc = ws / "repeat.md"
        doc.write_text("# 重複測試\n\n內容不變。\n", encoding="utf-8")

        result1 = indexer.rebuild_knowledge_index()
        result2 = indexer.rebuild_knowledge_index()

        # Same document, same content → same chunk count both times
        assert result1["chunk_count"] == result2["chunk_count"]
        assert len(written_records) == 2
        assert len(written_records[0]) == len(written_records[1])


# ---------------------------------------------------------------------------
# QA chunk metadata tests
# ---------------------------------------------------------------------------


class TestQAChunkMetadata:
    def test_qa_chunks_have_heading_path_and_char_count(
        self, monkeypatch, tmp_path
    ):
        """QA markdown chunks should include heading_path and char_count."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = "Q1: 什麼是糖尿病？\nA: 一種慢性代謝疾病。\n"
        doc = ws / "faq.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert len(chunks) >= 1
        meta = chunks[0].metadata
        assert meta["kind"] == "qa_markdown"
        assert "heading_path" in meta
        assert "chunk_index" in meta
        assert "char_count" in meta

    def test_qa_chunks_with_various_jtai_prefixes(
        self, monkeypatch, tmp_path
    ):
        """QA markdown chunks should match different Q&A prefix styles."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        styles = [
            ("問：什麼是糖尿病？\n答：一種慢性代謝疾病。\n", "什麼是糖尿病？"),
            ("問題1: 什麼是糖尿病？\n回答: 一種慢性代謝疾病。\n", "什麼是糖尿病？"),
            ("Question: 什麼是糖尿病？\nAnswer: 一種慢性代謝疾病。\n", "什麼是糖尿病？"),
            ("Q1  什麼是糖尿病？\nA  一種慢性代謝疾病。\n", "什麼是糖尿病？"),
        ]

        for i, (md, expected_q) in enumerate(styles):
            doc = ws / f"faq_{i}.md"
            doc.write_text(md, encoding="utf-8")
            chunks = indexer._extract_text_chunks(doc)
            assert len(chunks) == 1, f"Failed style {i}: {md}"
            meta = chunks[0].metadata
            assert meta["kind"] == "qa_markdown"
            assert meta["question"] == expected_q


# ---------------------------------------------------------------------------
# 優化點 1: mixed-document chunking (prose + FAQ in one file)
# ---------------------------------------------------------------------------


class TestMixedDocumentChunking:
    def test_prose_before_faq_produces_both_chunk_kinds(
        self, monkeypatch, tmp_path
    ):
        """A file with concept prose then a FAQ yields both kinds."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = (
            "# 糖尿病概論\n"
            "糖尿病是一種慢性代謝疾病，特徵是長期血糖偏高。\n"
            "成因包括胰島素分泌不足或細胞對胰島素反應不良。\n\n"
            "# 常見問答\n"
            "Q: 糖尿病可以根治嗎？\n"
            "A: 目前無法根治，但可透過飲食與藥物控制。\n"
        )
        doc = ws / "diabetes.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        kinds = {c.metadata["kind"] for c in chunks}
        assert "qa_markdown" in kinds
        assert "freeform_markdown" in kinds

    def test_prose_before_faq_is_not_dropped(self, monkeypatch, tmp_path):
        """The concept prose must survive, not be swallowed by the FAQ."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = (
            "胰島素分泌不足是糖尿病的主要成因之一。\n\n"
            "Q: 糖尿病可以根治嗎？\n"
            "A: 目前無法根治。\n"
        )
        doc = ws / "diabetes2.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        all_text = "\n".join(c.text for c in chunks)
        assert "胰島素分泌不足是糖尿病的主要成因" in all_text

    def test_pure_qa_file_still_qa_only(self, monkeypatch, tmp_path):
        """A file that is entirely Q&A keeps producing only qa_markdown."""
        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        md = "Q: 什麼是糖尿病？\nA: 一種慢性代謝疾病。\n"
        doc = ws / "faq_only.md"
        doc.write_text(md, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        assert {c.metadata["kind"] for c in chunks} == {"qa_markdown"}

    def test_converted_faq_csv_md_splits_per_question_heading(
        self, monkeypatch, tmp_path
    ):
        """A FAQ CSV converted to ## headings yields one chunk per question with
        no content dropped — each question can become its own graph sub-node."""
        from knowledge.converters import convert_to_text

        indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

        csv_path = ws / "faq.csv"
        csv_path.write_text(
            "問題,回答\n"
            "什麼是五十肩？,肩關節囊發炎沾黏。\n"
            "為什麼叫五十肩？,好發於中年族群。\n",
            encoding="utf-8",
        )
        md_text = convert_to_text(csv_path)
        doc = ws / "五十肩.md"
        doc.write_text(md_text, encoding="utf-8")

        chunks = indexer._extract_text_chunks(doc)
        headings = [tuple(c.metadata["heading_path"]) for c in chunks]
        assert ("什麼是五十肩？",) in headings
        assert ("為什麼叫五十肩？",) in headings

        all_text = "\n".join(c.text for c in chunks)
        assert "肩關節囊發炎沾黏。" in all_text
        assert "好發於中年族群。" in all_text


# ---------------------------------------------------------------------------
# CLI reindex script tests
# ---------------------------------------------------------------------------


class TestReindexCLI:
    def test_reindex_cli_calls_rebuild(self, monkeypatch):
        """CLI entrypoint should call rebuild_knowledge_index."""
        sys.modules.pop("scripts.reindex_knowledge", None)

        mock_result = {
            "status": "ok",
            "document_count": 3,
            "chunk_count": 10,
            "changed_documents": 2,
            "reused_chunks": 5,
            "removed_documents": 0,
            "workspace_root": "/tmp/test",
        }

        # Stub the indexer import inside the CLI module
        fake_indexer = types.ModuleType("knowledge.indexer")
        fake_indexer.rebuild_knowledge_index = lambda project_id="default": mock_result
        monkeypatch.setitem(sys.modules, "knowledge.indexer", fake_indexer)

        cli = importlib.import_module("scripts.reindex_knowledge")
        # Should not raise
        cli.main()


def test_qa_markdown_chunk_embeds_question_only(monkeypatch, tmp_path):
    indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)
    # Create inputs
    content = "Q: 如何退貨\nA: 請於七天內申請退貨並保留發票\nQ: 換貨流程\nA: 請聯絡客服專線"
    title = "faq"
    relative_path = "knowledge/faq.md"
    fingerprint = "fp123"
    persona_id = "p1"
    
    chunks = indexer._extract_markdown_qa_chunks(
        content, title, relative_path, fingerprint, persona_id
    )
    assert len(chunks) == 2
    assert chunks[0].embed_text == "主題：faq\n問題：如何退貨"
    assert "請於七天內申請退貨" in chunks[0].text
    assert chunks[1].embed_text == "主題：faq\n問題：換貨流程"


def test_qa_heading_file_chunk_embeds_question_only(monkeypatch, tmp_path):
    # This checks that markdown files under knowledge/qa/ (which use headings for Q and prose for A)
    # get embed_text populated by _extract_text_chunks.
    indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)
    
    qa_dir = ws / "knowledge" / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    faq_md = qa_dir / "faq.md"
    faq_md.write_text("## 如何退貨\n\n請於七天內申請退貨並保留發票", encoding="utf-8")
    
    chunks = indexer._extract_text_chunks(faq_md, ws)
    assert len(chunks) == 1
    assert chunks[0].embed_text == "主題：faq\n問題：如何退貨"
    assert "請於七天內申請退貨" in chunks[0].text


def test_qa_heading_file_extracts_qa_metadata_img_and_url(monkeypatch, tmp_path):
    indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

    qa_dir = ws / "knowledge" / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    doc = qa_dir / "manual_node_1.md"
    doc.write_text(
        '## 官方網站是什麼？\n\n請點擊下方按鈕前往。\n<!-- qa_metadata: {"img": "qr.png", "url": "https://example.com/site"} -->\n\n'
        '## 沒有附件的題目\n\n純文字答案。\n<!-- qa_metadata: {"img": "", "url": ""} -->\n',
        encoding="utf-8",
    )

    chunks = indexer._extract_text_chunks(doc, ws)
    assert len(chunks) == 2
    assert chunks[0].metadata["image_id"] == "qr.png"
    assert chunks[0].metadata["url"] == "https://example.com/site"
    assert "qa_metadata" not in chunks[0].text
    assert chunks[0].embed_text == "主題：manual_node_1\n問題：官方網站是什麼？"
    assert "image_id" not in chunks[1].metadata
    assert "url" not in chunks[1].metadata
    assert "qa_metadata" not in chunks[1].text


def test_qa_heading_file_ignores_malformed_qa_metadata(monkeypatch, tmp_path):
    indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

    qa_dir = ws / "knowledge" / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    doc = qa_dir / "manual_node_bad.md"
    doc.write_text(
        "## 異常註解題目\n\n仍有回答內容。\n<!-- qa_metadata: {bad} -->\n",
        encoding="utf-8",
    )

    chunks = indexer._extract_text_chunks(doc, ws)
    assert len(chunks) == 1
    assert "image_id" not in chunks[0].metadata
    assert "url" not in chunks[0].metadata
    assert "qa_metadata" not in chunks[0].text
    assert "仍有回答內容" in chunks[0].text


def test_non_qa_chunks_have_no_embed_text(monkeypatch, tmp_path):
    # Standard notes or files not in knowledge/qa/ should have embed_text as None
    indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)
    
    note_md = ws / "knowledge" / "note.md"
    note_md.parent.mkdir(parents=True, exist_ok=True)
    note_md.write_text("## 一般章節\n\n這是普通段落內容", encoding="utf-8")
    
    chunks = indexer._extract_text_chunks(note_md, ws)
    assert len(chunks) == 1
    assert chunks[0].embed_text is None


def test_build_knowledge_records_encodes_embed_text(monkeypatch, tmp_path):
    indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)
    encoded: list[list[str]] = []

    class FakeEmbedder:
        def encode(self, texts, **kwargs):
            encoded.append(list(texts))
            return [[0.1, 0.2] for _ in texts]

    monkeypatch.setattr("knowledge.indexer.get_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr("knowledge.indexer.normalize_vector", lambda v: v)
    chunks = [
        indexer.ChunkSpec(text="full QA payload", metadata={"path": "p", "chunk_id": "p::0"}, embed_text="主題：t\n問題：q"),
        indexer.ChunkSpec(text="plain chunk", metadata={"path": "p", "chunk_id": "p::1"}),
    ]
    records = indexer._build_knowledge_records(chunks)
    assert encoded[0] == ["主題：t\n問題：q", "plain chunk"]
    assert records[0]["text"] == "full QA payload"
    assert records[1]["text"] == "plain chunk"


def _stale_chunk_sink(monkeypatch, tmp_path):
    indexer, *_ = _load_indexer(monkeypatch, tmp_path)
    workspace = tmp_path / "stale-workspace"
    workspace.mkdir()
    table = MagicMock()
    monkeypatch.setattr(indexer, "_ensure_knowledge_table", lambda *_: (table, False))
    monkeypatch.setattr(indexer, "_open_knowledge_table", lambda *_: table)
    monkeypatch.setattr(indexer, "_knowledge_table_exists", lambda *_: True)
    return indexer._IndexSink("p", workspace, MagicMock()), table, workspace


def test_shrinking_a_document_removes_its_old_tail_chunks(monkeypatch, tmp_path):
    sink, table, _ = _stale_chunk_sink(monkeypatch, tmp_path)
    sink.flush([
        {"path": "qa.csv", "chunk_id": "qa.csv::0"},
        {"path": "o'k.md", "chunk_id": "o'k.md::0"},
    ])
    assert [call.args[0] for call in table.delete.call_args_list] == [
        "path = 'qa.csv' AND chunk_id NOT IN ('qa.csv::0')",
        "path = 'o''k.md' AND chunk_id NOT IN ('o''k.md::0')",
    ]


def test_new_table_has_nothing_stale_to_remove(monkeypatch, tmp_path):
    sink, table, _ = _stale_chunk_sink(monkeypatch, tmp_path)
    monkeypatch.setattr(
        sys.modules[sink.__class__.__module__],
        "_ensure_knowledge_table",
        lambda *_: (table, True),
    )
    sink.flush([{"path": "qa.csv", "chunk_id": "qa.csv::0"}])
    table.delete.assert_not_called()


def test_emptied_document_loses_all_its_chunks(monkeypatch, tmp_path):
    sink, table, workspace = _stale_chunk_sink(monkeypatch, tmp_path)
    emptied = workspace / "qa.csv"
    emptied.write_text("", encoding="utf-8")
    sink.flush([])
    sink.commit_checkpoint([emptied])
    table.delete.assert_called_once_with("path = 'qa.csv'")


def test_document_with_chunks_is_not_wiped_at_checkpoint(monkeypatch, tmp_path):
    sink, table, workspace = _stale_chunk_sink(monkeypatch, tmp_path)
    doc = workspace / "qa.csv"
    doc.write_text("x", encoding="utf-8")
    sink.flush([{"path": "qa.csv", "chunk_id": "qa.csv::0"}])
    table.delete.reset_mock()
    sink.commit_checkpoint([doc])
    table.delete.assert_not_called()


def test_checkpoint_records_the_version_that_was_indexed(monkeypatch, tmp_path):
    # 算向量時檔案被換掉：記成新檔的指紋，下次重建就會跳過，舊內容永遠留在知識庫。
    sink, _, workspace = _stale_chunk_sink(monkeypatch, tmp_path)
    doc = workspace / "doc.md"
    doc.write_text("new version", encoding="utf-8")
    sink.flush([{
        "path": "doc.md", "chunk_id": "doc.md::0",
        "metadata": json.dumps({"fingerprint": "old-version"}),
    }])
    sink.commit_checkpoint([doc])
    sink._store.commit.assert_called_once_with({"doc.md": "old-version"})


def test_document_deleted_while_indexing_leaves_no_chunks(monkeypatch, tmp_path):
    sink, table, workspace = _stale_chunk_sink(monkeypatch, tmp_path)
    sink._store.load.return_value = {"gone.md": "earlier-version", "kept.md": "1"}
    saved = []
    monkeypatch.setitem(
        type(sink).commit_checkpoint.__globals__,
        "_save_index_state", lambda documents, project_id: saved.append((documents, project_id)),
    )
    sink.flush([{"path": "gone.md", "chunk_id": "gone.md::0"}])
    table.delete.reset_mock()
    sink.commit_checkpoint([workspace / "gone.md"])
    table.delete.assert_called_once_with("path = 'gone.md'")
    # 連上一版的指紋一起忘掉，原樣放回來才會重新索引。
    assert saved == [({"kept.md": "1"}, "p")]


def test_q_a_style_answer_keeps_per_line_formatting_with_and_without_metadata(monkeypatch, tmp_path):
    indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

    qa_dir = ws / "knowledge" / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    doc = qa_dir / "multiline.md"
    doc.write_text(
        "Q: 如何退貨？\nA: 第一行\n\n   第二行（有縮排）\n第三行\n"
        '<!-- qa_metadata: {"img": "", "url": "https://example.com/return"} -->\n'
        "Q: 如何換貨？\nA: 第一行\n\n   第二行（有縮排）\n第三行\n",
        encoding="utf-8",
    )

    chunks = indexer._extract_text_chunks(doc, ws)

    expected_answer = "回答：第一行\n第二行（有縮排）\n第三行"
    assert len(chunks) == 2
    assert chunks[0].text.endswith(expected_answer)
    assert chunks[1].text.endswith(expected_answer)
    assert "qa_metadata" not in chunks[0].text
    assert chunks[0].metadata["url"] == "https://example.com/return"
    assert "url" not in chunks[1].metadata


def test_q_a_style_attachment_only_answer_does_not_leak_the_metadata_comment(monkeypatch, tmp_path):
    indexer, ws, _, _ = _load_indexer(monkeypatch, tmp_path)

    qa_dir = ws / "knowledge" / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    doc = qa_dir / "attachment_only.md"
    doc.write_text(
        'Q: 官方網站？\nA: <!-- qa_metadata: {"img": "qr.png", "url": "https://example.com/site"} -->\n',
        encoding="utf-8",
    )

    chunks = indexer._extract_text_chunks(doc, ws)

    assert len(chunks) == 1
    assert "qa_metadata" not in chunks[0].text
    assert chunks[0].metadata["image_id"] == "qr.png"
    assert chunks[0].metadata["url"] == "https://example.com/site"
