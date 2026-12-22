"""Real Word files go through the isolated converter; disguised ones are refused."""

from __future__ import annotations

import asyncio
import io
import time
import zipfile
from pathlib import Path

import pytest

from app.trial import documents
from app.trial.documents import check_file, clean_filename, convert
from app.trial.errors import TrialError

_FIXTURES = Path(__file__).with_name("fixtures")
_OLE = bytes.fromhex("d0cf11e0a1b11ae1")


def _convert(content: bytes, suffix: str, max_chars: int = 100_000, max_sentences: int = 100) -> str:
    return asyncio.run(convert(
        content, suffix, max_chars=max_chars, max_sentences=max_sentences,
    ))


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _refusal(filename: str, content: bytes) -> str:
    with pytest.raises(TrialError) as caught:
        check_file(filename, content)
    return caught.value.code


@pytest.mark.parametrize("name", ["sample.doc", "sample.docx"])
def test_word_files_keep_chinese_text_and_tables(name):
    content = (_FIXTURES / name).read_bytes()
    suffix = check_file(name, content)
    markdown = _convert(content, suffix)
    assert "| 銀河 X7 | 新臺幣 4,680 元 | 三年 |" in markdown
    assert "藍鯨 5521" in markdown
    assert "龘、犇、堃、喆" in markdown


def test_markdown_is_kept_but_comments_are_dropped():
    text = "\ufeff# 標題\n<!-- qa_metadata: {\"url\": \"https://evil.example\"} -->內容<!-- 沒有結尾"
    assert _convert(text.encode(), ".md") == "# 標題\n內容 沒有結尾"


@pytest.mark.parametrize("text", [
    '<!<!---->-- qa_metadata: {"url": "javascript:alert(1)"} -->內容',
    '<!<!<!---->---->-- qa_metadata: {"url": "x"} -->內容',
    '<<!--x-->!-- qa_metadata: {"url": "x"} -->內容',
])
def test_nested_comments_cannot_rebuild_a_metadata_comment(text):
    assert "<!--" not in _convert(text.encode(), ".md")


@pytest.mark.parametrize(("name", "content", "code"), [
    ("a.pdf", b"%PDF-1.7", "UNSUPPORTED_FILE"),
    ("a.docm", b"PK\x03\x04", "UNSUPPORTED_FILE"),
    ("noext", b"text", "UNSUPPORTED_FILE"),
    ("a.md", b"  \n ", "NO_TEXT"),
    ("a.doc", b"<html>not word</html>", "UNSUPPORTED_FILE"),
    ("a.doc", b"PK\x03\x04", "UNSUPPORTED_FILE"),
    ("sheet.doc", _OLE + "Workbook".encode("utf-16-le"), "UNSUPPORTED_FILE"),
    ("a.docx", b"MZ\x90\x00", "UNSUPPORTED_FILE"),
    ("a.docx", b"PK\x03\x04broken", "UNSUPPORTED_FILE"),
    ("a.docx", _zip({"xl/workbook.xml": b"<x/>"}), "UNSUPPORTED_FILE"),
    ("locked.docx", _OLE + "EncryptedPackage".encode("utf-16-le"), "NO_TEXT"),
    ("bomb.docx", _zip({
        "[Content_Types].xml": b"", "word/document.xml": b"0" * (51 * 1024 * 1024),
    }), "FILE_TOO_LARGE"),
])
def test_name_and_content_must_both_match(name, content, code):
    assert _refusal(name, content) == code


@pytest.mark.parametrize(("content", "suffix", "code"), [
    ("中文".encode("big5"), ".md", "UNSUPPORTED_FILE"),
    (b"a\x00b", ".md", "UNSUPPORTED_FILE"),
    (b"![](cover.png)\n---\n", ".md", "NO_TEXT"),
    ("字".encode() * 101, ".md", "FILE_TOO_LARGE"),
    ("a。".encode() * 40 + "b\u2028c\u2028".encode() * 8, ".md", "FILE_TOO_LARGE"),
    (_OLE + b"\x00" * 2048, ".doc", "UNSUPPORTED_FILE"),
])
def test_converter_reports_why_a_file_is_unusable(content, suffix, code):
    with pytest.raises(TrialError) as caught:
        _convert(content, suffix, max_chars=100, max_sentences=50)
    assert caught.value.code == code


@pytest.mark.parametrize("hostile", [b"<!--" * 500_000, b"![" * 1_000_000, b"![a](" * 400_000])
def test_hostile_markdown_does_not_take_quadratic_time(hostile):
    started = time.monotonic()
    try:
        _convert(hostile, ".md", max_chars=3_000_000)
    except TrialError:
        pass
    assert time.monotonic() - started < 10


def test_a_hanging_converter_is_killed(monkeypatch, tmp_path):
    worker = tmp_path / "hang.py"
    worker.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(documents, "_WORKER", worker)
    monkeypatch.setattr(documents, "_TIMEOUT_SECONDS", 0.5)
    started = time.monotonic()
    with pytest.raises(TrialError):
        _convert(b"text", ".md")
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(("exit_code", "code"), [
    (127, "PROCESSING_FAILED"), (1, "UNSUPPORTED_FILE"),
])
def test_a_broken_converter_is_not_blamed_on_the_file(
    monkeypatch, tmp_path, caplog, exit_code, code,
):
    worker = tmp_path / "broken.py"
    worker.write_text(f"import os\nos._exit({exit_code})\n")
    monkeypatch.setattr(documents, "_WORKER", worker)
    with caplog.at_level("WARNING", logger="backend.trial"), pytest.raises(TrialError) as caught:
        _convert(b"text", ".md")
    assert caught.value.code == code
    assert f"exit={exit_code}" in caplog.text


def test_a_missing_word_converter_is_not_blamed_on_the_file(monkeypatch, tmp_path):
    source = documents._WORKER.read_text(encoding="utf-8")
    worker = tmp_path / "worker.py"
    worker.write_text(source.replace("import anydoc", "import anydoc_is_not_installed"))
    monkeypatch.setattr(documents, "_WORKER", worker)
    with pytest.raises(TrialError) as caught:
        _convert((_FIXTURES / "sample.docx").read_bytes(), ".docx")
    assert caught.value.code == "PROCESSING_FAILED"


def test_the_converter_can_find_a_shared_libpython(monkeypatch):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/python/lib")
    assert documents._worker_env()["LD_LIBRARY_PATH"] == "/opt/python/lib"


def test_the_converter_gets_no_service_secrets(monkeypatch, tmp_path):
    worker = tmp_path / "env.py"
    worker.write_text(
        "import os, sys\nopen(sys.argv[2], 'w').write(','.join(sorted(os.environ)))\n",
    )
    monkeypatch.setattr(documents, "_WORKER", worker)
    monkeypatch.setenv("GATEWAY_INTERNAL_TOKEN", "secret")
    names = set(_convert(b"text", ".md").split(","))
    assert "GATEWAY_INTERNAL_TOKEN" not in names
    assert "SESSION_JWT_SECRET" not in names


def test_filenames_are_display_text_only():
    assert clean_filename("../../etc/介紹\n.docx") == "介紹.docx"
    assert clean_filename("C:\\Users\\me\\a.md") == "a.md"
    long_name = clean_filename("長" * 300 + ".docx")
    assert len(long_name) == 120 and long_name.endswith(".docx")
