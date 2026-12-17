"""PostgreSQL persistence: estimation history, durable Chat jobs, usage limits, downloads.

Schema changes are applied with the SQL files in migrations/ (001-005). The
app checks the schema at startup and refuses to run against an older one.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    create_engine,
    delete,
    inspect,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from .config import settings

log = logging.getLogger(__name__)
_engine = None
_sessions = None

REQUIRED_SCHEMA = {
    "estimations": {"id", "project_name", "result_json", "channel", "delivery_status"},
    "workbook_downloads": {"token_hash", "estimate_id", "content", "expires_at", "requester_email"},
    "estimation_jobs": {"idempotency_key", "state", "attempts", "lease_expires_at", "payload_json"},
    "usage_counters": {"usage_date", "scope", "request_count"},
    "chat_spaces": {"space_name", "is_member", "discovery_enabled"},
    "space_documents": {
        "space_name",
        "source_kind",
        "source_ref",
        "status",
        "drive_version",
        "requirements_hash",
    },
}


def _now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class EstimationRecord(Base):
    """Estimation history; never deleted by the application."""

    __tablename__ = "estimations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    project_name: Mapped[str] = mapped_column(String(250))
    result_json: Mapped[str] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(String(32), default="message", nullable=False)
    delivery_status: Mapped[str] = mapped_column(String(24), default="completed", nullable=False)


class WorkbookDownload(Base):
    """A completed sheet behind an expiring link; only the token's hash is kept."""

    __tablename__ = "workbook_downloads"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    estimate_id: Mapped[str] = mapped_column(
        ForeignKey("estimations.id", ondelete="RESTRICT"), nullable=False
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    requester_email: Mapped[str] = mapped_column(String(320), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    download_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_downloaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EstimationJob(Base):
    """One Chat request, accepted durably before Chat is answered."""

    __tablename__ = "estimation_jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payload_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    requester_email: Mapped[str] = mapped_column(String(320), default="", nullable=False)
    space_name: Mapped[str] = mapped_column(Text, default="", nullable=False)
    thread_name: Mapped[str] = mapped_column(Text, default="", nullable=False)
    status_message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    estimate_id: Mapped[str | None] = mapped_column(
        ForeignKey("estimations.id", ondelete="RESTRICT")
    )
    error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UsageCounter(Base):
    __tablename__ = "usage_counters"
    usage_date: Mapped[str] = mapped_column(String(10), primary_key=True)
    scope: Mapped[str] = mapped_column(String(330), primary_key=True)
    request_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class ChatSpace(Base):
    """Registered Google Chat spaces and membership state (no credentials stored)."""

    __tablename__ = "chat_spaces"
    space_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    space_type: Mapped[str] = mapped_column(String(32), default="SPACE", nullable=False)
    is_member: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    discovery_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class SpaceDocument(Base):
    """Per-space discovered documents and their estimation state."""

    __tablename__ = "space_documents"
    space_name: Mapped[str] = mapped_column(
        ForeignKey("chat_spaces.space_name", ondelete="CASCADE"), primary_key=True
    )
    source_kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    source_ref: Mapped[str] = mapped_column(String(255), primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    message_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="discovered", nullable=False)
    active_job_id: Mapped[str | None] = mapped_column(String(36))
    estimate_id: Mapped[str | None] = mapped_column(
        ForeignKey("estimations.id", ondelete="SET NULL")
    )
    drive_version: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    requirements_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


# --------------------------------------------------------------------------- lifecycle


def initialize() -> None:
    global _engine, _sessions
    if not settings.database_url:
        log.warning("DATABASE_URL / DB_* not configured; Google Chat estimation is unavailable")
        return
    engine = create_engine(settings.database_url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        inspector = inspect(engine)
        for table, columns in REQUIRED_SCHEMA.items():
            actual = (
                {column["name"] for column in inspector.get_columns(table)}
                if inspector.has_table(table)
                else set()
            )
            if not columns <= actual:
                raise RuntimeError(
                    f"Database table '{table}' is missing or outdated; apply migrations 001-005."
                )
    except RuntimeError:
        engine.dispose()
        raise
    except Exception as exc:
        engine.dispose()
        log.error("Database connection check failed (connection details are not logged)")
        raise RuntimeError("Could not connect to the configured PostgreSQL database") from exc
    _engine, _sessions = engine, sessionmaker(engine)


def use_engine(engine) -> None:
    """Point the app at an already-created engine (tests and scripts)."""
    global _engine, _sessions
    _engine, _sessions = engine, sessionmaker(engine)


def available() -> bool:
    return _sessions is not None


def _require():
    if _sessions is None:
        raise RuntimeError("The database is not configured.")
    return _sessions


def close_database() -> None:
    global _engine, _sessions
    if _engine is not None:
        _engine.dispose()
    _engine = _sessions = None


# --------------------------------------------------------------------------- estimates


def persist(
    estimate_id: str,
    project_name: str,
    result_json: str,
    channel: str = "api",
    delivery_status: str = "completed",
) -> bool:
    """Save an estimate once; an existing record is never overwritten. True if saved."""
    if _sessions is None:
        return False
    try:
        with _sessions.begin() as session:
            if session.get(EstimationRecord, estimate_id) is not None:
                return False
            session.add(
                EstimationRecord(
                    id=estimate_id,
                    project_name=project_name[:250],
                    result_json=result_json,
                    channel=channel,
                    delivery_status=delivery_status,
                )
            )
    except IntegrityError:
        return False  # A concurrent request saved this estimate first.
    return True


# --------------------------------------------------------------------------- jobs


def _job_snapshot(job: EstimationJob) -> dict:
    return {
        "id": job.id,
        "key": job.idempotency_key,
        "state": job.state,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "payload": json.loads(job.payload_json or "{}"),
        "requester_email": job.requester_email,
        "space_name": job.space_name,
        "thread_name": job.thread_name,
        "status_message": job.status_message,
        "estimate_id": job.estimate_id,
    }


def _usage_allowed(session, email: str, now: datetime) -> bool:
    day = now.strftime("%Y-%m-%d")
    limits = (
        (f"user:{email.casefold()}", settings.daily_user_estimate_limit),
        ("global", settings.daily_global_estimate_limit),
    )
    counters = []
    for scope, limit in limits:
        counter = session.get(UsageCounter, (day, scope))
        if counter is None:
            counter = UsageCounter(usage_date=day, scope=scope, request_count=0)
            session.add(counter)
        if limit and counter.request_count >= limit:
            return False
        counters.append(counter)
    for counter in counters:
        counter.request_count += 1
    return True


def enqueue_job(
    key: str, payload: dict, *, requester_email: str, space_name: str, thread_name: str
) -> str:
    """Store a request durably. Returns 'created', 'duplicate' or 'limited'."""
    sessions = _require()
    now = _now()
    try:
        with sessions.begin() as session:
            if session.scalar(select(EstimationJob.id).where(EstimationJob.idempotency_key == key)):
                return "duplicate"
            if not _usage_allowed(session, requester_email, now):
                return "limited"
            session.add(
                EstimationJob(
                    id=str(uuid.uuid4()),
                    idempotency_key=key,
                    max_attempts=settings.job_max_attempts,
                    payload_json=json.dumps(payload, ensure_ascii=False),
                    requester_email=requester_email,
                    space_name=space_name,
                    thread_name=thread_name,
                    created_at=now,
                    updated_at=now,
                )
            )
    except IntegrityError:
        return "duplicate"  # A concurrent delivery of the same event won the insert.
    return "created"


def claim_job(lease_seconds: int) -> dict | None:
    """Claim the oldest queued job, or one whose worker stopped (expired lease)."""
    sessions = _require()
    now = _now()
    with sessions.begin() as session:
        query = (
            select(EstimationJob)
            .where(
                or_(
                    EstimationJob.state == "queued",
                    (EstimationJob.state == "processing") & (EstimationJob.lease_expires_at < now),
                )
            )
            .order_by(EstimationJob.created_at, EstimationJob.id)
            .limit(1)
        )
        if session.get_bind().dialect.name == "postgresql":
            query = query.with_for_update(skip_locked=True)
        job = session.scalar(query)
        if job is None:
            return None
        claimed = session.execute(
            update(EstimationJob)
            .where(EstimationJob.id == job.id, EstimationJob.state == job.state)
            .where(
                or_(
                    EstimationJob.lease_expires_at.is_(None),
                    EstimationJob.lease_expires_at == job.lease_expires_at,
                )
            )
            .values(
                state="processing",
                attempts=EstimationJob.attempts + 1,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                updated_at=now,
            )
        ).rowcount
        if not claimed:
            return None
        session.refresh(job)
        return _job_snapshot(job)


def renew_lease(job_id: str, lease_seconds: int) -> None:
    with _require().begin() as session:
        session.execute(
            update(EstimationJob)
            .where(EstimationJob.id == job_id, EstimationJob.state == "processing")
            .values(lease_expires_at=_now() + timedelta(seconds=lease_seconds), updated_at=_now())
        )


def set_status_message(job_id: str, message_name: str) -> None:
    with _require().begin() as session:
        session.execute(
            update(EstimationJob)
            .where(EstimationJob.id == job_id)
            .values(status_message=message_name, updated_at=_now())
        )


def finish_job(job_id: str, state: str, error: str = "") -> None:
    """Mark a job completed, failed or queued again. Finished jobs drop their payload."""
    if state not in {"completed", "failed", "queued"}:
        raise ValueError("Unsupported job state")
    values: dict = {"state": state, "error": error[:2000], "updated_at": _now()}
    if state == "queued":
        values["lease_expires_at"] = None
    else:
        values.update(payload_json="{}", completed_at=_now(), lease_expires_at=None)
    with _require().begin() as session:
        session.execute(update(EstimationJob).where(EstimationJob.id == job_id).values(**values))


def save_job_result(
    job_id: str,
    estimate_id: str,
    project_name: str,
    result_json: str,
    channel: str,
    download: dict | None,
) -> None:
    """Save the estimate (and its download) and link it to the job, atomically."""
    with _require().begin() as session:
        if session.get(EstimationRecord, estimate_id) is None:
            session.add(
                EstimationRecord(
                    id=estimate_id,
                    project_name=project_name[:250],
                    result_json=result_json,
                    channel=channel,
                    delivery_status="pending",
                )
            )
        if download is not None:
            session.add(WorkbookDownload(id=str(uuid.uuid4()), estimate_id=estimate_id, **download))
        session.execute(
            update(EstimationJob)
            .where(EstimationJob.id == job_id)
            .values(estimate_id=estimate_id, updated_at=_now())
        )


def load_estimate(estimate_id: str) -> str | None:
    with _require()() as session:
        record = session.get(EstimationRecord, estimate_id)
        return record.result_json if record is not None else None


def set_delivery_status(estimate_id: str, status: str) -> None:
    if status not in {"pending", "completed", "failed"}:
        raise ValueError("Unsupported delivery status")
    with _require().begin() as session:
        session.execute(
            update(EstimationRecord)
            .where(EstimationRecord.id == estimate_id)
            .values(delivery_status=status)
        )


# --------------------------------------------------------------------------- downloads


def rotate_download_token(estimate_id: str, new_token_hash: str) -> tuple[str, datetime] | None:
    """Give an estimate's saved file a new link (the old token is never stored)."""
    with _require().begin() as session:
        item = session.scalar(
            select(WorkbookDownload).where(WorkbookDownload.estimate_id == estimate_id)
        )
        if item is None:
            return None
        item.token_hash = new_token_hash
        return item.filename, item.expires_at


def find_download(token_hash: str, now: datetime) -> dict | None:
    """Metadata of an unexpired download (without the file)."""
    if _sessions is None:
        return None
    with _sessions() as session:
        item = session.scalar(
            select(WorkbookDownload).where(WorkbookDownload.token_hash == token_hash)
        )
        if item is None or _as_utc(item.expires_at) <= now:
            return None
        return {"id": item.id, "filename": item.filename, "requester_email": item.requester_email}


def read_download(download_id: str) -> bytes:
    """Return the file and record the download."""
    with _require().begin() as session:
        item = session.get(WorkbookDownload, download_id)
        if item is None:
            raise LookupError("download removed")
        item.download_count += 1
        item.last_downloaded_at = _now()
        return bytes(item.content)


def delete_expired_downloads(now: datetime) -> int:
    """Delete expired files only; their estimation records stay as history."""
    if _sessions is None:
        return 0
    with _sessions.begin() as session:
        result = session.execute(delete(WorkbookDownload).where(WorkbookDownload.expires_at <= now))
        return result.rowcount or 0


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- spaces


def upsert_chat_space(
    space_name: str,
    *,
    display_name: str = "",
    space_type: str = "SPACE",
    is_member: bool = True,
) -> None:
    if not space_name or _sessions is None:
        return
    now = _now()
    with _sessions.begin() as session:
        space = session.get(ChatSpace, space_name)
        if space is None:
            session.add(
                ChatSpace(
                    space_name=space_name[:128],
                    display_name=display_name[:255],
                    space_type=space_type[:32] or "SPACE",
                    is_member=is_member,
                    discovery_enabled=True,
                    added_at=now,
                    removed_at=None if is_member else now,
                    updated_at=now,
                )
            )
            return
        if display_name:
            space.display_name = display_name[:255]
        if space_type:
            space.space_type = space_type[:32]
        space.is_member = is_member
        space.removed_at = None if is_member else now
        space.updated_at = now


def mark_space_removed(space_name: str) -> None:
    if not space_name or _sessions is None:
        return
    now = _now()
    with _sessions.begin() as session:
        space = session.get(ChatSpace, space_name)
        if space is not None:
            space.is_member = False
            space.removed_at = now
            space.updated_at = now


def space_discovery_allowed(space_name: str) -> bool:
    if not space_name or _sessions is None:
        return False
    with _sessions() as session:
        space = session.get(ChatSpace, space_name)
        if space is None:
            return True
        return bool(space.is_member and space.discovery_enabled)


def _ensure_space_in_session(session, space_name: str, now: datetime) -> ChatSpace:
    space = session.get(ChatSpace, space_name)
    if space is None:
        space = ChatSpace(
            space_name=space_name[:128],
            display_name="",
            space_type="SPACE",
            is_member=True,
            discovery_enabled=True,
            added_at=now,
            updated_at=now,
        )
        session.add(space)
    return space


def record_discovered_documents(space_name: str, items: list[dict]) -> None:
    if not space_name or not items or _sessions is None:
        return
    now = _now()
    with _sessions.begin() as session:
        _ensure_space_in_session(session, space_name, now)
        for item in items:
            kind = str(item["kind"])[:16]
            ref = str(item["ref"])[:255]
            existing = session.get(SpaceDocument, (space_name, kind, ref))
            if existing is None:
                session.add(
                    SpaceDocument(
                        space_name=space_name[:128],
                        source_kind=kind,
                        source_ref=ref,
                        filename=str(item.get("name") or "document")[:255],
                        message_name=str(item.get("message_name") or "")[:255],
                        status="discovered",
                        discovered_at=now,
                        updated_at=now,
                    )
                )
            else:
                if item.get("name"):
                    existing.filename = str(item["name"])[:255]
                if item.get("message_name"):
                    existing.message_name = str(item["message_name"])[:255]


def _space_doc_dict(doc: SpaceDocument) -> dict:
    return {
        "space_name": doc.space_name,
        "source_kind": doc.source_kind,
        "source_ref": doc.source_ref,
        "filename": doc.filename,
        "message_name": doc.message_name,
        "status": doc.status,
        "active_job_id": doc.active_job_id,
        "estimate_id": doc.estimate_id,
        "drive_version": doc.drive_version,
        "requirements_hash": doc.requirements_hash,
        "updated_at": doc.updated_at,
    }


def list_space_documents_map(space_name: str) -> dict[tuple[str, str], dict]:
    if not space_name or _sessions is None:
        return {}
    with _sessions() as session:
        rows = session.scalars(
            select(SpaceDocument).where(SpaceDocument.space_name == space_name)
        ).all()
        return {(row.source_kind, row.source_ref): _space_doc_dict(row) for row in rows}


def get_space_document(space_name: str, source_kind: str, source_ref: str) -> dict | None:
    if not space_name or _sessions is None:
        return None
    with _sessions() as session:
        row = session.get(SpaceDocument, (space_name, source_kind, source_ref))
        return _space_doc_dict(row) if row is not None else None


STALE_IN_PROGRESS_SECONDS = 15 * 60


def claim_space_document_job(
    space_name: str,
    source_kind: str,
    source_ref: str,
    *,
    key: str,
    payload: dict,
    requester_email: str,
    thread_name: str,
) -> str:
    """Atomically lock a discovered space document and enqueue its estimation job.

    Returns 'created', 'in_progress', 'limited', 'not_found', or 'disabled'.
    """
    sessions = _require()
    now = _now()
    stale_cutoff = now - timedelta(seconds=STALE_IN_PROGRESS_SECONDS)
    with sessions.begin() as session:
        space = session.get(ChatSpace, space_name)
        if space is not None and (not space.is_member or not space.discovery_enabled):
            return "disabled"
        doc = session.get(SpaceDocument, (space_name, source_kind, source_ref))
        if doc is None:
            return "not_found"
        if doc.status == "in_progress":
            job = session.get(EstimationJob, doc.active_job_id) if doc.active_job_id else None
            job_active = (
                job is not None
                and job.state in {"queued", "processing"}
                and _as_utc(doc.updated_at) > stale_cutoff
            )
            if job_active:
                return "in_progress"
        if not _usage_allowed(session, requester_email, now):
            return "limited"
        job_id = str(uuid.uuid4())
        session.add(
            EstimationJob(
                id=job_id,
                idempotency_key=key,
                state="queued",
                payload_json=json.dumps(payload),
                requester_email=requester_email.casefold(),
                space_name=space_name,
                thread_name=thread_name,
            )
        )
        doc.status = "in_progress"
        doc.active_job_id = job_id
        doc.updated_at = now
        return "created"


def update_space_document_result(
    space_name: str,
    source_kind: str,
    source_ref: str,
    *,
    filename: str,
    status: str,
    estimate_id: str | None = None,
    drive_version: str = "",
    requirements_hash: str = "",
) -> None:
    if not space_name or not source_ref or _sessions is None:
        return
    now = _now()
    with _sessions.begin() as session:
        _ensure_space_in_session(session, space_name, now)
        doc = session.get(SpaceDocument, (space_name, source_kind, source_ref))
        if doc is None:
            session.add(
                SpaceDocument(
                    space_name=space_name[:128],
                    source_kind=source_kind[:16],
                    source_ref=source_ref[:255],
                    filename=filename[:255],
                    status=status,
                    active_job_id=None,
                    estimate_id=estimate_id,
                    drive_version=drive_version[:64],
                    requirements_hash=requirements_hash[:64],
                    discovered_at=now,
                    updated_at=now,
                )
            )
            return
        if filename:
            doc.filename = filename[:255]
        doc.status = status
        doc.active_job_id = None
        if estimate_id is not None:
            doc.estimate_id = estimate_id
        if drive_version:
            doc.drive_version = drive_version[:64]
        if requirements_hash:
            doc.requirements_hash = requirements_hash[:64]
        doc.updated_at = now
