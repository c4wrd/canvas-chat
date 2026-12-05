"""Tests for PDF text extraction (pdf_handler / pdf_url_handler)."""

import pymupdf

from canvas_chat.plugins.pdf_handler import PdfFileUploadHandler
from canvas_chat.plugins.pdf_url_handler import PdfUrlHandler


def _make_pdf(pages: list[str]) -> bytes:
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def test_extracts_text_per_page():
    pdf = _make_pdf(["Hello first page", "", "Third page text"])
    text, page_count = PdfFileUploadHandler().extract_text_from_pdf(pdf)

    assert page_count == 3
    assert text == "## Page 1\n\nHello first page\n\n## Page 3\n\nThird page text"


def test_empty_pdf_reports_no_text():
    text, page_count = PdfFileUploadHandler().extract_text_from_pdf(_make_pdf([""]))

    assert page_count == 1
    assert text == "(No text content found in PDF)"


def test_url_handler_extracts_same_text():
    pdf = _make_pdf(["From a URL"])
    text, page_count = PdfUrlHandler()._extract_text_from_pdf(pdf)

    assert page_count == 1
    assert text == "## Page 1\n\nFrom a URL"
