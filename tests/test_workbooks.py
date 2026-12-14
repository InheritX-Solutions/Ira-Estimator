from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook, load_workbook

from estimation_bot.documents import _extract_xlsx
from estimation_bot.engine import calculate
from estimation_bot.models import Estimate, LedgerLine, ProjectScope, Task
from estimation_bot.workbooks import (
    _safe_output_headers,
    fill_workbook,
    plan_workbook_destinations,
    preflight_workbook,
    prepare_workbook_scope,
    workbook_context,
    workbook_evidence_rows,
)


@pytest.mark.parametrize(
    "technologies",
    [
        ("Python",),
        ("Python", "React"),
        ("Python", "React", "Flutter"),
        ("Python", "React", "Flutter", "Swift"),
    ],
)
def test_stacked_estimation_headers_support_any_number_of_technology_columns(technologies):
    workbook = Workbook()
    sheet = workbook.active
    sheet.cell(1, 1, "Feature")
    sheet.cell(1, 2, "Estimation")
    for column, technology in enumerate(technologies, start=2):
        sheet.cell(2, column, technology)
    sheet.cell(1, len(technologies) + 2, "Client Comments")
    for row_no, technology in enumerate(technologies, start=3):
        sheet.cell(row_no, 1, f"{technology} feature")
    source = BytesIO()
    workbook.save(source)

    preflight_workbook(source.getvalue())
    assert _safe_output_headers(sheet, set()) == set(technologies)
    scope = ProjectScope(
        tasks=[
            Task(
                name=f"{technology} feature",
                technologies=[technology],
                human_hours=row_no,
                source_refs=[f"S0R{row_no}"],
            )
            for row_no, technology in enumerate(technologies, start=3)
        ],
        project_management_applicable=False,
    )
    prepared, hours, technology_hours, support, support_technology = prepare_workbook_scope(
        scope, source.getvalue()
    )
    estimate = calculate(prepared, hours, technology_hours, support, support_technology)
    destination_plan = plan_workbook_destinations(source.getvalue(), estimate)
    completed = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, destination_plan=destination_plan))
    ).active
    for index, _technology in enumerate(technologies):
        row_no = index + 3
        for column in range(2, len(technologies) + 2):
            expected = row_no if column == index + 2 else None
            assert completed.cell(row_no, column).value == expected


def test_differently_worded_stacked_effort_heading_finds_all_technology_columns():
    workbook = Workbook()
    sheet = workbook.active
    sheet.cell(1, 1, "Requirement")
    sheet.cell(1, 2, "Estimated Effort")
    for column, technology in enumerate(("Python", "React", "Flutter", "Swift"), start=2):
        sheet.cell(2, column, technology)
    sheet.cell(3, 1, "Login")
    source = BytesIO()
    workbook.save(source)
    preflight_workbook(source.getvalue())
    assert _safe_output_headers(sheet, set()) == {"Python", "React", "Flutter", "Swift"}


def test_actual_workbook_project_facts_are_context_before_feature_rows():
    from pathlib import Path

    source = (Path(__file__).parent / "fixtures" / "ramsden_ai.xlsx").read_bytes()
    rows = {row.source_ref: row for row in workbook_evidence_rows(source)}
    assert {rows[f"S0R{row}"].role for row in (13, 15, 17)} == {"context"}
    assert rows["S0R21"].role == "candidate"


def test_narrative_detail_uses_parent_feature_without_swallowing_next_feature():
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Feature", "Description", "Python"])
    sheet.append(["Data extraction", "Collect product records", None])
    sheet.append(
        [
            None,
            "The collector records source errors, retries transient failures, and reports them to an operator.",
            None,
        ]
    )
    sheet.append([None, "Account created", None])
    source = BytesIO()
    workbook.save(source)
    evidence = {row.source_ref: row for row in workbook_evidence_rows(source.getvalue())}
    assert evidence["S0R3"].role == "detail"
    assert evidence["S0R3"].parent_ref == "S0R2"
    assert evidence["S0R4"].role == "candidate"
    scope = ProjectScope(
        tasks=[
            Task(
                name="Data extraction",
                technologies=["Python"],
                human_hours=6,
                source_refs=["S0R2", "S0R3"],
            ),
            Task(
                name="Account created",
                technologies=["Python"],
                human_hours=2,
                source_refs=["S0R4"],
            ),
        ],
        project_management_applicable=False,
    )
    prepared, hours, technology, support, support_technology = prepare_workbook_scope(
        scope, source.getvalue()
    )
    estimate = calculate(prepared, hours, technology, support, support_technology)
    plan = plan_workbook_destinations(source.getvalue(), estimate)
    filled = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, destination_plan=plan))
    ).active
    assert filled["C2"].value == 6
    assert filled["C3"].value is None
    assert filled["C4"].value == 2


def test_approved_authentication_standard_is_counted_once_with_covered_field():
    from estimation_bot.engine import round_estimate_hours

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Feature", "Python"])
    sheet.append(["Login", None])
    sheet.append(["Email field", None])
    sheet.append(["Session persistence", None])
    source = BytesIO()
    workbook.save(source)
    scope = ProjectScope(
        tasks=[
            Task(
                name="Login",
                activity_id="login",
                kind="email_password_auth",
                technologies=["Python"],
                source_refs=["S0R2"],
            ),
            Task(
                name="Email field",
                activity_id="email_field",
                covered_by=["login"],
                source_refs=["S0R3"],
            ),
            Task(
                name="Session persistence",
                activity_id="session",
                technologies=["Python"],
                human_hours=4,
                source_refs=["S0R4"],
            ),
        ],
        project_management_applicable=False,
    )
    prepared, hours, technology, support, support_technology = prepare_workbook_scope(
        scope, source.getvalue()
    )
    estimate = round_estimate_hours(
        calculate(prepared, hours, technology, support, support_technology)
    )
    plan = plan_workbook_destinations(source.getvalue(), estimate)
    filled = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, destination_plan=plan))
    ).active
    assert [filled[f"B{row}"].value for row in (2, 3, 4)] == [11, None, 4]
    assert estimate.development_hours == 15


