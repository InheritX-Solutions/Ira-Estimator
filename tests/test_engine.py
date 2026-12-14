import pytest

from estimation_bot import engine
from estimation_bot.engine import calculate
from estimation_bot.models import ProjectScope, Task


def _ai_eligible_scope() -> ProjectScope:
    return ProjectScope(
        tasks=[
            Task(
                name="List users",
                kind="crud_list",
                ai_eligible=True,
                ai_productivity_rationale="AI-assisted code generation and test scaffolding reduce repetitive CRUD implementation while human review remains required.",
            ),
            Task(name="Create user", kind="crud_create", shared_key="create"),
        ],
        project_management_applicable=False,
    )


def test_authoritative_standards_and_ai_adjustment_once(monkeypatch):
    monkeypatch.setattr(engine.settings, "ai_productivity_enabled", True)
    monkeypatch.setattr(engine.settings, "ai_productivity_reduction_pct", 50)
    result = calculate(_ai_eligible_scope())
    assert result.development_hours == 4
    assert result.supporting["qa"] == 1.25
    assert result.supporting["project_setup"] == 8
    assert result.grand_total_hours == 13.25
    line = next(line for line in result.lines if line.name == "List users")
    assert line.baseline_hours == 4
    assert line.final_hours == 2
    assert line.ai_assisted_hours == 2
    assert "reduction 50% applied once" in line.rationale
    assert line.activity_id == "general_list_users"


def test_ai_productivity_reduction_is_off_by_default(monkeypatch):
    monkeypatch.setattr(engine.settings, "ai_productivity_enabled", False)
    result = calculate(_ai_eligible_scope())
    line = next(line for line in result.lines if line.name == "List users")
    assert line.final_hours == line.baseline_hours == 4
    assert line.ai_assisted_hours == 0
    assert "No AI-assisted productivity reduction applied" in line.rationale
    assert result.development_hours == 6
    assert result.supporting["qa"] == 2
    assert result.grand_total_hours == 16


def test_ai_productivity_reduction_percentage_is_configurable(monkeypatch):
    monkeypatch.setattr(engine.settings, "ai_productivity_enabled", True)
    monkeypatch.setattr(engine.settings, "ai_productivity_reduction_pct", 25)
    line = next(line for line in calculate(_ai_eligible_scope()).lines if line.name == "List users")
    assert line.final_hours == 3
    assert line.ai_assisted_hours == 1


def test_ai_productivity_reduction_pct_must_be_between_0_and_100():
    from estimation_bot.config import Settings

    assert Settings(_env_file=None).ai_productivity_enabled is False
    assert Settings(_env_file=None).ai_productivity_reduction_pct == 50
    for invalid in (0, 100, -5, 150):
        with pytest.raises(ValueError, match="AI_PRODUCTIVITY_REDUCTION_PCT"):
            Settings(_env_file=None, ai_productivity_reduction_pct=invalid)


def test_deduplicates_explicitly_shared_foundation():
    scope = ProjectScope(
        tasks=[
            Task(
                name="Authentication foundation",
                module="Accounts",
                technologies=["Python"],
                human_hours=10,
                shared_key="auth",
            ),
            Task(
                name="Authentication foundation",
                module="Billing",
                technologies=["Python"],
                human_hours=10,
                shared_key="auth",
            ),
        ],
        project_management_applicable=False,
    )
    result = calculate(scope)
    assert result.development_hours == 10
    assert len([x for x in result.lines if x.category == "development"]) == 1


def test_shared_key_cannot_merge_distinct_activity_identities():
    scope = ProjectScope(
        tasks=[
            Task(name="Login form", human_hours=4, shared_key="foundation"),
            Task(name="Password reset", human_hours=4, shared_key="foundation"),
        ],
        project_management_applicable=False,
    )
    try:
        calculate(scope)
    except ValueError as exc:
        assert "incompatible activity identities" in str(exc)
    else:
        raise AssertionError("Distinct activities must not be silently consolidated")


def test_shared_activity_keeps_all_source_rows_and_counts_hours_once():
    scope = ProjectScope(
        tasks=[
            Task(
                name="Shared authentication foundation",
                module="Auth",
                human_hours=10,
                shared_key="auth",
                source_refs=["S0R3"],
            ),
            Task(
                name="Shared authentication foundation",
                module="Accounts",
                human_hours=10,
                shared_key="auth",
                source_refs=["S0R9"],
            ),
        ],
        project_management_applicable=False,
    )
    result = calculate(scope)
    line = next(line for line in result.lines if line.category == "development")
    assert line.final_hours == 10
    assert line.source_refs == ["S0R3", "S0R9"]
    assert line.destination_ref == "S0R3"


