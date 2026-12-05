package main

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"testing"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

func TestPendingOriginal(t *testing.T) {
	dsn := os.Getenv("RECOVERY_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("requires a disposable PostgreSQL database with migrations applied")
	}
	ctx := context.Background()
	db, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	for i, terminal := range []string{"succeeded", "canceled"} {
		t.Run(terminal, func(t *testing.T) {
			id := fmt.Sprintf("00000000-0000-0000-0001-%012d", i+1)
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				fmt.Fprintf(w, `{"id":%q,"status":"pending","amount":{"value":"10.00","currency":"RUB"}}`, id)
			}))
			defer upstream.Close()
			api := recoveryAPI{db: db, reminderMinutes: 15,
				payments: paymentClient{baseURL: upstream.URL, client: upstream.Client(), shopID: "shop", key: "test_key"}}
			if err := api.trackOriginal(ctx, id); err != nil {
				t.Fatal(err)
			}
			read := func() (recoveryCase, error) {
				return scanCase(db.QueryRow(ctx, `SELECT `+caseFields+` FROM recovery_cases WHERE original_payment_id=$1`, id))
			}
			if err := api.pollPayment(ctx, id); err != nil {
				t.Fatal(err)
			}
			if _, err := read(); !errors.Is(err, pgx.ErrNoRows) {
				t.Fatalf("before the threshold, want no case, got %v", err)
			}
			if _, err := db.Exec(ctx, `UPDATE tracked_payments SET remind_after = now() WHERE payment_id=$1`, id); err != nil {
				t.Fatal(err)
			}
			if err := api.trackOriginal(ctx, id); err != nil {
				t.Fatal(err)
			}
			for range 2 {
				if err := api.pollPayment(ctx, id); err != nil {
					t.Fatal(err)
				}
			}
			c, err := read()
			if err != nil || c.Reason != nil || c.NextAction == nil || *c.NextAction != "remind_existing_link" ||
				c.ActivePaymentID == nil || *c.ActivePaymentID != id {
				t.Fatalf("unexpected pending case: %+v, %v", c, err)
			}
			caseID, err := strconv.ParseInt(c.ID, 10, 64)
			if err != nil {
				t.Fatal(err)
			}
			replacement := payment{ID: id + "-replacement", Status: "pending"}
			replacement.Amount.Currency = "RUB"
			if err := attachPayment(ctx, db, caseID, replacement, 1000); !errors.Is(err, errLinkConflict) {
				t.Fatalf("want conflicting replacement while original is pending, got %v", err)
			}
			original := payment{ID: id, Status: terminal}
			original.Amount.Currency = "RUB"
			if terminal == "canceled" {
				original.Cancellation.Reason = "insufficient_funds"
			}
			for range 2 {
				if err := applyEvent(ctx, db, original, 1000); err != nil {
					t.Fatal(err)
				}
			}
			finished, err := read()
			if err != nil || finished.ID != c.ID || finished.ActivePaymentID != nil {
				t.Fatalf("unexpected final case: %+v, %v", finished, err)
			}
			if terminal == "succeeded" {
				if finished.Status != "paid" || finished.Remaining != 0 || finished.NextAction != nil {
					t.Fatalf("original payment did not close case: %+v", finished)
				}
			} else {
				if finished.Reason == nil || *finished.Reason != "insufficient_funds" ||
					finished.NextAction == nil || *finished.NextAction != "offer_payment_link" {
					t.Fatalf("case did not gain confirmed reason: %+v", finished)
				}
				replacement.Status = "succeeded"
				if err := attachPayment(ctx, db, caseID, replacement, 1000); err != nil {
					t.Fatalf("want replacement accepted after confirmed cancellation, got %v", err)
				}
			}
		})
	}
}
