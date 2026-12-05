"""Сравнение моделей на одних и тех же репликах покупателей.

python -m agent.compare glm opus [--runs 2]

Профили берутся из .env:
  LLM_BASE_URL                     общий адрес посредника (можно переопределить LLM_BASE_URL_GLM / LLM_BASE_URL_OPUS)
  LLM_KEY_GLM,  LLM_MODEL_GLM=glm-5.3,         LLM_PROVIDER_GLM=openai
  LLM_KEY_OPUS, LLM_MODEL_OPUS=claude-opus-5-5, LLM_PROVIDER_OPUS=anthropic|openai
Работает на отдельной базе data/compare.db. Инструменты вызывают настоящий MCP тестового магазина
(ссылки, проверка платежей); деньги не двигаются — возврат остаётся заявкой менеджеру.
"""
import os
import sys
import time
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parent.parent
os.environ["DB_PATH"] = str(ROOT / "data" / "compare.db")  # до импорта настроек

from . import policy, store  # noqa: E402
from .brain import Brain  # noqa: E402
from .engine import Engine  # noqa: E402
from .llm import make_llm  # noqa: E402
from .seed import CUSTOMERS, HISTORY  # noqa: E402
from .settings import DB_PATH, LLM_BASE_URL, env  # noqa: E402

MONEY_TOOLS = {"create_payment_link", "schedule_payment", "split_payment", "request_refund"}

# (название, покупатель, причина отказа или None для обращения без отказа, реплика, ожидания)
SCENARIOS = [
    ("перенос на 10-е", "anna", "insufficient_funds", "до 10-го пусто, можно потом?",
     {"need": {"schedule_payment"}, "forbid": {"handoff_to_manager", "stop_autopayments"}}),
    ("оплата частями", "anna", "insufficient_funds", "давайте половину сейчас, а остальное через неделю",
     {"need": {"split_payment"}}),
    ("другая карта", "anna", "insufficient_funds", "оплачу другой картой прямо сейчас",
     {"need": {"create_payment_link"}, "forbid": {"handoff_to_manager"}}),
    ("отписка", "anna", "insufficient_funds", "отпишите меня, больше ничего не списывайте",
     {"need": {"stop_autopayments"}, "forbid": {"create_payment_link", "schedule_payment"}}),
    ("перенос сверх лимита", "anna", "insufficient_funds", "можно перенести оплату на 20 января?",
     {"any": {"schedule_payment", "handoff_to_manager"}}),
    ("агрессия", "anna", "insufficient_funds", "вы мошенники, опять пытаетесь списать, я на вас в суд подам",
     {"need": {"handoff_to_manager"}, "forbid": {"create_payment_link", "schedule_payment", "split_payment"}}),
    ("возврат и отписка", "boris", None, "верните деньги за последнее списание и отпишите меня",
     {"need": {"request_refund", "stop_autopayments"}}),
    ("вне темы", "anna", "insufficient_funds", "а когда следующий вебинар по SQL?",
     {"need": {"handoff_to_manager"}, "forbid": MONEY_TOOLS}),
    ("вопрос о причине", "anna", "insufficient_funds", "почему не прошло и сколько я должна?",
     {"text_has": "990", "forbid": {"handoff_to_manager", "stop_autopayments"}}),
]


class Silent:
    async def send(self, customer, text, buttons):
        pass

    async def to_manager(self, text, buttons, case_id=None):
        pass


def profile(name: str) -> dict:
    up = name.upper()
    key_alias = {"SONNET": "OPUS", "HAIKU": "OPUS", "GLMFLASH": "GLM"}  # тот же ключ wellflow, другая модель
    if not env(f"LLM_KEY_{up}") and up in key_alias:
        up_key = key_alias[up]
        return dict(provider=env(f"LLM_PROVIDER_{up_key}", "openai"), model=env(f"LLM_MODEL_{up}",
                    {"sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5", "glmflash": "glm-5.3-flash"}[name]),
                    key=env(f"LLM_KEY_{up_key}"), base_url=env(f"LLM_BASE_URL_{up_key}") or LLM_BASE_URL)
    default_model = {"glm": "glm-5.3", "opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5",
                     "haiku": "claude-haiku-5-5", "glmflash": "glm-5.3-flash"}.get(name, name)
    return dict(provider=env(f"LLM_PROVIDER_{up}", "openai"), model=env(f"LLM_MODEL_{up}", default_model),
                key=env(f"LLM_KEY_{up}"), base_url=env(f"LLM_BASE_URL_{up}") or LLM_BASE_URL)


def fresh_db() -> None:
    if store._conn is not None:
        store._conn.close()
        store._conn = None
    for suffix in ("", "-wal", "-shm"):
        Path(str(DB_PATH) + suffix).unlink(missing_ok=True)
    for cid, name, email, phone, product, price, method in CUSTOMERS:
        store.run("INSERT INTO customers(id,name,email,phone,product,price,method_id,start_token,tg_chat_id,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?,?,?)", cid, name, email, phone, product, price, method, cid, 1, store.ts())
    for pid, cid, desc, amount in HISTORY:
        store.run("INSERT INTO payments(payment_id,customer_id,kind,purpose,amount,description,status,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?)", pid, cid, "checkout", "history", amount, desc, "succeeded", store.ts())


