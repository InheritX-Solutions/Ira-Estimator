import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from estimation_bot import database


def test_persist_is_idempotent_and_rejects_reused_identity_with_different_content(
    tmp_path, monkeypatch
):
    engine = create_engine(f"sqlite:///{tmp_path / 'isolated-estimation-test.sqlite3'}")
    database.Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_sessions", sessionmaker(engine))
    monkeypatch.setattr(database.settings, "database_url", "sqlite://isolated-test")

    database.persist("request-id", "Test project", '{"total": 8}')
    database.persist("request-id", "Test project", '{"total": 8}')
    with database._sessions() as session:
        rows = session.scalars(select(database.EstimationRecord)).all()
    assert len(rows) == 1

    try:
        database.persist("request-id", "Different project", '{"total": 9}')
    except RuntimeError as exc:
        assert "different estimate result" in str(exc)
    else:
        raise AssertionError("Idempotency identity reuse must not overwrite history")
    database.close_database()


def test_chat_clarification_sessions_protect_context_and_preserve_immutable_history(
    tmp_path, monkeypatch
):
    engine = create_engine(f"sqlite:///{tmp_path / 'clarification-session.sqlite3'}")
    database.Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_sessions", sessionmaker(engine))
    monkeypatch.setattr(database, "_clarifications_enabled", True)
    monkeypatch.setattr(database.settings, "database_url", "sqlite://clarification-test")

    initial_id = str(uuid4())
    database.persist(
        initial_id, "Context project", '{"project_name":"Context project"}', "google_chat_message"
    )
    questions = [
        {"id": "q1", "text": "Which frontend framework?"},
        {"id": "q2", "text": "Which hosting provider?"},
    ]
    session_id = str(uuid4())
    database.create_clarification_session(
        session_id=session_id,
        estimate_id=initial_id,
        space_name="spaces/authorized",
        thread_name="spaces/authorized/threads/t1",
        message_name="spaces/authorized/messages/m1",
        requester_name="users/requester",
        requester_email="requester@example.com",
        source_text="Build a web portal.",
        scope_json="{}",
        questions=[item["text"] for item in questions],
    )
    status, claimed = database.claim_clarification_submission(
        session_id=session_id,
        space_name="spaces/authorized",
        message_name="spaces/authorized/messages/m1",
        requester_name="users/requester",
        expected_version=0,
        answers={"q1": "React"},
        event_identity="session-v0-answer-q1",
    )
    assert status == "claimed"
    event_hash = claimed["pending_event_hash"]
    duplicate_status, _ = database.claim_clarification_submission(
        session_id=session_id,
        space_name="spaces/authorized",
        message_name="spaces/authorized/messages/m1",
        requester_name="users/requester",
        expected_version=0,
        answers={"q1": "React"},
        event_identity="session-v0-answer-q1",
    )
    assert duplicate_status == "duplicate"
    wrong_context, _ = database.claim_clarification_submission(
        session_id=session_id,
        space_name="spaces/another",
        message_name="spaces/authorized/messages/m1",
        requester_name="users/requester",
        expected_version=0,
        answers={"q1": "React"},
        event_identity="wrong-space",
    )
    assert wrong_context == "unauthorized_or_expired"

    database.complete_clarification_submission(
        session_id=session_id,
        event_hash=event_hash,
        estimate_id=initial_id,
        estimate_json='{"project_name":"Context project","grand_total_hours":20}',
        scope_json='{"scope_revision":1}',
        question_items=[
            {**questions[0], "resolved": True},
            {**questions[1], "resolved": False},
        ],
        answers={"q1": "React"},
        effort_changed=False,
    )
    pending = database.load_clarification_session(session_id)
    assert [item["id"] for item in pending["pending_questions"]] == ["q2"]
    database.finish_clarification_delivery(session_id, has_questions=True)

    next_status, next_claim = database.claim_clarification_submission(
        session_id=session_id,
        space_name="spaces/authorized",
        message_name="spaces/authorized/messages/m1",
        requester_name="users/requester",
        expected_version=1,
        answers={"q2": "Google Cloud"},
        event_identity="session-v1-answer-q2",
    )
    assert next_status == "claimed"
    revision_id = str(uuid4())
    database.complete_clarification_submission(
        session_id=session_id,
        event_hash=next_claim["pending_event_hash"],
        estimate_id=revision_id,
        estimate_json='{"project_name":"Context project revised","grand_total_hours":24}',
        scope_json='{"scope_revision":2}',
        question_items=[{**item, "resolved": True} for item in questions],
        answers={"q1": "React", "q2": "Google Cloud"},
        effort_changed=True,
    )
    with database._sessions() as session:
        revisions = session.scalars(
            select(database.ChatEstimateRevision)
            .where(database.ChatEstimateRevision.session_id == session_id)
            .order_by(database.ChatEstimateRevision.revision_number)
        ).all()
        original = session.get(database.EstimationRecord, initial_id)
        revised = session.get(database.EstimationRecord, revision_id)
    assert [item.revision_number for item in revisions] == [0, 1, 2]
    assert revisions[1].estimate_id == initial_id
    assert revisions[1].effort_changed is False
    assert revisions[2].estimate_id == revision_id
    assert revisions[2].effort_changed is True
    assert original.result_json == '{"project_name":"Context project"}'
    assert revised.result_json.endswith('"grand_total_hours":24}')
    database.finish_clarification_delivery(session_id, has_questions=False)
    assert database.load_clarification_session(session_id)["status"] == "completed"
    database.close_database()