def test_fills_dynamic_headers_and_preserves_existing_estimate():
    wb = Workbook()
    ws = wb.active
    ws.append(["Requirement", "Estimated Hours"])
    ws.append(["Login", None])
    ws.append(["Logout", 7])
    source = BytesIO()
    wb.save(source)
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[
            LedgerLine(
                name="Login",
                module="Auth",
                technology="Python",
                category="development",
                baseline_hours=10,
                final_hours=10,
                rationale="test",
            )
        ],
        development_hours=10,
        supporting={},
        grand_total_hours=10,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    out = load_workbook(BytesIO(fill_workbook(source.getvalue(), estimate)))
    assert out.active["B2"].value == 10
    assert out.active["B3"].value == 7


def test_ambiguous_structure_fails_closed():
    wb = Workbook()
    wb.active.append(["Feature", "Complexity"])
    source = BytesIO()
    wb.save(source)
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[],
        development_hours=0,
        supporting={},
        grand_total_hours=0,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    with pytest.raises(ValueError):
        fill_workbook(source.getvalue(), estimate)


def test_normalized_name_match_and_total_cell_reconciliation():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimate (Hours)"])
    ws.append(["Customer profile updates", None])
    ws.append(["Grand Total", None])
    source = BytesIO()
    wb.save(source)
    line = LedgerLine(
        name="Customer profile update",
        module="Accounts",
        technology="Python",
        category="development",
        baseline_hours=8,
        final_hours=8,
        rationale="test",
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line],
        development_hours=8,
        supporting={},
        grand_total_hours=8,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    result = load_workbook(BytesIO(fill_workbook(source.getvalue(), estimate)))
    assert result.active["B2"].value == 8
    assert result.active["B3"].value == 8


def test_technology_columns_require_single_explicit_technology():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours", "Python Hours", "React Hours"])
    ws.append(["Login", None, None, None])
    source = BytesIO()
    wb.save(source)
    line = LedgerLine(
        name="Login",
        module="Auth",
        technology="Python, React",
        category="development",
        baseline_hours=10,
        final_hours=10,
        rationale="test",
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line],
        development_hours=10,
        supporting={},
        grand_total_hours=10,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    with pytest.raises(ValueError, match="technology columns"):
        fill_workbook(source.getvalue(), estimate)


def test_technology_columns_use_explicit_task_shares():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours", "Python Hours", "React Hours"])
    ws.append(["Checkout", None, None, None])
    source = BytesIO()
    wb.save(source)
    line = LedgerLine(
        name="Checkout",
        module="Orders",
        technology="Python, React",
        technology_hours={"Python": 6, "React": 4},
        category="development",
        baseline_hours=10,
        final_hours=10,
        rationale="test",
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line],
        development_hours=10,
        supporting={},
        grand_total_hours=10,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    result = load_workbook(BytesIO(fill_workbook(source.getvalue(), estimate)))
    assert result.active["B2"].value == 10
    assert result.active["C2"].value == 6
    assert result.active["D2"].value == 4


def test_contextual_mapping_handles_hierarchy_and_technology_headers_without_hours_word():
    wb = Workbook()
    cover = wb.active
    cover.title = "Cover"
    cover["A1"] = "Project background"
    ws = wb.create_sheet("Scope")
    ws.merge_cells("A1:G1")
    ws["A1"] = "Project feature estimation"
    ws.append([])
    ws.append(["ID", "Module", "Sub-Module", "Requirement", None, None, "Notes"])
    ws.append([None, None, None, None, "React", "Python", None])
    ws.append([])
    ws.append(
        ["1", "Accounts", "Profile", "Allow a user to update profile details", None, None, None]
    )
    source = BytesIO()
    wb.save(source)
    line = LedgerLine(
        name="Update customer profile",
        module="Accounts",
        technology="React, Python",
        technology_hours={"React": 5, "Python": 5},
        category="development",
        baseline_hours=10,
        final_hours=10,
        rationale="test",
        source_refs=["S1R6"],
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line],
        development_hours=10,
        supporting={},
        grand_total_hours=10,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    output = load_workbook(BytesIO(fill_workbook(source.getvalue(), estimate)))
    assert output["Scope"]["E6"].value == 5
    assert output["Scope"]["F6"].value == 5
    assert output["Scope"]["A2"].value is None
    assert "A1:G1" in {str(region) for region in output["Scope"].merged_cells.ranges}


def test_workbook_analysis_context_uses_row_refs_and_ignores_empty_areas():
    wb = Workbook()
    ws = wb.active
    ws.title = "Requirements"
    ws.append(["Features", None, None])
    ws.append([None, None, None])
    ws.append(["Authentication", "Use email sign-in", "React"])
    ws["ZZ100000"].number_format = "0.00"  # Styled empty area must not dominate inspection.
    source = BytesIO()
    wb.save(source)
    context = workbook_context(source.getvalue())
    assert "S0R1" in context and "S0R3" in context
    assert "S0R2" not in context
    assert "React" in context
    assert _extract_xlsx(source.getvalue()) == context


def test_existing_technology_hours_are_preserved_in_the_authoritative_ledger():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "React", "Python"])
    ws.append(["Update profile", 6, 4])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[
            Task(
                name="Update profile",
                technologies=["React", "Python"],
                technology_allocations=[
                    {"technology": "React", "share": 0.5},
                    {"technology": "Python", "share": 0.5},
                ],
                human_hours=10,
                source_refs=["S0R2"],
            )
        ],
        project_management_applicable=False,
    )
    preserved_scope, saved_hours, saved_technology, saved_supporting, saved_support_technology = (
        prepare_workbook_scope(scope, source.getvalue())
    )
    estimate = calculate(
        preserved_scope, saved_hours, saved_technology, saved_supporting, saved_support_technology
    )
    task_line = next(line for line in estimate.lines if line.category == "development")
    assert task_line.final_hours == 10
    assert task_line.technology_hours == {"React": 6, "Python": 4}
    assert task_line.final_hours == 10


