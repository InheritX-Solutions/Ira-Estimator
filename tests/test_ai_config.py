"""AI request building and settings validation. No network access."""

import pytest
from pydantic import ValidationError

from estimation_bot import analyzer
from estimation_bot.config import Settings

SCHEMA = {
    "type": "object",
    "properties": {"units": {"type": "array", "items": {"type": "string"}}},
}


def _build(style, **settings):
    return analyzer.build_request(
        style, "requirements", system_prompt="rules", response_schema=SCHEMA, max_tokens=900
    )


def test_provider_protocol_is_selected_without_changing_business_logic(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_provider", "anthropic")
    monkeypatch.setattr(analyzer.settings, "ai_api_style", "auto")
    assert analyzer.api_style() == "anthropic"
    monkeypatch.setattr(analyzer.settings, "ai_provider", "some-compatible-host")
    monkeypatch.setattr(analyzer.settings, "ai_api_style", "openai")
    assert analyzer.api_style() == "openai"


def test_temperature_defaults_to_zero_for_consistent_estimates():
    assert Settings(_env_file=None).ai_temperature == 0


def test_model_capability_can_disable_temperature(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_temperature", 0.2)
    monkeypatch.setattr(analyzer.settings, "ai_model_capabilities_json", '{"temperature":false}')
    monkeypatch.setattr(analyzer.settings, "ai_structured_output", "none")
    _, body, _ = _build("openai")
    assert "temperature" not in body


def test_openrouter_schema_mode_sends_a_strict_schema(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_provider", "openrouter")
    monkeypatch.setattr(analyzer.settings, "ai_model", "configured-model")
    monkeypatch.setattr(analyzer.settings, "ai_structured_output", "json_schema")
    monkeypatch.setattr(analyzer.settings, "ai_openai_max_tokens_field", "max_tokens")
    _, body, _ = _build("openai")
    schema = body["response_format"]["json_schema"]
    assert schema["strict"] is True
    assert schema["schema"]["additionalProperties"] is False
    assert schema["schema"]["required"] == ["units"]
    assert body["provider"]["require_parameters"] is True
    assert body["max_tokens"] == 900
    assert "additionalProperties" not in SCHEMA  # the caller's schema is not modified


def test_anthropic_and_gemini_receive_native_structured_schemas(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_structured_output", "json_schema")
    monkeypatch.setattr(analyzer.settings, "ai_api_key", "offline-key")
    _, anthropic, headers = _build("anthropic")
    assert anthropic["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert anthropic["max_tokens"] == 900
    assert headers["x-api-key"] == "offline-key"
    endpoint, gemini, headers = _build("gemini")
    assert gemini["generationConfig"]["responseJsonSchema"]["additionalProperties"] is False
    assert headers["x-goog-api-key"] == "offline-key"
    assert "offline-key" not in endpoint


def test_declared_structured_output_capability_is_enforced(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_structured_output", "json_schema")
    monkeypatch.setattr(
        analyzer.settings, "ai_model_capabilities_json", '{"structured_outputs":false}'
    )
    with pytest.raises(analyzer.AnalysisError, match="structured outputs unsupported"):
        _build("openai")


def test_extra_parameters_cannot_override_the_model_or_prompt(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_extra_params_json", '{"model":"other"}')
    with pytest.raises(analyzer.AnalysisError, match="cannot override"):
        _build("openai")


def test_response_parser_accepts_json_in_a_markdown_fence():
    assert analyzer.decode_json('```json\n{"units":[]}\n```') == {"units": []}


def test_openrouter_reported_cost_is_used_directly():
    assert analyzer.usage_cost({"cost": 0.0040198}) == 0.0040198
    assert analyzer.usage_cost({"cost_details": {"upstream_inference_cost": 0.12}}) == 0.12


def test_production_google_chat_requires_an_access_allowlist():
    with pytest.raises(ValidationError, match="requires ALLOWED_WORKSPACE_DOMAINS"):
        Settings(_env_file=None, app_env="production", google_chat_project_number="123456")
    configured = Settings(
        _env_file=None,
        app_env="production",
        google_chat_project_number="123456",
        allowed_workspace_domains="example.com",
    )
    assert configured.enable_api_docs is False


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"app_env": "production", "enable_api_docs": True}, "ENABLE_API_DOCS"),
        ({"api_key": "short"}, "API_KEY"),
        ({"job_workers": 0}, "JOB_WORKERS"),
        ({"daily_user_estimate_limit": -1}, "Daily estimate limits"),
    ],
)
def test_unsafe_settings_are_rejected(values, message):
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, allowed_workspace_domains="example.com", **values)


def test_google_chat_accepts_only_one_service_account_source():
    with pytest.raises(ValidationError, match="GOOGLE_CHAT_SERVICE_ACCOUNT_JSON or"):
        Settings(
            _env_file=None,
            google_chat_service_account_json="{}",
            google_application_credentials="credentials/chat.json",
        )
