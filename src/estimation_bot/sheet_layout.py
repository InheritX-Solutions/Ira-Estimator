"""Deterministic reading of estimate-sheet structure (no AI).

An estimate sheet has a header row naming the Module / Sub-Module / Description
columns, followed by one or more hour columns (one per technology, or a single
Hours column). Below it, module rows start groups of detail rows. Some rows are
standard supporting activities (Project Setup, Database Design, Deployment) and
some carry template formulas (Design, Project Management, QA, totals).

This module finds all of that from the sheet itself, so templates with a
different technology stack, header position, or row order are handled without
code changes. It never writes to the workbook.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from openpyxl.worksheet.worksheet import Worksheet

from .config import settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]

MODULE_HEADERS = {
    "module",
    "modules",
    "modulename",
    "feature",
    "features",
    "featurename",
    "screen",
    "screens",
    "section",
    "component",
    "epic",
    "area",
}
SUB_HEADERS = {
    "submodule",
    "submodules",
    "subfeature",
    "subfeatures",
    "subsection",
    "subscreen",
    "item",
    "items",
    "field",
    "fields",
    "functionality",
    "task",
    "tasks",
}
DESCRIPTION_HEADERS = {
    "description",
    "descriptions",
    "details",
    "detail",
    "featuredescription",
    "requirement",
    "requirements",
    "scope",
    "explanation",
}
HOURS_GROUP_HEADERS = {
    "hours",
    "hour",
    "hrs",
    "effort",
    "efforts",
    "estimate",
    "estimates",
    "estimation",
    "estimatedhours",
    "efforthours",
    "effortinhours",
    "total",
    "totalhours",
    "totaleffort",
}
NON_OUTPUT_HEADERS = {
    "notes",
    "note",
    "clientcomments",
    "comments",
    "comment",
    "remarks",
    "remark",
    "status",
    "priority",
    "owner",
    "assumptions",
    "questions",
    "reference",
    "link",
    "links",
}
# A Module-column label (with no description) that ends the estimate table.
STOP_SECTION_LABELS = {"assumptions", "assumption", "exclusions", "outofscope"}
SUPPORT_LABELS = {
    "project_setup": {"projectsetup", "setup", "projectsetupandconfiguration", "initialsetup"},
    "database_design": {"databasedesign", "dbdesign", "databaseschemadesign", "database"},
    "deployment": {
        "deployment",
        "projectdeployment",
        "deployments",
        "frontenddeployment",
        "backenddeployment",
    },
    "design": {"design", "uiux", "uiuxdesign", "uidesign", "uxdesign", "designing", "uiandux"},
    "project_management": {"projectmanagement", "pm", "management"},
    "qa": {"qualityassurance", "qa", "testing", "qatesting", "qaandtesting"},
    "total": {"total", "totalhours", "grandtotal", "totaleffort", "totalestimate"},
}
FIXED_KINDS = ("project_setup", "database_design", "deployment")
PERCENT_KINDS = ("design", "project_management", "qa")
ROLE_LABELS = {
    "mobile": "mobile app",
    "web": "web frontend",
    "backend": "backend",
    "other": "other",
    "single": "all work (single hours column)",
}
MAX_HEADER_SCAN_ROWS = 80
MAX_OUTPUT_COLUMNS = 20


class WorkbookLayoutError(ValueError):
    """The workbook does not have a recognizable estimate-sheet structure."""


def norm(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", str(value)).strip()


def _resolve_path(path: str) -> Path:
    candidate = Path(path)
    if candidate.is_absolute() or candidate.exists():
        return candidate
    return PROJECT_ROOT / candidate


@lru_cache(maxsize=4)
def _load_standards(path: str) -> dict:
    try:
        data = json.loads(_resolve_path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Sheet standards file could not be read: {path}") from exc
    for key in ("column_role_keywords", "fixed_hours", "percentages"):
        if not isinstance(data.get(key), dict):
            raise RuntimeError(f"Sheet standards file is missing '{key}'.")  # noqa: TRY004
    return data


def sheet_standards() -> dict:
    return _load_standards(settings.sheet_standards_path)


def column_role(label: str) -> str:
    """Classify a technology column header as mobile, backend, web, or other."""
    lowered = label.casefold()
    keywords = sheet_standards()["column_role_keywords"]
    for role in ("mobile", "backend", "web"):
        for keyword in keywords.get(role, []):
            pattern = r"(?<![a-z0-9])" + re.escape(keyword.casefold()) + r"(?![a-z0-9])"
            if re.search(pattern, lowered):
                return role
    return "other"


def support_kind(label: str) -> str | None:
    key = norm(label)
    if not key:
        return None
    for kind, labels in SUPPORT_LABELS.items():
        if key in labels:
            return kind
    if key.startswith("total") and len(key) <= 20:
        return "total"
    return None


@dataclass
class OutputColumn:
    index: int
    letter: str
    label: str
    role: str


@dataclass
class Unit:
    """One estimable group: a module row and its detail rows."""

    id: str
    sheet_index: int
    module: str
    section: str
    first_row: int
    last_row: int
    description: str = ""
    items: list[tuple[str, str]] = field(default_factory=list)
    targets: dict[int, str] = field(default_factory=dict)
    existing: dict[int, float] = field(default_factory=dict)
    formula_columns: set[int] = field(default_factory=set)

    @property
    def source_ref(self) -> str:
        return f"S{self.sheet_index}R{self.first_row}"


@dataclass
class SupportRow:
    kind: str
    row: int
    label: str
    has_description: bool
    targets: dict[int, str] = field(default_factory=dict)
    existing: dict[int, float] = field(default_factory=dict)
    formula_cells: list[str] = field(default_factory=list)

    @property
    def has_formula(self) -> bool:
        return bool(self.formula_cells)


@dataclass
class SheetLayout:
    sheet_index: int
    title: str
    header_row: int
    data_start_row: int
    module_col: int
    sub_col: int | None
    description_col: int | None
    columns: list[OutputColumn]
    total_column: OutputColumn | None
    units: list[Unit]
    support: dict[str, SupportRow]
    formula_rows: list[int]
    metadata: list[str]

    @property
    def single_hours_column(self) -> bool:
        return len(self.columns) == 1 and self.columns[0].role == "single"


def _is_formula(cell) -> bool:
    return cell.data_type == "f" or (isinstance(cell.value, str) and cell.value.startswith("="))


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and re.fullmatch(r"\s*\d+(\.\d+)?\s*", value):
        return float(value)
    return None


class _MergeIndex:
    def __init__(self, ws: Worksheet):
        self.ranges = [(r.min_row, r.min_col, r.max_row, r.max_col) for r in ws.merged_cells.ranges]

    def containing(self, row: int, col: int):
        for item in self.ranges:
            if item[0] <= row <= item[2] and item[1] <= col <= item[3]:
                return item
        return None

    def anchor_value(self, ws: Worksheet, row: int, col: int):
        found = self.containing(row, col)
        if found:
            return ws.cell(found[0], found[1]).value
        return ws.cell(row, col).value

    def in_column(self, col: int, first_row: int, last_row: int):
        """Merged regions covering this column that intersect the row span, top first."""
        hits = [
            item
            for item in self.ranges
            if item[1] <= col <= item[3] and item[0] <= last_row and item[2] >= first_row
        ]
        return sorted(hits)


def _find_header(ws: Worksheet) -> tuple[int, int, int | None, int | None] | None:
    limit = min(ws.max_row, MAX_HEADER_SCAN_ROWS)
    for row in range(1, limit + 1):
        module_col = sub_col = description_col = None
        for col in range(1, min(ws.max_column, 40) + 1):
            key = norm(ws.cell(row, col).value)
            if not key:
                continue
            if key in MODULE_HEADERS and module_col is None:
                module_col = col
            elif key in SUB_HEADERS and sub_col is None:
                sub_col = col
            elif key in DESCRIPTION_HEADERS and description_col is None:
                description_col = col
        if module_col is not None and (sub_col is not None or description_col is not None):
            return row, module_col, sub_col, description_col
    # Flat sheets: one requirement column followed by hour or technology columns.
    for row in range(1, limit + 1):
        cells = [
            (col, text(ws.cell(row, col).value)) for col in range(1, min(ws.max_column, 40) + 1)
        ]
        label_col = next(
            (
                col
                for col, value in cells
                if norm(value) in MODULE_HEADERS | SUB_HEADERS | DESCRIPTION_HEADERS
            ),
            None,
        )
        if label_col is not None and any(
            col > label_col
            and value
            and (norm(value) in HOURS_GROUP_HEADERS or column_role(value) != "other")
            for col, value in cells
        ):
            return row, label_col, None, None
    return None


def _find_output_columns(
    ws: Worksheet, merges: _MergeIndex, header_row: int, first_output_col: int
) -> tuple[list[OutputColumn], OutputColumn | None, int]:
    from openpyxl.utils import get_column_letter

    # A second header row has no module text; otherwise it is already data.
    second_header_row = not any(
        text(ws.cell(header_row + 1, col).value) for col in range(1, first_output_col)
    )
    raw: list[tuple[int, str, str]] = []
    last_col = min(ws.max_column, first_output_col + 30)
    for col in range(first_output_col, last_col + 1):
        top = text(merges.anchor_value(ws, header_row, col))
        below_cell = ws.cell(header_row + 1, col)
        below = "" if _is_formula(below_cell) else text(below_cell.value)
        if not second_header_row or _number(below) is not None:
            below = ""
        # A header merged vertically across both rows (e.g. "Notes") is the same label.
        below_region = merges.containing(header_row + 1, col)
        if below_region and below_region[0] <= header_row:
            below = ""
        raw.append((col, top, below))

    columns: list[OutputColumn] = []
    uses_second_row = False
    unknown: list[int] = []
    for col, top, below in raw:
        top_key, below_key = norm(top), norm(below)
        if top_key in NON_OUTPUT_HEADERS or below_key in NON_OUTPUT_HEADERS:
            continue
        label = ""
        if below and (top_key in HOURS_GROUP_HEADERS or not top_key):
            label, uses_second_row = below, True
        elif top_key in HOURS_GROUP_HEADERS and not below:
            label = "Hours"
        elif top and not below:
            cleaned = re.sub(r"\b(hours?|hrs|effort)\b", "", top, flags=re.IGNORECASE).strip()
            if cleaned and column_role(cleaned) != "other":
                label = top
        if below_key in HOURS_GROUP_HEADERS:
            label = "Hours"
        if not label and top and not below:
            unknown.append(col)
        if label:
            columns.append(
                OutputColumn(
                    col, get_column_letter(col), label, "single" if label == "Hours" else ""
                )
            )
    # An unfamiliar technology header next to a known one is an hour column when
    # nothing but numbers or blanks appears below it.
    known = {column.index for column in columns if column.label != "Hours"}
    for col in unknown if known else []:
        if {col - 1, col + 1} & known and all(
            _is_formula(ws.cell(row, col))
            or text(ws.cell(row, col).value) == ""
            or _number(ws.cell(row, col).value) is not None
            for row in range(header_row + 1, ws.max_row + 1)
        ):
            columns.append(
                OutputColumn(
                    col, get_column_letter(col), text(merges.anchor_value(ws, header_row, col)), ""
                )
            )
            known.add(col)
    columns.sort(key=lambda column: column.index)
    if len(columns) > MAX_OUTPUT_COLUMNS:
        raise WorkbookLayoutError("Too many hour columns were detected in the sheet header.")
    named = [column for column in columns if column.label != "Hours"]
    total_column: OutputColumn | None = None
    if named:
        total_column = next((column for column in columns if column.label == "Hours"), None)
        columns = named
        for column in columns:
            column.role = column_role(column.label)
    seen: dict[str, int] = {}
    for column in columns:
        key = column.label.casefold()
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            column.label = f"{column.label} ({seen[key]})"
    data_start = header_row + (2 if uses_second_row else 1)
    return columns, total_column, data_start


def _cell_targets(
    ws: Worksheet,
    merges: _MergeIndex,
    columns: list[OutputColumn],
    first_row: int,
    last_row: int,
    preferred_row: int,
) -> tuple[dict[int, str], dict[int, float], set[int], list[str]]:
    """Choose the single writable cell per hour column for a row span."""
    from openpyxl.utils import get_column_letter

    targets: dict[int, str] = {}
    existing: dict[int, float] = {}
    formula_columns: set[int] = set()
    formula_cells: list[str] = []
    for column in columns:
        col = column.index
        regions = merges.in_column(col, first_row, last_row)
        if regions:
            anchor_row, anchor_col = regions[0][0], regions[0][1]
        else:
            anchor_row, anchor_col = preferred_row, col
        targets[col] = f"{get_column_letter(anchor_col)}{anchor_row}"
        total = 0.0
        found = False
        for row in range(first_row, last_row + 1):
            region = merges.containing(row, col)
            if region and (region[0], region[1]) != (row, col):
                continue
            cell = ws.cell(row, col)
            if _is_formula(cell):
                formula_columns.add(col)
                formula_cells.append(cell.coordinate)
                continue
            value = _number(cell.value)
            if value is not None:
                total += value
                found = True
        # A placeholder 0 is an unfilled cell, not a human estimate.
        if found and total > 0:
            existing[col] = total
    if len(existing) > 1:
        existing = {
            column.index: existing[column.index]
            for column in columns
            if column.index in existing and column.label != "Hours"
        }
    return targets, existing, formula_columns, formula_cells


def _metadata(ws: Worksheet, header_row: int) -> list[str]:
    lines = []
    for row in range(1, header_row):
        values = [text(ws.cell(row, col).value) for col in range(1, min(ws.max_column, 26) + 1)]
        values = [value for value in values if value]
        if values:
            lines.append(
                ": ".join([values[0], " ".join(values[1:])]) if len(values) > 1 else values[0]
            )
    return lines


def parse_sheet(ws: Worksheet, sheet_index: int, unit_counter: list[int]) -> SheetLayout | None:
    header = _find_header(ws)
    if header is None:
        return None
    header_row, module_col, sub_col, description_col = header
    merges = _MergeIndex(ws)
    label_cols = [col for col in (module_col, sub_col, description_col) if col is not None]
    columns, total_column, data_start = _find_output_columns(
        ws, merges, header_row, max(label_cols) + 1
    )
    if not columns:
        return None

    output_columns = [*columns, *([total_column] if total_column else [])]
    units: list[Unit] = []
    support_candidates: dict[str, list[SupportRow]] = {}
    formula_rows: list[int] = []
    section = ""
    block: dict | None = None

    def close_block() -> None:
        nonlocal block, section
        if block is None:
            return
        current, block = block, None
        items = current["items"]
        description = current["description"]
        sub_text = current["sub"]
        if not description and sub_text and len(sub_text) >= 40:
            description = sub_text
        targets, existing, formula_columns, _ = _cell_targets(
            ws,
            merges,
            output_columns,
            current["row"],
            current["last_row"],
            items[0][2] if items else current["row"],
        )
        if not items and not description and not existing and sub_col is None:
            if description_col is not None:
                section = current["module"] or section
        elif not items and not description and not existing:
            # A label with no details: a section heading or project information row.
            section = current["module"] or sub_text or section
            return
        unit_counter[0] += 1
        units.append(
            Unit(
                id=f"U{unit_counter[0]}",
                sheet_index=sheet_index,
                module=current["module"] or sub_text,
                section=section,
                first_row=current["row"],
                last_row=current["last_row"],
                description=description,
                items=[(name, detail) for name, detail, _ in items],
                targets=targets,
                existing=existing,
                formula_columns=formula_columns,
            )
        )

    for row in range(data_start, ws.max_row + 1):
        module_text = text(ws.cell(row, module_col).value)
        sub_text = text(ws.cell(row, sub_col).value) if sub_col else ""
        description_text = text(ws.cell(row, description_col).value) if description_col else ""
        output_cells = [ws.cell(row, column.index) for column in columns]
        has_formula = any(_is_formula(cell) for cell in output_cells)
        if not (module_text or sub_text or description_text or has_formula):
            if any(_number(cell.value) is not None for cell in output_cells) and block:
                block["last_row"] = row
            continue
        # Detail rows may be called "Design" or "Total"; only formula rows use their label.
        label = module_text or (sub_text if has_formula else "")
        if norm(module_text) in STOP_SECTION_LABELS and not description_text:
            close_block()
            break
        kind = support_kind(label) if label else None
        if has_formula:
            close_block()
            formula_rows.append(row)
            if kind:
                targets, existing, _, formula_cells = _cell_targets(
                    ws, merges, output_columns, row, row, row
                )
                support_candidates.setdefault(kind, []).append(
                    SupportRow(
                        kind, row, label, bool(description_text), targets, existing, formula_cells
                    )
                )
            continue
        if kind:
            close_block()
            targets, existing, _, formula_cells = _cell_targets(
                ws, merges, output_columns, row, row, row
            )
            support_candidates.setdefault(kind, []).append(
                SupportRow(
                    kind, row, label, bool(description_text), targets, existing, formula_cells
                )
            )
            continue
        shares_merge = block is not None and all(
            (region := merges.containing(row, column.index)) and region[0] <= block["last_row"]
            for column in columns
        )
        if module_text and not shares_merge:
            close_block()
            block = {
                "row": row,
                "last_row": row,
                "module": module_text,
                "sub": sub_text,
                "description": description_text,
                "items": [],
            }
            continue
        if block is None:
            block = {
                "row": row,
                "last_row": row,
                "module": "",
                "sub": sub_text,
                "description": description_text,
                "items": [],
            }
            if sub_text and description_text:
                block["module"] = sub_text
                block["sub"] = ""
            continue
        name = module_text or sub_text or description_text[:60]
        block["items"].append((name, description_text or (sub_text if module_text else ""), row))
        block["last_row"] = row
    close_block()

    support: dict[str, SupportRow] = {}
    for kind, candidates in support_candidates.items():
        if kind == "total":
            support[kind] = candidates[-1]
            continue
        with_formula = [item for item in candidates if item.has_formula]
        described = [item for item in candidates if item.has_description]
        support[kind] = (with_formula or described or candidates)[-1]

    return SheetLayout(
        sheet_index=sheet_index,
        title=ws.title,
        header_row=header_row,
        data_start_row=data_start,
        module_col=module_col,
        sub_col=sub_col,
        description_col=description_col,
        columns=columns,
        total_column=total_column,
        units=units,
        support=support,
        formula_rows=formula_rows,
        metadata=_metadata(ws, header_row),
    )


def parse_workbook(workbook) -> list[SheetLayout]:
    """Return the layout of every visible worksheet that looks like an estimate sheet."""
    layouts: list[SheetLayout] = []
    counter = [0]
    for index, ws in enumerate(workbook.worksheets):
        if getattr(ws, "sheet_state", "visible") != "visible":
            continue
        layout = parse_sheet(ws, index, counter)
        if layout is not None and (layout.units or layout.support):
            layouts.append(layout)
    if not layouts:
        raise WorkbookLayoutError(
            "No estimate sheet was found. The sheet needs a header row with a Module column, "
            "a Sub-Module or Description column, and hour columns (one per technology or a "
            "single Hours column) to the right."
        )
    return layouts
