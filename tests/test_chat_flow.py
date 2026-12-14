import asyncio
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import HTTPException
from starlette.background import BackgroundTasks

from estimation_bot import chat, database, main
from estimation_bot.chat_cards import (
    clarification_card,
    error_card,
    estimate_card,
    processing_card,
    short_reference,
    welcome_card,
)
from estimation_bot.engine import round_estimate_hours
from estimation_bot.models import Estimate, LedgerLine, ProjectScope, Task


def test_chat_authorization_enforces_domain_and_space_allowlists(monkeypatch):
    monkeypatch.setattr(chat.settings, "allowed_workspace_domains", "inheritx.com")
    monkeypatch.setattr(chat.settings, "allowed_chat_spaces", "spaces/allowed")
    accepted = {
        "user": {"email": "user@INHERITX.COM"},
        "space": {"name": "spaces/allowed"},
    }
    assert chat.authorize_event(accepted)
    assert not chat.authorize_event({**accepted, "space": {"name": "spaces/other"}})
    assert not chat.authorize_event({**accepted, "user": {"email": "outsider@example.com"}})


def test_async_chat_message_uses_bot_scope_and_idempotent_request_id(monkeypatch):
    calls = {}

    class MessageRequest:
        def execute(self, num_retries):
            calls["num_retries"] = num_retries
            return {"name": "spaces/s1/messages/m1"}

    class Messages:
        def create(self, **kwargs):
            calls.update(kwargs)
            return MessageRequest()

    class Spaces:
        def messages(self):
            return Messages()

    class ChatApi:
        def spaces(self):
            return Spaces()

    discovery = SimpleNamespace(build=lambda *args, **kwargs: ChatApi())
    monkeypatch.setattr(
        chat, "service_credentials", lambda scopes: calls.setdefault("scopes", scopes)
    )
    monkeypatch.setitem(sys.modules, "googleapiclient.discovery", discovery)

    response = chat.send_chat_message(
        "spaces/s1",
        {"text": "Estimate ready", "cardsV2": []},
        request_id="stable-request-id",
        thread_name="spaces/s1/threads/t1",
    )

    assert response["name"] == "spaces/s1/messages/m1"
    assert calls["scopes"] == [chat.CHAT_BOT_SCOPE]
    assert calls["parent"] == "spaces/s1"
    assert calls["requestId"] == "stable-request-id"
    assert calls["body"]["thread"]["name"] == "spaces/s1/threads/t1"
    assert calls["num_retries"] == 2


def test_patch_cards_uses_bot_scope_and_existing_message(monkeypatch):
    calls = {}

    class MessageRequest:
        def execute(self, num_retries):
            calls["num_retries"] = num_retries
            return {"name": calls["name"]}

    class Messages:
        def patch(self, **kwargs):
            calls.update(kwargs)
            return MessageRequest()

    class Spaces:
        def messages(self):
            return Messages()

    class ChatApi:
        def spaces(self):
            return Spaces()

    monkeypatch.setattr(
        chat, "service_credentials", lambda scopes: calls.setdefault("scopes", scopes)
    )
    monkeypatch.setitem(
        sys.modules,
        "googleapiclient.discovery",
        SimpleNamespace(build=lambda *args, **kwargs: ChatApi()),
    )
    body = {"cardsV2": [{"cardId": "estimator-status", "card": {}}]}
    response = chat.update_chat_message_cards("spaces/s1/messages/m1", body)
    assert response["name"] == "spaces/s1/messages/m1"
    assert calls["name"] == "spaces/s1/messages/m1"
    assert calls["body"] == {"name": "spaces/s1/messages/m1", **body}
    assert calls["updateMask"] == "cardsV2"
    assert calls["scopes"] == [chat.CHAT_BOT_SCOPE]
    assert calls["num_retries"] == 2


