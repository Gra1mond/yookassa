package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"
)

func TestRecoveryFlow(t *testing.T) {
	dsn := os.Getenv("RECOVERY_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("set RECOVERY_TEST_DATABASE_URL to a disposable database with migrations applied")
	}
	db, err := pgxpool.New(context.Background(), dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()

	for i, early := range []bool{false, true} {
		t.Run(fmt.Sprintf("success_before_link=%t", early), func(t *testing.T) {
			original := fmt.Sprintf("00000000-0000-0000-0000-%012d", i*10+1)
			replacement := fmt.Sprintf("00000000-0000-0000-0000-%012d", i*10+2)
			wrongAmount := fmt.Sprintf("00000000-0000-0000-0000-%012d", i*10+3)
			var succeeded atomic.Bool
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				shop, key, ok := r.BasicAuth()
				if !ok || shop != "shop" || key != "key" {
					w.WriteHeader(http.StatusUnauthorized)
					return
				}
				id := strings.TrimPrefix(r.URL.Path, "/payments/")
				status, amount, reason := "pending", "120.50", ""
				switch id {
				case original:
					status, reason = "canceled", "insufficient_funds"
				case replacement:
					if succeeded.Load() {
						status = "succeeded"
					}
				case wrongAmount:
					amount = "120.51"
				default:
					w.WriteHeader(http.StatusNotFound)
					return
				}
				fmt.Fprintf(w, `{"id":%q,"status":%q,"amount":{"value":%q,"currency":"RUB"},"cancellation_details":{"reason":%q}}`, id, status, amount, reason)
			}))
			defer upstream.Close()
			mux := http.NewServeMux()
			recoveryAPI{
				db: db, token: "internal",
				payments: paymentClient{baseURL: upstream.URL, client: upstream.Client(), shopID: "shop", key: "key"},
			}.register(mux)

			request := func(method, path, body string, authorized bool, want int) *httptest.ResponseRecorder {
				t.Helper()
				req := httptest.NewRequest(method, path, strings.NewReader(body))
				if authorized {
					req.Header.Set("Authorization", "Bearer internal")
				}
				rec := httptest.NewRecorder()
				mux.ServeHTTP(rec, req)
				if rec.Code != want {
					t.Fatalf("%s %s: status %d, want %d: %s", method, path, rec.Code, want, rec.Body)
				}
				return rec
			}
			webhook := func(event, id string, want int) {
				t.Helper()
				body := fmt.Sprintf(`{"type":"notification","event":%q,"object":{"id":%q,"cancellation_details":{"reason":"untrusted"}}}`, event, id)
				request("POST", "/webhooks/yookassa", body, false, want)
			}
			request("GET", "/internal/cases", "", false, 401)
			webhook("payment.succeeded", original, 503)
			webhook("payment.canceled", original, 200)
			webhook("payment.canceled", original, 200)
			rec := request("GET", "/internal/cases?status=open", "", true, 200)
			var cases []recoveryCase
			if err := json.Unmarshal(rec.Body.Bytes(), &cases); err != nil {
				t.Fatal(err)
			}
			if len(cases) != 1 || cases[0].Reason != "insufficient_funds" || cases[0].Remaining != 12050 {
				t.Fatalf("unexpected open cases: %+v", cases)
			}
			path := "/internal/cases/" + cases[0].ID
			request("PUT", path+"/payments/"+wrongAmount, "", true, 409)
			if early {
				succeeded.Store(true)
				webhook("payment.succeeded", replacement, 200)
				succeeded.Store(false) // Attachment sees an older upstream snapshot.
			}
			request("PUT", path+"/payments/"+replacement, "", true, 204)
			rec = request("GET", path, "", true, 200)
			var c recoveryCase
			if err := json.Unmarshal(rec.Body.Bytes(), &c); err != nil {
				t.Fatal(err)
			}
			if early {
				if c.Status != "paid" || c.Remaining != 0 {
					t.Fatalf("early success was not applied on attachment: %+v", c)
				}
			} else {
				if c.ActivePaymentID == nil || *c.ActivePaymentID != replacement || c.NextAction != nil {
					t.Fatalf("unexpected case with active attempt: %+v", c)
				}
			}
			succeeded.Store(true)
			webhook("payment.succeeded", replacement, 200)
			webhook("payment.succeeded", replacement, 200)
			request("PUT", path+"/payments/"+replacement, "", true, 204)
			rec = request("GET", path, "", true, 200)
			var paid recoveryCase
			if err := json.Unmarshal(rec.Body.Bytes(), &paid); err != nil {
				t.Fatal(err)
			}
			if paid.Status != "paid" || paid.Remaining != 0 || paid.NextAction != nil || paid.ActivePaymentID != nil {
				t.Fatalf("unexpected paid case: %+v", paid)
			}
		})
	}
}
