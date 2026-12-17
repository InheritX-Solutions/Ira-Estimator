"""Offline tests for Space Document Discovery, Selection, Tracking, and Security."""

import asyncio
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from conftest import constant_answer
from docx import Document
from googleapiclient.errors import HttpError
from openpyxl import Workbook

from estimation_bot import database, downloads, main, space_discovery
from estimation_bot.chat_cards import space_files_card

SHEET = (Path(__file__).parent / "fixtures" / "two_columns_empty.xlsx").read_bytes()


def test_discovery_disabled_by_default_keeps_existing_welcome_behavior(db, monkeypatch):
    monkeypatch.setattr(main, "validate_event_token", lambda token: True)
    monkeypatch.setattr(main, "authorize_event", lambda event: True)
    monkeypatch.setattr(main.settings, "space_document_discovery_enabled", False)

    event = {
        "type": "MESSAGE",
        "space": {"name": "spaces/s1", "type": "SPACE"},
        "user": {"email": "u@example.com"},
        "message": {"name": "spaces/s1/messages/m1", "text": "@Ira hi", "argumentText": "hi"},
    }
    resp = asyncio.run(main.google_chat_event(event, authorization="Bearer t"))
    assert "Welcome to Ira" in str(resp)


def test_space_lifecycle_added_and_removed(db, monkeypatch):
    monkeypatch.setattr(main, "validate_event_token", lambda token: True)
    monkeypatch.setattr(main, "authorize_event", lambda event: True)

    added = {
        "type": "ADDED_TO_SPACE",
        "space": {"name": "spaces/s_life", "displayName": "Engineering", "type": "SPACE"},
        "user": {"email": "u@example.com"},
    }
    resp = asyncio.run(main.google_chat_event(added, authorization="Bearer t"))
    assert "Welcome to Ira" in str(resp)
    assert database.space_discovery_allowed("spaces/s_life") is True

    removed = {
        "type": "REMOVED_FROM_SPACE",
        "space": {"name": "spaces/s_life", "type": "SPACE"},
        "user": {"email": "u@example.com"},
    }
    resp_rm = asyncio.run(main.google_chat_event(removed, authorization="Bearer t"))
    assert resp_rm.status_code == 200
    assert database.space_discovery_allowed("spaces/s_life") is False


