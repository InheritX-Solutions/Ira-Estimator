"""Header-driven XLSX filling with conservative matching and workbook total checks."""

import hashlib
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from io import BytesIO
from math import isfinite

from openpyxl import load_workbook

from .models import (
    Estimate,
    LedgerLine,
    ProjectScope,
    Task,
    TechnologyColumnMapping,
    WorkbookDestination,
    WorkbookDestinationPlan,
)
from .standards import SUPPORTING_ACTIVITY_ALIASES, SUPPORTING_ACTIVITY_KINDS

NAME_HEADERS = {
    "task",
    "taskname",
    "requirement",
    "requirementname",
    "feature",
    "featurename",
    "functionality",
    "activity",
    "description",
    "userstory",
    "story",
    "scopeitem",
    "module",
    "submodule",
    "item",
    "workitem",
}
MODULE_HEADERS = {"module", "modulename", "submodule", "component", "area"}
DESCRIPTION_HEADERS = {
    "description",
    "details",
    "requirementdetails",
    "featuredescription",
    "acceptancecriteria",
    "userstory",
    "story",
    "overview",
}
NAME_COLUMN_PRIORITY = {
    "task": 90,
    "taskname": 100,
    "feature": 90,
    "featurename": 100,
    "functionality": 80,
    "requirement": 80,
    "requirementname": 100,
    "activity": 70,
    "userstory": 90,
    "story": 70,
    "scopeitem": 70,
    "workitem": 80,
    "description": 0,
    "module": 20,
    "submodule": 30,
    "item": 30,
}
HOUR_HEADER_RANK = {
    "estimatedhours": 6,
    "estimatehours": 6,
    "totalestimatedhours": 7,
    "grandtotalhours": 8,
    "totalhours": 7,
    "efforthours": 6,
    "developmenthours": 5,
    "hours": 4,
    "hrs": 4,
    "estimate": 2,
    "effort": 2,
}
TOTAL_VALUES = {
    "grandtotal": "grand",
    "grandtotalhours": "grand",
    "grandtotalestimatedhours": "grand",
    "projecttotal": "grand",
    "totalhours": "grand",
    "totalestimatedhours": "grand",
    "developmenttotal": "development",
    "totaldevelopmenthours": "development",
    "supportingtotal": "supporting",
}
NON_OUTPUT_HEADERS = {
    "id",
    "number",
    "notes",
    "note",
    "comment",
    "comments",
    "description",
    "details",
    "acceptancecriteria",
    "priority",
    "status",
    "owner",
    "assignee",
    "resource",
    "role",
    "complexity",
    "category",
    "type",
    "module",
    "submodule",
}
NON_ACTIVITY_ROW_LABELS = {
    "assumption",
    "assumptions",
    "exclusion",
    "exclusions",
    "note",
    "notes",
    "comment",
    "comments",
    "projectoverview",
    "scopeoverview",
}


@dataclass(frozen=True)
class WorkbookEvidenceRow:
    source_ref: str
    label: str
    description: str
    module: str
    submodule: str
    role: str
    parent_ref: str = ""


def workbook_evidence_rows(source: bytes) -> list[WorkbookEvidenceRow]:
    """Inventory populated table rows, retaining hierarchy without a row cutoff."""
    workbook = load_workbook(BytesIO(source), data_only=False)
    evidence: list[WorkbookEvidenceRow] = []
    for sheet_index, sheet in enumerate(workbook.worksheets):
        header = _name_header(sheet)
        if header is None:
            continue
        header_row, _ = header
        headers = _column_headers(sheet)
        module_col = next((col for col, name in headers if _norm(name) == "module"), None)
        submodule_col = next((col for col, name in headers if _norm(name) == "submodule"), None)
        description_cols = [col for col, name in headers if _norm(name) in DESCRIPTION_HEADERS]
        label_cols = _activity_label_columns(sheet, header_row)
        explicit_label_cols = [col for col in label_cols if col not in description_cols]
        # Some hierarchical templates begin with a short project-facts block
        # (key/value rows) before the first requirement or standard activity.
        # Identify that block by its structure, without depending on the words
        # used for country, currency, platform, or other project facts.
        top_context_rows: set[int] = set()
        if len(explicit_label_cols) >= 2 and description_cols:
            output_labels = _safe_output_headers(sheet, set())
            output_cols = {col for col, label in headers if label in output_labels}
            last_header_row = max(
                (
                    row
                    for _col, label, row in _column_header_entries(sheet)
                    if label in output_labels
                ),
                default=header_row,
            )
            for candidate_row, candidate_cells in sorted(_populated_rows(sheet).items()):
                if candidate_row <= last_header_row:
                    continue
                description_text = " ".join(
                    str(sheet.cell(candidate_row, col).value or "").strip()
                    for col in description_cols
                ).strip()
                has_effort = any(
                    sheet.cell(candidate_row, col).value not in (None, "") for col in output_cols
                )
                if (
                    _supporting_kind_for_row(candidate_cells)
                    or has_effort
                    or len(description_text.split()) > 3
                ):
                    break
                top_context_rows.add(candidate_row)
            if len(top_context_rows) < 2:
                top_context_rows.clear()
        current_module = ""
        current_submodule = ""
        last_candidate = ""
        in_assumptions = False
        for row_no, cells in sorted(_populated_rows(sheet).items()):
            if row_no <= header_row:
                continue
            module_value = (
                str(sheet.cell(row_no, module_col).value or "").strip() if module_col else ""
            )
            submodule_value = (
                str(sheet.cell(row_no, submodule_col).value or "").strip() if submodule_col else ""
            )
            if module_value:
                current_module = module_value
                current_submodule = ""
                last_candidate = ""
            if submodule_value and _norm(submodule_value) != "heading":
                current_submodule = submodule_value
                last_candidate = ""
            label = _activity_row_label(sheet, row_no, label_cols)
            explicit_label = any(
                sheet.cell(row_no, col).value not in (None, "") for col in explicit_label_cols
            )
            description = " ".join(
                str(sheet.cell(row_no, col).value).strip()
                for col in description_cols
                if sheet.cell(row_no, col).value not in (None, "")
            )
            values = {_norm(cell.value) for cell in cells.values() if cell.value not in (None, "")}
            if values.intersection({"assumptions", "exclusions"}):
                in_assumptions = True
            role = (
                "context"
                if row_no in top_context_rows
                or in_assumptions
                or _is_non_activity_row(cells)
                or any(
                    _norm(sheet.cell(row_no, col).value) == "heading" for col in explicit_label_cols
                )
                else "supporting"
                if _supporting_kind_for_row(cells)
                else "detail"
                if description and not explicit_label and _looks_like_narrative(description)
                else "candidate"
                if label or description
                else "context"
            )
            source_ref = f"S{sheet_index}R{row_no}"
            evidence.append(
                WorkbookEvidenceRow(
                    source_ref=source_ref,
                    label=label,
                    description=description,
                    module=current_module,
                    submodule=current_submodule,
                    role=role,
                    parent_ref=last_candidate if role == "detail" else "",
                )
            )
            if role == "candidate" and description:
                last_candidate = source_ref
    return evidence