def test_postgres_integration_is_only_enabled_for_an_explicit_isolated_database(monkeypatch):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to an isolated disposable PostgreSQL database")
    parsed = make_url(url)
    if parsed.database != "estimator_test":
        pytest.fail("TEST_DATABASE_URL must target the isolated estimator_test database")
    if database.settings.database_url and make_url(database.settings.database_url) == parsed:
        pytest.fail("TEST_DATABASE_URL must differ from the configured application database")

    test_engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
    record_ids = [str(uuid4()) for _ in range(4)]
    clarification_id = str(uuid4())
    try:
        migration_dir = Path(__file__).parents[1] / "migrations"
        with test_engine.begin() as connection:
            for migration in (
                "001_create_estimations.sql",
                "002_add_estimation_delivery_state.sql",
                "003_add_chat_clarification_sessions.sql",
            ):
                sql = (migration_dir / migration).read_text(encoding="utf-8")
                for statement in sql.split(";"):
                    if statement.strip():
                        connection.exec_driver_sql(statement)

        monkeypatch.setattr(database.settings, "database_url", url)
        # Exercise the application's actual schema check and pool lifecycle.
        database.initialize()
        assert database._engine is not None
        assert {
            "id",
            "created_at",
            "project_name",
            "result_json",
            "channel",
            "delivery_status",
        }.issubset({column["name"] for column in inspect(test_engine).get_columns("estimations")})

        record_id = record_ids[0]
        payload = '{"verified":true}'
        database.persist(record_id, "PostgreSQL integration fixture", payload, "message")
        database.persist(record_id, "PostgreSQL integration fixture", payload, "message")

        # Simultaneous idempotent requests must converge to one immutable row.
        concurrent_id = record_ids[1]
        with ThreadPoolExecutor(max_workers=8) as workers:
            results = list(
                workers.map(
                    lambda _index: database.persist(
                        concurrent_id,
                        "Concurrent integration fixture",
                        payload,
                        "message",
                    ),
                    range(8),
                )
            )
        assert len(results) == 8

        database.persist(
            record_ids[2], "Delivery fixture", payload, "google_chat_workbook", "pending"
        )
        database.update_delivery_status(record_ids[2], "completed")

        # Exercise durable clarification authorization, duplicate delivery,
        # partial answers, and immutable estimate revisions on PostgreSQL.
        database.persist(record_ids[3], "Clarification fixture", payload, "google_chat_message")
        question_items = database.create_clarification_session(
            session_id=clarification_id,
            estimate_id=record_ids[3],
            space_name="spaces/integration",
            thread_name="spaces/integration/threads/one",
            message_name=f"spaces/integration/messages/{clarification_id}",
            requester_name="users/integration",
            requester_email="integration@example.test",
            source_text="Integration clarification fixture",
            scope_json='{"fixture":true}',
            questions=["Which frontend?", "Which hosting provider?"],
        )
        assert [question["id"] for question in question_items] == ["q1", "q2"]
        claim_args = {
            "session_id": clarification_id,
            "space_name": "spaces/integration",
            "message_name": f"spaces/integration/messages/{clarification_id}",
            "requester_name": "users/integration",
            "expected_version": 0,
            "answers": {"q1": "React"},
            "event_identity": "integration-submission-v0",
        }
        with ThreadPoolExecutor(max_workers=8) as workers:
            claims = list(
                workers.map(
                    lambda _index: database.claim_clarification_submission(**claim_args),
                    range(8),
                )
            )
        assert [status for status, _ in claims].count("claimed") == 1
        assert all(status in {"claimed", "duplicate"} for status, _ in claims)
        claim = next(snapshot for status, snapshot in claims if status == "claimed")
        assert claim["pending_answers_json"] == '{"q1": "React"}'
        assert (
            database.claim_clarification_submission(
                **{
                    **claim_args,
                    "space_name": "spaces/unauthorized",
                    "event_identity": "wrong-space",
                }
            )[0]
            == "unauthorized_or_expired"
        )
        database.complete_clarification_submission(
            session_id=clarification_id,
            event_hash=claim["pending_event_hash"],
            estimate_id=record_ids[3],
            estimate_json=payload,
            scope_json='{"fixture":true,"revision":1}',
            question_items=[
                {**question_items[0], "resolved": True},
                {**question_items[1], "resolved": False},
            ],
            answers={"q1": "React"},
            effort_changed=False,
        )
        database.finish_clarification_delivery(clarification_id, has_questions=True)
        assert [
            item["id"]
            for item in database.load_clarification_session(clarification_id)["pending_questions"]
        ] == ["q2"]
        with database._sessions() as session:
            records = [session.get(database.EstimationRecord, key) for key in record_ids[:3]]
            assert all(record is not None for record in records), [
                key for key, record in zip(record_ids, records) if record is None
            ]
            assert records[0].delivery_status == "completed"
            assert records[1].delivery_status == "completed"
            assert records[2].delivery_status == "completed"
            assert records[0].result_json == payload

        # A failed transaction must roll back and leave the session factory usable.
        rollback_id = str(uuid4())
        with (
            pytest.raises(RuntimeError, match="rollback probe"),
            database._sessions.begin() as session,
        ):
            session.add(
                database.EstimationRecord(
                    id=rollback_id,
                    project_name="Rollback probe",
                    result_json=payload,
                )
            )
            raise RuntimeError("rollback probe")
        with database._sessions() as session:
            assert session.get(database.EstimationRecord, rollback_id) is None

        with pytest.raises(ValueError, match="Unsupported estimate delivery status"):
            database.update_delivery_status(record_id, "invalid")
        recovery_id = str(uuid4())
        record_ids.append(recovery_id)
        database.persist(recovery_id, "Recovery probe", payload)
        database.close_database()
        assert database._engine is None and database._sessions is None
        database.initialize()
        assert database._engine is not None
    finally:
        database.close_database()
        with test_engine.begin() as connection:
            connection.execute(
                database.ChatClarificationSubmission.__table__.delete().where(
                    database.ChatClarificationSubmission.session_id == clarification_id
                )
            )
            connection.execute(
                database.ChatEstimateRevision.__table__.delete().where(
                    database.ChatEstimateRevision.session_id == clarification_id
                )
            )
            connection.execute(
                database.ChatClarificationSession.__table__.delete().where(
                    database.ChatClarificationSession.id == clarification_id
                )
            )
            connection.execute(
                database.EstimationRecord.__table__.delete().where(
                    database.EstimationRecord.id.in_(record_ids)
                )
            )
        test_engine.dispose()
