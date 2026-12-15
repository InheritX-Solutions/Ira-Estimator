"""The unified estimation workflow, end to end, with an offline AI stand-in."""

import asyncio
import json
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from conftest import SAMPLE_FEATURES, constant_answer
from openpyxl import Workbook, load_workbook

from estimation_bot import engine, standards
from estimation_bot.analyzer import AnalysisError, InsufficientRequirements
from estimation_bot.sheet_formulas import SheetEvaluator, UnsupportedFormula
from estimation_bot.sheet_layout import WorkbookLayoutError, parse_workbook
from estimation_bot.standards import column_role, percentage_hours

FIXTURES = Path(__file__).parent / "fixtures"
THREE_EMPTY = (FIXTURES / "three_columns_empty.xlsx").read_bytes()
THREE_FILLED = (FIXTURES / "three_columns_filled.xlsx").read_bytes()
TWO_EMPTY = (FIXTURES / "two_columns_empty.xlsx").read_bytes()

pytestmark = pytest.mark.usefixtures("fake_ai")


def _sheet_run(source, **kwargs):
    return asyncio.run(engine.estimate_sheet(source, filename="sheet.xlsx", **kwargs))


def _text_run(text, **kwargs):
    return asyncio.run(engine.estimate_requirements(text, **kwargs))


def _sheet(content):
    return load_workbook(BytesIO(content)).worksheets[0]


def _layout(source):
    return parse_workbook(load_workbook(BytesIO(source)))[0]


def _book(*rows, merges=()):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    for merge in merges:
        workbook.active.merge_cells(merge)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# ------------------------------------------------------------------ sheet structure


def test_three_column_layout_is_read_without_ai(fake_ai):
    layout = _layout(THREE_EMPTY)
    assert [(c.label, c.role) for c in layout.columns] == [
        ("Flutter", "mobile"),
        ("React", "web"),
        ("Node", "backend"),
    ]
    assert len(layout.units) == 31
    sections = {unit.section for unit in layout.units}
    assert "END USER" in sections
    assert not {unit.module for unit in layout.units} & {"END USER", "USER ROLES", "Design"}
    assert list(layout.units[8].targets.values()) == ["F55", "G55", "H55"]
    assert set(layout.support) >= {"project_setup", "database_design", "deployment", "qa"}
    assert fake_ai.requests == []


def test_column_roles():
    assert column_role("React Native") == "mobile"
    assert column_role("React.js") == "web"
    assert column_role("Node.js") == "backend"
    assert column_role("Django") == "backend"
    assert column_role("Mongo") == "other"


def test_sheet_without_hour_columns_is_not_a_template(fake_ai):
    with pytest.raises(WorkbookLayoutError):
        _sheet_run(_book(["Requirement", "Description"], ["Login", "Sign in"]))
    assert fake_ai.requests == []


# ------------------------------------------------------------------ filling


def _human_answer(filled_source):
    layout = _layout(filled_source)
    human = {
        unit.id: {c.label: int(unit.existing.get(c.index, 0)) for c in layout.columns}
        for unit in layout.units
    }
    support = {
        kind: {c.label: int(row.existing.get(c.index, 0)) for c in layout.columns}
        for kind, row in layout.support.items()
    }

    def answer(ids, labels, kinds):
        return {
            "units": [
                {"id": i, "hours": human[i], "work_type": "other", "reason": ""} for i in ids
            ],
            "assumptions": [],
            **({"supporting": {kind: support[kind] for kind in kinds}} if kinds else {}),
        }

    return answer


def test_filling_with_human_hours_reproduces_the_human_sheet_exactly(fake_ai):
    """Checks placement and arithmetic only; it says nothing about live AI accuracy."""
    fake_ai.estimate = staticmethod(_human_answer(THREE_FILLED))
    outcome = _sheet_run(THREE_EMPTY)
    filled, human = _layout(outcome.workbook), _layout(THREE_FILLED)
    for actual, expected in zip(filled.units, human.units, strict=True):
        assert actual.existing == expected.existing, actual.module
    for kind in ("project_setup", "database_design", "deployment"):
        assert filled.support[kind].existing == human.support[kind].existing
    estimate = outcome.estimate
    assert estimate.grand_total_hours == 675
    assert estimate.development_hours + sum(estimate.supporting.values()) == 675
    assert outcome.verified
    sheet = _sheet(outcome.workbook)
    assert SheetEvaluator(sheet).evaluate(sheet["F233"].value) == 675
    assert {str(r) for r in sheet.merged_cells.ranges} == {
        str(r) for r in _sheet(THREE_EMPTY).merged_cells.ranges
    }
    assert outcome.filename == "sheet-completed.xlsx"


