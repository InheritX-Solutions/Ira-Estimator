what"""Deterministic detection and parsing of Ballpark Estimation Word (.docx) documents."""

from __future__ import annotations

import re
from dataclasses import dataclass
from io import BytesIO

from docx import Document

from .documents import validate_office_archive
from .models import Column, trim
from .standards import column_role, key

EFFORTS_HEADING = re.compile(
    r"^(?:ballpark\s+)?efforts?(?:\s+estimation)?\s*:?$",
    re.IGNORECASE,
)
STOP_HEADING = re.compile(
    r"^(?:this quotation is subject to|terms\s*(?:&|and)\s*conditions|notes?|disclaimer)\b",
    re.IGNORECASE,
)
SUBSECTION_MAP = {
    "development": "development",
    "projectsetup": "project_setup",
    "deployment": "deployment",
}
SINGLE_SLOT_MAP = {
    "uiuxdesign": "design",
    "uidesign": "design",
    "design": "design",
    "databasedesign": "database_design",
    "dbdesign": "database_design",
    "projectmanagement": "project_management",
    "pm": "project_management",
    "qualityassurance": "qa",
    "qa": "qa",
    "totalefforts": "total",
    "totaleffort": "total",
    "totalhours": "total",
    "totalhour": "total",
    "grandtotal": "total",
    "grandtotalefforts": "total",
    "grandtotalhours": "total",
    "total": "total",
}
HOURS_PATTERN = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:[-–—]\s*(\d+(?:\.\d+)?))?\s*(?:hrs?|hours?)?",
    re.IGNORECASE,
)


class BallparkLayoutError(ValueError):
    """Raised when a Word document does not contain a Ballpark Efforts section."""


@dataclass
class EffortSlot:
    paragraph_index: int
    section: str
    label: str
    existing_text: str
    existing_range: tuple[int, int] | None


@dataclass
class BallparkLayout:
    efforts_heading_index: int
    slots: list[EffortSlot]
    technologies: list[Column]
    requirements_text: str
    project_name: str


def _parse_range(value: str) -> tuple[int, int] | None:
    text = value.strip()
    if not text:
        return None
    match = HOURS_PATTERN.search(text)
    if not match:
        return None
    low = round(float(match.group(1)))
    high = round(float(match.group(2))) if match.group(2) is not None else low
    if high < low:
        low, high = high, low
    return low, high


def _style_name(paragraph) -> str:
    style = getattr(paragraph, "style", None)
    return (getattr(style, "name", None) or "").strip()


def _project_name(paragraphs: list) -> str:
    for paragraph in paragraphs[:10]:
        text = paragraph.text.strip()
        if not text:
            continue
        style = _style_name(paragraph).casefold()
        if ("title" in style or "heading 1" in style) and not EFFORTS_HEADING.match(text):
            return trim(text, 120)
    return ""


def parse_ballpark(source: bytes) -> BallparkLayout:
    """Parse a Ballpark Estimation .docx; raises BallparkLayoutError if not one."""
    validate_office_archive(source)
    document = Document(BytesIO(source))
    paragraphs = list(document.paragraphs)

    efforts_idx: int | None = None
    for idx, paragraph in enumerate(paragraphs):
        text = paragraph.text.strip()
        if EFFORTS_HEADING.match(text):
            efforts_idx = idx
            break
    if efforts_idx is None:
        raise BallparkLayoutError("Document does not contain an Efforts section.")

    slots: list[EffortSlot] = []
    current_subsection: str | None = None
    tentative_db_slot: EffortSlot | None = None

    for idx in range(efforts_idx + 1, len(paragraphs)):
        paragraph = paragraphs[idx]
        text = paragraph.text.strip()
        if not text:
            continue
        if STOP_HEADING.match(text):
            break
        style = _style_name(paragraph).casefold()
        if "heading 1" in style and slots:
            break

        label, sep, remainder = text.partition(":")
        label_clean = label.strip()
        label_key = key(label_clean)

        if label_key in SUBSECTION_MAP and not remainder.strip():
            current_subsection = SUBSECTION_MAP[label_key]
            tentative_db_slot = None
            continue

        if label_key in SINGLE_SLOT_MAP and sep:
            section = SINGLE_SLOT_MAP[label_key]
            existing = remainder.strip()
            slot = EffortSlot(
                paragraph_index=idx,
                section=section,
                label=label_clean,
                existing_text=existing,
                existing_range=_parse_range(existing),
            )
            slots.append(slot)
            if section == "database_design" and not existing:
                current_subsection = "database_design"
                tentative_db_slot = slot
            else:
                current_subsection = None
                tentative_db_slot = None
            if section == "total":
                break
            continue

        if current_subsection is not None and sep and label_clean:
            if current_subsection == "database_design" and tentative_db_slot is not None:
                slots.remove(tentative_db_slot)
                tentative_db_slot = None
            existing = remainder.strip()
            slots.append(
                EffortSlot(
                    paragraph_index=idx,
                    section=current_subsection,
                    label=label_clean,
                    existing_text=existing,
                    existing_range=_parse_range(existing),
                )
            )

    tech_slots = [
        slot
        for slot in slots
        if slot.section in {"development", "project_setup", "deployment"}
        or (
            slot.section == "database_design"
            and key(slot.label) not in {"databasedesign", "dbdesign"}
        )
    ]
    if not tech_slots or len(slots) < 2:
        raise BallparkLayoutError("Efforts section does not list technologies to estimate.")

    technologies: list[Column] = []
    seen_tech: set[str] = set()
    for slot in tech_slots:
        tech_key = key(slot.label)
        if tech_key and tech_key not in seen_tech:
            seen_tech.add(tech_key)
            technologies.append(Column(slot.label, column_role(slot.label)))

    req_paragraphs = [p.text for p in paragraphs[:efforts_idx] if p.text.strip()]
    table_lines = [
        " | ".join(cell.text.strip() for cell in row.cells)
        for table in document.tables
        for row in table.rows
    ]
    requirements_text = "\n".join(req_paragraphs + table_lines)

    return BallparkLayout(
        efforts_heading_index=efforts_idx,
        slots=slots,
        technologies=technologies,
        requirements_text=requirements_text,
        project_name=_project_name(paragraphs[:efforts_idx]),
    )
