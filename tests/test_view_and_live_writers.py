"""Offline tests for View button, /view/{token} previews, and live Sheets/Docs writers."""

import asyncio
import re
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from conftest import constant_answer
from docx import Document
from fastapi.testclient import TestClient
from googleapiclient.errors import HttpError
from openpyxl import Workbook

from estimation_bot import chat, downloads, google_writers, main
from estimation_bot.preview import render_preview_html

SHEET = (Path(__file__).parent / "fixtures" / "two_columns_empty.xlsx").read_bytes()


def test_update_google_sheet_writes_cells_and_handles_403(monkeypatch):
    sent_bodies = []

    class FakeValues:
        def batchUpdate(self, **kwargs):
            sent_bodies.append(kwargs)
            return SimpleNamespace(execute=lambda: {"totalUpdatedCells": 2})

    class FakeSpreadsheets:
        def values(self):
            return FakeValues()

    monkeypatch.setattr(chat, "service_credentials", lambda scopes: object())
    monkeypatch.setattr(
        "googleapiclient.discovery.build",
        lambda *a, **kw: SimpleNamespace(spreadsheets=lambda: FakeSpreadsheets()),
    )

    ok, warning = google_writers.update_google_sheet(
        "sheet-id",
        {("Estimate Sheet", "C5"): 12, ("Bob's Tab", "D6"): ""},
    )
    assert ok is True
    assert warning == ""
    assert sent_bodies[0]["body"]["valueInputOption"] == "USER_ENTERED"
    ranges = {item["range"]: item["values"] for item in sent_bodies[0]["body"]["data"]}
    assert ranges["'Estimate Sheet'!C5"] == [[12]]
    assert ranges["'Bob''s Tab'!D6"] == [[""]]

    class ForbiddenValues:
        def batchUpdate(self, **kwargs):
            resp = SimpleNamespace(status=403, reason="Forbidden")
            raise HttpError(resp, b"Permission denied")

    monkeypatch.setattr(
        "googleapiclient.discovery.build",
        lambda *a, **kw: SimpleNamespace(
            spreadsheets=lambda: SimpleNamespace(values=lambda: ForbiddenValues())
        ),
    )
    ok, warning = google_writers.update_google_sheet("sheet-id", {("Sheet1", "C5"): 10})
    assert ok is False
    assert "Editor access is required" in warning


def test_update_google_doc_efforts_builds_reverse_requests_and_handles_403(monkeypatch):
    def make_para(start: int, text: str, *, bold: bool = False):
        end = start + len(text) + 1
        style = {"bold": bold} if bold else {}
        return {
            "paragraph": {
                "elements": [
                    {
                        "startIndex": start,
                        "endIndex": end,
                        "textRun": {"content": text + "\n", "textStyle": style},
                    }
                ]
            }
        }

    fake_doc = {
        "body": {
            "content": [
                make_para(1, "Overview"),
                make_para(10, "Efforts"),
                make_para(18, "Development :"),
                make_para(32, "React JS: 10 hrs", bold=True),
                make_para(49, "Total Hours:"),
            ]
        }
    }
    captured = []

    class FakeDocs:
        def get(self, **kwargs):
            return SimpleNamespace(execute=lambda: fake_doc)

        def batchUpdate(self, **kwargs):
            captured.append(kwargs["body"]["requests"])
            return SimpleNamespace(execute=dict)

    monkeypatch.setattr(chat, "service_credentials", lambda scopes: object())
    monkeypatch.setattr(
        "googleapiclient.discovery.build",
        lambda *a, **kw: SimpleNamespace(documents=lambda: FakeDocs()),
    )

    ok, warning = google_writers.update_google_doc_efforts(
        "doc-id",
        [("development", "React JS", "57-63 hrs"), ("total", "Total Hours", "57-63 hrs")],
    )
    assert ok is True
    assert warning == ""
    reqs = captured[0]
    # Total Hours (index 60) must be edited before React JS (index 41)
    insert_indices = [r["insertText"]["location"]["index"] for r in reqs if "insertText" in r]
    assert insert_indices == sorted(insert_indices, reverse=True)
    assert any(r.get("deleteContentRange") for r in reqs)

    class ForbiddenDocs:
        def get(self, **kwargs):
            resp = SimpleNamespace(status=403, reason="Forbidden")
            raise HttpError(resp, b"Forbidden")

    monkeypatch.setattr(
        "googleapiclient.discovery.build",
        lambda *a, **kw: SimpleNamespace(documents=lambda: ForbiddenDocs()),
    )
    ok, warning = google_writers.update_google_doc_efforts(
        "doc-id", [("development", "React JS", "10 hrs")]
    )
    assert ok is False
    assert "Editor access is required" in warning


