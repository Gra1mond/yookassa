package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

// Оплата частями: каждая часть уменьшает остаток один раз, случай закрывается на последней.
func TestPartialPayments(t *testing.T) {
	dsn := os.Getenv("RECOVERY_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("set RECOVERY_TEST_DATABASE_URL to a disposable database with migrations applied")
	}
	ctx := context.Background()
	db, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()

	stamp := time.Now().UnixNano() % 1_000_000_000_000
	id := func(n int) string { return fmt.Sprintf("00000000-0000-0000-%04d-%012d", n, stamp) }
	original, part1, part2, tooBig := id(1), id(2), id(3), id(4)
	amounts := map[string]string{part1: "495.00", part2: "495.00", tooBig: "495.01"}
	var mu sync.Mutex
	status := map[string]string{part1: "pending", part2: "pending", tooBig: "pending"}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		pid := strings.TrimPrefix(r.URL.Path, "/payments/")
		mu.Lock()
		st, ok := status[pid]
		mu.Unlock()
		if !ok {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		fmt.Fprintf(w, `{"id":%q,"status":%q,"amount":{"value":%q,"currency":"RUB"}}`, pid, st, amounts[pid])
	}))
	defer upstream.Close()

	var caseID int64
	if err := db.QueryRow(ctx, `INSERT INTO recovery_cases
		(original_payment_id, cancellation_reason, amount_minor, remaining_minor, currency, next_action)
		VALUES ($1, 'insufficient_funds', 99000, 99000, 'RUB', 'offer_payment_link') RETURNING id`, original).Scan(&caseID); err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	api := recoveryAPI{db: db, token: "internal", reminderMinutes: 15,
		payments: paymentClient{baseURL: upstream.URL, client: upstream.Client(), shopID: "shop", key: "test_key"}}
	api.register(mux)
	call := func(method, path, body string, want int) *httptest.ResponseRecorder {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		if strings.HasPrefix(path, "/internal/") {
			req.Header.Set("Authorization", "Bearer internal")
		}
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req)
		if rec.Code != want {
			t.Fatalf("%s %s: status %d, want %d: %s", method, path, rec.Code, want, rec.Body)
		}
		return rec
	}
	path := fmt.Sprintf("/internal/cases/%d", caseID)
	get := func() recoveryCase {
		t.Helper()
		var c recoveryCase
		if err := json.Unmarshal(call("GET", path, "", 200).Body.Bytes(), &c); err != nil {
			t.Fatal(err)
		}
		return c
	}
	pay := func(pid string) {
		mu.Lock()
		status[pid] = "succeeded"
		mu.Unlock()
		call("POST", "/webhooks/yookassa", fmt.Sprintf(`{"type":"notification","event":"payment.succeeded","object":{"id":%q}}`, pid), 200)
	}

	call("PUT", path+"/payments/"+part1, "", 204)
	if c := get(); c.ActivePaymentID == nil || *c.ActivePaymentID != part1 {
		t.Fatalf("first part is not active: %+v", c)
	}
	pay(part1)
	pay(part1) // повторный вебхук не зачитывает часть второй раз
	c := get()
	if c.Status != "open" || c.Remaining != 49500 || c.ActivePaymentID != nil || c.NextAction == nil || *c.NextAction != "offer_payment_link" {
		t.Fatalf("after first part: %+v", c)
	}
	call("PUT", path+"/payments/"+tooBig, "", 409) // больше остатка
	call("PUT", path+"/payments/"+part2, "", 204)
	pay(part2)
	if c := get(); c.Status != "paid" || c.Remaining != 0 || c.NextAction != nil {
		t.Fatalf("after second part: %+v", c)
	}
}

// Покупатель попросил части после того, как получил ссылку на всю сумму: старую попытку снимаем;
// если её всё же оплатят, зачитывается не больше остатка, излишек — переплата для менеджера.
func TestReplaceFullLinkWithParts(t *testing.T) {
	dsn := os.Getenv("RECOVERY_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("set RECOVERY_TEST_DATABASE_URL to a disposable database with migrations applied")
	}
	ctx := context.Background()
	db, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	stamp := time.Now().UnixNano() % 1_000_000_000_000
	id := func(n int) string { return fmt.Sprintf("00000000-0000-0001-%04d-%012d", n, stamp) }
	original, full, part1 := id(1), id(2), id(3)
	amounts := map[string]string{full: "990.00", part1: "495.00"}
	var mu sync.Mutex
	status := map[string]string{full: "pending", part1: "pending"}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		pid := strings.TrimPrefix(r.URL.Path, "/payments/")
		mu.Lock()
		st, ok := status[pid]
		mu.Unlock()
		if !ok {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		fmt.Fprintf(w, `{"id":%q,"status":%q,"amount":{"value":%q,"currency":"RUB"}}`, pid, st, amounts[pid])
	}))
	defer upstream.Close()
	var caseID int64
	if err := db.QueryRow(ctx, `INSERT INTO recovery_cases
		(original_payment_id, cancellation_reason, amount_minor, remaining_minor, currency, next_action)
		VALUES ($1, 'insufficient_funds', 99000, 99000, 'RUB', 'offer_payment_link') RETURNING id`, original).Scan(&caseID); err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	api := recoveryAPI{db: db, token: "internal", reminderMinutes: 15,
		payments: paymentClient{baseURL: upstream.URL, client: upstream.Client(), shopID: "shop", key: "test_key"}}
	api.register(mux)
	call := func(method, path string, want int) *httptest.ResponseRecorder {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader(""))
		req.Header.Set("Authorization", "Bearer internal")
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req)
		if rec.Code != want {
			t.Fatalf("%s %s: status %d, want %d: %s", method, path, rec.Code, want, rec.Body)
		}
		return rec
	}
	path := fmt.Sprintf("/internal/cases/%d", caseID)
	get := func() recoveryCase {
		t.Helper()
		var c recoveryCase
		if err := json.Unmarshal(call("GET", path, 200).Body.Bytes(), &c); err != nil {
			t.Fatal(err)
		}
		return c
	}
	pay := func(pid string) {
		mu.Lock()
		status[pid] = "succeeded"
		mu.Unlock()
		req := httptest.NewRequest("POST", "/webhooks/yookassa", strings.NewReader(
			fmt.Sprintf(`{"type":"notification","event":"payment.succeeded","object":{"id":%q}}`, pid)))
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req)
		if rec.Code != 200 {
			t.Fatalf("webhook %s: %d %s", pid, rec.Code, rec.Body)
		}
	}

	call("PUT", path+"/payments/"+full, 204)
	call("PUT", path+"/payments/"+part1, 409) // пока полная ссылка активна, вторую не привязать
	call("DELETE", path+"/payments/"+full, 204)
	call("DELETE", path+"/payments/"+full, 204) // повтор безопасен
	if c := get(); c.ActivePaymentID != nil || c.NextAction == nil || *c.NextAction != "offer_payment_link" {
		t.Fatalf("after detach: %+v", c)
	}
	call("PUT", path+"/payments/"+part1, 204)
	pay(part1)
	if c := get(); c.Status != "open" || c.Remaining != 49500 {
		t.Fatalf("after first part: %+v", c)
	}
	call("DELETE", path+"/payments/"+part1, 409) // оплаченную попытку снять нельзя
	pay(full)                                    // покупатель всё же оплатил старую ссылку на всю сумму
	if c := get(); c.Status != "paid" || c.Remaining != 0 || c.Overpaid != 49500 {
		t.Fatalf("late payment of the detached full link: %+v", c)
	}
}
