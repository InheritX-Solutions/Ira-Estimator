"""The single set of company estimation standards, read from config/sheet_standards.json.

Every input format uses these values: technology roles, the supporting
activities, the Design / PM / QA percentages and the approved AI-assisted
productivity model (70% human / 30% AI-assisted). Each estimate records the
version and a fingerprint of the file.

The productivity model is applied at most once, to newly estimated
development hours, and only when AI_PRODUCTIVITY_ENABLED is set. The
estimator always asks for plain human hours, so it can never apply twice.
Supporting effort and hours a person already entered are never reduced.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from functools import lru_cache
from pathlib import Path

from .config import settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ROLES = ("mobile", "backend", "web")
ESTIMATED_KINDS = ("project_setup", "database_design", "deployment")
PERCENT_KINDS = ("design", "project_management", "qa")
SUPPORT_TITLES = {
    "project_setup": "Project setup",
    "database_design": "Database design",
    "deployment": "Deployment",
    "design": "Design",
    "project_management": "Project management",
    "qa": "Quality assurance",
}
ROLE_LABELS = {
    "mobile": "mobile app",
    "web": "web frontend / admin panel",
    "backend": "backend / API / database",
    "other": "other technology",
    "single": "all development (single hours column)",
}


class StandardsError(RuntimeError):
    """The standards file is missing or invalid; no estimate can be made."""


def resolve_path(path: str) -> Path:
    candidate = Path(path)
    if candidate.is_absolute() or candidate.exists():
        return candidate
    return PROJECT_ROOT / candidate


def _percent(value: object, name: str, *, upper: float = 100) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StandardsError(f"Standards value '{name}' must be a number.")
    if not math.isfinite(value) or not 0 <= value <= upper:
        raise StandardsError(f"Standards value '{name}' must be between 0 and {upper:g}.")
    return float(value)


def _validate(data: dict) -> dict:
    if not str(data.get("version", "")).strip():
        raise StandardsError("Standards file needs a 'version'.")
    keywords = data.get("column_role_keywords")
    if not isinstance(keywords, dict) or not all(
        isinstance(keywords.get(role), list) for role in ROLES
    ):
        raise StandardsError("Standards file needs column_role_keywords for mobile, backend, web.")
    supporting = data.get("supporting")
    if not isinstance(supporting, dict):
        raise StandardsError("Standards file needs a 'supporting' section.")
    if set(supporting.get("estimated", {})) != set(ESTIMATED_KINDS):
        raise StandardsError(f"supporting.estimated must describe {', '.join(ESTIMATED_KINDS)}.")
    percentages = supporting.get("percentages", {})
    if set(percentages) != set(PERCENT_KINDS):
        raise StandardsError(f"supporting.percentages must set {', '.join(PERCENT_KINDS)}.")
    for kind, value in percentages.items():
        _percent(value, f"supporting.percentages.{kind}")
    base = supporting.get("percentage_base")
    if not isinstance(base, list) or not set(base) <= {"development", *ESTIMATED_KINDS}:
        raise StandardsError("supporting.percentage_base lists development and/or estimated kinds.")
    model = data.get("ai_productivity")
    if not isinstance(model, dict):
        raise StandardsError("Standards file needs an 'ai_productivity' section.")
    human = _percent(model.get("human_share_pct"), "ai_productivity.human_share_pct")
    assisted = _percent(model.get("ai_assist_share_pct"), "ai_productivity.ai_assist_share_pct")
    if abs(human + assisted - 100) > 1e-9:
        raise StandardsError("AI productivity human and AI-assisted shares must sum to 100.")
    for key in ("verification_overhead_pct", "min_effort_floor_pct", "default_task_gain_pct"):
        _percent(model.get(key), f"ai_productivity.{key}")
    for kind, value in model.get("task_type_gain_pct", {}).items():
        _percent(value, f"ai_productivity.task_type_gain_pct.{kind}")
    for name, value in model.get("technology_multipliers", {}).items():
        if not name.startswith("_"):
            _percent(value, f"ai_productivity.technology_multipliers.{name}", upper=3)
    return data


@lru_cache(maxsize=4)
def _load(path: str) -> tuple[dict, str]:
    try:
        raw = resolve_path(path).read_bytes()
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise StandardsError(f"Estimation standards file could not be read: {path}") from exc
    if not isinstance(data, dict):
        raise StandardsError("Estimation standards file must contain a JSON object.")
    return _validate(data), hashlib.sha256(raw).hexdigest()[:16]


def standards() -> dict:
    return _load(settings.sheet_standards_path)[0]


def standards_identity() -> str:
    """Version and content fingerprint, recorded on every estimate."""
    data, fingerprint = _load(settings.sheet_standards_path)
    return f"{data['version']}+{fingerprint}"


def key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def column_role(label: str) -> str:
    """Classify a technology name as mobile, backend, web, or other."""
    lowered = label.casefold()
    keywords = standards()["column_role_keywords"]
    for role in ROLES:
        for keyword in keywords.get(role, []):
            pattern = r"(?<![a-z0-9])" + re.escape(keyword.casefold()) + r"(?![a-z0-9])"
            if re.search(pattern, lowered):
                return role
    return "other"


def percentages() -> dict[str, float]:
    return {kind: float(value) for kind, value in standards()["supporting"]["percentages"].items()}


def percentage_base(development: float, supporting: dict[str, float]) -> float:
    included = standards()["supporting"]["percentage_base"]
    total = development if "development" in included else 0.0
    return total + sum(supporting.get(kind, 0.0) for kind in included if kind != "development")


def percentage_hours(kind: str, base: float) -> float:
    """Design / PM / QA hours, rounded down like the standard template."""
    return float(math.floor(base * percentages()[kind] / 100 + 1e-9))


WORK_TYPES = (
    "boilerplate_crud",
    "ui_component",
    "api_endpoint",
    "integration",
    "security_auth",
    "architecture_db",
    "other",
)


def enabled() -> bool:
    return settings.ai_productivity_enabled


def rule_version() -> str:
    return str(standards()["ai_productivity"]["rule_version"])


def _multiplier(technology: str, role: str) -> float:
    table = {
        key(name): float(value)
        for name, value in standards()["ai_productivity"]["technology_multipliers"].items()
        if not name.startswith("_")
    }
    return table.get(key(technology), table.get(role, 1.0))


def adjusted_hours(hours: float, work_type: str, technology: str, role: str) -> float:
    """Whole hours after the AI-assisted reduction, never below the effort floor."""
    if hours <= 0:
        return hours
    model = standards()["ai_productivity"]
    gain_pct = model["task_type_gain_pct"].get(work_type, model["default_task_gain_pct"])
    gain = min(0.8, gain_pct / 100 * _multiplier(technology, role))
    gross_saving = hours * model["ai_assist_share_pct"] / 100 * gain
    review = gross_saving * model["verification_overhead_pct"] / 100
    floor = hours * model["min_effort_floor_pct"] / 100
    adjusted = max(floor, hours - gross_saving + review)
    return float(max(1, math.floor(adjusted + 0.5)))


def apply(
    hours: dict[str, dict[str, float]],
    work_types: dict[str, str],
    roles: dict[str, str],
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """Return (hours to use, human baseline). The baseline is empty when the model is off."""
    if not enabled():
        return hours, {}
    adjusted = {
        module_id: {
            label: adjusted_hours(value, work_types.get(module_id, "other"), label, roles[label])
            for label, value in values.items()
        }
        for module_id, values in hours.items()
    }
    return adjusted, hours
