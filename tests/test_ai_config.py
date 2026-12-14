import asyncio

import pytest
from pydantic import ValidationError

from estimation_bot import analyzer
from estimation_bot.config import Settings


def test_openai_style_omits_unset_temperature_and_token_limit(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_model", "configured-model")
    monkeypatch.setattr(analyzer.settings, "ai_temperature", None)
    monkeypatch.setattr(analyzer.settings, "ai_max_tokens", None)
    monkeypatch.setattr(analyzer.settings, "ai_structured_output", "none")
    _, body, _ = analyzer._request("openai", "scope")
    assert "temperature" not in body
    assert "max_completion_tokens" not in body


def test_provider_protocol_is_selected_without_changing_business_logic(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_provider", "anthropic")
    monkeypatch.setattr(analyzer.settings, "ai_api_style", "auto")
    assert analyzer._style() == "anthropic"
    monkeypatch.setattr(analyzer.settings, "ai_provider", "some-compatible-host")
    monkeypatch.setattr(analyzer.settings, "ai_api_style", "openai")
    assert analyzer._style() == "openai"


def test_model_capability_can_disable_temperature(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_temperature", 0.2)
    monkeypatch.setattr(analyzer.settings, "ai_model_capabilities_json", '{"temperature":false}')
    monkeypatch.setattr(analyzer.settings, "ai_structured_output", "none")
    _, body, _ = analyzer._request("openai", "scope")
    assert "temperature" not in body


def test_response_parser_accepts_schema_shaped_json_and_markdown_fence():
    scope = analyzer._parse_scope('```json\n{"project_name":"Demo","tasks":[]}\n```')
    assert scope.project_name == "Demo"
    assert scope.tasks == []


def test_response_parser_rejects_invalid_task_without_retrying_or_guessing():
    with pytest.raises(ValidationError):
        analyzer._parse_scope('{"tasks":[{"task_ref":"t1","description":"missing required name"}]}')


def test_ai_custom_baseline_requires_decomposed_effort_justification():
    invalid = '{"tasks":[{"task_ref":"t1","name":"Build custom workflow","kind":"custom","standard_hours_override":12}]}'
    with pytest.raises(ValueError, match="not valid for custom work"):
        analyzer._parse_scope(invalid)

    valid = '{"tasks":[{"task_ref":"t1","name":"Build custom workflow","kind":"custom","standard_hours_override":null,"effort_breakdown":[{"activity":"API implementation","hours":8},{"activity":"validation and tests","hours":4}]}]}'
    scope = analyzer._parse_scope(valid)
    assert sum(part.hours for part in scope.tasks[0].effort_breakdown) == 12
    assert scope.tasks[0].human_hours == 12
    assert scope.tasks[0].activity_id != "t1"

    missing_breakdown = '{"tasks":[{"task_ref":"t1","name":"Build custom workflow","kind":"custom","standard_hours_override":null,"effort_breakdown":[]}]}'
    with pytest.raises(ValidationError, match="explicit effort breakdown"):
        analyzer._parse_scope(missing_breakdown)


def test_scope_validation_diagnostics_include_reason_but_not_rejected_input():
    try:
        analyzer._parse_scope(
            '{"tasks":[{"task_ref":"t1","name":"AI assisted task","ai_eligible":true,"technologies":["React"],"private_description":"sensitive text"}]}'
        )
    except ValidationError as exc:
        diagnostics = analyzer._validation_diagnostics(exc)
    else:
        raise AssertionError("invalid AI productivity rationale was accepted")
    assert any(
        "not permitted" in item or "Extra inputs are not permitted" in item for item in diagnostics
    )
    assert all("sensitive text" not in item for item in diagnostics)


def test_openrouter_schema_mode_sends_strict_provider_contract(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_provider", "openrouter")
    monkeypatch.setattr(analyzer.settings, "ai_model", "configured-model")
    monkeypatch.setattr(analyzer.settings, "ai_structured_output", "json_schema")
    _, body, _ = analyzer._request("openai", "scope")
    schema = body["response_format"]["json_schema"]
    assert schema["strict"] is True
    assert schema["schema"]["additionalProperties"] is False
    assert "project_name" in schema["schema"]["required"]
    assert "supporting_source_refs" not in schema["schema"]["properties"]
    assert body["provider"]["require_parameters"] is True
    mapping_schema = schema["schema"]["properties"]["technology_column_mappings"]
    assert mapping_schema["type"] == "array"
    assert "column_label" in schema["schema"]["$defs"]["TechnologyColumnMapping"]["properties"]
    task_props = schema["schema"]["$defs"]["Task"]["properties"]
    assert "activity_id" not in task_props
    assert "human_hours" not in task_props
    assert "task_ref" in task_props and "standard_hours_override" in task_props


def test_anthropic_and_gemini_receive_native_structured_schemas(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_structured_output", "json_schema")
    monkeypatch.setattr(analyzer.settings, "ai_max_tokens", 2048)
    monkeypatch.setattr(analyzer.settings, "ai_api_key", "offline-key")
    _, anthropic, headers = analyzer._request("anthropic", "requirements")
    assert anthropic["output_config"]["format"]["type"] == "json_schema"
    assert anthropic["output_config"]["format"]["schema"]["additionalProperties"] is False
    assert headers["x-api-key"] == "offline-key"

    endpoint, gemini, headers = analyzer._request("gemini", "requirements")
    assert gemini["generationConfig"]["responseMimeType"] == "application/json"
    assert gemini["generationConfig"]["responseJsonSchema"]["additionalProperties"] is False
    assert headers["x-goog-api-key"] == "offline-key"
    assert "offline-key" not in endpoint


def test_declared_structured_output_capability_is_enforced(monkeypatch):
    monkeypatch.setattr(analyzer.settings, "ai_structured_output", "json_schema")
    monkeypatch.setattr(
        analyzer.settings, "ai_model_capabilities_json", '{"structured_outputs":false}'
    )
    with pytest.raises(analyzer.AnalysisError, match="declare structured outputs unsupported"):
        analyzer._request("openai", "requirements")


def test_single_word_input_is_rejected_before_any_model_request():
    with pytest.raises(analyzer.InsufficientRequirements):
        asyncio.run(analyzer.analyze("hii"))


def test_openrouter_reported_cost_is_used_directly():
    assert analyzer._cost({"cost": 0.0040198}) == 0.0040198
    assert analyzer._cost({"cost_details": {"upstream_inference_cost": 0.12}}) == 0.12


def test_scope_without_tasks_is_not_estimated():
    scope = analyzer._parse_scope(
        '{"project_name":"Small input","tasks":[],"questions":["What should the app do?"]}'
    )
    assert not scope.tasks
    assert scope.questions == ["What should the app do?"]


def test_production_google_chat_requires_an_access_allowlist():
    with pytest.raises(ValidationError, match="requires ALLOWED_WORKSPACE_DOMAINS"):
        Settings(
            _env_file=None,
            app_env="production",
            google_chat_project_number="123456",
        )
    configured = Settings(
        _env_file=None,
        app_env="production",
        google_chat_project_number="123456",
        allowed_workspace_domains="example.com",
    )
    assert configured.allowed_workspace_domains == "example.com"


def test_google_chat_accepts_only_one_service_account_source():
    with pytest.raises(ValidationError, match="GOOGLE_CHAT_SERVICE_ACCOUNT_JSON or"):
        Settings(
            _env_file=None,
            google_chat_service_account_json="{}",
            google_application_credentials="credentials/chat.json",
        )
