"""Compact, accessible Google Chat Cards v2 for Estimator workflows."""

import json
import re
from html import escape

from .engine import format_hours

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
    return format_hours(value)


def welcome_card() -> dict:
    title = "Welcome to Estimator"
    subtitle = "Project effort, clearly explained"
    intro = "Describe the project or attach a supported requirements file."
    sections = [
        _section(
            "Get started",
            [
                _decorated("DESCRIPTION", intro),
                _paragraph(
                    "You can also attach an Excel estimate template to receive a completed copy."
                ),
            ],
        ),
        _section(
            "What you’ll receive",
            [
                _paragraph(
                    "A concise effort summary, technology breakdown, supporting activities, assumptions, and any clarifications needed."
                )
            ],
            collapsible=True,
        ),
    ]
    return _message(title, subtitle, sections, f"{title}. {intro}")


def processing_card(request_id: str) -> dict:
    reference = short_reference(request_id)
    title = "Estimator · Preparing estimate"
    subtitle = "Reviewing your requirements"
    sections = [
        _section(
            "In progress",
            [
                _decorated("CLOCK", "Analyzing scope and preparing your result."),
                _paragraph(f"Reference: {reference}"),
            ],
        )
    ]
    return _message(
        title, subtitle, sections, f"Estimator is preparing your result. Reference: {reference}"
    )


def clarification_card(questions: list[str], request_id: str) -> dict:
    reference = short_reference(request_id)
    safe_questions = [str(item).strip()[:500] for item in questions[:8] if str(item).strip()]
    question_widgets = [_paragraph(f"• {item}") for item in safe_questions]
    if not question_widgets:
        question_widgets = [
            _paragraph("Please provide more detail about the project requirements.")
        ]
    sections = [
        _section("What we need to know", question_widgets),
        _section(
            "Next step", [_paragraph("Reply with the missing details to continue the estimate.")]
        ),
        _section("Reference", [_paragraph(reference)], collapsible=True),
    ]
    return _message(
        "Estimator · Clarification needed",
        "A few details will improve the estimate",
        sections,
        f"Please provide the requested project details to continue the estimate. Reference: {reference}",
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
        "Estimator · Couldn’t complete the request",
        "No estimate was delivered",
        sections,
        f"Estimator could not complete this request. Reference: {reference}",
    )


