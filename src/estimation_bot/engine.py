from collections import defaultdict
from decimal import Decimal
from math import ceil, floor

from .config import settings
from .models import Estimate, LedgerLine, ProjectScope, Task
from .standards import STANDARDS, SUPPORTING_ACTIVITY_KINDS


def _range(value: float | list[int | float], complex_project: bool = False) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    return float(value[-1] if complex_project else sum(value) / len(value))


def _task_baseline(task: Task, scope: ProjectScope) -> tuple[float, str]:
    kind = task.kind.lower().replace("-", "_")
    c = scope.complex_project
    if kind in {"crud_list", "crud_create", "crud_update", "crud_delete"}:
        return float(STANDARDS[kind]), "Approved CRUD API standard"
    if kind == "crud_frontend":
        return _range(STANDARDS["crud_frontend"], c) + (
            STANDARDS["crud_frontend_advanced_increment"] if task.complexity == "advanced" else 0
        ), "Approved CRUD frontend standard"
    if kind == "email_password_auth":
        return _range(STANDARDS["auth_email_password"], c), "Approved authentication standard"
    if kind == "google_login":
        return float(STANDARDS["auth_google"]), "Approved authentication standard"
    if kind == "apple_login":
        return _range(STANDARDS["auth_apple"], c), "Approved authentication standard"
    if kind == "external_login":
        return _range(
            STANDARDS["auth_external_provider"], c
        ), "Approved per-provider authentication standard"
    if kind == "payment":
        return (
            max(
                STANDARDS["payment_complex_min"],
                task.human_hours or STANDARDS["payment_complex_min"],
            )
            if c
            else _range(STANDARDS["payment_normal"])
        ), "Approved payment standard; complexity must be justified"
    if kind == "email_setup":
        return float(STANDARDS["email_initial"]), "Approved initial email setup standard"
    if kind == "email_event":
        return float(STANDARDS["email_event"]), "Approved per-event email standard"
    if kind == "push_notifications":
        return _range(STANDARDS["push_notifications"], c), "Approved push notification standard"
    if kind == "browser_notifications":
        return max(
            STANDARDS["browser_notifications_min"],
            task.human_hours or STANDARDS["browser_notifications_min"],
        ), "Approved browser notification minimum"
    if task.human_hours is not None:
        if task.kind == "custom" and task.effort_breakdown:
            parts = ", ".join(f"{item.activity}: {item.hours}h" for item in task.effort_breakdown)
            return task.human_hours, f"Validated decomposed human baseline ({parts})"
        return task.human_hours, "Human baseline supplied by validated scope analysis"
    # Unknown work uses explicit, explainable task sizing; AI never supplies discounted final hours.
    units = STANDARDS["custom_complexity_hours"]
    size = units.get(task.complexity.lower(), STANDARDS["custom_default_hours"])
    return float(
        size
    ), f"Unstandardized work: {task.complexity} task baseline ({size}h), subject to review"


def _technology_hours(task: Task, final_hours: float) -> dict[str, float]:
    if not task.technologies:
        return {"Unspecified": final_hours}
    if not task.technology_allocations:
        if len(task.technologies) == 1:
            return {task.technologies[0]: final_hours}
        return {"Cross-functional": final_hours}
    total = Decimal(str(final_hours))
    weights = [(item.technology, Decimal(str(item.share))) for item in task.technology_allocations]
    weight_total = sum((weight for _, weight in weights), Decimal(0))
    allocations: dict[str, Decimal] = {}
    for technology, weight in weights[:-1]:
        allocations[technology] = total * weight / weight_total
    if weights:
        last_technology = weights[-1][0]
        allocations[last_technology] = total - sum(allocations.values(), Decimal(0))
    return {technology: float(hours) for technology, hours in allocations.items()}


def _activity_identity(task: Task) -> str:
    return " ".join(task.name.casefold().split())


