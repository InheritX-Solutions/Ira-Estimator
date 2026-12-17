"""Space-specific historical document discovery and requirements-change hashing."""

from __future__ import annotations

import hashlib
import logging
import re
from io import BytesIO
from pathlib import Path

from . import database
from .analyzer import normalize
from .ballpark_layout import BallparkLayoutError, parse_ballpark
from .chat import service_credentials
from .documents import _extract_sync, google_links
from .sheet_layout import WorkbookLayoutError, parse_workbook

log = logging.getLogger(__name__)

CHAT_APP_MESSAGES_READONLY = "https://www.googleapis.com/auth/chat.app.messages.readonly"
DRIVE_READONLY = "https://www.googleapis.com/auth/drive.readonly"
SUPPORTED_EXTENSIONS = {".txt", ".md", ".pdf", ".docx", ".xlsx", ".csv"}
MAX_SCAN_PAGES = 5
MAX_DRIVE_VERSION_CHECKS = 15


def _is_supported_filename(name: str) -> bool:
    return Path(name).suffix.lower() in SUPPORTED_EXTENSIONS


def _drive_service_and_email():
    from googleapiclient.discovery import build

    creds = service_credentials([DRIVE_READONLY])
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    sa_email = str(getattr(creds, "service_account_email", "") or "").casefold()
    return drive, sa_email


def get_drive_version(file_id: str) -> str:
    """Fetch current Drive file version (best-effort; returns '' on failure)."""
    try:
        from google.auth.exceptions import GoogleAuthError
        from googleapiclient.errors import HttpError
    except ImportError:  # pragma: no cover
        return ""
    try:
        drive, _ = _drive_service_and_email()
        meta = (
            drive.files()
            .get(fileId=file_id, fields="version", supportsAllDrives=True)
            .execute()
        )
        return str(meta.get("version") or "")
    except (HttpError, GoogleAuthError, OSError, RuntimeError, ValueError):
        return ""


def _drive_item_updated(drive, sa_email: str, file_id: str, stored_version: str) -> bool:
    """Return True if a completed Drive file was genuinely modified by a non-bot user."""
    if not stored_version:
        return False
    try:
        meta = (
            drive.files()
            .get(
                fileId=file_id,
                fields="version,lastModifyingUser(emailAddress)",
                supportsAllDrives=True,
            )
            .execute()
        )
        current_version = str(meta.get("version") or "")
        if not current_version or current_version == stored_version:
            return False
        modifier = (
            str((meta.get("lastModifyingUser") or {}).get("emailAddress") or "").casefold()
        )
        return not (sa_email and modifier == sa_email)
    except Exception:  # noqa: BLE001
        return False


def compute_requirements_hash(filename: str, data: bytes) -> str:
    """SHA-256 of requirements content only (ignoring hour values and formatting)."""
    ext = Path(filename).suffix.lower()
    text = ""
    if ext == ".docx":
        try:
            text = parse_ballpark(data).requirements_text
        except BallparkLayoutError:
            text = _extract_sync(filename, data)
    elif ext == ".xlsx":
        from openpyxl import load_workbook

        try:
            wb = load_workbook(BytesIO(data), data_only=False)
            layouts = parse_workbook(wb)
            parts = []
            for layout in layouts:
                parts.append(layout.title)
                parts.extend(layout.metadata)
                for u in layout.units:
                    parts.append(f"{u.section}|{u.module}|{u.description}|{u.items}")
            text = "\n".join(parts)
        except (WorkbookLayoutError, OSError, ValueError):
            text = _extract_sync(filename, data)
    else:
        text = _extract_sync(filename, data)
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def _extract_items_from_message(msg: dict) -> list[dict]:
    items: list[dict] = []
    msg_name = str(msg.get("name") or "")
    seen_drive_in_msg: set[str] = set()

    for att in msg.get("attachment") or []:
        name = str(att.get("contentName") or att.get("name") or "attachment")
        data_ref = att.get("attachmentDataRef") or {}
        drive_ref = att.get("driveDataRef") or {}
        if drive_ref.get("driveFileId"):
            fid = str(drive_ref["driveFileId"])
            seen_drive_in_msg.add(fid)
            items.append(
                {
                    "kind": "drive",
                    "ref": fid,
                    "name": name,
                    "message_name": msg_name,
                }
            )
        elif data_ref.get("resourceName") and _is_supported_filename(name):
            items.append(
                {
                    "kind": "attachment",
                    "ref": str(data_ref["resourceName"]),
                    "name": name,
                    "message_name": msg_name,
                }
            )

    text = str(msg.get("text") or "")
    for url, fid in google_links(text):
        if fid in seen_drive_in_msg:
            continue
        seen_drive_in_msg.add(fid)
        label = "Google Sheet" if "/spreadsheets/" in url else "Google Doc"
        items.append(
            {
                "kind": "drive",
                "ref": fid,
                "name": label,
                "message_name": msg_name,
            }
        )
    return items