def test_chat_workbook_without_delivery_credentials_stops_before_ai(monkeypatch):
    monkeypatch.setattr(main.settings, "google_chat_impersonated_user", "")
    monkeypatch.setattr(main, "links_available", lambda: False)

    async def files_stub(_event):
        return "Fill workbook", ("example.xlsx", b"offline-test-workbook")

    async def unexpected_analysis(*_args, **_kwargs):
        raise AssertionError("AI must not be called when Chat cannot deliver the workbook")

    async def inline_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    replaced = []
    monkeypatch.setattr(main, "_chat_files", files_stub)
    monkeypatch.setattr(main, "_cached_analysis", unexpected_analysis)
    monkeypatch.setattr(
        main,
        "send_chat_message",
        lambda *args, **kwargs: {"name": "spaces/s1/messages/m1"},
    )
    monkeypatch.setattr(
        main,
        "update_chat_message_cards",
        lambda name, body: replaced.append(body),
    )
    monkeypatch.setattr(main, "validate_event_token", lambda _token: True)
    monkeypatch.setattr(main, "authorize_event", lambda _event: True)
    monkeypatch.setattr(main.asyncio, "to_thread", inline_to_thread)
    event = {
        "message": {"name": "spaces/s1/messages/m1", "text": "Fill workbook"},
        "space": {"name": "spaces/s1"},
        "user": {"email": "user@example.com"},
    }
    tasks = BackgroundTasks()
    asyncio.run(main.google_chat_event(event, tasks, authorization="Bearer offline"))
    asyncio.run(tasks.tasks[0].func(*tasks.tasks[0].args, **tasks.tasks[0].kwargs))
    assert len(replaced) == 1
    assert "No AI analysis was started" in str(replaced[0])


def test_card_replace_permission_denial_falls_back_to_new_status_card(monkeypatch):
    scope = ProjectScope(
        project_name="Fallback delivery",
        tasks=[
            Task(
                name="Login",
                kind="custom",
                technologies=["React"],
                human_hours=2.25,
                source_refs=["S0R2"],
            )
        ],
        project_management_applicable=False,
    )

    async def files_stub(_event):
        return "Build a login screen", None

    async def analysis_stub(_text, **_kwargs):
        return scope, False

    async def inline_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    def deny_replace(_name, _message):
        raise chat.GoogleChatError("Card replacement denied", status_code=403)

    messages = []

    def send_stub(_space, body, **_kwargs):
        messages.append(body)
        return {"name": f"spaces/s1/messages/m{len(messages)}"}

    monkeypatch.setattr(main, "_chat_files", files_stub)
    monkeypatch.setattr(main, "_cached_analysis", analysis_stub)
    monkeypatch.setattr(main, "send_chat_message", send_stub)
    monkeypatch.setattr(main, "update_chat_message_cards", deny_replace)
    monkeypatch.setattr(main, "persist", lambda *args: None)
    monkeypatch.setattr(main, "update_delivery_status", lambda *args: None)
    monkeypatch.setattr(main.asyncio, "to_thread", inline_to_thread)

    asyncio.run(
        main._process_google_chat_event(
            {
                "message": {"name": "spaces/s1/messages/incoming", "text": "Build login"},
                "space": {"name": "spaces/s1"},
                "user": {"email": "user@example.com"},
            },
            "request-reference",
        )
    )

    assert len(messages) == 2
    assert messages[0]["cardsV2"][0]["card"]["header"]["title"] == (
        "Estimator · Preparing estimate"
    )
    assert messages[1]["cardsV2"][0]["card"]["header"]["title"] == ("Estimator · Estimate complete")


def test_invalid_chat_token_is_rejected_before_estimation(monkeypatch):
    async def inline_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(main, "validate_event_token", lambda _token: False)
    monkeypatch.setattr(main.asyncio, "to_thread", inline_to_thread)
    response = None
    try:
        asyncio.run(main.google_chat_event({}, BackgroundTasks(), authorization="Bearer invalid"))
    except HTTPException as exc:
        response = exc
    assert getattr(response, "status_code", None) == 401


def test_chat_http_endpoint_acknowledges_without_waiting_for_estimate(monkeypatch):
    completed = []

    async def inline_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def process_stub(event, request_id):
        completed.append((event, request_id))

    monkeypatch.setattr(main, "validate_event_token", lambda _token: True)
    monkeypatch.setattr(main, "authorize_event", lambda _event: True)
    monkeypatch.setattr(main, "_process_google_chat_event", process_stub)
    monkeypatch.setattr(main.asyncio, "to_thread", inline_to_thread)

    async def exercise():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://estimator.test"
        ) as client:
            return await client.post(
                "/chat",
                headers={"Authorization": "Bearer offline"},
                json={"space": {"name": "spaces/s1"}, "message": {"text": "Estimate this"}},
            )

    response = asyncio.run(exercise())
    assert response.status_code == 200
    assert response.content == b""
    assert len(completed) == 1
    assert completed[0][0]["space"]["name"] == "spaces/s1"


