package main

import (
	"context"
	"errors"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

var errLinkConflict = errors.New("payment cannot be linked to this case")

type recoveryCase struct {
	ID                string  `json:"id"`
	OriginalPaymentID string  `json:"original_payment_id"`
	Reason            *string `json:"cancellation_reason"`
	Amount            int64   `json:"amount_minor"`
	Remaining         int64   `json:"remaining_minor"`
	Currency          string  `json:"currency"`
	Status            string  `json:"status"`
	NextAction        *string `json:"next_action"`
	ActivePaymentID   *string `json:"active_payment_id"`
}

const activePayment = `SELECT rp.payment_id FROM recovery_payments rp
    WHERE rp.case_id = recovery_cases.id AND rp.credited_at IS NULL
    AND NOT EXISTS (
        SELECT 1 FROM payment_events e WHERE e.payment_id = rp.payment_id
        AND e.event_type = 'payment.canceled'
    ) LIMIT 1`

const caseFields = `id::text, original_payment_id, cancellation_reason, amount_minor,
    remaining_minor, currency, status,
    CASE WHEN EXISTS (` + activePayment + `) THEN NULL ELSE next_action END,
    CASE WHEN cancellation_reason IS NULL AND status = 'open' THEN original_payment_id
        ELSE (` + activePayment + `) END`

func scanCase(row pgx.Row) (recoveryCase, error) {
	var c recoveryCase
	err := row.Scan(&c.ID, &c.OriginalPaymentID, &c.Reason, &c.Amount,
		&c.Remaining, &c.Currency, &c.Status, &c.NextAction, &c.ActivePaymentID)
	return c, err
}

// A webhook and an attachment can race even when the payment has no row yet.
func withPaymentLock(ctx context.Context, db *pgxpool.Pool, id string, fn func(pgx.Tx) error) error {
	return pgx.BeginFunc(ctx, db, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended($1, 0))`, id); err != nil {
			return err
		}
		return fn(tx)
	})
}

func recordEvent(ctx context.Context, tx pgx.Tx, p payment, amount int64) error {
	_, err := tx.Exec(ctx, `INSERT INTO payment_events
		(payment_id, event_type, amount_minor, currency, cancellation_reason)
		VALUES ($1, $2, $3, $4, NULLIF($5, '')) ON CONFLICT DO NOTHING`,
		p.ID, "payment."+p.Status, amount, p.Amount.Currency, p.Cancellation.Reason)
	return err
}

func markEventApplied(ctx context.Context, tx pgx.Tx, p payment) error {
	_, err := tx.Exec(ctx, `UPDATE payment_events SET applied_at = now()
		WHERE payment_id = $1 AND event_type = $2 AND applied_at IS NULL`, p.ID, "payment."+p.Status)
	return err
}

func applyEvent(ctx context.Context, db *pgxpool.Pool, p payment, amount int64) error {
	return withPaymentLock(ctx, db, p.ID, func(tx pgx.Tx) error {
		if err := recordEvent(ctx, tx, p, amount); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `DELETE FROM tracked_payments WHERE payment_id = $1`, p.ID); err != nil {
			return err
		}
		if p.Status == "succeeded" {
			return applyStoredSuccess(ctx, tx, p.ID)
		}
		if _, err := tx.Exec(ctx, `UPDATE recovery_cases
			SET cancellation_reason = COALESCE(NULLIF($2, ''), 'unknown'),
			    next_action = CASE WHEN $2 = 'insufficient_funds' THEN 'offer_payment_link' END,
			    updated_at = now()
			WHERE original_payment_id = $1 AND cancellation_reason IS NULL AND status = 'open'
			AND amount_minor = $3 AND currency = $4`, p.ID, p.Cancellation.Reason, amount, p.Amount.Currency); err != nil {
			return err
		}
		if p.Cancellation.Reason == "insufficient_funds" {
			_, err := tx.Exec(ctx, `INSERT INTO recovery_cases
				(original_payment_id, cancellation_reason, amount_minor, remaining_minor, currency, next_action)
				SELECT $1, $2, $3, $3, $4, 'offer_payment_link'
				WHERE NOT EXISTS (SELECT 1 FROM recovery_payments WHERE payment_id = $1)
				ON CONFLICT (original_payment_id) DO NOTHING`,
				p.ID, p.Cancellation.Reason, amount, p.Amount.Currency)
			if err != nil {
				return err
			}
		}
		return markEventApplied(ctx, tx, p)
	})
}

func attachPayment(ctx context.Context, db *pgxpool.Pool, caseID int64, p payment, amount int64) error {
	return withPaymentLock(ctx, db, p.ID, func(tx pgx.Tx) error {
		var linkedCase int64
		err := tx.QueryRow(ctx, `SELECT case_id FROM recovery_payments WHERE payment_id = $1`, p.ID).Scan(&linkedCase)
		if err == nil {
			if linkedCase != caseID {
				return errLinkConflict
			}
			return applyTerminalAttachment(ctx, tx, p, amount)
		}
		if !errors.Is(err, pgx.ErrNoRows) {
			return err
		}
		c, err := scanCase(tx.QueryRow(ctx, `SELECT `+caseFields+` FROM recovery_cases WHERE id = $1 FOR UPDATE`, caseID))
		if err != nil {
			return err
		}
		if c.Status != "open" || c.Reason == nil || c.Currency != p.Amount.Currency || c.Remaining != amount || p.Status == "canceled" {
			return errLinkConflict
		}
		tag, err := tx.Exec(ctx, `INSERT INTO recovery_payments (payment_id, case_id, amount_minor, currency)
			SELECT $1, $2, $3, $4
			WHERE NOT EXISTS (SELECT 1 FROM recovery_cases WHERE original_payment_id = $1)
			AND NOT EXISTS (SELECT 1 FROM tracked_payments WHERE payment_id = $1 AND remind_after IS NOT NULL)
			AND NOT EXISTS (
				SELECT 1 FROM recovery_cases WHERE id = $2 AND EXISTS (`+activePayment+`)
			)`, p.ID, caseID, amount, p.Amount.Currency)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return errLinkConflict
		}
		return applyTerminalAttachment(ctx, tx, p, amount)
	})
}

func applyTerminalAttachment(ctx context.Context, tx pgx.Tx, p payment, amount int64) error {
	if p.Status == "succeeded" || p.Status == "canceled" {
		if err := recordEvent(ctx, tx, p, amount); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `DELETE FROM tracked_payments WHERE payment_id = $1`, p.ID); err != nil {
			return err
		}
		if p.Status == "canceled" {
			return markEventApplied(ctx, tx, p)
		}
	} else if _, err := tx.Exec(ctx, registerForPolling, p.ID); err != nil {
		return err
	}
	return applyStoredSuccess(ctx, tx, p.ID)
}

func applyStoredSuccess(ctx context.Context, tx pgx.Tx, paymentID string) error {
	p := payment{ID: paymentID, Status: "succeeded"}
	tag, err := tx.Exec(ctx, `UPDATE recovery_cases c
		SET remaining_minor = 0, status = 'paid', next_action = NULL, updated_at = now()
		FROM payment_events e
		WHERE c.original_payment_id = $1 AND c.cancellation_reason IS NULL AND c.status = 'open'
		AND e.payment_id = $1 AND e.event_type = 'payment.succeeded'
		AND e.amount_minor = c.amount_minor AND e.currency = c.currency`, paymentID)
	if err != nil {
		return err
	}
	if tag.RowsAffected() != 0 {
		return markEventApplied(ctx, tx, p)
	}
	var caseID int64
	err = tx.QueryRow(ctx, `UPDATE recovery_payments rp SET credited_at = now()
		FROM payment_events e
		WHERE rp.payment_id = $1 AND rp.credited_at IS NULL
		AND e.payment_id = rp.payment_id AND e.event_type = 'payment.succeeded'
		AND e.amount_minor = rp.amount_minor AND e.currency = rp.currency
		AND EXISTS (
			SELECT 1 FROM recovery_cases c WHERE c.id = rp.case_id AND c.status = 'open'
			AND c.remaining_minor = rp.amount_minor AND c.currency = rp.currency
		)
		RETURNING rp.case_id`, paymentID).Scan(&caseID)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil
	}
	if err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `UPDATE recovery_cases SET remaining_minor = 0, status = 'paid',
		next_action = NULL, updated_at = now() WHERE id = $1`, caseID); err != nil {
		return err
	}
	return markEventApplied(ctx, tx, p)
}