def _allocate_supporting_hours(
    total: float, technology_totals: dict[str, float]
) -> dict[str, float]:
    """Allocate shared effort by each technology's share of development effort."""
    denominator = sum(technology_totals.values())
    if denominator <= 0:
        return {"Cross-functional": total}
    scale = 1000
    total_units = round(total * scale)
    exact_units = {
        technology: total_units * hours / denominator
        for technology, hours in technology_totals.items()
    }
    allocated = {technology: floor(units) for technology, units in exact_units.items()}
    remaining = total_units - sum(allocated.values())
    order = sorted(
        exact_units,
        key=lambda technology: (
            exact_units[technology] - allocated[technology],
            technology.casefold(),
        ),
        reverse=True,
    )
    for technology in order[:remaining]:
        allocated[technology] += 1
    return {technology: units / scale for technology, units in allocated.items()}


def calculate(
    scope: ProjectScope,
    preserved_hours: dict[str, float] | None = None,
    preserved_technology_hours: dict[str, dict[str, float]] | None = None,
    preserved_supporting: dict[str, float] | None = None,
    preserved_supporting_technology_hours: dict[str, dict[str, float]] | None = None,
) -> Estimate:
    if not scope.tasks:
        raise ValueError(
            "No implementation activities were validated; refusing to generate an estimate."
        )
    productivity_enabled = settings.ai_productivity_enabled
    productivity_reduction = settings.ai_productivity_reduction_pct / 100
    lines: list[LedgerLine] = []
    preserved_hours = preserved_hours or {}
    preserved_technology_hours = preserved_technology_hours or {}
    preserved_supporting = dict(preserved_supporting or {})
    preserved_supporting_technology_hours = dict(preserved_supporting_technology_hours or {})
    by_activity = {task.activity_id: task for task in scope.tasks}
    for task in scope.tasks:
        if not task.covered_by or task.incremental:
            continue
        covering = [by_activity[key] for key in task.covered_by if key in by_activity]
        for ref in task.source_refs:
            existing = preserved_hours.get(ref, 0.0)
            if existing > 0 and not any(ref in parent.source_refs for parent in covering):
                raise ValueError(
                    f"Existing {existing:g}h on covered activity '{task.name}' ({ref}) cannot be reconciled safely: "
                    "the estimate is omitted as covered, but its row is separate from the covering activity."
                )
    # Collect a shared foundation once, while retaining all technology and workbook references.
    grouped: dict[str, list[Task]] = {}
    ungrouped: list[Task] = []
    for task in scope.tasks:
        if task.covered_by and not task.incremental:
            continue
        if task.shared_key:
            grouped.setdefault(task.shared_key, []).append(task)
        else:
            ungrouped.append(task)
    tasks = list(ungrouped)
    for shared_key, members in grouped.items():
        first = members[0]
        baselines = {_task_baseline(member, scope)[0] for member in members}
        kinds = {member.kind for member in members}
        eligibility = {member.ai_eligible for member in members}
        identities = {_activity_identity(member) for member in members}
        incremental = {member.incremental for member in members}
        complexities = {member.complexity.casefold() for member in members}
        allocation_signatures = {
            tuple(
                (item.technology.casefold(), item.share) for item in member.technology_allocations
            )
            for member in members
        }
        effort_signatures = {
            tuple((item.activity.casefold(), item.hours) for item in member.effort_breakdown)
            for member in members
        }
        if (
            len(baselines) > 1
            or len(kinds) > 1
            or len(eligibility) > 1
            or len(identities) > 1
            or len(incremental) > 1
            or len(complexities) > 1
            or len(allocation_signatures) > 1
            or len(effort_signatures) > 1
        ):
            raise ValueError(
                f"Shared activity key '{shared_key}' combines incompatible activity identities, "
                "task types, baselines, technology responsibilities, or incremental status. "
                "Use distinct keys for distinct or incremental activities."
            )
        technologies = list(dict.fromkeys(t for member in members for t in member.technologies))
        modules = list(dict.fromkeys(member.module for member in members if member.module))
        descriptions = list(
            dict.fromkeys(
                member.description.strip() for member in members if member.description.strip()
            )
        )
        productivity_rationales = list(
            dict.fromkeys(
                member.ai_productivity_rationale.strip()
                for member in members
                if member.ai_productivity_rationale.strip()
            )
        )
        refs = list(dict.fromkeys(ref for member in members for ref in member.source_refs))
        saved_refs = [ref for ref in refs if ref in preserved_hours]
        saved_values = [preserved_hours[ref] for ref in saved_refs]
        if saved_values and any(
            abs(value - saved_values[0]) > 0.000001 for value in saved_values[1:]
        ):
            raise ValueError(f"Conflicting existing hours map to shared activity '{first.name}'.")
        if len(saved_refs) > 1:
            raise ValueError(
                f"Existing estimates appear on multiple rows for shared activity '{first.name}' "
                f"({', '.join(saved_refs[:5])}); these cannot be safely counted once and preserved as separate row values."
            )
        refs = saved_refs + [ref for ref in refs if ref not in saved_refs]
        destination_ref = (
            saved_refs[0]
            if saved_refs
            else next(
                (
                    member.workbook_destination_ref
                    for member in members
                    if member.workbook_destination_ref
                ),
                refs[0] if refs else "",
            )
        )
        # Shared work across technologies must have an explicit allocation; otherwise keep
        # its ledger allocation cross-functional instead of inventing a split.
        allocations = first.technology_allocations
        if len(members) > 1 and len(technologies) > 1:
            allocation_signatures = [
                tuple((item.technology, item.share) for item in member.technology_allocations)
                for member in members
            ]
            if (
                allocation_signatures
                and all(
                    signature == allocation_signatures[0] for signature in allocation_signatures
                )
                and allocation_signatures[0]
            ):
                allocations = first.technology_allocations
            elif scope.technology_column_mappings:
                raise ValueError(
                    f"Shared activity '{first.name}' spans workbook technologies without one validated responsibility split."
                )
        tasks.append(
            first.model_copy(
                update={
                    "technologies": technologies,
                    "module": " / ".join(modules) or first.module,
                    "description": "\n".join(descriptions),
                    "ai_productivity_rationale": "; ".join(productivity_rationales),
                    "technology_allocations": allocations,
                    "source_refs": refs,
                    "workbook_destination_ref": destination_ref,
                    "shared_key": shared_key,
                }
            )
        )
    preserved_owner_by_ref: dict[str, str] = {}
    row_tasks: dict[str, list[Task]] = defaultdict(list)
    for task in tasks:
        if task.kind in SUPPORTING_ACTIVITY_KINDS:
            continue
        ref = task.workbook_destination_ref or (task.source_refs[0] if task.source_refs else "")
        if ref:
            row_tasks[ref].append(task)
    for ref in preserved_hours:
        candidates = row_tasks.get(ref, [])
        if not candidates:
            continue
        canonical = [task for task in candidates if not task.incremental]
        if len(canonical) == 1:
            preserved_owner_by_ref[ref] = canonical[0].activity_id
        elif not canonical and len(candidates) == 1:
            preserved_owner_by_ref[ref] = candidates[0].activity_id
        else:
            raise ValueError(
                f"Existing workbook hours at {ref} cannot be assigned to one canonical activity safely."
            )
    for task in tasks:
        # These are ledgered once as supporting project work below, not also as development.
        if task.kind in SUPPORTING_ACTIVITY_KINDS:
            continue
        baseline, rationale = _task_baseline(task, scope)
        # Optional AI-assisted productivity reduction (AI_PRODUCTIVITY_ENABLED).
        # When enabled, eligible work keeps (100 - pct)% of its human baseline;
        # the reduction is applied once. Disabled means plain human effort.
        apply_reduction = task.ai_eligible and productivity_enabled
        factor = productivity_reduction if apply_reduction else 0.0
        human_share = 1.0 - factor
        calculated = min(baseline, ceil(baseline * human_share * 4) / 4)
        ref = task.workbook_destination_ref or (task.source_refs[0] if task.source_refs else "")
        owns_preserved_hours = preserved_owner_by_ref.get(ref) == task.activity_id
        saved_hours = preserved_hours.get(ref) if owns_preserved_hours else None
        saved_technology = preserved_technology_hours.get(ref, {}) if owns_preserved_hours else {}
        if (
            saved_technology
            and saved_hours is not None
            and abs(sum(saved_technology.values()) - saved_hours) > 0.000001
        ):
            raise ValueError(f"Preserved technology hours do not reconcile for workbook row {ref}.")
        final = saved_hours if saved_hours is not None else calculated
        existing = saved_hours if saved_hours is not None else 0.0
        ai_assisted_hours = (
            max(0.0, baseline - calculated) if apply_reduction and saved_hours is None else 0.0
        )
        technology_hours = (
            dict(saved_technology) if saved_technology else _technology_hours(task, final)
        )
        explanation = (
            "Existing workbook estimate preserved"
            if saved_hours is not None
            else f"AI-assisted productivity reduction {factor:.0%} applied once; human share {human_share:.0%}"
            if apply_reduction
            else "No AI-assisted productivity reduction applied"
        )
        if apply_reduction:
            explanation += f"; basis: {task.ai_productivity_rationale}"
        lines.append(
            LedgerLine(
                activity_id=f"shared:{task.shared_key}" if task.shared_key else task.activity_id,
                destination_ref=ref,
                name=task.name,
                module=task.module,
                technology=", ".join(task.technologies) or "Unspecified",
                technology_hours=technology_hours,
                category="development",
                baseline_hours=baseline,
                adjustment_hours=round(final - baseline, 2),
                final_hours=final,
                existing_hours=existing,
                ai_assisted_hours=ai_assisted_hours,
                incremental=task.incremental,
                covered_by=task.covered_by,
                shared_key=task.shared_key,
                responsible_technologies=task.technologies,
                rationale=f"{rationale}; {explanation}",
                source_refs=task.source_refs,
            )
        )
    development = sum(line.final_hours for line in lines)
    development_technologies: dict[str, float] = defaultdict(float)
    for line in lines:
        for technology, hours in line.technology_hours.items():
            if technology not in {"Unspecified", "Cross-functional"}:
                development_technologies[technology] += hours
    supporting: dict[str, float] = {}
    supporting["project_setup"] = _range(
        STANDARDS["setup_complex" if scope.complex_project else "setup_normal"],
        scope.complex_project,
    )
    if scope.database_complex or any(t.kind == "database_design" for t in scope.tasks):
        supporting["database_design"] = _range(
            STANDARDS["database_complex" if scope.database_complex else "database_normal"],
            scope.database_complex,
        )
    for task in scope.tasks:
        k = task.kind
        if k in {"frontend_deployment", "backend_deployment"}:
            key = f"{k}_{'complex' if scope.complex_project else 'normal'}"
            supporting[k] = _range(STANDARDS[key], scope.complex_project)
    if scope.ui_ux_applicable or any(task.kind == "ui_ux" for task in scope.tasks):
        supporting["ui_ux"] = ceil(development * (STANDARDS["ui_ux_pct"] / 100) * 4) / 4
    if scope.project_management_applicable or any(
        task.kind == "project_management" for task in scope.tasks
    ):
        supporting["project_management"] = (
            ceil(development * (STANDARDS["project_management_pct"] / 100) * 4) / 4
        )
    supporting["qa"] = (
        ceil(
            development
            * (
                _range(
                    STANDARDS["qa_complex_pct" if scope.complex_project else "qa_normal_pct"],
                    scope.complex_project,
                )
                / 100
            )
            * 4
        )
        / 4
    )
    standard_supporting = dict(supporting)
    if "deployment" in preserved_supporting:
        deployment_keys = [
            key for key in ("frontend_deployment", "backend_deployment") if key in supporting
        ]
        if not deployment_keys:
            raise ValueError(
                "A workbook deployment total cannot be applied because deployment is out of scope."
            )
        combined = preserved_supporting.pop("deployment")
        standard_deployment = {key: standard_supporting[key] for key in deployment_keys}
        supporting.update(_allocate_supporting_hours(combined, standard_deployment))
        saved_technology = preserved_supporting_technology_hours.pop("deployment", {})
        for technology, hours in saved_technology.items():
            split = _allocate_supporting_hours(hours, standard_deployment)
            for key, value in split.items():
                preserved_supporting_technology_hours.setdefault(key, {})[technology] = value
    unknown_preserved = set(preserved_supporting) - set(supporting)
    if unknown_preserved:
        raise ValueError(
            f"Cannot apply workbook estimates for unsupported effort categories: {sorted(unknown_preserved)}"
        )
    supporting.update(preserved_supporting)
    for key, value in supporting.items():
        baseline_value = standard_supporting[key]
        rationale = (
            "Existing workbook estimate preserved"
            if key in preserved_supporting
            else "Applicable approved supporting effort standard"
        )
        rationale += "; retained as supporting effort, separate from development"
        related_tasks = [task for task in scope.tasks if task.kind == key]
        support_technology_hours = preserved_supporting_technology_hours.get(key)
        if support_technology_hours is None:
            if scope.supporting_hours_by_technology and development_technologies:
                support_technology_hours = _allocate_supporting_hours(
                    value, development_technologies
                )
            else:
                support_technology_hours = None
        if support_technology_hours is None:
            explicit_allocations = [task for task in related_tasks if task.technology_allocations]
            signatures = {
                tuple(
                    (item.technology.casefold(), item.share) for item in task.technology_allocations
                )
                for task in explicit_allocations
            }
            if len(signatures) > 1 or (
                explicit_allocations and len(explicit_allocations) != len(related_tasks)
            ):
                raise ValueError(
                    f"Supporting activity '{key}' has inconsistent explicit technology responsibilities."
                )
            if explicit_allocations:
                support_technology_hours = _technology_hours(explicit_allocations[0], value)
            else:
                technologies = list(
                    dict.fromkeys(
                        technology for task in related_tasks for technology in task.technologies
                    )
                )
                support_technology_hours = (
                    {technologies[0]: value}
                    if len(technologies) == 1 and scope.supporting_hours_by_technology
                    else {"Cross-functional": value}
                )
        if abs(sum(support_technology_hours.values()) - value) > 0.000001:
            raise ValueError(
                f"Preserved technology hours do not reconcile for supporting effort '{key}'."
            )
        source_refs = list(scope.supporting_source_refs.get(key, []))
        if key == "database_design" or key in {"frontend_deployment", "backend_deployment"}:
            source_refs = list(
                dict.fromkeys(
                    source_refs
                    + [ref for task in scope.tasks if task.kind == key for ref in task.source_refs]
                )
            )
        if key in {"frontend_deployment", "backend_deployment"}:
            source_refs = list(
                dict.fromkeys(source_refs + scope.supporting_source_refs.get("deployment", []))
            )
        activity_aliases = [task.activity_id for task in scope.tasks if task.kind == key]
        lines.append(
            LedgerLine(
                activity_id=f"standard:{key}",
                destination_ref=source_refs[0] if source_refs else "",
                name=key.replace("_", " ").title(),
                module="Shared",
                technology=", ".join(support_technology_hours),
                technology_hours=support_technology_hours,
                category="supporting",
                baseline_hours=baseline_value,
                adjustment_hours=round(value - baseline_value, 2),
                final_hours=value,
                existing_hours=value if key in preserved_supporting else 0.0,
                standard_key=key,
                activity_aliases=activity_aliases,
                responsible_technologies=list(
                    dict.fromkeys(
                        technology
                        for technology in support_technology_hours
                        if technology not in {"Cross-functional", "Unspecified"}
                    )
                ),
                rationale=rationale,
                source_refs=source_refs,
            )
        )
    total = development + sum(supporting.values())
    assumptions = list(scope.assumptions)
    if scope.supporting_hours_by_technology and development_technologies:
        assumptions.append(
            "Shared supporting hours are allocated across technology columns in proportion to development effort; supporting totals are unchanged."
        )
    return Estimate(
        project_name=scope.project_name,
        overview=scope.overview,
        lines=lines,
        development_hours=development,
        supporting=supporting,
        grand_total_hours=total,
        assumptions=assumptions,
        exclusions=scope.exclusions,
        questions=scope.questions,
    )


