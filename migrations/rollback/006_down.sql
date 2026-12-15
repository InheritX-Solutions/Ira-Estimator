-- Recreates the migration 003 tables (rollback of 006). Restore their rows from the pre-006 backup.
CREATE TABLE IF NOT EXISTS chat_clarification_sessions (
    id varchar(36) PRIMARY KEY,
    original_estimate_id varchar(36) NOT NULL REFERENCES estimations(id) ON DELETE RESTRICT,
    latest_estimate_id varchar(36) NOT NULL REFERENCES estimations(id) ON DELETE RESTRICT,
    space_name text NOT NULL,
    thread_name text NOT NULL DEFAULT '',
    message_name text NOT NULL UNIQUE,
    requester_name text NOT NULL,
    requester_email varchar(320) NOT NULL DEFAULT '',
    source_text text NOT NULL,
    scope_json text NOT NULL,
    questions_json text NOT NULL,
    answers_json text NOT NULL DEFAULT '{}',
    pending_scope_json text,
    pending_answers_json text,
    pending_event_hash varchar(64) UNIQUE,
    status varchar(24) NOT NULL DEFAULT 'awaiting_answers'
        CHECK (status IN ('awaiting_answers', 'processing', 'delivery_pending', 'completed')),
    version integer NOT NULL DEFAULT 0,
    revision_number integer NOT NULL DEFAULT 0,
    processing_started_at timestamptz,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_chat_clarification_expiry
    ON chat_clarification_sessions (expires_at);

CREATE TABLE IF NOT EXISTS chat_estimate_revisions (
    id bigserial PRIMARY KEY,
    session_id varchar(36) NOT NULL
        REFERENCES chat_clarification_sessions(id) ON DELETE RESTRICT,
    revision_number integer NOT NULL,
    estimate_id varchar(36) NOT NULL REFERENCES estimations(id) ON DELETE RESTRICT,
    scope_json text NOT NULL,
    questions_json text NOT NULL,
    answers_json text NOT NULL,
    effort_changed boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (session_id, revision_number)
);

CREATE TABLE IF NOT EXISTS chat_clarification_submissions (
    event_hash varchar(64) PRIMARY KEY,
    session_id varchar(36) NOT NULL
        REFERENCES chat_clarification_sessions(id) ON DELETE RESTRICT,
    created_at timestamptz NOT NULL DEFAULT now()
);
