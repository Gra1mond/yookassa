"""Демо-данные: покупатели онлайн-школы и их прошлые платежи в тестовом магазине.

python -m agent.seed            — создать покупателей (повторный запуск ничего не ломает)
python -m agent.seed --reset    — стереть базу агента и создать заново
"""
import asyncio
import secrets
import sys

from . import store
from . import yookassa as yk
from .settings import DB_PATH

# Карты сохранены реальными тестовыми оплатами 05.12 (см. docs/MCP_FINDINGS.md):
# *4642 — автосписание всегда отказывает с insufficient_funds, *4444 — всегда проходит.
CUSTOMERS = [
    ("anna", "Анна Смирнова", "anna@example.com", "+79990000001", "Python с нуля", 990.0,
     "32a5f924-000f-5001-8000-1d3bb1597f14"),
    ("boris", "Борис Иванов", "boris@example.com", "+79990000002", "Аналитик данных", 1490.0,
     "32a5f924-000f-5001-8000-1911715f1aa5"),
    ("vera", "Вера Кузнецова", "vera@example.com", "+79990000003", "Frontend-разработчик", 2490.0, None),
    ("gleb", "Глеб Петров", "gleb@example.com", "+79990000004", "DevOps-инженер", 6990.0, None),
]

# прошлые успешные платежи — по ним агент ищет, что вернуть в сложном кейсе
HISTORY = [
    ("32a5f924-000f-5001-8000-1d3bb1597f14", "anna", "Подписка «Python с нуля», декабрь", 10.0),
    ("32a5f924-000f-5001-8000-1911715f1aa5", "boris", "Подписка «Аналитик данных», декабрь", 10.0),
    ("32a5f99b-000f-5000-b000-1a603563456d", "boris", "Подписка «Аналитик данных», автосписание", 10.0),
]


async def main() -> None:
    if "--reset" in sys.argv and DB_PATH.exists():
        DB_PATH.unlink()
    for cid, name, email, phone, product, price, method in CUSTOMERS:
        store.run("INSERT OR IGNORE INTO customers(id,name,email,phone,product,price,method_id,start_token,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?,?)", cid, name, email, phone, product, price, method,
                  secrets.token_urlsafe(8), store.ts())
    for pid, cid, desc, amount in HISTORY:
        store.run("INSERT OR IGNORE INTO payments(payment_id,customer_id,kind,purpose,amount,description,status,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?)", pid, cid, "checkout", "history", amount, desc, "succeeded", store.ts())
    # всё, что уже есть в магазине, отмечаем просмотренным: случаи заводятся только по новым отказам
    for status in ("canceled", "pending", "succeeded"):
        for p in await yk.mcp_list_payments(status):
            store.run("INSERT OR IGNORE INTO seen(payment_id) VALUES(?)", p["id"])
    for c in store.all_("SELECT id, name, start_token FROM customers"):
        print(f"{c['id']:6} {c['name']:16} start={c['start_token']}")


if __name__ == "__main__":
    asyncio.run(main())
