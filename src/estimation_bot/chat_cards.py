"""Google Chat Cards v2: welcome, processing, error and the estimate result."""

import json
import re
from html import escape

from .ballpark_estimator import format_range
from .config import settings
from .standards import SUPPORT_TITLES

CARD_ID = "estimator-status"


def short_reference(request_id: str) -> str:
    """Return a concise user-facing reference derived from the internal UUID."""
    token = re.sub(r"[^a-zA-Z0-9]", "", request_id).upper()
    return f"EST-{token[:12]}"


def _text(value: object) -> str:
    return escape(str(value or "")).replace("\n", "<br>")


def _paragraph(value: object) -> dict:
    return {"textParagraph": {"text": _text(value)}}


def _decorated(icon: str, value: object, *, bottom_label: str = "") -> dict:
    item = {"startIcon": {"knownIcon": icon}, "text": _text(value)}
    if bottom_label:
        item["bottomLabel"] = _text(bottom_label)
    return {"decoratedText": item}


def _section(title: str, widgets: list[dict], *, collapsible: bool = False) -> dict:
    section = {"header": title, "widgets": widgets}
    if collapsible:
        section["collapsible"] = True
        section["uncollapsibleWidgetsCount"] = min(1, len(widgets))
    return section


def _message(title: str, subtitle: str, sections: list[dict], fallback: str) -> dict:
    message = {
        "fallbackText": fallback[:1000],
        "cardsV2": [
            {
                "cardId": CARD_ID,
                "card": {
                    "header": {"title": title[:64], "subtitle": subtitle[:128]},
                    "sections": sections,
                },
            }
        ],
    }
    # Chat messages have a 32 KB size limit. Trim optional copy before delivery.
    while len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > 30_000:
        paragraphs = [
            widget["textParagraph"]
            for section in message["cardsV2"][0]["card"]["sections"]
            for widget in section.get("widgets", [])
            if "textParagraph" in widget
        ]
        largest = max(paragraphs, key=lambda item: len(item["text"]), default=None)
        if largest is None or len(largest["text"]) < 64:
            break
        largest["text"] = largest["text"][: max(32, len(largest["text"]) * 3 // 4)] + "…"
    return message


def _hours(value: float) -> str:
    value = round(float(value), 2)
    text = f"{value:,.0f}" if value.is_integer() else f"{value:,.2f}".rstrip("0").rstrip(".")
    return f"{text} hrs"


def _display_hours(value: float, rng: tuple[int, int] | None = None) -> str:
    if rng is not None:
        return format_range(*rng) or "0 hrs"
    return _hours(value)


def welcome_card() -> dict:
    title = "Welcome to Ira"
    subtitle = "Project effort, clearly explained"
    intro = "Describe the project or attach a supported requirements file."
    sections = [
        _section(
            "Get started",
            [
                _decorated("DESCRIPTION", intro),
                _paragraph(
                    "Supported: chat text, PDF, Word, Markdown, CSV, text and Excel files, and "
                    "Google Docs or Sheets links."
                ),
            ],
        ),
        _section(
            "What you’ll receive",
            [
                _paragraph(
                    "Total effort with development by technology, supporting effort (setup, "
                    "database design, deployment, design, project management, QA) and the "
                    "assumptions made. Attach an Excel estimate sheet to get a completed copy."
                )
            ],
            collapsible=True,
        ),
    ]
    return _message(title, subtitle, sections, f"{title}. {intro}")


def processing_card(request_id: str) -> dict:
    reference = short_reference(request_id)
    title = "Ira · Preparing estimate"
    subtitle = "Reviewing your requirements"
    sections = [
        _section(
            "In progress",
            [
                _decorated("CLOCK", "Reading the requirements and estimating each module."),
                _paragraph(f"Reference: {reference}"),
            ],
        )
    ]
    return _message(
        title, subtitle, sections, f"Ira is preparing your result. Reference: {reference}"
    )


def error_card(message: str, request_id: str) -> dict:
    reference = short_reference(request_id)
    safe_message = (message or "The request could not be completed.").strip()[:1000]
    sections = [
        _section(
            "What happened",
            [
                _paragraph(safe_message),
                _paragraph(
                    "Please review the request and try again. If the issue continues, share the reference with your administrator."
                ),
            ],
        ),
        _section("Reference", [_paragraph(reference)], collapsible=True),
    ]
    return _message(
        "Ira · Couldn’t complete the request",
        "No estimate was delivered",
        sections,
        f"Ira could not complete this request. Reference: {reference}",
    )


def estimate_card(
    estimate,
    *,
    download_url: str = "",
    download_expiry: str = "",
    filename: str = "",
    view_url: str = "",
) -> dict:
    support_total = sum(estimate.supporting.values())
    ranges = getattr(estimate, "ranges", None)
    total_text = _display_hours(estimate.grand_total_hours, ranges.grand_total if ranges else None)
    dev_text = _display_hours(estimate.development_hours, ranges.development_total if ranges else None)
    supp_text = _display_hours(support_total, ranges.supporting_total if ranges else None)
    summary = [
        _decorated("DESCRIPTION", f"Project · {estimate.project_name}"),
        _decorated(
            "STAR",
            f"Total effort · {total_text}",
            bottom_label=f"Development {dev_text}  ·  Supporting {supp_text}",
        ),
    ]
    if estimate.overview:
        summary.insert(1, _paragraph(estimate.overview[:600]))
    if estimate.productivity is not None:
        summary.append(
            _paragraph(
                f"AI-assisted productivity ({estimate.productivity.rule_version}) applied once: "
                f"{_hours(estimate.productivity.reduction_hours)} less than the human estimate "
                f"of {_hours(estimate.productivity.baseline_development_hours)} for new modules."
            )
        )
    sections = [_section("Summary", summary)]
    if download_url:
        is_doc = filename.lower().endswith(".docx")
        section_title = "Completed document" if is_doc else "Completed sheet"
        button_text = "Download completed document" if is_doc else "Download completed sheet"
        view_text = "View document" if is_doc else "View sheet"
        effective_view = view_url or str(getattr(estimate, "view_url", "") or "")
        buttons = [
            {
                "text": button_text,
                "onClick": {"openLink": {"url": download_url}},
            }
        ]
        if effective_view:
            buttons.append(
                {
                    "text": view_text,
                    "onClick": {"openLink": {"url": effective_view}},
                }
            )
        sections.append(
            _section(
                section_title,
                [
                    _decorated(
                        "DESCRIPTION",
                        filename[:160] or section_title,
                        bottom_label=f"Link expires {download_expiry}" if download_expiry else "",
                    ),
                    {"buttonList": {"buttons": buttons}},
                ],
            )
        )
    technology = [
        _decorated(
            "DESCRIPTION",
            f"{name} · {_display_hours(hours, ranges.development_by_technology.get(name) if ranges else None)}",
        )
        for name, hours in estimate.development_by_technology.items()
    ] or [_paragraph("No development effort was identified.")]
    sections.append(_section("Development by technology", technology))
    support = [
        _decorated(
            "CLOCK",
            f"{SUPPORT_TITLES.get(kind, kind)} · {_display_hours(hours, ranges.supporting.get(kind) if ranges else None)}",
        )
        for kind, hours in estimate.supporting.items()
    ] or [_paragraph("No supporting effort applies.")]
    sections.append(_section("Supporting effort", support, collapsible=True))
    flags = [*estimate.assumptions, *estimate.notes][:10]
    if flags:
        sections.append(
            _section(
                "Assumptions and notes",
                [_paragraph("\n".join(f"• {item}" for item in flags))],
                collapsible=True,
            )
        )
    if settings.show_ai_cost_in_card:
        calls = int(getattr(estimate, "ai_calls", 0) or 0)
        cost = float(getattr(estimate, "ai_cost_usd", 0.0) or 0.0)
        elapsed = float(getattr(estimate, "elapsed_seconds", 0.0) or 0.0)
        model = str(getattr(estimate, "model", "") or "").strip()
        cost_label = (
            "API cost · $0.0000 (cached)"
            if calls == 0 and cost == 0
            else f"API cost · ${cost:.4f}"
        )
        detail = f"{calls} AI {'call' if calls == 1 else 'calls'} · {elapsed:.1f}s"
        if model:
            detail += f" · {model}"
        sections.append(
            _section("AI usage", [_decorated("DESCRIPTION", cost_label, bottom_label=detail)])
        )
    fallback = (
        f"{estimate.project_name}: total {total_text}; development "
        f"{dev_text}; supporting {supp_text}."
    )
    is_doc = filename.lower().endswith(".docx")
    ready_label = "document" if is_doc else "sheet"
    subtitle = f"Estimate ready · {ready_label} ready to download" if download_url else "Estimate ready"
    return _message("Ira · Estimate complete", subtitle, sections, fallback)


SPACE_PAGE_SIZE = 5


def space_files_card(
    items: list[dict],
    *,
    space_name: str,
    page: int = 0,
    excluded_completed: int = 0,
    next_page_token: str = "",
    error: str = "",
) -> dict:
    """Interactive paginated picker listing unestimated documents in a Google Chat Space."""
    intro = "Hey, I am Ira! Let me know which document or sheet you would like to calculate the estimation for."
    if error == "permission_denied":
        body = (
            "Space history discovery isn't enabled for this workspace yet (requires one-time "
            "Google Workspace administrator approval). You can still attach a file or paste a "
            "Google Docs/Sheets link directly in your message."
        )
        return _message(
            "Ira · Space documents",
            "Admin approval needed for history",
            [_section("Available documents", [_paragraph(intro), _paragraph(body)])],
            f"{intro} {body}",
        )
    if error:
        body = (
            "I couldn't load the space document history right now. You can still attach a file "
            "or paste a Google Docs/Sheets link directly."
        )
        return _message(
            "Ira · Space documents",
            "History temporarily unavailable",
            [_section("Available documents", [_paragraph(intro), _paragraph(body)])],
            f"{intro} {body}",
        )

    if not items:
        if excluded_completed > 0:
            body = (
                f"All {excluded_completed} supported document(s) found in this space have already "
                "been estimated. Share a new document, update an existing one, or attach/link it "
                "with 'recalculate' to re-estimate."
            )
            subtitle = "All discovered documents estimated"
        else:
            body = (
                "I didn't find any supported documents, spreadsheets, or links in this space yet. "
                "Attach a file (.xlsx, .docx, .pdf, .md, .csv) or paste a Google Docs/Sheets link "
                "anytime to get started."
            )
            subtitle = "No supported documents found"
        widgets = [_paragraph(intro), _paragraph(body)]
        if next_page_token:
            widgets.append(
                {
                    "buttonList": {
                        "buttons": [
                            {
                                "text": "Load older messages",
                                "onClick": {
                                    "action": {
                                        "function": "browse_space_files",
                                        "parameters": [
                                            {"key": "space_name", "value": space_name},
                                            {"key": "page", "value": "0"},
                                            {"key": "page_token", "value": next_page_token},
                                        ],
                                    }
                                },
                            }
                        ]
                    }
                }
            )
        return _message(
            "Ira · Space documents",
            subtitle,
            [_section("Available documents", widgets)],
            f"{intro} {body}",
        )

    total_pages = max(1, (len(items) + SPACE_PAGE_SIZE - 1) // SPACE_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * SPACE_PAGE_SIZE
    slice_items = items[start : start + SPACE_PAGE_SIZE]

    widgets: list[dict] = [_paragraph(intro)]
    for item in slice_items:
        label = str(item.get("name") or "Document")[:80]
        kind_tag = "Google Drive" if item.get("kind") == "drive" else "Chat attachment"
        if item.get("updated"):
            kind_tag += " · Updated"
        widgets.append(_decorated("DESCRIPTION", label, bottom_label=kind_tag))
        widgets.append(
            {
                "buttonList": {
                    "buttons": [
                        {
                            "text": f"Estimate · {label[:32]}",
                            "onClick": {
                                "action": {
                                    "function": "select_space_file",
                                    "parameters": [
                                        {"key": "space_name", "value": space_name},
                                        {"key": "kind", "value": str(item["kind"])},
                                        {"key": "ref", "value": str(item["ref"])},
                                        {"key": "name", "value": label},
                                    ],
                                }
                            },
                        }
                    ]
                }
            }
        )

    nav_buttons: list[dict] = []
    if page > 0:
        nav_buttons.append(
            {
                "text": "Previous",
                "onClick": {
                    "action": {
                        "function": "browse_space_files",
                        "parameters": [
                            {"key": "space_name", "value": space_name},
                            {"key": "page", "value": str(page - 1)},
                        ],
                    }
                },
            }
        )
    if page + 1 < total_pages:
        nav_buttons.append(
            {
                "text": "Next",
                "onClick": {
                    "action": {
                        "function": "browse_space_files",
                        "parameters": [
                            {"key": "space_name", "value": space_name},
                            {"key": "page", "value": str(page + 1)},
                        ],
                    }
                },
            }
        )
    elif next_page_token:
        nav_buttons.append(
            {
                "text": "Load older",
                "onClick": {
                    "action": {
                        "function": "browse_space_files",
                        "parameters": [
                            {"key": "space_name", "value": space_name},
                            {"key": "page", "value": "0"},
                            {"key": "page_token", "value": next_page_token},
                        ],
                    }
                },
            }
        )
    if nav_buttons:
        widgets.append({"buttonList": {"buttons": nav_buttons}})

    subtitle = f"Page {page + 1} of {total_pages} · {len(items)} available"
    return _message(
        "Ira · Space documents",
        subtitle,
        [_section("Select a document or sheet", widgets)],
        f"{intro} ({len(items)} available)",
    )
