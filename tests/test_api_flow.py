"""The protected HTTP API and public surface of the app. Offline AI; in-memory database."""

import asyncio
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from conftest import REAL_ASYNC_CLIENT
from docx import Document
from openpyxl import load_workbook

from estimation_bot import main

KEY = "k" * 40
SHEET = (Path(__file__).parent / "fixtures" / "two_columns_empty.xlsx").read_bytes()


@pytest.fixture
def api(db, fake_ai, monkeypatch):
    monkeypatch.setattr(main.settings, "api_key", KEY)
    return fake_ai


def _call(method, path, *, key=KEY, headers=None, **kwargs):
    async def call():
        transport = httpx.ASGITransport(app=main.app)
        all_headers = {**({"X-API-Key": key} if key else {}), **(headers or {})}
        async with REAL_ASYNC_CLIENT(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, headers=all_headers, **kwargs)

    return asyncio.run(call())


def test_api_needs_the_configured_key(api):
    body = {"requirements": "Technicians log in with OTP and see their jobs."}
    assert _call("POST", "/estimate", key=None, json=body).status_code == 401
    assert _call("POST", "/estimate", key="wrong" * 10, json=body).status_code == 401
    assert api.requests == []


def test_api_is_disabled_without_a_key(api, monkeypatch):
    monkeypatch.setattr(main.settings, "api_key", "")
    response = _call("POST", "/estimate", json={"requirements": "x"})
    assert response.status_code == 404


def test_docs_and_schema_are_enabled():
    for path in ("/docs", "/openapi.json"):
        assert _call("GET", path, key=None).status_code == 200
    assert _call("GET", "/redoc", key=None).status_code == 404


def test_health_reveals_nothing_about_configuration():
    response = _call("GET", "/health", key=None)
    assert response.json() == {"status": "ok"}
    assert response.headers["x-frame-options"] == "DENY"


def test_text_estimate_is_saved_with_an_idempotency_key(api, db):
    body = {"requirements": "Technicians log in with OTP and see their jobs."}
    first = _call("POST", "/estimate", json=body, headers={"Idempotency-Key": "abc"})
    second = _call("POST", "/estimate", json=body, headers={"Idempotency-Key": "abc"})
    assert first.status_code == 200, first.text
    assert first.json()["estimate_id"] == second.json()["estimate_id"]
    assert first.json()["estimate"]["grand_total_hours"] == 114
    assert db.load_estimate(first.json()["estimate_id"])


def test_word_document_uses_the_same_workflow_as_chat_text(api):
    document = Document()
    document.add_paragraph("Technicians log in with OTP and see their jobs.")
    buffer = BytesIO()
    document.save(buffer)
    response = _call("POST", "/estimate/upload", files={"file": ("spec.docx", buffer.getvalue())})
    assert response.status_code == 200, response.text
    assert response.json()["estimate"]["source"] == "requirements"
    assert response.json()["estimate"]["grand_total_hours"] == 114


def test_sheet_upload_returns_the_completed_sheet(api):
    response = _call("POST", "/estimate/upload", files={"file": ("plan.xlsx", SHEET)})
    assert response.status_code == 200, response.text
    sheet = load_workbook(BytesIO(response.content)).worksheets[0]
    assert sheet["F369"].value == float(response.headers["X-Grand-Total-Hours"])
    assert "plan-completed.xlsx" in response.headers["content-disposition"]
    assert response.headers["X-Sheet-Formulas"] == "verified"


@pytest.mark.parametrize(
    ("name", "content", "status"),
    [
        ("photo.png", b"x", 415),
        ("broken.xlsx", b"not a zip", 422),
        ("empty.txt", b"hi", 422),
    ],
)
def test_bad_uploads_are_refused_before_any_ai_call(api, name, content, status):
    response = _call("POST", "/estimate/upload", files={"file": (name, content)})
    assert response.status_code == status
    assert api.requests == []


def test_oversized_upload_is_refused(api, monkeypatch):
    monkeypatch.setattr(main.settings, "max_upload_mb", 1)
    response = _call("POST", "/estimate/upload", files={"file": ("big.txt", b"a " * 600_000)})
    assert response.status_code == 413
