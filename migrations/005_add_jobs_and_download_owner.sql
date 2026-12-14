-- Additive migration: durable Chat jobs, daily usage limits, and who asked for
-- each download link (kept as a record; links themselves need no sign-in).
-- Rollback: migrations/rollback/005_down.sql
BEGIN;

CREATE TABLE IF NOT EXISTS estimation_jobs (
    id varchar(36) PRIMARY KEY,
    idempotency_key varchar(255) NOT NULL UNIQUE,
    state varchar(16) NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'processing', 'completed', 'failed')),
    attempts integer NOT NULL DEFAULT 0,
    max_attempts integer NOT NULL DEFAULT 3,
    lease_expires_at timestamptz,
    payload_json text NOT NULL DEFAULT '{}',
    requester_email varchar(320) NOT NULL DEFAULT '',
    space_name text NOT NULL DEFAULT '',
    thread_name text NOT NULL DEFAULT '',
    status_message text NOT NULL DEFAULT '',
    estimate_id varchar(36) REFERENCES estimations(id) ON DELETE RESTRICT,
    error text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz
);

CREATE INDEX IF NOT EXISTS estimation_jobs_claim_idx ON estimation_jobs (state, created_at);

CREATE TABLE IF NOT EXISTS usage_counters (
    usage_date char(10) NOT NULL,
    scope varchar(330) NOT NULL,
    request_count integer NOT NULL DEFAULT 0,
    PRIMARY KEY (usage_date, scope)
);

ALTER TABLE workbook_downloads
    ADD COLUMN IF NOT EXISTS requester_email varchar(320) NOT NULL DEFAULT '';

COMMIT;