def test_simple_greeting_returns_welcome_card_without_background_estimation(monkeypatch):
    async def inline_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(main, "validate_event_token", lambda _token: True)
    monkeypatch.setattr(main, "authorize_event", lambda _event: True)
    monkeypatch.setattr(main.asyncio, "to_thread", inline_to_thread)
    tasks = BackgroundTasks()
    response = asyncio.run(
        main.google_chat_event(
            {
                "type": "MESSAGE",
                "space": {"name": "spaces/s1"},
                "message": {"text": "Hii!"},
            },
            tasks,
            authorization="Bearer offline",
        )
    )
    assert response["cardsV2"][0]["card"]["header"]["title"] == "Welcome to Estimator"
    assert not tasks.tasks


def test_greeting_detection_does_not_swallow_requirements_or_attachments():
    assert chat.is_simple_greeting({"message": {"text": "Hello, Estimator!"}})
    assert not chat.is_simple_greeting(
        {"message": {"text": "Hello, build a customer portal with React."}}
    )
    assert not chat.is_simple_greeting(
        {"message": {"text": "Hi", "attachment": [{"contentName": "estimate.xlsx"}]}}
    )


def test_chat_reference_is_short_and_derived_from_internal_id():
    internal_id = "abcdef1234567890abcdef1234567890"
    message = processing_card(internal_id)
    card_text = str(message["cardsV2"])
    assert short_reference(internal_id) == "EST-ABCDEF123456"
    assert "EST-ABCDEF123456" in card_text
    assert internal_id not in card_text


def test_added_to_space_returns_welcome_card(monkeypatch):
    async def inline_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(main, "validate_event_token", lambda _token: True)
    monkeypatch.setattr(main, "authorize_event", lambda _event: True)
    monkeypatch.setattr(main.asyncio, "to_thread", inline_to_thread)
    response = asyncio.run(
        main.google_chat_event(
            {"type": "ADDED_TO_SPACE", "space": {"name": "spaces/s1"}},
            BackgroundTasks(),
            authorization="Bearer offline",
        )
    )
    card = response["cardsV2"][0]["card"]
    assert card["header"]["title"] == "Welcome to Estimator"


def test_removed_from_space_is_acknowledged_without_estimation(monkeypatch):
    async def inline_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(main, "validate_event_token", lambda _token: True)
    monkeypatch.setattr(main, "authorize_event", lambda _event: True)
    monkeypatch.setattr(main.asyncio, "to_thread", inline_to_thread)
    response = asyncio.run(
        main.google_chat_event(
            {"type": "REMOVED_FROM_SPACE", "space": {"name": "spaces/s1"}},
            BackgroundTasks(),
            authorization="Bearer offline",
        )
    )
    assert response.status_code == 200
    assert response.body == b""


def test_cards_are_card_only_compact_and_show_reconciled_whole_hours():
    estimate = Estimate(
        project_name="Customer Portal",
        overview="Customer account and order history portal.",
        lines=[
            LedgerLine(
                activity_id="feature-login",
                name="Login",
                module="Accounts",
                technology="React, FastAPI",
                technology_hours={"React": 1.125, "FastAPI": 1.125},
                category="development",
                baseline_hours=2.25,
                final_hours=2.25,
                rationale="Test fixture",
            ),
            LedgerLine(
                activity_id="standard:qa",
                name="QA",
                module="Shared",
                technology="Cross-functional",
                technology_hours={"Cross-functional": 1.25},
                category="supporting",
                baseline_hours=1.25,
                final_hours=1.25,
                standard_key="qa",
                rationale="Test fixture",
            ),
        ],
        development_hours=2.25,
        supporting={"qa": 1.25},
        grand_total_hours=3.5,
        assumptions=["Cloud hosting is selected by the client."],
        exclusions=[],
        questions=["Which cloud provider is preferred?"],
    )
    projected = round_estimate_hours(estimate)
    message = estimate_card(projected, "reference")
    card = message["cardsV2"][0]["card"]
    assert "text" not in message
    assert message["fallbackText"]
    assert message["cardsV2"][0]["cardId"] == "estimator-status"
    assert sum(line.final_hours for line in projected.lines) == projected.grand_total_hours == 4
    assert projected.development_hours + sum(projected.supporting.values()) == 4
    assert all(
        sum(line.technology_hours.values()) == line.final_hours
        for line in projected.lines
        if line.technology_hours
    )
    assert all(
        not isinstance(value, float) or value.is_integer()
        for value in [
            projected.development_hours,
            projected.grand_total_hours,
            *projected.supporting.values(),
        ]
    )
    assert [section["header"] for section in card["sections"][:3]] == [
        "Executive summary",
        "Development by technology",
        "Supporting effort",
    ]
    assert any(section.get("collapsible") for section in card["sections"])
    visible_card = str(card)
    assert "Assumptions" not in visible_card
    assert "Exclusions" not in visible_card
    assert "Reference" not in visible_card


