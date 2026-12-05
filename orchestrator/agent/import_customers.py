"""Загрузка покупателей магазина из CSV (выгрузка из CRM или личного кабинета).

python -m agent.import_customers customers.csv
Столбцы: id,name,email,phone,product,price   (id — тот же, что магазин кладёт в metadata.customer_id платежа)
Повторная загрузка обновляет данные, ссылки привязки Telegram не меняются.
Рядом создаётся <файл>.links.csv: id, name, ссылка t.me/<бот>?start=<токен> — её магазин отправляет покупателю
в письме с чеком, на странице после оплаты или при регистрации.
"""
import csv
import secrets
import sys
from pathlib import Path

import httpx

from . import store
from .settings import TG_TOKEN

REQUIRED = ["id", "name", "email", "phone", "product", "price"]


def bot_username() -> str:
    try:  # Telegram может быть доступен только через прокси — httpx возьмёт его из окружения
        return httpx.get(f"https://api.telegram.org/bot{TG_TOKEN}/getMe", timeout=20).json()["result"]["username"]
    except Exception:  # noqa: BLE001
        return "<бот>"


def main(path: str) -> None:
    rows = list(csv.DictReader(open(path, encoding="utf-8-sig")))
    missing = [c for c in REQUIRED if rows and c not in rows[0]]
    if missing:
        sys.exit(f"В CSV нет столбцов: {', '.join(missing)}")
    added = updated = 0
    for r in rows:
        cid = r["id"].strip()
        if not cid:
            continue
        price = float((r.get("price") or "0").replace(",", ".").replace(" ", "") or 0)
        if store.customer(cid):
            store.run("UPDATE customers SET name=?, email=?, phone=?, product=?, price=? WHERE id=?",
                      r["name"], r["email"], r["phone"], r["product"], price, cid)
            updated += 1
        else:
            store.run("INSERT INTO customers(id,name,email,phone,product,price,start_token,created_at) VALUES(?,?,?,?,?,?,?,?)",
                      cid, r["name"], r["email"], r["phone"], r["product"], price, secrets.token_urlsafe(8), store.ts())
            added += 1
    bot = bot_username()
    out = Path(path).with_suffix(".links.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "name", "telegram_link"])
        for c in store.all_("SELECT id, name, start_token FROM customers ORDER BY id"):
            w.writerow([c["id"], c["name"], f"https://t.me/{bot}?start={c['start_token']}"])
    print(f"Добавлено {added}, обновлено {updated}. Ссылки привязки Telegram: {out}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
