import asyncio
import time
from io import BytesIO

from estimation_bot.documents import extract


def test_text_and_markdown_extract():
    assert asyncio.run(extract("requirements.md", b"# Scope\nFeature")) == "# Scope\nFeature"


def test_csv_extract():
    assert " | " in asyncio.run(extract("scope.csv", b"Module,Feature\nUsers,Login"))


def test_docx_extracts_paragraphs_and_tables():
    from docx import Document

    document = Document()
    document.add_paragraph("Build the account portal.")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Accounts"
    table.cell(0, 1).text = "Login"
    output = BytesIO()
    document.save(output)
    result = asyncio.run(extract("requirements.docx", output.getvalue()))
    assert "Build the account portal." in result
    assert "Accounts | Login" in result


def test_pdf_extract_enforces_page_limit():
    import pytest
    from pypdf import PdfWriter

    from estimation_bot.documents import _extract_sync

    writer = PdfWriter()
    for _ in range(251):
        writer.add_blank_page(width=72, height=72)
    output = BytesIO()
    writer.write(output)
    with pytest.raises(ValueError, match="250-page processing limit"):
        _extract_sync("requirements.pdf", output.getvalue())


def test_xlsx_context_includes_rows_beyond_old_cell_limit(monkeypatch):
    from openpyxl import Workbook

    from estimation_bot.config import settings
    from estimation_bot.documents import _extract_xlsx

    monkeypatch.setattr(settings, "ai_max_input_chars", 400_000)
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Feature", "Estimated Hours"])
    for row in range(12_001):
        sheet.append([f"Feature {row}", None])
    source = BytesIO()
    workbook.save(source)

    context = _extract_xlsx(source.getvalue())
    assert "S0R12002:" in context
    assert "Remaining populated cells omitted" not in context


def test_xlsx_context_over_limit_fails_without_truncating(monkeypatch):
    import pytest
    from openpyxl import Workbook

    from estimation_bot.config import settings
    from estimation_bot.documents import _extract_xlsx

    monkeypatch.setattr(settings, "ai_max_input_chars", 100)
    workbook = Workbook()
    workbook.active.append(["Feature", "Estimated Hours"])
    workbook.active.append(["First feature", None])
    workbook.active.append(["Final feature", None])
    source = BytesIO()
    workbook.save(source)

    with pytest.raises(ValueError, match="exceeds AI_MAX_INPUT_CHARS.*no AI analysis"):
        _extract_xlsx(source.getvalue())


def test_document_extraction_does_not_block_other_async_work(monkeypatch):
    from estimation_bot import documents

    def simulated_blocking_parse(_filename, _data):
        time.sleep(0.05)
        return "parsed"

    monkeypatch.setattr(documents, "_extract_sync", simulated_blocking_parse)

    async def exercise():
        parse = asyncio.create_task(documents.extract("scope.txt", b"content"))
        await asyncio.sleep(0.005)
        responsive = not parse.done()
        return await parse, responsive

    parsed, responsive = asyncio.run(exercise())
    assert parsed == "parsed"
    assert responsive