def test_preview_renders_xlsx_and_docx_safely_with_xss_escaping():
    wb = Workbook()
    ws = wb.active
    ws.title = "<img src=x>"
    ws["A1"] = "Module"
    ws["B1"] = "Hours"
    ws["A2"] = "<script>alert(1)</script>"
    ws["B2"] = 12
    ws["B3"] = "=SUM(B2:B2)"
    xlsx_buf = BytesIO()
    wb.save(xlsx_buf)

    html_xlsx = render_preview_html("Plan.xlsx", xlsx_buf.getvalue(), download_href="/downloads/tok")
    assert "<script>alert(1)</script>" not in html_xlsx
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_xlsx
    assert "&lt;img src=x&gt;" in html_xlsx
    assert ">12<" in html_xlsx
    assert 'href="/downloads/tok"' in html_xlsx

    doc = Document()
    doc.add_heading("Project <img src=x onerror=alert(1)>", level=1)
    p = doc.add_paragraph()
    r = p.add_run("React JS: 57-63 hrs")
    r.bold = True
    docx_buf = BytesIO()
    doc.save(docx_buf)

    html_docx = render_preview_html("Doc.docx", docx_buf.getvalue())
    assert "<img src=x" not in html_docx
    assert "&lt;img src=x onerror=alert(1)&gt;" in html_docx
    assert "React JS: 57-63 hrs" in html_docx


def test_chat_view_and_download_for_uploaded_sheet_and_live_links(db, fake_ai, monkeypatch):
    fake_ai.estimate = constant_answer(12, supporting=6)
    sent, updates = [], []

    def send(space, body, *, request_id, thread_name=""):
        sent.append(body)
        return {"name": "spaces/s1/messages/status"}

    monkeypatch.setattr(main, "send_chat_message", send)
    monkeypatch.setattr(main, "update_chat_message_cards", lambda name, body: updates.append(body))
    monkeypatch.setattr(main, "download_chat_attachment", lambda name: SHEET)
    monkeypatch.setattr(main, "validate_event_token", lambda token: True)
    monkeypatch.setattr(main, "authorize_event", lambda event: True)
    monkeypatch.setattr(downloads.settings, "public_base_url", "https://bot.example.com")

    # 1. Uploaded .xlsx -> View button points to /view/<token> and renders HTML
    event_upload = {
        "type": "MESSAGE",
        "message": {
            "name": "spaces/s1/messages/m_upload",
            "text": "Estimate this sheet",
            "argumentText": "Estimate this sheet",
            "thread": {"name": "spaces/s1/threads/t"},
            "attachment": [
                {"contentName": "Plan.xlsx", "attachmentDataRef": {"resourceName": "media/1"}}
            ],
        },
        "space": {"name": "spaces/s1"},
        "user": {"email": "user@example.com", "name": "users/1"},
    }
    assert asyncio.run(main.google_chat_event(event_upload, authorization="Bearer t")).status_code == 200
    while (job := db.claim_job(120)) is not None:
        asyncio.run(main._process(job))

    card_str = str(updates[-1])
    assert "Download completed sheet" in card_str
    assert "View sheet" in card_str
    m = re.search(r"https://bot\.example\.com/view/([A-Za-z0-9_-]{43})", card_str)
    assert m is not None
    token = m.group(1)

    client = TestClient(main.app)
    view_resp = client.get(f"/view/{token}")
    assert view_resp.status_code == 200
    assert "text/html" in view_resp.headers["content-type"]
    assert "default-src 'none'" in view_resp.headers["content-security-policy"]
    assert "Plan-completed.xlsx" in view_resp.text

    # 2. Google Sheet link with live write succeeding -> View button points to Google Sheet
    monkeypatch.setattr(main, "fetch_google_link", lambda fid: ("Plan.xlsx", SHEET, True))
    monkeypatch.setattr(main, "update_google_sheet", lambda sid, writes: (True, ""))
    event_gsheet = {
        "type": "MESSAGE",
        "message": {
            "name": "spaces/s1/messages/m_gsheet",
            "text": "https://docs.google.com/spreadsheets/d/sheet123/edit",
            "argumentText": "https://docs.google.com/spreadsheets/d/sheet123/edit",
            "thread": {"name": "spaces/s1/threads/t"},
        },
        "space": {"name": "spaces/s1"},
        "user": {"email": "user@example.com", "name": "users/1"},
    }
    assert asyncio.run(main.google_chat_event(event_gsheet, authorization="Bearer t")).status_code == 200
    while (job := db.claim_job(120)) is not None:
        asyncio.run(main._process(job))

    card_gsheet = str(updates[-1])
    assert "https://docs.google.com/spreadsheets/d/sheet123/edit" in card_gsheet
    assert "https://bot.example.com/downloads/" in card_gsheet

    # 3. Google Sheet link with 403 write failure -> Download still works, View falls back to /view/<token>
    monkeypatch.setattr(
        main,
        "update_google_sheet",
        lambda sid, writes: (False, "Editor access is required."),
    )
    event_gsheet_403 = {
        "type": "MESSAGE",
        "message": {
            "name": "spaces/s1/messages/m_gsheet_403",
            "text": "https://docs.google.com/spreadsheets/d/sheet403/edit",
            "argumentText": "https://docs.google.com/spreadsheets/d/sheet403/edit",
            "thread": {"name": "spaces/s1/threads/t"},
        },
        "space": {"name": "spaces/s1"},
        "user": {"email": "user@example.com", "name": "users/1"},
    }
    assert asyncio.run(main.google_chat_event(event_gsheet_403, authorization="Bearer t")).status_code == 200
    while (job := db.claim_job(120)) is not None:
        asyncio.run(main._process(job))

    card_403 = str(updates[-1])
    assert "https://bot.example.com/downloads/" in card_403
    assert "https://bot.example.com/view/" in card_403
    assert "Editor access is required." in card_403
