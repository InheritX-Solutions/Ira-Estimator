"""Direct, expiring download links (no sign-in). In-memory database; no network."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import REAL_ASYNC_CLIENT
from sqlalchemy import select, update

from estimation_bot import downloads, main
from estimation_bot.config import Settings
from estimation_bot.downloads import RedactDownloadTokens, new_download, token_hash

BASE = "https://example.ngrok-free.dev"
OWNER = "owner@example.com"


@pytest.fixture
def links(db, monkeypatch):
    monkeypatch.setattr(downloads.settings, "public_base_url", BASE)
    monkeypatch.setattr(downloads.settings, "download_link_expiry_days", 7)
    db.persist("estimate-1", "P", "{}", "google_chat_sheet")

    def make(email=OWNER, filename="Plan.xlsx", content=b"file-bytes"):
        url, expires, row = new_download(filename, content, email)
        with db._sessions.begin() as session:
            session.add(
                db.WorkbookDownload(id=row["token_hash"][:36], estimate_id="estimate-1", **row)
            )
        return url.rsplit("/", 1)[1], expires

    return make


def _get(path):
    async def call():
        transport = httpx.ASGITransport(app=main.app)
        async with REAL_ASYNC_CLIENT(transport=transport, base_url="https://test") as client:
            return await client.get(path)

    return asyncio.run(call())


def test_link_stores_only_a_hash_and_expires_after_configured_days(links, db):
    token, expires = links()
    assert len(token) == 43
    with db._sessions() as session:
        row = session.scalar(select(db.WorkbookDownload))
    assert row.token_hash == token_hash(token) != token
    assert row.requester_email == OWNER
    assert timedelta(days=6.99) < expires - datetime.now(UTC) <= timedelta(days=7)


def test_anyone_with_the_link_downloads_directly_without_signing_in(links, db):
    token, _ = links()
    response = _get(f"/downloads/{token}")
    assert response.status_code == 200
    assert response.content == b"file-bytes"
    assert "set-cookie" not in response.headers
    assert response.headers["cache-control"] == "no-store, private"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "Plan.xlsx" in response.headers["content-disposition"]
    assert _get(f"/downloads/{token}").status_code == 200  # the link can be shared
    with db._sessions() as session:
        assert session.scalar(select(db.WorkbookDownload)).download_count == 2


@pytest.mark.parametrize("token", ["short", "x" * 43, "../../etc/passwd"])
def test_unknown_or_malformed_links_get_the_same_404(links, token):
    response = _get(f"/downloads/{token}")
    assert response.status_code == 404
    assert "/" in token or "invalid or has expired" in response.text


def test_expired_link_is_refused_before_cleanup_runs(links, db):
    token, _ = links()
    with db._sessions.begin() as session:
        session.execute(
            update(db.WorkbookDownload).values(expires_at=datetime.now(UTC) - timedelta(1))
        )
    assert _get(f"/downloads/{token}").status_code == 404


def test_tokens_never_reach_the_access_log():
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/1.1" %d',
        (
            "127.0.0.1",
            "GET",
            "/downloads/" + "A" * 43,
            200,
        ),
        None,
    )
    RedactDownloadTokens().filter(record)
    message = record.getMessage()
    assert "A" * 43 not in message
    url_record = logging.LogRecord(
        "httpx",
        logging.INFO,
        "",
        0,
        "HTTP Request: %s %s",
        ("GET", httpx.URL("https://bot.example.com/downloads/" + "B" * 43)),
        None,
    )
    RedactDownloadTokens().filter(url_record)
    assert "B" * 43 not in url_record.getMessage()


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"public_base_url": "ftp://example.com"}, "PUBLIC_BASE_URL"),
        ({"public_base_url": "https://example.com/?a=1"}, "PUBLIC_BASE_URL"),
        ({"public_base_url": "http://example.com", "app_env": "production"}, "HTTPS"),
        ({"download_link_expiry_days": 0}, "DOWNLOAD_LINK_EXPIRY_DAYS"),
        ({"download_link_expiry_days": 400}, "DOWNLOAD_LINK_EXPIRY_DAYS"),
    ],
)
def test_invalid_link_settings_are_rejected(values, message):
    with pytest.raises(ValueError, match=message):
        Settings(_env_file=None, allowed_workspace_domains="example.com", **values)


def test_link_settings_defaults_and_trailing_slash():
    configured = Settings(_env_file=None, public_base_url="https://bot.example.com/")
    assert configured.public_base_url == "https://bot.example.com"
    assert configured.download_link_expiry_days == 7


def test_links_need_a_public_address_and_the_database(links, monkeypatch):
    assert downloads.links_available()
    monkeypatch.setattr(downloads.settings, "public_base_url", "")
    assert not downloads.links_available()
    assert downloads.unavailable_reason() == "set PUBLIC_BASE_URL"