def test_estimate_card_adds_numbered_dialog_action_only_with_durable_session():
    estimate = Estimate(
        project_name="Task List",
        overview="Task management application.",
        lines=[],
        development_hours=0,
        supporting={},
        grand_total_hours=0,
        assumptions=["Internal assumption"],
        exclusions=["Internal exclusion"],
        questions=["Which database?", "Which cloud provider?"],
    )
    items = [
        {"id": "q1", "text": "Which database?", "resolved": False},
        {"id": "q2", "text": "Which cloud provider?", "resolved": False},
    ]
    message = estimate_card(
        estimate,
        "internal-request-id",
        clarification_session_id="00000000-0000-0000-0000-000000000001",
        clarification_version=3,
        clarification_questions=items,
    )
    text = str(message["cardsV2"])
    assert "1. Which database?" in text
    assert "2. Which cloud provider?" in text
    assert "Reply to clarifications" in text
    assert "internal-request-id" not in text
    assert "Internal assumption" not in text
    assert "Internal exclusion" not in text

    dialog = main.clarification_dialog(
        {
            "id": "session-id",
            "version": 3,
            "questions": items,
            "pending_questions": [items[1]],
            "answers": {"q1": "PostgreSQL"},
        }
    )
    dialog_text = str(dialog)
    assert "2. Which cloud provider?" in dialog_text
    assert "Answer q1" not in dialog_text
    assert "session_version" in dialog_text


def _install_chat_test_database(tmp_path, monkeypatch):
    engine = database.create_engine(f"sqlite:///{tmp_path / 'chat-clarifications.sqlite3'}")
    database.Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_sessions", database.sessionmaker(engine))
    monkeypatch.setattr(database, "_clarifications_enabled", True)
    monkeypatch.setattr(database.settings, "database_url", "sqlite://chat-clarifications")
    return engine