def test_discover_space_documents_pagination_exclusion_and_drive_updates(db, monkeypatch):
    pages = {
        "": {
            "messages": [
                {
                    "name": "spaces/s1/messages/m1",
                    "text": "See https://docs.google.com/spreadsheets/d/sheetA/edit",
                    "attachment": [
                        {"contentName": "logo.png", "attachmentDataRef": {"resourceName": "spaces/s1/messages/m1/attachments/a0"}},
                        {"contentName": "Scope.xlsx", "attachmentDataRef": {"resourceName": "spaces/s1/messages/m1/attachments/a1"}},
                    ],
                }
            ],
            "nextPageToken": "page2",
        },
        "page2": {
            "messages": [
                {
                    "name": "spaces/s1/messages/m2",
                    "text": "",
                    "attachment": [
                        {"contentName": "Ballpark.docx", "driveDataRef": {"driveFileId": "docB"}},
                    ],
                }
            ],
            "nextPageToken": "",
        },
    }

    class FakeMessages:
        def list(self, **kwargs):
            tok = kwargs.get("pageToken", "")
            return SimpleNamespace(execute=lambda: pages[tok])

    class FakeChat:
        def spaces(self):
            return SimpleNamespace(messages=lambda: FakeMessages())

    drive_meta = {
        "sheetA": {"version": "5", "lastModifyingUser": {"emailAddress": "bot@sa.iam.gserviceaccount.com"}},
        "docB": {"version": "9", "lastModifyingUser": {"emailAddress": "human@example.com"}},
    }

    class FakeDriveFiles:
        def get(self, **kwargs):
            return SimpleNamespace(execute=lambda: drive_meta[kwargs["fileId"]])

    monkeypatch.setattr(
        space_discovery,
        "service_credentials",
        lambda scopes: SimpleNamespace(service_account_email="bot@sa.iam.gserviceaccount.com"),
    )
    monkeypatch.setattr(
        "googleapiclient.discovery.build",
        lambda service, ver, **kw: FakeChat()
        if service == "chat"
        else SimpleNamespace(files=lambda: FakeDriveFiles()),
    )

    # First discovery: all 3 supported items (Scope.xlsx, sheetA, docB); logo.png filtered out
    res1 = space_discovery.discover_space_documents("spaces/s1")
    assert res1["error"] == ""
    assert len(res1["items"]) == 3
    assert all(item["name"] != "logo.png" for item in res1["items"])

    # Mark sheetA completed at v5 (bot edit), docB completed at v4 (now v9 by human), Scope.xlsx failed
    database.update_space_document_result(
        "spaces/s1", "drive", "sheetA", filename="Google Sheet", status="completed", drive_version="5"
    )
    database.update_space_document_result(
        "spaces/s1", "drive", "docB", filename="Ballpark.docx", status="completed", drive_version="4"
    )
    database.update_space_document_result(
        "spaces/s1", "attachment", "spaces/s1/messages/m1/attachments/a1", filename="Scope.xlsx", status="failed"
    )

    res2 = space_discovery.discover_space_documents("spaces/s1")
    refs = {(i["kind"], i["ref"]): i for i in res2["items"]}
    assert ("drive", "sheetA") not in refs  # Completed & unchanged
    assert res2["excluded_completed"] == 1
    assert ("attachment", "spaces/s1/messages/m1/attachments/a1") in refs  # Failed remains available
    assert ("drive", "docB") in refs and refs[("drive", "docB")].get("updated") is True

    # Space isolation: spaces/s2 does not see spaces/s1 items
    assert database.list_space_documents_map("spaces/s2") == {}


def test_discover_handles_403_permission_denied_and_cards(monkeypatch):
    class ForbiddenMessages:
        def list(self, **kwargs):
            resp = SimpleNamespace(status=403, reason="Forbidden")
            raise HttpError(resp, b"Permission denied")

    monkeypatch.setattr(space_discovery, "service_credentials", lambda scopes: object())
    monkeypatch.setattr(
        "googleapiclient.discovery.build",
        lambda *a, **kw: SimpleNamespace(
            spaces=lambda: SimpleNamespace(messages=lambda: ForbiddenMessages())
        ),
    )

    res = space_discovery.discover_space_documents("spaces/s1")
    assert res["error"] == "permission_denied"
    card = space_files_card(res["items"], space_name="spaces/s1", error=res["error"])
    assert "administrator approval" in str(card)

    # All-estimated friendly card + pagination buttons
    all_done = space_files_card([], space_name="spaces/s1", excluded_completed=4)
    assert "All 4 supported document(s)" in str(all_done)

    many = [{"kind": "drive", "ref": f"id{i}", "name": f"Doc {i}"} for i in range(7)]
    page0 = space_files_card(many, space_name="spaces/s1", page=0, next_page_token="tok2")
    assert "Page 1 of 2" in str(page0)
    assert "Next" in str(page0)
    page1 = space_files_card(many, space_name="spaces/s1", page=1, next_page_token="tok2")
    assert "Page 2 of 2" in str(page1)
    assert "Previous" in str(page1)
    assert "Load older" in str(page1)