def test_existing_hours_on_a_row_shared_by_canonical_and_incremental_tasks_are_preserved_once():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours"])
    ws.append(["Authentication", 12])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[
            Task(
                activity_id="auth",
                name="Authentication foundation",
                technologies=["Python"],
                source_refs=["S0R2"],
                human_hours=8,
            ),
            Task(
                activity_id="auth_increment",
                name="Additional authentication flow",
                description="Adds account recovery to the authentication foundation.",
                technologies=["Python"],
                source_refs=["S0R2"],
                human_hours=4,
                incremental=True,
                covered_by=["auth"],
            ),
        ],
        project_management_applicable=False,
    )

    prepared, hours, technology, supporting, support_technology = prepare_workbook_scope(
        scope, source.getvalue()
    )
    estimate = calculate(prepared, hours, technology, supporting, support_technology)
    development = [line for line in estimate.lines if line.category == "development"]
    assert sum(line.existing_hours for line in development) == 12
    assert sum(line.final_hours for line in development) == 16


def test_ai_proposed_technology_alias_must_match_real_header_and_is_used_for_filling():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "Frontend"])
    ws.append(["Customer profile", None])
    source = BytesIO()
    wb.save(source)
    line = LedgerLine(
        name="Customer profile",
        module="Accounts",
        technology="React",
        technology_hours={"React": 4},
        category="development",
        baseline_hours=4,
        final_hours=4,
        rationale="test",
        source_refs=["S0R2"],
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line],
        development_hours=4,
        supporting={},
        grand_total_hours=4,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    result = load_workbook(
        BytesIO(
            fill_workbook(
                source.getvalue(), estimate, technology_column_mappings={"React": "Frontend"}
            )
        )
    )
    assert result.active["B2"].value == 4


def test_multiple_task_technologies_can_map_to_one_broader_workbook_column():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "Frontend"])
    ws.append(["User interface", None])
    source = BytesIO()
    wb.save(source)
    line = LedgerLine(
        name="User interface",
        module="UI",
        technology="React, Preact",
        technology_hours={"React": 3, "Preact": 2},
        category="development",
        baseline_hours=5,
        final_hours=5,
        rationale="test",
        source_refs=["S0R2"],
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line],
        development_hours=5,
        supporting={},
        grand_total_hours=5,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    result = load_workbook(
        BytesIO(
            fill_workbook(
                source.getvalue(),
                estimate,
                technology_column_mappings={"React": "Frontend", "Preact": "Frontend"},
            )
        )
    )
    assert result.active["B2"].value == 5


def test_task_technology_not_named_by_sheet_can_map_to_a_responsible_output_column():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "React", "Python"])
    ws.append(["Database design", None, None])
    ws.append(["Project Setup", None, None])
    ws.append(["QA", None, None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[
            Task(
                name="Database design",
                kind="custom",
                technologies=["PostgreSQL"],
                human_hours=8,
                source_refs=["S0R2"],
            )
        ],
        project_management_applicable=False,
        technology_column_mappings=[{"technology": "PostgreSQL", "column_label": "Python"}],
    )
    scope, hours, tech_hours, support, support_tech = prepare_workbook_scope(
        scope, source.getvalue()
    )
    estimate = calculate(scope, hours, tech_hours, support, support_tech)
    output = load_workbook(
        BytesIO(
            fill_workbook(
                source.getvalue(),
                estimate,
                technology_column_mappings={"PostgreSQL": "Python"},
            )
        )
    ).active
    assert output["C2"].value == 8
    assert output["C2"].value == 8
    # Supporting effort remains in the ledger and is not mislabeled into a
    # development technology column when this sheet has no supporting rows.


def test_prepared_scope_keeps_ai_technology_mappings_as_validated_models():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "Frontend"])
    ws.append(["Customer profile", None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[Task(name="Customer profile", technologies=["React"], source_refs=["S0R2"])],
        technology_column_mappings=[{"technology": "React", "column_label": "Frontend"}],
    )
    prepared, *_ = prepare_workbook_scope(scope, source.getvalue())
    assert prepared.technology_column_mappings[0].column_label == "Frontend"
    assert prepared.technology_column_mappings[0].technology == "React"


def test_ai_mapping_with_hours_suffix_resolves_to_the_actual_header_label():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "React"])
    ws.append(["Customer profile", None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[Task(name="Customer profile", technologies=["React"], source_refs=["S0R2"])],
        technology_column_mappings=[{"technology": "React", "column_label": "React Hours"}],
    )

    prepared, *_ = prepare_workbook_scope(scope, source.getvalue())

    assert prepared.technology_column_mappings[0].column_label == "React"


def test_stale_ai_alias_falls_back_to_an_exact_technology_header():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "React"])
    ws.append(["Customer profile", None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[Task(name="Customer profile", technologies=["React"], source_refs=["S0R2"])],
        technology_column_mappings=[{"technology": "React", "column_label": "Frontend"}],
    )

    prepared, *_ = prepare_workbook_scope(scope, source.getvalue())

    assert prepared.technology_column_mappings[0].column_label == "React"


def test_direct_technology_header_takes_precedence_over_a_different_ai_alias():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "React", "Frontend"])
    ws.append(["Customer profile", None, None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[Task(name="Customer profile", technologies=["React"], source_refs=["S0R2"])],
        technology_column_mappings=[{"technology": "React", "column_label": "Frontend"}],
    )

    prepared, *_ = prepare_workbook_scope(scope, source.getvalue())

    assert prepared.technology_column_mappings[0].column_label == "React"


def test_ai_mapping_to_unrecognized_output_header_fails_with_actionable_details():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "React"])
    ws.append(["Customer profile", None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[Task(name="Customer profile", technologies=["PostgreSQL"], source_refs=["S0R2"])],
        technology_column_mappings=[{"technology": "PostgreSQL", "column_label": "Database Team"}],
    )

    with pytest.raises(
        ValueError, match="PostgreSQL.*Database Team.*Detected output headers: React"
    ):
        prepare_workbook_scope(scope, source.getvalue())


def test_ai_mapping_cannot_target_a_description_column():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "PostgreSQL", "Description"])
    ws.append(["Customer profile", None, "Users can edit profile details"])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[Task(name="Customer profile", technologies=["Database"], source_refs=["S0R2"])],
        technology_column_mappings=[{"technology": "Database", "column_label": "Description"}],
    )

    with pytest.raises(
        ValueError, match="Database.*Description.*Detected output headers: PostgreSQL"
    ):
        prepare_workbook_scope(scope, source.getvalue())


