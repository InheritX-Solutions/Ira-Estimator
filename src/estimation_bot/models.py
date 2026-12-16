"""Data shared by the estimation steps, and the estimate returned for every input format."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pydantic import BaseModel, Field


def trim(value: str, limit: int) -> str:
    value = re.sub(r"\s+", " ", value).strip()
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


@dataclass
class Column:
    label: str
    role: str


@dataclass
class Module:
    id: str
    section: str
    module: str
    description: str = ""
    items: list[tuple[str, str]] = field(default_factory=list)


MAX_ITEMS_SHOWN = 30
ITEM_DETAIL_CHARS = 180


def module_text(section: str, module: str, description: str, items: list, ident: str = "") -> str:
    """The one way a module is shown to the AI, for modules to estimate and for human examples.

    Identical rendering lets the AI compare like with like, so a module is not judged
    bigger just because it is written in more detail than the examples.
    """
    head = f"{ident} | " if ident else ""
    lines = [f"{head}section: {trim(section, 60) or '-'} | module: {trim(module, 120)}"]
    if description:
        lines.append(f"  about: {trim(description, 300)}")
    for entry in items[:MAX_ITEMS_SHOWN]:
        name, detail = (entry, "") if isinstance(entry, str) else (entry[0], entry[1])
        detail = trim(detail, ITEM_DETAIL_CHARS)
        lines.append(f"  - {trim(name, 80)}" + (f": {detail}" if detail and detail != name else ""))
    if len(items) > MAX_ITEMS_SHOWN:
        lines.append(f"  - … and {len(items) - MAX_ITEMS_SHOWN} more sub-items")
    return "\n".join(lines)


class EstimateLine(BaseModel):
    """Development hours for one module, by technology."""

    id: str
    section: str = ""
    module: str
    hours: dict[str, float]
    total: float
    reason: str = ""
    work_type: str = ""
    # Human hours before the AI-assisted productivity model (only when it applied).
    baseline_hours: dict[str, float] = Field(default_factory=dict)
    kept_existing: bool = False
    source_ref: str = ""


class Productivity(BaseModel):
    rule_version: str
    baseline_development_hours: float
    reduction_hours: float


class EffortRanges(BaseModel):
    """Display ranges (low, high) for Ballpark documents, matching the filled document."""

    grand_total: tuple[int, int]
    development_total: tuple[int, int]
    supporting_total: tuple[int, int]
    development_by_technology: dict[str, tuple[int, int]] = Field(default_factory=dict)
    supporting: dict[str, tuple[int, int]] = Field(default_factory=dict)


class Estimate(BaseModel):
    project_name: str
    overview: str = ""
    source: str  # "requirements", "sheet", or "ballpark"
    technologies: dict[str, str]  # technology -> role
    lines: list[EstimateLine]
    development_by_technology: dict[str, float]
    development_hours: float
    supporting: dict[str, float]
    grand_total_hours: float
    ranges: EffortRanges | None = None
    assumptions: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    productivity: Productivity | None = None
    standards: str = ""
    model: str = ""
    ai_calls: int = 0
    ai_cost_usd: float = 0.0
    elapsed_seconds: float = 0.0
    view_url: str = ""


def whole(value: float) -> int | float:
    return int(value) if float(value).is_integer() else round(value, 2)
