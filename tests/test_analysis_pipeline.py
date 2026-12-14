import asyncio
import json
from io import BytesIO
from typing import ClassVar

import httpx
import pytest
from openpyxl import Workbook

from estimation_bot import analyzer, main


def _task(ref, name, **overrides):
    task = {
        "task_ref": ref,
        "name": name,
        "description": "",
        "module": "General",
        "technologies": [],
        "technology_allocations": [],
        "kind": "custom",
        "complexity": "normal",
        "standard_hours_override": None,
        "effort_breakdown": [{"activity": f"{name} implementation", "hours": 4}],
        "ai_eligible": False,
        "ai_productivity_rationale": "",
        "shared_key": None,
        "covered_by": [],
        "incremental": False,
        "source_refs": [],
    }
    task.update(overrides)
    return task


def _scope(*tasks, **overrides):
    result = {
        "project_name": "Offline pipeline verification",
        "overview": "Simulated response",
        "tasks": list(tasks),
        "assumptions": [],
        "exclusions": [],
        "questions": [],
        "complex_project": False,
        "database_complex": False,
        "ui_ux_applicable": False,
        "project_management_applicable": False,
        "technology_column_mappings": [],
    }
    result.update(overrides)
    return result


def _row_task(ref, name, row, **overrides):
    task = _task(ref, name, **overrides)
    task.pop("source_refs")
    task["source_ref"] = row
    return task


class _MockClient:
    queue: ClassVar[list] = []
    requests: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, *, headers, json):
        type(self).requests.append({"url": url, "body": json})
        payload, status = type(self).queue.pop(0)
        return httpx.Response(status, json=payload, request=httpx.Request("POST", url))


def _openai_response(content, cost=0.0001):
    return {
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(content)}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "cost": cost},
    }


def test_repair_schemas_include_every_referenced_definition():
    def schema_refs(schema):
        references = []

        def collect(value):
            if isinstance(value, dict):
                reference = value.get("$ref")
                if isinstance(reference, str) and reference.startswith("#/$defs/"):
                    references.append(reference.removeprefix("#/$defs/"))
                for child in value.values():
                    collect(child)
            elif isinstance(value, list):
                for child in value:
                    collect(child)

        collect(schema)
        return references

    for schema in (analyzer._correction_schema(), analyzer._workbook_provider_schema()):
        references = schema_refs(schema)
        assert references
        assert all(reference in schema["$defs"] for reference in references)


def _configure(monkeypatch, *, repair=0, cost_cap=None):
    values = {
        "ai_provider": "openrouter",
        "ai_api_style": "openai",
        "ai_base_url": "https://mock.invalid/api/v1",
        "ai_api_key": "offline-test-key",
        "ai_model": "offline-test-model",
        "ai_structured_output": "json_schema",
        "ai_model_capabilities_json": "{}",
        "ai_validation_repair_max_attempts": repair,
        "ai_max_cost_usd_per_request": cost_cap,
        "ai_max_tokens": 1000,
        "ai_input_usd_per_million_tokens": 0.01,
        "ai_output_usd_per_million_tokens": 0.01,
        "ai_extra_params_json": "{}",
        "ai_temperature": None,
        "ai_reasoning_effort": "",
    }
    for name, value in values.items():
        monkeypatch.setattr(analyzer.settings, name, value)
    _MockClient.queue = []
    _MockClient.requests = []
    monkeypatch.setattr(analyzer.httpx, "AsyncClient", _MockClient)


def test_partial_task_validation_uses_one_targeted_repair_and_preserves_valid_records(monkeypatch):
    _configure(monkeypatch, repair=1)
    valid = _task("valid", "Profile read", source_refs=["S0R2"])
    invalid = _task("broken", "Profile update", ai_eligible=True, source_refs=["S0R3"])
    corrected = dict(
        invalid,
        ai_productivity_rationale="AI scaffolds routine form code and tests; a developer reviews validation and behavior.",
    )
    _MockClient.queue = [
        (_openai_response(_scope(valid, invalid)), 200),
        (_openai_response({"replacements": [{"slot": 1, "task": corrected}]}), 200),
    ]

    scope = asyncio.run(analyzer.analyze("Build profile viewing and editing."))

    assert len(_MockClient.requests) == 2
    assert _MockClient.requests[0]["body"]["model"] == _MockClient.requests[1]["body"]["model"]
    assert _MockClient.requests[0]["body"]["provider"] == {"require_parameters": True}
    repaired_request = _MockClient.requests[1]["body"]["messages"][-1]["content"]
    assert '"slot": 1' in repaired_request and '"task_ref": "valid"' in repaired_request
    assert [task.name for task in scope.tasks] == ["Profile read", "Profile update"]
    assert scope.tasks[0].source_refs == ["S0R2"]
    assert scope.tasks[0].activity_id != "valid"
    assert scope.tasks[1].ai_productivity_rationale == corrected["ai_productivity_rationale"]