def test_requirements_hash_ignores_hours_and_formatting():
    wb1 = Workbook()
    ws1 = wb1.active
    ws1.append(["Module", "Description", "React"])
    ws1.append(["Auth", "Login screen", None])
    b1 = BytesIO()
    wb1.save(b1)

    wb2 = Workbook()
    ws2 = wb2.active
    ws2.append(["Module", "Description", "React"])
    ws2.append(["Auth", "Login screen", 16])  # Only hours filled
    b2 = BytesIO()
    wb2.save(b2)

    assert space_discovery.compute_requirements_hash("a.xlsx", b1.getvalue()) == (
        space_discovery.compute_requirements_hash("a.xlsx", b2.getvalue())
    )

    d1 = Document()
    d1.add_paragraph("Build a portal.")
    d1.add_paragraph("Efforts")
    d1.add_heading("Development:", level=2)
    d1.add_paragraph("React: ")
    d1.add_paragraph("Total Hours: ")
    db1 = BytesIO()
    d1.save(db1)

    d2 = Document()
    d2.add_paragraph("Build a portal.")
    d2.add_paragraph("Efforts")
    d2.add_heading("Development:", level=2)
    d2.add_paragraph("React: 20 hrs")
    d2.add_paragraph("Total Hours: 20 hrs")
    db2 = BytesIO()
    d2.save(db2)

    assert space_discovery.compute_requirements_hash("b.docx", db1.getvalue()) == (
        space_discovery.compute_requirements_hash("b.docx", db2.getvalue())
    )


def test_card_clicked_security_stale_lock_and_end_to_end(db, fake_ai, monkeypatch):
    fake_ai.estimate = constant_answer(10, supporting=4)
    sent, updates = [], []

    def send(space, body, *, request_id, thread_name=""):
        sent.append(body)
        return {"name": "spaces/s1/messages/status"}

    monkeypatch.setattr(main, "send_chat_message", send)
    monkeypatch.setattr(main, "update_chat_message_cards", lambda name, body: updates.append(body))
    monkeypatch.setattr(main, "validate_event_token", lambda token: True)
    monkeypatch.setattr(main, "authorize_event", lambda event: True)
    monkeypatch.setattr(main.settings, "space_document_discovery_enabled", True)
    monkeypatch.setattr(downloads.settings, "public_base_url", "https://bot.example.com")
    monkeypatch.setattr(
        main,
        "download_chat_attachment",
        lambda res: SHEET,
    )

    database.upsert_chat_space("spaces/s1", space_type="SPACE", is_member=True)
    res_ref = "spaces/s1/messages/m9/attachments/a9"
    database.record_discovered_documents(
        "spaces/s1", [{"kind": "attachment", "ref": res_ref, "name": "Plan.xlsx"}]
    )

    # 1. Cross-space tampering rejected
    forged = {
        "type": "CARD_CLICKED",
        "space": {"name": "spaces/s2", "type": "SPACE"},
        "user": {"email": "u@example.com"},
        "action": {
            "actionMethodName": "select_space_file",
            "parameters": [
                {"key": "space_name", "value": "spaces/s1"},
                {"key": "kind", "value": "attachment"},
                {"key": "ref", "value": res_ref},
                {"key": "name", "value": "Plan.xlsx"},
            ],
        },
    }
    resp_forged = asyncio.run(main.google_chat_event(forged, authorization="Bearer t"))
    assert "does not match the current space" in str(resp_forged)

    # 2. Valid click claims atomically; duplicate concurrent click blocked
    click = {
        "type": "CARD_CLICKED",
        "space": {"name": "spaces/s1", "type": "SPACE"},
        "user": {"email": "u@example.com"},
        "message": {"thread": {"name": "spaces/s1/threads/t1"}},
        "action": {
            "actionMethodName": "select_space_file",
            "parameters": [
                {"key": "space_name", "value": "spaces/s1"},
                {"key": "kind", "value": "attachment"},
                {"key": "ref", "value": res_ref},
                {"key": "name", "value": "Plan.xlsx"},
            ],
        },
    }
    assert asyncio.run(main.google_chat_event(click, authorization="Bearer t")).status_code == 200
    dup = asyncio.run(main.google_chat_event(click, authorization="Bearer t"))
    assert "already estimating" in str(dup)

    # 3. Worker completes job and marks space_documents as completed
    while (job := db.claim_job(120)) is not None:
        asyncio.run(main._process(job))

    assert "Completed sheet" in str(updates[-1])
    row = database.get_space_document("spaces/s1", "attachment", res_ref)
    assert row is not None and row["status"] == "completed"

    # 4. Stale in_progress recovery: simulate stale >15m lock with no active job
    with db._sessions.begin() as s:
        doc = s.get(db.SpaceDocument, ("spaces/s1", "attachment", res_ref))
        doc.status = "in_progress"
        doc.active_job_id = "missing-job"
        doc.updated_at = datetime.now(UTC) - timedelta(minutes=20)

    status = database.claim_space_document_job(
        "spaces/s1",
        "attachment",
        res_ref,
        key="reclaim-key",
        payload={},
        requester_email="u@example.com",
        thread_name="",
    )
    assert status == "created"


