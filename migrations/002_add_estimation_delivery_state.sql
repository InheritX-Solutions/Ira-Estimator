-- Additive migration: preserve existing estimation rows and record their origin/delivery state.
ALTER TABLE estimations
    ADD COLUMN IF NOT EXISTS channel varchar(32) NOT NULL DEFAULT 'message';

ALTER TABLE estimations
    ADD COLUMN IF NOT EXISTS delivery_status varchar(24) NOT NULL DEFAULT 'completed';
