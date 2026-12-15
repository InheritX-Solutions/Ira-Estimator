"""Offline tests for Ballpark Document Estimation (.docx and Google Docs)."""

import asyncio
from io import BytesIO

import pytest
from conftest import constant_answer
from docx import Document
from docx.oxml.ns import qn
from docx.shared import RGBColor
from fastapi.testclient import TestClient

from estimation_bot import downloads, engine, main
from estimation_bot.ballpark_estimator import format_range, to_range
from estimation_bot.ballpark_layout import BallparkLayoutError, parse_ballpark


def _build_sample_prefilled_docx() -> bytes:
    return _build_ballpark_docx(
        dev_react="120-130 hrs",
        dev_sanity="80-90 hrs",
        setup_react="8 hrs",
        setup_sanity="5 hrs",
        deploy_react="8 hrs",
        deploy_sanity="6 hrs",
        design="23-25 hrs",
        db="",
        pm="23-25 hrs",
        qa="34-37 hrs",
        total="307-334 hrs",
    )


def _build_ballpark_docx(
    *,
    dev_react: str = "",
    dev_sanity: str = "",
    setup_react: str = "",
    setup_sanity: str = "",
    deploy_react: str = "",
    deploy_sanity: str = "",
    design: str = "",
    db: str = "",
    pm: str = "",
    qa: str = "",
    total: str = "",
) -> bytes:
    doc = Document()
    doc.add_heading("Planetwise Website", level=1)
    doc.add_paragraph(
        "Build a modern responsive website with React JS and Sanity CMS, including home page, "
        "solutions mega menu, contact form, newsletter subscription, and SEO metadata."
    )
    doc.add_paragraph("Efforts")

    def add_colored_line(label: str, value: str, *, bullet: bool = False):
        p = doc.add_paragraph(style="List Bullet" if bullet else None)
        r_label = p.add_run(f"{label}:" + (f" {value}" if value else " "))
        r_label.bold = True
        r_label.font.color.rgb = RGBColor(0x28, 0x35, 0x92)
        return p

    doc.add_heading("Development :", level=2)
    add_colored_line("React JS", dev_react, bullet=True)
    add_colored_line("Sanity CMS", dev_sanity, bullet=True)

    doc.add_heading("Project Setup :", level=2)
    add_colored_line("React JS", setup_react, bullet=True)
    add_colored_line("Sanity CMS", setup_sanity, bullet=True)

    doc.add_heading("Deployment :", level=2)
    add_colored_line("React JS", deploy_react, bullet=True)
    add_colored_line("Sanity CMS", deploy_sanity, bullet=True)

    add_colored_line("UI/ UX Design", design)
    add_colored_line("Database Design", db)
    add_colored_line("Project Management", pm)
    add_colored_line("Quality Assurance", qa)

    p_total = doc.add_heading(level=2)
    p_total.add_run("Total Efforts:" + (f" {total}" if total else " "))

    doc.add_heading("This quotation is subject to the following terms & conditions :", level=1)
    doc.add_paragraph("Efforts may vary if any changes are made to the features listed.")

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_parse_sample_ballpark_docx():
    source = _build_sample_prefilled_docx()
    layout = parse_ballpark(source)
    assert [c.label for c in layout.technologies] == ["React JS", "Sanity CMS"]
    sections = [s.section for s in layout.slots]
    assert sections == [
        "development",
        "development",
        "project_setup",
        "project_setup",
        "deployment",
        "deployment",
        "design",
        "database_design",
        "project_management",
        "qa",
        "total",
    ]
    assert layout.slots[0].existing_range == (120, 130)
    assert layout.slots[7].existing_range is None  # Database Design is blank
    assert "Efforts" not in layout.requirements_text
    assert "Planetwise" in layout.requirements_text


def test_plain_docx_raises_ballpark_layout_error():
    doc = Document()
    doc.add_paragraph("Build a simple customer portal with login and dashboard.")
    buf = BytesIO()
    doc.save(buf)
    with pytest.raises(BallparkLayoutError):
        parse_ballpark(buf.getvalue())


