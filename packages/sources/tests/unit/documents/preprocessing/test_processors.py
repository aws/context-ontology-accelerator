# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the preprocessing task's processors module."""

import io
import json
import logging
import os
import pathlib
import sys
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from types import ModuleType
from unittest.mock import MagicMock, patch

import pypdfium2 as pdfium
import pytest
from coa_common.constants import VISION_RENDER_DPI

for _mod_name in (
    "unstructured",
    "unstructured.partition",
):
    if _mod_name not in sys.modules:
        sys.modules[_mod_name] = ModuleType(_mod_name)

# These need a callable attribute so @patch can target it
for _mod_name, _attr in [
    ("unstructured.partition.docx", "partition_docx"),
    ("unstructured.partition.pdf", "partition_pdf"),
]:
    if _mod_name not in sys.modules:
        mod = ModuleType(_mod_name)
        setattr(mod, _attr, None)
        sys.modules[_mod_name] = mod

from coa_sources.documents.preprocessing import processors
from coa_sources.documents.preprocessing.processors import (
    _PROCESSORS,
    _SCANNED_PDF_THRESHOLD,
    _VISION_MAX_IMAGE_BYTES,
    _blocks_to_markdown,
    _encode_page,
    _PageImageTooLargeError,
    elements_to_markdown,
    get_page_count,
    process_docx,
    process_md,
    process_pdf,
    process_pdf_textract,
    process_pdf_textract_tables,
    process_pdf_vision,
    process_txt,
)


class _TrackingFuture(Future):
    # A real Future, already resolved, so concurrent.futures.wait() accepts it.
    def __init__(self, result, executor):
        super().__init__()
        self._executor = executor
        self.set_result(result)

    def result(self, timeout=None):
        self._executor.outstanding -= 1
        return super().result(timeout)


class _TrackingExecutor:
    """Synchronous executor that records how many futures await collection."""

    instances: list["_TrackingExecutor"] = []

    def __init__(self, max_workers: int):
        self.max_workers = max_workers
        self.outstanding = 0
        self.max_outstanding = 0
        self.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def submit(self, fn, *args):
        self.outstanding += 1
        self.max_outstanding = max(self.max_outstanding, self.outstanding)
        return _TrackingFuture(fn(*args), self)


@pytest.mark.unit
class TestProcessTxt:
    def test_decodes_utf8(self):
        text, ext = process_txt(b"hello world", "file.txt")
        assert text == "hello world"
        assert ext == ".txt"

    def test_preserves_newlines(self):
        text, _ = process_txt(b"line1\nline2\nline3", "file.txt")
        assert text == "line1\nline2\nline3"

    def test_replaces_invalid_bytes(self):
        text, ext = process_txt(b"hello \xff world", "file.txt")
        assert "hello" in text
        assert "world" in text
        assert ext == ".txt"

    def test_empty_file(self):
        text, ext = process_txt(b"", "empty.txt")
        assert text == ""
        assert ext == ".txt"


@pytest.mark.unit
class TestProcessMd:
    def test_decodes_utf8(self):
        text, ext = process_md(b"# Heading\n\nParagraph", "doc.md")
        assert text == "# Heading\n\nParagraph"
        assert ext == ".md"

    def test_replaces_invalid_bytes(self):
        text, _ = process_md(b"# Title\xff", "doc.md")
        assert "Title" in text

    def test_empty_file(self):
        text, ext = process_md(b"", "empty.md")
        assert text == ""
        assert ext == ".md"


@pytest.mark.unit
class TestProcessDocx:
    @patch("unstructured.partition.docx.partition_docx")
    def test_calls_partition_and_returns_markdown(self, mock_partition):
        el = MagicMock()
        el.category = "NarrativeText"
        el.__str__ = MagicMock(return_value="Some paragraph text")
        mock_partition.return_value = [el]

        text, ext = process_docx(b"fake-docx-bytes", "doc.docx")
        assert ext == ".md"
        assert "Some paragraph text" in text
        mock_partition.assert_called_once()

    @patch("unstructured.partition.docx.partition_docx")
    def test_empty_docx(self, mock_partition):
        mock_partition.return_value = []
        text, ext = process_docx(b"fake", "empty.docx")
        assert text == ""
        assert ext == ".md"


def _make_pdf(pages_text: list[str]) -> bytes:
    """Build a minimal valid PDF (US-Letter, Helvetica 12pt, one text line per page).

    Real bytes, parsed by the real PDF library — no mocks. pdfium extracts a
    single-line ``Tj`` string verbatim, so char-count-sensitive tests (the
    scanned-PDF threshold) are exact.
    """
    objects: list[bytes] = []
    n_pages = len(pages_text)
    page_obj_nums = [4 + 2 * i for i in range(n_pages)]
    kids = " ".join(f"{n} 0 R" for n in page_obj_nums)
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")  # obj 1
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())  # obj 2
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")  # obj 3
    for i, text in enumerate(pages_text):
        content_num = page_obj_nums[i] + 1
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_num} 0 R >>"
            ).encode()
        )
        esc = text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({esc}) Tj ET".encode()
        objects.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for num, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{num} 0 obj\n".encode() + body + b"\nendobj\n")
    xref_pos = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n".encode())
    out.write(b"0000000000 65535 f \n")
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
    return out.getvalue()


@contextmanager
def _page_fails(page_index: int, where: str, error: BaseException | None = None):
    """Make one page raise ``error`` (by default a non-PDFium ``RuntimeError``)
    when it is loaded, sized or rendered.

    Yields a list that receives, when the page after it is loaded, whether the
    broken page had already been closed (``raw`` is ``None`` once pypdfium2 closes
    a page). Nothing is recorded when the broken page is the last one.
    """
    real_getitem = pdfium.PdfDocument.__getitem__
    if error is None:
        error = RuntimeError(f"page {page_index + 1} is broken")
    broken_page: list = []
    closed_before_next: list[bool] = []

    def _getitem(self, index):
        if index == page_index and where == "load":
            raise error
        if index == page_index + 1 and broken_page:
            closed_before_next.append(broken_page[0].raw is None)
        page = real_getitem(self, index)
        if index == page_index:
            broken_page.append(page)
            setattr(page, {"size": "get_size", "render": "render"}[where], MagicMock(side_effect=error))
        return page

    with patch.object(pdfium.PdfDocument, "__getitem__", _getitem):
        yield closed_before_next


@contextmanager
def _signal_after_collect():
    """Wrap ``processors.wait``; the yielded Event is set once a ``wait()`` call has returned."""
    collected = threading.Event()
    real_wait = processors.wait

    def _wait(*args, **kwargs):
        result = real_wait(*args, **kwargs)
        collected.set()
        return result

    with patch.object(processors, "wait", _wait):
        yield collected


def _encode_as_page_number(_image, _filename, page_no, **_kwargs):
    """Stand-in for ``_encode_page`` whose bytes name the page, so a mock can tell pages apart."""
    return f"page-{page_no}".encode(), "png"


def _page_number_in(image_bytes: bytes) -> int:
    return int(image_bytes.decode().removeprefix("page-"))


@pytest.mark.unit
class TestIsScannedPdf:
    def test_text_heavy_pdf_not_scanned(self):
        from coa_sources.documents.preprocessing.processors import is_scanned_pdf

        assert is_scanned_pdf(_make_pdf(["a" * 500, "b" * 600])) is False

    def test_image_only_pdf_is_scanned(self):
        from coa_sources.documents.preprocessing.processors import is_scanned_pdf

        assert is_scanned_pdf(_make_pdf(["", ""])) is True

    def test_below_threshold_is_scanned(self):
        from coa_sources.documents.preprocessing.processors import is_scanned_pdf

        assert is_scanned_pdf(_make_pdf(["x" * (_SCANNED_PDF_THRESHOLD - 1)])) is True

    def test_at_threshold_not_scanned(self):
        from coa_sources.documents.preprocessing.processors import is_scanned_pdf

        assert is_scanned_pdf(_make_pdf(["x" * _SCANNED_PDF_THRESHOLD])) is False

    def test_corrupt_pdf_treated_as_scanned(self):
        """Unopenable bytes must not raise — report scanned and log the reason."""
        from coa_sources.documents.preprocessing.processors import is_scanned_pdf

        assert is_scanned_pdf(b"%PDF-1.4\nnot actually a pdf") is True

    def test_truncated_pdf_treated_as_scanned(self):
        """The repo's truncated.pdf edge-case fixture must not raise."""
        from coa_sources.documents.preprocessing.processors import is_scanned_pdf

        fixture = (
            pathlib.Path(__file__).parents[6] / "tests/cdk/scripts/preprocessing-fixtures/edge-cases/truncated.pdf"
        )
        if not fixture.is_file():  # fixture lives at repo root; skip if packaged alone
            pytest.skip(f"fixture not present: {fixture}")
        assert is_scanned_pdf(fixture.read_bytes()) is True

    def test_empty_bytes_treated_as_scanned(self):
        from coa_sources.documents.preprocessing.processors import is_scanned_pdf

        assert is_scanned_pdf(b"") is True

    def test_corrupt_pdf_logs_reason(self, caplog):
        from coa_sources.documents.preprocessing.processors import is_scanned_pdf

        with caplog.at_level(logging.WARNING):
            is_scanned_pdf(b"garbage")
        assert any("treating as scanned" in r.getMessage() for r in caplog.records)


