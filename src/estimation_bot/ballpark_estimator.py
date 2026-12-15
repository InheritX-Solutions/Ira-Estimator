"""Fill Ballpark Estimation Word (.docx) documents while preserving formatting."""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from io import BytesIO

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from .ballpark_layout import BallparkLayout
from .models import whole


@dataclass
class BallparkFillPlan:
    ranges: dict[int, tuple[int, int]]  # paragraph_index -> (low, high)
    recalculate: bool = False


def to_range(hours: float) -> tuple[int, int]:
    """Convert point hours to a realistic ballpark range (single value for small tasks)."""
    if hours <= 0:
        return (0, 0)
    rounded = whole(hours)
    if rounded <= 0:
        return (0, 0)
    if rounded < 15:
        return (rounded, rounded)
    low = max(1, math.floor(rounded * 0.95))
    high = max(low, math.ceil(rounded * 1.05))
    return (low, high)


def format_range(low: int, high: int) -> str:
    """Format (low, high) as '120-130 hrs', '8 hrs', or '' when non-applicable."""
    if low <= 0 and high <= 0:
        return ""
    if low == high:
        return f"{low} hrs"
    return f"{low}-{high} hrs"


def _run_text(r_elem) -> str:
    return "".join(t.text or "" for t in r_elem.findall(qn("w:t")))


def _set_run_text(r_elem, text: str) -> None:
    for t in list(r_elem.findall(qn("w:t"))):
        r_elem.remove(t)
    t_elem = OxmlElement("w:t")
    t_elem.set(qn("xml:space"), "preserve")
    t_elem.text = text
    r_elem.append(t_elem)


def _plain_unit_rpr(label_rpr):
    """Clone label rPr without bold/accent-color for the trailing 'hrs' unit."""
    if label_rpr is None:
        return None
    cloned = copy.deepcopy(label_rpr)
    for tag in ("w:b", "w:bCs", "w:color"):
        elem = cloned.find(qn(tag))
        if elem is not None:
            cloned.remove(elem)
    return cloned


def _write_slot(paragraph, formatted_value: str) -> None:
    """Update the value after ':' in a paragraph while preserving pPr, numPr, and rPr."""
    p_elem = paragraph._p
    runs = list(p_elem.findall(qn("w:r")))
    if not runs:
        return

    colon_run = None
    colon_pos = -1
    for run in runs:
        txt = _run_text(run)
        if ":" in txt:
            colon_run = run
            colon_pos = txt.index(":")
            break
    if colon_run is None:
        return

    colon_idx = runs.index(colon_run)
    unit_rpr = None
    for trailing in runs[colon_idx + 1 :]:
        txt = _run_text(trailing)
        if "hrs" in txt.casefold() or "hour" in txt.casefold():
            rpr = trailing.find(qn("w:rPr"))
            if rpr is not None:
                unit_rpr = copy.deepcopy(rpr)
        p_elem.remove(trailing)

    prefix = _run_text(colon_run)[: colon_pos + 1]
    label_rpr = colon_run.find(qn("w:rPr"))

    if not formatted_value:
        _set_run_text(colon_run, prefix + " ")
        return

    _set_run_text(colon_run, prefix)
    number_part, _, unit_part = formatted_value.partition(" ")

    num_run = OxmlElement("w:r")
    if label_rpr is not None:
        num_run.append(copy.deepcopy(label_rpr))
    _set_run_text(num_run, f" {number_part}")
    p_elem.append(num_run)

    if unit_part:
        unit_run = OxmlElement("w:r")
        effective_unit_rpr = unit_rpr if unit_rpr is not None else _plain_unit_rpr(label_rpr)
        if effective_unit_rpr is not None:
            unit_run.append(effective_unit_rpr)
        _set_run_text(unit_run, f" {unit_part}")
        p_elem.append(unit_run)


def fill_ballpark(source: bytes, layout: BallparkLayout, plan: BallparkFillPlan) -> bytes:
    """Fill estimated hour ranges into the Ballpark .docx and return the updated bytes."""
    document = Document(BytesIO(source))
    paragraphs = list(document.paragraphs)
    for slot in layout.slots:
        if not plan.recalculate and slot.existing_range is not None and slot.section != "total":
            continue
        rng = plan.ranges.get(slot.paragraph_index)
        if rng is None:
            continue
        _write_slot(paragraphs[slot.paragraph_index], format_range(*rng))

    output = BytesIO()
    document.save(output)
    return output.getvalue()