def test_range_and_formatting_helpers():
    assert to_range(0) == (0, 0)
    assert to_range(8) == (8, 8)
    assert to_range(14) == (14, 14)
    assert to_range(100) == (95, 105)
    assert format_range(0, 0) == ""
    assert format_range(8, 8) == "8 hrs"
    assert format_range(95, 105) == "95-105 hrs"


def test_estimate_ballpark_fills_empty_slots_and_preserves_formatting(fake_ai):
    fake_ai.estimate = constant_answer(20, supporting=6)
    source = _build_ballpark_docx()

    outcome = asyncio.run(engine.estimate_input("", ("Planetwise.docx", source)))
    assert outcome.workbook is not None
    assert outcome.filename == "Planetwise-completed.docx"
    assert outcome.estimate.source == "ballpark"
    assert len(fake_ai.requests) >= 1

    filled = Document(BytesIO(outcome.workbook))
    texts = [p.text for p in filled.paragraphs if p.text.strip()]
    # 3 modules * 20 hrs = 60 hrs per tech -> 57-63 hrs
    assert any("React JS: 57-63 hrs" in t for t in texts)
    assert any("Sanity CMS: 57-63 hrs" in t for t in texts)
    # Setup & Deployment: 6 hrs (<15) -> single value
    assert any("React JS: 6 hrs" in t for t in texts)
    # Database Design: 2 techs * 6 = 12 hrs -> 12 hrs
    assert any("Database Design: 12 hrs" in t for t in texts)
    # Terms preserved
    assert any("Efforts may vary" in t for t in texts)

    # Verify bold & #283592 color preserved on label run
    react_p = next(p for p in filled.paragraphs if "React JS: 57-63 hrs" in p.text)
    first_rpr = react_p._p.findall(qn("w:r"))[0].find(qn("w:rPr"))
    assert first_rpr is not None
    assert first_rpr.find(qn("w:b")) is not None
    color = first_rpr.find(qn("w:color"))
    assert color is not None and color.attrib.get(qn("w:val")) == "283592"


def test_estimate_ballpark_non_applicable_database_design_stays_blank(fake_ai):
    def answer(ids, labels, kinds):
        res = constant_answer(20, supporting=6)(ids, labels, kinds)
        if "database_design" in kinds:
            res["supporting"]["database_design"] = dict.fromkeys(labels, 0)
        return res

    fake_ai.estimate = answer
    source = _build_ballpark_docx()
    outcome = asyncio.run(engine.estimate_input("", ("Planetwise.docx", source)))

    filled = Document(BytesIO(outcome.workbook))
    db_p = next(p for p in filled.paragraphs if "Database Design:" in p.text)
    assert db_p.text.strip() == "Database Design:"


def test_ballpark_skips_prefilled_hours_unless_recalculate(fake_ai):
    # Fully pre-filled ballpark doc makes 0 AI calls when recalculate=False
    full_doc = _build_ballpark_docx(
        dev_react="120-130 hrs",
        dev_sanity="80-90 hrs",
        setup_react="8 hrs",
        setup_sanity="5 hrs",
        deploy_react="8 hrs",
        deploy_sanity="6 hrs",
        design="23-25 hrs",
        db="10 hrs",
        pm="23-25 hrs",
        qa="34-37 hrs",
        total="317-344 hrs",
    )
    outcome = asyncio.run(engine.estimate_input("", ("Full.docx", full_doc), recalculate=False))
    assert len(fake_ai.requests) == 0
    assert outcome.workbook is not None

    # Sample doc (only Database Design is blank) preserves all pre-filled slots
    sample = _build_sample_prefilled_docx()
    fake_ai.estimate = constant_answer(10, supporting=0)
    outcome_sample = asyncio.run(
        engine.estimate_input("", ("Sample.docx", sample), recalculate=False)
    )
    filled_sample = Document(BytesIO(outcome_sample.workbook))
    assert any("React JS: 120-130 hrs" in p.text for p in filled_sample.paragraphs)

    # Now recalculate=True overwrites existing hours
    fake_ai.requests.clear()
    fake_ai.estimate = constant_answer(10, supporting=5)
    outcome_recalc = asyncio.run(
        engine.estimate_input("", ("Sample.docx", sample), recalculate=True)
    )
    assert len(fake_ai.requests) >= 1
    filled = Document(BytesIO(outcome_recalc.workbook))
    assert any("React JS: 28-32 hrs" in p.text for p in filled.paragraphs)