def estimate_card(
    estimate,
    request_id: str,
    *,
    workbook: bool = False,
    workbook_filename: str = "",
    download_url: str = "",
    download_expiry: str = "",
    clarification_session_id: str = "",
    clarification_version: int = 0,
    clarification_questions: list[dict[str, str | bool]] | None = None,
    notice: str = "",
) -> dict:
    development_lines = [line for line in estimate.lines if line.category == "development"]
    technologies: dict[str, float] = {}
    for line in development_lines:
        for technology, hours in line.technology_hours.items():
            technologies[technology] = technologies.get(technology, 0.0) + hours

    stack = sorted(
        {tech for line in development_lines for tech in line.technology.split(", ") if tech}
    )
    support_total = sum(estimate.supporting.values())
    overview = (
        estimate.overview.strip() or "Scope analyzed against the approved estimation standards."
    )[:2000]
    summary_widgets = [
        _decorated("DESCRIPTION", f"Project · {estimate.project_name}"),
        _paragraph(overview),
        _decorated(
            "STAR",
            f"Total effort · {_hours(estimate.grand_total_hours)}",
            bottom_label=f"Development {_hours(estimate.development_hours)}  ·  Supporting {_hours(support_total)}",
        ),
    ]
    if notice:
        summary_widgets.append(_paragraph(notice))
    if stack:
        summary_widgets.append(
            _decorated("DESCRIPTION", "Technology stack · " + ", ".join(stack[:20]))
        )
    if workbook and workbook_filename and not download_url:
        summary_widgets.append(
            _decorated("DESCRIPTION", f"Completed workbook attached · {workbook_filename[:160]}")
        )

    tech_widgets = [
        _decorated("DESCRIPTION", f"{name} · {_hours(hours)}")
        for name, hours in sorted(technologies.items(), key=lambda item: item[0].casefold())
    ] or [_paragraph("No technology-specific development effort was identified.")]
    support_widgets = [
        _decorated("CLOCK", f"{name.replace('_', ' ').title()} · {_hours(hours)}")
        for name, hours in sorted(estimate.supporting.items())
    ] or [_paragraph("No supporting activities apply.")]

    sections = [_section("Executive summary", summary_widgets)]
    if download_url:
        sections.append(
            _section(
                "Completed sheet",
                [
                    _decorated(
                        "DESCRIPTION",
                        workbook_filename[:160] or "Completed workbook",
                        bottom_label=f"Link expires {download_expiry}" if download_expiry else "",
                    ),
                    {
                        "buttonList": {
                            "buttons": [
                                {
                                    "text": "Download completed sheet",
                                    "onClick": {"openLink": {"url": download_url}},
                                }
                            ]
                        }
                    },
                ],
            )
        )
    sections += [
        _section("Development by technology", tech_widgets, collapsible=True),
        _section("Supporting effort", support_widgets, collapsible=True),
    ]
    question_items = clarification_questions or [
        {"id": f"q{index + 1}", "text": question}
        for index, question in enumerate(estimate.questions)
    ]
    if question_items:
        sections.append(
            _section(
                "Clarifications",
                [
                    _paragraph(f"{_question_number(item['id'], index)}. {item['text']}")
                    for index, item in enumerate(question_items[:8], start=1)
                ],
                collapsible=True,
            )
        )
        if clarification_session_id and not workbook:
            sections.append(
                _section(
                    "Next step",
                    [
                        {
                            "buttonList": {
                                "buttons": [
                                    {
                                        "text": "Reply to clarifications",
                                        "onClick": {
                                            "action": {
                                                "function": "openClarificationDialog",
                                                "interaction": "OPEN_DIALOG",
                                                "parameters": [
                                                    {
                                                        "key": "session_id",
                                                        "value": clarification_session_id,
                                                    },
                                                    {
                                                        "key": "session_version",
                                                        "value": str(clarification_version),
                                                    },
                                                ],
                                            }
                                        },
                                    }
                                ]
                            }
                        }
                    ],
                )
            )

    label = (
        "Sheet ready to download · estimate ready"
        if download_url
        else "Workbook attached · estimate ready"
        if workbook
        else "Estimate ready"
    )
    fallback = (
        f"{estimate.project_name}: total {_hours(estimate.grand_total_hours)}; "
        f"development {_hours(estimate.development_hours)}; supporting {_hours(support_total)}."
    )
    return _message("Estimator · Estimate complete", label, sections, fallback)


def clarification_dialog(session: dict, *, error_message: str = "") -> dict:
    """Build the numbered, partial-answer form for a text-based Chat estimate."""
    answers = session.get("answers", {})
    questions = session.get("pending_questions", session.get("questions", []))
    widgets = []
    if error_message:
        widgets.append(_paragraph(error_message))
    widgets.append(
        _paragraph("Answer any questions you can. Leave the others blank and reply again later.")
    )
    for index, item in enumerate(questions, start=1):
        question_id = str(item["id"])
        number = _question_number(question_id, index)
        widgets.extend(
            [
                {"textParagraph": {"text": f"<b>{number}. {_text(item['text'])}</b>"}},
                {
                    "textInput": {
                        "name": f"answer_{question_id}",
                        "label": f"Answer {number} (optional)",
                        "type": "MULTIPLE_LINE",
                        "value": str(answers.get(question_id, "")),
                    }
                },
            ]
        )
    widgets.append(
        {
            "buttonList": {
                "buttons": [
                    {
                        "text": "Submit answers",
                        "onClick": {
                            "action": {
                                "function": "submitClarificationAnswers",
                                "parameters": [
                                    {"key": "session_id", "value": session["id"]},
                                    {
                                        "key": "session_version",
                                        "value": str(session["version"]),
                                    },
                                ],
                            }
                        },
                    }
                ]
            }
        }
    )
    return {
        "actionResponse": {
            "type": "DIALOG",
            "dialogAction": {
                "dialog": {
                    "body": {
                        "header": {"title": "Reply to clarifications"},
                        "sections": [_section("Project questions", widgets)],
                    }
                }
            },
        }
    }


def clarification_notice_dialog(message: str) -> dict:
    """Return a small private dialog notice without posting another conversation card."""
    return {
        "actionResponse": {
            "type": "DIALOG",
            "dialogAction": {
                "dialog": {
                    "body": {
                        "header": {"title": "Clarification status"},
                        "sections": [_section("Estimator", [_paragraph(message)])],
                    }
                }
            },
        }
    }


def _question_number(question_id: str, fallback: int) -> int:
    if question_id.startswith("q") and question_id[1:].isdigit():
        return int(question_id[1:])
    return fallback
