"""Sheet filling, end to end, with a fake AI provider. No network access."""

import asyncio
import json
import re
from io import BytesIO
from pathlib import Path
from typing import ClassVar

import httpx
import pytest
from fastapi import BackgroundTasks
from openpyxl import Workbook, load_workbook

from estimation_bot import analyzer, main, sheet_estimator
from estimation_bot.analyzer import AnalysisError
from estimation_bot.sheet_formulas import SheetEvaluator, UnsupportedFormula
from estimation_bot.sheet_layout import WorkbookLayoutError, column_role, parse_workbook

FIXTURES = Path(__file__).parent / "fixtures"
SCHOOL = (FIXTURES / "school_empty.xlsx").read_bytes()
SCHOOL_HUMAN = (FIXTURES / "school_human.xlsx").read_bytes()
RAMSDEN = (FIXTURES / "ramsden_ai.xlsx").read_bytes()


class FakeAI:
    """Stands in for the HTTP client; ``answer(unit_ids, labels)`` supplies hours."""

    requests: ClassVar[list] = []
    answer = None
    failures: ClassVar[list] = []
    finish = "stop"

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, *, headers, json):
        cls = type(self)
        cls.requests.append(json)
        if cls.failures:
            raise cls.failures.pop(0)
        text = json["messages"][1]["content"]
        units = re.findall(r"^(U\d+) \|", text, flags=re.MULTILINE)
        schema = json["response_format"]["json_schema"]["schema"]
        labels = schema["properties"]["units"]["items"]["properties"]["hours"]["required"]
        payload = {
            "choices": [
                {
                    "finish_reason": cls.finish,
                    "message": {"content": _dumps(cls.answer(units, labels))},
                }
            ],
            "usage": {"prompt_tokens": 9000, "completion_tokens": 2000, "cost": 0.008},
        }
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))


def _dumps(value):
    return json.dumps(value)


def _constant(hours):
    def answer(units, labels):
        return {
            "units": [
                {"id": unit, "hours": dict.fromkeys(labels, hours), "reason": "test"}
                for unit in units
            ],
            "assumptions": [],
        }

    return staticmethod(answer)


@pytest.fixture(autouse=True)
def fake_ai(monkeypatch):
    # The production limits that blocked the original Ramsden request.
    values = {
        "ai_provider": "openrouter",
        "ai_api_style": "auto",
        "ai_base_url": "https://mock.invalid/api/v1",
        "ai_api_key": "offline-test-key",
        "ai_model": "offline-test-model",
        "ai_structured_output": "json_schema",
        "ai_model_capabilities_json": "{}",
        "ai_extra_params_json": "{}",
        "ai_max_cost_usd_per_request": None,
        "ai_max_cost_usd_per_workbook": 0.10,
        "ai_workbook_max_tokens": 20000,
        "ai_input_usd_per_million_tokens": 0.30,
        "ai_output_usd_per_million_tokens": 2.50,
        "ai_max_input_chars": 100_000,
    }
    for name, value in values.items():
        monkeypatch.setattr(analyzer.settings, name, value)
    monkeypatch.setattr(analyzer.httpx, "AsyncClient", FakeAI)
    monkeypatch.setattr(main, "persist", lambda *args: None)
    monkeypatch.setattr(main, "update_delivery_status", lambda *args: None)
    FakeAI.requests, FakeAI.failures, FakeAI.finish = [], [], "stop"
    FakeAI.answer = _constant(4)
    sheet_estimator.clear_cache()


def _run(source, **kwargs):
    return asyncio.run(sheet_estimator.estimate_workbook(source, **kwargs))


def _sheet(content):
    return load_workbook(BytesIO(content)).worksheets[0]


def _book(*rows, merges=()):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    for merge in merges:
        workbook.active.merge_cells(merge)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _layout(source):
    return parse_workbook(load_workbook(BytesIO(source)))[0]


# ------------------------------------------------------------------ real sheets


def test_school_layout_is_read_without_ai():
    layout = _layout(SCHOOL)
    assert [(c.label, c.role) for c in layout.columns] == [
        ("Flutter", "mobile"),
        ("React", "web"),
        ("Node", "backend"),
    ]
    assert len(layout.units) == 31
    modules = {unit.module for unit in layout.units}
    assert not modules & {"Country", "Language", "Currency", "USER ROLES", "END USER", "Design"}
    registration = next(unit for unit in layout.units if unit.module == "Registration")
    assert registration.section == "END USER"
    assert list(registration.targets.values()) == ["F55", "G55", "H55"]