def test_ballpark_partial_recalculation_preserves_existing_dev_hours(fake_ai):
    fake_ai.estimate = constant_answer(20, supporting=6)
    # Dev is already filled; setup/deploy/design/pm/qa/total are empty
    source = _build_ballpark_docx(dev_react="100-110 hrs", dev_sanity="50-60 hrs")
    outcome = asyncio.run(engine.estimate_input("", ("Partial.docx", source), recalculate=False))
    filled = Document(BytesIO(outcome.workbook))
    texts = [p.text for p in filled.paragraphs]
    assert any("React JS: 100-110 hrs" in t for t in texts)
    assert any("Sanity CMS: 50-60 hrs" in t for t in texts)
    assert any("UI/ UX Design:" in t and "hrs" in t for t in texts)
    assert any("Total Efforts:" in t and "hrs" in t for t in texts)


def test_chat_and_download_flow_for_ballpark_google_doc(db, fake_ai, monkeypatch):
    fake_ai.estimate = constant_answer(20, supporting=6)
    source = _build_ballpark_docx()
    sent, updates = [], []

    def send(space, body, *, request_id, thread_name=""):
        sent.append(body)
        return {"name": "spaces/s1/messages/status"}

    monkeypatch.setattr(main, "send_chat_message", send)
    monkeypatch.setattr(main, "update_chat_message_cards", lambda name, body: updates.append(body))
    monkeypatch.setattr(main, "validate_event_token", lambda token: True)
    monkeypatch.setattr(main, "authorize_event", lambda event: True)
    monkeypatch.setattr(downloads.settings, "public_base_url", "https://bot.example.com")
    monkeypatch.setattr(
        main, "fetch_google_link", lambda file_id: ("Planetwise.docx", source, False)
    )

    event = {
        "type": "MESSAGE",
        "message": {
            "name": "spaces/s1/messages/m_doc",
            "text": "Estimate https://docs.google.com/document/d/doc123/edit",
            "argumentText": "Estimate https://docs.google.com/document/d/doc123/edit",
            "thread": {"name": "spaces/s1/threads/t"},
        },
        "space": {"name": "spaces/s1"},
        "user": {"email": "user@example.com", "name": "users/1"},
    }
    resp = asyncio.run(main.google_chat_event(event, authorization="Bearer token"))
    assert resp.status_code == 200
    while (job := db.claim_job(120)) is not None:
        asyncio.run(main._process(job))

    assert len(updates) == 1
    card_str = str(updates[0])
    assert "Completed document" in card_str
    assert "Download completed document" in card_str

    # Extract token and download via HTTP route
    import re

    match = re.search(r"https://bot\.example\.com/downloads/([A-Za-z0-9_-]{43})", card_str)
    assert match is not None
    token = match.group(1)

    client = TestClient(main.app)
    dl = client.get(f"/downloads/{token}")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == downloads.DOCX_MIME
    assert "Planetwise-completed.docx" in dl.headers["content-disposition"]
    parsed = Document(BytesIO(dl.content))
    doc_texts = [p.text for p in parsed.paragraphs]
    assert any("React JS: 57-63 hrs" in t for t in doc_texts)
    total_line = next(t for t in doc_texts if "Total Efforts:" in t)
    total_range = total_line.split(":", 1)[1].strip()
    assert f"Total effort · {total_range}" in card_str
    assert "React JS · 57-63 hrs" in card_str
    assert "Sanity CMS · 57-63 hrs" in card_str


