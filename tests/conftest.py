"""Shared test setup: an offline stand-in for the AI provider. No test makes a paid call."""

import asyncio
import json
import re
from typing import ClassVar

import httpx
import pytest

try:
    import uvloop
except ImportError:  # pragma: no cover - non-Linux or minimal development installs
    pass
else:
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())

from estimation_bot import analyzer, engine

REAL_ASYNC_CLIENT = httpx.AsyncClient

SAMPLE_FEATURES = {
    "project_name": "Field Service App",
    "overview": "A mobile app for technicians with a web admin panel.",
    "technologies": [
        {"label": "Flutter", "role": "mobile", "stated": True},
        {"label": "React", "role": "web", "stated": True},
        {"label": "Node.js", "role": "backend", "stated": True},
    ],
    "modules": [
        {"section": "Mobile app", "module": "Login", "description": "", "items": ["Email", "OTP"]},
        {"section": "Mobile app", "module": "Jobs list", "description": "", "items": ["Filter"]},
        {"section": "Admin panel", "module": "Users", "description": "", "items": ["CRUD"]},
    ],
    "assumptions": ["Single language (English)."],
}


def constant_answer(hours, supporting=6):
    def answer(ids, labels, kinds):
        return {
            "units": [
                {
                    "id": module_id,
                    "hours": dict.fromkeys(labels, hours),
                    "work_type": "boilerplate_crud",
                    "reason": "test",
                }
                for module_id in ids
            ],
            "assumptions": [],
            **(
                {"supporting": {kind: dict.fromkeys(labels, supporting) for kind in kinds}}
                if kinds
                else {}
            ),
        }

    return answer


class FakeAI:
    """Replaces httpx.AsyncClient for AI calls.

    ``estimate(ids, labels, kinds)`` answers estimation requests and
    ``features`` answers feature-list requests.
    """

    requests: ClassVar[list] = []
    failures: ClassVar[list] = []
    finish = "stop"
    estimate = None
    features: ClassVar[dict] = {}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, *, headers, json):
        cls = type(self)
        cls.requests.append(json)
        if cls.failures:
            raise cls.failures.pop(0)
        schema = json["response_format"]["json_schema"]["schema"]
        text = json["messages"][1]["content"]
        if "units" in schema["properties"]:
            ids = re.findall(r"^([UM]\d+) \|", text, flags=re.MULTILINE)
            labels = schema["properties"]["units"]["items"]["properties"]["hours"]["required"]
            kinds = schema["properties"].get("supporting", {}).get("required", [])
            answer = cls.estimate(ids, labels, kinds)
        else:
            answer = cls.features
        payload = {
            "choices": [{"finish_reason": cls.finish, "message": {"content": _dumps(answer)}}],
            "usage": {"prompt_tokens": 9000, "completion_tokens": 2000, "cost": 0.008},
        }
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))


def _dumps(value):
    return json.dumps(value)


AI_SETTINGS = {
    "ai_provider": "openrouter",
    "ai_api_style": "auto",
    "ai_base_url": "https://mock.invalid/api/v1",
    "ai_api_key": "offline-test-key",
    "ai_model": "offline-test-model",
    "ai_structured_output": "json_schema",
    "ai_model_capabilities_json": "{}",
    "ai_extra_params_json": "{}",
    "ai_temperature": 0,
    "ai_max_cost_usd_per_request": None,
    "ai_max_cost_usd_per_workbook": 0.10,
    "ai_workbook_max_tokens": 20000,
    "ai_max_tokens": None,
    "ai_input_usd_per_million_tokens": 0.30,
    "ai_output_usd_per_million_tokens": 2.50,
    "ai_max_input_chars": 100_000,
    "ai_productivity_enabled": False,
    "sheet_calibration_path": "tests/fixtures/no-calibration.json",
}


@pytest.fixture
def fake_ai(monkeypatch):
    for name, value in AI_SETTINGS.items():
        monkeypatch.setattr(analyzer.settings, name, value)
    monkeypatch.setattr(analyzer.httpx, "AsyncClient", FakeAI)
    FakeAI.requests, FakeAI.failures, FakeAI.finish = [], [], "stop"
    FakeAI.estimate = staticmethod(constant_answer(4))
    FakeAI.features = json.loads(json.dumps(SAMPLE_FEATURES))
    engine.clear_cache()
    analyzer.clear_cache()
    return FakeAI


@pytest.fixture
def db(monkeypatch):
    """An isolated in-memory database with the application's schema."""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from estimation_bot import database

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    database.Base.metadata.create_all(engine)
    database.use_engine(engine)
    yield database
    database.close_database()