def _norm(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _header_label_key(value: object) -> str:
    """Normalize harmless effort suffixes when resolving AI labels to real headers."""
    label = _norm(value)
    for suffix in (
        "estimatedhours",
        "estimatehours",
        "developmenthours",
        "efforthours",
        "hours",
        "hour",
        "hrs",
        "hr",
        "effort",
    ):
        if label.endswith(suffix) and len(label) > len(suffix):
            return label[: -len(suffix)]
    return label


def _technology_header_candidates(technology: str, headers: set[str]) -> set[str]:
    """Match an exact technology name or its unambiguous leading stack component."""
    short_name = re.split(r"[,/;(|]", technology, maxsplit=1)[0].strip()
    keys = {_header_label_key(technology)}
    if short_name and short_name != technology:
        keys.add(_header_label_key(short_name))
    return {header for header in headers if _header_label_key(header) in keys}


def _populated_rows(ws) -> dict[int, dict[int, object]]:
    rows: dict[int, dict[int, object]] = {}
    for cell in ws._cells.values():
        if cell.value is not None:
            rows.setdefault(cell.row, {})[cell.column] = cell
    return rows


def _name_header(ws) -> tuple[int, int] | None:
    """Find a requirement header and prefer its activity label over description text."""
    for row_no, cells in sorted(_populated_rows(ws).items()):
        candidates = [
            (cell.column, _norm(cell.value))
            for cell in cells.values()
            if _norm(cell.value) in NAME_HEADERS
        ]
        if candidates:
            name_col = max(candidates, key=lambda item: NAME_COLUMN_PRIORITY.get(item[1], 0))[0]
            return row_no, name_col
    return None


def _activity_label_columns(ws, header_row: int) -> list[int]:
    """Return label columns in confidence order for sparse hierarchical rows."""
    cells = _populated_rows(ws).get(header_row, {}).values()
    candidates = [
        (NAME_COLUMN_PRIORITY.get(_norm(cell.value), 0), cell.column)
        for cell in cells
        if _norm(cell.value) in NAME_HEADERS
    ]
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return [column for _, column in candidates]


def _looks_like_narrative(value: object) -> bool:
    text = str(value or "").strip()
    words = re.findall(r"\b[\w'-]+\b", text)
    return (len(words) >= 8 and bool(re.search(r"[.!?]", text))) or (
        len(words) >= 14 and bool(re.search(r"[,;:]", text))
    )


def _activity_row_label(ws, row_no: int, label_columns: list[int]) -> str:
    populated = [
        (index, ws.cell(row_no, column).value)
        for index, column in enumerate(label_columns)
        if ws.cell(row_no, column).value not in (None, "")
    ]
    usable_hierarchy_label = any(
        _norm(value) != "heading" and not _looks_like_narrative(value) for _, value in populated[1:]
    )
    for column in label_columns:
        value = ws.cell(row_no, column).value
        if value not in (None, ""):
            # Some workbooks use "Heading" as a structural marker in the
            # activity column while the adjacent description explains a section.
            if _norm(value) == "heading":
                return ""
            # Sparse, inconsistently populated sheets sometimes put a full
            # sentence under a hierarchy header and the actual short label in
            # its parent column. Prefer that usable label when present.
            if _looks_like_narrative(value) and usable_hierarchy_label:
                continue
            return str(value).strip()
    return ""


class WorkbookMappingError(ValueError):
    """A task groups distinct workbook rows and needs a targeted scope correction."""

    def __init__(self, issues: list[dict[str, object]]):
        self.issues = issues
        details = []
        for issue in issues:
            task_name = str(issue.get("task_name", "task"))[:80]
            rows = issue.get("rows", [])
            examples = ", ".join(
                f"{item['ref']}='{item['label'] or '<no row label>'}'" for item in rows[:5]
            )
            details.append(
                f"Task '{task_name}' groups multiple non-equivalent workbook rows ({examples})."
            )
        super().__init__(" ".join(details))


def _supporting_kind_for_row(cells: dict[int, object]) -> str | None:
    values = {_norm(cell.value) for cell in cells.values() if cell.value not in (None, "")}
    matches = [
        kind
        for kind, aliases in SUPPORTING_ACTIVITY_ALIASES.items()
        if values.intersection(aliases)
    ]
    return matches[0] if len(matches) == 1 else None


def _supporting_kind_for_task(task: Task) -> str | None:
    if task.kind in SUPPORTING_ACTIVITY_KINDS:
        return task.kind
    normalized_name = _norm(task.name)
    return next(
        (
            kind
            for kind, aliases in SUPPORTING_ACTIVITY_ALIASES.items()
            if normalized_name in aliases
        ),
        None,
    )


def _hour_rank(header: str) -> int:
    value = _norm(header)
    if value in HOUR_HEADER_RANK:
        return HOUR_HEADER_RANK[value]
    if "hour" in value or "hrs" in value:
        if "grandtotal" in value:
            return 8
        if "total" in value:
            return 7
        if "estimate" in value or "effort" in value or "development" in value:
            return 5
    return 0


def _is_effort_group_header(label: str) -> bool:
    normalized = _norm(label)
    return (
        normalized == "estimation"
        or bool(_hour_rank(label))
        or ("estimat" in normalized and "effort" in normalized)
    )


def _tech_header(header: str, technologies: set[str]) -> str | None:
    label = _norm(header)
    suffixes = ("hours", "hour", "hrs", "hr", "effort")
    matches = [
        tech
        for tech in technologies
        if tech
        and (label == _norm(tech) or any(label == _norm(tech) + suffix for suffix in suffixes))
    ]
    if len(matches) != 1:
        return None
    technology = matches[0]
    return technology


def _column_headers(ws) -> list[tuple[int, str]]:
    entries = _column_header_entries(ws)
    nested_columns = {
        column
        for column, value, row in entries
        if any(
            other_column == column and other_row < row and _is_effort_group_header(other_value)
            for other_column, other_value, other_row in entries
        )
    }
    return [
        (column, value)
        for column, value, _row in entries
        if not (column in nested_columns and _is_effort_group_header(value))
    ]


def _column_header_entries(ws) -> list[tuple[int, str, int]]:
    """Return candidate header labels with their source rows for stacked headers."""
    rows = _populated_rows(ws)
    row_numbers = sorted(rows)
    headers = [
        (index, row_no)
        for index, row_no in enumerate(row_numbers)
        if any(_norm(cell.value) in NAME_HEADERS for cell in rows[row_no].values())
    ]
    values = []
    for index, header_row in headers:
        current = rows[header_row]
        for row_no in row_numbers[index : index + 3]:
            for col, cell in rows[row_no].items():
                if (
                    row_no != header_row
                    and current.get(col) is not None
                    and current[col].value not in (None, "")
                    and not (
                        _is_effort_group_header(str(current[col].value))
                        and isinstance(cell.value, str)
                        and row_no == row_numbers[index + 1]
                    )
                ):
                    continue
                value = str(cell.value or "").strip()
                if value:
                    values.append((col, value, row_no))
    return values


def _is_non_output_header(label: str) -> bool:
    normalized = _norm(label)
    if normalized in NON_OUTPUT_HEADERS:
        return True
    terms = set(re.findall(r"[a-z0-9]+", label.casefold()))
    return bool(
        terms
        & {
            "comment",
            "comments",
            "note",
            "notes",
            "description",
            "details",
            "priority",
            "status",
            "owner",
            "assignee",
            "resource",
            "role",
            "complexity",
            "category",
            "type",
            "module",
            "submodule",
        }
    )


def _safe_output_headers(ws, technologies: set[str]) -> set[str]:
    """Return output headers, excluding descriptive fields and text-filled columns."""
    rows = _populated_rows(ws)
    task_header_rows = [
        row_no
        for row_no, cells in rows.items()
        if any(_norm(cell.value) in NAME_HEADERS for cell in cells.values())
    ]
    if not task_header_rows:
        return set()
    header_start = min(task_header_rows)
    name_columns = [
        cell.column
        for row_no in task_header_rows
        for cell in rows[row_no].values()
        if _norm(cell.value) in NAME_HEADERS
    ]
    first_name_col = min(name_columns, default=0)
    entries = _column_header_entries(ws)
    header_cells = {(row_no, col) for col, _label, row_no in entries}
    nested_output_headers: set[tuple[int, str]] = set()
    for parent_col, parent_label, parent_row in entries:
        if not _is_effort_group_header(parent_label):
            continue
        following = [row for _, _, row in entries if row > parent_row]
        if following:
            subheader_row = min(following)
            nested_output_headers.update(
                (col, label)
                for col, label, row in entries
                if row == subheader_row and col >= parent_col and not _is_non_output_header(label)
            )
    safe: set[str] = set()
    for col, label in _column_headers(ws):
        is_direct = _tech_header(label, technologies) is not None
        if is_direct or _hour_rank(label) or (col, label) in nested_output_headers:
            safe.add(label.strip())
            continue
        if col <= first_name_col or _is_non_output_header(label):
            continue
        populated = [
            cell
            for cell in ws._cells.values()
            if cell.column == col
            and cell.row > header_start
            and (cell.row, cell.column) not in header_cells
            and cell.value not in (None, "")
        ]
        # A mapped output column may be blank in a template or contain existing
        # numeric estimates/formulas. Text-bearing columns are never destinations.
        if all(
            cell.data_type == "f"
            or isinstance(cell.value, (int, float))
            or (isinstance(cell.value, str) and _numeric_text(cell.value))
            for cell in populated
        ):
            safe.add(label.strip())
    return safe


def _numeric_text(value: str) -> bool:
    try:
        float(value.replace(",", "").strip())
        return True
    except ValueError:
        return False


def _technology_columns(ws, technologies: set[str], aliases: dict[str, str]) -> dict[str, int]:
    columns: dict[str, int] = {}
    for col, value in _column_headers(ws):
        technology = _tech_header(value, technologies)
        if technology:
            columns[technology] = col
        for alias_technology, column_label in aliases.items():
            if _norm(column_label) == _norm(value):
                columns[alias_technology] = col
    return columns


def _header_map(ws, estimate: Estimate, aliases: dict[str, str] | None = None):
    technologies = {
        technology.strip()
        for line in estimate.lines
        for technology in line.technology.split(",")
        if technology.strip() not in {"Unspecified", "Cross-functional"}
    }
    aliases = aliases or {}
    populated_rows = _populated_rows(ws)
    header_row_numbers = sorted(populated_rows)[:500]
    tech_columns = _technology_columns(ws, technologies, aliases)
    for row_no in header_row_numbers:
        row_cells = populated_rows[row_no]
        columns = sorted(row_cells)
        row = {col: str(row_cells[col].value or "").strip() for col in columns}
        normalized = {col: _norm(value) for col, value in row.items()}
        name_candidates = [
            (col, value) for col, value in normalized.items() if value in NAME_HEADERS
        ]
        generic = [(col, _hour_rank(value)) for col, value in row.items() if _hour_rank(value)]
        if not name_candidates:
            continue
        # Prefer explicit task/feature labels over broad module/description columns.
        name_col = max(name_candidates, key=lambda item: NAME_COLUMN_PRIORITY.get(item[1], 0))[0]
        module_col = next(
            (
                col
                for col, value in normalized.items()
                if value in MODULE_HEADERS and col != name_col
            ),
            None,
        )
        if generic:
            best_rank = max(rank for _, rank in generic)
            best = [col for col, rank in generic if rank == best_rank]
            if len(best) != 1:
                raise ValueError(
                    f"Worksheet '{ws.title}' has multiple equally plausible effort columns."
                )
            return row_no, name_col, module_col, best[0], tech_columns
        if tech_columns:
            return row_no, name_col, module_col, None, tech_columns
    total_col, tech_columns = _output_columns(ws, technologies, aliases)
    if total_col is not None or tech_columns:
        return 0, 1, None, total_col, tech_columns
    return None


def _similarity(label: str, candidate: str) -> float:
    a, b = _norm(label), _norm(candidate)
    if not a or not b:
        return 0
    if a == b:
        return 1.0
    sequence = SequenceMatcher(None, a, b).ratio()
    tokens_a = set(re.findall(r"[a-z0-9]+", label.casefold()))
    tokens_b = set(re.findall(r"[a-z0-9]+", candidate.casefold()))
    overlap = len(tokens_a & tokens_b) / max(len(tokens_a | tokens_b), 1)
    return max(sequence, overlap)


def _is_non_activity_row(cells: dict[int, object]) -> bool:
    """Protect totals, notes, and worksheet-level prose from task destinations."""
    normalized = {_norm(cell.value) for cell in cells.values() if cell.value not in (None, "")}
    if normalized.intersection(TOTAL_VALUES):
        return True
    if not normalized.intersection(NON_ACTIVITY_ROW_LABELS):
        return False
    # A feature may legitimately be named "Notes" (with a description and
    # estimate columns). Treat these labels as worksheet prose only when the
    # row is a standalone label or the label appears in the first used column.
    return len(normalized) <= 1


def _output_columns(
    ws, technologies: set[str], aliases: dict[str, str] | None = None
) -> tuple[int | None, dict[str, int]]:
    aliases = aliases or {}
    generic_candidates: list[tuple[int, int]] = []
    for col, label in _column_headers(ws):
        rank = _hour_rank(label)
        if rank:
            generic_candidates.append((col, rank))
    technology_columns = _technology_columns(ws, technologies, aliases)
    if not generic_candidates:
        return None, technology_columns
    best_rank = max(rank for _, rank in generic_candidates)
    best_columns = {col for col, rank in generic_candidates if rank == best_rank}
    if len(best_columns) != 1:
        raise ValueError(f"Worksheet '{ws.title}' has multiple equally plausible effort columns.")
    return best_columns.pop(), technology_columns


def workbook_context(source: bytes) -> str:
    """Return compact, coordinate-aware workbook content for contextual AI analysis."""
    from .documents import _extract_xlsx

    return _extract_xlsx(source)


def workbook_has_formulas(source: bytes) -> bool:
    """Report formulas without interpreting or changing their expressions."""
    workbook = load_workbook(BytesIO(source), data_only=False)
    return any(
        cell.data_type == "f" for sheet in workbook.worksheets for cell in sheet._cells.values()
    )


def workbook_analysis_batches(source: bytes, max_chars: int) -> list[tuple[str, frozenset[str]]]:
    """Partition complete workbook evidence by content size, never by a last row."""
    workbook = load_workbook(BytesIO(source), data_only=False)
    inventory = workbook_evidence_rows(source)
    row_content = {
        f"S{sheet_index}R{row_no}": " | ".join(
            f"{cell.column_letter}={str(cell.value).replace(chr(10), ' ')[:1200]!r}"
            for _, cell in sorted(cells.items())
        )
        for sheet_index, sheet in enumerate(workbook.worksheets)
        for row_no, cells in _populated_rows(sheet).items()
    }
    context: list[str] = []
    for sheet_index, sheet in enumerate(workbook.worksheets):
        context.append(f"[SHEET S{sheet_index} title={sheet.title!r}]")
        header = _name_header(sheet)
        if header is None:
            continue
        for row_no in sorted(_populated_rows(sheet)):
            if row_no <= header[0]:
                ref = f"S{sheet_index}R{row_no}"
                context.append(f"{ref}: {row_content[ref]}")
        context.append(f"Output headers: {sorted(_safe_output_headers(sheet, set()))!r}")
    for row in inventory:
        if row.role in {"supporting", "context"}:
            context.append(f"{row.source_ref} [{row.role}]: {row_content[row.source_ref]}")
    base = (
        "Workbook row roles and parent links below are structural hints, not final scope decisions. "
        "Use the surrounding project hierarchy and descriptions to distinguish independent "
        "features from covered details. Context rows are evidence, not hour destinations.\n"
        + "\n".join(context)
    )
    if len(base) >= max_chars:
        raise ValueError("Workbook context alone exceeds the configured AI batch input limit.")
    units: list[list[WorkbookEvidenceRow]] = []
    for row in inventory:
        if row.role not in {"candidate", "detail"}:
            continue
        if row.role == "detail" and units and units[-1][0].source_ref == row.parent_ref:
            units[-1].append(row)
        else:
            units.append([row])
    batches: list[tuple[str, frozenset[str]]] = []
    current: list[str] = []
    refs: set[str] = set()

    def flush() -> None:
        if current:
            batches.append((base + "\n" + "\n".join(current), frozenset(refs)))
            current.clear()
            refs.clear()

    for unit in units:
        lines = [
            f"{row.source_ref} [{row.role}; module={row.module!r}; "
            f"submodule={row.submodule!r}; parent={row.parent_ref or '-'}]: "
            f"{row_content[row.source_ref]}"
            for row in unit
        ]
        size = sum(len(line) + 1 for line in lines)
        if len(base) + size > max_chars:
            raise ValueError(
                f"Workbook row group beginning {unit[0].source_ref} exceeds the AI batch input limit."
            )
        if len(base) + sum(len(line) + 1 for line in current) + size > max_chars:
            flush()
        current.extend(lines)
        refs.update(row.source_ref for row in unit)
    flush()
    return batches


def preflight_workbook(source: bytes) -> None:
    """Reject malformed or obviously unmappable workbooks before any model call."""
    from .documents import validate_office_archive

    validate_office_archive(source, workbook=True)
    wb = load_workbook(BytesIO(source), data_only=False)
    viable_sheets: list[str] = []
    for ws in wb.worksheets:
        headers = _column_headers(ws)
        if not any(_norm(label) in NAME_HEADERS for _, label in headers):
            continue
        generic_col, _ = _output_columns(ws, set())
        if generic_col is not None or _safe_output_headers(ws, set()):
            viable_sheets.append(ws.title)
    if not viable_sheets:
        raise ValueError(
            "No worksheet has both a recognizable requirement header and a safe "
            "effort destination. Add a task/requirement column and a blank or numeric "
            "hours/technology output column."
        )


def prepare_workbook_scope(
    scope: ProjectScope,
    source: bytes,
    recalculate: bool = False,
    coverage_refs: frozenset[str] | None = None,
) -> tuple[
    ProjectScope,
    dict[str, float],
    dict[str, dict[str, float]],
    dict[str, float],
    dict[str, dict[str, float]],
]:
    """Bind AI-understood tasks to validated source rows and preserve existing hours."""
    wb = load_workbook(BytesIO(source), data_only=False)
    cached_wb = load_workbook(BytesIO(source), data_only=True)
    evidence_by_ref = {row.source_ref: row for row in workbook_evidence_rows(source)}
    row_values: dict[str, tuple[int, int, str]] = {}
    row_activity_labels: dict[str, str] = {}
    sheet_name_headers: dict[int, tuple[int, int]] = {}
    sheet_activity_columns: dict[int, list[int]] = {}
    context_refs: set[str] = set()
    structural_refs: set[str] = set()
    contextual_refs_used = False
    structural_refs_used = False
    for sheet_index, ws in enumerate(wb.worksheets):
        header = _name_header(ws)
        if header:
            sheet_name_headers[sheet_index] = header
            sheet_activity_columns[sheet_index] = _activity_label_columns(ws, header[0])
        for row_no, cells in _populated_rows(ws).items():
            values = [str(cell.value).strip() for _, cell in sorted(cells.items())]
            if values:
                ref = f"S{sheet_index}R{row_no}"
                row_values[ref] = (sheet_index, row_no, " | ".join(values))
                header_info = sheet_name_headers.get(sheet_index)
                if header_info is None or row_no <= header_info[0]:
                    context_refs.add(ref)
                label = _activity_row_label(ws, row_no, sheet_activity_columns.get(sheet_index, []))
                if label:
                    row_activity_labels[ref] = label
                primary_label_columns = sheet_activity_columns.get(sheet_index, [])
                if (
                    primary_label_columns
                    and _norm(ws.cell(row_no, primary_label_columns[0]).value) == "heading"
                ):
                    structural_refs.add(ref)

    context_refs.update(ref for ref, row in evidence_by_ref.items() if row.role == "context")

    technologies = {technology for task in scope.tasks for technology in task.technologies}
    normalized_technologies = {_norm(technology): technology for technology in technologies}
    workbook_headers = {
        label for ws in wb.worksheets for label in _safe_output_headers(ws, technologies)
    }
    normalized_headers: dict[str, set[str]] = {}
    base_headers: dict[str, set[str]] = {}
    for label in workbook_headers:
        normalized_headers.setdefault(_norm(label), set()).add(label)
        base_headers.setdefault(_header_label_key(label), set()).add(label)
    aliases: dict[str, str] = {}
    for mapping in scope.technology_column_mappings:
        label, technology = mapping.column_label, mapping.technology
        canonical = normalized_technologies.get(_norm(technology))
        if not canonical:
            raise ValueError(
                f"AI technology-column mapping references '{technology}', which is not "
                "declared by any analyzed task."
            )
        direct_headers = _technology_header_candidates(canonical, workbook_headers)
        if len(direct_headers) == 1:
            # An exact technology header is stronger evidence than an AI alias.
            aliases[canonical] = next(iter(direct_headers))
            continue
        if len(direct_headers) > 1:
            raise ValueError(
                f"Technology '{canonical}' matches multiple workbook output columns: "
                f"{', '.join(sorted(direct_headers))}."
            )
        exact_headers = normalized_headers.get(_norm(label), set())
        matched_headers = exact_headers or base_headers.get(_header_label_key(label), set())
        if len(matched_headers) != 1:
            # If the model's optional alias is stale or malformed, a direct
            # technology header is more reliable than that proposal. Keep the
            # exact workbook label and continue without the invalid alias.
            direct_headers = normalized_headers.get(_norm(canonical), set())
            if len(direct_headers) == 1:
                aliases[canonical] = next(iter(direct_headers))
                continue
            available = ", ".join(sorted(workbook_headers)[:12]) or "none detected"
            reason = (
                "does not match a detected output header"
                if not matched_headers
                else "matches multiple output headers"
            )
            raise ValueError(
                f"AI mapped technology '{canonical}' to column label '{label}', which {reason}. "
                f"Detected output headers: {available}."
            )
        resolved_label = next(iter(matched_headers))
        aliases[canonical] = resolved_label
    for technology in technologies:
        if technology in aliases:
            continue
        candidates = _technology_header_candidates(technology, workbook_headers)
        if len(candidates) == 1:
            aliases[technology] = next(iter(candidates))
    output_columns = [_output_columns(ws, technologies, aliases) for ws in wb.worksheets]
    row_support_kind: dict[str, str] = {}
    for sheet_index, ws in enumerate(wb.worksheets):
        header = sheet_name_headers.get(sheet_index)
        for row_no, cells in _populated_rows(ws).items():
            if header is None or row_no <= header[0]:
                continue
            kind = _supporting_kind_for_row(cells)
            if kind:
                row_support_kind[f"S{sheet_index}R{row_no}"] = kind

    mapping_issues: list[dict[str, object]] = []
    for task_index, task in enumerate(scope.tasks):
        refs = [
            ref
            for ref in dict.fromkeys(task.source_refs)
            if ref not in context_refs and ref not in structural_refs and ref in row_values
        ]
        support_kind = _supporting_kind_for_task(task)
        if support_kind:
            matching = [
                ref
                for ref in refs
                if row_support_kind.get(ref) == support_kind
                or (
                    support_kind in {"frontend_deployment", "backend_deployment"}
                    and row_support_kind.get(ref) == "deployment"
                )
            ]
            if matching:
                refs = matching
        if len(refs) < 2:
            continue
        feature_refs = [
            ref
            for ref in refs
            if evidence_by_ref.get(ref, None) is None or evidence_by_ref[ref].role != "detail"
        ]
        if len(feature_refs) == 1 and all(
            evidence_by_ref[ref].parent_ref == feature_refs[0]
            for ref in refs
            if ref != feature_refs[0]
        ):
            continue
        labels = [row_activity_labels.get(ref, "") for ref in refs]
        evidence = [_norm(row_values[ref][2]) for ref in refs]
        if all(labels) and len({_norm(label) for label in labels}) == 1 and len(set(evidence)) == 1:
            continue
        mapping_issues.append(
            {
                "slot": task_index,
                "task_name": task.name,
                "available_technologies": sorted(
                    {technology for item in scope.tasks for technology in item.technologies}
                ),
                "refs": refs,
                "rows": [
                    {
                        "ref": ref,
                        "label": row_activity_labels.get(ref, ""),
                        "content": row_values[ref][2][:1200],
                        "role": evidence_by_ref[ref].role if ref in evidence_by_ref else "",
                        "parent_ref": (
                            evidence_by_ref[ref].parent_ref if ref in evidence_by_ref else ""
                        ),
                    }
                    for ref in refs
                ],
            }
        )
    if mapping_issues:
        raise WorkbookMappingError(mapping_issues)
    tasks = []
    preserved_hours: dict[str, float] = {}
    preserved_technology_hours: dict[str, dict[str, float]] = {}
    preserved_supporting: dict[str, float] = {}
    preserved_supporting_technology: dict[str, dict[str, float]] = {}
    supporting_refs: dict[str, list[str]] = {}
    supporting_candidate_refs: dict[str, list[str]] = {}
    claimed_refs: dict[str, list[Task]] = {}
    for task in scope.tasks:
        invalid_refs = [ref for ref in task.source_refs if ref not in row_values]
        if invalid_refs:
            raise ValueError(
                f"Task '{task.name[:80]}' references workbook rows that do not exist: "
                f"{', '.join(invalid_refs[:5])}. Reanalyze this exact workbook."
            )
        refs = list(dict.fromkeys(task.source_refs))
        contextual_refs = [ref for ref in refs if ref in context_refs]
        if contextual_refs:
            contextual_refs_used = True
            refs = [ref for ref in refs if ref not in context_refs]
        if any(ref in structural_refs for ref in refs):
            structural_refs_used = True
        refs = [ref for ref in refs if ref not in structural_refs]

        support_kind = _supporting_kind_for_task(task)
        if support_kind is not None:
            if task.kind == "custom":
                task = task.model_copy(update={"kind": support_kind})
            matching_support_refs = [
                ref
                for ref in refs
                if row_support_kind.get(ref) == support_kind
                or (
                    support_kind in {"frontend_deployment", "backend_deployment"}
                    and row_support_kind.get(ref) == "deployment"
                )
            ]
            if matching_support_refs:
                refs = matching_support_refs
            else:
                candidates = [
                    ref
                    for ref, kind in row_support_kind.items()
                    if kind == support_kind
                    or (
                        support_kind in {"frontend_deployment", "backend_deployment"}
                        and kind == "deployment"
                    )
                ]
                if len(candidates) == 1:
                    refs = candidates
                elif len(candidates) > 1:
                    raise ValueError(
                        f"Supporting activity '{task.name[:80]}' has multiple workbook destination rows: "
                        f"{', '.join(candidates[:5])}. Keep one canonical support row or provide an unambiguous existing estimate."
                    )
                else:
                    # Supporting standards remain in the authoritative ledger
                    # even when a workbook has no dedicated output row.
                    refs = []
        if not refs and task.kind not in SUPPORTING_ACTIVITY_KINDS:
            candidates = []
            query = f"{task.name} {task.module} {task.description}".strip()
            for ref, (_, _, row_text) in row_values.items():
                if ref in context_refs:
                    continue
                score = _similarity(query, row_text)
                if score >= 0.92:
                    candidates.append((score, ref))
            if candidates:
                candidates.sort(reverse=True)
                refs = [candidates[0][1]]
        if not refs:
            if task.kind not in SUPPORTING_ACTIVITY_KINDS:
                raise ValueError(
                    f"Task '{task.name[:80]}' could not be bound to a populated workbook activity row."
                )
            task = task.model_copy(update={"source_refs": [], "workbook_destination_ref": ""})
            tasks.append(task)
            continue
        refs.sort(key=lambda ref: _similarity(task.name, row_values[ref][2]), reverse=True)
        # Retain all source rows for coverage and audit. Select a single explicit
        # write destination separately so a multi-row task is never duplicated.
        destination_ref = task.workbook_destination_ref
        if destination_ref in context_refs:
            contextual_refs_used = True
            destination_ref = ""
        elif destination_ref in structural_refs:
            structural_refs_used = True
            destination_ref = ""
        if destination_ref and destination_ref not in refs:
            raise ValueError(
                f"Task '{task.name[:80]}' has an invalid workbook destination reference."
            )
        if not destination_ref:
            feature_refs = [
                ref
                for ref in refs
                if evidence_by_ref.get(ref, None) is None or evidence_by_ref[ref].role != "detail"
            ]
            destination_ref = feature_refs[0] if len(feature_refs) == 1 else refs[0]
        canonical_row_kind = row_support_kind.get(destination_ref)
        if (
            task.kind == "custom"
            and canonical_row_kind in SUPPORTING_ACTIVITY_KINDS
            and _norm(task.name) in SUPPORTING_ACTIVITY_ALIASES[canonical_row_kind]
            and not task.incremental
        ):
            task = task.model_copy(update={"kind": canonical_row_kind})
        if task.kind not in SUPPORTING_ACTIVITY_KINDS:
            claimed_refs.setdefault(destination_ref, []).append(task)
        changes: dict[str, object] = {"source_refs": refs}
        incremental_on_support_row = bool(
            task.incremental and canonical_row_kind in SUPPORTING_ACTIVITY_KINDS
        )
        if (
            refs
            and not recalculate
            and task.kind not in SUPPORTING_ACTIVITY_KINDS
            and not incremental_on_support_row
        ):
            sheet_index, row_no, _ = row_values[destination_ref]
            total_col, tech_cols = output_columns[sheet_index]
            technologies_by_col: dict[int, list[str]] = {}
            for technology, col in tech_cols.items():
                technologies_by_col.setdefault(col, []).append(technology)
            existing_by_col: dict[int, float] = {}
            for col in technologies_by_col:
                # A vertical merge represents one section-level estimate, not an
                # estimate assigned to its first requirement row. The writer
                # reconciles that shared value after collecting the section rows.
                if _has_vertical_merge(wb.worksheets[sheet_index], row_no, col):
                    continue
                value = cached_wb.worksheets[sheet_index].cell(row_no, col).value
                if value not in (None, ""):
                    try:
                        existing_by_col[col] = float(value)
                    except (TypeError, ValueError) as exc:
                        raise ValueError(
                            f"Existing technology estimate at {destination_ref} is not numeric."
                        ) from exc
            total_value = (
                cached_wb.worksheets[sheet_index].cell(row_no, total_col).value
                if total_col is not None
                and not _has_vertical_merge(wb.worksheets[sheet_index], row_no, total_col)
                else None
            )
            if total_value not in (None, ""):
                try:
                    value = float(total_value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"Existing estimate at {destination_ref} is not numeric."
                    ) from exc
                if value < 0:
                    raise ValueError(f"Existing estimate at {destination_ref} cannot be negative.")
                preserved_hours[destination_ref] = value
                if existing_by_col and abs(sum(existing_by_col.values()) - value) > 0.000001:
                    raise ValueError(
                        f"Existing total and technology estimates conflict at {destination_ref}."
                    )
                if (
                    existing_by_col
                    and all(len(technologies_by_col[col]) == 1 for col in existing_by_col)
                    and not _technology_columns_share_merge(
                        wb.worksheets[sheet_index], row_no, set(technologies_by_col)
                    )
                ):
                    preserved_technology_hours[destination_ref] = {
                        technologies_by_col[col][0]: value for col, value in existing_by_col.items()
                    }
            elif existing_by_col:
                if any(value < 0 for value in existing_by_col.values()):
                    raise ValueError(
                        f"Existing technology estimates at {destination_ref} cannot be negative."
                    )
                if all(
                    len(technologies_by_col[col]) == 1 for col in existing_by_col
                ) and not _technology_columns_share_merge(
                    wb.worksheets[sheet_index], row_no, set(technologies_by_col)
                ):
                    preserved_technology_hours[destination_ref] = {
                        technologies_by_col[col][0]: value for col, value in existing_by_col.items()
                    }
                preserved_hours[destination_ref] = sum(existing_by_col.values())
        # Existing values on a secondary source row cannot be discarded: fail
        # safely instead of treating that row as a second estimate destination.
        for secondary_ref in refs:
            if (
                secondary_ref == destination_ref
                or recalculate
                or task.kind in SUPPORTING_ACTIVITY_KINDS
            ):
                continue
            secondary_sheet, secondary_row, _ = row_values[secondary_ref]
            total_col, tech_cols = output_columns[secondary_sheet]
            possible_values = []
            if total_col is not None:
                possible_values.append(
                    cached_wb.worksheets[secondary_sheet].cell(secondary_row, total_col).value
                )
            possible_values.extend(
                cached_wb.worksheets[secondary_sheet].cell(secondary_row, col).value
                for col in tech_cols.values()
            )
            if any(value not in (None, "") for value in possible_values):
                raise ValueError(
                    f"Task '{task.name[:80]}' references multiple rows and an existing estimate is present at {secondary_ref}; choose a destination or explicitly recalculate."
                )
        tasks.append(
            task.model_copy(
                update={**changes, "source_refs": refs, "workbook_destination_ref": destination_ref}
            )
        )

    for ref, claims in claimed_refs.items():
        if len(claims) < 2:
            continue
        shared = bool(claims[0].shared_key) and all(
            task.shared_key == claims[0].shared_key for task in claims
        )
        deployment_pair = (
            row_support_kind.get(ref) == "deployment"
            and {task.kind for task in claims}.issubset(
                {"frontend_deployment", "backend_deployment"}
            )
            and {task.kind for task in claims} == {"frontend_deployment", "backend_deployment"}
        )
        explicitly_related = all(
            left.activity_id in right.covered_by
            or right.activity_id in left.covered_by
            or bool(set(left.covered_by) & set(right.covered_by))
            for index, left in enumerate(claims)
            for right in claims[index + 1 :]
        )
        if not shared and not deployment_pair and not explicitly_related:
            details = "; ".join(
                f"{task.activity_id} '{task.name}' ({task.kind}, shared_key={task.shared_key!r}, incremental={task.incremental})"
                for task in claims
            )
            raise ValueError(
                f"Conflicting analyzed activities map to workbook row {ref}: {details}."
            )

    # Use the same table-aware classifier for support destinations everywhere.
    # Scanning all populated rows here used to reinterpret project metadata (for
    # example, "Database: PostgreSQL" above the table) as a second effort row.
    for ref, kind in row_support_kind.items():
        sheet_index, _, _ = row_values[ref]
        if output_columns[sheet_index] != (None, {}):
            supporting_candidate_refs.setdefault(kind, []).append(ref)
    supporting_candidate_refs = {
        key: list(dict.fromkeys(refs)) for key, refs in supporting_candidate_refs.items()
    }

    # Prefer the destination already validated against an analyzed support task.
    # This separates the shared activity's one write destination from other
    # rows that may mention the same supporting category.
    explicit_supporting_destinations: dict[str, list[str]] = {}
    for task in tasks:
        if task.kind not in SUPPORTING_ACTIVITY_KINDS:
            continue
        if not task.workbook_destination_ref:
            continue
        row_kind = row_support_kind.get(task.workbook_destination_ref)
        if row_kind:
            explicit_supporting_destinations.setdefault(row_kind, []).append(
                task.workbook_destination_ref
            )

    preserved_supporting_refs: dict[str, str] = {}
    if not recalculate:
        for key, support_rows in supporting_candidate_refs.items():
            for support_ref in support_rows:
                sheet_index, row_no, _ = row_values[support_ref]
                ws = wb.worksheets[sheet_index]
                total_col, tech_cols = output_columns[sheet_index]
                cached_ws = cached_wb.worksheets[sheet_index]
                technologies_by_col: dict[int, list[str]] = {}
                for technology, col in tech_cols.items():
                    technologies_by_col.setdefault(col, []).append(technology)
                column_values: dict[int, float] = {}
                for col in technologies_by_col:
                    if _has_vertical_merge(ws, row_no, col):
                        continue
                    raw = cached_ws.cell(row_no, col).value
                    if raw not in (None, ""):
                        try:
                            column_values[col] = float(raw)
                        except (TypeError, ValueError) as exc:
                            raise ValueError(
                                f"Existing supporting technology estimate '{key}' is not numeric."
                            ) from exc
                if any(value < 0 for value in column_values.values()):
                    raise ValueError(
                        f"Existing supporting technology estimate '{key}' cannot be negative."
                    )
                value = (
                    cached_ws.cell(row_no, total_col).value
                    if total_col is not None and not _has_vertical_merge(ws, row_no, total_col)
                    else None
                )
                if value in (None, "") and not column_values:
                    continue
                if key in preserved_supporting or key in preserved_supporting_technology:
                    raise ValueError(
                        f"Multiple existing workbook values map to supporting effort '{key}'."
                    )
                try:
                    value = float(value) if value not in (None, "") else sum(column_values.values())
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"Existing supporting estimate '{key}' is not numeric."
                    ) from exc
                if value < 0:
                    raise ValueError(f"Existing supporting estimate '{key}' cannot be negative.")
                if column_values and abs(sum(column_values.values()) - value) > 0.000001:
                    raise ValueError(
                        f"Existing supporting total and technology estimates conflict for '{key}'."
                    )
                preserved_supporting[key] = value
                preserved_supporting_refs[key] = support_ref
                if (
                    column_values
                    and all(len(technologies_by_col[col]) == 1 for col in column_values)
                    and not _technology_columns_share_merge(ws, row_no, set(technologies_by_col))
                ):
                    preserved_supporting_technology[key] = {
                        technologies_by_col[col][0]: hours for col, hours in column_values.items()
                    }

    for key, candidates in supporting_candidate_refs.items():
        explicit = list(dict.fromkeys(explicit_supporting_destinations.get(key, [])))
        existing_ref = preserved_supporting_refs.get(key)
        if len(explicit) > 1:
            raise ValueError(
                f"Supporting activity '{key}' maps to multiple workbook destinations: "
                f"{', '.join(explicit[:5])}."
            )
        if explicit and existing_ref and explicit[0] != existing_ref:
            raise ValueError(
                f"Existing supporting effort '{key}' is stored at {existing_ref}, but the "
                f"analyzed activity maps to {explicit[0]}; no existing value was moved."
            )
        destination = explicit[0] if explicit else existing_ref
        if destination is None and len(candidates) == 1:
            destination = candidates[0]
        if destination is None and len(candidates) > 1:
            raise ValueError(
                f"Supporting activity '{key}' has multiple possible workbook destinations: "
                f"{', '.join(candidates[:5])}. Map the shared activity to one canonical row."
            )
        if destination:
            supporting_refs[key] = [destination]

    # A generic Deployment row is a workbook-level destination for the two
    # approved deployment standards. Generate those canonical activities only
    # when the workbook explicitly declares that destination; the engine still
    # calculates each standard once and the writer combines them at that row.
    if supporting_refs.get("deployment"):
        deployment_refs = supporting_refs["deployment"]
        for kind in ("frontend_deployment", "backend_deployment"):
            if not any(task.kind == kind for task in tasks):
                tasks.append(
                    Task(
                        name=kind.replace("_", " ").title(),
                        kind=kind,
                        source_refs=deployment_refs,
                    )
                )

    if "ui_ux" in preserved_supporting:
        scope = scope.model_copy(update={"ui_ux_applicable": True})
    if "project_management" in preserved_supporting:
        scope = scope.model_copy(update={"project_management_applicable": True})
    if "database_design" in preserved_supporting and not any(
        task.kind == "database_design" for task in scope.tasks
    ):
        database_task = Task(
            name="Database Design",
            kind="database_design",
            source_refs=supporting_refs.get("database_design", []),
        )
        tasks.append(database_task)
        scope = scope.model_copy(update={"tasks": [*scope.tasks, database_task]})

    # Require traceable analysis for clearly populated feature rows. A blank,
    # single-cell label can be either a heading or a feature in an arbitrary
    # workbook; rows with descriptions or existing effort are distinguishable
    # and must not disappear from the ledger.
    covered_refs = {ref for task in tasks for ref in task.source_refs} | {
        ref for refs in supporting_refs.values() for ref in refs
    }
    unaccounted_rows: list[str] = []
    for sheet_index, (header_row, name_col) in sheet_name_headers.items():
        ws = wb.worksheets[sheet_index]
        total_col, tech_cols = output_columns[sheet_index]
        output_cols = set(tech_cols.values())
        if total_col is not None:
            output_cols.add(total_col)
        description_cols = {
            col for col, label in _column_headers(ws) if _norm(label) in DESCRIPTION_HEADERS
        }
        for row_no, cells in _populated_rows(ws).items():
            if row_no <= header_row:
                continue
            label = _activity_row_label(
                ws, row_no, sheet_activity_columns.get(sheet_index, [name_col])
            )
            if not label or _is_non_activity_row(cells):
                continue
            ref = f"S{sheet_index}R{row_no}"
            if coverage_refs is not None and ref not in coverage_refs:
                continue
            if ref in context_refs or ref in structural_refs:
                continue
            if ref in covered_refs:
                continue
            formula_outputs = any(ws.cell(row_no, col).data_type == "f" for col in output_cols)
            writable_outputs = any(
                ws.cell(row_no, col).data_type != "f"
                and (
                    ws.cell(row_no, col).value in (None, "")
                    or isinstance(ws.cell(row_no, col).value, (int, float))
                    or (
                        isinstance(ws.cell(row_no, col).value, str)
                        and _numeric_text(ws.cell(row_no, col).value)
                    )
                )
                for col in output_cols
            )
            if formula_outputs and not writable_outputs:
                continue
            description_present = any(
                ws.cell(row_no, col).value not in (None, "")
                and _norm(ws.cell(row_no, col).value) != _norm(label)
                for col in description_cols
            )
            existing_effort_present = any(
                ws.cell(row_no, col).data_type != "f"
                and ws.cell(row_no, col).value not in (None, "")
                for col in output_cols
            )
            if description_present or existing_effort_present:
                unaccounted_rows.append(f"{ref} '{label[:60]}'")
    if unaccounted_rows:
        raise ValueError(
            "Workbook feature rows with descriptions or existing effort were not represented in the analyzed scope: "
            + "; ".join(unaccounted_rows[:8])
            + ". Reanalyze the complete workbook; no partial estimate was generated."
        )

    assumptions = list(scope.assumptions)
    if any(task.source_refs for task in tasks):
        assumptions.append(
            "Workbook rows were mapped by contextual source references and validated against the sheet."
        )
    if contextual_refs_used:
        assumptions.append(
            "Project metadata above the activity table was retained as analysis context and excluded from estimate destinations."
        )
    if structural_refs_used:
        assumptions.append(
            "Structural heading rows were retained as context and excluded from estimate destinations."
        )
    if any(len(task.source_refs) > 1 for task in scope.tasks):
        assumptions.append(
            "Tasks linked to multiple workbook rows use the single most relevant row as their write destination to prevent duplicate effort."
        )
    has_support_rows = bool(supporting_refs)
    has_technology_output = any(bool(item[1]) for item in output_columns)
    return (
        scope.model_copy(
            update={
                "tasks": tasks,
                "assumptions": assumptions,
                "technology_column_mappings": [
                    TechnologyColumnMapping(column_label=label, technology=technology)
                    for technology, label in aliases.items()
                ],
                "supporting_source_refs": {
                    key: list(dict.fromkeys(refs)) for key, refs in supporting_refs.items()
                },
                "supporting_hours_by_technology": has_support_rows and has_technology_output,
            }
        ),
        preserved_hours,
        preserved_technology_hours,
        preserved_supporting,
        preserved_supporting_technology,
    )


