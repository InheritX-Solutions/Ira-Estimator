import asyncio

from estimation_bot import engine, main
from estimation_bot.models import ProjectScope, Task


def test_estimate_endpoint_runs_calculator_and_persists_without_ai_call(monkeypatch):
    persisted = []

    async def analyze_stub(_requirements, **_kwargs):
        return ProjectScope(
            project_name="Deployment test",
            tasks=[Task(name="Deploy frontend", kind="frontend_deployment")],
            project_management_applicable=False,
        )

    monkeypatch.setattr(main, "analyze", analyze_stub)
    monkeypatch.setattr(main, "persist", lambda *args: persisted.append(args))
    response = asyncio.run(
        main.estimate_text(main.EstimateRequest(requirements="Deploy the frontend application."))
    )

    assert response["estimate"].supporting["frontend_deployment"] == 8
    assert response["estimate"].grand_total_hours == 16
    assert len(persisted) == 1


def test_linked_document_changes_are_resolved_before_cache_lookup(monkeypatch):
    current_document = "Document version one"
    calls = []

    def resolve(_text):
        return current_document

    async def analyze_stub(text, **_kwargs):
        calls.append(text)
        return ProjectScope(tasks=[Task(name=text, human_hours=1)])

    monkeypatch.setattr(main, "resolve_linked_documents", resolve)
    monkeypatch.setattr(main, "analyze", analyze_stub)
    main.validated_scope_cache.clear()

    async def exercise():
        first, _ = await main._cached_analysis(
            "Estimate https://docs.google.com/document/d/example/edit", namespace="chat:user-1"
        )
        nonlocal current_document
        current_document = "Document version two"
        second, _ = await main._cached_analysis(
            "Estimate https://docs.google.com/document/d/example/edit", namespace="chat:user-1"
        )
        return first, second

    first, second = asyncio.run(exercise())
    assert len(calls) == 2
    assert first.tasks[0].name != second.tasks[0].name


def test_normal_estimation_reconciles_coverage_and_ai_assisted_effort(monkeypatch):
    scope = ProjectScope(
        project_name="Coverage check",
        tasks=[
            Task(
                name="Account security",
                activity_id="account_security",
                kind="custom",
                human_hours=10,
                effort_breakdown=[
                    {"activity": "Credential flow", "hours": 6},
                    {"activity": "Session checks and tests", "hours": 4},
                ],
                ai_eligible=True,
                ai_productivity_rationale="AI-assisted implementation and test scaffolding support this routine flow while a human reviews security behavior.",
            ),
            Task(
                name="Credential login screen",
                activity_id="login_screen",
                covered_by=["account_security"],
                human_hours=4,
            ),
            Task(
                name="MFA challenge",
                activity_id="mfa_challenge",
                covered_by=["account_security"],
                incremental=True,
                description="Add a separate MFA challenge beyond credential login",
                human_hours=4,
                effort_breakdown=[
                    {"activity": "MFA challenge implementation", "hours": 3},
                    {"activity": "verification", "hours": 1},
                ],
            ),
        ],
        project_management_applicable=False,
    )

    async def analyze_stub(_requirements, **_kwargs):
        return scope

    monkeypatch.setattr(main, "analyze", analyze_stub)
    monkeypatch.setattr(main, "persist", lambda *args: None)
    monkeypatch.setattr(engine.settings, "ai_productivity_enabled", True)
    monkeypatch.setattr(engine.settings, "ai_productivity_reduction_pct", 50)
    response = asyncio.run(
        main.estimate_text(
            main.EstimateRequest(requirements="Build secure account access and MFA.")
        )
    )
    development = [line for line in response["estimate"].lines if line.category == "development"]
    assert [line.name for line in development] == ["Account security", "MFA challenge"]
    assert development[0].baseline_hours == 10
    assert development[0].final_hours == 5
    assert development[0].ai_assisted_hours == 5
    assert response["estimate"].development_hours == 9
