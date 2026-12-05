BEGIN;

-- Попытку можно снять с кейса, пока она не оплачена (покупатель выбрал оплату частями вместо полной суммы).
ALTER TABLE recovery_payments ADD COLUMN IF NOT EXISTS superseded_at timestamptz;
-- Если снятую попытку всё же оплатили сверх остатка, излишек фиксируется для возврата менеджером.
ALTER TABLE recovery_cases ADD COLUMN IF NOT EXISTS overpaid_minor bigint NOT NULL DEFAULT 0;

COMMIT;
