import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    delete,
    inspect,
    select,
    text,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from .config import settings

log = logging.getLogger(__name__)
_engine = None
_sessions = None
_clarifications_enabled = False
_downloads_enabled = False


class Base(DeclarativeBase):
    pass


class EstimationRecord(Base):
    __tablename__ = "estimations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    project_name: Mapped[str] = mapped_column(String(250))
    result_json: Mapped[str] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(String(32), default="message", nullable=False)
    delivery_status: Mapped[str] = mapped_column(String(24), default="completed", nullable=False)


class ChatClarificationSession(Base):
    __tablename__ = "chat_clarification_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    original_estimate_id: Mapped[str] = mapped_column(
        ForeignKey("estimations.id", ondelete="RESTRICT"), nullable=False
    )
    latest_estimate_id: Mapped[str] = mapped_column(
        ForeignKey("estimations.id", ondelete="RESTRICT"), nullable=False
    )
    space_name: Mapped[str] = mapped_column(Text, nullable=False)
    thread_name: Mapped[str] = mapped_column(Text, default="", nullable=False)
    message_name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    requester_name: Mapped[str] = mapped_column(Text, nullable=False)
    requester_email: Mapped[str] = mapped_column(String(320), default="", nullable=False)
    source_text: Mapped[str] = mapped_column(Text, nullable=False)
    scope_json: Mapped[str] = mapped_column(Text, nullable=False)
    questions_json: Mapped[str] = mapped_column(Text, nullable=False)
    answers_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    pending_scope_json: Mapped[str | None] = mapped_column(Text)
    pending_answers_json: Mapped[str | None] = mapped_column(Text)
    pending_event_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(24), default="awaiting_answers", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    revision_number: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class ChatEstimateRevision(Base):
    __tablename__ = "chat_estimate_revisions"
    __table_args__ = (UniqueConstraint("session_id", "revision_number"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("chat_clarification_sessions.id", ondelete="RESTRICT"), nullable=False
    )
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False)
    estimate_id: Mapped[str] = mapped_column(
        ForeignKey("estimations.id", ondelete="RESTRICT"), nullable=False
    )
    scope_json: Mapped[str] = mapped_column(Text, nullable=False)
    questions_json: Mapped[str] = mapped_column(Text, nullable=False)
    answers_json: Mapped[str] = mapped_column(Text, nullable=False)
    effort_changed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class ChatClarificationSubmission(Base):
    __tablename__ = "chat_clarification_submissions"
    event_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("chat_clarification_sessions.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class WorkbookDownload(Base):
    """A completed workbook offered through an expiring link; only the token hash is kept."""

    __tablename__ = "workbook_downloads"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    estimate_id: Mapped[str] = mapped_column(
        ForeignKey("estimations.id", ondelete="RESTRICT"), nullable=False
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    download_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_downloaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def initialize() -> None:
    global _engine, _sessions, _clarifications_enabled, _downloads_enabled
    if not settings.database_url:
        log.info("Database not configured; persistence disabled")
        return
    _engine = create_engine(settings.database_url, pool_pre_ping=True)
    _sessions = sessionmaker(_engine)
    try:
        with _engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        if not inspect(_engine).has_table("estimations"):
            raise RuntimeError(
                "Database is reachable, but the estimations migration has not been applied"
            )
        required = {
            "id",
            "created_at",
            "project_name",
            "result_json",
            "channel",
            "delivery_status",
        }
        actual = {column["name"] for column in inspect(_engine).get_columns("estimations")}
        if not required.issubset(actual):
            raise RuntimeError("The estimations table does not match the required migration schema")
        clarification_tables = (
            "chat_clarification_sessions",
            "chat_estimate_revisions",
            "chat_clarification_submissions",
        )
        _clarifications_enabled = all(
            inspect(_engine).has_table(table_name) for table_name in clarification_tables
        )
        if not _clarifications_enabled:
            log.warning("Chat clarification workflow is disabled until migration 003 is applied")
        _downloads_enabled = inspect(_engine).has_table("workbook_downloads")
        if not _downloads_enabled:
            log.warning("Workbook download links are disabled until migration 004 is applied")
    except Exception as exc:
        _engine.dispose()
        _engine = None
        _sessions = None
        if isinstance(exc, RuntimeError):
            raise
        log.error(
            "Database connection check failed (credentials and connection details are not logged)"
        )
        raise RuntimeError("Could not connect to the configured PostgreSQL database") from exc


def persist(
    estimate_id: str,
    project_name: str,
    result_json: str,
    channel: str = "message",
    delivery_status: str = "completed",
) -> None:
    if not settings.database_url:
        return
    if _sessions is None:
        raise RuntimeError("Database was not initialized")
    try:
        with _sessions.begin() as session:
            existing = session.get(EstimationRecord, estimate_id)
            if existing is not None:
                if existing.project_name == project_name and existing.result_json == result_json:
                    if existing.channel != channel:
                        raise RuntimeError(
                            "Idempotency key was already used by a different channel"
                        )
                    return
                raise RuntimeError(
                    "Idempotency key was already used for a different estimate result"
                )
            session.add(
                EstimationRecord(
                    id=estimate_id,
                    project_name=project_name,
                    result_json=result_json,
                    channel=channel,
                    delivery_status=delivery_status,
                )
            )
    except IntegrityError:
        # A concurrent request may have committed the same idempotent record.
        with _sessions() as session:
            existing = session.get(EstimationRecord, estimate_id)
            if (
                existing is not None
                and existing.project_name == project_name
                and existing.result_json == result_json
                and existing.channel == channel
            ):
                return
        raise RuntimeError("Concurrent estimate persistence conflicted with a different result")


def update_delivery_status(estimate_id: str, delivery_status: str) -> None:
    if delivery_status not in {"pending", "completed", "failed"}:
        raise ValueError("Unsupported estimate delivery status")
    if not settings.database_url:
        return
    if _sessions is None:
        raise RuntimeError("Database was not initialized")
    with _sessions.begin() as session:
        record = session.get(EstimationRecord, estimate_id)
        if record is None:
            raise RuntimeError("Cannot update delivery status for a missing estimate record")
        record.delivery_status = delivery_status


def create_clarification_session(
    *,
    session_id: str,
    estimate_id: str,
    space_name: str,
    thread_name: str,
    message_name: str,
    requester_name: str,
    requester_email: str,
    source_text: str,
    scope_json: str,
    questions: list[str],
) -> list[dict[str, str | bool]]:
    """Save durable context and immutable initial snapshot for a Chat estimate."""
    if not settings.database_url or _sessions is None or not _clarifications_enabled:
        return []
    now = datetime.now(UTC)
    question_items = [
        {"id": f"q{index + 1}", "text": str(question), "resolved": False}
        for index, question in enumerate(questions)
    ]
    with _sessions.begin() as session:
        if session.get(EstimationRecord, estimate_id) is None:
            raise RuntimeError("Cannot create a clarification session for a missing estimate")
        existing = session.get(ChatClarificationSession, session_id)
        if existing is not None:
            if (
                existing.original_estimate_id != estimate_id
                or existing.space_name != space_name
                or existing.message_name != message_name
                or existing.requester_name != requester_name
            ):
                raise RuntimeError("Clarification session identity was reused for another request")
            return json.loads(existing.questions_json)
        session.add(
            ChatClarificationSession(
                id=session_id,
                original_estimate_id=estimate_id,
                latest_estimate_id=estimate_id,
                space_name=space_name,
                thread_name=thread_name,
                message_name=message_name,
                requester_name=requester_name,
                requester_email=requester_email,
                source_text=source_text,
                scope_json=scope_json,
                questions_json=json.dumps(question_items, ensure_ascii=False),
                answers_json="{}",
                status="awaiting_answers",
                version=0,
                revision_number=0,
                expires_at=now + timedelta(days=30),
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            ChatEstimateRevision(
                session_id=session_id,
                revision_number=0,
                estimate_id=estimate_id,
                scope_json=scope_json,
                questions_json=json.dumps(question_items, ensure_ascii=False),
                answers_json="{}",
                effort_changed=False,
                created_at=now,
            )
        )
    return question_items


def load_clarification_session(session_id: str) -> dict | None:
    """Load a session for a trusted internal worker; never expose through an API route."""
    if _sessions is None or not _clarifications_enabled:
        return None
    with _sessions() as session:
        item = session.get(ChatClarificationSession, session_id)
        return _clarification_snapshot(item) if item is not None else None


def prepare_clarification_dialog(
    session_id: str, *, space_name: str, requester_name: str
) -> tuple[str, dict | None]:
    """Authorize a dialog and recover a worker interrupted beyond its lease."""
    if _sessions is None or not _clarifications_enabled:
        return "unavailable", None
    now = datetime.now(UTC)
    with _sessions.begin() as session:
        item = session.execute(
            select(ChatClarificationSession)
            .where(ChatClarificationSession.id == session_id)
            .with_for_update()
        ).scalar_one_or_none()
        if item is None or item.space_name != space_name or item.requester_name != requester_name:
            return "unauthorized_or_expired", None
        if _expired(item.expires_at, now):
            return "expired", None
        if item.status == "processing":
            started = item.processing_started_at
            if started is not None and started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            if started is not None and now - started < timedelta(minutes=5):
                return "processing", _clarification_snapshot(item)
            if item.pending_scope_json:
                return "recoverable", _clarification_snapshot(item)
            if item.pending_answers_json:
                saved = json.loads(item.answers_json)
                saved.update(json.loads(item.pending_answers_json))
                item.answers_json = json.dumps(saved, ensure_ascii=False)
            item.pending_answers_json = None
            item.pending_event_hash = None
            item.status = "awaiting_answers"
            item.processing_started_at = None
            item.version += 1
            item.updated_at = now
        if item.status == "delivery_pending":
            return "delivery_pending", _clarification_snapshot(item)
        if item.status != "awaiting_answers":
            return "inactive", _clarification_snapshot(item)
        return "ready", _clarification_snapshot(item)


def get_estimate_result(estimate_id: str) -> str | None:
    if _sessions is None or not _clarifications_enabled:
        return None
    with _sessions() as session:
        record = session.get(EstimationRecord, estimate_id)
        return record.result_json if record is not None else None


def _clarification_snapshot(item: ChatClarificationSession) -> dict:
    questions = json.loads(item.questions_json)
    answers = json.loads(item.answers_json)
    return {
        "id": item.id,
        "original_estimate_id": item.original_estimate_id,
        "latest_estimate_id": item.latest_estimate_id,
        "space_name": item.space_name,
        "thread_name": item.thread_name,
        "message_name": item.message_name,
        "requester_name": item.requester_name,
        "requester_email": item.requester_email,
        "source_text": item.source_text,
        "scope_json": item.scope_json,
        "questions": questions,
        "pending_questions": [
            question for question in questions if not question.get("resolved", False)
        ],
        "answers": answers,
        "pending_scope_json": item.pending_scope_json,
        "pending_answers_json": item.pending_answers_json,
        "pending_event_hash": item.pending_event_hash,
        "status": item.status,
        "version": item.version,
        "revision_number": item.revision_number,
        "processing_started_at": item.processing_started_at,
    }


def _expired(expires_at: datetime, now: datetime) -> bool:
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at <= now


def claim_clarification_submission(
    *,
    session_id: str,
    space_name: str,
    message_name: str,
    requester_name: str,
    expected_version: int,
    answers: dict[str, str],
    event_identity: str,
) -> tuple[str, dict | None]:
    """Atomically claim one submission; repeated or concurrent events do not run twice."""
    if _sessions is None or not _clarifications_enabled:
        return "unavailable", None
    event_hash = hashlib.sha256(event_identity.encode("utf-8")).hexdigest()
    now = datetime.now(UTC)
    with _sessions.begin() as session:
        item = session.execute(
            select(ChatClarificationSession)
            .where(ChatClarificationSession.id == session_id)
            .with_for_update()
        ).scalar_one_or_none()
        if (
            item is None
            or item.space_name != space_name
            or item.message_name != message_name
            or item.requester_name != requester_name
            or _expired(item.expires_at, now)
        ):
            return "unauthorized_or_expired", None
        if session.get(ChatClarificationSubmission, event_hash) is not None:
            return "duplicate", _clarification_snapshot(item)
        if item.version != expected_version:
            return "stale", _clarification_snapshot(item)
        allowed_answers = {
            str(question["id"])
            for question in json.loads(item.questions_json)
            if not question.get("resolved", False)
        }
        if set(answers) - allowed_answers:
            return "invalid_answers", _clarification_snapshot(item)
        if item.status == "processing":
            started = item.processing_started_at
            if started is not None and started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            if started is not None and now - started < timedelta(minutes=5):
                return "processing", _clarification_snapshot(item)
            if item.pending_scope_json:
                return "recoverable", _clarification_snapshot(item)
            # The process may have stopped before saving a provider response. A retry
            # can repeat that request, but all further retries remain user-triggered.
        if item.status not in {"awaiting_answers", "processing"}:
            return "inactive", _clarification_snapshot(item)
        if not any(value.strip() for value in answers.values()):
            return "empty", _clarification_snapshot(item)
        session.add(ChatClarificationSubmission(event_hash=event_hash, session_id=session_id))
        item.pending_answers_json = json.dumps(answers, ensure_ascii=False)
        item.pending_event_hash = event_hash
        item.pending_scope_json = None
        item.status = "processing"
        item.version += 1
        item.processing_started_at = now
        item.updated_at = now
        return "claimed", _clarification_snapshot(item)


def save_clarification_analysis(session_id: str, event_hash: str, scope_json: str) -> bool:
    if _sessions is None or not _clarifications_enabled:
        return False
    with _sessions.begin() as session:
        item = session.execute(
            select(ChatClarificationSession)
            .where(ChatClarificationSession.id == session_id)
            .with_for_update()
        ).scalar_one_or_none()
        if item is None or item.status != "processing" or item.pending_event_hash != event_hash:
            return False
        item.pending_scope_json = scope_json
        item.updated_at = datetime.now(UTC)
        return True


def load_pending_clarification(session_id: str, event_hash: str) -> dict | None:
    if _sessions is None or not _clarifications_enabled:
        return None
    with _sessions() as session:
        item = session.get(ChatClarificationSession, session_id)
        if item is None or item.status != "processing" or item.pending_event_hash != event_hash:
            return None
        return _clarification_snapshot(item)


def complete_clarification_submission(
    *,
    session_id: str,
    event_hash: str,
    estimate_id: str,
    estimate_json: str,
    scope_json: str,
    question_items: list[dict[str, str | bool]],
    answers: dict[str, str],
    effort_changed: bool,
) -> str:
    """Commit estimate history and session state in one transaction."""
    if _sessions is None or not _clarifications_enabled:
        raise RuntimeError("Database is required for clarification updates")
    now = datetime.now(UTC)
    with _sessions.begin() as session:
        item = session.execute(
            select(ChatClarificationSession)
            .where(ChatClarificationSession.id == session_id)
            .with_for_update()
        ).scalar_one_or_none()
        if item is None or item.status != "processing" or item.pending_event_hash != event_hash:
            raise RuntimeError("Clarification submission is no longer current")
        previous_estimate_id = item.latest_estimate_id
        if estimate_id != previous_estimate_id:
            result = json.loads(estimate_json)
            session.add(
                EstimationRecord(
                    id=estimate_id,
                    project_name=result["project_name"],
                    result_json=estimate_json,
                    channel="google_chat_message",
                    delivery_status="pending",
                )
            )
        next_revision = item.revision_number + 1
        session.add(
            ChatEstimateRevision(
                session_id=session_id,
                revision_number=next_revision,
                estimate_id=estimate_id,
                scope_json=scope_json,
                questions_json=json.dumps(question_items, ensure_ascii=False),
                answers_json=json.dumps(answers, ensure_ascii=False),
                effort_changed=effort_changed,
                created_at=now,
            )
        )
        item.latest_estimate_id = estimate_id
        item.scope_json = scope_json
        item.questions_json = json.dumps(question_items, ensure_ascii=False)
        item.answers_json = json.dumps(answers, ensure_ascii=False)
        item.source_text = (
            ""
            if all(question.get("resolved", False) for question in question_items)
            else item.source_text
        )
        item.revision_number = next_revision
        item.pending_scope_json = None
        item.pending_answers_json = None
        item.status = "delivery_pending"
        item.updated_at = now
        return previous_estimate_id


def finish_clarification_delivery(session_id: str, *, has_questions: bool) -> None:
    if _sessions is None or not _clarifications_enabled:
        return
    with _sessions.begin() as session:
        item = session.execute(
            select(ChatClarificationSession)
            .where(ChatClarificationSession.id == session_id)
            .with_for_update()
        ).scalar_one_or_none()
        if item is None or item.status != "delivery_pending":
            return
        item.status = "awaiting_answers" if has_questions else "completed"
        item.pending_event_hash = None
        item.processing_started_at = None
        item.updated_at = datetime.now(UTC)


def fail_clarification_submission(session_id: str, event_hash: str) -> None:
    if _sessions is None or not _clarifications_enabled:
        return
    with _sessions.begin() as session:
        item = session.execute(
            select(ChatClarificationSession)
            .where(ChatClarificationSession.id == session_id)
            .with_for_update()
        ).scalar_one_or_none()
        if (
            item is not None
            and item.status == "processing"
            and item.pending_event_hash == event_hash
        ):
            submission = session.get(ChatClarificationSubmission, event_hash)
            if submission is not None:
                session.delete(submission)
            if item.pending_answers_json:
                saved = json.loads(item.answers_json)
                saved.update(json.loads(item.pending_answers_json))
                item.answers_json = json.dumps(saved, ensure_ascii=False)
            item.pending_scope_json = None
            item.pending_answers_json = None
            item.pending_event_hash = None
            item.status = "awaiting_answers"
            item.processing_started_at = None
            item.updated_at = datetime.now(UTC)


def downloads_enabled() -> bool:
    return _sessions is not None and _downloads_enabled


def save_workbook_download(
    download_id: str,
    token_hash: str,
    estimate_id: str,
    filename: str,
    content: bytes,
    expires_at: datetime,
) -> None:
    if not downloads_enabled():
        raise RuntimeError("Workbook download links require migration 004")
    with _sessions.begin() as session:
        session.add(
            WorkbookDownload(
                id=download_id,
                token_hash=token_hash,
                estimate_id=estimate_id,
                filename=filename,
                content=content,
                size_bytes=len(content),
                expires_at=expires_at,
            )
        )


def load_workbook_download(token_hash: str, now: datetime) -> tuple[str, bytes] | None:
    """Return an unexpired file and record the download; expired links return None."""
    if not downloads_enabled():
        return None
    with _sessions.begin() as session:
        item = session.scalar(
            select(WorkbookDownload).where(WorkbookDownload.token_hash == token_hash)
        )
        if item is None or _expired(item.expires_at, now):
            return None
        item.download_count += 1
        item.last_downloaded_at = now
        return item.filename, bytes(item.content)


def delete_expired_downloads(now: datetime) -> int:
    """Delete expired files only; their estimation records are kept as history."""
    if not downloads_enabled():
        return 0
    with _sessions.begin() as session:
        result = session.execute(delete(WorkbookDownload).where(WorkbookDownload.expires_at <= now))
        return result.rowcount or 0


def close_database() -> None:
    """Dispose the configured pool during application shutdown."""
    global _engine, _sessions, _clarifications_enabled, _downloads_enabled
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _sessions = None
    _clarifications_enabled = False
    _downloads_enabled = False
