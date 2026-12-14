"""Versioned, authoritative business estimation standards. Do not alter silently."""

from enum import StrEnum


class ActivityKind(StrEnum):
    PROJECT_SETUP = "project_setup"
    CRUD_LIST = "crud_list"
    CRUD_CREATE = "crud_create"
    CRUD_UPDATE = "crud_update"
    CRUD_DELETE = "crud_delete"
    CRUD_FRONTEND = "crud_frontend"
    EMAIL_PASSWORD_AUTH = "email_password_auth"
    GOOGLE_LOGIN = "google_login"
    APPLE_LOGIN = "apple_login"
    EXTERNAL_LOGIN = "external_login"
    PAYMENT = "payment"
    EMAIL_SETUP = "email_setup"
    EMAIL_EVENT = "email_event"
    PUSH_NOTIFICATIONS = "push_notifications"
    BROWSER_NOTIFICATIONS = "browser_notifications"
    DATABASE_DESIGN = "database_design"
    FRONTEND_DEPLOYMENT = "frontend_deployment"
    BACKEND_DEPLOYMENT = "backend_deployment"
    UI_UX = "ui_ux"
    PROJECT_MANAGEMENT = "project_management"
    QA = "qa"
    CUSTOM = "custom"


TASK_KIND_CHOICES = tuple(kind.value for kind in ActivityKind)

# 1.1.0: the AI-assisted productivity share moved to configuration
# (AI_PRODUCTIVITY_ENABLED / AI_PRODUCTIVITY_REDUCTION_PCT).
STANDARDS_VERSION = "1.1.0"
STANDARDS = {
    "qa_normal_pct": 30,
    "qa_complex_pct": 37.5,
    "setup_normal": 8,
    "setup_complex": [12, 16],
    "database_normal": 8,
    "database_complex": 16,
    "auth_email_password": [10, 12],
    "auth_google": 6,
    "auth_apple": [8, 10],
    "auth_external_provider": [8, 10],
    "frontend_deployment_normal": 8,
    "frontend_deployment_complex": [16, 24],
    "backend_deployment_normal": [8, 12],
    "backend_deployment_complex": [16, 24],
    "payment_normal": [12, 20],
    "payment_complex_min": 40,
    "email_initial": 6,
    "email_event": 1,
    "push_notifications": [24, 30],
    "browser_notifications_min": 33,
    "crud_list": 4,
    "crud_create": 2,
    "crud_update": 2,
    "crud_delete": 2,
    "crud_advanced_increment": 2,
    "crud_frontend": [8, 10],
    "crud_frontend_advanced_increment": 2,
    "ui_ux_pct": 10,
    "project_management_pct": 10,
    "custom_complexity_hours": {
        "small": 4,
        "normal": 8,
        "medium": 8,
        "large": 16,
        "advanced": 16,
        "complex": 24,
    },
    "custom_default_hours": 8,
}

# Canonical shared activities are represented once in the ledger across all input channels.
# Aliases are used only to identify standard supporting rows, never to infer feature scope.
SUPPORTING_ACTIVITY_ALIASES = {
    "project_setup": {"projectsetup"},
    "database_design": {"databasedesign"},
    "frontend_deployment": {"frontenddeployment"},
    "backend_deployment": {"backenddeployment"},
    "ui_ux": {"uiux", "uiuxdesign", "userexperiencedesign", "userinterfacedesign"},
    "project_management": {"projectmanagement"},
    "qa": {"qa", "qualityassurance"},
    "deployment": {"deployment"},
}

SUPPORTING_ACTIVITY_KINDS = frozenset(
    kind.value
    for kind in (
        ActivityKind.PROJECT_SETUP,
        ActivityKind.DATABASE_DESIGN,
        ActivityKind.FRONTEND_DEPLOYMENT,
        ActivityKind.BACKEND_DEPLOYMENT,
        ActivityKind.UI_UX,
        ActivityKind.PROJECT_MANAGEMENT,
        ActivityKind.QA,
    )
)
