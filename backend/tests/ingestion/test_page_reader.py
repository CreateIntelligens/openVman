"""Pictures and scanned pages: who reads them, and what counts as read."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from PIL import Image

from app.gateway import page_reader
from app.gateway.ingestion import ScannedPageError, ingest_document

_CFG = SimpleNamespace(
    document_reader_model="gemini-test", document_reader_timeout_seconds=5,
    document_reader_concurrency=2, document_reader_max_pages=5, document_reader_total_seconds=60,
    pdf_inspector_enabled=False, pdf_repair_enabled=True, docling_fallback_to_anydoc=True,
)


def _answer(text: str, reason: str = "STOP", status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={
        "candidates": [{"finishReason": reason, "content": {"parts": [{"text": text}]}}],
        "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 7},
    })


@pytest.fixture
def gemini(monkeypatch):
    """A configured key and a scripted Gemini."""
    state = SimpleNamespace(answers=[], requests=[], usage=[])

    def post(**request):
        state.requests.append(request)
        reply = state.answers.pop(0) if len(state.answers) > 1 else state.answers[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(page_reader.httpx, "post", post)
    monkeypatch.setattr(page_reader.time, "sleep", lambda _: None)
    monkeypatch.setattr(page_reader, "_gemini_key", lambda project: "secret-key")
    monkeypatch.setattr(
        page_reader, "record_usage_event", lambda **event: state.usage.append(event),
    )
    return state


@pytest.fixture
def picture(tmp_path):
    path = tmp_path / "label.png"
    Image.new("RGBA", (60, 40), (0, 0, 0, 0)).save(path)
    return str(path)


def _read(path: str) -> str:
    return page_reader.read_image(path, trace_id="t", cfg=_CFG, project_id="p1")


class TestPicture:
    def test_gemini_reads_it_and_the_usage_is_recorded(self, gemini, picture):
        gemini.answers = [_answer("```markdown\nAB-123\n```")]
        assert _read(picture) == "AB-123"
        event = gemini.usage[0]
        assert (event["input_tokens"], event["output_tokens"]) == (11, 7)
        assert event["scope"] == {"project_id": "p1"}

    def test_transparent_background_becomes_white(self, gemini, picture):
        import base64
        import io

        gemini.answers = [_answer("x")]
        _read(picture)
        data = gemini.requests[0]["json"]["contents"][0]["parts"][0]["inlineData"]["data"]
        assert Image.open(io.BytesIO(base64.b64decode(data))).getpixel((5, 5)) == (255, 255, 255)

    @pytest.mark.parametrize("reply", [
        _answer(""), _answer("half a pa", "MAX_TOKENS"), _answer("", "RECITATION"),
        httpx.Response(400, json={}), httpx.ConnectError("secret-key leaked"),
    ])
    def test_no_full_answer_is_an_error_not_a_blank(self, gemini, picture, reply):
        gemini.answers = [reply]
        with pytest.raises(page_reader.PageReadError) as caught:
            _read(picture)
        assert "secret-key" not in str(caught.value)

    def test_a_busy_gemini_is_asked_again(self, gemini, picture):
        gemini.answers = [_answer("", status=503), _answer("", status=429), _answer("third")]
        assert _read(picture) == "third"


@pytest.mark.parametrize(("written", "kept"), [
    (r"$1.05\text{ m}^3\text{/min}$", "1.05 m³/min"),
    (r"$5\text{M}\Omega$ 時", "5MΩ 時"),
    (r"$45^\circ$、$90^{\circ}$", "45°、90°"),
    ("單價 $120 到 $150", "單價 $120 到 $150"),
    (r"$\frac{1}{2}$", r"$\frac{1}{2}$"),
])
def test_units_written_as_latex_become_plain_text(gemini, picture, written, kept):
    gemini.answers = [_answer(written)]
    assert _read(picture) == kept


def _pdf(tmp_path, pages: int, blank: int = 0) -> str:
    path = tmp_path / "scan.pdf"
    sheets = [Image.new("RGB", (120, 160), "white") for _ in range(pages)]
    for sheet in sheets[:pages - blank]:
        sheet.paste("black", (20, 20, 60, 40))
    sheets[0].save(path, save_all=True, append_images=sheets[1:])
    return str(path)


def _pages(*needs_ocr: bool):
    return lambda path: SimpleNamespace(pages=[
        SimpleNamespace(page=index, needs_ocr=needs, markdown="" if needs else f"text {index}")
        for index, needs in enumerate(needs_ocr)
    ])


class TestScannedPdf:
    def _read(self, path, pages):
        return page_reader.read_scanned_pdf(path, trace_id="t", cfg=_CFG, pages=pages)

    def test_only_pages_without_text_are_sent_and_the_order_is_kept(self, gemini, tmp_path):
        gemini.answers = [_answer("scanned" * 40)]
        text = self._read(_pdf(tmp_path, 4), _pages(False, True, False, True))
        assert text == f"text 0\n\n{'scanned' * 40}\n\ntext 2\n\n{'scanned' * 40}"
        assert len(gemini.requests) == 2

    def test_a_pdf_with_text_everywhere_is_left_to_docling(self, gemini, tmp_path):
        assert self._read(_pdf(tmp_path, 1), _pages(False)) is None
        assert gemini.requests == []

    def test_a_blank_page_is_skipped_without_asking(self, gemini, tmp_path, monkeypatch):
        monkeypatch.setattr(page_reader, "_gemini_key", lambda _: pytest.fail("no key needed"))
        assert self._read(_pdf(tmp_path, 2, blank=1), _pages(False, True)) == "text 0"
        assert gemini.requests == []

    def test_a_page_with_only_a_photo_is_not_a_failure(self, gemini, tmp_path):
        gemini.answers = [_answer(page_reader._NO_TEXT)]
        assert self._read(_pdf(tmp_path, 2), _pages(False, True)) == "text 0"
        assert len(gemini.requests) == 1

    def test_a_page_that_stays_silent_fails_the_file(self, gemini, tmp_path):
        """空白回覆曾被當成「這頁沒字」，混合型 PDF 會少一頁還顯示成功。"""
        gemini.answers = [_answer("")]
        with pytest.raises(page_reader.PageReadError, match="第 2 頁"):
            self._read(_pdf(tmp_path, 2), _pages(False, True))

    def test_no_new_pages_are_paid_for_after_the_deadline(self, gemini, tmp_path, monkeypatch):
        gemini.answers = [_answer("x" * 300)]
        # 每次呼叫花 31 秒：第一批兩頁讀完就超過 60 秒。
        monkeypatch.setattr(page_reader, "time", SimpleNamespace(
            monotonic=lambda: 31 * len(gemini.requests), sleep=lambda _: None,
        ))
        with pytest.raises(page_reader.PageReadError, match="2／4 頁"):
            self._read(_pdf(tmp_path, 4), _pages(*[True] * 4))
        assert len(gemini.requests) == 2

    def test_a_page_that_cannot_be_drawn_fails_the_file(self, gemini, tmp_path, monkeypatch):
        import pypdfium2 as pdfium

        def broken(self, **_):
            raise pdfium.PdfiumError("bad page")

        monkeypatch.setattr(pdfium.PdfPage, "render", broken)
        with pytest.raises(page_reader.PageReadError, match="bad page"):
            self._read(_pdf(tmp_path, 2), _pages(False, True))

    def test_a_reply_that_is_not_json_fails_the_file(self, gemini, tmp_path):
        gemini.answers = [httpx.Response(200, text="<html>")]
        with pytest.raises(page_reader.PageReadError):
            self._read(_pdf(tmp_path, 2), _pages(False, True))

    def test_faint_text_is_still_sent(self, gemini, tmp_path):
        gemini.answers = [_answer("淡色字 " * 60)]
        sheet = Image.new("RGB", (120, 160), "white")
        sheet.paste((244, 244, 244), (20, 20, 60, 40))
        sheet.save(tmp_path / "faint.pdf")
        assert "淡色字" in self._read(str(tmp_path / "faint.pdf"), _pages(True))

    def test_a_request_near_the_deadline_gets_only_the_time_left(self, gemini, tmp_path):
        gemini.answers = [_answer("x" * 300)]
        cfg = SimpleNamespace(**{**vars(_CFG), "document_reader_total_seconds": 3})
        page_reader.read_scanned_pdf(_pdf(tmp_path, 1), trace_id="t", cfg=cfg, pages=_pages(True))
        assert 0 < gemini.requests[0]["timeout"] <= 3

    def test_a_short_answer_is_asked_for_again_and_the_fullest_kept(self, gemini, tmp_path):
        """型錄最密的一頁有時只回一個數字，看起來卻像正常結束。"""
        full = "規格 " * 100
        gemini.answers = [_answer("270"), _answer(full), _answer("never asked")]
        assert self._read(_pdf(tmp_path, 1), _pages(True)) == full.strip()
        assert len(gemini.requests) == 2

    def test_one_unreadable_page_fails_the_file(self, gemini, tmp_path):
        gemini.answers = [httpx.Response(400, json={})]
        with pytest.raises(page_reader.PageReadError, match="第 2 頁"):
            self._read(_pdf(tmp_path, 2), _pages(False, True))

    def test_too_many_scanned_pages_are_refused_before_paying(self, gemini, tmp_path):
        with pytest.raises(page_reader.PageReadError, match="6 頁"):
            self._read(_pdf(tmp_path, 1), _pages(*[True] * 6))
        assert gemini.requests == []


def test_a_scanned_upload_never_reaches_docling_or_repair(gemini, tmp_path):
    """RapidOCR 不在映像檔裡：掃描頁落到 Docling 會得到空白文件。"""
    inspector = SimpleNamespace(extract_pages_markdown=_pages(True))
    with (
        patch.dict("sys.modules", pdf_inspector=inspector),
        patch("app.gateway.ingestion._convert") as convert,
        patch("app.gateway.ingestion._run_cmd") as repair,
    ):
        gemini.answers = [_answer("# 規格\n380V")]
        assert ingest_document(_pdf(tmp_path, 1), "t", _CFG, "p1").content == "# 規格\n380V"
        gemini.answers = [httpx.Response(400, json={})]
        with pytest.raises(ScannedPageError):
            ingest_document(_pdf(tmp_path, 1), "t", _CFG, "p1")
    convert.assert_not_called()
    repair.assert_not_called()


def test_a_page_failure_after_repair_is_not_repaired_again(gemini, tmp_path):
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4 broken")

    def repair(command, timeout):
        Path(command[-1]).write_bytes(Path(_pdf(tmp_path, 1)).read_bytes())
        return True

    calls = []

    def pages(path):
        calls.append(path)
        if path == str(broken):
            raise RuntimeError("xref")
        return _pages(True)(path)

    gemini.answers = [httpx.Response(400, json={})]
    with (
        patch.dict("sys.modules", pdf_inspector=SimpleNamespace(extract_pages_markdown=pages)),
        patch("app.gateway.ingestion._convert", side_effect=RuntimeError("xref")),
        patch("app.gateway.ingestion._run_cmd", side_effect=repair),
        patch("app.gateway.ingestion._lightweight_pdf_sanity_check", return_value=True),
        pytest.raises(ScannedPageError),
    ):
        ingest_document(str(broken), "t", _CFG, "p1")
    assert len(calls) == 2


def test_docling_runs_without_its_own_ocr(monkeypatch):
    pytest.importorskip("docling")
    from docling.datamodel.base_models import InputFormat

    from app.gateway import ingestion

    monkeypatch.setattr(ingestion, "_docling_converter", None)
    converter = ingestion._get_docling_converter()
    options = converter.format_to_options[InputFormat.PDF].pipeline_options
    assert options.do_ocr is False
