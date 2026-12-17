"""Write estimated hours into an estimate sheet, and verify the result.

Hours go into the template's own cells (the top cell of each merged block).
Formulas, merged cells, formatting and hours a person already entered are
kept. Totals come from the sheet's own formulas when it has them, so the
card and the sheet always agree. The finished file is re-opened and checked
before it is returned.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from io import BytesIO

from openpyxl import load_workbook

from .analyzer import InsufficientRequirements
from .models import EstimateLine, whole
from .sheet_formulas import SheetEvaluator, UnsupportedFormula
from .sheet_layout import OutputColumn, SheetLayout, SupportRow, _is_formula, _number
from .standards import ESTIMATED_KINDS, PERCENT_KINDS, percentage_base, percentage_hours


@dataclass
class FillPlan:
    """What to write: development hours per module and supporting hours per kind."""

    hours: dict[str, dict[str, float]]  # module id -> technology label -> hours
    supporting: dict[str, dict[str, float]]  # kind -> technology label -> hours
    reasons: dict[str, str] = field(default_factory=dict)
    work_types: dict[str, str] = field(default_factory=dict)
    baseline: dict[str, dict[str, float]] = field(default_factory=dict)
    recalculate: bool = False


@dataclass
class FillResult:
    content: bytes
    lines: list[EstimateLine]
    development: dict[str, float]
    supporting: dict[str, float]
    grand_total: float
    verified: bool
    notes: list[str]
    cell_writes: dict[tuple[str, str], float | int | str] = field(default_factory=dict)


def supporting_rows_to_estimate(layouts: list[SheetLayout], recalculate: bool) -> list[str]:
    """Supporting kinds whose sheet rows need hours (no formula, empty or recalculating)."""
    kinds: list[str] = []
    for kind in ESTIMATED_KINDS:
        rows = [layout.support[kind] for layout in layouts if kind in layout.support]
        if any(not row.has_formula and (recalculate or not row.existing) for row in rows):
            kinds.append(kind)
    return kinds


def _clear_numbers(ws, columns: list[OutputColumn], first_row: int, last_row: int) -> list[str]:
    cleared: list[str] = []
    for row in range(first_row, last_row + 1):
        for column in columns:
            cell = ws.cell(row, column.index)
            if not _is_formula(cell) and _number(cell.value) is not None:
                cell.value = None
                cleared.append(cell.coordinate)
    return cleared


def _sum_formulas(evaluator: SheetEvaluator, cells: list[str], ws) -> float:
    return sum(evaluator.evaluate(ws[cell].value) for cell in dict.fromkeys(cells))


class _Sheet:
    """Fills one worksheet."""

    def __init__(self, ws, layout: SheetLayout, plan: FillPlan, used_kinds: set[str]):
        self.ws = ws
        self.layout = layout
        self.plan = plan
        self.used_kinds = used_kinds
        self.written: dict[str, float] = {}
        self.cleared: list[str] = []
        self.notes: list[str] = []
        self.lines: list[EstimateLine] = []
        self.verified = True
        self.output_columns = [
            *layout.columns,
            *([layout.total_column] if layout.total_column else []),
        ]
        self.label_by_col = {column.index: column.label for column in self.output_columns}
        recalc = plan.recalculate
        self.kept = {
            unit.targets[col] for unit in layout.units if not recalc for col in unit.existing
        }
        self.pending: dict[str, float] = defaultdict(float)
        self.development: dict[str, float] = defaultdict(float)
        self.supporting: dict[str, float] = {}

    def fill(self) -> float:
        self._modules()
        self._estimated_rows()
        for coordinate, value in self.pending.items():
            if _is_formula(self.ws[coordinate]):
                raise ValueError(
                    f"Hours for {self.ws.title}!{coordinate} would overwrite a formula."
                )
            value += _number(self.ws[coordinate].value) or 0
            self.ws[coordinate].value = whole(value)
            self.written[coordinate] = value
        self._formula_rows(ESTIMATED_KINDS)
        self._percent_rows()
        computed = sum(self.development.values()) + sum(self.supporting.values())
        return self._grand_total(computed)

    def _modules(self) -> None:
        layout, plan, total_column = self.layout, self.plan, self.layout.total_column
        for unit in layout.units:
            preserved = bool(unit.existing) and not plan.recalculate
            unit_hours: dict[str, float] = {}
            if preserved:
                unit_hours = {self.label_by_col[col]: value for col, value in unit.existing.items()}
            else:
                if unit.existing:
                    self.cleared.extend(
                        _clear_numbers(self.ws, self.output_columns, unit.first_row, unit.last_row)
                    )
                proposed = plan.hours.get(unit.id, {})
                for column in layout.columns:
                    value = float(proposed.get(column.label, 0))
                    if value <= 0:
                        continue
                    if column.index in unit.formula_columns:
                        self.notes.append(
                            f"'{unit.module}' has a formula in the {column.label} column; left unchanged."
                        )
                        continue
                    if unit.targets[column.index] in self.kept:
                        self.notes.append(
                            f"'{unit.module}' shares a merged {column.label} cell that is already "
                            "filled; left unchanged."
                        )
                        continue
                    self.pending[unit.targets[column.index]] += value
                    unit_hours[column.label] = value
                if total_column and unit_hours and total_column.index not in unit.formula_columns:
                    target = unit.targets[total_column.index]
                    if target not in self.kept:
                        self.pending[target] += sum(unit_hours.values())
            unit_hours = {label: value for label, value in unit_hours.items() if value > 0}
            for label, value in unit_hours.items():
                self.development[label] += value
            if not unit_hours:
                continue
            baseline = plan.baseline.get(unit.id, {}) if not preserved else {}
            self.lines.append(
                EstimateLine(
                    id=unit.id,
                    section=unit.section or layout.title,
                    module=unit.module or layout.title,
                    hours=unit_hours,
                    total=sum(unit_hours.values()),
                    reason="Hours already in the sheet were kept"
                    if preserved
                    else plan.reasons.get(unit.id, ""),
                    work_type="" if preserved else plan.work_types.get(unit.id, ""),
                    baseline_hours={k: v for k, v in baseline.items() if k in unit_hours},
                    kept_existing=preserved,
                    source_ref=unit.source_ref,
                )
            )

    def _estimated_rows(self) -> None:
        total_column = self.layout.total_column
        for kind in ESTIMATED_KINDS:
            row = self.layout.support.get(kind)
            if row is None or row.has_formula:
                continue
            if row.existing and not self.plan.recalculate:
                self.supporting[kind] = sum(row.existing.values())
                continue
            if kind in self.used_kinds:
                continue  # Already placed on an earlier sheet of this workbook.
            self.used_kinds.add(kind)
            if row.existing:
                self.cleared.extend(
                    _clear_numbers(self.ws, self.output_columns, row.row, row.row)
                )
            planned = self.plan.supporting.get(kind, {})
            values = {
                column.index: float(planned.get(column.label, 0))
                for column in self.layout.columns
                if planned.get(column.label, 0) > 0
            }
            for col, value in values.items():
                self.pending[row.targets[col]] += value
            if total_column and values:
                self.pending[row.targets[total_column.index]] += sum(values.values())
            if values:
                self.supporting[kind] = sum(values.values())

    def _evaluate(self, row: SupportRow) -> float:
        try:
            return _sum_formulas(SheetEvaluator(self.ws), row.formula_cells, self.ws)
        except UnsupportedFormula:
            self.verified = False
            return 0.0

    def _formula_rows(self, kinds) -> None:
        for kind in kinds:
            row = self.layout.support.get(kind)
            if row is not None and row.has_formula:
                self.supporting[kind] = self._evaluate(row)

    def _percent_rows(self) -> None:
        summary_column = (self.layout.total_column or self.layout.columns[0]).index
        base = percentage_base(sum(self.development.values()), self.supporting)
        for kind in PERCENT_KINDS:
            row = self.layout.support.get(kind)
            if row is None:
                continue
            if row.has_formula:
                self.supporting[kind] = self._evaluate(row)
            elif row.existing and not self.plan.recalculate:
                self.supporting[kind] = sum(row.existing.values())
            else:
                if row.existing:
                    _clear_numbers(self.ws, self.output_columns, row.row, row.row)
                value = percentage_hours(kind, base)
                if value > 0:
                    self.ws[row.targets[summary_column]].value = whole(value)
                    self.written[row.targets[summary_column]] = value
                    self.supporting[kind] = value

    def _grand_total(self, computed: float) -> float:
        """Use the sheet's own total row when it has one; write it when it is blank."""
        ws, layout = self.ws, self.layout
        total_row = layout.support.get("total")
        formula_cells: list[str] = []
        if total_row is not None and total_row.has_formula:
            formula_cells = total_row.formula_cells
        elif total_row is not None:
            target = total_row.targets[(layout.total_column or layout.columns[0]).index]
            previous = sum(total_row.existing.values())
            if previous and abs(previous - computed) > 0.5:
                self.notes.append(
                    f"The sheet's total was updated from {previous:g}h to {computed:g}h."
                )
            ws[target].value = whole(computed)
            self.written[target] = computed
            return computed
        else:
            last_support = max((row.row for row in layout.support.values()), default=0)
            after = [row for row in layout.formula_rows if row > last_support]
            if after and last_support:
                formula_cells = [
                    ws.cell(after[-1], column.index).coordinate
                    for column in layout.columns
                    if _is_formula(ws.cell(after[-1], column.index))
                ]
        if not formula_cells:
            return computed
        try:
            sheet_total = _sum_formulas(SheetEvaluator(ws), formula_cells, ws)
        except UnsupportedFormula:
            self.verified = False
            self.notes.append(
                "The sheet's total formula could not be checked; open the sheet to confirm it."
            )
            return computed
        if abs(sheet_total - computed) > 0.5:
            self.notes.append(
                f"The sheet's total formula ({sheet_total:g}h) differs from the calculated total "
                f"({computed:g}h); the sheet's total is shown."
            )
        return sheet_total