def test_chat_clarification_dialog_updates_original_card_without_changing_unchanged_effort(
    tmp_path, monkeypatch
):
    _install_chat_test_database(tmp_path, monkeypatch)
    scope = ProjectScope(
        project_name="Portal",
        overview="A customer portal.",
        tasks=[Task(name="Build portal", human_hours=8, technologies=["React"])],
        project_management_applicable=False,
        questions=["Which frontend framework?", "Which hosting provider?"],
    )
    estimate = round_estimate_hours(main.calculate(scope))
    estimate_id = str(uuid4())
    session_id = str(uuid4())
    message_name = "spaces/s1/messages/m-original"
    database.persist(
        estimate_id,
        estimate.project_name,
        estimate.model_dump_json(),
        "google_chat_message",
        "completed",
    )
    database.create_clarification_session(
        session_id=session_id,
        estimate_id=estimate_id,
        space_name="spaces/s1",
        thread_name="spaces/s1/threads/t1",
        message_name=message_name,
        requester_name="users/u1",
        requester_email="user@inheritx.com",
        source_text="Build a customer portal.",
        scope_json=scope.model_dump_json(),
        questions=scope.questions,
    )

    async def inline_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(main, "validate_event_token", lambda _token: True)
    monkeypatch.setattr(main, "authorize_event", lambda _event: True)
    monkeypatch.setattr(main.asyncio, "to_thread", inline_to_thread)
    monkeypatch.setattr(
        main,
        "_cached_analysis",
        lambda *_args, **_kwargs: _scope_result(
            scope.model_copy(
                update={
                    "overview": "Customer account portal with selected frontend framework.",
                    "questions": ["Which hosting provider?"],
                }
            )
        ),
    )
    cards = []
    monkeypatch.setattr(
        main,
        "update_chat_message_cards",
        lambda name, card: cards.append((name, card)) or {"name": name},
    )

    async def run_flow():
        opened = await main.google_chat_event(
            {
                "type": "CARD_CLICKED",
                "user": {"name": "users/u1", "email": "user@inheritx.com"},
                "space": {"name": "spaces/s1"},
                "message": {"name": message_name},
                "common": {
                    "invokedFunction": "openClarificationDialog",
                    "parameters": {"session_id": session_id, "session_version": "0"},
                },
            },
            BackgroundTasks(),
            authorization="Bearer offline",
        )
        assert opened["actionResponse"]["type"] == "DIALOG"

        tasks = BackgroundTasks()
        submitted = await main.google_chat_event(
            {
                "type": "CARD_CLICKED",
                "dialogEventType": "SUBMIT_DIALOG",
                "user": {"name": "users/u1", "email": "user@inheritx.com"},
                "space": {"name": "spaces/s1"},
                "message": {"name": message_name},
                "common": {
                    "invokedFunction": "submitClarificationAnswers",
                    "parameters": {"session_id": session_id, "session_version": "0"},
                    "formInputs": {
                        "answer_q1": {"stringInputs": {"value": ["React"]}},
                    },
                },
            },
            tasks,
            authorization="Bearer offline",
        )
        assert submitted["actionResponse"]["dialogAction"]["actionStatus"]["statusCode"] == "OK"
        assert len(tasks.tasks) == 1
        await tasks.tasks[0].func(*tasks.tasks[0].args, **tasks.tasks[0].kwargs)

    asyncio.run(run_flow())
    session = database.load_clarification_session(session_id)
    assert session["status"] == "awaiting_answers"
    assert session["answers"] == {"q1": "React"}
    assert [item["id"] for item in session["pending_questions"]] == ["q2"]
    assert session["latest_estimate_id"] == estimate_id
    assert len(cards) == 1
    assert cards[0][0] == message_name
    card = cards[0][1]["cardsV2"][0]["card"]
    card_text = str(card)
    assert "Which hosting provider?" in card_text
    assert "Which frontend framework?" not in card_text
    assert "Reply to clarifications" in card_text
    assert "Assumptions" not in card_text
    assert "Exclusions" not in card_text
    assert "Reference" not in card_text
    database.close_database()


async def _scope_result(scope):
    return scope, False


def test_all_card_states_use_valid_section_widget_shape():
    messages = [
        welcome_card(),
        processing_card("ref"),
        clarification_card(["Please provide a project overview."], "ref"),
        error_card("The request could not be completed.", "ref"),
    ]
    for message in messages:
        assert "text" not in message
        for section in message["cardsV2"][0]["card"]["sections"]:
            assert isinstance(section["widgets"], list)
            for widget in section["widgets"]:
                assert "widgets" not in widget
                assert set(widget) & {"textParagraph", "decoratedText"}


def test_hour_projection_preserves_existing_fractional_workbook_effort():
    estimate = Estimate(
        project_name="Preserve existing",
        overview="",
        lines=[
            LedgerLine(
                activity_id="existing-feature",
                name="Existing feature",
                module="Main",
                technology="React",
                technology_hours={"React": 1.5},
                category="development",
                baseline_hours=1.5,
                final_hours=1.5,
                existing_hours=1.5,
                rationale="Existing workbook estimate",
            ),
            LedgerLine(
                activity_id="new-feature",
                name="New feature",
                module="Main",
                technology="React",
                technology_hours={"React": 2.25},
                category="development",
                baseline_hours=2.25,
                final_hours=2.25,
                rationale="New estimate",
            ),
        ],
        development_hours=3.75,
        supporting={},
        grand_total_hours=3.75,
        assumptions=[],
        exclusions=[],
        questions=[],
    )
    projected = round_estimate_hours(estimate)
    assert projected.lines[0].final_hours == 1.5
    assert projected.lines[0].technology_hours == {"React": 1.5}
    assert projected.lines[1].final_hours == 2
    assert projected.development_hours == projected.grand_total_hours == 3.5
    assert processing_card("ref")["cardsV2"][0]["cardId"] == "estimator-status"
