"""Google Chat end to end: durable jobs, one card per request, duplicate-free recovery."""

import asyncio
from pathlib import Path

import pytest
from fastapi import HTTPException

from estimation_bot import downloads, main
from estimation_bot.chat import GoogleChatError, is_simple_greeting

SHEET = (Path(__file__).parent / "fixtures" / "two_columns_empty.xlsx").read_bytes()
OWNER = "owner@example.com"


@pytest.fixture
def chat(db, fake_ai, monkeypatch):
    sent, updates = [], []

    def send(space, body, *, request_id, thread_name=""):
        sent.append({"space": space, "body": body, "request_id": request_id})
        return {"name": "spaces/s1/messages/status"}

    monkeypatch.setattr(main, "send_chat_message", send)
    monkeypatch.setattr(main, "update_chat_message_cards", lambda name, body: updates.append(body))
    monkeypatch.setattr(main, "download_chat_attachment", lambda name: SHEET)
    monkeypatch.setattr(main, "validate_event_token", lambda token: True)
    monkeypatch.setattr(main, "authorize_event", lambda event: True)
    monkeypatch.setattr(downloads.settings, "public_base_url", "https://bot.example.com")
    return type("Chat", (), {"sent": sent, "updates": updates, "db": db, "ai": fake_ai})


def _event(
    name="spaces/s1/messages/m1",
    text="Field service app: technicians log in with OTP.",
    attachment=None,
):
    message = {
        "name": name,
        "text": text,
        "argumentText": text,
        "thread": {"name": "spaces/s1/threads/t"},
    }
    if attachment:
        message["attachment"] = [attachment]
    return {
        "type": "MESSAGE",
        "message": message,
        "space": {"name": "spaces/s1"},
        "user": {"email": OWNER, "name": "users/1"},
    }


SHEET_ATTACHMENT = {"contentName": "Plan.xlsx", "attachmentDataRef": {"resourceName": "media/1"}}


def _receive(event):
    return asyncio.run(main.google_chat_event(event, authorization="Bearer token"))


def _work(chat):
    """Run every queued job once, as the background worker would."""
    while (job := chat.db.claim_job(120)) is not None:
        asyncio.run(main._process(job))


def _job(chat):
    with chat.db._sessions() as session:
        return session.query(chat.db.EstimationJob).one()


def _text(card):
    return str(card)


def test_message_is_saved_as_a_job_and_answered_with_one_updated_card(chat):
    response = _receive(_event())
    assert response.status_code == 200
    assert _job(chat).state == "queued"
    _work(chat)
    assert len(chat.sent) == 1  # the processing card
    assert "Preparing estimate" in _text(chat.sent[0]["body"])
    assert len(chat.updates) == 1  # replaced in place by the result
    card = _text(chat.updates[0])
    assert "Estimate complete" in card and "Total effort" in card
    assert "Download" not in card
    job = _job(chat)
    assert job.state == "completed" and job.payload_json == "{}"
    assert chat.db.load_estimate(job.estimate_id)


def test_redelivered_event_does_not_create_a_second_job_or_card(chat):
    _receive(_event())
    _receive(_event())
    _work(chat)
    assert len(chat.ai.requests) == 2  # feature list + estimate, once
    assert len(chat.sent) == 1 and len(chat.updates) == 1


def test_attached_sheet_is_filled_and_offered_through_a_direct_link(chat):
    _receive(_event(text="please fill this", attachment=SHEET_ATTACHMENT))
    _work(chat)
    card = chat.updates[0]
    button = card["cardsV2"][0]["card"]["sections"][1]["widgets"][1]["buttonList"]["buttons"][0]
    assert button["onClick"]["openLink"]["url"].startswith("https://bot.example.com/downloads/")
    assert "Link expires" in _text(card)
    with chat.db._sessions() as session:
        row = session.query(chat.db.WorkbookDownload).one()
    assert row.requester_email == OWNER and row.filename == "Plan-completed.xlsx"


def test_a_failed_delivery_is_retried_without_estimating_again(chat, monkeypatch):
    calls = []

    def flaky_update(name, body):
        calls.append(body)
        if len(calls) == 1:
            raise GoogleChatError("Chat unavailable", status_code=503)
        chat.updates.append(body)

    monkeypatch.setattr(main, "update_chat_message_cards", flaky_update)
    _receive(_event(attachment=SHEET_ATTACHMENT))
    _work(chat)
    assert len(chat.ai.requests) == 1  # estimated once, then reused on the retry
    assert len(chat.sent) == 1  # the same processing card is reused
    assert len(chat.updates) == 1
    job = _job(chat)
    assert job.state == "completed" and job.attempts == 2
    first_url = str(calls[0]).split("https://bot.example.com/downloads/")[1][:43]
    second_url = str(calls[1]).split("https://bot.example.com/downloads/")[1][:43]
    assert first_url != second_url  # the undelivered link was replaced
    with chat.db._sessions() as session:
        assert session.query(chat.db.WorkbookDownload).count() == 1
        assert session.query(chat.db.EstimationRecord).count() == 1


def test_a_job_interrupted_by_a_restart_is_resumed(chat):
    _receive(_event())
    abandoned = chat.db.claim_job(120)  # a worker took it, then the process stopped
    assert abandoned is not None
    with chat.db._sessions.begin() as session:
        job = session.get(chat.db.EstimationJob, abandoned["id"])
        job.lease_expires_at = job.lease_expires_at.replace(year=2000)
    _work(chat)
    assert _job(chat).state == "completed"
    assert len(chat.updates) == 1


