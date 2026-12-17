"""Fail-safe live writers for Google Sheets (v4) and Ballpark Google Docs (v1)."""

from __future__ import annotations

import logging

from .ballpark_layout import EFFORTS_HEADING, SINGLE_SLOT_MAP, STOP_HEADING, SUBSECTION_MAP
from .chat import service_credentials
from .standards import key

log = logging.getLogger(__name__)

SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
DOCS_SCOPE = "https://www.googleapis.com/auth/documents"


def _quote_sheet_title(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def update_google_sheet(
    spreadsheet_id: str,
    cell_writes: dict[tuple[str, str], float | int | str],
) -> tuple[bool, str]:
    """Write filled cell values into an existing Google Sheet; never raises."""
    if not cell_writes:
        return True, ""
    try:
        from google.auth.exceptions import GoogleAuthError
        from googleapiclient.discovery import build
        from googleapiclient.errors import HttpError
    except ImportError:  # pragma: no cover
        return False, "Google Sheets client is unavailable."

    try:
        credentials = service_credentials([SHEETS_SCOPE])
        sheets = build("sheets", "v4", credentials=credentials, cache_discovery=False)
        data = [
            {
                "range": f"{_quote_sheet_title(title)}!{coordinate}",
                "values": [[value]],
            }
            for (title, coordinate), value in cell_writes.items()
        ]
        sheets.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"valueInputOption": "USER_ENTERED", "data": data},
        ).execute()
        return True, ""
    except HttpError as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        log.warning("Live Google Sheet update failed id=%s status=%s", spreadsheet_id, status)
        if status in {403, 404}:
            return (
                False,
                (
                    "Could not update the live Google Sheet (Editor access is required); "
                    "use Download or View preview instead."
                ),
            )
        return False, "Could not update the live Google Sheet; use Download or View preview instead."
    except (OSError, RuntimeError, ValueError, GoogleAuthError) as exc:
        log.warning("Live Google Sheet update error id=%s type=%s", spreadsheet_id, type(exc).__name__)
        return False, "Could not update the live Google Sheet; use Download or View preview instead."


def _paragraph_text_and_styles(paragraph: dict) -> tuple[str, int | None, int | None, dict | None]:
    """Return (text, colon_doc_index, paragraph_end_index, colon_text_style)."""
    elements = paragraph.get("elements") or []
    parts: list[str] = []
    colon_doc_idx: int | None = None
    colon_style: dict | None = None
    last_end: int | None = None
    for elem in elements:
        run = elem.get("textRun")
        if not run:
            continue
        content = str(run.get("content") or "")
        start = elem.get("startIndex")
        end = elem.get("endIndex")
        if isinstance(end, int):
            last_end = end
        if colon_doc_idx is None and ":" in content and isinstance(start, int):
            colon_doc_idx = start + content.index(":")
            colon_style = dict(run.get("textStyle") or {})
        parts.append(content)
    return "".join(parts), colon_doc_idx, last_end, colon_style