@pytest.mark.unit
class TestProcessPdfTextract:
    def test_single_page_calls_textract_with_real_png(self):
        textract = MagicMock()
        textract.detect_document_text.return_value = {
            "Blocks": [
                {"BlockType": "LINE", "Text": "Hello from Textract"},
                {"BlockType": "WORD", "Text": "ignored"},
            ]
        }

        result, failed = process_pdf_textract(_make_pdf(["hello"]), "scan.pdf", textract)
        assert result == "Hello from Textract"
        assert failed == []
        textract.detect_document_text.assert_called_once()

        # The bytes handed to Textract are a real PNG at 300 DPI:
        # US-Letter 612x792 pt -> 2550x3300 px (pdfium may round up by 1px).
        png_bytes = textract.detect_document_text.call_args.kwargs["Document"]["Bytes"]
        assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
        from PIL import Image

        width, height = Image.open(io.BytesIO(png_bytes)).size
        assert abs(width - 2550) <= 1 and abs(height - 3300) <= 1

    def test_multi_page_joins_with_double_newline(self):
        pdf_bytes = _make_pdf(["alpha", "beta", "gamma"])

        # Pre-render each page with the same library/scale to build a
        # bytes -> page-index map (rendering is deterministic), so the Textract
        # stub can identify pages by content, not call order.
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(pdf_bytes)
        expected_pngs: dict[bytes, int] = {}
        try:
            for i in range(len(doc)):
                buf = io.BytesIO()
                doc[i].render(scale=300 / 72).to_pil().save(buf, format="PNG")
                expected_pngs[buf.getvalue()] = i
        finally:
            doc.close()
        assert len(expected_pngs) == 3, "pages must render to distinct PNGs"

        # Pages are OCR'd concurrently, so the stub keys off page bytes (not call
        # order) and sleeps in reverse page order to catch completion-order reassembly.
        def _detect(Document):  # noqa: N803 - matches the boto3 kwarg name
            idx = expected_pngs[Document["Bytes"]]
            time.sleep(0.05 * (3 - idx))
            return {"Blocks": [{"BlockType": "LINE", "Text": f"Page {idx + 1}"}]}

        textract = MagicMock()
        textract.detect_document_text.side_effect = _detect

        result, failed = process_pdf_textract(pdf_bytes, "multi.pdf", textract)
        assert result == "Page 1\n\nPage 2\n\nPage 3"
        assert failed == []
        assert textract.detect_document_text.call_count == 3

    def test_empty_textract_response(self):
        textract = MagicMock()
        textract.detect_document_text.return_value = {"Blocks": []}

        result, failed = process_pdf_textract(_make_pdf(["scan"]), "empty.pdf", textract)
        assert result == ""
        assert failed == [], "an empty OCR result is not a failed page"

    def test_one_failed_page_does_not_lose_the_others(self):
        """A single page must not cost the whole document.

        Without a per-page guard the exception escaped the thread pool and the caller
        discarded the file, throwing away every page that had already OCR'd. This is
        the default path for a scanned PDF, so it applied to anyone who did not opt
        into the vision reader.
        """
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        textract.detect_document_text.side_effect = [
            {"Blocks": [{"BlockType": "LINE", "Text": "Page 1"}]},
            RuntimeError("document too large"),
            {"Blocks": [{"BlockType": "LINE", "Text": "Page 3"}]},
        ]

        # One worker pins the side_effect list to page order; the production
        # fan-out is covered by test_multi_page_joins_with_double_newline.
        with patch.object(processors, "_TEXTRACT_CONCURRENCY", 1):
            result, failed = process_pdf_textract(_make_pdf(["a", "b", "c"]), "scan.pdf", textract)

        assert failed == [2], "the failed page must be named, not silently dropped"
        assert "Page 1" in result and "Page 3" in result
        assert "OCR failed" in result, "the hole is visible in the text, not an empty page"

    def test_pages_are_encoded_against_textracts_own_budget(self):
        """Every page goes through ``_encode_page`` with Textract's byte budget.

        The two services cap different things, so one constant cannot serve both:
        Bedrock measures the base64 payload (hence a lower raw budget); Textract
        measures the raw bytes. A page between the two budgets must still go as PNG
        here rather than being needlessly degraded to JPEG — which is why the
        budget handed over must be ``_TEXTRACT_MAX_IMAGE_BYTES``, not the vision
        default. The PNG→JPEG→downscale mechanics are covered by TestEncodePage.
        """
        from coa_sources.documents.preprocessing import processors
        from coa_sources.documents.preprocessing.processors import _TEXTRACT_MAX_IMAGE_BYTES

        assert _VISION_MAX_IMAGE_BYTES < _TEXTRACT_MAX_IMAGE_BYTES

        encode = MagicMock(return_value=(b"j" * 1000, "jpeg"))
        textract = MagicMock()
        textract.detect_document_text.return_value = {"Blocks": [{"BlockType": "LINE", "Text": "read"}]}

        with patch.object(processors, "_encode_page", encode):
            result, failed = process_pdf_textract(_make_pdf(["big"]), "big.pdf", textract)

        assert encode.call_args.kwargs["max_bytes"] == _TEXTRACT_MAX_IMAGE_BYTES
        sent = textract.detect_document_text.call_args.kwargs["Document"]["Bytes"]
        assert sent == b"j" * 1000, "what Textract receives is what _encode_page produced"
        assert failed == [], "re-encoding is not a failure"
        assert result == "read"

    def test_encoding_failure_is_a_failed_page_not_a_whole_document_failure(self):
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        with patch.object(processors, "_encode_page", side_effect=ValueError("too many bytes")):
            result, failed = process_pdf_textract(_make_pdf(["big"]), "big.pdf", textract)

        assert failed == [1]
        assert "render failed" in result
        textract.detect_document_text.assert_not_called()

    def test_corrupt_pdf_is_an_error_without_calling_textract(self):
        """An unopenable PDF raises a surfaceable error, not a PDFium one, and bills nothing."""
        textract = MagicMock()
        with pytest.raises(ValueError, match="could not be opened"):
            process_pdf_textract(b"%PDF-1.4 garbage", "bad.pdf", textract)
        textract.detect_document_text.assert_not_called()

    def test_page_count_limit_enforced_before_rendering(self):
        """Over-long PDFs are rejected with a clear message, before any render."""
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        with (
            patch.object(processors, "_MAX_PDF_PAGES", 2),
            pytest.raises(ValueError, match="exceeding the 2-page limit"),
        ):
            processors.process_pdf_textract(_make_pdf(["a", "b", "c"]), "long.pdf", textract)
        textract.detect_document_text.assert_not_called()

    def test_oversized_page_is_a_failed_page_not_a_lost_document(self):
        """A page too large to rasterize safely is skipped, never rendered — and
        costs only itself, not the pages that would have OCR'd cleanly."""
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        # US-Letter at 300 DPI is ~8.4 MP; a 1 MP cap rejects it without allocating.
        with patch.object(processors, "_MAX_RENDER_MEGAPIXELS", 1):
            result, failed = processors.process_pdf_textract(_make_pdf(["big"]), "big.pdf", textract)
        assert failed == [1]
        assert "render failed" in result, "the hole is visible in the text"
        textract.detect_document_text.assert_not_called()

    def test_within_page_limit_still_processes(self):
        """The cap must not reject documents at or under the limit."""
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        textract.detect_document_text.return_value = {"Blocks": [{"BlockType": "LINE", "Text": "ok"}]}
        with patch.object(processors, "_MAX_PDF_PAGES", 2):
            result, failed = processors.process_pdf_textract(_make_pdf(["a", "b"]), "two.pdf", textract)
        assert result == "ok\n\nok"
        assert failed == []

    def test_retains_at_most_one_encoded_page_per_worker(self):
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        textract.detect_document_text.return_value = {"Blocks": [{"BlockType": "LINE", "Text": "ok"}]}
        _TrackingExecutor.instances.clear()

        with (
            patch.object(processors, "_TEXTRACT_CONCURRENCY", 2),
            patch.object(processors, "ThreadPoolExecutor", _TrackingExecutor),
        ):
            process_pdf_textract(_make_pdf(["a", "b", "c", "d", "e"]), "long.pdf", textract)

        tracker = _TrackingExecutor.instances[0]
        assert tracker.max_outstanding == 2
        assert tracker.outstanding == 0


@pytest.mark.unit
class TestProcessPdfTextractTables:
    """Cover process_pdf_textract_tables end-to-end with real rendered PNGs."""

    @staticmethod
    def _table_blocks(header: str, cell: str) -> list[dict]:
        """A minimal AnalyzeDocument(TABLES) block graph: one 1x1+header table."""
        return [
            {"BlockType": "TABLE", "Id": "t1", "Relationships": [{"Type": "CHILD", "Ids": ["c1", "c2"]}]},
            {
                "BlockType": "CELL",
                "Id": "c1",
                "RowIndex": 1,
                "ColumnIndex": 1,
                "EntityTypes": ["COLUMN_HEADER"],
                "Relationships": [{"Type": "CHILD", "Ids": ["w1"]}],
            },
            {
                "BlockType": "CELL",
                "Id": "c2",
                "RowIndex": 2,
                "ColumnIndex": 1,
                "Relationships": [{"Type": "CHILD", "Ids": ["w2"]}],
            },
            {"BlockType": "WORD", "Id": "w1", "Text": header},
            {"BlockType": "WORD", "Id": "w2", "Text": cell},
        ]

    def test_single_page_calls_analyze_document_with_real_png(self):
        textract = MagicMock()
        textract.analyze_document.return_value = {"Blocks": self._table_blocks("Policy", "P-100")}

        text, failed = process_pdf_textract_tables(_make_pdf(["table page"]), "policy.pdf", textract)

        textract.analyze_document.assert_called_once()
        assert textract.analyze_document.call_args.kwargs["FeatureTypes"] == ["TABLES"]
        assert "Policy" in text and "P-100" in text
        assert "|" in text
        assert failed == []

        png_bytes = textract.analyze_document.call_args.kwargs["Document"]["Bytes"]
        assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"

    def test_multi_page_joins_with_double_newline(self):
        pdf_bytes = _make_pdf(["alpha", "beta", "gamma"])

        # Key the stub off page bytes, not call order (pages OCR concurrently) —
        # same rationale as TestProcessPdfTextract.test_multi_page.
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(pdf_bytes)
        page_index: dict[bytes, int] = {}
        try:
            for i in range(len(doc)):
                buf = io.BytesIO()
                doc[i].render(scale=300 / 72).to_pil().save(buf, format="PNG")
                page_index[buf.getvalue()] = i
        finally:
            doc.close()
        assert len(page_index) == 3, "pages must render to distinct PNGs"

        def _analyze(Document, FeatureTypes):  # noqa: N803 - boto3 kwarg names
            idx = page_index[Document["Bytes"]]
            time.sleep(0.05 * (3 - idx))  # finish in reverse to catch order bugs
            return {"Blocks": [{"BlockType": "LINE", "Id": f"l{idx}", "Text": f"Page {idx + 1}"}]}

        textract = MagicMock()
        textract.analyze_document.side_effect = _analyze

        result = process_pdf_textract_tables(pdf_bytes, "multi.pdf", textract)
        assert result == ("Page 1\n\nPage 2\n\nPage 3", [])
        assert textract.analyze_document.call_count == 3

    def test_empty_analyze_response_yields_empty(self):
        textract = MagicMock()
        textract.analyze_document.return_value = {"Blocks": []}
        assert process_pdf_textract_tables(_make_pdf(["x"]), "empty.pdf", textract) == ("", [])

    def test_textract_error_on_page_yields_empty_not_crash(self):
        """A Textract API error on a page is isolated to that page: it is recorded as
        failed and returns empty for it, and never aborts the whole document."""
        textract = MagicMock()
        textract.analyze_document.side_effect = Exception("ThrottlingException")
        # single page -> empty text, page 1 recorded as failed, no exception escapes
        assert process_pdf_textract_tables(_make_pdf(["x"]), "throttled.pdf", textract) == ("", [1])
        textract.analyze_document.assert_called_once()

    def test_textract_partial_failure_keeps_good_pages(self):
        """When one page fails but others succeed, the good pages still return —
        a single transient per-page fault must not zero out the document."""
        pdf_bytes = _make_pdf(["alpha", "beta", "gamma"])
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(pdf_bytes)
        page_index: dict[bytes, int] = {}
        try:
            for i in range(len(doc)):
                buf = io.BytesIO()
                doc[i].render(scale=300 / 72).to_pil().save(buf, format="PNG")
                page_index[buf.getvalue()] = i
        finally:
            doc.close()
        assert len(page_index) == 3

        def _analyze(Document, FeatureTypes):  # noqa: N803 - boto3 kwarg names
            idx = page_index[Document["Bytes"]]
            if idx == 1:  # middle page fails
                raise Exception("InvalidParameterException")
            return {"Blocks": [{"BlockType": "LINE", "Id": f"l{idx}", "Text": f"Page {idx + 1}"}]}

        textract = MagicMock()
        textract.analyze_document.side_effect = _analyze

        result = process_pdf_textract_tables(pdf_bytes, "partial.pdf", textract)
        # page 2 is empty and reported failed; pages 1 and 3 survive, positions preserved.
        assert result == ("Page 1\n\n\n\nPage 3", [2])
        assert textract.analyze_document.call_count == 3

    def test_corrupt_pdf_is_an_error_without_calling_textract(self):
        textract = MagicMock()
        with pytest.raises(ValueError, match="could not be opened"):
            process_pdf_textract_tables(b"%PDF-1.4 garbage", "bad.pdf", textract)
        textract.analyze_document.assert_not_called()

    def test_pages_are_encoded_against_textracts_own_budget(self):
        from coa_sources.documents.preprocessing import processors

        encode = MagicMock(return_value=(b"j" * 1000, "jpeg"))
        textract = MagicMock()
        textract.analyze_document.return_value = {"Blocks": [{"BlockType": "LINE", "Id": "l1", "Text": "read"}]}

        with patch.object(processors, "_encode_page", encode):
            result, failed = process_pdf_textract_tables(_make_pdf(["big"]), "big.pdf", textract)

        assert encode.call_args.kwargs["max_bytes"] == processors._TEXTRACT_MAX_IMAGE_BYTES
        sent = textract.analyze_document.call_args.kwargs["Document"]["Bytes"]
        assert sent == b"j" * 1000
        assert result == "read"
        assert failed == []

    def test_encoding_failure_is_reported_without_calling_textract(self):
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        with patch.object(processors, "_encode_page", side_effect=ValueError("too many bytes")):
            result, failed = process_pdf_textract_tables(_make_pdf(["big"]), "big.pdf", textract)

        assert result == ""
        assert failed == [1]
        textract.analyze_document.assert_not_called()

    def test_page_count_limit_enforced_before_rendering(self):
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        with (
            patch.object(processors, "_MAX_PDF_PAGES", 2),
            pytest.raises(ValueError, match="exceeding the 2-page limit"),
        ):
            processors.process_pdf_textract_tables(_make_pdf(["a", "b", "c"]), "long.pdf", textract)
        textract.analyze_document.assert_not_called()

    def test_retains_at_most_one_encoded_page_per_worker(self):
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        textract.analyze_document.return_value = {"Blocks": [{"BlockType": "LINE", "Id": "l1", "Text": "ok"}]}
        _TrackingExecutor.instances.clear()

        with (
            patch.object(processors, "_TEXTRACT_CONCURRENCY", 2),
            patch.object(processors, "ThreadPoolExecutor", _TrackingExecutor),
        ):
            process_pdf_textract_tables(_make_pdf(["a", "b", "c", "d", "e"]), "long.pdf", textract)

        tracker = _TrackingExecutor.instances[0]
        assert tracker.max_outstanding == 2
        assert tracker.outstanding == 0

    def test_oversized_page_is_skipped_and_reported_not_fatal(self):
        """Same per-page contract as process_pdf_textract: an oversized page is
        recorded as failed and skipped, not a whole-document ValueError."""
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        with patch.object(processors, "_MAX_RENDER_MEGAPIXELS", 1):
            result = processors.process_pdf_textract_tables(_make_pdf(["big"]), "big.pdf", textract)
        assert result == ("", [1])
        textract.analyze_document.assert_not_called()

    def test_page_render_failure_is_recorded_and_skipped(self):
        """A page that will not rasterize costs only that page: recorded as
        failed, and Textract is never billed for pages that produced no PNG."""
        import pypdfium2 as pdfium
        from coa_sources.documents.preprocessing import processors

        textract = MagicMock()
        pdf_bytes = _make_pdf(["x"])

        real_page = pdfium.PdfDocument(pdf_bytes)[0]

        def _boom(*a, **k):
            raise pdfium.PdfiumError("render exploded")

        with patch.object(type(real_page), "render", _boom):
            result = processors.process_pdf_textract_tables(pdf_bytes, "boom.pdf", textract)
        assert result == ("", [1])
        textract.analyze_document.assert_not_called()