def _match_line(label: str, module: str, lines: list[LedgerLine]) -> LedgerLine | None:
    def canonical(value: str) -> str:
        normalized = _norm(value)
        return next(
            (
                kind
                for kind, aliases in SUPPORTING_ACTIVITY_ALIASES.items()
                if normalized in aliases
            ),
            normalized,
        )

    normalized_label = canonical(label)
    ranked: list[tuple[float, LedgerLine]] = []
    for line in lines:
        candidates = [line.name, line.name + " " + line.module]
        candidate_norms = [canonical(candidate) for candidate in candidates]
        score = max(
            1.0 if normalized_label == candidate_norm else _similarity(label, candidate)
            for candidate_norm, candidate in zip(candidate_norms, candidates)
        )
        if score >= 0.88:
            ranked.append((score, line))
    if module:
        module_hits = [item for item in ranked if _norm(item[1].module) == _norm(module)]
        if module_hits:
            ranked = module_hits
    ranked.sort(key=lambda item: item[0], reverse=True)
    if not ranked:
        return None
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 0.08:
        raise ValueError(
            f"Workbook row '{label[:80]}' ambiguously matches multiple estimate lines."
        )
    return ranked[0][1]


def _match_lines(label: str, module: str, lines: list[LedgerLine]) -> list[LedgerLine]:
    normalized = _norm(label)
    deployment_aliases = SUPPORTING_ACTIVITY_ALIASES["deployment"]
    if normalized in deployment_aliases:
        deployments = [
            line
            for line in lines
            if line.category == "supporting" and "deployment" in _norm(line.name)
        ]
        if deployments:
            return deployments
    line = _match_line(label, module, lines)
    return [line] if line is not None else []