def test_hierarchical_template_with_one_combined_deployment_row_reconciles_full_ledger():
    wb = Workbook()
    ws = wb.active
    ws["C5"], ws["D5"], ws["E5"] = "Module", "Sub-Module", "Description"
    ws["F6"], ws["G6"] = "React", "Python"
    ws["C8"], ws["D8"], ws["E8"] = "Accounts", "Profile", "Allow users to update profile details"
    ws["C10"] = "Database Design"
    ws["C11"] = "Project Setup"
    ws["C12"] = "Deployment"
    ws["C13"] = "UI/UX Design"
    ws["C14"] = "Project Management"
    ws["C15"] = "Quality Assurance"
    ws["C16"] = "TOTAL HOURS"
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[
            Task(
                name="Update profile",
                module="Accounts",
                technologies=["React", "Python"],
                technology_allocations=[
                    {"technology": "React", "share": 0.5},
                    {"technology": "Python", "share": 0.5},
                ],
                human_hours=8,
                source_refs=["S0R8"],
            ),
            Task(name="Database design", kind="database_design", source_refs=["S0R10"]),
            Task(name="Deploy frontend", kind="frontend_deployment", source_refs=["S0R12"]),
            Task(name="Deploy backend", kind="backend_deployment", source_refs=["S0R12"]),
        ],
        ui_ux_applicable=True,
    )
    scope, saved, saved_tech, saved_support, saved_support_tech = prepare_workbook_scope(
        scope, source.getvalue()
    )
    estimate = calculate(scope, saved, saved_tech, saved_support, saved_support_tech)
    completed = load_workbook(BytesIO(fill_workbook(source.getvalue(), estimate)))
    result_sheet = completed.active
    assert result_sheet["F8"].value + result_sheet["G8"].value == 8
    assert result_sheet["F12"].value + result_sheet["G12"].value == 18
    assert result_sheet["F16"].value + result_sheet["G16"].value == estimate.grand_total_hours
    assert (
        sum(result_sheet.cell(row, 6).value or 0 for row in range(8, 16))
        + sum(result_sheet.cell(row, 7).value or 0 for row in range(8, 16))
        == estimate.grand_total_hours
    )


def test_standard_uiux_alias_is_reconciled_to_one_canonical_ledger_activity():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "Estimated Hours"])
    ws.append(["UI/UX Design", None])
    ws.append(["Project Setup", None])
    ws.append(["QA", None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[Task(name="UI/UX Design", source_refs=["S0R2"])],
        ui_ux_applicable=True,
        project_management_applicable=False,
    )

    prepared, saved, saved_tech, saved_support, saved_support_tech = prepare_workbook_scope(
        scope, source.getvalue()
    )
    estimate = calculate(prepared, saved, saved_tech, saved_support, saved_support_tech)
    plan = plan_workbook_destinations(source.getvalue(), estimate)
    completed = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, destination_plan=plan))
    )

    uiux_lines = [line for line in estimate.lines if line.standard_key == "ui_ux"]
    assert len(uiux_lines) == 1
    assert plan.destinations[0].line_indices == [estimate.lines.index(uiux_lines[0])]
    assert completed.active["B2"].value == estimate.supporting["ui_ux"]


def test_destination_plan_reports_conflicting_distinct_activities_with_context():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "Estimated Hours"])
    ws.append(["UI/UX Design", None])
    source = BytesIO()
    wb.save(source)
    uiux = LedgerLine(
        activity_id="standard:ui_ux",
        standard_key="ui_ux",
        name="UI/UX",
        module="Shared",
        technology="Cross-functional",
        technology_hours={"Cross-functional": 2},
        category="supporting",
        baseline_hours=2,
        final_hours=2,
        rationale="Approved standard",
        source_refs=["S0R2"],
    )
    feature = LedgerLine(
        activity_id="accounts:login-screen",
        name="Login screen design",
        module="Accounts",
        technology="Cross-functional",
        technology_hours={"Cross-functional": 3},
        category="development",
        baseline_hours=3,
        final_hours=3,
        rationale="Distinct feature work",
        source_refs=["S0R2"],
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[uiux, feature],
        development_hours=3,
        supporting={"ui_ux": 2},
        grand_total_hours=5,
        assumptions=[],
        exclusions=[],
        questions=[],
    )

    with pytest.raises(ValueError, match="S0R2.*standard:ui_ux.*accounts:login-screen"):
        plan_workbook_destinations(source.getvalue(), estimate)


def test_destination_plan_allows_distinct_incremental_work_on_a_canonical_activity_row():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "Estimated Hours"])
    ws.append(["UI/UX Design", None])
    source = BytesIO()
    wb.save(source)
    lines = [
        LedgerLine(
            activity_id="standard:ui_ux",
            standard_key="ui_ux",
            activity_aliases=["uiux_design"],
            name="UI UX",
            module="Shared",
            technology="Unspecified",
            technology_hours={"Unspecified": 2},
            category="supporting",
            baseline_hours=2,
            final_hours=2,
            rationale="Approved standard",
            source_refs=["S0R2"],
        ),
        LedgerLine(
            activity_id="uiux:prototype",
            name="Prototype interaction flow",
            module="Design",
            technology="Unspecified",
            technology_hours={"Unspecified": 3},
            category="development",
            baseline_hours=3,
            final_hours=3,
            incremental=True,
            covered_by=["uiux_design"],
            rationale="Explicit incremental scope",
            source_refs=["S0R2"],
        ),
        LedgerLine(
            activity_id="uiux:accessibility",
            name="Accessibility review",
            module="Design",
            technology="Unspecified",
            technology_hours={"Unspecified": 2},
            category="development",
            baseline_hours=2,
            final_hours=2,
            incremental=True,
            covered_by=["uiux_design"],
            rationale="Distinct incremental scope",
            source_refs=["S0R2"],
        ),
    ]
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=lines,
        development_hours=5,
        supporting={"ui_ux": 2},
        grand_total_hours=7,
        assumptions=[],
        exclusions=[],
        questions=[],
    )

    plan = plan_workbook_destinations(source.getvalue(), estimate)
    completed = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, destination_plan=plan))
    )

    assert plan.destinations[0].line_indices == [0, 1, 2]
    assert completed.active["B2"].value == 7