def test_supporting_rows_and_percentages_follow_the_sheet_and_standards(fake_ai):
    fake_ai.failures = [httpx.ReadTimeout("slow")]  # one retry fits the cost budget
    outcome = _sheet_run(TWO_EMPTY)
    assert len(fake_ai.requests) == 2
    request = fake_ai.requests[-1]
    kinds = request["response_format"]["json_schema"]["schema"]["properties"]["supporting"]
    assert kinds["required"] == ["project_setup", "database_design", "deployment"]
    sheet = _sheet(outcome.workbook)
    units = len(_layout(TWO_EMPTY).units)
    base = units * 8 + 12 + 12  # modules x 2 columns x 4h, setup and database design (6h each)
    expected = [percentage_hours(k, base) for k in ("design", "project_management", "qa")]
    assert [sheet[c].value for c in ("F363", "F365", "F367")] == expected
    assert sheet["F369"].value == base + 12 + sum(expected)
    assert outcome.estimate.grand_total_hours == sheet["F369"].value
    assert outcome.estimate.supporting["qa"] == expected[2]


def test_flat_sheet_with_total_and_technology_columns(fake_ai):
    source = _book(
        ["Feature", "Estimated Hours", "React Hours", "Python Hours"],
        ["Login", None, None, None],
        ["Profile", None, None, None],
        ["QA", None, None, None],
        ["Grand Total", None, None, None],
    )
    sheet = _sheet(_sheet_run(source).workbook)
    assert [cell.value for cell in sheet[2]][1:] == [8, 4, 4]
    assert sheet["B4"].value == 2  # floor(16 x 15%)
    assert sheet["B5"].value == 18


def test_single_hours_column_and_header_position_are_not_fixed(fake_ai):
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
    sheet = _sheet(_sheet_run(source).workbook)
    assert (sheet["D5"].value, sheet["D9"].value) == (4, 4)


def test_unfamiliar_technology_headers_are_used(fake_ai):
    source = _book(
        ["Module", "Description", "Hours", None, "Notes"],
        [None, None, "Unity", "Elixir", None],
        ["Lobby", "Waiting room", None, None, None],
    )
    sheet = _sheet(_sheet_run(source).workbook)
    assert (sheet["C3"].value, sheet["D3"].value) == (4, 4)


def test_qualified_description_header_is_read_as_description_not_technology(fake_ai):
    """'Web Page Description' contains 'web' but is the description column."""
    source = _book(
        ["Module", "Sub-Module", "Web Page Description", "Hours", None, "Notes"],
        [None, None, None, "React", "Sanity CMS", None],
        ["Home", None, None, None, None, None],
        [None, "Hero", "Full-width banner with headline and call to action", None, None, None],
        [None, "News", "Latest three news articles from the CMS", None, None, None],
        [None, "Footer", "Links, address and social media icons", None, None, None],
        ["Analysis & Project Management", None, None, None, None, None],
        merges=["D1:E1"],
    )
    layout = _layout(source)
    assert [column.label for column in layout.columns] == ["React", "Sanity CMS"]
    assert layout.units[0].items[0] == (
        "Hero",
        "Full-width banner with headline and call to action",
    )
    assert "project_management" in layout.support


def test_column_of_sentences_is_never_an_hours_column(fake_ai):
    source = _book(
        ["Module", "Sub-Module", "Web notes", "React"],
        ["Home", None, None, None],
        [None, "Hero", "Banner with a headline and a button", None],
        [None, "News", "Three latest articles from the CMS", None],
        [None, "Footer", "Links, address and social icons", None],
    )
    assert [column.label for column in _layout(source).columns] == ["React"]


