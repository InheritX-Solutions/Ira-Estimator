"""Expiring download links for completed sheets.

A link carries a 256-bit random token, so it cannot be guessed and works as a
shareable key: anyone with the link can download the file directly from the
Google Chat card, without signing in. Only the token's SHA-256 hash is stored,
so the database never holds a usable link, and tokens are redacted from logs.
Expired files are refused, and deleted by a periodic cleanup; estimation
history is kept.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from . import database
from .config import settings

TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
DOWNLOAD_PATH = "/downloads/"
VIEW_PATH = "/view/"
_PATH_IN_LOG = re.compile(r"(/(?:downloads|view)/)[^\s?\"']+")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def links_available() -> bool:
    """Links need the public address of this app and the database."""
    return bool(settings.public_base_url) and database.available()


def unavailable_reason() -> str:
    return "set PUBLIC_BASE_URL" if not settings.public_base_url else "configure the database"


XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def media_type(filename: str) -> str:
    return DOCX_MIME if filename.lower().endswith(".docx") else XLSX_MIME


def safe_filename(filename: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f/\\]+", " ", filename).strip().strip(".") or "estimate"
    if not name.lower().endswith((".xlsx", ".docx")):
        name += ".xlsx"
    return name[-200:]


def content_disposition(filename: str) -> str:
    """Attachment header with an ASCII fallback and an RFC 5987 UTF-8 name."""
    ascii_name = re.sub(r"[^A-Za-z0-9 ._()-]+", "_", filename) or "estimate.xlsx"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def _url(token: str) -> str:
    return f"{settings.public_base_url}{DOWNLOAD_PATH}{token}"


def view_url_for(download_url: str) -> str:
    if DOWNLOAD_PATH in download_url:
        return download_url.replace(DOWNLOAD_PATH, VIEW_PATH, 1)
    return ""


def new_download(filename: str, content: bytes, requester_email: str) -> tuple[str, datetime, dict]:
    """A new link: (url, expiry, row values to save with the estimate)."""
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(UTC) + timedelta(days=settings.download_link_expiry_days)
    row = {
        "token_hash": token_hash(token),
        "filename": safe_filename(filename),
        "content": content,
        "size_bytes": len(content),
        "requester_email": requester_email.casefold(),
        "expires_at": expires_at,
    }
    return _url(token), expires_at, row


def relink(estimate_id: str) -> tuple[str, datetime, str] | None:
    """A fresh link (url, expiry, filename) to an estimate's saved file, for a retried job."""
    token = secrets.token_urlsafe(32)
    found = database.rotate_download_token(estimate_id, token_hash(token))
    if found is None:
        return None
    filename, expires_at = found
    return _url(token), expires_at, filename


def format_expiry(expires_at: datetime) -> str:
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at.astimezone(UTC).strftime("%d %b %Y, %H:%M UTC")


class RedactDownloadTokens(logging.Filter):
    """Keep download tokens out of logs; a logged link works as a key."""

    @staticmethod
    def _clean(value: str) -> str:
        return _PATH_IN_LOG.sub(r"\1<redacted>", value)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                self._clean(str(item))
                if not isinstance(item, (int, float))
                and (DOWNLOAD_PATH in str(item) or VIEW_PATH in str(item))
                else item
                for item in record.args
            )
        if isinstance(record.msg, str) and (
            DOWNLOAD_PATH in record.msg or VIEW_PATH in record.msg
        ):
            record.msg = self._clean(record.msg)
        return True