def test_writer_rejects_a_destination_plan_that_omits_ledger_lines():
    wb = Workbook()
    ws = wb.active
    ws.append(["Work item", "Estimated Hours"])
    ws.append(["Login", None])
    source = BytesIO()
    wb.save(source)
    line = LedgerLine(
        name="Login",
        module="Auth",
        technology="Unspecified",
        technology_hours={"Unspecified": 8},
        category="development",
        baseline_hours=8,
        final_hours=8,
        rationale="test",
        source_refs=["S0R2"],
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line],
        development_hours=8,
        supporting={},
        grand_total_hours=8,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    plan = plan_workbook_destinations(source.getvalue(), estimate)
    incomplete = plan.model_copy(update={"destinations": []})

    with pytest.raises(ValueError, match="map every authoritative estimate line exactly once"):
        fill_workbook(source.getvalue(), estimate, destination_plan=incomplete)


def test_vertical_merged_technology_cells_accumulate_all_mapped_requirement_rows():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "React", "Python"])
    ws.append(["Authentication", None, None])
    ws.append(["Login screen", None, None])
    ws.append(["Grand Total", None, None])
    ws.merge_cells("B2:B3")
    ws.merge_cells("B4:C4")
    source = BytesIO()
    wb.save(source)
    lines = [
        LedgerLine(
            name="Authentication",
            module="Accounts",
            technology="React",
            technology_hours={"React": 5},
            category="development",
            baseline_hours=5,
            final_hours=5,
            rationale="test",
            source_refs=["S0R2"],
        ),
        LedgerLine(
            name="Login screen",
            module="Accounts",
            technology="React, Python",
            technology_hours={"React": 7, "Python": 3},
            category="development",
            baseline_hours=10,
            final_hours=10,
            rationale="test",
            source_refs=["S0R3"],
        ),
    ]
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=lines,
        development_hours=15,
        supporting={},
        grand_total_hours=15,
        assumptions=[],
        exclusions=[],
        questions=[],
    )

    result = load_workbook(BytesIO(fill_workbook(source.getvalue(), estimate))).active

    assert result["B2"].value == 12
    assert result["C3"].value == 3
    assert result["B4"].value == 15
    assert "B2:B3" in {str(region) for region in result.merged_cells.ranges}


def test_existing_vertical_merged_estimate_is_reconciled_as_a_shared_cell():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "React"])
    ws.append(["Authentication", 12])
    ws.append(["Login screen", None])
    ws.merge_cells("B2:B3")
    source = BytesIO()
    wb.save(source)
    line1 = LedgerLine(
        name="Authentication",
        module="Accounts",
        technology="React",
        technology_hours={"React": 5},
        category="development",
        baseline_hours=5,
        final_hours=5,
        rationale="test",
        source_refs=["S0R2"],
    )
    line2 = LedgerLine(
        name="Login screen",
        module="Accounts",
        technology="React",
        technology_hours={"React": 7},
        category="development",
        baseline_hours=7,
        final_hours=7,
        rationale="test",
        source_refs=["S0R3"],
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line1, line2],
        development_hours=12,
        supporting={},
        grand_total_hours=12,
        assumptions=[],
        exclusions=[],
        questions=[],
    )

    result = load_workbook(BytesIO(fill_workbook(source.getvalue(), estimate))).active
    assert result["B2"].value == 12
    with pytest.raises(ValueError, match="existing value was preserved"):
        fill_workbook(
            source.getvalue(),
            estimate.model_copy(
                update={
                    "grand_total_hours": 13,
                    "development_hours": 13,
                    "lines": [
                        line1,
                        line2.model_copy(
                            update={"final_hours": 8, "technology_hours": {"React": 8}}
                        ),
                    ],
                }
            ),
        )


def test_vertical_merged_existing_cell_is_not_misread_as_first_task_estimate():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "React"])
    ws.append(["Authentication", 12])
    ws.append(["Login screen", None])
    ws.merge_cells("B2:B3")
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[
            Task(
                name="Authentication", technologies=["React"], source_refs=["S0R2"], human_hours=5
            ),
            Task(name="Login screen", technologies=["React"], source_refs=["S0R3"], human_hours=7),
        ],
        project_management_applicable=False,
    )

    _, saved_hours, saved_technology, _, _ = prepare_workbook_scope(scope, source.getvalue())
    assert saved_hours == {}
    assert saved_technology == {}


def test_horizontally_merged_existing_output_is_preserved_as_shared_effort():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "React", "Python"])
    ws.append(["Authentication", 9, None])
    ws.merge_cells("B2:C2")
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[
            Task(
                name="Authentication",
                technologies=["React", "Python"],
                technology_allocations=[
                    {"technology": "React", "share": 0.5},
                    {"technology": "Python", "share": 0.5},
                ],
                source_refs=["S0R2"],
                human_hours=12,
            )
        ],
        project_management_applicable=False,
    )

    _, saved_hours, saved_technology, _, _ = prepare_workbook_scope(scope, source.getvalue())
    assert saved_hours == {"S0R2": 9}
    assert saved_technology == {}