def test_grouped_workbook_rows_fail_without_a_second_paid_request(monkeypatch):
    _configure(monkeypatch, repair=1)
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Feature", "Estimated Hours"])
    sheet.append(["Login", None])
    sheet.append(["Profile", None])
    source = BytesIO()
    workbook.save(source)
    grouped = _task(
        "combined",
        "Login and profile",
        source_refs=["S0R2", "S0R3"],
    )
    _MockClient.queue = [(_openai_response(_scope(grouped)), 200)]
    with pytest.raises(analyzer.AnalysisError, match="Workbook row analysis failed validation"):
        asyncio.run(
            analyzer.analyze(
                "Estimate the login and profile rows.", workbook_source=source.getvalue()
            )
        )
    assert len(_MockClient.requests) == 1


def test_workbook_column_mapping_uses_unique_stack_component_without_ai_alias():
    from estimation_bot.models import ProjectScope, Task
    from estimation_bot.workbooks import prepare_workbook_scope

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Feature", "Python", "React", "Estimated Hours"])
    sheet.append(["Search", None, None, None])
    source = BytesIO()
    workbook.save(source)
    scope = ProjectScope(
        tasks=[
            Task(
                name="Search",
                technologies=["Python, REST API", "React"],
                technology_allocations=[
                    {"technology": "Python, REST API", "share": 0.75},
                    {"technology": "React", "share": 0.25},
                ],
                human_hours=8,
                source_refs=["S0R2"],
            )
        ],
        project_management_applicable=False,
    )
    prepared, *_ = prepare_workbook_scope(scope, source.getvalue())
    assert {item.technology: item.column_label for item in prepared.technology_column_mappings} == {
        "Python, REST API": "Python",
        "React": "React",
    }


def test_single_workbook_batch_sends_structured_row_evidence_to_analyzer(monkeypatch):
    from estimation_bot.models import ProjectScope, Task

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Feature", "Estimated Hours"])
    sheet.append(["Login", None])
    source = BytesIO()
    workbook.save(source)
    seen = []

    async def analysis_stub(text, **kwargs):
        seen.append((text, kwargs))
        return ProjectScope(
            tasks=[Task(name="Login", human_hours=4, source_refs=["S0R2"])],
            project_management_applicable=False,
        )

    monkeypatch.setattr(main, "analyze", analysis_stub)
    main.validated_scope_cache.clear()
    asyncio.run(main._cached_analysis("raw extraction", workbook_source=source.getvalue()))
    assert len(seen) == 1
    assert "S0R2 [candidate" in seen[0][0]
    assert seen[0][1]["workbook_required_refs"] == frozenset({"S0R2"})


def test_unknown_coverage_reference_repairs_only_the_relationship(monkeypatch):
    _configure(monkeypatch, repair=1)
    child = _task(
        "child",
        "Additional validation",
        covered_by=["missing-parent"],
        incremental=True,
        description="Add validation beyond the parent activity.",
    )
    parent = _task("parent", "Primary workflow")
    corrected = dict(child, covered_by=["parent"])
    _MockClient.queue = [
        (_openai_response(_scope(child, parent)), 200),
        (_openai_response({"replacements": [{"slot": 0, "task": corrected}]}), 200),
    ]
    scope = asyncio.run(analyzer.analyze("Build a primary workflow with additional validation."))
    assert len(scope.tasks) == 2
    assert scope.tasks[0].covered_by == [scope.tasks[1].activity_id]
    assert scope.tasks[0].incremental is True
    assert scope.tasks[1].name == "Primary workflow"