def test_jobs_that_keep_failing_stop_with_an_error_card(chat, monkeypatch):
    def broken(name, body):
        raise GoogleChatError("Chat unavailable", status_code=503)

    monkeypatch.setattr(main, "update_chat_message_cards", broken)
    monkeypatch.setattr(main.settings, "job_max_attempts", 2)
    _receive(_event())
    _work(chat)
    job = _job(chat)
    assert job.state == "failed" and job.attempts == 3
    assert "Couldn’t complete" in _text(chat.sent[-1]["body"])


def test_input_problems_are_reported_once_without_ai_or_retries(chat):
    attachment = {"contentName": "photo.png", "attachmentDataRef": {"resourceName": "media/2"}}
    _receive(_event(attachment=attachment))
    _work(chat)
    assert chat.ai.requests == []
    assert "Unsupported file type" in _text(chat.updates[0])
    assert _job(chat).state == "failed" and _job(chat).attempts == 1


def test_ai_failure_is_reported_and_not_retried_at_extra_cost(chat):
    chat.ai.finish = "length"
    _receive(_event())
    _work(chat)
    assert len(chat.ai.requests) == 1
    assert "cut off" in _text(chat.updates[0])
    assert _job(chat).state == "failed"


def test_sheet_is_not_estimated_when_its_result_cannot_be_delivered(chat, monkeypatch):
    monkeypatch.setattr(downloads.settings, "public_base_url", "")
    _receive(_event(attachment=SHEET_ATTACHMENT))
    _work(chat)
    assert chat.ai.requests == []
    assert "No AI estimate was started" in _text(chat.updates[0])


def test_linked_google_doc_is_read_as_requirements(chat, monkeypatch):
    monkeypatch.setattr(
        main,
        "fetch_google_link",
        lambda file_id: ("Spec", b"Customers book appointments and pay online.", False),
    )
    _receive(_event(text="Estimate https://docs.google.com/document/d/abc123/edit"))
    _work(chat)
    prompt = chat.ai.requests[0]["messages"][1]["content"]
    assert "Customers book appointments" in prompt
    assert "docs.google.com" not in prompt


def test_daily_limit_is_answered_immediately(chat, monkeypatch):
    monkeypatch.setattr(main.database.settings, "daily_user_estimate_limit", 1)
    _receive(_event(name="spaces/s1/messages/a"))
    card = _receive(_event(name="spaces/s1/messages/b"))
    assert "daily estimate limit" in _text(card)


def test_greeting_gets_the_welcome_card_without_a_job(chat):
    card = _receive(_event(text="hi"))
    assert "Welcome to Ira" in _text(card)
    with chat.db._sessions() as session:
        assert session.query(chat.db.EstimationJob).count() == 0
    assert is_simple_greeting({"message": {"text": "@Estimator hello"}})
    assert is_simple_greeting({"message": {"text": "@Ira hello"}})


def test_unverified_or_unauthorized_requests_are_refused(chat, monkeypatch):
    monkeypatch.setattr(main, "validate_event_token", lambda token: False)
    with pytest.raises(HTTPException) as unverified:
        _receive(_event())
    assert unverified.value.status_code == 401
    monkeypatch.setattr(main, "validate_event_token", lambda token: True)
    monkeypatch.setattr(main, "authorize_event", lambda event: False)
    with pytest.raises(HTTPException) as unauthorized:
        _receive(_event())
    assert unauthorized.value.status_code == 403


def test_chat_without_a_database_explains_the_problem(chat, monkeypatch):
    monkeypatch.setattr(main.database, "available", lambda: False)
    assert "database is not configured" in _text(_receive(_event()))


def test_google_sheet_link_with_drive_preview_is_not_duplicated(chat, monkeypatch):
    calls = []

    def fake_fetch(file_id):
        calls.append(file_id)
        return ("Plan.xlsx", SHEET, True)

    monkeypatch.setattr(main, "fetch_google_link", fake_fetch)
    event = _event(
        text="https://docs.google.com/spreadsheets/d/sheet123/edit?gid=0#gid=0",
        attachment={"contentName": "Plan", "driveDataRef": {"driveFileId": "sheet123"}},
    )
    _receive(event)
    _work(chat)
    assert calls == ["sheet123"]
    assert "Completed sheet" in _text(chat.updates[0])


def test_ai_usage_section_respects_show_ai_cost_in_card_setting(monkeypatch):
    from estimation_bot.chat_cards import estimate_card
    from estimation_bot.models import Estimate

    estimate = Estimate(
        project_name="Demo",
        source="requirements",
        technologies={"React": "web"},
        lines=[],
        development_by_technology={"React": 20},
        development_hours=20,
        supporting={"qa": 3},
        grand_total_hours=23,
        model="google/gemini-3.5-flash-lite",
        ai_calls=2,
        ai_cost_usd=0.0126,
        elapsed_seconds=8.1,
    )

    monkeypatch.setattr("estimation_bot.chat_cards.settings.show_ai_cost_in_card", True)
    shown = _text(estimate_card(estimate))
    assert "AI usage" in shown
    assert "API cost · $0.0126" in shown
    assert "2 AI calls · 8.1s · google/gemini-3.5-flash-lite" in shown

    monkeypatch.setattr("estimation_bot.chat_cards.settings.show_ai_cost_in_card", False)
    hidden = _text(estimate_card(estimate))
    assert "AI usage" not in hidden