def test_existing_summary_totals_are_preserved_or_require_explicit_recalculation():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours"])
    ws.append(["Login", None])
    ws.append(["Grand Total", 99])
    source = BytesIO()
    wb.save(source)
    line = LedgerLine(
        name="Login",
        module="Auth",
        technology="Unspecified",
        category="development",
        baseline_hours=8,
        final_hours=8,
        rationale="test",
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line],
        development_hours=8,
        supporting={},
        grand_total_hours=8,
        assumptions=[],
        exclusions=[],
        questions=[],
    )

    with pytest.raises(ValueError, match="Existing total.*conflicts with the ledger total"):
        fill_workbook(source.getvalue(), estimate)
    recalculated = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, recalculate=True))
    )
    assert recalculated.active["B3"].value == 8


def test_formula_output_without_verifiable_cached_result_fails_safely():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours"])
    ws.append(["Login", "=4+4"])
    source = BytesIO()
    wb.save(source)
    line = LedgerLine(
        name="Login",
        module="Auth",
        technology="Unspecified",
        category="development",
        baseline_hours=8,
        final_hours=8,
        rationale="test",
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line],
        development_hours=8,
        supporting={},
        grand_total_hours=8,
        assumptions=[],
        exclusions=[],
        questions=[],
    )

    with pytest.raises(ValueError, match="Formula cell for 'Login'.*cannot be verified"):
        fill_workbook(source.getvalue(), estimate)
    assert load_workbook(BytesIO(source.getvalue()), data_only=False).active["B2"].value == "=4+4"


def test_formula_total_is_preserved_and_marked_for_recalculation():
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Feature", "Estimated Hours"])
    sheet.append(["Login", None])
    sheet.append(["Grand total", "=SUM(B2:B2)"])
    source = BytesIO()
    workbook.save(source)
    estimate = Estimate(
        project_name="Formula fixture",
        overview="",
        lines=[
            LedgerLine(
                name="Login",
                module="Auth",
                technology="Unspecified",
                category="development",
                baseline_hours=8,
                final_hours=8,
                rationale="offline fixture",
            )
        ],
        development_hours=8,
        supporting={},
        grand_total_hours=8,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    completed = load_workbook(BytesIO(fill_workbook(source.getvalue(), estimate)))
    assert completed.active["B2"].value == 8
    assert completed.active["B3"].value == "=SUM(B2:B2)"
    assert completed.calculation.fullCalcOnLoad is True


def test_authoritative_ledger_rejects_nonreconciling_technology_allocations():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "React", "Python"])
    ws.append(["Login", None, None])
    source = BytesIO()
    wb.save(source)
    line = LedgerLine(
        name="Login",
        module="Auth",
        technology="React, Python",
        technology_hours={"React": 3, "Python": 4},
        category="development",
        baseline_hours=8,
        final_hours=8,
        rationale="test",
    )
    estimate = Estimate(
        project_name="x",
        overview="",
        lines=[line],
        development_hours=8,
        supporting={},
        grand_total_hours=8,
        assumptions=[],
        exclusions=[],
        questions=[],
    )

    with pytest.raises(ValueError, match="technology allocations.*do not reconcile"):
        fill_workbook(source.getvalue(), estimate)


def test_missing_supporting_rows_remain_in_ledger_and_are_reported_as_unmapped():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours", "React Hours"])
    ws.append(["Account screen", None, None])
    source = BytesIO()
    wb.save(source)
    estimate = calculate(
        ProjectScope(
            tasks=[
                Task(
                    name="Account screen",
                    technologies=["React"],
                    human_hours=8,
                    source_refs=["S0R2"],
                )
            ],
            project_management_applicable=False,
        )
    )
    plan = plan_workbook_destinations(source.getvalue(), estimate)
    assert plan.unmapped_supporting_indices
    output = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, destination_plan=plan))
    ).active
    assert output["B2"].value == 8
    assert sum(estimate.lines[index].final_hours for index in plan.unmapped_supporting_indices) > 0
    assert estimate.grand_total_hours == estimate.development_hours + sum(
        estimate.supporting.values()
    )


def test_destination_planner_rejects_total_and_notes_rows_as_development_targets():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours"])
    ws.append(["Login", None])
    ws.append(["Notes", None])
    ws.append(["Grand Total", None])
    source = BytesIO()
    wb.save(source)
    for ref in ("S0R3", "S0R4"):
        estimate = Estimate(
            project_name="Test",
            overview="",
            lines=[
                LedgerLine(
                    name="Login",
                    module="Auth",
                    technology="Unknown",
                    technology_hours={"Unknown": 8},
                    category="development",
                    baseline_hours=8,
                    final_hours=8,
                    rationale="fixture",
                    source_refs=[ref],
                    destination_ref=ref,
                )
            ],
            development_hours=8,
            supporting={},
            grand_total_hours=8,
            assumptions=[],
            exclusions=[],
            questions=[],
        )
        with pytest.raises(ValueError, match="total, note, or summary row"):
            plan_workbook_destinations(source.getvalue(), estimate)


def test_preflight_rejects_unsupported_excel_extensions_before_openpyxl_mutates_them():
    wb = Workbook()
    wb.active.append(["Feature", "Estimated Hours"])
    source = BytesIO()
    wb.save(source)
    augmented = BytesIO()
    with (
        ZipFile(BytesIO(source.getvalue())) as original,
        ZipFile(augmented, "w", compression=ZIP_DEFLATED) as output,
    ):
        for name in original.namelist():
            output.writestr(name, original.read(name))
        output.writestr("xl/activeX/activeX1.bin", b"not-preservable")
    with pytest.raises(ValueError, match="cannot be preserved safely"):
        preflight_workbook(augmented.getvalue())


