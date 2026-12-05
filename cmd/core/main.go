package main

import (
	"context"
	"errors"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	minutes := 15
	if configured := os.Getenv("CORE_PENDING_REMINDER_MINUTES"); configured != "" {
		value, err := strconv.Atoi(configured)
		if err != nil || value < 1 || value > 1440 {
			log.Fatal("CORE_PENDING_REMINDER_MINUTES must be between 1 and 1440")
		}
		minutes = value
	}

	db, err := pgxpool.New(ctx, os.Getenv("DATABASE_URL"))
	if err != nil {
		log.Fatal("invalid PostgreSQL connection configuration")
	}

	mux := http.NewServeMux()
	api := recoveryAPI{
		db: db,
		payments: paymentClient{
			baseURL: "https://api.yookassa.ru/v3",
			client:  &http.Client{Timeout: 8 * time.Second, CheckRedirect: rejectRedirect},
			shopID:  os.Getenv("YOOKASSA_SHOP_ID"),
			key:     os.Getenv("YOOKASSA_SECRET_KEY"),
		},
		token:           os.Getenv("CORE_INTERNAL_TOKEN"),
		reminderMinutes: minutes,
	}
	if len(os.Args) > 1 {
		var commandErr error
		if len(os.Args) == 2 && os.Args[1] == "simulate" {
			commandErr = api.simulate(ctx, os.Stdout)
		} else {
			commandErr = errors.New("usage: core [simulate]")
		}
		db.Close()
		if commandErr != nil {
			log.Fatal(commandErr)
		}
		return
	}
	api.register(mux)
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		check, cancel := context.WithTimeout(r.Context(), time.Second)
		defer cancel()

		var schemaReady bool
		err := db.QueryRow(check, `SELECT to_regclass('public.recovery_cases') IS NOT NULL
			AND EXISTS (SELECT 1 FROM information_schema.columns
			WHERE table_schema = 'public' AND table_name = 'tracked_payments'
			AND column_name = 'remind_after')`).Scan(&schemaReady)
		if err != nil || !schemaReady {
			http.Error(w, "database is not ready", http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	})

	addr := os.Getenv("CORE_ADDR")
	if addr == "" {
		addr = ":8080"
	}
	server := &http.Server{
		Addr:              addr,
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      20 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	serverErr := make(chan error, 1)
	pollDone := make(chan struct{})
	go func() {
		defer close(pollDone)
		api.runPoller(ctx)
	}()
	go func() {
		log.Print("Go core listening on ", addr)
		serverErr <- server.ListenAndServe()
	}()

	select {
	case err = <-serverErr:
	case <-ctx.Done():
		shutdown, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		err = server.Shutdown(shutdown)
		cancel()
		if err != nil {
			_ = server.Close()
		}
	}

	stop()
	<-pollDone
	db.Close()
	if err != nil {
		log.Fatal("Go core stopped with an error: ", err)
	}
}