def _same_hours(value: object, expected: float) -> bool:
    try:
        return abs(float(value) - expected) < 0.000001
    except (TypeError, ValueError):
        return False


def _collapse_output_targets(ws, targets, context: str):
    """Collapse merged output aliases while reconciling totals with tech shares."""
    groups: dict[str, list[tuple[object, float, str, float]]] = {}
    include_preserved = any(len(target) > 3 for target in targets)
    for target in targets:
        cell, value, kind = target[:3]
        preserved = target[3] if len(target) > 3 else 0.0
        region = next((item for item in ws.merged_cells.ranges if cell.coordinate in item), None)
        key = f"merge:{region}" if region is not None else f"cell:{cell.coordinate}"
        groups.setdefault(key, []).append((cell, value, kind, preserved))
    collapsed = []
    for members in groups.values():
        totals = [value for _, value, kind, _ in members if kind == "total"]
        technologies = [value for _, value, kind, _ in members if kind == "technology"]
        preserved_totals = [value for _, _, kind, value in members if kind == "total"]
        preserved_technologies = [value for _, _, kind, value in members if kind == "technology"]
        if totals and technologies:
            total_value = sum(totals)
            technology_value = sum(technologies)
            if abs(total_value - technology_value) > 0.000001:
                raise ValueError(
                    f"{context}: merged total ({total_value:g}h) does not reconcile "
                    f"with technology allocations ({technology_value:g}h)."
                )
            if (
                preserved_totals
                and preserved_technologies
                and abs(sum(preserved_totals) - sum(preserved_technologies)) > 0.000001
            ):
                raise ValueError(
                    f"{context}: preserved total conflicts with its preserved technology allocations."
                )
            value = total_value
        elif totals:
            value = sum(totals)
        else:
            value = sum(technologies)
        anchor = _cell_anchor(ws, members[0][0])
        collapsed.append(
            (anchor, value, sum(preserved_totals or preserved_technologies))
            if include_preserved
            else (anchor, value)
        )
    return collapsed