def test_preflight_bounds_zip_expansion_ratio():
    wb = Workbook()
    wb.active.append(["Feature", "Estimated Hours"])
    source = BytesIO()
    wb.save(source)
    augmented = BytesIO()
    with (
        ZipFile(BytesIO(source.getvalue())) as original,
        ZipFile(augmented, "w", compression=ZIP_DEFLATED) as output,
    ):
        for name in original.namelist():
            output.writestr(name, original.read(name))
        output.writestr("xl/expansion-test.bin", b"0" * (1024 * 1024))
    with pytest.raises(ValueError, match="safe decompression limit"):
        preflight_workbook(augmented.getvalue())


def test_duplicate_evidence_rows_for_same_feature_write_once():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours"])
    ws.append(["Login", None])
    ws.append(["Login", None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[
            Task(
                name="Login",
                human_hours=8,
                source_refs=["S0R2", "S0R3"],
                workbook_destination_ref="S0R2",
            )
        ],
        project_management_applicable=False,
    )
    prepared, *_ = prepare_workbook_scope(scope, source.getvalue())
    estimate = calculate(prepared)
    line = next(item for item in estimate.lines if item.category == "development")
    plan = plan_workbook_destinations(source.getvalue(), estimate)
    assert line.source_refs == ["S0R2", "S0R3"]
    assert line.destination_ref == "S0R2"
    assert [item.source_ref for item in plan.destinations] == ["S0R2"]
    output = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, destination_plan=plan))
    ).active
    assert output["B2"].value == 8
    assert output["B3"].value is None


def test_independently_labeled_rows_require_separate_effort_lines_and_destinations():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours"])
    ws.append(["Login", None])
    ws.append(["Password reset", None])
    source = BytesIO()
    wb.save(source)

    ambiguous = ProjectScope(
        tasks=[Task(name="Account access", human_hours=8, source_refs=["S0R2", "S0R3"])],
        project_management_applicable=False,
    )
    with pytest.raises(ValueError, match="multiple non-equivalent workbook rows"):
        prepare_workbook_scope(ambiguous, source.getvalue())

    distinct = ProjectScope(
        tasks=[
            Task(name="Login", human_hours=8, source_refs=["S0R2"]),
            Task(name="Password reset", human_hours=5, source_refs=["S0R3"]),
        ],
        project_management_applicable=False,
    )
    prepared, hours, technology, support, support_technology = prepare_workbook_scope(
        distinct, source.getvalue()
    )
    estimate = calculate(prepared, hours, technology, support, support_technology)
    plan = plan_workbook_destinations(source.getvalue(), estimate)
    output = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, destination_plan=plan))
    ).active
    assert output["B2"].value == 8
    assert output["B3"].value == 5


def test_same_label_with_different_row_content_is_not_collapsed_as_shared_evidence():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Details", "Estimated Hours"])
    ws.append(["Login", "Email and password", None])
    ws.append(["Login", "Password reset flow", None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[Task(name="Login", human_hours=8, source_refs=["S0R2", "S0R3"])],
        project_management_applicable=False,
    )

    with pytest.raises(ValueError, match="multiple non-equivalent workbook rows"):
        prepare_workbook_scope(scope, source.getvalue())


def test_shared_support_uses_the_analyzed_canonical_destination_once():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Description", "Estimated Hours"])
    ws.append(["Database Design", None, None])
    ws.append(["Database Design", None, None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[
            Task(
                name="Database Design",
                kind="database_design",
                source_refs=["S0R3"],
            )
        ],
        project_management_applicable=False,
    )

    prepared, hours, technology, supporting, support_technology = prepare_workbook_scope(
        scope, source.getvalue()
    )
    assert prepared.supporting_source_refs["database_design"] == ["S0R3"]
    estimate = calculate(prepared, hours, technology, supporting, support_technology)
    lines = [line for line in estimate.lines if line.standard_key == "database_design"]
    assert len(lines) == 1
    assert lines[0].destination_ref == "S0R3"
    plan = plan_workbook_destinations(source.getvalue(), estimate)
    assert [item.source_ref for item in plan.destinations] == ["S0R3"]


def test_unrepresented_described_requirement_row_fails_before_estimation():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Description", "Estimated Hours"])
    ws.append(["Login", "Staff can authenticate", None])
    ws.append(["Password reset", "Staff can reset a forgotten password", None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[Task(name="Login", human_hours=8, source_refs=["S0R2"])],
        project_management_applicable=False,
    )

    with pytest.raises(ValueError, match="not represented in the analyzed scope.*S0R3"):
        prepare_workbook_scope(scope, source.getvalue())


def test_generic_deployment_workbook_row_generates_only_canonical_deployment_standards():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours"])
    ws.append(["Checkout", None])
    ws.append(["Deployment", None])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[Task(name="Checkout", human_hours=8, source_refs=["S0R2"])],
        project_management_applicable=False,
    )
    prepared, hours, tech, supporting, support_tech = prepare_workbook_scope(
        scope, source.getvalue()
    )
    estimate = calculate(prepared, hours, tech, supporting, support_tech)
    deployments = [
        line
        for line in estimate.lines
        if line.standard_key in {"frontend_deployment", "backend_deployment"}
    ]
    assert {line.standard_key for line in deployments} == {
        "frontend_deployment",
        "backend_deployment",
    }
    assert all(line.source_refs == ["S0R3"] for line in deployments)
    plan = plan_workbook_destinations(source.getvalue(), estimate)
    output = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, destination_plan=plan))
    ).active
    assert output["B3"].value == 18


def test_existing_row_hours_are_preserved_once_when_incremental_work_shares_destination():
    wb = Workbook()
    ws = wb.active
    ws.append(["Feature", "Estimated Hours"])
    ws.append(["Login", 8])
    source = BytesIO()
    wb.save(source)
    scope = ProjectScope(
        tasks=[
            Task(name="Login", activity_id="login", human_hours=8, source_refs=["S0R2"]),
            Task(
                name="MFA addition",
                activity_id="mfa",
                human_hours=4,
                covered_by=["login"],
                incremental=True,
                description="Add the distinct MFA challenge beyond existing login behavior.",
                source_refs=["S0R2"],
            ),
        ],
        project_management_applicable=False,
    )
    prepared, hours, technology, support, support_technology = prepare_workbook_scope(
        scope, source.getvalue()
    )
    estimate = calculate(prepared, hours, technology, support, support_technology)
    development = [line for line in estimate.lines if line.category == "development"]
    assert sum(line.final_hours for line in development) == 12
    assert sum(line.existing_hours for line in development) == 8
    plan = plan_workbook_destinations(source.getvalue(), estimate)
    output = load_workbook(
        BytesIO(fill_workbook(source.getvalue(), estimate, destination_plan=plan))
    ).active
    assert output["B2"].value == 12