def test_school_fill_reproduces_human_totals_when_the_ai_gives_human_hours():
    """Checks placement and arithmetic only; it says nothing about live AI accuracy."""
    human = {
        unit.id: {
            column.label: int(unit.existing.get(column.index, 0))
            for column in _layout(SCHOOL_HUMAN).columns
        }
        for unit in _layout(SCHOOL_HUMAN).units
    }
    FakeAI.answer = staticmethod(
        lambda units, labels: {
            "units": [{"id": u, "hours": human[u], "reason": ""} for u in units],
            "assumptions": [],
        }
    )
    outcome = _run(SCHOOL)
    filled = _layout(outcome.content)
    for actual, expected in zip(filled.units, _layout(SCHOOL_HUMAN).units, strict=True):
        assert actual.existing == expected.existing, actual.module
    for kind in ("project_setup", "database_design", "deployment"):
        assert filled.support[kind].existing == _layout(SCHOOL_HUMAN).support[kind].existing
    assert outcome.estimate.grand_total_hours == 675
    assert outcome.totals_verified
    sheet = _sheet(outcome.content)
    assert SheetEvaluator(sheet).evaluate(sheet["F233"].value) == 675
    original = _sheet(SCHOOL)
    assert {str(r) for r in sheet.merged_cells.ranges} == {
        str(r) for r in original.merged_cells.ranges
    }


def test_ramsden_fits_the_budget_including_one_retry():
    FakeAI.failures = [httpx.ReadTimeout("slow")]
    outcome = _run(RAMSDEN)
    assert len(FakeAI.requests) == 2
    sheet = _sheet(outcome.content)
    base = 37 * 8 + 28 + 10  # 37 units x 2 columns x 4h, project setup, database design
    expected = [int(base * 0.10), int(base * 0.10), int(base * 0.15)]
    assert [sheet[c].value for c in ("F363", "F365", "F367")] == expected
    assert sheet["F369"].value == base + 18 + sum(expected)
    assert outcome.estimate.grand_total_hours == sheet["F369"].value


# ------------------------------------------------------------------ other layouts


def test_flat_sheet_with_total_and_technology_columns():
    source = _book(
        ["Feature", "Estimated Hours", "React Hours", "Python Hours"],
        ["Login", None, None, None],
        ["Profile", None, None, None],
        ["QA", None, None, None],
        ["Grand Total", None, None, None],
    )
    sheet = _sheet(_run(source).content)
    assert [cell.value for cell in sheet[2]][1:] == [8, 4, 4]
    assert sheet["B4"].value == 2
    assert sheet["B5"].value == 18


def test_single_hours_column_and_header_position_are_not_fixed():
    source = _book(
        ["Client", "Acme"],
        [],
        ["Module", "Sub-Module", "Description", "Hours", "Notes"],
        ["Login", None, None, None, "note"],
        [None, "Email", "Text field", None, None],
        [None, "Design", None, None, None],
        [None, "Notes", "Free text", None, None],
        ["Reports", None, None, None, None],
        [None, "Export", "CSV", 0, None],
    )
    layout = _layout(source)
    assert [(u.module, len(u.items)) for u in layout.units] == [("Login", 3), ("Reports", 1)]
    sheet = _sheet(_run(source).content)
    assert (sheet["D5"].value, sheet["D9"].value) == (4, 4)


def test_unfamiliar_technology_headers_are_used():
    source = _book(
        ["Module", "Description", "Hours", None, "Notes"],
        [None, None, "Unity", "Elixir", None],
        ["Lobby", "Waiting room", None, None, None],
    )
    sheet = _sheet(_run(source).content)
    assert (sheet["C3"].value, sheet["D3"].value) == (4, 4)


def test_column_roles():
    assert column_role("React Native") == "mobile"
    assert column_role("React.js") == "web"
    assert column_role("Node.js") == "backend"
    assert column_role("Django") == "backend"
    assert column_role("Mongo") == "other"


def test_sheet_without_hour_columns_is_rejected_before_ai():
    with pytest.raises(WorkbookLayoutError):
        _run(_book(["Requirement", "Description"], ["Login", "Sign in"]))
    assert FakeAI.requests == []


# ------------------------------------------------------------------ preserving


def test_existing_hours_are_kept_unless_recalculating():
    source = _book(
        ["Module", "Description", "React"],
        ["Login", "Sign in", 9],
        ["Profile", "Edit profile", None],
        ["Project Setup", None, 5],
    )
    sheet = _sheet(_run(source).content)
    assert [sheet[f"C{r}"].value for r in (2, 3, 4)] == [9, 4, 5]
    assert "U1 |" not in FakeAI.requests[0]["messages"][1]["content"]
    sheet = _sheet(_run(source, recalculate=True).content)
    assert [sheet[f"C{r}"].value for r in (2, 3, 4)] == [4, 4, 16]


def test_fully_filled_sheet_makes_no_ai_request():
    filled = _book(["Module", "Description", "React"], ["Login", "Sign in", 9])
    assert _run(filled).estimate.grand_total_hours == 9
    assert FakeAI.requests == []


def test_row_total_formulas_do_not_hide_features():
    source = _book(
        ["Module", "Description", "React", "Node", "Total"],
        ["Login", "Sign in", None, None, "=C2+D2"],
    )
    sheet = _sheet(_run(source).content)
    assert (sheet["C2"].value, sheet["D2"].value, sheet["E2"].value) == (4, 4, "=C2+D2")


# ------------------------------------------------------------------ bad AI answers


