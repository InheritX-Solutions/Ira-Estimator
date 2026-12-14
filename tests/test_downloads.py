"""Expiring download links for completed sheets. Uses in-memory SQLite; no network."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from io import BytesIO

import httpx
import pytest
from fastapi import BackgroundTasks
from openpyxl import load_workbook
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from test_sheet_estimator import RAMSDEN, fake_ai  # noqa: F401  (fake AI fixture, autouse)

from estimation_bot import database, downloads, main
from estimation_bot.config import Settings
from estimation_bot.downloads import RedactDownloadTokens, create_download_link, token_hash

BASE = "https://example.ngrok-free.dev"
_REAL_CLIENT = httpx.AsyncClient  # the fake AI fixture replaces httpx.AsyncClient


@pytest.fixture
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    database.Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "_sessions", sessionmaker(engine))
    monkeypatch.setattr(database, "_downloads_enabled", True)
    monkeypatch.setattr(downloads.settings, "public_base_url", BASE)
    monkeypatch.setattr(downloads.settings, "download_link_expiry_days", 7)
    with database._sessions.begin() as session:
        session.add(database.EstimationRecord(id="estimate-1", project_name="P", result_json="{}"))
    return database._sessions


def _token(url):
    assert url.startswith(BASE + "/downloads/")
    return url.rsplit("/", 1)[1]


def _get(path):
    async def call():
        transport = httpx.ASGITransport(app=main.app)
        async with _REAL_CLIENT(transport=transport, base_url="http://test") as client:
            return await client.get(path)

    return asyncio.run(call())


def test_link_stores_only_a_hash_and_expires_after_configured_days(db):
    url, expires = create_download_link("estimate-1", "Plan.xlsx", b"file-bytes")
    token = _token(url)
    assert len(token) == 43
    with db() as session:
        row = session.scalar(select(database.WorkbookDownload))
    assert row.token_hash == token_hash(token) != token
    assert token not in repr(row.__dict__)
    assert timedelta(days=6, hours=23) < expires - datetime.now(UTC) <= timedelta(days=7)


def test_expiry_days_come_from_settings(db, monkeypatch):
    monkeypatch.setattr(downloads.settings, "download_link_expiry_days", 0.5)
    _, expires = create_download_link("estimate-1", "a.xlsx", b"x")
    assert expires - datetime.now(UTC) <= timedelta(hours=12)


def test_download_returns_the_file_with_safe_headers(db):
    url, _ = create_download_link("estimate-1", 'Ramsden "AI"\r\nX: y.xlsx', b"PK-bytes")
    response = _get("/downloads/" + _token(url))
    assert response.status_code == 200
    assert response.content == b"PK-bytes"
    assert response.headers["content-disposition"].startswith("attachment; filename=")
    assert "\r" not in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store, private"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    with db() as session:
        assert session.scalar(select(database.WorkbookDownload)).download_count == 1


@pytest.mark.parametrize("token", ["x" * 43, "short", "a" * 42 + "!"])
def test_unknown_or_malformed_links_get_the_same_404(db, token):
    response = _get("/downloads/" + token)
    assert response.status_code == 404
    assert response.json()["detail"] == "This download link is invalid or has expired."


def test_expired_link_is_refused_before_cleanup_runs(db, monkeypatch):
    monkeypatch.setattr(downloads.settings, "download_link_expiry_days", 0.0001)
    url, _ = create_download_link("estimate-1", "a.xlsx", b"x")
    later = datetime.now(UTC) + timedelta(minutes=1)
    assert database.load_workbook_download(token_hash(_token(url)), later) is None


def test_cleanup_deletes_expired_files_and_keeps_estimate_history(db):
    old, _ = create_download_link("estimate-1", "old.xlsx", b"old")
    create_download_link("estimate-1", "new.xlsx", b"new")
    with db.begin() as session:
        row = session.scalar(
            select(database.WorkbookDownload).where(
                database.WorkbookDownload.token_hash == token_hash(_token(old))
            )
        )
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert database.delete_expired_downloads(datetime.now(UTC)) == 1
    with db() as session:
        names = session.scalars(select(database.WorkbookDownload.filename)).all()
        assert names == ["new.xlsx"]
        assert session.get(database.EstimationRecord, "estimate-1") is not None


def test_tokens_never_reach_the_access_log():
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/downloads/" + "A" * 43 + "?x=1", "1.1", 200),
        None,
    )
    RedactDownloadTokens().filter(record)
    assert "A" * 43 not in record.getMessage()
    assert "/downloads/<redacted>" in record.getMessage()


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"public_base_url": "ftp://x"}, "PUBLIC_BASE_URL"),
        ({"public_base_url": "https://x/?a=1"}, "PUBLIC_BASE_URL"),
        ({"public_base_url": "http://x", "app_env": "production"}, "HTTPS"),
        ({"download_link_expiry_days": 0}, "DOWNLOAD_LINK_EXPIRY_DAYS"),
        ({"download_link_expiry_days": 400}, "DOWNLOAD_LINK_EXPIRY_DAYS"),
    ],
)
def test_invalid_link_settings_are_rejected(values, message):
    with pytest.raises(ValueError, match=message):
        Settings(_env_file=None, **values)


def test_link_settings_defaults_and_trailing_slash():
    settings = Settings(_env_file=None, public_base_url="https://bot.example.com/ ")
    assert settings.public_base_url == "https://bot.example.com"
    assert settings.download_link_expiry_days == 7


def test_chat_without_delegation_replies_with_a_download_button(db, monkeypatch):
    monkeypatch.setattr(main.settings, "google_chat_impersonated_user", "")
    cards = []
    monkeypatch.setattr(main, "download_chat_attachment", lambda _name: RAMSDEN)
    monkeypatch.setattr(main, "load_clarification_session", lambda _id: None)
    monkeypatch.setattr(main, "send_chat_message", lambda *a, **k: {"name": "spaces/s/messages/c"})
    monkeypatch.setattr(main, "update_chat_message_cards", lambda _n, body: cards.append(body))
    monkeypatch.setattr(main, "_persistence_id", lambda *a: "estimate-1")
    monkeypatch.setattr(main, "_set_delivery_status", _async_none)
    monkeypatch.setattr(main, "_persist_result", _async_none)
    for blocked in ("upload_chat_attachment", "send_chat_attachment_message"):
        monkeypatch.setattr(main, blocked, _fail)
    monkeypatch.setattr(main, "validate_event_token", lambda _token: True)
    monkeypatch.setattr(main, "authorize_event", lambda _event: True)
    event = {
        "message": {
            "name": "spaces/s/messages/m",
            "text": "please fill hours in sheet",
            "attachment": [
                {"contentName": "Ramsden.xlsx", "attachmentDataRef": {"resourceName": "m/1"}}
            ],
        },
        "space": {"name": "spaces/s"},
        "user": {"email": "user@example.com"},
    }
    tasks = BackgroundTasks()
    asyncio.run(main.google_chat_event(event, tasks, authorization="Bearer x"))
    asyncio.run(tasks.tasks[0].func(*tasks.tasks[0].args, **tasks.tasks[0].kwargs))
    card = cards[-1]["cardsV2"][0]["card"]
    assert card["header"]["subtitle"].startswith("Sheet ready to download")
    buttons = [
        widget["buttonList"]["buttons"][0]
        for section in card["sections"]
        for widget in section["widgets"]
        if "buttonList" in widget
    ]
    url = buttons[0]["onClick"]["openLink"]["url"]
    response = _get("/downloads/" + _token(url))
    assert response.status_code == 200
    total = load_workbook(BytesIO(response.content)).worksheets[0]["F369"].value
    assert f"{total} hrs" in str(card)
    assert "Link expires" in str(card)


def test_chat_stops_before_ai_when_no_delivery_route(monkeypatch):
    monkeypatch.setattr(main.settings, "google_chat_impersonated_user", "")
    monkeypatch.setattr(main, "links_available", lambda: False)
    cards = []

    async def files(_event):
        return "fill", ("a.xlsx", b"x")

    monkeypatch.setattr(main, "_chat_files", files)
    monkeypatch.setattr(main, "estimate_workbook", _fail)
    monkeypatch.setattr(main, "load_clarification_session", lambda _id: None)
    monkeypatch.setattr(main, "send_chat_message", lambda *a, **k: {"name": "spaces/s/messages/c"})
    monkeypatch.setattr(main, "update_chat_message_cards", lambda _n, body: cards.append(body))
    asyncio.run(
        main._process_google_chat_event(
            {"message": {"name": "spaces/s/messages/m"}, "space": {"name": "spaces/s"}}, "r1"
        )
    )
    assert "PUBLIC_BASE_URL" in str(cards[-1])
    assert "No AI analysis was started" in str(cards[-1])


async def _async_none(*_args, **_kwargs):
    return None


def _fail(*_args, **_kwargs):
    raise AssertionError("must not be called")