def discover_space_documents(space_name: str, *, page_token: str = "") -> dict:
    """List estimable documents in a Google Chat Space, excluding completed ones unless updated."""
    try:
        from google.auth.exceptions import GoogleAuthError
        from googleapiclient.discovery import build
        from googleapiclient.errors import HttpError
    except ImportError:  # pragma: no cover
        return {"items": [], "total_discovered": 0, "excluded_completed": 0, "next_page_token": "", "error": "unavailable"}

    discovered: list[dict] = []
    seen_keys: set[tuple[str, str]] = set()
    next_token = page_token

    try:
        creds = service_credentials([CHAT_APP_MESSAGES_READONLY])
        chat = build("chat", "v1", credentials=creds, cache_discovery=False)
        for _ in range(MAX_SCAN_PAGES):
            kwargs = {
                "parent": space_name,
                "pageSize": 100,
                "orderBy": "createTime desc",
            }
            if next_token:
                kwargs["pageToken"] = next_token
            resp = chat.spaces().messages().list(**kwargs).execute()
            for msg in resp.get("messages") or []:
                for item in _extract_items_from_message(msg):
                    key_tuple = (item["kind"], item["ref"])
                    if key_tuple not in seen_keys:
                        seen_keys.add(key_tuple)
                        discovered.append(item)
            next_token = str(resp.get("nextPageToken") or "")
            if not next_token:
                break
    except HttpError as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        log.warning("Space message discovery failed space=%s status=%s", space_name, status)
        error_kind = "permission_denied" if status in {403, 404} else "unavailable"
        return {
            "items": [],
            "total_discovered": 0,
            "excluded_completed": 0,
            "next_page_token": "",
            "error": error_kind,
        }
    except (OSError, RuntimeError, ValueError, GoogleAuthError) as exc:
        log.warning("Space message discovery error space=%s type=%s", space_name, type(exc).__name__)
        return {
            "items": [],
            "total_discovered": 0,
            "excluded_completed": 0,
            "next_page_token": "",
            "error": "unavailable",
        }

    try:
        database.record_discovered_documents(space_name, discovered)
        tracked = database.list_space_documents_map(space_name)
    except Exception as exc:  # noqa: BLE001
        log.warning("Space document DB sync failed space=%s type=%s", space_name, type(exc).__name__)
        tracked = {}

    available: list[dict] = []
    excluded_completed = 0
    drive_checks = 0
    drive_client = None
    sa_email = ""

    for item in discovered:
        row = tracked.get((item["kind"], item["ref"]))
        if row is None:
            available.append(item)
            continue
        if row["status"] == "completed":
            if item["kind"] == "drive" and drive_checks < MAX_DRIVE_VERSION_CHECKS:
                drive_checks += 1
                if drive_client is None:
                    try:
                        drive_client, sa_email = _drive_service_and_email()
                    except Exception:  # noqa: BLE001
                        drive_client = False
                if drive_client and _drive_item_updated(
                    drive_client, sa_email, item["ref"], row["drive_version"]
                ):
                    available.append({**item, "updated": True})
                    continue
            excluded_completed += 1
            continue
        if row["status"] == "in_progress":
            # Keep active in-progress items out of selectable list unless stale.
            continue
        available.append(item)

    return {
        "items": available,
        "total_discovered": len(discovered),
        "excluded_completed": excluded_completed,
        "next_page_token": next_token,
        "error": "",
    }


def is_discovery_trigger(text: str) -> bool:
    """True when a Space mention has no requirements—just @Ira or a greeting/list prompt."""
    cleaned = re.sub(r"<users/[^>]+>", " ", text, flags=re.IGNORECASE)
    words = re.sub(r"[^\w]+", " ", cleaned.casefold()).split()
    triggers = {
        "",
        "ira",
        "bot",
        "estimator",
        "hi",
        "hello",
        "hey",
        "list",
        "docs",
        "documents",
        "sheets",
        "files",
        "estimate",
        "help",
    }
    return not words or all(word in triggers for word in words)
