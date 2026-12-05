"""Хранилище агента (SQLite). Позже случаи и платежи будет вести ядро на Go, тогда здесь останутся переписка и журнал."""
import json
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .settings import COMPANY, DB_PATH

TZ = ZoneInfo(COMPANY.get("timezone", "Europe/Moscow"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS customers(
  id TEXT PRIMARY KEY, name TEXT, email TEXT, phone TEXT, product TEXT, price REAL, method_id TEXT,
  tg_chat_id INTEGER, start_token TEXT UNIQUE, opted_out INTEGER DEFAULT 0, created_at TEXT);
-- платежи магазина, про которые мы знаем, кому они принадлежат
CREATE TABLE IF NOT EXISTS payments(
  payment_id TEXT PRIMARY KEY, customer_id TEXT, kind TEXT, purpose TEXT, amount REAL, description TEXT,
  status TEXT, method_id TEXT, case_id INTEGER, url TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS seen(payment_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS go_cases(
  original_payment_id TEXT PRIMARY KEY, go_case_id TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS cases(
  id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id TEXT, payment_id TEXT UNIQUE, kind TEXT,
  amount REAL, paid REAL DEFAULT 0, description TEXT, product TEXT,
  reason TEXT, reason_group TEXT, party TEXT, method_id TEXT,
  status TEXT DEFAULT 'open', mode TEXT DEFAULT 'agent',
  postpones INTEGER DEFAULT 0, reminders INTEGER DEFAULT 0, retries INTEGER DEFAULT 0,
  manager_touched INTEGER DEFAULT 0, outcome TEXT,
  created_at TEXT, updated_at TEXT, closed_at TEXT);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, role TEXT, channel TEXT, text TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, kind TEXT, due_at TEXT, amount REAL,
  payload TEXT, status TEXT DEFAULT 'pending', created_at TEXT);
CREATE TABLE IF NOT EXISTS approvals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, kind TEXT, payload TEXT,
  status TEXT DEFAULT 'pending', created_at TEXT, decided_at TEXT);
CREATE TABLE IF NOT EXISTS calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, source TEXT, name TEXT, case_id INTEGER, ok INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, case_id INTEGER, actor TEXT, tool TEXT,
  args TEXT, result TEXT, allowed INTEGER);
CREATE TABLE IF NOT EXISTS mgr_msgs(msg_id INTEGER PRIMARY KEY, case_id INTEGER);
"""

_conn: sqlite3.Connection | None = None


def db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, isolation_level=None, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.executescript(SCHEMA)
    return _conn


def now() -> datetime:
    """Время магазина с учётом «перемотки» для демо (сдвиг хранится в kv.clock_offset, секунды)."""
    return datetime.now(TZ) + timedelta(seconds=float(kv_get("clock_offset", "0")))


def shift_clock(seconds: float) -> None:
    kv_set("clock_offset", float(kv_get("clock_offset", "0")) + seconds)


def ts() -> str:
    return now().isoformat(timespec="seconds")


def one(sql: str, *args) -> dict | None:
    row = db().execute(sql, args).fetchone()
    return dict(row) if row else None


def all_(sql: str, *args) -> list[dict]:
    return [dict(r) for r in db().execute(sql, args).fetchall()]


def run(sql: str, *args) -> int:
    cur = db().execute(sql, args)
    return cur.lastrowid


# ---- kv ----
def kv_get(key: str, default: str | None = None) -> str | None:
    row = one("SELECT v FROM kv WHERE k=?", key)
    return row["v"] if row else default


def kv_set(key: str, value) -> None:
    run("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", key, str(value))


# ---- журнал вызовов MCP / API и решений ----
def log_call(source: str, name: str, case_id: int | None, ok: bool, note: str = "") -> None:
    run("INSERT INTO calls(ts,source,name,case_id,ok,note) VALUES(?,?,?,?,?,?)",
        ts(), source, name, case_id, int(ok), note[:500])


def log_decision(case_id: int, actor: str, tool: str, args: dict, result: str, allowed: bool) -> None:
    run("INSERT INTO decisions(ts,case_id,actor,tool,args,result,allowed) VALUES(?,?,?,?,?,?,?)",
        ts(), case_id, actor, tool, json.dumps(args, ensure_ascii=False), result[:1000], int(allowed))


# ---- покупатели ----
def customer(customer_id: str) -> dict | None:
    return one("SELECT * FROM customers WHERE id=?", customer_id)


def customer_by_chat(chat_id: int) -> dict | None:
    return one("SELECT * FROM customers WHERE tg_chat_id=?", chat_id)


def customer_by_token(token: str) -> dict | None:
    return one("SELECT * FROM customers WHERE start_token=?", token)


# ---- случаи ----
def case(case_id: int) -> dict | None:
    return one("SELECT * FROM cases WHERE id=?", case_id)


def open_case_for(customer_id: str) -> dict | None:
    return one("SELECT * FROM cases WHERE customer_id=? AND status='open' ORDER BY id DESC LIMIT 1", customer_id)


def update_case(case_id: int, **fields) -> None:
    fields["updated_at"] = ts()
    cols = ", ".join(f"{k}=?" for k in fields)
    run(f"UPDATE cases SET {cols} WHERE id=?", *fields.values(), case_id)


def add_message(case_id: int, role: str, text: str, channel: str = "telegram") -> None:
    run("INSERT INTO messages(case_id,role,channel,text,created_at) VALUES(?,?,?,?,?)",
        case_id, role, channel, text, ts())


def messages(case_id: int) -> list[dict]:
    return all_("SELECT * FROM messages WHERE case_id=? ORDER BY id", case_id)