def test_actual_ramsden_workbook_full_feature_rows_map_offline_without_ai():
    from pathlib import Path

    from estimation_bot.workbooks import WorkbookMappingError

    path = Path(__file__).parent / "fixtures" / "ramsden_ai.xlsx"
    source = path.read_bytes()
    wb = load_workbook(BytesIO(source), data_only=False)
    ws = wb["Feature List"]
    assert _safe_output_headers(ws, {"React", "Python, REST API"}) == {"React", "Python"}
    grouped_authentication = ProjectScope(
        tasks=[
            Task(
                name="Authentication Module",
                module="Authentication",
                source_refs=["S0R61", "S0R68", "S0R60", "S0R64", "S0R59"],
                effort_breakdown=[
                    {"activity": "Authentication workflow implementation", "hours": 12}
                ],
            )
        ],
        project_management_applicable=False,
    )
    with pytest.raises(WorkbookMappingError) as caught:
        prepare_workbook_scope(grouped_authentication, source)
    issue = caught.value.issues[0]
    assert {row["ref"] for row in issue["rows"]} == {
        "S0R59",
        "S0R61",
        "S0R64",
        "S0R68",
    }
    assert next(row for row in issue["rows"] if row["ref"] == "S0R59")["label"] == "Login"
    feature_rows = [
        row
        for row in range(1, ws.max_row + 1)
        if row > 10
        and ws.cell(row, 4).value not in (None, "", "Heading")
        and ws.cell(row, 5).value not in (None, "")
        and row < 357
    ]
    described_rows = [
        row
        for row in range(1, ws.max_row + 1)
        if row > 10
        and ws.cell(row, 3).value not in (None, "")
        and ws.cell(row, 5).value not in (None, "")
        and row not in feature_rows
        and row < 357
    ]
    tasks = [
        Task(
            name=f"{ws.cell(row, 3).value or 'Feature'}: {ws.cell(row, 4).value}",
            description=str(ws.cell(row, 5).value),
            technologies=["React"],
            human_hours=1,
            source_refs=[f"S0R{row}"],
        )
        for row in feature_rows
    ]
    tasks.extend(
        Task(
            name=str(ws.cell(row, 3).value),
            description=str(ws.cell(row, 5).value),
            technologies=["Python, REST API"],
            human_hours=1,
            source_refs=[f"S0R{row}"],
        )
        for row in described_rows
    )
    tasks.extend(
        [
            # Reproduce the live model's bad row references: row 5 is project
            # metadata (Database: PostgreSQL), while row 39 is the actual task.
            Task(
                name="Database Design",
                kind="database_design",
                source_refs=["S0R39", "S0R5"],
            ),
            Task(name="Project Setup", kind="project_setup", source_refs=["S0R41"]),
            Task(name="Deployment", kind="frontend_deployment", source_refs=["S0R359"]),
            Task(name="UI/UX Design", kind="ui_ux", source_refs=["S0R363"]),
            Task(name="Project Management", kind="project_management", source_refs=["S0R365"]),
            Task(name="Quality Assurance", kind="qa", source_refs=["S0R367"]),
        ]
    )
    scope = ProjectScope(
        project_name="Ramsden offline mapping fixture",
        tasks=tasks,
        ui_ux_applicable=True,
        project_management_applicable=True,
        technology_column_mappings=[{"technology": "Python, REST API", "column_label": "Python"}],
    )
    prepared, hours, technology, support, support_technology = prepare_workbook_scope(scope, source)
    database_task = next(task for task in prepared.tasks if task.kind == "database_design")
    assert database_task.source_refs == ["S0R39"]
    assert database_task.workbook_destination_ref == "S0R39"
    assert prepared.supporting_source_refs["database_design"] == ["S0R39"]
    assert any("metadata above the activity table" in item for item in prepared.assumptions)
    estimate = calculate(prepared, hours, technology, support, support_technology)
    database_line = next(line for line in estimate.lines if line.standard_key == "database_design")
    assert database_line.source_refs == ["S0R39"]
    assert database_line.destination_ref == "S0R39"
    technology_mappings = {
        item.technology: item.column_label for item in prepared.technology_column_mappings
    }
    plan = plan_workbook_destinations(source, estimate, technology_mappings)
    assert len(feature_rows) > 100
    assert described_rows
    assert {f"S0R{row}" for row in feature_rows}.issubset(
        {destination.source_ref for destination in plan.destinations}
    )
    assert {f"S0R{row}" for row in described_rows}.issubset(
        {destination.source_ref for destination in plan.destinations}
    )
    assert not plan.unmapped_supporting_indices
    completed = fill_workbook(
        source,
        estimate,
        technology_column_mappings=technology_mappings,
        destination_plan=plan,
    )
    result = load_workbook(BytesIO(completed), data_only=False)
    assert result.sheetnames == wb.sheetnames
    assert prepared.technology_column_mappings[0].column_label == "Python"
    assert {str(region) for region in result["Feature List"].merged_cells.ranges} == {
        str(region) for region in ws.merged_cells.ranges
    }
    total_row = next(
        row
        for row in range(1, result["Feature List"].max_row + 1)
        if str(result["Feature List"].cell(row, 3).value or "").replace(" ", "").casefold()
        == "totalhours"
    )
    assert sum(
        float(result["Feature List"].cell(total_row, column).value or 0)
        for column in (6, 7)
        if isinstance(result["Feature List"].cell(total_row, column).value, (int, float))
    ) == pytest.approx(estimate.grand_total_hours)