def test_existing_hours_are_kept_unless_recalculating(fake_ai):
    source = _book(
        ["Module", "Description", "React"],
        ["Login", "Sign in", 9],
        ["Profile", "Edit profile", None],
        ["Project Setup", None, 5],
    )
    outcome = _sheet_run(source)
    sheet = _sheet(outcome.workbook)
    assert [sheet[f"C{r}"].value for r in (2, 3, 4)] == [9, 4, 5]
    text = fake_ai.requests[0]["messages"][1]["content"]
    assert "U1 |" not in text
    assert (
        "supporting"
        not in fake_ai.requests[0]["response_format"]["json_schema"]["schema"]["properties"]
    )
    assert outcome.estimate.lines[0].kept_existing
    sheet = _sheet(_sheet_run(source, recalculate=True).workbook)
    assert [sheet[f"C{r}"].value for r in (2, 3, 4)] == [4, 4, 6]


def test_fully_filled_sheet_makes_no_ai_request(fake_ai):
    filled = _book(["Module", "Description", "React"], ["Login", "Sign in", 9])
    assert _sheet_run(filled).estimate.grand_total_hours == 9
    assert fake_ai.requests == []


def test_row_total_formulas_are_preserved(fake_ai):
    source = _book(
        ["Module", "Description", "React", "Node", "Total"],
        ["Login", "Sign in", None, None, "=C2+D2"],
    )
    sheet = _sheet(_sheet_run(source).workbook)
    assert (sheet["C2"].value, sheet["D2"].value, sheet["E2"].value) == (4, 4, "=C2+D2")


# ------------------------------------------------------------------ requirements text


def test_requirements_use_the_same_estimator_and_standards(fake_ai):
    outcome = _text_run("Technicians log in with OTP, see their jobs; admins manage users.")
    estimate = outcome.estimate
    assert len(fake_ai.requests) == 2  # feature list, then estimation
    assert estimate.source == "requirements"
    assert estimate.technologies == {"Flutter": "mobile", "React": "web", "Node.js": "backend"}
    assert estimate.development_hours == 3 * 3 * 4
    assert estimate.supporting["project_setup"] == 18
    assert estimate.supporting["database_design"] == 18
    assert estimate.supporting["deployment"] == 18
    base = 36 + 18 + 18
    assert estimate.supporting["qa"] == percentage_hours("qa", base) == 10
    assert estimate.supporting["design"] == estimate.supporting["project_management"] == 7
    assert estimate.grand_total_hours == 36 + 54 + 24
    assert estimate.assumptions == ["Single language (English)."]
    assert outcome.workbook is None


def test_same_content_from_any_format_gives_the_same_estimate(fake_ai):
    chat = "Field service app.\nTechnicians log in with OTP and see their jobs."
    pdf_like = "  Field service app. \n\n Technicians log in with OTP and see their jobs.  \n"
    first = _text_run(chat).estimate
    second = _text_run(pdf_like).estimate
    assert first.grand_total_hours == second.grand_total_hours
    assert len(fake_ai.requests) == 2  # the second format reused both cached answers


def test_too_little_text_is_refused_before_any_ai_call(fake_ai):
    with pytest.raises(InsufficientRequirements):
        _text_run("hi there")
    assert fake_ai.requests == []


def test_text_without_software_features_is_reported(fake_ai):
    fake_ai.features = {**SAMPLE_FEATURES, "modules": []}
    with pytest.raises(InsufficientRequirements):
        _text_run("Please send me the quarterly invoice and the meeting notes.")


def test_excel_that_is_not_a_template_is_read_as_requirements(fake_ai):
    requirements_list = _book(["Requirement", "Description"], ["Login", "Sign in with OTP"])
    outcome = asyncio.run(engine.estimate_input("", ("reqs.xlsx", requirements_list)))
    assert outcome.estimate.source == "requirements"
    assert "Sign in with OTP" in fake_ai.requests[0]["messages"][1]["content"]


# ------------------------------------------------------------------ AI productivity


def test_productivity_model_is_off_by_default(fake_ai):
    estimate = _text_run(
        "Technicians log in with OTP, see their jobs; admins manage users."
    ).estimate
    assert estimate.productivity is None
    assert all(not line.baseline_hours for line in estimate.lines)