def test_unauthorized_click_exhausted_attempts_and_formatting_reuse(db, fake_ai, monkeypatch):
    import pytest
    from fastapi import HTTPException

    fake_ai.estimate = constant_answer(10, supporting=4)
    monkeypatch.setattr(main, "send_chat_message", lambda *a, **kw: {"name": "spaces/s1/messages/st"})
    monkeypatch.setattr(main, "update_chat_message_cards", lambda *a, **kw: None)
    monkeypatch.setattr(main, "validate_event_token", lambda token: True)
    monkeypatch.setattr(main.settings, "space_document_discovery_enabled", True)
    monkeypatch.setattr(downloads.settings, "public_base_url", "https://bot.example.com")
    monkeypatch.setattr(main, "fetch_google_link", lambda fid: ("Plan.xlsx", SHEET, True))
    monkeypatch.setattr(space_discovery, "get_drive_version", lambda fid: "2")

    database.upsert_chat_space("spaces/s1", space_type="SPACE", is_member=True)
    database.record_discovered_documents(
        "spaces/s1", [{"kind": "drive", "ref": "driveDoc1", "name": "Plan.xlsx"}]
    )

    # 1. Unauthorized requester on CARD_CLICKED -> 403
    monkeypatch.setattr(main, "authorize_event", lambda event: False)
    click = {
        "type": "CARD_CLICKED",
        "space": {"name": "spaces/s1", "type": "SPACE"},
        "user": {"email": "outsider@other.com"},
        "action": {
            "actionMethodName": "select_space_file",
            "parameters": [
                {"key": "space_name", "value": "spaces/s1"},
                {"key": "kind", "value": "drive"},
                {"key": "ref", "value": "driveDoc1"},
                {"key": "name", "value": "Plan.xlsx"},
            ],
        },
    }
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main.google_chat_event(click, authorization="Bearer t"))
    assert exc.value.status_code == 403

    # 2. Authorized click -> completes with 1 AI call
    monkeypatch.setattr(main, "authorize_event", lambda event: True)
    click["user"] = {"email": "u@example.com"}
    assert asyncio.run(main.google_chat_event(click, authorization="Bearer t")).status_code == 200
    while (job := db.claim_job(120)) is not None:
        asyncio.run(main._process(job))
    assert len(fake_ai.requests) == 1

    # 3. Simulated human formatting-only edit (same requirements_hash) -> 0 additional AI calls
    fake_ai.requests.clear()
    assert asyncio.run(main.google_chat_event(click, authorization="Bearer t")).status_code == 200
    while (job := db.claim_job(120)) is not None:
        asyncio.run(main._process(job))
    assert len(fake_ai.requests) == 0

    # 4. Exhausted attempts resets space_documents status to 'failed'
    exhausted_job = {
        "id": "job-ex",
        "key": "k-ex",
        "attempts": 4,
        "max_attempts": 3,
        "space_name": "spaces/s1",
        "thread_name": "",
        "status_message": "",
        "payload": {
            "_selected_source": {
                "space_name": "spaces/s1",
                "kind": "drive",
                "ref": "driveDoc1",
                "name": "Plan.xlsx",
            }
        },
    }
    asyncio.run(main._process(exhausted_job))
    row = database.get_space_document("spaces/s1", "drive", "driveDoc1")
    assert row is not None and row["status"] == "failed"
