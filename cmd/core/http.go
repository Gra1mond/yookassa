package main

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"strconv"
	"strings"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

type recoveryAPI struct {
	db              *pgxpool.Pool
	payments        paymentClient
	token           string
	reminderMinutes int
}

func (a recoveryAPI) register(mux *http.ServeMux) {
	mux.HandleFunc("POST /webhooks/yookassa", a.webhook)
	mux.HandleFunc("GET /internal/cases", a.internal(a.listCases))
	mux.HandleFunc("GET /internal/cases/{case_id}", a.internal(a.getCase))
	mux.HandleFunc("PUT /internal/cases/{case_id}/payments/{payment_id}", a.internal(a.linkPayment))
	mux.HandleFunc("DELETE /internal/cases/{case_id}/payments/{payment_id}", a.internal(a.unlinkPayment))
	mux.HandleFunc("PUT /internal/original-payments/{payment_id}", a.internal(a.registerOriginal))
}

func (a recoveryAPI) registerOriginal(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("payment_id")
	if !paymentIDPattern.MatchString(id) {
		http.Error(w, "invalid payment ID", http.StatusBadRequest)
		return
	}
	p, err := a.payments.get(r.Context(), id)
	if err != nil {
		upstreamError(w, err)
		return
	}
	amount, err := p.minorUnits()
	if errors.Is(err, errUnsupportedCurrency) {
		http.Error(w, "only RUB is supported", http.StatusConflict)
		return
	}
	if err != nil {
		upstreamError(w, err)
		return
	}
	switch p.Status {
	case "pending", "waiting_for_capture":
		err = a.trackOriginal(r.Context(), id)
	case "canceled", "succeeded":
		err = applyEvent(r.Context(), a.db, p, amount)
	default:
		upstreamError(w, errors.New("unrecognized payment status"))
		return
	}
	if err != nil {
		storageError(w, err)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

func (a recoveryAPI) internal(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if a.token == "" {
			http.Error(w, "internal API is not configured", http.StatusServiceUnavailable)
			return
		}
		value, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		got, expected := sha256.Sum256([]byte(value)), sha256.Sum256([]byte(a.token))
		if !ok || subtle.ConstantTimeCompare(got[:], expected[:]) != 1 {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		next(w, r)
	}
}

func (a recoveryAPI) webhook(w http.ResponseWriter, r *http.Request) {
	var event struct {
		Type   string `json:"type"`
		Event  string `json:"event"`
		Object struct {
			ID string `json:"id"`
		} `json:"object"`
	}
	body := http.MaxBytesReader(w, r.Body, 64<<10)
	if err := json.NewDecoder(body).Decode(&event); err != nil || event.Type != "notification" {
		http.Error(w, "invalid notification", http.StatusBadRequest)
		return
	}
	if event.Event != "payment.canceled" && event.Event != "payment.succeeded" {
		w.WriteHeader(http.StatusOK)
		return
	}
	if !paymentIDPattern.MatchString(event.Object.ID) {
		http.Error(w, "invalid payment ID", http.StatusBadRequest)
		return
	}
	p, err := a.payments.get(r.Context(), event.Object.ID)
	if err != nil {
		upstreamError(w, err)
		return
	}
	if event.Event != "payment."+p.Status {
		http.Error(w, "payment status is not confirmed", http.StatusServiceUnavailable)
		return
	}
	amount, err := p.minorUnits()
	if errors.Is(err, errUnsupportedCurrency) {
		w.WriteHeader(http.StatusOK)
		return
	}
	if err != nil {
		upstreamError(w, err)
		return
	}
	if err := applyEvent(r.Context(), a.db, p, amount); err != nil {
		storageError(w, err)
		return
	}
	w.WriteHeader(http.StatusOK)
}

func (a recoveryAPI) listCases(w http.ResponseWriter, r *http.Request) {
	status := r.URL.Query().Get("status")
	switch status {
	case "", "open", "paid", "closed":
	default:
		http.Error(w, "invalid status", http.StatusBadRequest)
		return
	}
	rows, err := a.db.Query(r.Context(), `SELECT `+caseFields+` FROM recovery_cases
		WHERE ($1 = '' OR status = $1) ORDER BY id`, status)
	if err != nil {
		storageError(w, err)
		return
	}
	cases, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (recoveryCase, error) {
		return scanCase(row)
	})
	if err != nil {
		storageError(w, err)
		return
	}
	if cases == nil {
		cases = []recoveryCase{}
	}
	writeJSON(w, cases)
}

func (a recoveryAPI) getCase(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.PathValue("case_id"), 10, 64)
	if err != nil || id <= 0 {
		http.Error(w, "invalid case ID", http.StatusBadRequest)
		return
	}
	c, err := scanCase(a.db.QueryRow(r.Context(), `SELECT `+caseFields+` FROM recovery_cases WHERE id = $1`, id))
	if err != nil {
		storageError(w, err)
		return
	}
	writeJSON(w, c)
}

func (a recoveryAPI) linkPayment(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.PathValue("case_id"), 10, 64)
	paymentID := r.PathValue("payment_id")
	if err != nil || id <= 0 || !paymentIDPattern.MatchString(paymentID) {
		http.Error(w, "invalid case or payment ID", http.StatusBadRequest)
		return
	}
	p, err := a.payments.get(r.Context(), paymentID)
	if err != nil {
		upstreamError(w, err)
		return
	}
	amount, err := p.minorUnits()
	if errors.Is(err, errUnsupportedCurrency) {
		http.Error(w, errLinkConflict.Error(), http.StatusConflict)
		return
	}
	if err != nil {
		upstreamError(w, err)
		return
	}
	switch p.Status {
	case "pending", "waiting_for_capture", "succeeded", "canceled":
	default:
		upstreamError(w, errors.New("unrecognized payment status"))
		return
	}
	if err := attachPayment(r.Context(), a.db, id, p, amount); err != nil {
		storageError(w, err)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

func writeJSON(w http.ResponseWriter, value any) {
	w.Header().Set("Content-Type", "application/json")
	if err := json.NewEncoder(w).Encode(value); err != nil {
		log.Print("write response: ", err)
	}
}

func storageError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		http.Error(w, "case not found", http.StatusNotFound)
	case errors.Is(err, errLinkConflict):
		http.Error(w, err.Error(), http.StatusConflict)
	default:
		log.Print("recovery storage: ", err)
		http.Error(w, "recovery storage is unavailable", http.StatusServiceUnavailable)
	}
}

func upstreamError(w http.ResponseWriter, err error) {
	log.Print("verify payment: ", err)
	http.Error(w, "payment verification unavailable", http.StatusServiceUnavailable)
}

// unlinkPayment снимает неоплаченную попытку с кейса. Статус сверяется по API ЮKassa: оплаченную снять нельзя.
func (a recoveryAPI) unlinkPayment(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.PathValue("case_id"), 10, 64)
	paymentID := r.PathValue("payment_id")
	if err != nil || id <= 0 || !paymentIDPattern.MatchString(paymentID) {
		http.Error(w, "invalid case or payment ID", http.StatusBadRequest)
		return
	}
	p, err := a.payments.get(r.Context(), paymentID)
	if err != nil {
		upstreamError(w, err)
		return
	}
	if err := detachPayment(r.Context(), a.db, id, p); err != nil {
		if errors.Is(err, errNotDetachable) {
			http.Error(w, err.Error(), http.StatusConflict)
			return
		}
		storageError(w, err)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}