def test_productivity_model_applies_once_to_new_development_only(fake_ai, monkeypatch):
    monkeypatch.setattr(standards.settings, "ai_productivity_enabled", True)
    fake_ai.estimate = staticmethod(constant_answer(40))
    source = _book(
        ["Module", "Description", "React"],
        ["Login", "Sign in", 9],
        ["Profile", "Edit profile", None],
        ["Project Setup", None, None],
    )
    outcome = _sheet_run(source)
    sheet = _sheet(outcome.workbook)
    # 40h CRUD on React: 30% assisted x (40% gain x 1.05) = 5.04h saved, +25% review -> 36h.
    assert [sheet[f"C{r}"].value for r in (2, 3, 4)] == [9, 36, 6]
    kept, new = outcome.estimate.lines
    assert kept.kept_existing and not kept.baseline_hours
    assert new.baseline_hours == {"React": 40}
    assert outcome.estimate.productivity.reduction_hours == 4
    assert outcome.estimate.productivity.rule_version == "ai-prod-v1"
    prompt = fake_ai.requests[0]["messages"][0]["content"]
    assert "Never reduce them for AI tools" in prompt


@pytest.mark.parametrize(
    ("hours", "work_type", "technology", "expected"),
    [
        (100, "boilerplate_crud", "Node", 91),  # 100 - 12 + 3
        (100, "ui_component", "React", 92),  # gain 35% x 1.05
        (100, "security_auth", "Python", 96),
        (100, "unknown", "Elixir", 96),  # default 20% gain
        (1, "boilerplate_crud", "Node", 1),
    ],
)
def test_productivity_formula(hours, work_type, technology, expected):
    assert standards.adjusted_hours(hours, work_type, technology, "web") == expected


# ------------------------------------------------------------------ bad AI answers


def test_missing_modules_are_asked_for_once_more(fake_ai):
    full = constant_answer(4)
    calls = []

    def answer(ids, labels, kinds):
        calls.append(ids)
        return full(ids[:-1] if len(calls) == 1 else ids, labels, kinds)

    fake_ai.estimate = staticmethod(answer)
    _sheet_run(THREE_EMPTY)
    assert len(calls) == 2
    assert calls[1] == ["U31"]


def test_modules_still_missing_fail_with_their_names(fake_ai):
    full = constant_answer(4)
    module = _layout(THREE_EMPTY).units[8]
    fake_ai.estimate = staticmethod(
        lambda ids, labels, kinds: full([i for i in ids if i != module.id], labels, kinds)
    )
    with pytest.raises(AnalysisError, match=module.module[:20]):
        _sheet_run(THREE_EMPTY)


@pytest.mark.parametrize("bad", [-1, 99999, "ten", True, None])
def test_implausible_hours_are_rejected(fake_ai, bad):
    fake_ai.estimate = staticmethod(constant_answer(bad))
    with pytest.raises(AnalysisError):
        _sheet_run(THREE_EMPTY)


def test_missing_supporting_effort_is_rejected(fake_ai):
    full = constant_answer(4)
    fake_ai.estimate = staticmethod(lambda ids, labels, kinds: full(ids, labels, []))
    with pytest.raises(AnalysisError, match="project setup"):
        _sheet_run(TWO_EMPTY)


def test_cut_off_answer_is_reported(fake_ai):
    fake_ai.finish = "length"
    with pytest.raises(AnalysisError, match="cut off"):
        _sheet_run(THREE_EMPTY)


def test_cost_limit_blocks_requests_before_they_are_sent(fake_ai, monkeypatch):
    monkeypatch.setattr(engine.settings, "ai_max_cost_usd_per_workbook", 0.001)
    with pytest.raises(AnalysisError, match="cost limit"):
        _sheet_run(THREE_EMPTY)
    assert fake_ai.requests == []


def test_repeat_request_uses_the_cache(fake_ai):
    assert _sheet_run(THREE_EMPTY).cache == "miss"
    second = _sheet_run(THREE_EMPTY)
    assert second.cache == "hit"
    assert second.estimate.ai_calls == 0
    assert len(fake_ai.requests) == 1
    assert _sheet_run(THREE_EMPTY, refresh=True).cache == "refreshed"


def test_estimate_records_standards_and_usage(fake_ai):
    estimate = _sheet_run(THREE_EMPTY).estimate
    assert estimate.standards.startswith("2.0.0+")
    assert estimate.ai_calls == 1
    assert estimate.ai_cost_usd == pytest.approx(0.008)
    json.loads(estimate.model_dump_json())


