-- Reverts migration 005. Job history and usage counters are lost; estimation
-- history and download files are kept.
BEGIN;
ALTER TABLE workbook_downloads DROP COLUMN IF EXISTS requester_email;
DROP TABLE IF EXISTS usage_counters;
DROP TABLE IF EXISTS estimation_jobs;
COMMIT;
