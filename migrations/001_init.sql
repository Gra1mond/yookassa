BEGIN;

CREATE TABLE recovery_cases (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    original_payment_id text NOT NULL UNIQUE,
    cancellation_reason text NOT NULL,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    remaining_minor bigint NOT NULL CHECK (remaining_minor >= 0 AND remaining_minor <= amount_minor),
    currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'paid', 'closed')),
    next_action text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (status <> 'paid' OR remaining_minor = 0)
);

CREATE TABLE recovery_payments (
    payment_id text PRIMARY KEY,
    case_id bigint NOT NULL REFERENCES recovery_cases(id),
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    credited_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX recovery_payments_case_idx ON recovery_payments (case_id);

CREATE TABLE payment_events (
    payment_id text NOT NULL,
    event_type text NOT NULL CHECK (event_type IN ('payment.canceled', 'payment.succeeded')),
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    cancellation_reason text,
    received_at timestamptz NOT NULL DEFAULT now(),
    applied_at timestamptz,
    PRIMARY KEY (payment_id, event_type)
);

CREATE TABLE case_messages (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id bigint NOT NULL REFERENCES recovery_cases(id),
    role text NOT NULL CHECK (role IN ('customer', 'agent', 'manager')),
    body text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX case_messages_case_idx ON case_messages (case_id, id);

CREATE TABLE payment_method_consents (
    payment_method_id text PRIMARY KEY,
    granted_at timestamptz NOT NULL,
    revoked_at timestamptz,
    CHECK (revoked_at IS NULL OR revoked_at >= granted_at)
);

CREATE TABLE retry_jobs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id bigint NOT NULL REFERENCES recovery_cases(id),
    payment_method_id text NOT NULL REFERENCES payment_method_consents(payment_method_id),
    run_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled', 'running', 'done', 'canceled', 'failed'))
);

CREATE TABLE manager_requests (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id bigint NOT NULL REFERENCES recovery_cases(id),
    operation text NOT NULL CHECK (operation IN ('retry', 'refund')),
    payment_id text NOT NULL,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    idempotency_key text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'executing', 'done', 'failed')),
    decided_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

COMMIT;
