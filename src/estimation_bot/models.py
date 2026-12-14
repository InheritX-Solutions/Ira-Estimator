import re
from math import isclose

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .standards import ActivityKind


def _technology_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


class TechnologyAllocation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    technology: str
    share: float = Field(gt=0, le=1)


class TechnologyColumnMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    column_label: str
    technology: str


class EffortComponent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    activity: str = Field(min_length=2, max_length=160)
    hours: float = Field(gt=0, le=2000)


class Task(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    description: str = ""
    module: str = "General"
    technologies: list[str] = Field(default_factory=list)
    technology_allocations: list[TechnologyAllocation] = Field(default_factory=list)
    kind: ActivityKind = ActivityKind.CUSTOM
    complexity: str = "normal"
    human_hours: float | None = Field(default=None, ge=0, le=2000)
    effort_breakdown: list[EffortComponent] = Field(default_factory=list)
    ai_eligible: bool = False
    ai_productivity_rationale: str = ""
    shared_key: str | None = None
    activity_id: str = ""
    covered_by: list[str] = Field(default_factory=list)
    incremental: bool = False
    source_refs: list[str] = Field(default_factory=list)
    workbook_destination_ref: str = ""

    @model_validator(mode="after")
    def validate_technology_allocations(self):
        if self.ai_eligible and not self.ai_productivity_rationale.strip():
            raise ValueError("AI-eligible effort requires a task-specific productivity rationale")
        if self.kind == "custom" and self.human_hours is not None and self.effort_breakdown:
            total = sum(item.hours for item in self.effort_breakdown)
            if abs(total - self.human_hours) > 0.000001:
                raise ValueError("Effort breakdown must sum to the proposed human baseline")
        if self.human_hours is not None and self.human_hours < 0:
            raise ValueError("Human baseline cannot be negative")
        if self.technology_allocations:
            total = sum(item.share for item in self.technology_allocations)
            if not isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-6):
                raise ValueError("Technology allocation shares must sum to 1.0")
            names = [item.technology.casefold() for item in self.technology_allocations]
            if len(names) != len(set(names)):
                raise ValueError("Technology allocations must not repeat a technology")
            assigned = {item.technology.casefold() for item in self.technology_allocations}
            declared = {technology.casefold() for technology in self.technologies}
            if not assigned.issubset(declared):
                raise ValueError(
                    "Technology allocations must use technologies declared on the task"
                )
        return self


class ProjectScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_name: str = "Project estimation"
    overview: str = ""
    tasks: list[Task] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    exclusions: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    complex_project: bool = False
    database_complex: bool = False
    ui_ux_applicable: bool = False
    project_management_applicable: bool = True
    technology_column_mappings: list[TechnologyColumnMapping] = Field(default_factory=list)
    supporting_source_refs: dict[str, list[str]] = Field(default_factory=dict)
    supporting_hours_by_technology: bool = False

    @model_validator(mode="after")
    def validate_technology_column_mappings(self):
        identities: set[str] = set()
        for task in self.tasks:
            if not task.activity_id:
                normalized = re.sub(
                    r"[^a-z0-9]+", "_", f"{task.module}_{task.name}".casefold()
                ).strip("_")
                base = normalized[:120] or "activity"
                candidate = base
                suffix = 2
                while candidate in identities:
                    candidate = f"{base[:110]}_{suffix}"
                    suffix += 1
                task.activity_id = candidate
            if task.activity_id in identities:
                raise ValueError(f"Task activity_id must be unique: {task.activity_id}")
            identities.add(task.activity_id)
            if task.shared_key is not None and not task.shared_key.strip():
                raise ValueError("shared_key cannot be empty")
            if (
                task.workbook_destination_ref
                and task.workbook_destination_ref not in task.source_refs
            ):
                raise ValueError("workbook destination must be one of the task's source references")
        unknown_coverage = {
            covered
            for task in self.tasks
            for covered in task.covered_by
            if covered not in identities
        }
        if unknown_coverage:
            raise ValueError(
                f"covered_by references unknown activity ids: {sorted(unknown_coverage)}"
            )
        for task in self.tasks:
            if task.covered_by and task.activity_id in task.covered_by:
                raise ValueError("An activity cannot cover itself")
            if task.incremental and not task.covered_by:
                raise ValueError("Incremental work must reference the activity it extends")
            if task.covered_by and task.incremental and not task.description.strip():
                raise ValueError(
                    "Incremental work covered by another activity requires a description"
                )
        coverage_graph = {task.activity_id: task.covered_by for task in self.tasks}
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(activity_id: str) -> None:
            if activity_id in visiting:
                raise ValueError("Activity coverage relationships cannot contain cycles")
            if activity_id in visited:
                return
            visiting.add(activity_id)
            for parent_id in coverage_graph[activity_id]:
                visit(parent_id)
            visiting.remove(activity_id)
            visited.add(activity_id)

        for activity_id in coverage_graph:
            visit(activity_id)
        declared = {
            _technology_key(technology) for task in self.tasks for technology in task.technologies
        }
        technologies = [
            _technology_key(item.technology) for item in self.technology_column_mappings
        ]
        if len(technologies) != len(set(technologies)):
            raise ValueError("Technology column mappings must not repeat a task technology")
        if any(technology not in declared for technology in technologies):
            raise ValueError("Technology column mappings must use technologies declared on tasks")
        return self


class LedgerLine(BaseModel):
    activity_id: str = ""
    destination_ref: str = ""
    name: str
    module: str
    technology: str
    technology_hours: dict[str, int | float] = Field(default_factory=dict)
    category: str
    baseline_hours: float
    adjustment_hours: float = 0
    final_hours: int | float
    existing_hours: int | float = 0
    ai_assisted_hours: float = 0
    incremental: bool = False
    covered_by: list[str] = Field(default_factory=list)
    shared_key: str | None = None
    standard_key: str | None = None
    activity_aliases: list[str] = Field(default_factory=list)
    responsible_technologies: list[str] = Field(default_factory=list)
    rationale: str
    source_refs: list[str] = Field(default_factory=list)


class Estimate(BaseModel):
    project_name: str
    overview: str
    lines: list[LedgerLine]
    development_hours: int | float
    supporting: dict[str, int | float]
    grand_total_hours: int | float
    assumptions: list[str]
    exclusions: list[str]
    questions: list[str]


class WorkbookDestination(BaseModel):
    source_ref: str
    worksheet: str
    row: int
    line_indices: list[int]


class WorkbookDestinationPlan(BaseModel):
    workbook_sha256: str
    estimate_sha256: str
    destinations: list[WorkbookDestination]
    unmapped_supporting_indices: list[int] = Field(default_factory=list)