def _cell_anchor(ws, cell):
    """Resolve a merged coordinate to the real cell that stores its value."""
    region = next((item for item in ws.merged_cells.ranges if cell.coordinate in item), None)
    if region is None:
        return cell
    return ws.cell(region.min_row, region.min_col)


def _has_vertical_merge(ws, row: int, col: int) -> bool:
    return any(
        region.min_row <= row <= region.max_row
        and region.min_col <= col <= region.max_col
        and region.max_row > region.min_row
        for region in ws.merged_cells.ranges
    )


def _technology_columns_share_merge(ws, row: int, columns: set[int]) -> bool:
    """Whether a shared cell spans more than one mapped technology column."""
    return any(
        region.min_row <= row <= region.max_row
        and sum(region.min_col <= col <= region.max_col for col in columns) > 1
        for region in ws.merged_cells.ranges
    )


def _validate_estimate(estimate: Estimate) -> None:
    for line in estimate.lines:
        if line.category not in {"development", "supporting"}:
            raise ValueError(
                f"Estimate line '{line.name}' has unsupported category '{line.category}'."
            )
        if not isfinite(line.final_hours) or line.final_hours < 0:
            raise ValueError(f"Estimate line '{line.name}' has invalid final hours.")
        if not isfinite(line.baseline_hours) or not isfinite(line.adjustment_hours):
            raise ValueError(f"Estimate line '{line.name}' has invalid ledger hours.")
        technology_total = sum(line.technology_hours.values())
        if any(not isfinite(value) or value < 0 for value in line.technology_hours.values()):
            raise ValueError(f"Estimate line '{line.name}' has invalid technology allocations.")
        if line.technology_hours and abs(technology_total - line.final_hours) > 0.000001:
            raise ValueError(
                f"Estimate line '{line.name}' technology allocations ({technology_total:g}h) "
                f"do not reconcile with its final hours ({line.final_hours:g}h)."
            )
    development = sum(line.final_hours for line in estimate.lines if line.category == "development")
    supporting = sum(line.final_hours for line in estimate.lines if line.category == "supporting")
    if abs(development - estimate.development_hours) > 0.000001:
        raise ValueError("Estimate ledger development subtotal does not reconcile.")
    if abs(supporting - sum(estimate.supporting.values())) > 0.000001:
        raise ValueError("Estimate ledger supporting subtotal does not reconcile.")
    if abs(development + supporting - estimate.grand_total_hours) > 0.000001:
        raise ValueError("Estimate ledger grand total does not reconcile.")
    if any(not isfinite(value) or value < 0 for value in estimate.supporting.values()):
        raise ValueError("Estimate supporting categories contain invalid hours.")
    if not all(
        isfinite(value) for value in (estimate.development_hours, estimate.grand_total_hours)
    ):
        raise ValueError("Estimate subtotal or grand total is not finite.")
    supporting_ledger = {
        _norm(line.name): line.final_hours
        for line in estimate.lines
        if line.category == "supporting"
    }
    expected_supporting = {
        _norm(key.replace("_", " ")): value for key, value in estimate.supporting.items()
    }
    if set(supporting_ledger) != set(expected_supporting) or any(
        abs(supporting_ledger[key] - value) > 0.000001 for key, value in expected_supporting.items()
    ):
        raise ValueError(
            "Estimate ledger supporting categories do not match the supporting totals."
        )


