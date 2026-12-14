-- Additive migration: completed Excel files offered through expiring download links.
-- The application deletes expired rows automatically. Estimation history in the
-- estimations table is never modified or deleted by that cleanup.
CREATE TABLE IF NOT EXISTS workbook_downloads (
    id varchar(36) PRIMARY KEY,
    token_hash char(64) NOT NULL UNIQUE,
    estimate_id varchar(36) NOT NULL REFERENCES estimations(id) ON DELETE RESTRICT,
    filename varchar(255) NOT NULL,
    content bytea NOT NULL,
    size_bytes integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    download_count integer NOT NULL DEFAULT 0,
    last_downloaded_at timestamptz
);

CREATE INDEX IF NOT EXISTS workbook_downloads_expires_at_idx ON workbook_downloads (expires_at);
