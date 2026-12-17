"""Read-only HTML preview renderer for completed .xlsx workbooks and .docx documents."""

from __future__ import annotations

from html import escape
from io import BytesIO

from docx import Document
from docx.oxml.ns import qn
from openpyxl import load_workbook

from .models import whole
from .sheet_formulas import SheetEvaluator, UnsupportedFormula
from .sheet_layout import _is_formula

_CSS = """
body{font-family:system-ui,-apple-system,sans-serif;margin:0;background:#f4f5f7;color:#1f2937}
.bar{position:sticky;top:0;background:#111827;color:#fff;padding:12px 20px;display:flex;justify-content:space-between;align-items:center;gap:12px;z-index:10}
.bar h1{font-size:15px;margin:0;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.btn{background:#2563eb;color:#fff;text-decoration:none;padding:7px 14px;border-radius:6px;font-size:13px;font-weight:500;white-space:nowrap}
.wrap{max-width:1100px;margin:20px auto;padding:0 16px 40px}
.sheet{background:#fff;border:1px solid #e5e7eb;border-radius:8px;margin-bottom:24px;overflow-x:auto;box-shadow:0 1px 2px rgba(0,0,0,.04)}
.sheet-title{padding:10px 14px;font-weight:600;font-size:14px;background:#f9fafb;border-bottom:1px solid #e5e7eb}
table{border-collapse:collapse;width:100%;font-size:13px}
td,th{border:1px solid #e5e7eb;padding:6px 10px;vertical-align:top;text-align:left}
td.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tr:first-child td{font-weight:600;background:#f9fafb}
.doc{max-width:820px;margin:24px auto;background:#fff;padding:36px 44px;border:1px solid #e5e7eb;border-radius:8px;box-shadow:0 1px 3px rgba(0,0,0,.05);line-height:1.55}
.doc h1{font-size:22px;margin:18px 0 8px;color:#111827}
.doc h2{font-size:17px;margin:16px 0 6px;color:#1f2937}
.doc h3{font-size:15px;margin:12px 0 4px;color:#374151}
.doc p{margin:6px 0}
.doc p.li{padding-left:20px;position:relative}
.doc p.li::before{content:"•";position:absolute;left:6px;color:#4b5563}
"""


def _shell(title: str, download_href: str, body: str) -> str:
    safe_title = escape(title)
    btn = (
        f'<a class="btn" href="{escape(download_href, quote=True)}">Download</a>'
        if download_href
        else ""
    )
    return (
        "<!doctype html><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{safe_title}</title><style>{_CSS}</style>"
        f'<div class="bar"><h1>{safe_title}</h1>{btn}</div>'
        f"{body}"
    )


def _format_cell(ws, cell, evaluator: SheetEvaluator) -> tuple[str, bool]:
    value = cell.value
    if value is None:
        return "", False
    if _is_formula(cell):
        try:
            evaluated = evaluator.evaluate(getattr(value, "text", value))
            return str(whole(evaluated)), True
        except UnsupportedFormula:
            return str(getattr(value, "text", value)), False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(whole(float(value))), True
    return str(value), False


def _render_xlsx(content: bytes) -> str:
    wb = load_workbook(BytesIO(content), data_only=False)
    parts = ['<div class="wrap">']
    for ws in wb.worksheets:
        evaluator = SheetEvaluator(ws)
        max_row = ws.max_row or 0
        max_col = ws.max_column or 0
        merged_spans: dict[tuple[int, int], tuple[int, int]] = {}
        covered: set[tuple[int, int]] = set()
        for m in ws.merged_cells.ranges:
            merged_spans[(m.min_row, m.min_col)] = (
                m.max_row - m.min_row + 1,
                m.max_col - m.min_col + 1,
            )
            for r in range(m.min_row, m.max_row + 1):
                for c in range(m.min_col, m.max_col + 1):
                    if (r, c) != (m.min_row, m.min_col):
                        covered.add((r, c))

        rows_html: list[str] = []
        for r in range(1, max_row + 1):
            cells_html: list[str] = []
            row_has_content = False
            for c in range(1, max_col + 1):
                if (r, c) in covered:
                    continue
                cell = ws.cell(r, c)
                text, is_num = _format_cell(ws, cell, evaluator)
                if text:
                    row_has_content = True
                attrs: list[str] = []
                if is_num:
                    attrs.append('class="num"')
                span = merged_spans.get((r, c))
                if span:
                    if span[0] > 1:
                        attrs.append(f'rowspan="{span[0]}"')
                    if span[1] > 1:
                        attrs.append(f'colspan="{span[1]}"')
                attr_str = (" " + " ".join(attrs)) if attrs else ""
                cells_html.append(f"<td{attr_str}>{escape(text)}</td>")
            if row_has_content or r <= 3:
                rows_html.append("<tr>" + "".join(cells_html) + "</tr>")

        parts.append(
            f'<div class="sheet"><div class="sheet-title">{escape(ws.title)}</div>'
            f"<table>{''.join(rows_html)}</table></div>"
        )
    parts.append("</div>")
    return "".join(parts)


def _render_docx(content: bytes) -> str:
    doc = Document(BytesIO(content))
    para_map = {p._p: p for p in doc.paragraphs}
    table_map = {t._tbl: t for t in doc.tables}
    parts = ['<div class="doc">']

    for child in doc.element.body:
        if child in para_map:
            p = para_map[child]
            text = p.text.strip()
            if not text:
                continue
            style_name = (getattr(p.style, "name", "") or "").casefold()
            runs_html: list[str] = []
            for r in p.runs:
                if not r.text:
                    continue
                chunk = escape(r.text)
                if r.bold:
                    color = (
                        r.font.color.rgb
                        if r.font.color and r.font.color.rgb
                        else None
                    )
                    if color:
                        chunk = f'<strong style="color:#{escape(str(color))}">{chunk}</strong>'
                    else:
                        chunk = f"<strong>{chunk}</strong>"
                runs_html.append(chunk)
            inner = "".join(runs_html) or escape(text)
            if "heading 1" in style_name or "title" in style_name:
                parts.append(f"<h1>{inner}</h1>")
            elif "heading 2" in style_name:
                parts.append(f"<h2>{inner}</h2>")
            elif "heading 3" in style_name:
                parts.append(f"<h3>{inner}</h3>")
            elif p._p.find(".//" + qn("w:numPr")) is not None or "bullet" in style_name:
                parts.append(f'<p class="li">{inner}</p>')
            else:
                parts.append(f"<p>{inner}</p>")
        elif child in table_map:
            t = table_map[child]
            t_rows = [
                "<tr>" + "".join(f"<td>{escape(c.text.strip())}</td>" for c in row.cells) + "</tr>"
                for row in t.rows
            ]
            parts.append(f"<table>{''.join(t_rows)}</table>")
    parts.append("</div>")
    return "".join(parts)


def render_preview_html(filename: str, content: bytes, *, download_href: str = "") -> str:
    """Render an escaped read-only HTML preview for a completed .xlsx or .docx file."""
    body = _render_docx(content) if filename.lower().endswith(".docx") else _render_xlsx(content)
    return _shell(filename, download_href, body)