def _workbook_structure_signature(workbook) -> dict[str, object]:
    """Capture structures and formatting that writing estimate values must preserve."""
    return {
        "sheetnames": list(workbook.sheetnames),
        "sheets": {
            ws.title: {
                "dimensions": (ws.max_row, ws.max_column),
                "merges": {str(region) for region in ws.merged_cells.ranges},
                "formulas": {
                    cell.coordinate: cell.value
                    for cell in ws._cells.values()
                    if cell.data_type == "f"
                },
                "values": {cell.coordinate: cell.value for cell in ws._cells.values()},
                "styles": {cell.coordinate: cell.style_id for cell in ws._cells.values()},
                "freeze_panes": str(ws.freeze_panes) if ws.freeze_panes else None,
                "auto_filter": ws.auto_filter.ref,
                "sheet_state": ws.sheet_state,
            }
            for ws in workbook.worksheets
        },
    }


def _validate_sheet_totals(
    wb,
    estimate: Estimate,
    aliases: dict[str, str] | None = None,
    recalculate: bool = False,
) -> list[tuple[str, str, float, bool]]:
    checked: list[tuple[str, str, float, bool]] = []
    expected_values = {
        "grand": estimate.grand_total_hours,
        "development": estimate.development_hours,
        "supporting": sum(estimate.supporting.values()),
    }
    technologies = {
        technology
        for line in estimate.lines
        for technology in line.technology_hours
        if technology not in {"Cross-functional", "Unspecified"}
    }
    for ws in wb.worksheets:
        total_col, tech_cols = _output_columns(ws, technologies, aliases)
        for row_no, cells in _populated_rows(ws).items():
            total_type = next(
                (
                    TOTAL_VALUES.get(_norm(cell.value))
                    for cell in cells.values()
                    if _norm(cell.value) in TOTAL_VALUES
                ),
                None,
            )
            if total_type is None:
                continue
            expected = expected_values[total_type]
            targets: list[tuple[object, float, str]] = []
            if total_col is not None:
                targets.append((ws.cell(row_no, total_col), expected, "total"))
            category = {
                "grand": None,
                "development": "development",
                "supporting": "supporting",
            }[total_type]
            technology_values: dict[str, float] = {}
            for line in estimate.lines:
                if category is None or line.category == category:
                    for technology, hours in line.technology_hours.items():
                        if technology not in {"Cross-functional", "Unspecified"}:
                            technology_values[technology] = (
                                technology_values.get(technology, 0) + hours
                            )
            for technology, col in tech_cols.items():
                if technology in technology_values:
                    targets.append(
                        (ws.cell(row_no, col), technology_values[technology], "technology")
                    )
            if not targets:
                continue
            collapsed = _collapse_output_targets(
                ws, targets, f"Total row {row_no} on worksheet '{ws.title}'"
            )
            for cell, value in collapsed:
                if cell.data_type == "f":
                    # XLSX writers do not calculate formulas. Preserve the
                    # expression and request recalculation when Excel opens;
                    # a stale cached value is not evidence of a bad estimate.
                    checked.append((ws.title, cell.coordinate, value, True))
                else:
                    if cell.value not in (None, "") and not recalculate:
                        if not _same_hours(cell.value, value):
                            raise ValueError(
                                f"Existing total at {ws.title}!{cell.coordinate} "
                                f"({cell.value}) conflicts with the ledger total ({value}); "
                                "the workbook was not changed. Set recalculate=true to replace it."
                            )
                        checked.append((ws.title, cell.coordinate, value, False))
                        continue
                    cell.value = value
                    checked.append((ws.title, cell.coordinate, value, False))
    return checked