def test_calibration_examples_reach_the_prompt(fake_ai):
    from estimation_bot.sheet_calibration import examples_from_workbook

    calibration = {"sheets": [examples_from_workbook(THREE_FILLED, "filled.xlsx")]}
    asyncio.run(engine.estimate_sheet(TWO_EMPTY, filename="x.xlsx", calibration=calibration))
    text = fake_ai.requests[0]["messages"][1]["content"]
    assert "CALIBRATION (human estimates from past projects)" in text
    assert "COMPANY NORMS (1 past project(s)" in text
    assert "project setup: backend 12, mobile 16, web 16" in text
    assert "=> human hours:" in text


def test_examples_are_shown_exactly_like_the_modules_to_estimate():
    """Same rendering, so a module is never judged bigger only for being written in more detail."""
    from estimation_bot.models import Module
    from estimation_bot.sheet_calibration import _example, examples_from_workbook

    layout = parse_workbook(load_workbook(BytesIO(THREE_FILLED), data_only=False))[0]
    examples = examples_from_workbook(THREE_FILLED, "filled.xlsx")["modules"]
    for unit, example in zip(layout.units, examples, strict=True):
        target = engine._module_text(
            Module(unit.id, unit.section, unit.module, unit.description, unit.items)
        )
        assert target == f"{unit.id} | " + _example(example).split("\n  => human hours")[0]


def test_company_norms_summarise_human_hours_per_role():
    from estimation_bot.sheet_calibration import company_norms

    def module(hours, description=""):
        return {"module": "m", "description": description, "items": [], "hours": hours}

    sheets = [
        {"modules": [module({"backend": 4}), module({"backend": 8, "web": 6}), module({})]},
        {"modules": [module({"backend": 12}, "a long description " * 50), module({"web": 10})]},
    ]
    norms = company_norms(sheets)
    assert (
        norms[0]
        == "COMPANY NORMS (2 past project(s), 5 modules; 1 had no separate development work)"
    )
    assert norms[1] == (
        "- backend / API / database: work in 3 of 5 modules; "
        "typical module 8 h, middle half 6-10 h, largest 12 h"
    )
    assert norms[2].startswith(
        "- web frontend / admin panel: work in 2 of 5 modules; typical module 8 h"
    )
    assert norms[3] == (
        "- whole module, all technologies together: "
        "typical module 11 h, middle half 8.5-12.5 h, largest 14 h"
    )
    assert company_norms([{"modules": [module({})]}]) == []


def test_examples_fit_their_size_budget_and_span_the_range_of_hours(monkeypatch):
    from estimation_bot.sheet_calibration import calibration_prompt_text

    monkeypatch.setattr(engine.settings, "ai_max_input_chars", 20_000)
    modules = [
        {
            "section": "S",
            "module": f"Module {n}",
            "description": "",
            "items": [[f"item {i}", "detail " * 20] for i in range(6)],
            "hours": {"backend": n + 1},
        }
        for n in range(40)
    ]
    text = calibration_prompt_text({"sheets": [{"source": "big.xlsx", "modules": modules}]})
    shown = text.count("=> human hours")
    assert 1 < shown < 40
    assert len(text) < 20_000 * 0.4 + 2_000
    assert "module: Module 0\n" in text and "module: Module 39\n" in text  # smallest and largest


def test_older_calibration_files_without_item_details_still_work():
    from estimation_bot.sheet_calibration import calibration_prompt_text

    sheet = {"modules": [{"module": "Login", "items": ["Email", "Password"], "hours": {"web": 8}}]}
    text = calibration_prompt_text({"sheets": [sheet]})
    assert "  - Email\n  - Password\n  => human hours: web 8" in text


def test_ai_sizes_each_module_by_scope_before_giving_hours(fake_ai):
    _sheet_run(THREE_EMPTY)
    schema = fake_ai.requests[0]["response_format"]["json_schema"]["schema"]
    unit = schema["properties"]["units"]["items"]["properties"]
    assert list(unit)[:3] == ["id", "scope", "hours"]
    assert set(unit["scope"]["properties"]) == {
        "screens",
        "operations",
        "entities",
        "integrations",
        "rules",
        "complexity",
    }


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ("Login: email and password, remember me", ("Login", "email and password, remember me")),
        ("Plain sub-item", ("Plain sub-item", "")),
        ("Time 10:30 reminder", ("Time 10:30 reminder", "")),
        ("x" * 90 + ": detail", ("x" * 90 + ": detail", "")),
    ],
)
def test_text_sub_items_keep_name_and_detail_like_sheet_items(item, expected):
    from estimation_bot.analyzer import _item

    assert _item(item) == expected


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