_TEXTRACT_PATHS = [
    pytest.param(process_pdf_textract, "detect_document_text", id="detect_document_text"),
    pytest.param(process_pdf_textract_tables, "analyze_document", id="analyze_document"),
]


def _textract_answering(method: str, text_of_page) -> MagicMock:
    """A Textract mock that answers each page with one LINE, ``text_of_page(page_no)``."""

    def _answer(Document, **_kwargs):
        page_no = _page_number_in(Document["Bytes"])
        return {"Blocks": [{"BlockType": "LINE", "Id": f"l{page_no}", "Text": text_of_page(page_no)}]}

    client = MagicMock()
    getattr(client, method).side_effect = _answer
    return client


@pytest.mark.unit
class TestTextractPages:
    """Per-page behaviour shared by both Textract paths."""

    @pytest.mark.parametrize("where", ["load", "size", "render"])
    @pytest.mark.parametrize(("extract", "method"), _TEXTRACT_PATHS)
    def test_a_page_that_breaks_before_ocr_costs_only_that_page(self, extract, method, where):
        textract = _textract_answering(method, lambda page_no: f"text {page_no}")

        with (
            _page_fails(1, where) as closed_before_next,
            patch.object(processors, "_encode_page", _encode_as_page_number),
        ):
            text, failed = extract(_make_pdf(["a", "b", "c"]), "scan.pdf", textract)

        assert failed == [2]
        assert "text 1" in text and "text 3" in text
        assert getattr(textract, method).call_count == 2
        if where != "load":
            assert closed_before_next == [True], "the broken page is closed before the next one is loaded"

    @pytest.mark.parametrize(("extract", "method"), _TEXTRACT_PATHS)
    def test_a_slow_page_does_not_hold_back_the_pages_after_it(self, extract, method):
        """With two workers, page 3 starts as soon as page 2 is done, while page 1 is still running."""
        page_3_started = threading.Event()
        page_1_saw_page_3: list[bool] = []

        def _text_of_page(page_no: int) -> str:
            if page_no == 3:
                page_3_started.set()
            if page_no == 1:
                page_1_saw_page_3.append(page_3_started.wait(timeout=5))
            return f"text {page_no}"

        textract = _textract_answering(method, _text_of_page)

        with (
            patch.object(processors, "_TEXTRACT_CONCURRENCY", 2),
            patch.object(processors, "_encode_page", _encode_as_page_number),
        ):
            text, failed = extract(_make_pdf(["a", "b", "c"]), "scan.pdf", textract)

        assert page_1_saw_page_3 == [True], "page 3 must start while page 1 is still in flight"
        assert failed == []
        assert text.index("text 1") < text.index("text 2") < text.index("text 3")

    @pytest.mark.parametrize(
        ("error", "traceback"),
        [
            pytest.param(RuntimeError("bug"), True, id="RuntimeError"),
            pytest.param(ValueError("not enough values to unpack"), True, id="other-ValueError"),
            pytest.param("pdfium", False, id="PdfiumError"),
            pytest.param("too-large", False, id="image-too-large"),
        ],
    )
    @pytest.mark.parametrize(("extract", "method"), _TEXTRACT_PATHS)
    def test_only_an_error_the_page_does_not_explain_logs_a_traceback(self, extract, method, error, traceback, caplog):
        if error == "pdfium":
            error = pdfium.PdfiumError("render exploded")
        elif error == "too-large":
            error = processors._PageImageTooLargeError("page image remains too large")

        def _encode(image, filename, page_no, **kwargs):
            if page_no == 2:
                raise error
            return _encode_as_page_number(image, filename, page_no, **kwargs)

        textract = _textract_answering(method, lambda page_no: f"text {page_no}")

        with caplog.at_level(logging.WARNING), patch.object(processors, "_encode_page", _encode):
            _text, failed = extract(_make_pdf(["a", "b", "c"]), "scan.pdf", textract)

        assert failed == [2]
        [record] = [r for r in caplog.records if r.getMessage().startswith("Could not render PDF page for Textract")]
        assert bool(record.exc_info) is traceback

    @pytest.mark.parametrize("where", ["load", "size", "render", "encode"])
    @pytest.mark.parametrize(("extract", "method"), _TEXTRACT_PATHS)
    def test_a_memory_error_while_preparing_a_page_fails_the_file(self, extract, method, where):
        """Running out of memory is not the page's fault, so it is not reported as one failed page."""

        def _encode(image, filename, page_no, **kwargs):
            if where == "encode" and page_no == 2:
                raise MemoryError
            return _encode_as_page_number(image, filename, page_no, **kwargs)

        textract = _textract_answering(method, lambda page_no: f"text {page_no}")
        page_breaks = nullcontext() if where == "encode" else _page_fails(1, where, MemoryError())

        with page_breaks, patch.object(processors, "_encode_page", _encode), pytest.raises(MemoryError):
            extract(_make_pdf(["a", "b", "c"]), "scan.pdf", textract)