def _validate_destination_group(source_ref: str, lines: list[LedgerLine]) -> None:
    if len(lines) <= 1:
        return
    standard = [line for line in lines if line.standard_key]
    deployment_pair = (
        len(standard) == 2
        and {line.standard_key for line in standard}
        == {"frontend_deployment", "backend_deployment"}
        and len(standard) == len(lines)
    )
    explicit_increment = False
    if len(lines) > 1:
        canonical_lines = [line for line in lines if not line.incremental]
        increments = [line for line in lines if line.incremental]
        if len(canonical_lines) == 1 and increments:
            canonical = canonical_lines[0]
            canonical_ids = set(canonical.activity_aliases) | {canonical.activity_id}
            explicit_increment = all(
                bool(set(line.covered_by) & canonical_ids) for line in increments
            )
        elif not canonical_lines and increments:
            shared_parents = set(increments[0].covered_by)
            for line in increments[1:]:
                shared_parents.intersection_update(line.covered_by)
            explicit_increment = bool(shared_parents)
        if standard and len(standard) != len(lines):
            explicit_increment = explicit_increment and all(
                line.category == "development" for line in increments
            )
    if deployment_pair or explicit_increment:
        return
    details = "; ".join(
        f"{line.activity_id or line.name} '{line.name}' category={line.category} "
        f"standard={line.standard_key or '-'} incremental={line.incremental} "
        f"source_refs={','.join(line.source_refs) or '-'}"
        for line in lines
    )
    raise ValueError(
        f"Conflicting estimate destinations at workbook row {source_ref}: {details}. "
        "Map distinct activities to separate rows, or explicitly relate incremental work to its canonical standard activity."
    )


def plan_workbook_destinations(
    source: bytes,
    estimate: Estimate,
    technology_column_mappings: dict[str, str] | None = None,
) -> WorkbookDestinationPlan:
    """Resolve and validate every ledger line's workbook row before any workbook mutation."""
    _validate_estimate(estimate)
    wb = load_workbook(BytesIO(source), data_only=False)
    row_lines: dict[str, list[int]] = {}
    row_locations: dict[str, tuple[str, int]] = {}
    line_locations: dict[int, str] = {}
    line_objects = {id(line): index for index, line in enumerate(estimate.lines)}
    matched_indices: set[int] = set()
    unmapped_supporting: set[int] = set()
    mapped_sheets = 0

    for sheet_index, ws in enumerate(wb.worksheets):
        mapping = _header_map(ws, estimate, technology_column_mappings)
        if mapping is None:
            continue
        mapped_sheets += 1
        header_row, name_col, module_col, hours_col, tech_cols = mapping
        for row_no, cells in _populated_rows(ws).items():
            if row_no <= header_row:
                continue
            label = str(ws.cell(row_no, name_col).value or "").strip()
            row_text = " | ".join(str(cell.value).strip() for _, cell in sorted(cells.items()))
            if not label:
                label = row_text
            if not label:
                continue
            ref = f"S{sheet_index}R{row_no}"
            if _is_non_activity_row(cells):
                if any(
                    (line.destination_ref == ref)
                    or (not line.destination_ref and ref in line.source_refs)
                    for line in estimate.lines
                ):
                    raise ValueError(
                        f"Estimate destination {ref} is a total, note, or summary row and cannot receive task hours."
                    )
                continue
            direct = [
                line
                for line in estimate.lines
                if (line.destination_ref and line.destination_ref == ref)
                or (not line.destination_ref and ref in line.source_refs)
            ]
            row_estimates = direct
            if not row_estimates:
                candidates = [
                    line
                    for index, line in enumerate(estimate.lines)
                    if index not in matched_indices
                    and not line.source_refs
                    and not line.destination_ref
                ]
                module = str(ws.cell(row_no, module_col).value or "").strip() if module_col else ""
                row_estimates = _match_lines(label or row_text, module, candidates)
            if not row_estimates:
                continue
            indices = [line_objects[id(line)] for line in row_estimates]
            # Supporting effort remains in the authoritative ledger even when a
            # template has no semantically valid destination for it. Never push
            # cross-functional support hours into development technology columns.
            if hours_col is None:
                for index in tuple(indices):
                    line = estimate.lines[index]
                    allocations_fit = (
                        bool(line.technology_hours)
                        and all(
                            technology in tech_cols
                            for technology in line.technology_hours
                            if technology not in {"Cross-functional", "Unspecified"}
                        )
                        and not any(
                            technology in {"Cross-functional", "Unspecified"}
                            for technology in line.technology_hours
                        )
                    )
                    if line.category == "supporting" and not allocations_fit:
                        indices.remove(index)
                        unmapped_supporting.add(index)
                row_estimates = [estimate.lines[index] for index in indices]
                if not row_estimates:
                    continue
            if hours_col is None and not tech_cols:
                raise ValueError(
                    f"Workbook row {ref} has estimate lines but no validated output columns."
                )
            lines_for_row = [estimate.lines[index] for index in indices]
            _validate_destination_group(ref, lines_for_row)
            for index in indices:
                prior = line_locations.get(index)
                if prior and prior != ref:
                    line = estimate.lines[index]
                    raise ValueError(
                        f"Estimate line '{line.name}' ({line.activity_id}) maps to multiple workbook rows: {prior} and {ref}."
                    )
                line_locations[index] = ref
                matched_indices.add(index)
            planned_indices = row_lines.setdefault(ref, [])
            planned_indices.extend(index for index in indices if index not in planned_indices)
            row_locations[ref] = (ws.title, row_no)

    if mapped_sheets == 0:
        raise ValueError("Workbook has no recognized task and effort header row.")
    missing_development = [
        line.name
        for index, line in enumerate(estimate.lines)
        if index not in matched_indices
        and index not in unmapped_supporting
        and line.category == "development"
    ]
    missing_supporting = {
        index
        for index, line in enumerate(estimate.lines)
        if line.category == "supporting" and index not in matched_indices
    }
    unmapped_supporting.update(missing_supporting)
    if missing_development:
        raise ValueError(
            "Workbook rows could not be safely matched for development effort: "
            + ", ".join(missing_development[:5])
            + "."
        )

    destinations = [
        WorkbookDestination(
            source_ref=ref,
            worksheet=row_locations[ref][0],
            row=row_locations[ref][1],
            line_indices=indices,
        )
        for ref, indices in row_lines.items()
    ]
    return WorkbookDestinationPlan(
        workbook_sha256=hashlib.sha256(source).hexdigest(),
        estimate_sha256=hashlib.sha256(estimate.model_dump_json().encode()).hexdigest(),
        destinations=destinations,
        unmapped_supporting_indices=sorted(unmapped_supporting),
    )