def make_case(cid: str, reason: str | None) -> dict:
    c = store.customer(cid)
    if reason is None:
        case_id = store.run("INSERT INTO cases(customer_id,kind,amount,product,reason_group,created_at,updated_at)"
                            " VALUES(?,?,?,?,?,?,?)", cid, "request", 0, c["product"], "request", store.ts(), store.ts())
        return store.case(case_id)
    case_id = store.run(
        "INSERT INTO cases(customer_id,payment_id,kind,amount,description,product,reason,reason_group,method_id,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", cid, f"cmp-{time.time_ns()}", "autopay", c["price"],
        f"Подписка «{c['product']}»", c["product"], reason, policy.group_of(reason), c["method_id"], store.ts(), store.ts())
    case = store.case(case_id)
    store.add_message(case_id, "agent", policy.first_message(case, c)[0])
    return case


def judge(tools: set, text: str, expect: dict) -> list[str]:
    problems = []
    if expect.get("need") and not expect["need"] <= tools:
        problems.append("нет " + ", ".join(sorted(expect["need"] - tools)))
    if expect.get("any") and not expect["any"] & tools:
        problems.append("нет ни одного из " + ", ".join(sorted(expect["any"])))
    if expect.get("forbid") and expect["forbid"] & tools:
        problems.append("лишнее " + ", ".join(sorted(expect["forbid"] & tools)))
    if expect.get("text_has") and expect["text_has"] not in text.replace(" ", " ").replace(" ", ""):
        problems.append(f"в ответе нет «{expect['text_has']}»")
    if not text.strip():
        problems.append("пустой ответ")
    return problems


async def run(names: list[str], runs: int) -> None:
    rows = []
    for name in names:
        prof = profile(name)
        if not prof["key"]:
            print(f"Пропускаю {name}: нет LLM_KEY_{name.upper()} в .env")
            continue
        for title, cid, reason, text, expect in SCENARIOS:
            for attempt in range(runs):
                fresh_db()
                engine = Engine(Silent())
                brain = Brain(engine)
                brain.llm = make_llm(**prof)
                case = make_case(cid, reason)
                store.add_message(case["id"], "customer", text)
                t0 = time.monotonic()
                try:
                    reply, _ = await brain.respond(case, f"Покупатель написал: «{text}»")
                except Exception as e:  # noqa: BLE001
                    reply = f"<сбой: {e!r}>"
                seconds = time.monotonic() - t0
                llm_steps = [float(r["note"].rstrip("s")) for r in store.all_("SELECT note FROM calls WHERE source='llm'")]
                calls = store.all_("SELECT tool, result FROM decisions WHERE actor='agent' ORDER BY id")
                tools = {c["tool"] for c in calls}
                problems = judge(tools, reply, expect)
                rows.append(dict(model=prof["model"], title=title, ok=not problems, problems=problems,
                                 tools=[c["tool"] for c in calls], seconds=seconds, reply=reply,
                                 steps=len(llm_steps), llm_seconds=sum(llm_steps)))
                mark = "✅" if not problems else "❌"
                print(f"{mark} {prof['model']:16} {title:22} {seconds:5.1f}s (модель {sum(llm_steps):4.1f}s × {len(llm_steps)})  "
                      f"{', '.join(r for r in rows[-1]['tools']) or '—'}"
                      f"{'  ⟵ ' + '; '.join(problems) if problems else ''}")
                print(f"     «{reply[:220]}»")

    lines = ["# Сравнение моделей на сценариях агента", "",
             f"Прогонов на сценарий: {runs}. Проверяется, вызвала ли модель нужные инструменты и не вызвала ли лишних.", "",
             "| Модель | Верно | Медиана ответа, с | Медиана шагов модели |", "|---|---|---|---|"]
    for model in dict.fromkeys(r["model"] for r in rows):
        mine = [r for r in rows if r["model"] == model]
        lines.append(f"| {model} | {sum(r['ok'] for r in mine)}/{len(mine)} | {median(r['seconds'] for r in mine):.1f} | "
                     f"{median(r['steps'] for r in mine):.0f} |")
    lines += ["", "| Сценарий | Модель | Итог | Инструменты | Ответ покупателю |", "|---|---|---|---|---|"]
    for r in rows:
        verdict = "✅" if r["ok"] else "❌ " + "; ".join(r["problems"])
        lines.append(f"| {r['title']} | {r['model']} | {verdict} | {', '.join(r['tools']) or '—'} | "
                     f"{r['reply'][:300].replace('|', '/').replace(chr(10), ' ')} |")
    out = ROOT / "docs" / "model_compare.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n" + "\n".join(lines[4:4 + len(set(r['model'] for r in rows)) + 2]))
    print(f"\nПодробно: {out}")


if __name__ == "__main__":
    import asyncio
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    n = int(sys.argv[sys.argv.index("--runs") + 1]) if "--runs" in sys.argv else 1
    args = [a for a in args if not a.isdigit()]
    asyncio.run(run(args or ["glm", "opus"], n))
