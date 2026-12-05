BEGIN;

ALTER TABLE tracked_payments ADD COLUMN IF NOT EXISTS remind_after timestamptz;
ALTER TABLE recovery_cases ALTER COLUMN cancellation_reason DROP NOT NULL;

COMMIT;