def _validate_destination_plan_coverage(
    estimate: Estimate, destination_plan: WorkbookDestinationPlan
) -> None:
    refs = [item.source_ref for item in destination_plan.destinations]
    if len(refs) != len(set(refs)):
        raise ValueError("Workbook destination plan repeats a row destination.")
    indices = [
        index for destination in destination_plan.destinations for index in destination.line_indices
    ]
    if any(index < 0 or index >= len(estimate.lines) for index in indices):
        raise ValueError("Workbook destination plan references an invalid estimate line.")
    if any(
        index < 0 or index >= len(estimate.lines)
        for index in destination_plan.unmapped_supporting_indices
    ):
        raise ValueError(
            "Workbook destination plan references an invalid supporting estimate line."
        )
    mapped = set(indices)
    unmapped = set(destination_plan.unmapped_supporting_indices)
    if (
        len(indices) != len(set(indices))
        or len(unmapped) != len(destination_plan.unmapped_supporting_indices)
        or mapped & unmapped
        or mapped | unmapped != set(range(len(estimate.lines)))
        or any(estimate.lines[index].category != "supporting" for index in unmapped)
    ):
        raise ValueError(
            "Workbook destination plan must map every authoritative estimate line exactly once, with unmapped support explicitly accounted for."
        )


def _write_planned_workbook(
    source: bytes,
    estimate: Estimate,
    recalculate: bool = False,
    technology_column_mappings: dict[str, str] | None = None,
    destination_plan: WorkbookDestinationPlan | None = None,
) -> bytes:
    _validate_estimate(estimate)
    if destination_plan is None:
        raise ValueError("A validated workbook destination plan is required before writing.")
    if hashlib.sha256(source).hexdigest() != destination_plan.workbook_sha256:
        raise ValueError("Workbook destination plan does not match the supplied workbook.")
    if (
        hashlib.sha256(estimate.model_dump_json().encode()).hexdigest()
        != destination_plan.estimate_sha256
    ):
        raise ValueError(
            "Workbook destination plan does not match the authoritative estimate ledger."
        )
    _validate_destination_plan_coverage(estimate, destination_plan)
    planned_rows = {item.source_ref: item for item in destination_plan.destinations}
    wb = load_workbook(BytesIO(source))
    original_signature = _workbook_structure_signature(wb)
    cached_wb = load_workbook(BytesIO(source), data_only=True)
    lines = estimate.lines
    pending_writes: dict[tuple[str, str], tuple[object, float, float, list[str]]] = {}
    for sheet_index, ws in enumerate(wb.worksheets):
        mapping = _header_map(ws, estimate, technology_column_mappings)
        if mapping is None:
            continue
        header_row, name_col, _, hours_col, tech_cols = mapping
        for row_no, cells in _populated_rows(ws).items():
            if row_no <= header_row:
                continue
            label = str(ws.cell(row_no, name_col).value or "").strip()
            row_text = " | ".join(str(cell.value).strip() for _, cell in sorted(cells.items()))
            if not label:
                label = row_text
            if not label:
                continue
            ref = f"S{sheet_index}R{row_no}"
            destination = planned_rows.get(ref)
            if destination is None:
                continue
            if destination.worksheet != ws.title or destination.row != row_no:
                raise ValueError(
                    f"Workbook destination plan has inconsistent coordinates for row {ref}."
                )
            row_lines = [lines[index] for index in destination.line_indices]
            if not row_lines:
                continue
            row_hours = sum(line.final_hours for line in row_lines)
            target_cells: list[tuple[object, float, str, float]] = []
            if hours_col is not None:
                target_cells.append(
                    (
                        ws.cell(row_no, hours_col),
                        row_hours,
                        "total",
                        sum(line.existing_hours for line in row_lines),
                    )
                )
            if tech_cols:
                allocations: dict[str, float] = {}
                preserved_allocations: dict[str, float] = {}
                for line in row_lines:
                    for technology, hours in line.technology_hours.items():
                        if technology not in {"Cross-functional", "Unspecified"}:
                            allocations[technology] = allocations.get(technology, 0) + hours
                            if line.existing_hours:
                                preserved_allocations[technology] = (
                                    preserved_allocations.get(technology, 0) + hours
                                )
                if not allocations or any(
                    technology not in tech_cols for technology in allocations
                ):
                    raise ValueError(
                        f"Cannot safely allocate '{row_lines[0].name}' to the workbook's technology columns."
                    )
                target_cells.extend(
                    (
                        ws.cell(row_no, tech_cols[technology]),
                        hours,
                        "technology",
                        preserved_allocations.get(technology, 0.0),
                    )
                    for technology, hours in allocations.items()
                )
            if not target_cells:
                continue
            row_targets = _collapse_output_targets(
                ws, target_cells, f"Estimate row '{row_lines[0].name}'"
            )
            for cell, expected_hours, preserved_hours in row_targets:
                key = (ws.title, cell.coordinate)
                prior_cell, prior_hours, prior_preserved, labels = pending_writes.get(
                    key, (cell, 0.0, 0.0, [])
                )
                pending_writes[key] = (
                    prior_cell,
                    prior_hours + expected_hours,
                    prior_preserved + preserved_hours,
                    labels + [row_lines[0].name],
                )
    for (sheet_title, _), (cell, expected_hours, preserved_hours, labels) in pending_writes.items():
        label = ", ".join(dict.fromkeys(labels))[:120]
        if cell.data_type == "f":
            cached = cached_wb[sheet_title].cell(cell.row, cell.column).value
            if not _same_hours(cached, expected_hours):
                raise ValueError(
                    f"Formula cell for '{label}' cannot be verified against its combined estimate."
                )
            continue
        if cell.value not in (None, "") and not recalculate:
            if _same_hours(cell.value, expected_hours):
                continue
            if not preserved_hours or not _same_hours(cell.value, preserved_hours):
                raise ValueError(
                    f"Workbook already contains a different estimate for merged output "
                    f"'{cell.coordinate}' on worksheet '{sheet_title}' (mapped rows: {label}). "
                    "The existing value was preserved; set recalculate=true only to replace it."
                )
            cell.value = expected_hours
            continue
        cell.value = expected_hours
    checked_cells = [
        (sheet_title, cell.coordinate, expected_hours, cell.data_type == "f")
        for (sheet_title, _), (cell, expected_hours, _, _) in pending_writes.items()
    ]
    total_checks = _validate_sheet_totals(wb, estimate, technology_column_mappings, recalculate)
    checked_cells.extend(total_checks)
    if hasattr(wb, "calculation"):
        wb.calculation.fullCalcOnLoad = True
        wb.calculation.forceFullCalc = True
        wb.calculation.calcMode = "auto"
    output = BytesIO()
    wb.save(output)
    completed_bytes = output.getvalue()
    completed_wb = load_workbook(BytesIO(completed_bytes), data_only=False)
    completed_signature = _workbook_structure_signature(completed_wb)
    if completed_signature != original_signature:
        if completed_signature["sheetnames"] != original_signature["sheetnames"]:
            raise ValueError("Generated workbook changed the worksheet list or order.")
        for sheet_title in original_signature["sheets"]:
            expected = original_signature["sheets"][sheet_title]
            actual = completed_signature["sheets"].get(sheet_title)
            if actual is None:
                raise ValueError(f"Generated workbook removed worksheet '{sheet_title}'.")
            if expected["dimensions"] != actual["dimensions"]:
                raise ValueError(
                    f"Generated workbook changed worksheet dimensions on '{sheet_title}'."
                )
            if expected["merges"] != actual["merges"]:
                raise ValueError(
                    f"Generated workbook changed merged layout on worksheet '{sheet_title}'."
                )
            if expected["formulas"] != actual["formulas"]:
                raise ValueError(
                    f"Generated workbook changed formulas on worksheet '{sheet_title}'."
                )
            allowed_value_cells = {
                coordinate
                for checked_sheet, coordinate, _expected_value, _formula in checked_cells
                if checked_sheet == sheet_title
            }
            changed_values = [
                coordinate
                for coordinate, value in expected["values"].items()
                if value != actual["values"].get(coordinate)
                and coordinate not in allowed_value_cells
            ]
            if changed_values:
                raise ValueError(
                    f"Generated workbook changed existing input values on worksheet '{sheet_title}' at {', '.join(sorted(changed_values)[:5])}."
                )
            changed = [
                coordinate
                for coordinate in expected["styles"]
                if expected["styles"].get(coordinate) != actual["styles"].get(coordinate)
            ]
            if changed:
                raise ValueError(
                    f"Generated workbook changed cell formatting on worksheet '{sheet_title}' at "
                    + ", ".join(
                        f"{coordinate} ({expected['styles'].get(coordinate)!r}->{actual['styles'].get(coordinate)!r})"
                        for coordinate in sorted(changed)[:5]
                    )
                    + "."
                )
            if any(
                expected[key] != actual[key]
                for key in ("freeze_panes", "auto_filter", "sheet_state")
            ):
                raise ValueError(
                    f"Generated workbook changed worksheet settings on '{sheet_title}'."
                )
    source_merges = {
        ws.title: {str(region) for region in ws.merged_cells.ranges} for ws in wb.worksheets
    }
    for sheet_title, regions in source_merges.items():
        if {str(region) for region in completed_wb[sheet_title].merged_cells.ranges} != regions:
            raise ValueError(
                f"Generated workbook changed merged layout on worksheet '{sheet_title}'."
            )
    for sheet_title, coordinate, expected, is_formula in checked_cells:
        cell = completed_wb[sheet_title][coordinate]
        if is_formula:
            if cell.data_type != "f":
                raise ValueError(
                    f"Generated workbook did not preserve formula cell {sheet_title}!{coordinate}."
                )
        elif not _same_hours(cell.value, expected):
            raise ValueError(
                f"Generated workbook value at {sheet_title}!{coordinate} does not match "
                "the authoritative estimate ledger."
            )
    return completed_bytes


def fill_workbook(
    source: bytes,
    estimate: Estimate,
    recalculate: bool = False,
    technology_column_mappings: dict[str, str] | None = None,
    *,
    destination_plan: WorkbookDestinationPlan | None = None,
) -> bytes:
    """Plan destinations once, then apply the immutable plan to the workbook copy."""
    plan = destination_plan or plan_workbook_destinations(
        source, estimate, technology_column_mappings
    )
    return _write_planned_workbook(source, estimate, recalculate, technology_column_mappings, plan)