def test_coverage_cycle_repair_changes_relationships_without_changing_effort(monkeypatch):
    _configure(monkeypatch, repair=1)
    first = _task("first", "First activity", covered_by=["second"])
    second = _task("second", "Second activity", covered_by=["first"])
    fixed_first = dict(first, covered_by=[])
    fixed_second = dict(second, covered_by=[])
    _MockClient.queue = [
        (_openai_response(_scope(first, second)), 200),
        (
            _openai_response(
                {
                    "replacements": [
                        {"slot": 0, "task": fixed_first},
                        {"slot": 1, "task": fixed_second},
                    ]
                }
            ),
            200,
        ),
    ]
    scope = asyncio.run(analyzer.analyze("Build a first activity and a second activity."))
    assert [task.covered_by for task in scope.tasks] == [[], []]
    assert len(_MockClient.requests) == 2


def test_repair_disabled_fails_without_second_request(monkeypatch):
    _configure(monkeypatch, repair=0)
    invalid = _task("broken", "AI task", ai_eligible=True)
    _MockClient.queue = [(_openai_response(_scope(invalid)), 200)]
    with pytest.raises(analyzer.AnalysisError, match="ProjectScope validation"):
        asyncio.run(analyzer.analyze("Build an AI supported feature."))
    assert len(_MockClient.requests) == 1


def test_input_limit_rejects_before_provider_request(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(analyzer.settings, "ai_max_input_chars", 32)
    _MockClient.requests = []

    with pytest.raises(analyzer.AnalysisInputTooLarge, match="no AI request was made"):
        asyncio.run(analyzer.analyze("Build a customer portal with profile management."))
    assert _MockClient.requests == []


def test_transient_provider_error_retries_same_selected_model(monkeypatch):
    _configure(monkeypatch)

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(analyzer.asyncio, "sleep", no_wait)
    valid = _task("ready", "Read profile")
    _MockClient.queue = [
        ({"error": {"message": "temporary"}}, 503),
        (_openai_response(_scope(valid)), 200),
    ]
    scope = asyncio.run(analyzer.analyze("Read user profile details."))
    assert scope.tasks[0].name == "Read profile"
    assert len(_MockClient.requests) == 2
    assert all(request["body"]["model"] == "offline-test-model" for request in _MockClient.requests)


@pytest.mark.parametrize(
    "bad_response",
    [
        {"replacements": []},
        {
            "replacements": [
                {"slot": 0, "task": _task("changed-id", "Invalid task", ai_eligible=True)}
            ]
        },
        {
            "replacements": [
                {
                    "slot": 0,
                    "task": dict(
                        _task(
                            "broken",
                            "AI task",
                            ai_eligible=True,
                            effort_breakdown=[{"activity": "New estimate", "hours": 99}],
                        ),
                        ai_productivity_rationale="AI supports scaffolding; human validates.",
                    ),
                }
            ]
        },
    ],
)
def test_unrecoverable_or_identity_changing_correction_fails_closed(monkeypatch, bad_response):
    _configure(monkeypatch, repair=1)
    invalid = _task("broken", "AI task", ai_eligible=True)
    _MockClient.queue = [
        (_openai_response(_scope(invalid)), 200),
        (_openai_response(bad_response), 200),
    ]
    with pytest.raises(analyzer.AnalysisError):
        asyncio.run(analyzer.analyze("Build an AI supported feature."))
    assert len(_MockClient.requests) == 2


def test_cumulative_cost_limit_covers_initial_analysis_and_repair(monkeypatch):
    _configure(monkeypatch, repair=1, cost_cap=0.00015)
    invalid = _task("broken", "AI task", ai_eligible=True)
    corrected = dict(
        invalid, ai_productivity_rationale="AI supports scaffolding; a human verifies the output."
    )
    _MockClient.queue = [
        (_openai_response(_scope(invalid), cost=0.0001), 200),
        (_openai_response({"replacements": [{"slot": 0, "task": corrected}]}, cost=0.0001), 200),
    ]
    with pytest.raises(analyzer.AnalysisError, match="cumulative"):
        asyncio.run(analyzer.analyze("Build an AI supported feature."))
    assert len(_MockClient.requests) == 1


def test_simulated_shared_pipeline_serves_normal_message_estimation(monkeypatch):
    _configure(monkeypatch)
    task = _task(
        "profile-read",
        "Read profile",
        effort_breakdown=[{"activity": "Profile query and display", "hours": 4}],
    )
    _MockClient.queue = [(_openai_response(_scope(task)), 200)]
    monkeypatch.setattr(main, "persist", lambda *args: None)
    response = asyncio.run(
        main.estimate_text(main.EstimateRequest(requirements="Read user profile details."))
    )
    assert response["estimate"].development_hours == 4
    assert response["scope"].tasks[0].activity_id != "profile-read"
    assert len(_MockClient.requests) == 1
