"""Estimation history, durable jobs and usage limits (SQLite here; PostgreSQL when configured)."""

import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.engine import make_url

from estimation_bot import database

MIGRATIONS = Path(__file__).parents[1] / "migrations"


def _sql(path: Path) -> str:
    """A migration without its own BEGIN/COMMIT (the test runs it in a transaction)."""
    return re.sub(
        r"^\s*(BEGIN|COMMIT);\s*$", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE
    )


def _enqueue(db, key="spaces/s/messages/1", email="a@example.com"):
    return db.enqueue_job(
        key,
        {"message": {"name": key}},
        requester_email=email,
        space_name="spaces/s",
        thread_name="",
    )


def test_persist_is_idempotent_and_never_overwrites_history(db):
    assert db.persist("id-1", "Project", '{"total": 8}', "api") is True
    assert db.persist("id-1", "Project", '{"total": 9}', "api") is False
    with db._sessions() as session:
        assert len(session.scalars(select(db.EstimationRecord)).all()) == 1
    assert db.load_estimate("id-1") == '{"total": 8}'


def test_a_chat_message_becomes_exactly_one_job(db):
    assert _enqueue(db) == "created"
    assert _enqueue(db) == "duplicate"
    with db._sessions() as session:
        assert len(session.scalars(select(db.EstimationJob)).all()) == 1


def test_claimed_job_is_not_claimed_twice_until_its_lease_expires(db):
    _enqueue(db)
    job = db.claim_job(120)
    assert job["attempts"] == 1 and job["state"] == "processing"
    assert db.claim_job(120) is None
    with db._sessions.begin() as session:  # the worker stopped: its lease ran out
        session.execute(
            update(db.EstimationJob).values(lease_expires_at=datetime.now(UTC) - timedelta(1))
        )
    recovered = db.claim_job(120)
    assert recovered["id"] == job["id"] and recovered["attempts"] == 2


def test_finished_jobs_drop_their_payload_and_requeued_jobs_keep_it(db):
    _enqueue(db)
    job = db.claim_job(120)
    db.finish_job(job["id"], "queued", "network")
    again = db.claim_job(120)
    assert again["payload"]["message"]["name"] == "spaces/s/messages/1"
    db.finish_job(again["id"], "completed")
    with db._sessions() as session:
        row = session.get(db.EstimationJob, job["id"])
    assert row.payload_json == "{}" and row.state == "completed" and row.completed_at


def test_job_result_saves_estimate_download_and_link_atomically(db):
    _enqueue(db)
    job = db.claim_job(120)
    download = {
        "token_hash": "h" * 64,
        "filename": "x.xlsx",
        "content": b"file",
        "size_bytes": 4,
        "requester_email": "a@example.com",
        "expires_at": datetime.now(UTC) + timedelta(days=7),
    }
    db.save_job_result(job["id"], "est-1", "Project", "{}", "google_chat_sheet", download)
    assert db.claim_job(120) is None
    assert db.load_estimate("est-1") == "{}"
    assert db.find_download("h" * 64, datetime.now(UTC))["requester_email"] == "a@example.com"
    filename, _expires = db.rotate_download_token("est-1", "n" * 64)
    assert filename == "x.xlsx"
    assert db.find_download("h" * 64, datetime.now(UTC)) is None
    assert db.read_download(db.find_download("n" * 64, datetime.now(UTC))["id"]) == b"file"


def test_daily_limits_count_accepted_requests_only(db, monkeypatch):
    monkeypatch.setattr(database.settings, "daily_user_estimate_limit", 2)
    monkeypatch.setattr(database.settings, "daily_global_estimate_limit", 3)
    assert _enqueue(db, "m1") == "created"
    assert _enqueue(db, "m1") == "duplicate"  # a redelivered event does not count
    assert _enqueue(db, "m2") == "created"
    assert _enqueue(db, "m3") == "limited"
    assert _enqueue(db, "m4", email="b@example.com") == "created"
    assert _enqueue(db, "m5", email="c@example.com") == "limited"  # global limit


def test_expired_downloads_are_deleted_and_history_is_kept(db):
    db.persist("est-1", "Project", "{}", "api")
    with db._sessions.begin() as session:
        for name, days in (("old", -1), ("new", 1)):
            session.add(
                db.WorkbookDownload(
                    id=name,
                    token_hash=name * 16,
                    estimate_id="est-1",
                    filename="x.xlsx",
                    content=b"x",
                    size_bytes=1,
                    expires_at=datetime.now(UTC) + timedelta(days=days),
                )
            )
    assert db.delete_expired_downloads(datetime.now(UTC)) == 1
    assert db.load_estimate("est-1") == "{}"


def test_postgres_migrations_jobs_and_concurrency(monkeypatch):
    """Runs only against an explicit, disposable PostgreSQL database named estimator_test."""
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to an isolated disposable PostgreSQL database")
    if make_url(url).database != "estimator_test":
        pytest.fail("TEST_DATABASE_URL must target the isolated estimator_test database")
    if database.settings.database_url and make_url(database.settings.database_url) == make_url(url):
        pytest.fail("TEST_DATABASE_URL must differ from the application database")
    engine = create_engine(url, pool_pre_ping=True)
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    with engine.begin() as connection:
        for migration in sorted(MIGRATIONS.glob("00*.sql")):
            connection.exec_driver_sql(_sql(migration))
        assert not connection.execute(
            text("SELECT to_regclass('chat_clarification_sessions')")
        ).scalar()
    with engine.begin() as connection:  # the rollback scripts apply cleanly
        connection.exec_driver_sql(_sql(MIGRATIONS / "rollback/006_down.sql"))
        connection.exec_driver_sql(_sql(MIGRATIONS / "006_drop_chat_clarifications.sql"))
    monkeypatch.setattr(database.settings, "database_url", url)
    database.initialize()  # the application's own schema check
    try:
        payload = '{"verified": true}'
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: database.persist("pg-1", "P", payload, "api"), range(8)))
        keys = [f"spaces/s/messages/{uuid4()}" for _ in range(6)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            statuses = list(pool.map(lambda k: _enqueue(database, k), keys + keys))
        assert statuses.count("created") == 6 and statuses.count("duplicate") == 6
        with ThreadPoolExecutor(max_workers=6) as pool:
            claimed = list(pool.map(lambda _: database.claim_job(120), range(8)))
        ids = [job["id"] for job in claimed if job]
        assert len(ids) == len(set(ids)) == 6  # SKIP LOCKED: no job is claimed twice
    finally:
        database.close_database()
        with engine.begin() as connection:
            connection.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
        engine.dispose()