def render(estimate: Estimate) -> str:
    modules: dict[str, float] = defaultdict(float)
    technologies: dict[str, float] = defaultdict(float)
    for line in estimate.lines:
        if line.category == "development":
            modules[line.module] += line.final_hours
            for technology, hours in line.technology_hours.items():
                technologies[technology] += hours
    rows = [f"*{estimate.project_name}*", estimate.overview, "", "*Module-wise development*"]
    rows += [f"• {k}: {format_hours(v)}" for k, v in sorted(modules.items())]
    rows += ["", "*Technology-wise development*"]
    rows += [f"• {k}: {format_hours(v)}" for k, v in sorted(technologies.items())]
    rows += ["", f"Development: *{format_hours(estimate.development_hours)}*", "Supporting effort:"]
    rows += [
        f"• {k.replace('_', ' ').title()}: {format_hours(v)}"
        for k, v in estimate.supporting.items()
    ]
    rows += [f"Grand total: *{format_hours(estimate.grand_total_hours)}*"]
    for label, values in (
        ("Assumptions", estimate.assumptions),
        ("Exclusions", estimate.exclusions),
        ("Clarifications", estimate.questions),
    ):
        if values:
            rows += ["", f"*{label}*"] + [f"• {item}" for item in values]
    return "\n".join(rows)