def _formula_cells(workbook) -> dict[tuple[str, str], str]:
    return {
        (ws.title, cell.coordinate): str(getattr(cell.value, "text", cell.value))
        for ws in workbook.worksheets
        for cell in ws._cells.values()
        if _is_formula(cell)
    }


def _merges(workbook) -> dict[str, set[str]]:
    return {ws.title: {str(item) for item in ws.merged_cells.ranges} for ws in workbook.worksheets}


def _verify(content: bytes, writes: dict[str, dict[str, float]], formulas, merges) -> None:
    """Re-open the finished file and confirm nothing unexpected changed."""
    workbook = load_workbook(BytesIO(content), data_only=False)
    for title, cells in writes.items():
        for coordinate, expected in cells.items():
            actual = _number(workbook[title][coordinate].value)
            if actual is None or abs(actual - expected) > 0.001:
                raise ValueError(
                    f"The completed sheet failed verification at {title}!{coordinate}."
                )
    if _formula_cells(workbook) != formulas:
        raise ValueError("The completed sheet failed verification: formulas changed.")
    if _merges(workbook) != merges:
        raise ValueError("The completed sheet failed verification: merged cells changed.")


def fill_workbook(workbook, layouts: list[SheetLayout], plan: FillPlan) -> FillResult:
    formulas = _formula_cells(workbook)
    merges = _merges(workbook)
    writes: dict[str, dict[str, float]] = {}
    cell_writes: dict[tuple[str, str], float | int | str] = {}
    lines: list[EstimateLine] = []
    notes: list[str] = []
    development: dict[str, float] = defaultdict(float)
    supporting: dict[str, float] = defaultdict(float)
    used_kinds: set[str] = set()
    grand_total = 0.0
    verified = True
    for layout in layouts:
        sheet = _Sheet(workbook.worksheets[layout.sheet_index], layout, plan, used_kinds)
        grand_total += sheet.fill()
        writes[sheet.ws.title] = sheet.written
        for coord in sheet.cleared:
            if coord not in sheet.written:
                cell_writes[(sheet.ws.title, coord)] = ""
        for coord, value in sheet.written.items():
            cell_writes[(sheet.ws.title, coord)] = whole(value)
        lines += sheet.lines
        notes += sheet.notes
        for label, value in sheet.development.items():
            development[label] += value
        for kind, value in sheet.supporting.items():
            supporting[kind] += value
        verified = verified and sheet.verified
    if not lines and not supporting:
        raise InsufficientRequirements("The sheet has no modules or standard rows to estimate.")
    if not any(writes.values()):
        notes.append("Every hour in the sheet was already filled, so nothing was changed.")
    workbook.calculation.fullCalcOnLoad = True
    buffer = BytesIO()
    workbook.save(buffer)
    content = buffer.getvalue()
    _verify(content, writes, formulas, merges)
    return FillResult(
        content=content,
        lines=lines,
        development=dict(development),
        supporting={kind: value for kind, value in supporting.items() if value},
        grand_total=grand_total,
        verified=verified,
        notes=notes,
        cell_writes=cell_writes,
    )