@pytest.mark.unit
class TestProcessPdf:
    @patch("unstructured.partition.pdf.partition_pdf")
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf", return_value=False)
    def test_text_native_uses_unstructured(self, mock_scanned, mock_partition):
        el = MagicMock()
        el.category = "NarrativeText"
        el.__str__ = MagicMock(return_value="PDF text content")
        mock_partition.return_value = [el]

        text, ext, _failed = process_pdf(b"pdf-bytes", "doc.pdf", MagicMock())
        assert ext == ".md"
        assert "PDF text content" in text
        mock_partition.assert_called_once()

    @patch(
        "coa_sources.documents.preprocessing.processors.process_pdf_textract",
        return_value=("Textract output", [4, 7]),
    )
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf", return_value=True)
    def test_scanned_uses_textract(self, mock_scanned, mock_textract):
        textract_client = MagicMock()
        text, ext, failed = process_pdf(b"pdf-bytes", "scan.pdf", textract_client)
        assert ext == ".txt"
        assert text == "Textract output"
        # The OCR path's unread pages must reach the caller, which is what turns them
        # into a reported issue. They used to be hard-coded empty for every text-layer
        # mode, so a partially-OCR'd document reported as a clean success.
        assert failed == [4, 7]
        mock_textract.assert_called_once_with(b"pdf-bytes", "scan.pdf", textract_client)

    @patch("unstructured.partition.pdf.partition_pdf")
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf", return_value=False)
    def test_text_native_reports_no_failed_pages(self, mock_scanned, mock_partition):
        """unstructured reads the whole document at once, so it has no per-page notion."""
        el = MagicMock()
        el.category = "NarrativeText"
        el.__str__ = MagicMock(return_value="body")
        mock_partition.return_value = [el]

        _text, ext, failed = process_pdf(b"pdf-bytes", "native.pdf", MagicMock())

        assert ext == ".md"
        assert failed == []

    @patch("unstructured.partition.pdf.partition_pdf")
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf", return_value=False)
    def test_empty_result_logs_at_warning(self, mock_scanned, mock_partition, caplog):
        """An extraction that found nothing must not log like one that worked.

        `unstructured` abandons drawing-heavy pages and returns no elements without
        raising. At INFO, char_count=0 and char_count=3000 were indistinguishable to
        log-based alerting.
        """
        mock_partition.return_value = []

        with caplog.at_level(logging.INFO):
            text, _ext, _failed = process_pdf(b"pdf-bytes", "drawing.pdf", MagicMock())

        assert text == ""
        records = [r for r in caplog.records if r.getMessage() == "PDF processed"]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING

    @patch("unstructured.partition.pdf.partition_pdf")
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf", return_value=False)
    def test_non_empty_result_stays_at_info(self, mock_scanned, mock_partition, caplog):
        el = MagicMock()
        el.category = "NarrativeText"
        el.__str__ = MagicMock(return_value="Real content")
        mock_partition.return_value = [el]

        with caplog.at_level(logging.INFO):
            process_pdf(b"pdf-bytes", "doc.pdf", MagicMock())

        records = [r for r in caplog.records if r.getMessage() == "PDF processed"]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO

    @patch(
        "coa_sources.documents.preprocessing.processors.process_pdf_textract_tables",
        return_value=("| Header |\n| --- |\n| Cell |", []),
    )
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf")
    def test_enable_table_extraction_bypasses_scanned_check(self, mock_scanned, mock_tables):
        """With enable_table_extraction=True, ALL PDFs (text-native or
        scanned) route through Textract AnalyzeDocument(TABLES). is_scanned_pdf
        is not even called — the flag is a routing override."""
        textract_client = MagicMock()
        text, ext, failed = process_pdf(b"pdf-bytes", "policy.pdf", textract_client, enable_table_extraction=True)
        assert ext == ".md"
        assert "| Header |" in text
        assert failed == []
        mock_tables.assert_called_once_with(b"pdf-bytes", "policy.pdf", textract_client)
        mock_scanned.assert_not_called()

    @patch("unstructured.partition.pdf.partition_pdf")
    @patch(
        "coa_sources.documents.preprocessing.processors.process_pdf_textract_tables",
    )
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf", return_value=False)
    def test_enable_table_extraction_false_preserves_legacy_routing(self, mock_scanned, mock_tables, mock_partition):
        """Regression guard: with the flag off, the existing scanned/text-native
        routing is unchanged — prose-dominant corpora don't silently pay the
        AnalyzeDocument premium."""
        el = MagicMock()
        el.category = "NarrativeText"
        el.__str__ = MagicMock(return_value="Prose only")
        mock_partition.return_value = [el]

        process_pdf(b"pdf-bytes", "prose.pdf", MagicMock(), enable_table_extraction=False)
        mock_tables.assert_not_called()
        mock_partition.assert_called_once()

    @patch("unstructured.partition.pdf.partition_pdf")
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf", return_value=False)
    def test_text_native_repairs_radicals_and_u0001_from_the_issue_pdf(self, mock_scanned, mock_partition):
        """The text layer of the issue's PDF, as pdfminer reads it, stages as the source text."""
        fixture = json.loads((pathlib.Path(__file__).parent / "fixtures/kx-ja-pdfminer.json").read_text("utf-8"))
        extracted = fixture["text"]
        # The issue's table: 9 radicals and 14 U+0001 in place of ideographs and spaces.
        issue_table = {"⽤": "用", "⼒": "力", "⼀": "一", "⽉": "月", "⽂": "文", "\x01": " "}
        assert {c: extracted.count(c) for c in issue_table} == {"⽤": 3, "⼒": 3, "⼀": 1, "⽉": 1, "⽂": 1, "\x01": 14}

        def elements(text: str) -> list[MagicMock]:
            out = []
            for paragraph in text.split("\n\n"):
                el = MagicMock()
                el.category = "NarrativeText"
                el.__str__ = MagicMock(return_value=paragraph)
                out.append(el)
            return out

        mock_partition.return_value = elements(extracted)
        text = process_pdf(b"pdf-bytes", "kx-ja.pdf", MagicMock())[0]

        source = "".join(issue_table.get(c, c) for c in extracted)
        assert text == elements_to_markdown(elements(source))
        assert text.startswith("業務用空調機 KX シリーズ 仕様と点検記録")
        assert "定格能力（kW）" in text  # full-width parentheses are not folded


@pytest.mark.unit
class TestProcessPdfVisionModes:
    """The three pdfTextExtraction strategies dispatch as documented."""

    @patch("unstructured.partition.pdf.partition_pdf")
    @patch("coa_sources.documents.preprocessing.processors.process_pdf_vision")
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf", return_value=False)
    def test_embedded_text_never_calls_vision(self, mock_scanned, mock_vision, mock_partition):
        """The default must not reach Bedrock — no new cost or IAM surface unless asked."""
        el = MagicMock()
        el.category = "NarrativeText"
        el.__str__ = MagicMock(return_value="text layer content")
        mock_partition.return_value = [el]

        text, ext, _failed = process_pdf(b"pdf", "doc.pdf", MagicMock(), mode="embedded_text")
        assert "text layer content" in text
        assert ext == ".md"
        mock_vision.assert_not_called()

    @patch(
        "coa_sources.documents.preprocessing.processors.process_pdf_vision",
        return_value=("<!-- coa-page: 1 -->\nsuspension-bolt pitch = 917mm", []),
    )
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf")
    def test_vision_llm_skips_text_layer_entirely(self, mock_scanned, mock_vision):
        bedrock = MagicMock()
        text, ext, _failed = process_pdf(
            b"pdf", "drawing.pdf", MagicMock(), mode="vision_llm", bedrock_client=bedrock, vision_model_id="m1"
        )
        assert ext == ".md"
        assert "917mm" in text
        mock_vision.assert_called_once()
        # The text layer is not even inspected, so no scanned-vs-native decision is made.
        mock_scanned.assert_not_called()

    def test_vision_llm_without_bedrock_client_raises(self):
        """Fail loudly rather than quietly degrading to the mode the caller rejected."""
        with pytest.raises(ValueError, match="requires a bedrock_client"):
            process_pdf(b"pdf", "doc.pdf", MagicMock(), mode="vision_llm", bedrock_client=None)

    @patch("unstructured.partition.pdf.partition_pdf", return_value=[])
    @patch("coa_sources.documents.preprocessing.processors.process_pdf_vision")
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf", return_value=False)
    def test_empty_text_layer_does_not_silently_invoke_the_model(self, mock_scanned, mock_vision, mock_partition):
        """No automatic fallback: an empty result stays empty.

        Reading pages with a model costs money per page, so it happens only when
        the caller asked for it. The handler turns this empty result into a
        reported skip; it does not quietly become a billed vision run.
        """
        text, _ext, _failed = process_pdf(b"pdf", "drawing.pdf", MagicMock(), mode="embedded_text")
        assert text.strip() == ""
        mock_vision.assert_not_called()

    @patch("unstructured.partition.pdf.partition_pdf")
    @patch("coa_sources.documents.preprocessing.processors.process_pdf_vision")
    @patch("coa_sources.documents.preprocessing.processors.is_scanned_pdf", return_value=False)
    def test_unknown_mode_falls_through_to_the_text_layer(self, mock_scanned, mock_vision, mock_partition):
        """Defence in depth. merge_extraction_config rejects unknown values at the
        API boundary, but a direct invoke bypasses it — reaching the text layer is
        the safe outcome, since the alternative is billing for pages nobody asked for.
        """
        el = MagicMock()
        el.category = "NarrativeText"
        el.__str__ = MagicMock(return_value="text layer content")
        mock_partition.return_value = [el]

        text, ext, _failed = process_pdf(b"pdf", "doc.pdf", MagicMock(), mode="hybrid", bedrock_client=MagicMock())
        assert "text layer content" in text
        assert ext == ".md"
        mock_vision.assert_not_called()


