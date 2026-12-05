package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"time"

	"github.com/jackc/pgx/v5"
)

const registerForPolling = `INSERT INTO tracked_payments (payment_id)
    SELECT $1 WHERE NOT EXISTS (SELECT 1 FROM payment_events WHERE payment_id = $1)
    ON CONFLICT DO NOTHING`

func (a recoveryAPI) trackOriginal(ctx context.Context, id string) error {
	return withPaymentLock(ctx, a.db, id, func(tx pgx.Tx) error {
		var attached bool
		if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM recovery_payments WHERE payment_id = $1)`, id).Scan(&attached); err != nil {
			return err
		}
		if attached {
			return errLinkConflict
		}
		_, err := tx.Exec(ctx, `INSERT INTO tracked_payments (payment_id, remind_after)
			SELECT $1, now() + make_interval(mins => $2::integer)
			WHERE NOT EXISTS (SELECT 1 FROM payment_events WHERE payment_id = $1)
			ON CONFLICT (payment_id) DO UPDATE
			SET remind_after = EXCLUDED.remind_after WHERE tracked_payments.remind_after IS NULL`, id, a.reminderMinutes)
		return err
	})
}

func (a recoveryAPI) simulate(ctx context.Context, out io.Writer) error {
	p, err := a.payments.createTestPayment(ctx)
	if err != nil {
		return fmt.Errorf("create test payment: %w", err)
	}
	if !p.Test || !paymentIDPattern.MatchString(p.ID) || p.Status != "pending" || p.Confirmation.URL == "" {
		return errors.New("YooKassa did not return a pending test payment with a confirmation link")
	}
	if err := a.trackOriginal(ctx, p.ID); err != nil {
		return fmt.Errorf("test payment %s was created, but polling could not be registered: %w", p.ID, err)
	}
	return json.NewEncoder(out).Encode(map[string]string{
		"payment_id": p.ID, "confirmation_url": p.Confirmation.URL,
	})
}

func (a recoveryAPI) runPoller(ctx context.Context) {
	if a.payments.shopID == "" || a.payments.key == "" {
		return
	}
	ticker := time.NewTicker(5 * time.Second)
	defer ticker.Stop()
	for {
		pollCtx, cancel := context.WithTimeout(ctx, 45*time.Second)
		err := a.pollPayments(pollCtx)
		cancel()
		if err != nil && ctx.Err() == nil {
			log.Print("payment polling: ", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (a recoveryAPI) pollPayments(ctx context.Context) error {
	rows, err := a.db.Query(ctx, `WITH due AS (
		SELECT payment_id FROM tracked_payments WHERE next_check_at <= now()
		ORDER BY next_check_at, payment_id LIMIT 5 FOR UPDATE SKIP LOCKED
	)
	UPDATE tracked_payments p SET next_check_at = now() + interval '15 seconds'
	FROM due WHERE p.payment_id = due.payment_id RETURNING p.payment_id`)
	if err != nil {
		return err
	}
	ids, err := pgx.CollectRows(rows, pgx.RowTo[string])
	if err != nil {
		return err
	}
	var pollErr error
	for _, id := range ids {
		if err := a.pollPayment(ctx, id); err != nil {
			pollErr = errors.Join(pollErr, fmt.Errorf("payment %s: %w", id, err))
		}
	}
	return pollErr
}

func (a recoveryAPI) pollPayment(ctx context.Context, id string) error {
	p, err := a.payments.get(ctx, id)
	if err != nil {
		return err
	}
	if p.Status != "pending" && p.Status != "canceled" && p.Status != "succeeded" {
		return nil
	}
	amount, err := p.minorUnits()
	if err != nil {
		return err
	}
	if p.Status == "pending" {
		return withPaymentLock(ctx, a.db, id, func(tx pgx.Tx) error {
			_, err := tx.Exec(ctx, `INSERT INTO recovery_cases
				(original_payment_id, amount_minor, remaining_minor, currency, next_action)
				SELECT $1, $2, $2, $3, 'remind_existing_link'
				WHERE EXISTS (SELECT 1 FROM tracked_payments WHERE payment_id = $1 AND remind_after <= now())
				ON CONFLICT (original_payment_id) DO NOTHING`, id, amount, p.Amount.Currency)
			return err
		})
	}
	return applyEvent(ctx, a.db, p, amount)
}
