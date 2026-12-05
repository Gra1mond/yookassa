BEGIN;

CREATE TABLE IF NOT EXISTS tracked_payments (
    payment_id text PRIMARY KEY,
    next_check_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS tracked_payments_next_check_idx
    ON tracked_payments (next_check_at, payment_id);

INSERT INTO tracked_payments (payment_id)
SELECT rp.payment_id FROM recovery_payments rp
WHERE rp.credited_at IS NULL
AND NOT EXISTS (
    SELECT 1 FROM payment_events e WHERE e.payment_id = rp.payment_id
)
ON CONFLICT DO NOTHING;

COMMIT;