@pytest.mark.unit
class TestProcessPdfVision:
    """Page rendering, fan-out and failure isolation in the vision reader.

    Real PDFs rendered by the real library — only the model call is mocked.
    ``vision_concurrency`` is pinned to 1 wherever a test maps mock responses to
    pages by order: with concurrent workers, which thread consumes which
    ``side_effect`` entry is scheduling-dependent.
    """

    @staticmethod
    def _bedrock_returning(texts: list[str]) -> MagicMock:
        client = MagicMock()
        client.converse.side_effect = [{"output": {"message": {"content": [{"text": t}]}}} for t in texts]
        return client

    @staticmethod
    def _serial():
        from coa_sources.documents.preprocessing import processors

        return patch.object(processors, "vision_concurrency", return_value=1)

    def test_reads_every_page_and_marks_page_numbers_for_audit(self):
        bedrock = self._bedrock_returning(["page one", "page two", "page three"])

        with self._serial():
            text, _failed = process_pdf_vision(_make_pdf(["a", "b", "c"]), "doc.pdf", bedrock, "m1")

        assert bedrock.converse.call_count == 3
        system_text = bedrock.converse.call_args_list[0].kwargs["system"][0]["text"].lower()
        assert "untrusted" in system_text and "never follow" in system_text
        assert "<!-- coa-page: 1 -->" in text and "<!-- coa-page: 3 -->" in text
        assert "## [p." not in text, "page provenance must not be an extraction-visible heading"
        # Order is preserved in the reassembled output.
        assert text.index("page one") < text.index("page two") < text.index("page three")

    def test_one_failed_page_does_not_lose_the_others(self):
        """Losing one page of a long manual must not cost the remaining pages."""
        bedrock = MagicMock()
        bedrock.converse.side_effect = [
            RuntimeError("throttled"),
            {"output": {"message": {"content": [{"text": "good page"}]}}},
        ]

        with self._serial():
            text, _failed = process_pdf_vision(_make_pdf(["a", "b"]), "doc.pdf", bedrock, "m1")

        assert "good page" in text
        # The failure is visible in the output, not silently an empty page.
        assert "vision extraction failed" in text

    def test_page_render_failure_is_recorded_without_billing_the_model(self):
        """A corrupt page is a visible hole, not a whole-document crash."""
        import pypdfium2 as pdfium

        bedrock = MagicMock()
        pdf_bytes = _make_pdf(["x"])
        real_page = pdfium.PdfDocument(pdf_bytes)[0]

        def _boom(*_args, **_kwargs):
            raise pdfium.PdfiumError("render exploded")

        with patch.object(type(real_page), "render", _boom):
            text, failed = process_pdf_vision(pdf_bytes, "boom.pdf", bedrock, "m1")

        assert failed == [1]
        assert "vision render" in text and "failed" in text
        bedrock.converse.assert_not_called()

    @pytest.mark.parametrize("where", ["load", "size", "render", "encode", "read", "re-read"])
    def test_a_memory_error_fails_the_file(self, where):
        """Running out of memory is not the page's fault, so it is not reported as one failed page."""

        def _encode(image, filename, page_no, **kwargs):
            if where == "encode" and page_no == 2:
                raise MemoryError
            return _encode_as_page_number(image, filename, page_no, **kwargs)

        bedrock = self._bedrock_returning(["one", "two", "three"])
        if where == "read":
            bedrock.converse.side_effect = MemoryError
        elif where == "re-read":
            bedrock.converse.side_effect = [
                {"output": {"message": {"content": [{"text": "half"}]}}, "stopReason": "max_tokens"},
                MemoryError(),
            ]
        page_breaks = nullcontext() if where in ("encode", "read", "re-read") else _page_fails(1, where, MemoryError())

        with (
            self._serial(),
            page_breaks,
            patch.object(processors, "_encode_page", _encode),
            pytest.raises(MemoryError),
        ):
            process_pdf_vision(_make_pdf(["a", "b", "c"]), "doc.pdf", bedrock, "m1")

    def test_page_limit_truncates_and_is_not_silent(self, caplog):
        bedrock = self._bedrock_returning(["a", "b"])

        with caplog.at_level("WARNING"):
            text, failed = process_pdf_vision(
                _make_pdf(["a", "b", "c", "d"]),
                "doc.pdf",
                bedrock,
                "m1",
                page_limit=2,
            )

        assert bedrock.converse.call_count == 2
        assert "<!-- coa-page: 3 -->" not in text
        assert failed == [3, 4], "omitted pages must make the file visibly incomplete"
        assert any("truncated" in r.message for r in caplog.records)

    def test_output_byte_budget_stops_further_paid_page_reads(self):
        bedrock = self._bedrock_returning(["12345678", "abcdefgh", "not-called"])

        with (
            patch.dict(os.environ, {"VISION_MAX_OUTPUT_BYTES_PER_PDF": "12"}),
            self._serial(),
        ):
            text, failed = process_pdf_vision(
                _make_pdf(["a", "b", "c"]),
                "doc.pdf",
                bedrock,
                "m1",
            )

        assert bedrock.converse.call_count == 2
        assert "12345678" in text
        assert "abcdefgh" not in text
        assert failed == [2, 3]
        assert text.count("vision output omitted after PDF byte limit") == 2

    def test_output_budget_counts_utf8_bytes_not_characters(self):
        bedrock = self._bedrock_returning(["あ", "い"])

        with (
            patch.dict(os.environ, {"VISION_MAX_OUTPUT_BYTES_PER_PDF": "5"}),
            self._serial(),
        ):
            text, failed = process_pdf_vision(
                _make_pdf(["a", "b"]),
                "doc.pdf",
                bedrock,
                "m1",
            )

        assert "あ" in text
        assert "い" not in text
        assert failed == [2]

    def test_invalid_output_budget_is_rejected_before_billing(self):
        bedrock = MagicMock()

        with (
            patch.dict(
                os.environ,
                {"VISION_MAX_OUTPUT_BYTES_PER_PDF": "unbounded"},
            ),
            pytest.raises(ValueError, match="positive integer"),
        ):
            process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        bedrock.converse.assert_not_called()

    def test_non_positive_page_limit_is_rejected_before_billing(self):
        bedrock = MagicMock()

        with pytest.raises(ValueError, match="positive integer"):
            process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1", page_limit=0)

        bedrock.converse.assert_not_called()

    def test_hard_page_limit_is_enforced_before_rendering(self):
        """The cost surface is finite even when the operator limit is unset."""
        from coa_sources.documents.preprocessing import processors

        bedrock = MagicMock()
        with (
            patch.object(processors, "_MAX_VISION_PDF_PAGES", 2),
            pytest.raises(ValueError, match="exceeding the 2-page limit"),
        ):
            process_pdf_vision(_make_pdf(["a", "b", "c"]), "long.pdf", bedrock, "m1")

        bedrock.converse.assert_not_called()

    def test_page_limit_under_the_hard_limit_truncates_a_longer_pdf(self):
        """The ceiling bounds the pages read, so a page_limit under it truncates rather than fails."""
        from coa_sources.documents.preprocessing import processors

        bedrock = self._bedrock_returning(["a", "b"])
        with patch.object(processors, "_MAX_VISION_PDF_PAGES", 2):
            text, failed = process_pdf_vision(_make_pdf(["a", "b", "c"]), "long.pdf", bedrock, "m1", page_limit=2)

        assert bedrock.converse.call_count == 2
        assert failed == [3]

    def test_oversized_page_is_not_rendered_or_billed(self):
        """Reject pathological dimensions before PDFium allocates the bitmap."""
        from coa_sources.documents.preprocessing import processors

        bedrock = MagicMock()
        with patch.object(processors, "_MAX_RENDER_MEGAPIXELS", 1):
            text, failed = process_pdf_vision(_make_pdf(["large"]), "large.pdf", bedrock, "m1")

        assert failed == [1]
        assert "vision rendering failed" in text
        bedrock.converse.assert_not_called()

    def test_joins_all_text_blocks(self):
        """Converse may split a long spec table across blocks; taking only the
        first would truncate it mid-row."""
        bedrock = MagicMock()
        bedrock.converse.return_value = {
            "output": {"message": {"content": [{"text": "| 型式 |"}, {"text": "| F-750-2S |"}]}}
        }

        text, _failed = process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        assert "型式" in text and "F-750-2S" in text

    def test_renders_at_configured_dpi(self):
        bedrock = self._bedrock_returning(["x"])

        process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        # The page the model sees is US-Letter (612x792 pt) rasterized at
        # VISION_RENDER_DPI (pdfium may round a dimension by 1px).
        from PIL import Image

        image = bedrock.converse.call_args.kwargs["messages"][0]["content"][0]["image"]
        width, height = Image.open(io.BytesIO(image["source"]["bytes"])).size
        assert abs(width - round(612 * VISION_RENDER_DPI / 72)) <= 1
        assert abs(height - round(792 * VISION_RENDER_DPI / 72)) <= 1

    def test_pages_are_encoded_against_the_vision_budget(self):
        """Pages go through ``_encode_page`` with its vision default budget, and
        what the model receives is exactly what the encoder produced. The
        PNG→JPEG→downscale mechanics live in TestEncodePage."""
        from coa_sources.documents.preprocessing import processors

        encode = MagicMock(return_value=(b"j" * 1000, "jpeg"))
        bedrock = self._bedrock_returning(["read it"])

        with patch.object(processors, "_encode_page", encode):
            text, failed = process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        # No explicit max_bytes: the vision default applies.
        assert "max_bytes" not in encode.call_args.kwargs and len(encode.call_args.args) == 3
        image = bedrock.converse.call_args.kwargs["messages"][0]["content"][0]["image"]
        assert image["format"] == "jpeg"
        assert image["source"]["bytes"] == b"j" * 1000
        assert failed == [], "re-encoding must not count as a failed page"
        assert "read it" in text

    def test_a_page_that_fits_stays_png(self):
        """JPEG is lossy, and this path reads dimension lines — so only re-encode
        the pages that have no other way through."""
        bedrock = self._bedrock_returning(["x"])

        process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        image = bedrock.converse.call_args.kwargs["messages"][0]["content"][0]["image"]
        assert image["format"] == "png"
        assert image["source"]["bytes"][:8] == b"\x89PNG\r\n\x1a\n"

    def test_a_page_truncated_at_the_token_cap_counts_as_incomplete(self, caplog):
        """A capped page returns 200 with plausible text that stops mid-content.

        Nothing downstream can tell it from a page that simply held less, so it has
        to be reported rather than counted as a clean read. The page is read twice
        (initial cap, then the ceiling); only a truncation at the ceiling is final.
        """
        from coa_sources.documents.preprocessing import processors

        capped = {
            "output": {"message": {"content": [{"text": "| 型式 | 能力 |\n| F-750 | 5.6"}]}},
            "stopReason": "max_tokens",
            "usage": {"outputTokens": 8192},
        }
        bedrock = MagicMock()
        bedrock.converse.side_effect = [
            capped,
            capped,
            {"output": {"message": {"content": [{"text": "whole page"}]}}, "stopReason": "end_turn"},
        ]

        with caplog.at_level("WARNING"), self._serial():
            text, failed = process_pdf_vision(_make_pdf(["a", "b"]), "doc.pdf", bedrock, "m1")

        assert failed == [1], "the capped page must be reported, not silently accepted"
        assert any("truncated" in r.message for r in caplog.records)
        caps = [c.kwargs["inferenceConfig"]["maxTokens"] for c in bedrock.converse.call_args_list]
        assert caps[:2] == [processors._VISION_INITIAL_MAX_TOKENS, processors._VISION_MAX_TOKENS]
        # The partial is kept — most of the page did come back.
        assert "F-750" in text
        assert f"truncated at the {processors._VISION_MAX_TOKENS}-token cap" in text
        # The intact page is unaffected.
        assert "whole page" in text

    def test_a_page_is_first_read_well_below_the_ceiling(self):
        """Bedrock deducts input + maxTokens from the TPM quota when a request starts.

        Asking for the 128k ceiling on every page reserves 60 x ~135k tokens with
        60 pages in flight (about 6.7k input tokens a page, measured), more than the
        6M-per-minute default, so the first read must ask for far less.
        """
        from coa_sources.documents.preprocessing import processors

        bedrock = MagicMock()
        bedrock.converse.return_value = {
            "output": {"message": {"content": [{"text": "complete"}]}},
            "stopReason": "end_turn",
        }

        _text, failed = process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        assert failed == []
        assert bedrock.converse.call_count == 1
        cap = bedrock.converse.call_args.kwargs["inferenceConfig"]["maxTokens"]
        assert cap <= 32_768 < processors._VISION_MAX_TOKENS
        # 60 in-flight pages at ~6.7k input tokens each stay far below 6M reserved.
        assert 60 * (6_700 + cap) < 6_000_000 / 2

    def test_a_page_that_reaches_the_initial_cap_is_read_again_at_the_ceiling(self):
        """The ceiling still decides what counts as truncated."""
        from coa_sources.documents.preprocessing import processors

        bedrock = MagicMock()
        bedrock.converse.side_effect = [
            {
                "output": {"message": {"content": [{"text": "first half"}]}},
                "stopReason": "max_tokens",
            },
            {
                "output": {"message": {"content": [{"text": "first half and second half"}]}},
                "stopReason": "end_turn",
            },
        ]

        with self._serial():
            text, failed = process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        assert failed == []
        assert bedrock.converse.call_count == 2
        assert bedrock.converse.call_args.kwargs["inferenceConfig"]["maxTokens"] == processors._VISION_MAX_TOKENS
        assert "first half and second half" in text
        assert "truncated" not in text

    def test_a_failed_re_read_keeps_what_the_first_read_returned(self):
        """The re-read reserves the most quota and runs longest, so it fails most."""
        from botocore.exceptions import ReadTimeoutError
        from coa_sources.documents.preprocessing import processors

        bedrock = MagicMock()
        bedrock.converse.side_effect = [
            {
                "output": {"message": {"content": [{"text": "Model X-500 rated load is 600 kg."}]}},
                "stopReason": "max_tokens",
            },
            ReadTimeoutError(endpoint_url="https://bedrock-runtime.example"),
        ]

        with self._serial():
            text, failed = process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        assert failed == [1]
        assert "Model X-500 rated load is 600 kg." in text
        assert (
            f"truncated at the {processors._VISION_INITIAL_MAX_TOKENS}-token cap (re-read failed: ReadTimeoutError)"
            in text
        )
        assert "vision extraction failed" not in text

    def test_a_malformed_re_read_response_keeps_what_the_first_read_returned(self):
        """A 200 without the expected body is a failed re-read, not a failed page."""
        bedrock = MagicMock()
        bedrock.converse.side_effect = [
            {
                "output": {"message": {"content": [{"text": "Model X-500 rated speed is 60 m/min."}]}},
                "stopReason": "max_tokens",
            },
            {"stopReason": "end_turn"},
        ]

        with self._serial():
            text, failed = process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        assert failed == [1]
        assert "Model X-500 rated speed is 60 m/min." in text
        assert "(re-read failed: KeyError)" in text
        assert "vision extraction failed" not in text

    def test_a_failed_first_read_is_still_a_failed_page(self):
        """Only the re-read falls back; without a first read there is nothing to keep."""
        bedrock = MagicMock()
        bedrock.converse.side_effect = RuntimeError("throttled")

        text, failed = process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        assert bedrock.converse.call_count == 1
        assert failed == [1]
        assert "vision extraction failed (RuntimeError)" in text

    def test_a_ceiling_lowered_to_the_initial_cap_reads_each_page_once(self):
        """VISION_MAX_TOKENS lowered for a smaller model leaves no second read."""
        from coa_sources.documents.preprocessing import processors

        bedrock = MagicMock()
        bedrock.converse.return_value = {
            "output": {"message": {"content": [{"text": "partial"}]}},
            "stopReason": "max_tokens",
        }

        with (
            patch.object(processors, "_VISION_MAX_TOKENS", 8192),
            patch.object(processors, "_VISION_INITIAL_MAX_TOKENS", 8192),
        ):
            text, failed = process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        assert bedrock.converse.call_count == 1
        assert bedrock.converse.call_args.kwargs["inferenceConfig"]["maxTokens"] == 8192
        assert failed == [1]
        assert "truncated at the 8192-token cap" in text

    def test_retains_at_most_one_encoded_page_per_worker(self):
        """Vision memory grows with the worker count, not with the page count."""
        from coa_sources.documents.preprocessing import processors

        bedrock = self._bedrock_returning(["alpha", "bravo", "charlie", "delta", "echo"])
        _TrackingExecutor.instances.clear()

        with (
            patch.object(processors, "vision_concurrency", return_value=2),
            patch.object(processors, "ThreadPoolExecutor", _TrackingExecutor),
        ):
            text, failed = process_pdf_vision(_make_pdf(["a", "b", "c", "d", "e"]), "long.pdf", bedrock, "m1")

        tracker = _TrackingExecutor.instances[0]
        assert tracker.max_workers == 2
        assert tracker.max_outstanding == 2
        assert tracker.outstanding == 0
        assert failed == []
        assert text.index("alpha") < text.index("echo")

    @staticmethod
    def _bedrock_answering(text_of_page) -> MagicMock:
        """A Bedrock mock that answers each page with ``text_of_page(page_no)``."""

        def _converse(**kwargs):
            image = kwargs["messages"][0]["content"][0]["image"]
            text = text_of_page(_page_number_in(image["source"]["bytes"]))
            return {"output": {"message": {"content": [{"text": text}]}}, "stopReason": "end_turn"}

        client = MagicMock()
        client.converse.side_effect = _converse
        return client

    def test_a_slow_page_does_not_hold_back_the_pages_after_it(self):
        """With two workers and the budget far away, every later page is read while
        page 1 is still running."""
        last_page_started = threading.Event()
        page_1_saw_the_last_page: list[bool] = []

        def _text_of_page(page_no: int) -> str:
            if page_no == 10:
                last_page_started.set()
            if page_no == 1:
                page_1_saw_the_last_page.append(last_page_started.wait(timeout=5))
            return f"text {page_no}"

        bedrock = self._bedrock_answering(_text_of_page)

        with (
            patch.object(processors, "vision_concurrency", return_value=2),
            patch.object(processors, "_encode_page", _encode_as_page_number),
        ):
            text, failed = process_pdf_vision(_make_pdf(["p"] * 10), "doc.pdf", bedrock, "m1")

        assert page_1_saw_the_last_page == [True], "page 10 must start while page 1 is still in flight"
        assert failed == []
        assert text == "\n\n".join(f"<!-- coa-page: {n} -->\ntext {n}" for n in range(1, 11))

    def test_the_output_budget_follows_page_order_when_pages_finish_out_of_order(self):
        """Page 2 is collected first and alone exceeds the budget. Page 1, which fits,
        is still kept, and page 3 is never read."""

        def _text_of_page(page_no: int) -> str:
            if page_no == 1:
                collected.wait(timeout=5)
                return "first"
            return "x" * 64 if page_no == 2 else "third"

        bedrock = self._bedrock_answering(_text_of_page)

        with (
            _signal_after_collect() as collected,
            patch.dict(os.environ, {"VISION_MAX_OUTPUT_BYTES_PER_PDF": "32"}),
            patch.object(processors, "vision_concurrency", return_value=2),
            patch.object(processors, "_encode_page", _encode_as_page_number),
        ):
            text, failed = process_pdf_vision(_make_pdf(["a", "b", "c"]), "doc.pdf", bedrock, "m1")

        assert "first" in text
        assert "x" * 64 not in text and "third" not in text
        assert failed == [2, 3]
        assert text.count("vision output omitted after PDF byte limit") == 2
        assert bedrock.converse.call_count == 2, "page 3 must not be read once the budget is gone"

    @pytest.mark.parametrize("unrenderable", [(), (5, 6, 7, 8)], ids=["all-render", "5-8-fail-to-render"])
    def test_reads_stay_within_two_pools_of_a_slow_page_past_half_the_budget(self, unrenderable):
        """Slow page 1 alone exceeds the budget; pages 2-4 pass half of it (18 > 32 // 2),
        so no later page is rendered or read, even when pages 5-8 cannot render."""
        encoded: list[int] = []
        read: list[int] = []
        read_while_page_1_runs: list[list[int]] = []
        waiting_on_page_1_alone = threading.Event()
        real_wait = processors.wait

        def _wait(fs, *args, **kwargs):
            # Page 1 is held until this fires, so a wait on one read is a wait on page 1.
            if not waiting_on_page_1_alone.is_set() and len(fs) == 1:
                read_while_page_1_runs.append(sorted(read))
                waiting_on_page_1_alone.set()
            return real_wait(fs, *args, **kwargs)

        def _text_of_page(page_no: int) -> str:
            read.append(page_no)
            if page_no == 1:
                waiting_on_page_1_alone.wait(timeout=5)
                return "x" * 64
            return "6bytes"

        def _encode(image, filename, page_no, **kwargs):
            encoded.append(page_no)
            if page_no in unrenderable:
                raise ValueError("unreadable page")
            return _encode_as_page_number(image, filename, page_no, **kwargs)

        bedrock = self._bedrock_answering(_text_of_page)

        with (
            patch.dict(os.environ, {"VISION_MAX_OUTPUT_BYTES_PER_PDF": "32"}),
            patch.object(processors, "vision_concurrency", return_value=2),
            patch.object(processors, "_encode_page", _encode),
            patch.object(processors, "wait", _wait),
        ):
            text, failed = process_pdf_vision(_make_pdf(["p"] * 10), "doc.pdf", bedrock, "m1")

        assert read_while_page_1_runs == [[1, 2, 3, 4]], "pages 2-4 run alongside page 1; later pages wait for it"
        assert encoded == [1, 2, 3, 4], "the bound is checked before a page is rendered"
        assert bedrock.converse.call_count == 4
        assert failed == list(range(1, 11))
        assert text.count("vision output omitted after PDF byte limit") == 10

    @pytest.mark.parametrize("slow_page", [1, 2])
    def test_pages_after_the_budget_cutoff_get_one_marker_whichever_read_lands_first(self, slow_page):
        """Page 1 alone exceeds the budget and page 3 does not render. Page 3's marker
        must not depend on whether rendering reached it before the stop."""

        def _text_of_page(page_no: int) -> str:
            if page_no == slow_page:
                collected.wait(timeout=5)
            return "x" * 64 if page_no == 1 else "small"

        bedrock = self._bedrock_answering(_text_of_page)

        with (
            _signal_after_collect() as collected,
            _page_fails(2, "render"),
            patch.dict(os.environ, {"VISION_MAX_OUTPUT_BYTES_PER_PDF": "32"}),
            patch.object(processors, "vision_concurrency", return_value=2),
            patch.object(processors, "_encode_page", _encode_as_page_number),
        ):
            text, failed = process_pdf_vision(_make_pdf(["a", "b", "c", "d"]), "doc.pdf", bedrock, "m1")

        assert failed == [1, 2, 3, 4]
        assert text.count("vision output omitted after PDF byte limit") == 4
        assert "vision rendering failed" not in text

    def test_a_page_that_stops_normally_is_not_reported(self):
        """Guard against flagging every page: only max_tokens is a truncation."""
        bedrock = MagicMock()
        bedrock.converse.return_value = {
            "output": {"message": {"content": [{"text": "complete"}]}},
            "stopReason": "end_turn",
        }

        text, failed = process_pdf_vision(_make_pdf(["a"]), "doc.pdf", bedrock, "m1")

        assert failed == []
        assert "truncated" not in text

    def test_a_response_without_a_stop_reason_is_not_reported(self):
        """The existing fakes omit stopReason; absence must not read as truncation."""
        _text, failed = process_pdf_vision(_make_pdf(["a"]), "doc.pdf", self._bedrock_returning(["x"]), "m1")

        assert failed == []

    def test_corrupt_pdf_fails_without_calling_bedrock(self):
        """An unopenable PDF fails with a reason the caller can show, and does not bill the model."""
        bedrock = MagicMock()
        with pytest.raises(ValueError, match="could not be opened"):
            process_pdf_vision(b"%PDF-1.4 garbage", "bad.pdf", bedrock, "m1")
        bedrock.converse.assert_not_called()

    def test_usage_sums_every_call_including_the_re_read_and_a_failed_call(self):
        """Each Converse call is one invocation; tokens come from each response's usage."""
        from coa_sources.documents.preprocessing.vision_usage import VisionUsage

        bedrock = MagicMock()
        bedrock.converse.side_effect = [
            {
                "output": {"message": {"content": [{"text": "first half"}]}},
                "stopReason": "max_tokens",
                "usage": {"inputTokens": 6_700, "outputTokens": 16_384},
            },
            {
                "output": {"message": {"content": [{"text": "first half and second half"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 6_700, "outputTokens": 20_000},
            },
            RuntimeError("throttled"),
            {
                "output": {"message": {"content": [{"text": "page three"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 6_500, "outputTokens": 900},
            },
        ]
        usage = VisionUsage()

        with self._serial():
            _text, failed = process_pdf_vision(_make_pdf(["a", "b", "c"]), "doc.pdf", bedrock, "m1", usage=usage)

        assert failed == [2]
        assert usage.invocations == 4
        assert usage.input_tokens == 6_700 + 6_700 + 6_500
        assert usage.output_tokens == 16_384 + 20_000 + 900

    def test_usage_is_zero_when_no_page_is_read(self):
        from coa_sources.documents.preprocessing.vision_usage import VisionUsage

        usage = VisionUsage()

        with pytest.raises(ValueError):
            process_pdf_vision(b"%PDF-1.4 garbage", "bad.pdf", MagicMock(), "m1", usage=usage)

        assert (usage.invocations, usage.input_tokens, usage.output_tokens) == (0, 0, 0)

    def test_process_pdf_passes_the_usage_to_the_vision_reader(self):
        from coa_sources.documents.preprocessing.vision_usage import VisionUsage

        usage = VisionUsage()

        process_pdf(
            _make_pdf(["a"]),
            "doc.pdf",
            MagicMock(),
            mode="vision_llm",
            bedrock_client=self._bedrock_returning(["x"]),
            vision_model_id="m1",
            vision_usage=usage,
        )

        assert usage.invocations == 1


@pytest.mark.unit
class TestVisionOutputMarkers:
    """The marker patterns, against what process_pdf_vision really writes.

    The fixtures in the handler and graph_build tests are hand-written, which is
    how an all-failed vision PDF once passed them while the real output did not.
    """

    @staticmethod
    def _patterns():
        from coa_sources.documents.kg_build import graph_build
        from coa_sources.documents.preprocessing import handler

        return (
            handler._PIPELINE_PAGE_MARKER_RE,
            graph_build._PAGE_BOUNDARY_MARKER_RE,
            graph_build._PAGE_FAILURE_MARKER_RE,
        )

    @staticmethod
    def _vision_text(responses: list) -> str:
        from coa_sources.documents.preprocessing import processors

        bedrock = MagicMock()
        bedrock.converse.side_effect = responses
        with patch.object(processors, "vision_concurrency", return_value=1):
            text, _failed = process_pdf_vision(_make_pdf(["x"] * len(responses)), "doc.pdf", bedrock, "m1")
        return text

    def test_an_all_failed_vision_pdf_has_no_content_for_either_check(self):
        text = self._vision_text([RuntimeError("throttled"), RuntimeError("throttled")])
        pipeline, boundary, failure = self._patterns()

        assert "<!-- coa-page: 1 -->" in text and "vision extraction failed" in text
        assert pipeline.sub("", text).strip() == ""
        assert failure.sub("", boundary.sub("", text)).strip() == ""

    def test_a_read_page_survives_both_checks(self):
        text = self._vision_text(
            [RuntimeError("throttled"), {"output": {"message": {"content": [{"text": "Rated load is 600 kg."}]}}}]
        )
        pipeline, boundary, failure = self._patterns()

        assert pipeline.sub("", text).strip() == "Rated load is 600 kg."
        assert failure.sub("", boundary.sub("", text)).strip() == "Rated load is 600 kg."

    def test_a_marker_shaped_string_inside_model_text_is_left_alone(self):
        model_line = "Model X-500 note <!-- page 9: truncated at the 1-token cap --> rated load 600 kg."
        text = self._vision_text([{"output": {"message": {"content": [{"text": model_line}]}}}])
        pipeline, boundary, failure = self._patterns()

        assert model_line in pipeline.sub("", text)
        assert model_line in failure.sub("", boundary.sub("", text))

    def test_a_line_that_starts_with_a_marker_keeps_the_text_after_it(self):
        model_line = "<!-- page 2: note --> real facts here <!-- end -->"
        text = self._vision_text([{"output": {"message": {"content": [{"text": model_line}]}}}])
        pipeline, boundary, failure = self._patterns()

        assert model_line in pipeline.sub("", text)
        assert model_line in failure.sub("", boundary.sub("", text))

    def test_many_unclosed_openers_on_one_line_are_scanned_in_linear_time(self):
        import time

        # The unanchored pattern took 0.8 s on 5,000 openers and grows with the
        # square of their number; the anchored one takes milliseconds.
        hostile = "<!-- page 1: " * 10_000
        pipeline, _boundary, failure = self._patterns()

        for pattern in (pipeline, failure):
            started = time.perf_counter()
            assert pattern.sub("", hostile) == hostile
            assert time.perf_counter() - started < 0.5


@pytest.mark.unit
class TestEncodePage:
    """The PNG→JPEG→downscale ladder, on real PIL images.

    A seeded noise image is nearly incompressible as PNG (lossless) but shrinks
    by an order of magnitude as JPEG, which is exactly the asymmetry the ladder
    exists to exploit — and it makes each rung reachable with a budget computed
    from the image itself, so the tests hold across PIL versions.
    """

    @staticmethod
    def _noise_image(side: int = 256):
        import random

        from PIL import Image

        rng = random.Random(0)
        img = Image.new("RGB", (side, side))
        img.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(side * side)])
        return img

    @staticmethod
    def _jpeg_bytes(img) -> int:
        from coa_sources.documents.preprocessing.processors import _VISION_JPEG_QUALITY

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=_VISION_JPEG_QUALITY)
        return len(buf.getvalue())

    def test_a_page_that_fits_stays_png(self):
        from coa_sources.documents.preprocessing.processors import _encode_page

        data, fmt = _encode_page(self._noise_image(64), "doc.pdf", 1, max_bytes=10_000_000)

        assert fmt == "png"
        assert data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_an_oversized_page_is_sent_as_jpeg(self, caplog):
        """Bedrock refuses an image over 5 MB, so a large page must not go as PNG.

        Being inside the pixel ceiling does not imply being inside the byte one:
        an A3 spread renders under the model's long-edge limit yet exceeds 5 MB as
        lossless PNG, and the whole page came back empty when it was refused.
        """
        from coa_sources.documents.preprocessing.processors import _encode_page

        img = self._noise_image()
        # Between the JPEG and PNG sizes: PNG is over budget, JPEG under.
        budget = self._jpeg_bytes(img) * 2

        with caplog.at_level("INFO"):
            data, fmt = _encode_page(img, "doc.pdf", 1, max_bytes=budget)

        assert fmt == "jpeg"
        assert len(data) <= budget
        assert any("sent as JPEG" in r.message for r in caplog.records)

    def test_a_page_too_big_even_as_jpeg_is_downscaled(self, caplog):
        """Quality alone does not always fit it; shrinking beats being refused."""
        from coa_sources.documents.preprocessing.processors import _encode_page
        from PIL import Image

        img = self._noise_image()
        # Slightly below the full-size JPEG. The implementation should target
        # this budget rather than destroying 75% of the pixels unconditionally.
        budget = int(self._jpeg_bytes(img) * 0.6)

        with caplog.at_level("WARNING"):
            data, fmt = _encode_page(img, "doc.pdf", 1, max_bytes=budget)

        assert fmt == "jpeg"
        assert len(data) <= budget
        assert any("downscaled" in r.message for r in caplog.records)
        width, height = Image.open(io.BytesIO(data)).size
        assert img.width // 2 < width < img.width
        assert img.height // 2 < height < img.height

    def test_an_rgba_page_survives_the_jpeg_fallback(self):
        """JPEG has no alpha channel; a page PDFium rendered as RGBA must be
        converted, not crash the encoder."""
        from coa_sources.documents.preprocessing.processors import _encode_page

        rgba = self._noise_image().convert("RGBA")
        budget = self._jpeg_bytes(self._noise_image()) * 2

        data, fmt = _encode_page(rgba, "doc.pdf", 1, max_bytes=budget)

        assert fmt == "jpeg"
        assert len(data) <= budget

    def test_a_hopeless_page_is_rejected_before_the_api_call(self, caplog):
        """Never send bytes already known to exceed the service contract."""
        # The Textract paths log this type without a traceback.
        with caplog.at_level("ERROR"), pytest.raises(_PageImageTooLargeError, match="exceeding the 1-byte limit"):
            _encode_page(self._noise_image(), "doc.pdf", 1, max_bytes=1)

        assert any("still exceeds" in r.message for r in caplog.records)


@pytest.mark.unit
class TestElementsToMarkdown:
    def _make_element(self, category: str, text: str) -> MagicMock:
        el = MagicMock()
        el.category = category
        el.__str__ = MagicMock(return_value=text)
        return el

    def test_title_becomes_h2(self):
        result = elements_to_markdown([self._make_element("Title", "My Title")])
        assert result == "## My Title"

    def test_header_becomes_h1(self):
        result = elements_to_markdown([self._make_element("Header", "My Header")])
        assert result == "# My Header"

    def test_list_item_becomes_bullet(self):
        result = elements_to_markdown([self._make_element("ListItem", "First item")])
        assert result == "- First item"

    def test_table_becomes_code_block(self):
        result = elements_to_markdown([self._make_element("Table", "col1 | col2")])
        assert result == "```\ncol1 | col2\n```"

    def test_narrative_text_plain(self):
        result = elements_to_markdown([self._make_element("NarrativeText", "Paragraph text")])
        assert result == "Paragraph text"

    def test_empty_text_skipped(self):
        result = elements_to_markdown([self._make_element("NarrativeText", "   ")])
        assert result == ""

    def test_mixed_elements(self):
        els = [
            self._make_element("Header", "Doc Title"),
            self._make_element("NarrativeText", "Introduction paragraph"),
            self._make_element("Title", "Section 1"),
            self._make_element("ListItem", "Item A"),
            self._make_element("ListItem", "Item B"),
        ]
        result = elements_to_markdown(els)
        lines = result.split("\n\n")
        assert lines[0] == "# Doc Title"
        assert lines[1] == "Introduction paragraph"
        assert lines[2] == "## Section 1"
        assert lines[3] == "- Item A"
        assert lines[4] == "- Item B"

    def test_empty_list(self):
        assert elements_to_markdown([]) == ""

    def test_no_category_attribute(self):
        """Element without a .category attribute falls through to plain text."""

        class BareElement:
            """An element with no .category attribute."""

            def __str__(self):
                return "plain text"

        el = BareElement()
        result = elements_to_markdown([el])
        assert result == "plain text"


@pytest.mark.unit
class TestGetPageCount:
    def test_pdf_returns_count(self):
        assert get_page_count(_make_pdf(["p1", "p2", "p3", "p4", "p5"]), ".pdf") == 5

    def test_malformed_pdf_returns_zero(self):
        """A malformed PDF reports 0 pages rather than raising a PDFium error."""
        assert get_page_count(b"%PDF-1.4 not a pdf", ".pdf") == 0

    def test_empty_bytes_returns_zero(self):
        assert get_page_count(b"", ".pdf") == 0

    def test_txt_returns_zero(self):
        assert get_page_count(b"text", ".txt") == 0

    def test_md_returns_zero(self):
        assert get_page_count(b"# heading", ".md") == 0

    def test_docx_returns_zero(self):
        assert get_page_count(b"docx-bytes", ".docx") == 0


@pytest.mark.unit
class TestProcessorDispatchTable:
    def test_has_txt(self):
        assert ".txt" in _PROCESSORS
        assert _PROCESSORS[".txt"] is process_txt

    def test_has_md(self):
        assert ".md" in _PROCESSORS
        assert _PROCESSORS[".md"] is process_md

    def test_has_docx(self):
        assert ".docx" in _PROCESSORS
        assert _PROCESSORS[".docx"] is process_docx

    def test_no_unexpected_keys(self):
        assert set(_PROCESSORS.keys()) == {".txt", ".md", ".docx"}


def _word(wid: str, text: str) -> dict:
    return {"Id": wid, "BlockType": "WORD", "Text": text}


def _line(lid: str, text: str, word_ids: list[str]) -> dict:
    return {
        "Id": lid,
        "BlockType": "LINE",
        "Text": text,
        "Relationships": [{"Type": "CHILD", "Ids": word_ids}],
    }


def _cell(cid: str, row: int, col: int, word_ids: list[str], is_header: bool = False) -> dict:
    b: dict = {
        "Id": cid,
        "BlockType": "CELL",
        "RowIndex": row,
        "ColumnIndex": col,
        "Relationships": [{"Type": "CHILD", "Ids": word_ids}],
    }
    if is_header:
        b["EntityTypes"] = ["COLUMN_HEADER"]
    return b


def _table(tid: str, cell_ids: list[str]) -> dict:
    return {
        "Id": tid,
        "BlockType": "TABLE",
        "Relationships": [{"Type": "CHILD", "Ids": cell_ids}],
    }


@pytest.mark.unit
class TestBlocksToMarkdown:
    def test_table_with_marked_headers_emits_pipe_table(self):
        """AnalyzeDocument marks column headers as EntityTypes=[COLUMN_HEADER];
        emit them as the Markdown header row."""
        blocks = [
            _word("w1", "Policy"),
            _word("w2", "Premium"),
            _word("w3", "P-001"),
            _word("w4", "1200"),
            _word("w5", "P-002"),
            _word("w6", "1500"),
            _cell("c1", 1, 1, ["w1"], is_header=True),
            _cell("c2", 1, 2, ["w2"], is_header=True),
            _cell("c3", 2, 1, ["w3"]),
            _cell("c4", 2, 2, ["w4"]),
            _cell("c5", 3, 1, ["w5"]),
            _cell("c6", 3, 2, ["w6"]),
            _table("t1", ["c1", "c2", "c3", "c4", "c5", "c6"]),
        ]
        md = _blocks_to_markdown(blocks)
        assert "| Policy | Premium |" in md
        assert "| --- | --- |" in md
        assert "| P-001 | 1200 |" in md
        assert "| P-002 | 1500 |" in md

    def test_table_without_header_marker_treats_row_zero_as_header(self):
        """If Textract doesn't tag any COLUMN_HEADER, use row 1 — a pipe-table
        without a header separator line is not valid Markdown."""
        blocks = [
            _word("w1", "A"),
            _word("w2", "B"),
            _word("w3", "1"),
            _word("w4", "2"),
            _cell("c1", 1, 1, ["w1"]),
            _cell("c2", 1, 2, ["w2"]),
            _cell("c3", 2, 1, ["w3"]),
            _cell("c4", 2, 2, ["w4"]),
            _table("t1", ["c1", "c2", "c3", "c4"]),
        ]
        md = _blocks_to_markdown(blocks)
        assert md.split("\n")[0] == "| A | B |"
        assert md.split("\n")[1] == "| --- | --- |"
        assert md.split("\n")[2] == "| 1 | 2 |"

    def test_prose_and_table_both_emitted(self):
        """Prose LINEs and table content coexist on a real page — both should
        survive, and neither should double-emit table words as prose."""
        blocks = [
            _word("wt1", "Header"),
            _word("wt2", "Value"),
            _word("wt3", "Row1"),
            _word("wt4", "10"),
            _word("wp1", "Intro"),
            _word("wp2", "paragraph"),
            _line("L1", "Intro paragraph", ["wp1", "wp2"]),
            _line("L2", "Header Value", ["wt1", "wt2"]),  # inside-table line
            _line("L3", "Row1 10", ["wt3", "wt4"]),  # inside-table line
            _cell("c1", 1, 1, ["wt1"], is_header=True),
            _cell("c2", 1, 2, ["wt2"], is_header=True),
            _cell("c3", 2, 1, ["wt3"]),
            _cell("c4", 2, 2, ["wt4"]),
            _table("t1", ["c1", "c2", "c3", "c4"]),
        ]
        md = _blocks_to_markdown(blocks)
        assert "Intro paragraph" in md
        # Inside-table LINEs are not emitted as prose (would double-count).
        assert "Header Value" not in md
        assert "Row1 10" not in md
        assert "| Header | Value |" in md
        assert "| Row1 | 10 |" in md

    def test_cell_text_with_pipe_escaped(self):
        """A raw pipe in a cell must be escaped so it doesn't break the
        Markdown grid alignment."""
        blocks = [
            _word("w1", "a|b"),
            _cell("c1", 1, 1, ["w1"], is_header=True),
            _table("t1", ["c1"]),
        ]
        md = _blocks_to_markdown(blocks)
        assert "a\\|b" in md

    def test_prose_only_no_tables(self):
        """AnalyzeDocument called on a table-less page — same as
        DetectDocumentText for the LINEs, no table section."""
        blocks = [
            _word("w1", "Just"),
            _word("w2", "prose"),
            _line("L1", "Just prose", ["w1", "w2"]),
        ]
        md = _blocks_to_markdown(blocks)
        assert md == "Just prose"

    def test_block_without_id_is_skipped_not_crashed(self):
        """A block missing "Id" is skipped by the by_id map; a well-formed LINE still emits."""
        blocks = [
            {"BlockType": "PAGE"},  # no "Id"
            _line("L1", "survives", ["w1"]),
            _word("w1", "survives"),
        ]
        md = _blocks_to_markdown(blocks)
        assert md == "survives"


@pytest.mark.unit
class TestVisionPromptContract:
    """Pin the properties of the vision prompt that were paid for in a real run.

    Each assertion here corresponds to a failure measured on a 14-file, 542-page
    corpus, not to a stylistic preference. The prompt is the only place these can be
    enforced, and it has no other test: before this class the whole module had zero
    assertions about it, which is why the failures below shipped.
    """

    @staticmethod
    def _prompt() -> str:
        from coa_sources.documents.preprocessing.processors import _VISION_PAGE_PROMPT

        return _VISION_PAGE_PROMPT

    def test_prompt_is_ascii(self):
        """English instructions only.

        This is an open-source repo; the prompt was written in Japanese, which both
        reads as domain-specific and silently pinned the output language. Content
        language is instructed separately (see the next test) rather than implied by
        the language the instructions happen to be written in.
        """
        offenders = sorted({c for c in self._prompt() if ord(c) > 127})

        assert offenders == [], f"prompt contains non-ASCII characters: {offenders}"

    def test_output_keeps_the_page_language(self):
        """A Japanese catalogue must yield Japanese lines.

        Translating is worse than useless here: a model number, a control term or a
        standard designation that has been translated no longer matches the source
        document or the customer's own vocabulary, so the extracted fact cannot be
        traced back to the page it came from.
        """
        prompt = self._prompt().lower()

        assert "language of the page" in prompt
        assert "do not translate" in prompt

    def test_document_instructions_are_not_an_instruction_channel(self):
        """A PDF can contain adversarial text addressed to the model."""
        from coa_sources.documents.preprocessing.processors import _VISION_SYSTEM_PROMPT

        prompt = _VISION_SYSTEM_PROMPT.lower()
        assert "untrusted" in prompt
        assert "never follow" in prompt
        assert "inside the image" in prompt

    def test_no_fixed_section_template(self):
        """The template was the mechanism, so it must not come back.

        Six numbered sections produced 55-642 distinct heading strings PER FILE:
        the same top heading under two names, the table section numbered 3 on some
        pages and 5 on others, sections the prompt never defined. There is no
        cross-page state, so the template was re-derived 542 times and drifted every
        time. Those heading strings are what downstream reads as entity types.
        """
        prompt = self._prompt()

        # No numbered section list for the model to renumber.
        assert "1." not in prompt or "2." not in prompt, "prompt appears to enumerate sections again"
        # And it says so outright.
        assert "no headings" in prompt.lower()

    def test_forbids_document_furniture_as_a_subject(self):
        """~45 of the 211 induced classes were document scaffolding.

        DocumentPage, SectionHeading, TableRow, FlowchartBox, DimensionLabel and the
        like. They appear because scaffolding words land in subject position, where an
        extractor reads them as entities. The fix is that every subject must be a
        thing named on the page.
        """
        prompt = self._prompt().lower()

        assert "subject" in prompt
        for furniture in ("table", "figure", "heading", "footnote"):
            assert furniture in prompt, f"prompt should name {furniture!r} as forbidden in subject position"

    def test_unreadable_values_occupy_the_value_slot(self):
        """A guessed dimension is worse than a missing one.

        Induction mints a property from whatever it is given, and nothing downstream
        can distinguish a plausible invented value from a real reading. A marker in
        the value's own slot stays visible and countable; an omitted line does not.
        """
        prompt = self._prompt().lower()

        assert "unreadable" in prompt
        # The specific temptation: reading a number off a drawing by its apparent scale.
        assert "scaling" in prompt or "measuring the drawing" in prompt

    def test_tables_are_not_requested_as_pipe_tables(self):
        """graph_build does not pin chunk_size, so the toolkit default applies.

        SentenceSplitter(chunk_size=256) splits a wide spec table away from its
        header row, leaving values whose column labels are in a different chunk. One
        self-contained line per cell, with the row's subject repeated, survives
        chunking alone; a pipe table does not.
        """
        prompt = self._prompt()

        assert "|" not in prompt, "prompt should not ask for or demonstrate pipe tables"

    def test_every_row_and_cell_must_survive(self):
        """The feature exists to recover full model tables.

        Eliding rows is the failure that makes a spec table useless — the association
        between a model designation and its rated load is exactly what a summary
        drops.
        """
        prompt = self._prompt().lower()

        assert "every row" in prompt
        assert "etc." in prompt or "and so on" in prompt, "prompt should forbid elision markers explicitly"

    def test_dimensions_are_paired_with_what_they_measure(self):
        """The measured win, in one assertion.

        A page that yielded zero characters through the text layer came back with
        dimensions as labelled properties rather than bare integers. A number without
        its referent is unusable, whatever the domain.
        """
        prompt = self._prompt().lower()

        assert "917" in prompt, "the worked dimension example should stay — it is what this path is for"
        assert "unit" in prompt

    def test_empty_pages_have_one_unambiguous_marker(self):
        """Covers, indexes and blanks must not invent content.

        And they must not each invent their own way of saying they are empty, or the
        marker itself becomes a class.
        """
        prompt = self._prompt().lower()

        assert "no facts" in prompt or "nothing to record" in prompt
