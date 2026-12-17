-- Additive migration: space membership and per-space document discovery/estimation tracking.
CREATE TABLE IF NOT EXISTS chat_spaces (
    space_name varchar(128) PRIMARY KEY,
    display_name varchar(255) NOT NULL DEFAULT '',
    space_type varchar(32) NOT NULL DEFAULT 'SPACE',
    is_member boolean NOT NULL DEFAULT true,
    discovery_enabled boolean NOT NULL DEFAULT true,
    added_at timestamptz NOT NULL DEFAULT now(),
    removed_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS space_documents (
    space_name varchar(128) NOT NULL REFERENCES chat_spaces(space_name) ON DELETE CASCADE,
    source_kind varchar(16) NOT NULL,
    source_ref varchar(255) NOT NULL,
    filename varchar(255) NOT NULL,
    message_name varchar(255) NOT NULL DEFAULT '',
    status varchar(16) NOT NULL DEFAULT 'discovered',
    active_job_id varchar(36),
    estimate_id varchar(36) REFERENCES estimations(id) ON DELETE SET NULL,
    drive_version varchar(64) NOT NULL DEFAULT '',
    requirements_hash char(64) NOT NULL DEFAULT '',
    discovered_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (space_name, source_kind, source_ref)
);

CREATE INDEX IF NOT EXISTS space_documents_status_idx
    ON space_documents (space_name, status, updated_at DESC);
