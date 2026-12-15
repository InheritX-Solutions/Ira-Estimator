"""Text extraction from supported office files and shared Google Drive documents."""

import asyncio
import csv
import io
import re
from collections import defaultdict
from pathlib import Path
from zipfile import BadZipFile, ZipFile

MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 20_000
UNSUPPORTED_XLSX_PARTS = (
    "xl/activex/",
    "xl/activeX/",
    "xl/pivotcache/",
    "xl/pivottables/",
    "xl/slicer",
    "xl/slicercache/",
    "xl/externalLinks/",
)


def validate_office_archive(data: bytes, *, workbook: bool = False) -> None:
    """Bound ZIP expansion and reject XLSX features openpyxl cannot preserve safely."""
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise ValueError("Office file contains too many ZIP members.")
            expanded = sum(item.file_size for item in members)
            compressed = max(sum(item.compress_size for item in members), 1)
            if expanded > MAX_ARCHIVE_BYTES or expanded / compressed > 200:
                raise ValueError("Office file exceeds the safe decompression limit.")
            names = [item.filename.casefold() for item in members]
            if workbook:
                unsupported = [
                    name
                    for name in names
                    if any(part.casefold() in name for part in UNSUPPORTED_XLSX_PARTS)
                ]
                if unsupported:
                    features = ", ".join(sorted({name.split("/")[1] for name in unsupported})[:5])
                    raise ValueError(
                        "Workbook contains features that cannot be preserved safely by this version: "
                        + features
                    )
    except BadZipFile as exc:
        raise ValueError("Office file is not a valid ZIP-based document.") from exc


def _extract_xlsx(data: bytes) -> str:
    from openpyxl import load_workbook

    from .config import settings

    validate_office_archive(data, workbook=True)
    workbook = load_workbook(io.BytesIO(data), data_only=False)
    sections = []
    max_chars = settings.ai_max_input_chars
    total_chars = 0

    def append_section(parts: list[str], value: str) -> None:
        nonlocal total_chars
        total_chars += len(value) + 1
        if total_chars > max_chars:
            raise ValueError(
                f"Workbook content exceeds AI_MAX_INPUT_CHARS ({max_chars}); no AI analysis was requested. "
                "Increase the configured input limit or divide the workbook into smaller, complete workbooks."
            )
        parts.append(value)

    for sheet_index, worksheet in enumerate(workbook.worksheets):
        rows: list[str] = []
        append_section(rows, f"[SHEET S{sheet_index} title={worksheet.title!r}]")
        populated_rows = defaultdict(list)
        for cell in worksheet._cells.values():
            if cell.value is not None:
                populated_rows[cell.row].append(cell)
        for row_no in sorted(populated_rows):
            populated = sorted(populated_rows[row_no], key=lambda cell: cell.column)
            fields = []
            for cell in populated:
                value = str(cell.value).replace("\n", " ").strip()
                fields.append(f"{cell.column_letter}={value!r}")
            append_section(rows, f"S{sheet_index}R{row_no}: " + " | ".join(fields))
        if worksheet.merged_cells.ranges:
            append_section(
                rows,
                "Merged regions: " + ", ".join(str(item) for item in worksheet.merged_cells.ranges),
            )
        sections.append("\n".join(rows))
    return "\n\n".join(sections)


def _extract_sync(filename: str, data: bytes) -> str:
    extension = Path(filename).suffix.lower()
    if extension in {".txt", ".md"}:
        return data.decode("utf-8", errors="replace")
    if extension == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > 250:
            raise ValueError("PDF exceeds the 250-page processing limit.")
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    if extension == ".docx":
        from docx import Document

        validate_office_archive(data)
        document = Document(io.BytesIO(data))
        paragraphs = [paragraph.text for paragraph in document.paragraphs]
        tables = [
            " | ".join(cell.text for cell in row.cells)
            for table in document.tables
            for row in table.rows
        ]
        return "\n".join(paragraphs + tables)
    if extension == ".xlsx":
        return _extract_xlsx(data)
    if extension == ".csv":
        content = data.decode("utf-8", errors="replace")
        return "\n".join(" | ".join(row) for row in csv.reader(io.StringIO(content)))
    raise ValueError(f"Unsupported file type: {extension}")


async def extract(filename: str, data: bytes) -> str:
    """Run CPU-heavy parsing away from the ASGI event loop."""
    return await asyncio.to_thread(_extract_sync, filename, data)


GOOGLE_LINK = re.compile(r"https?://docs\.google\.com/(?:document|spreadsheets)/d/([\w-]+)[^\s<>]*")
MAX_GOOGLE_LINKS = 3
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def google_links(text: str) -> list[tuple[str, str]]:
    """(url, file id) for each Google Docs / Sheets link in the text."""
    links = [(match.group(0), match.group(1)) for match in GOOGLE_LINK.finditer(text)]
    if len(links) > MAX_GOOGLE_LINKS:
        raise ValueError(f"Share at most {MAX_GOOGLE_LINKS} Google document links per request.")
    return links


def fetch_google_link(file_id: str) -> tuple[str, bytes, bool]:
    """Download a linked Google Doc (as .docx) or Sheet (as .xlsx): (name, data, is_sheet)."""
    name, content, mime_type = download_google_file(file_id)
    if mime_type == "text/plain":
        return name, content, False
    if mime_type == DOCX_MIME:
        return (name if name.lower().endswith(".docx") else name + ".docx"), content, False
    if mime_type == XLSX_MIME:
        return (name if name.lower().endswith(".xlsx") else name + ".xlsx"), content, True
    raise ValueError("Links must point to a Google Doc or Google Sheet.")


def download_google_file(file_id: str) -> tuple[str, bytes, str]:
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaIoBaseDownload

    from .chat import service_credentials

    try:
        credentials = service_credentials(["https://www.googleapis.com/auth/drive.readonly"])
        drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
        metadata = (
            drive.files()
            .get(fileId=file_id, fields="name,mimeType", supportsAllDrives=True)
            .execute()
        )
        mime_type = metadata["mimeType"]
        if mime_type == "application/vnd.google-apps.document":
            request = drive.files().export_media(fileId=file_id, mimeType=DOCX_MIME)
            mime_type = DOCX_MIME
        elif mime_type == "application/vnd.google-apps.spreadsheet":
            request = drive.files().export_media(
                fileId=file_id,
                mimeType=XLSX_MIME,
            )
            mime_type = XLSX_MIME
        else:
            request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
        output = io.BytesIO()
        downloader = MediaIoBaseDownload(output, request)
        from .config import settings

        download_limit = settings.max_upload_mb * 1024 * 1024
        done = False
        while not done:
            _, done = downloader.next_chunk()
            if output.tell() > download_limit:
                raise ValueError("Google Drive file exceeds the configured upload limit.")
        return metadata["name"], output.getvalue(), mime_type
    except (OSError, ValueError):
        raise
    except HttpError as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        if status in {403, 404}:
            raise ValueError(
                "Could not access the linked Google Doc or Sheet. "
                "Make sure it is shared with the Estimator service account."
            ) from exc
        from .chat import GoogleChatError

        raise GoogleChatError("Google Drive could not download the linked file.") from exc
    except Exception as exc:
        from .chat import GoogleChatError

        raise GoogleChatError("Google Drive could not download the linked file.") from exc