def _build_doc_requests(
    doc: dict,
    doc_slots: list[tuple[str, str, str]],
) -> list[dict]:
    """Match (section, label, formatted_value) to Google Doc paragraphs in reverse index order."""
    wanted: dict[tuple[str, str], str] = {
        (section, key(label)): value for section, label, value in doc_slots
    }
    in_efforts = False
    current_subsection: str | None = None
    edits: list[tuple[int, int, str, dict | None]] = []

    for item in (doc.get("body") or {}).get("content") or []:
        paragraph = item.get("paragraph")
        if not paragraph:
            continue
        raw_text, colon_idx, last_end, colon_style = _paragraph_text_and_styles(paragraph)
        text = raw_text.rstrip("\n").strip()
        if not text:
            continue
        if not in_efforts:
            if EFFORTS_HEADING.match(text):
                in_efforts = True
            continue
        if STOP_HEADING.match(text):
            break

        label, sep, remainder = text.partition(":")
        label_clean = label.strip()
        label_key = key(label_clean)

        if label_key in SUBSECTION_MAP and not remainder.strip():
            current_subsection = SUBSECTION_MAP[label_key]
            continue

        if label_key in SINGLE_SLOT_MAP and sep:
            section = SINGLE_SLOT_MAP[label_key]
            if section == "database_design" and not remainder.strip():
                current_subsection = "database_design"
            else:
                current_subsection = None
        elif current_subsection is not None and sep and label_clean:
            section = current_subsection
        else:
            continue

        slot_key = (section, label_key)
        if slot_key in wanted and colon_idx is not None and last_end is not None:
            edit_start = colon_idx + 1
            edit_end = max(edit_start, last_end - 1)  # keep trailing paragraph '\n'
            edits.append((edit_start, edit_end, wanted.pop(slot_key), colon_style))
        if section == "total":
            break

    requests: list[dict] = []
    # Apply from bottom to top so earlier character indices never shift.
    for edit_start, edit_end, value, colon_style in sorted(edits, key=lambda e: e[0], reverse=True):
        if edit_end > edit_start:
            requests.append(
                {
                    "deleteContentRange": {
                        "range": {"startIndex": edit_start, "endIndex": edit_end}
                    }
                }
            )
        inserted = f" {value}" if value else " "
        requests.append(
            {"insertText": {"location": {"index": edit_start}, "text": inserted}}
        )
        if value and colon_style:
            num_part, _, unit_part = value.partition(" ")
            num_end = edit_start + 1 + len(num_part)
            num_style = {
                k: colon_style[k]
                for k in ("bold", "foregroundColor")
                if k in colon_style
            }
            if num_style:
                requests.append(
                    {
                        "updateTextStyle": {
                            "range": {"startIndex": edit_start + 1, "endIndex": num_end},
                            "textStyle": num_style,
                            "fields": ",".join(num_style),
                        }
                    }
                )
            if unit_part:
                unit_end = num_end + 1 + len(unit_part)
                requests.append(
                    {
                        "updateTextStyle": {
                            "range": {"startIndex": num_end, "endIndex": unit_end},
                            "textStyle": {"bold": False},
                            "fields": "bold",
                        }
                    }
                )
    return requests


def update_google_doc_efforts(
    document_id: str,
    doc_slots: list[tuple[str, str, str]],
) -> tuple[bool, str]:
    """Update Efforts values inside an existing Ballpark Google Doc; never raises."""
    if not doc_slots:
        return True, ""
    try:
        from google.auth.exceptions import GoogleAuthError
        from googleapiclient.discovery import build
        from googleapiclient.errors import HttpError
    except ImportError:  # pragma: no cover
        return False, "Google Docs client is unavailable."

    try:
        credentials = service_credentials([DOCS_SCOPE])
        docs = build("docs", "v1", credentials=credentials, cache_discovery=False)
        doc = docs.documents().get(documentId=document_id).execute()
        requests = _build_doc_requests(doc, doc_slots)
        if not requests:
            return False, (
                "Could not match the live Google Doc Efforts layout; "
                "use Download or View preview instead."
            )
        docs.documents().batchUpdate(
            documentId=document_id, body={"requests": requests}
        ).execute()
        return True, ""
    except HttpError as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        log.warning("Live Google Doc update failed id=%s status=%s", document_id, status)
        if status in {403, 404}:
            return (
                False,
                (
                    "Could not update the live Google Doc (Editor access is required); "
                    "use Download or View preview instead."
                ),
            )
        return False, "Could not update the live Google Doc; use Download or View preview instead."
    except (OSError, RuntimeError, ValueError, GoogleAuthError) as exc:
        log.warning("Live Google Doc update error id=%s type=%s", document_id, type(exc).__name__)
        return False, "Could not update the live Google Doc; use Download or View preview instead."
