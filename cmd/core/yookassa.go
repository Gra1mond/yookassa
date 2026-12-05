package main

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"strings"
)

var (
	paymentIDPattern       = regexp.MustCompile(`^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$`)
	rublePattern           = regexp.MustCompile(`^[0-9]+\.[0-9]{2}$`)
	errUnsupportedCurrency = errors.New("unsupported currency")
)

type paymentClient struct {
	baseURL string
	client  *http.Client
	shopID  string
	key     string
}

type payment struct {
	ID           string `json:"id"`
	Status       string `json:"status"`
	Test         bool   `json:"test"`
	Confirmation struct {
		URL string `json:"confirmation_url"`
	} `json:"confirmation"`
	Amount struct {
		Value    string `json:"value"`
		Currency string `json:"currency"`
	} `json:"amount"`
	Cancellation struct {
		Reason string `json:"reason"`
	} `json:"cancellation_details"`
}

func (p payment) minorUnits() (int64, error) {
	if p.Amount.Currency != "RUB" {
		return 0, errUnsupportedCurrency
	}
	if !rublePattern.MatchString(p.Amount.Value) {
		return 0, errors.New("invalid payment amount")
	}
	minor, err := strconv.ParseInt(strings.Replace(p.Amount.Value, ".", "", 1), 10, 64)
	if err != nil || minor <= 0 {
		return 0, errors.New("invalid payment amount")
	}
	return minor, nil
}

func rejectRedirect(*http.Request, []*http.Request) error {
	return http.ErrUseLastResponse
}

func (c paymentClient) get(ctx context.Context, id string) (payment, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+"/payments/"+id, nil)
	if err != nil {
		return payment{}, err
	}
	p, err := c.send(req)
	if err == nil && p.ID != id {
		return p, errors.New("YooKassa returned a different payment ID")
	}
	return p, err
}

func (c paymentClient) createTestPayment(ctx context.Context) (payment, error) {
	if !strings.HasPrefix(c.key, "test_") {
		return payment{}, errors.New("simulate requires a YooKassa test secret key")
	}
	const body = `{
		"amount":{"value":"10.00","currency":"RUB"},
		"capture":true,
		"payment_method_data":{"type":"bank_card"},
		"confirmation":{"type":"redirect","return_url":"https://yookassa.ru/"},
		"description":"Recovery simulator: insufficient funds"
	}`
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+"/payments", strings.NewReader(body))
	if err != nil {
		return payment{}, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Idempotence-Key", rand.Text())
	return c.send(req)
}

func (c paymentClient) send(req *http.Request) (payment, error) {
	var p payment
	if c.shopID == "" || c.key == "" {
		return p, errors.New("YooKassa API credentials are missing")
	}
	req.SetBasicAuth(c.shopID, c.key)
	res, err := c.client.Do(req)
	if err != nil {
		return p, err
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK && res.StatusCode != http.StatusCreated {
		return p, fmt.Errorf("YooKassa API returned HTTP %d", res.StatusCode)
	}
	if err := json.NewDecoder(io.LimitReader(res.Body, 1<<20)).Decode(&p); err != nil {
		return p, err
	}
	return p, nil
}
