from math import isfinite
from urllib.parse import urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
    )

    app_env: str = "local"
    host: str = "127.0.0.1"
    port: int = 8001
    database_url: str = ""
    db_host: str = ""
    db_port: int = 5432
    db_name: str = ""
    db_user: str = ""
    db_password: str = ""
    ai_provider: str = "none"
    ai_base_url: str = ""
    ai_api_key: str = ""
    ai_model: str = ""
    ai_api_style: str = "auto"
    ai_structured_output: str = "auto"
    ai_model_capabilities_json: str = "{}"
    # 0 keeps repeated estimates of the same input consistent.
    ai_temperature: float | None = 0
    ai_max_tokens: int | None = None
    ai_openai_max_tokens_field: str = "max_completion_tokens"
    ai_timeout_seconds: float = 45
    ai_max_input_chars: int = 100_000
    ai_reasoning_effort: str = ""
    ai_reasoning_budget_tokens: int | None = None
    ai_extra_params_json: str = "{}"
    ai_max_cost_usd_per_request: float | None = None
    ai_max_cost_usd_per_workbook: float | None = None
    ai_workbook_max_tokens: int | None = None
    ai_input_usd_per_million_tokens: float | None = None
    ai_output_usd_per_million_tokens: float | None = None
    # Approved AI-assisted productivity model (config/sheet_standards.json).
    # Off by default so estimates are plain human effort.
    ai_productivity_enabled: bool = False
    # Company standards and human-estimate examples, shared by every input format.
    sheet_standards_path: str = "config/sheet_standards.json"
    sheet_calibration_path: str = "calibration/examples.json"
    # Protects /estimate and /estimate/upload. Empty disables those endpoints.
    api_key: str = ""
    # Interactive API docs (/docs). Keep off whenever the app is reachable publicly.
    enable_api_docs: bool = False
    # Durable Chat job queue.
    job_workers: int = 2
    job_lease_seconds: int = 120
    job_max_attempts: int = 3
    # Daily estimate limits (0 = no limit) to bound AI cost.
    daily_user_estimate_limit: int = 30
    daily_global_estimate_limit: int = 300
    # Completed sheets are offered through expiring links on this public address
    # (an ngrok URL locally, the server's permanent URL when deployed).
    public_base_url: str = ""
    download_link_expiry_days: float = 7
    google_chat_audience: str = ""
    google_chat_service_account_json: str = ""
    google_application_credentials: str = ""
    google_chat_project_number: str = ""
    google_chat_verify_jwt: bool = True
    allowed_workspace_domains: str = ""
    allowed_chat_spaces: str = ""
    max_upload_mb: int = 20
    show_ai_cost_in_card: bool = False
    space_document_discovery_enabled: bool = False

    @model_validator(mode="after")
    def assemble_database_url(self):
        self.app_env = self.app_env.strip().casefold()
        if self.app_env not in {"local", "development", "test", "staging", "production"}:
            raise ValueError("APP_ENV must be local, development, test, staging, or production")
        if not 1 <= self.job_workers <= 16:
            raise ValueError("JOB_WORKERS must be between 1 and 16")
        if not 60 <= self.job_lease_seconds <= 86_400:
            raise ValueError("JOB_LEASE_SECONDS must be between 60 and 86400")
        if not 1 <= self.job_max_attempts <= 10:
            raise ValueError("JOB_MAX_ATTEMPTS must be between 1 and 10")
        if self.daily_user_estimate_limit < 0 or self.daily_global_estimate_limit < 0:
            raise ValueError("Daily estimate limits must be zero (no limit) or positive")
        if self.api_key and len(self.api_key) < 32:
            raise ValueError("API_KEY must be at least 32 characters")
        if self.app_env == "production" and self.enable_api_docs:
            raise ValueError("ENABLE_API_DOCS cannot be enabled in production")
        fields = (self.db_host, self.db_name, self.db_user, self.db_password)
        if self.database_url and any(fields):
            raise ValueError("Configure DATABASE_URL or DB_* values, not both")
        if any(fields):
            if not all(fields):
                raise ValueError("Set all DB_HOST, DB_NAME, DB_USER, and DB_PASSWORD values")
            self.database_url = URL.create(
                "postgresql+psycopg",
                username=self.db_user,
                password=self.db_password,
                host=self.db_host,
                port=self.db_port,
                database=self.db_name,
            ).render_as_string(hide_password=False)
        positive = {
            "PORT": self.port,
            "MAX_UPLOAD_MB": self.max_upload_mb,
            "AI_TIMEOUT_SECONDS": self.ai_timeout_seconds,
            "AI_MAX_INPUT_CHARS": self.ai_max_input_chars,
        }
        if (
            any(not isfinite(float(value)) or value <= 0 for value in positive.values())
            or not 1 <= self.port <= 65535
        ):
            raise ValueError("PORT, upload limit, AI timeout, and input limit must be positive")
        if not 1 <= self.db_port <= 65535:
            raise ValueError("DB_PORT must be between 1 and 65535")
        if self.ai_max_tokens is not None and self.ai_max_tokens <= 0:
            raise ValueError("AI_MAX_TOKENS must be positive when configured")
        if self.ai_workbook_max_tokens is not None and self.ai_workbook_max_tokens <= 0:
            raise ValueError("AI_WORKBOOK_MAX_TOKENS must be positive when configured")
        if self.ai_reasoning_budget_tokens is not None and self.ai_reasoning_budget_tokens <= 0:
            raise ValueError("AI_REASONING_BUDGET_TOKENS must be positive when configured")
        if self.ai_temperature is not None and not 0 <= self.ai_temperature <= 2:
            raise ValueError("AI_TEMPERATURE must be between 0 and 2 when configured")
        self.public_base_url = self.public_base_url.strip().rstrip("/")
        if self.public_base_url:
            parsed_public = urlsplit(self.public_base_url)
            if (
                parsed_public.scheme not in {"http", "https"}
                or not parsed_public.netloc
                or parsed_public.query
                or parsed_public.fragment
            ):
                raise ValueError("PUBLIC_BASE_URL must be an absolute HTTP or HTTPS URL")
            if self.app_env == "production" and parsed_public.scheme != "https":
                raise ValueError("PUBLIC_BASE_URL must use HTTPS in production")
        if not isfinite(self.download_link_expiry_days) or not (
            0 < self.download_link_expiry_days <= 365
        ):
            raise ValueError("DOWNLOAD_LINK_EXPIRY_DAYS must be greater than 0 and at most 365")
        if self.ai_base_url:
            parsed_base = urlsplit(self.ai_base_url)
            if parsed_base.scheme not in {"http", "https"} or not parsed_base.netloc:
                raise ValueError("AI_BASE_URL must be an absolute HTTP or HTTPS URL")
        rates = (
            self.ai_input_usd_per_million_tokens,
            self.ai_output_usd_per_million_tokens,
        )
        if any(rate is not None and (not isfinite(rate) or rate < 0) for rate in rates):
            raise ValueError("AI token rates must be finite and nonnegative")
        if self.ai_max_cost_usd_per_request is not None:
            if (
                not isfinite(self.ai_max_cost_usd_per_request)
                or self.ai_max_cost_usd_per_request <= 0
            ):
                raise ValueError("AI_MAX_COST_USD_PER_REQUEST must be positive")
            if self.ai_max_tokens is None or any(
                rate is None or rate < 0
                for rate in (
                    self.ai_input_usd_per_million_tokens,
                    self.ai_output_usd_per_million_tokens,
                )
            ):
                raise ValueError(
                    "AI cost ceiling requires AI_MAX_TOKENS and nonnegative input/output rates"
                )
        if self.ai_max_cost_usd_per_workbook is not None:
            if (
                not isfinite(self.ai_max_cost_usd_per_workbook)
                or self.ai_max_cost_usd_per_workbook <= 0
            ):
                raise ValueError("AI_MAX_COST_USD_PER_WORKBOOK must be positive")
            if (self.ai_workbook_max_tokens or self.ai_max_tokens) is None or any(
                rate is None or rate < 0 for rate in rates
            ):
                raise ValueError(
                    "Workbook cost ceiling requires an output-token bound and nonnegative input/output rates"
                )
        if not self.google_chat_verify_jwt and self.app_env == "production":
            raise ValueError("Google Chat JWT verification cannot be disabled in production")
        if self.google_chat_service_account_json and self.google_application_credentials:
            raise ValueError(
                "Configure GOOGLE_CHAT_SERVICE_ACCOUNT_JSON or GOOGLE_APPLICATION_CREDENTIALS, not both"
            )
        chat_configured = any(
            (
                self.google_chat_audience,
                self.google_chat_project_number,
                self.google_chat_service_account_json,
                self.google_application_credentials,
            )
        )
        if (
            self.app_env == "production"
            and chat_configured
            and not self.allowed_workspace_domains.strip()
            and not self.allowed_chat_spaces.strip()
        ):
            raise ValueError(
                "Production Google Chat requires ALLOWED_WORKSPACE_DOMAINS or ALLOWED_CHAT_SPACES"
            )
        return self


settings = Settings()