def test_fully_covered_activity_is_not_added_but_incremental_scope_is():
    scope = ProjectScope(
        tasks=[
            Task(name="Authentication", activity_id="authentication", human_hours=8),
            Task(
                name="Login session handling",
                activity_id="sessions",
                covered_by=["authentication"],
                human_hours=6,
            ),
            Task(
                name="MFA challenge flow",
                activity_id="mfa",
                covered_by=["authentication"],
                incremental=True,
                description="Add a distinct second factor challenge flow",
                human_hours=4,
            ),
        ],
        project_management_applicable=False,
    )
    result = calculate(scope)
    assert [line.name for line in result.lines if line.category == "development"] == [
        "Authentication",
        "MFA challenge flow",
    ]
    assert result.development_hours == 12


def test_complex_qa_is_within_authorized_band():
    result = calculate(
        ProjectScope(
            complex_project=True,
            tasks=[Task(name="API", human_hours=100)],
            project_management_applicable=False,
        )
    )
    assert result.supporting["qa"] == 37.5


def test_normal_deployment_standard_accepts_scalar_hours():
    result = calculate(
        ProjectScope(
            tasks=[
                Task(name="Deploy web client", kind="frontend_deployment"),
                Task(name="Deploy API", kind="backend_deployment"),
            ],
            project_management_applicable=False,
        )
    )
    assert result.supporting["frontend_deployment"] == 8
    assert result.supporting["backend_deployment"] == 10


def test_complex_deployment_standard_uses_authorized_range():
    result = calculate(
        ProjectScope(
            complex_project=True,
            tasks=[
                Task(name="Deploy web client", kind="frontend_deployment"),
                Task(name="Deploy API", kind="backend_deployment"),
            ],
            project_management_applicable=False,
        )
    )
    assert result.supporting["frontend_deployment"] == 24
    assert result.supporting["backend_deployment"] == 24


def test_explicit_technology_shares_reconcile_to_task_effort():
    task = Task(
        name="Build full-stack checkout",
        technologies=["Python", "React"],
        technology_allocations=[
            {"technology": "Python", "share": 0.6},
            {"technology": "React", "share": 0.4},
        ],
        human_hours=10,
    )
    result = calculate(ProjectScope(tasks=[task], project_management_applicable=False))
    development = next(line for line in result.lines if line.category == "development")
    assert development.technology_hours == {"Python": 6, "React": 4}
    assert sum(development.technology_hours.values()) == development.final_hours


def test_fractional_custom_hours_reconcile_exactly_after_technology_allocation():
    task = Task(
        name="Custom fractional effort",
        technologies=["Python", "React", "SQL"],
        technology_allocations=[
            {"technology": "Python", "share": 0.333333},
            {"technology": "React", "share": 0.333333},
            {"technology": "SQL", "share": 0.333334},
        ],
        human_hours=0.333,
    )
    estimate = calculate(ProjectScope(tasks=[task], project_management_applicable=False))
    line = next(item for item in estimate.lines if item.category == "development")
    assert sum(line.technology_hours.values()) == line.final_hours


def test_supporting_effort_is_cross_functional_without_workbook_semantics():
    scope = ProjectScope(
        tasks=[
            Task(
                name="API",
                technologies=["Python"],
                technology_allocations=[{"technology": "Python", "share": 1}],
                human_hours=2,
            ),
            Task(
                name="UI",
                technologies=["React"],
                technology_allocations=[{"technology": "React", "share": 1}],
                human_hours=2,
            ),
        ],
        project_management_applicable=False,
    )
    result = calculate(scope)
    qa = next(line for line in result.lines if line.name == "Qa")
    assert qa.technology_hours == {"Cross-functional": 1.25}
    assert sum(qa.technology_hours.values()) == qa.final_hours


def test_workbook_semantics_allow_supporting_split_without_changing_category():
    scope = ProjectScope(
        tasks=[
            Task(
                name="API",
                technologies=["Python"],
                technology_allocations=[{"technology": "Python", "share": 1}],
                human_hours=2,
            ),
            Task(
                name="UI",
                technologies=["React"],
                technology_allocations=[{"technology": "React", "share": 1}],
                human_hours=2,
            ),
        ],
        project_management_applicable=False,
        supporting_hours_by_technology=True,
    )
    result = calculate(scope)
    qa = next(line for line in result.lines if line.name == "Qa")
    assert qa.category == "supporting"
    assert qa.technology_hours == {"Python": 0.625, "React": 0.625}