def format_hours(value: float) -> str:
    """Format reconciled hour values without showing insignificant decimals."""
    if float(value).is_integer():
        return f"{int(value)} hrs"
    return f"{value:g} hrs"


def round_estimate_hours(estimate: Estimate) -> Estimate:
    """Round newly calculated effort to whole hours and reconcile all totals.

    Existing workbook effort remains untouched. Largest-remainder allocation
    keeps new activity and technology splits additive rather than independently
    rounding each displayed number.
    """

    lines = [line.model_copy(deep=True) for line in estimate.lines]

    def allocate(values: list[tuple[str, float]], target: int) -> dict[str, int]:
        rounded = {key: floor(value) for key, value in values}
        remaining = target - sum(rounded.values())
        ordered = sorted(
            values,
            key=lambda item: (-(item[1] - floor(item[1])), item[0].casefold()),
        )
        for key, _ in ordered[:remaining]:
            rounded[key] += 1
        return rounded

    candidates = [
        (index, line)
        for index, line in enumerate(lines)
        if line.existing_hours == 0 and line.final_hours > 0
    ]
    if candidates:
        target = floor(sum(line.final_hours for _, line in candidates) + 0.5)
        keys = {index: f"{index}:{line.activity_id}" for index, line in candidates}
        rounded = allocate([(keys[index], line.final_hours) for index, line in candidates], target)
        for index, line in candidates:
            value = rounded[keys[index]]
            if line.technology_hours:
                line.technology_hours = allocate(list(line.technology_hours.items()), value)
            line.final_hours = value
            line.adjustment_hours = round(value - line.baseline_hours, 2)

    def whole_or_exact(value: float) -> int | float:
        return int(value) if float(value).is_integer() else value

    development = whole_or_exact(
        sum(line.final_hours for line in lines if line.category == "development")
    )
    supporting: dict[str, float] = {}
    for key, old_value in estimate.supporting.items():
        matching = [
            line for line in lines if line.category == "supporting" and line.standard_key == key
        ]
        value = sum(line.final_hours for line in matching) if matching else old_value
        supporting[key] = whole_or_exact(value)
    grand_total = whole_or_exact(sum(line.final_hours for line in lines))
    return estimate.model_copy(
        update={
            "lines": lines,
            "development_hours": development,
            "supporting": supporting,
            "grand_total_hours": grand_total,
        }
    )
