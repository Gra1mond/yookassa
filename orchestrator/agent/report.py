"""Метрики по случаям и карта вызовов MCP / API — для дашборда и слайда."""
from datetime import datetime
from statistics import median

from . import policy, store


def stats() -> str:
    cases = store.all_("SELECT * FROM cases WHERE kind != 'request'")
    if not cases:
        return "Случаев пока нет."
    paid = [c for c in cases if c["status"] == "paid"]
    debt = sum(c["amount"] for c in cases)
    saved = sum(c["amount"] for c in paid)
    auto = [c for c in paid if c["outcome"] in ("recovered_auto", "recovered_silent")]
    minutes = [(datetime.fromisoformat(c["closed_at"]) - datetime.fromisoformat(c["created_at"])).total_seconds() / 60
               for c in paid if c["closed_at"]]
    opted = store.all_("SELECT id FROM customers WHERE opted_out=1")
    after_optout = 0
    for c in opted:
        since = store.kv_get(f"opted_out_at:{c['id']}")
        if since:
            after_optout += store.one("SELECT COUNT(*) AS n FROM payments WHERE customer_id=? AND kind='autopay' "
                                      "AND created_at > ?", c["id"], since)["n"]
    lines = [
        f"Случаев: {len(cases)}, спасено {len(paid)} ({100 * len(paid) // len(cases)}%)",
        f"Спасено {policy.fmt_amount(saved)} ₽ из {policy.fmt_amount(debt)} ₽",
        f"Без менеджера: {len(auto)} из {len(paid)} спасённых",
        f"Медиана от отказа до оплаты: {median(minutes):.0f} мин" if minutes else "Медиана: —",
        f"Отключили автосписания: {len(opted)}; списаний после отключения: {after_optout}",
        "По причинам:",
    ]
    for group in sorted({c["reason_group"] for c in cases}):
        g = [c for c in cases if c["reason_group"] == group]
        gp = [c for c in g if c["status"] == "paid"]
        lines.append(f"  {group}: {len(gp)}/{len(g)}, {policy.fmt_amount(sum(c['amount'] for c in gp))} ₽")
    return "\n".join(lines)


def calls_map() -> str:
    rows = store.all_("SELECT source, name, COUNT(*) AS n, SUM(ok) AS ok FROM calls GROUP BY source, name ORDER BY source, n DESC")
    if not rows:
        return "Вызовов пока не было."
    return "\n".join(f"{r['source'].upper():4} {r['name']:28} {r['n']:4} (успешно {r['ok']})" for r in rows)


def open_cases() -> str:
    rows = store.all_("SELECT c.*, u.name FROM cases c JOIN customers u ON u.id=c.customer_id WHERE c.status='open' ORDER BY c.id")
    if not rows:
        return "Открытых случаев нет."
    return "\n".join(f"#{r['id']} {r['name']}: {r['kind']}, {r['reason'] or '—'}, осталось "
                     f"{policy.fmt_amount(policy.remaining(r))} ₽, ведёт {r['mode']}" for r in rows)
