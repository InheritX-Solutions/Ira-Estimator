"""Expiring download links for completed workbooks.

A link carries a 256-bit random token. Only its SHA-256 hash is stored, so the
database never holds a usable link. Expired files are refused on access and
deleted by a periodic cleanup; estimation records are kept as history.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from .config import settings
from .database import downloads_enabled, save_workbook_download

TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
DOWNLOAD_PATH = "/downloads/"
_PATH_IN_LOG = re.compile(r"(/downloads/)[^\s?\"']+")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def links_available() -> bool:
    return bool(settings.public_base_url) and downloads_enabled()


def safe_filename(filename: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f/\\]+", " ", filename).strip().strip(".") or "estimate"
    if not name.lower().endswith(".xlsx"):
        name += ".xlsx"
    return name[-200:]


def content_disposition(filename: str) -> str:
    """Attachment header with an ASCII fallback and an RFC 5987 UTF-8 name."""
    ascii_name = re.sub(r"[^A-Za-z0-9 ._()-]+", "_", filename) or "estimate.xlsx"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def create_download_link(estimate_id: str, filename: str, content: bytes) -> tuple[str, datetime]:
    """Store the workbook and return its public URL and expiry time."""
    if not links_available():
        raise RuntimeError("Download links need PUBLIC_BASE_URL and database migration 004.")
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(UTC) + timedelta(days=settings.download_link_expiry_days)
    save_workbook_download(
        str(uuid.uuid4()),
        token_hash(token),
        estimate_id,
        safe_filename(filename),
        content,
        expires_at,
    )
    return f"{settings.public_base_url}{DOWNLOAD_PATH}{token}", expires_at


def format_expiry(expires_at: datetime) -> str:
    return expires_at.astimezone(UTC).strftime("%d %b %Y, %H:%M UTC")


class RedactDownloadTokens(logging.Filter):
    """Keep download tokens out of access logs; a logged URL would work as a key."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _PATH_IN_LOG.sub(r"\1<redacted>", item) if isinstance(item, str) else item
                for item in record.args
            )
        if isinstance(record.msg, str) and DOWNLOAD_PATH in record.msg:
            record.msg = _PATH_IN_LOG.sub(r"\1<redacted>", record.msg)
        return True
