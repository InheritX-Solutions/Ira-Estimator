-- Removes the retired Chat clarification / revision workflow (migration 003).
-- Estimation history (the estimations table) is not touched. Take a backup
-- first (pg_dump); to undo, run migrations/rollback/006_down.sql and restore
-- these three tables' rows from that backup with pg_restore --data-only -t ...
BEGIN;
DROP TABLE IF EXISTS chat_clarification_submissions;
DROP TABLE IF EXISTS chat_estimate_revisions;
DROP TABLE IF EXISTS chat_clarification_sessions;
COMMIT;