def test_missing_modules_are_asked_for_once_more():
    full = _constant(4).__func__
    calls = []

    def answer(units, labels):
        calls.append(units)
        return full(units[:-1] if len(calls) == 1 else units, labels)

    FakeAI.answer = staticmethod(answer)
    _run(SCHOOL)
    assert len(calls) == 2
    assert calls[1] == ["U31"]


def test_modules_still_missing_fail_with_their_names():
    full = _constant(4).__func__
    FakeAI.answer = staticmethod(
        lambda units, labels: full([u for u in units if u != "U9"], labels)
    )
    with pytest.raises(AnalysisError, match="Registration"):
        _run(SCHOOL)


@pytest.mark.parametrize("bad", [-1, 99999, "ten", True, None])
def test_implausible_hours_are_rejected(bad):
    FakeAI.answer = _constant(bad)
    with pytest.raises(AnalysisError):
        _run(SCHOOL)


def test_cut_off_answer_is_reported():
    FakeAI.finish = "length"
    with pytest.raises(AnalysisError, match="truncated"):
        _run(SCHOOL)


def test_repeat_request_uses_the_cache():
    assert _run(SCHOOL).cache == "miss"
    assert _run(SCHOOL).cache == "hit"
    assert len(FakeAI.requests) == 1
    assert _run(SCHOOL, refresh=True).cache == "refreshed"


# ------------------------------------------------------------------ formulas


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("=SUM(A1:B1)*10%", 1.0),
        ("=rounddown(SUM($A$1:B1)*0.25,0)", 2),
        ("=-A1+(B1-2)/2", -0.5),
        ("=MAX(A1,B1)^2", 49),
    ],
)
def test_formulas(formula, expected):
    sheet = Workbook().active
    sheet.append([3, 7, formula])
    assert SheetEvaluator(sheet).evaluate(formula) == expected


@pytest.mark.parametrize("formula", ["=VLOOKUP(A1,B1,1)", "=Sheet2!A1", "=C1", "=A1/0"])
def test_unsupported_formulas_are_never_guessed(formula):
    sheet = Workbook().active
    sheet.append([3, 7, "=C1"])
    with pytest.raises(UnsupportedFormula):
        SheetEvaluator(sheet).evaluate(formula)


# ------------------------------------------------------------------ HTTP and Chat


def _post(source, name="sheet.xlsx"):
    async def call():
        transport = httpx.ASGITransport(app=main.app)
        async with _REAL_CLIENT(transport=transport, base_url="http://test") as client:
            return await client.post("/estimate/upload", files={"file": (name, source)})

    return asyncio.run(call())


_REAL_CLIENT = httpx.AsyncClient


def test_upload_endpoint_returns_the_filled_sheet():
    response = _post(SCHOOL)
    assert response.status_code == 200, response.text
    assert _sheet(response.content)["F55"].value == 4
    assert float(response.headers["X-Grand-Total-Hours"]) > 0


def test_upload_endpoint_reports_unusable_sheets():
    response = _post(_book(["Requirement", "Description"], ["Login", "Sign in"]))
    assert response.status_code == 422
    assert response.json()["detail"]["stage"] == "workbook_generation"


def test_chat_fills_and_returns_the_attached_sheet(monkeypatch):
    monkeypatch.setattr(main.settings, "google_chat_impersonated_user", "offline@example.com")
    uploads, sent, cards = [], [], []
    monkeypatch.setattr(main, "download_chat_attachment", lambda _name: RAMSDEN)
    monkeypatch.setattr(main, "load_clarification_session", lambda _id: None)
    monkeypatch.setattr(
        main, "send_chat_message", lambda *a, **k: {"name": "spaces/s1/messages/card"}
    )
    monkeypatch.setattr(main, "update_chat_message_cards", lambda _n, body: cards.append(body))
    monkeypatch.setattr(
        main, "upload_chat_attachment", lambda *a: uploads.append(a) or {"resourceName": "r"}
    )
    monkeypatch.setattr(main, "send_chat_attachment_message", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(main, "validate_event_token", lambda _token: True)
    monkeypatch.setattr(main, "authorize_event", lambda _event: True)
    event = {
        "message": {
            "name": "spaces/s1/messages/m1",
            "text": "please fill hours in sheet",
            "attachment": [
                {
                    "contentName": "Copy of Ramsden AI.xlsx",
                    "attachmentDataRef": {"resourceName": "media/1"},
                }
            ],
        },
        "space": {"name": "spaces/s1"},
        "user": {"email": "user@example.com"},
    }
    tasks = BackgroundTasks()
    asyncio.run(main.google_chat_event(event, tasks, authorization="Bearer x"))
    asyncio.run(tasks.tasks[0].func(*tasks.tasks[0].args, **tasks.tasks[0].kwargs))
    assert len(uploads) == len(sent) == len(cards) == 1
    _space, name, content = uploads[0]
    assert name == "Copy of Ramsden AI-completed.xlsx"
    total = _sheet(content)["F369"].value
    assert f"{total} hrs" in str(cards[0])