def test_ballpark_total_hours_and_nested_database_design(fake_ai):
    fake_ai.estimate = constant_answer(20, supporting=6)
    doc = Document()
    doc.add_heading("CRM Tool", level=1)
    doc.add_paragraph("Build a custom CRM and calling web application with Python and React.")
    doc.add_paragraph("Efforts")
    doc.add_heading("Development:", level=2)
    doc.add_paragraph("Python:")
    doc.add_paragraph("React:")
    doc.add_heading("Project Setup:", level=2)
    doc.add_paragraph("Python:")
    doc.add_paragraph("React:")
    doc.add_paragraph("Database Design:")
    doc.add_paragraph("Python:")
    doc.add_paragraph("Total Hours:")
    buf = BytesIO()
    doc.save(buf)

    outcome = asyncio.run(engine.estimate_input("", ("CRM.docx", buf.getvalue())))
    assert outcome.workbook is not None
    filled = Document(BytesIO(outcome.workbook))
    texts = [p.text.strip() for p in filled.paragraphs if p.text.strip()]
    assert "Database Design:" in texts
    assert "Python: 6 hrs" in texts
    assert any(t.startswith("Total Hours:") and "hrs" in t for t in texts)


def test_cms_roles_outline_multisheet_and_sparse_ballpark(fake_ai):
    from estimation_bot.models import Column, Module
    from estimation_bot.sheet_estimator import supporting_rows_to_estimate
    from estimation_bot.sheet_layout import SupportRow
    from estimation_bot.standards import column_role, standards_identity

    assert column_role("Sanity CMS") == "web"
    assert column_role("Strapi") == "web"
    assert standards_identity().startswith("2.0.0+")

    # Cross-batch outline includes sub-item names
    project = engine.ProjectInput(
        columns=[Column("Python", "backend")],
        modules=[Module("M1", "Auth", "Login", "", [("Email", ""), ("OTP", "")])],
        supporting_kinds=[],
    )
    ctx = engine._context(project, "", outline=True)
    assert "(Email, OTP)" in ctx

    # Multi-sheet supporting_rows_to_estimate checks all sheets, not just sheet 0
    from types import SimpleNamespace

    s0 = SimpleNamespace(
        support={
            "project_setup": SupportRow(
                "project_setup", 10, "Project Setup", False, existing={2: 8.0}
            )
        }
    )
    s1 = SimpleNamespace(
        support={"project_setup": SupportRow("project_setup", 10, "Project Setup", False)}
    )
    assert "project_setup" in supporting_rows_to_estimate([s0, s1], recalculate=False)

    # Pre-filled dev + sparse requirements (<4 words) still estimates empty supporting slots
    fake_ai.estimate = constant_answer(0, supporting=6)
    doc = Document()
    doc.add_paragraph("CRM")
    doc.add_paragraph("Efforts")
    doc.add_heading("Development:", level=2)
    doc.add_paragraph("Python: 40-50 hrs")
    doc.add_heading("Project Setup:", level=2)
    doc.add_paragraph("Python:")
    doc.add_paragraph("Total Hours:")
    buf = BytesIO()
    doc.save(buf)
    outcome = asyncio.run(engine.estimate_input("", ("Sparse.docx", buf.getvalue())))
    assert outcome.workbook is not None
    filled = Document(BytesIO(outcome.workbook))
    assert any("Python: 6 hrs" in p.text for p in filled.paragraphs)


def test_download_google_file_handles_drive_404_and_all_drives(monkeypatch):
    from types import SimpleNamespace

    from googleapiclient.errors import HttpError

    from estimation_bot import chat, documents

    calls = []

    class FakeFiles:
        def get(self, **kwargs):
            calls.append(kwargs)
            resp = SimpleNamespace(status=404, reason="Not Found")
            raise HttpError(resp, b"File not found")

    monkeypatch.setattr(chat, "service_credentials", lambda scopes: object())
    monkeypatch.setattr(
        "googleapiclient.discovery.build",
        lambda *a, **kw: SimpleNamespace(files=lambda: FakeFiles()),
    )

    with pytest.raises(ValueError, match="shared with the Estimator service account"):
        documents.download_google_file("missing-doc-id")
    assert calls[0]["supportsAllDrives"] is True
