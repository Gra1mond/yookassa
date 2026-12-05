"""Сквозная проверка сценариев: ядро Go + оркестратор + настоящая ЮKassa (тестовый магазин) + модель.

python -m agent.e2e                 все сценарии
python -m agent.e2e decline split   выбранные

Нужно в .env: GO_CORE_URL и CORE_INTERNAL_TOKEN запущенного ядра, ключи ЮKassa (лучше MCP для хакатона),
ключ модели. Своя база data/e2e.db; Telegram не используется — сообщения покупателю записываются.
Перед каждым сценарием ядро очищается, если задано E2E_GO_RESET — команда, которая очищает базу ядра
(например, `psql <url> -c "TRUNCATE ..."`).
Сценарии двигают тестовые деньги: автосписания тестовыми картами и возвраты по 10 ₽.
"""
import asyncio
import os
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ["DB_PATH"] = str(ROOT / "data" / "e2e.db")  # до импорта настроек

from . import go_core, policy, store  # noqa: E402
from . import yookassa as yk  # noqa: E402
from .brain import Brain  # noqa: E402
from .engine import Engine  # noqa: E402
from .seed import CUSTOMERS  # noqa: E402
from .settings import DB_PATH, GO_CORE_URL, MCP_URL  # noqa: E402

CARD_FAIL = "32a5f924-000f-5001-8000-1d3bb1597f14"  # *4642: автосписание всегда insufficient_funds
CARD_OK = "32a5f924-000f-5001-8000-1911715f1aa5"    # *4444: автосписание проходит


class Recorder:
    """Канал вместо Telegram: запоминает, что получили покупатель и менеджер."""

    def __init__(self):
        self.customer: list[tuple[str, str, list]] = []
        self.manager: list[str] = []

    async def send(self, customer, text, buttons):
        self.customer.append((customer["id"], text, buttons))

    async def to_manager(self, text, buttons, case_id=None):
        self.manager.append(text)

    def to(self, cid: str) -> list[tuple[str, list]]:
        return [(t, b) for c, t, b in self.customer if c == cid]


class Run:
    def __init__(self, name: str):
        self.name, self.checks = name, []

    def check(self, title: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((title, bool(ok), detail))
        print(f"   {'✅' if ok else '❌'} {title}{'  — ' + detail if detail else ''}", flush=True)
        return ok


# ---------------- подготовка ----------------
def fresh() -> tuple[Engine, Recorder]:
    reset = os.environ.get("E2E_GO_RESET")
    if reset:
        subprocess.run(shlex.split(reset), check=True, capture_output=True)
    if store._conn is not None:
        store._conn.close()
        store._conn = None
    for suffix in ("", "-wal", "-shm"):
        Path(str(DB_PATH) + suffix).unlink(missing_ok=True)
    for i, (cid, name, email, phone, product, price, method) in enumerate(CUSTOMERS):
        store.run("INSERT INTO customers(id,name,email,phone,product,price,method_id,start_token,tg_chat_id,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?,?,?)", cid, name, email, phone, product, price, method, cid, 1000 + i, store.ts())
    rec = Recorder()
    engine = Engine(rec)
    Brain(engine)
    return engine, rec


async def shop_autopay(customer_id: str, method_id: str, amount: float, description: str) -> dict:
    """Как сайт магазина списывает подписку: API, сохранённая карта, id покупателя в metadata."""
    return await yk._api("POST", "/payments", "автосписание магазина (сценарий)", None,
                         {"amount": yk.money(amount), "capture": True, "payment_method_id": method_id,
                          "description": description, "metadata": {"customer_id": customer_id}}, str(uuid.uuid4()))


async def wait_go_case(original_id: str, timeout: float = 90) -> dict | None:
    """Ядро опрашивает ЮKassa раз в 5 с; в бою о платеже его извещает вебхук."""
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        for c in await go_core.open_cases():
            if c["original_payment_id"] == original_id:
                return c
        await asyncio.sleep(3)
    return None


async def declined_case(engine: Engine, rec: Recorder, run: Run, customer: str = "anna") -> dict | None:
    """Подтверждённый отказ автосписания → случай в ядре → случай и первое сообщение в оркестраторе."""
    price = store.customer(customer)["price"]
    p = await shop_autopay(customer, CARD_FAIL, price, f"Подписка «{store.customer(customer)['product']}», январь")
    run.check("ЮKassa отклонила автосписание", p["status"] == "canceled",
              f"{p['id'][:8]} {(p.get('cancellation_details') or {}).get('reason')}")
    await go_core.register_original(p["id"])  # в бою — вебхук payment.canceled
    remote = await wait_go_case(p["id"])
    if not run.check("ядро открыло случай", remote, f"причина {remote and remote['cancellation_reason']}"):
        return None
    await engine.tick()
    case = store.one("SELECT * FROM cases WHERE payment_id=?", p["id"])
    run.check("оркестратор нашёл покупателя по metadata и открыл случай", case and case["customer_id"] == customer)
    return case


async def wait_refunds(payment_id: str, at_least: int = 1, timeout: float = 25) -> list[dict]:
    """Новые записи появляются в списках MCP с задержкой ~9 с."""
    started, items = time.monotonic(), []
    while time.monotonic() - started < timeout:
        items = await yk.mcp_get_refunds(payment_id)
        if len(items) >= at_least:
            return items
        await asyncio.sleep(3)
    return items


def link_of(buttons: list) -> str | None:
    return next((b.url for b in buttons if getattr(b, "url", None)), None)


def links_created(case_id: int) -> int:
    return store.one("SELECT COUNT(*) n FROM payments WHERE case_id=? AND purpose='recovery_link'", case_id)["n"]


async def say(engine: Engine, customer: str, text: str) -> tuple[str, list]:
    before = len(engine.ch.customer)
    async with engine.lock:
        await engine.on_customer_text(store.customer(customer), text)
    new = engine.ch.customer[before:]
    return (new[-1][1], new[-1][2]) if new else ("", [])


# ---------------- сценарии ----------------
async def s_decline(run: Run) -> None:
    """Подтверждённый отказ → ссылка на всю сумму через MCP, привязанная к случаю в ядре."""
    engine, rec = fresh()
    case = await declined_case(engine, rec, run)
    if not case:
        return
    msgs = rec.to("anna")
    url = link_of(msgs[-1][1]) if msgs else None
    run.check("покупатель получил первое сообщение со ссылкой", url, msgs[-1][0][:70] if msgs else "")
    remote = await go_core.get_case(engine.go_case_id(case))
    run.check("ссылка привязана к случаю в ядре на всю сумму",
              remote["active_payment_id"] and remote["remaining_minor"] == round(case["amount"] * 100))
    await engine.tick()
    await engine.tick()
    run.check("повторные опросы не создают второй случай и вторую ссылку",
              store.one("SELECT COUNT(*) n FROM cases WHERE payment_id=?", case["payment_id"])["n"] == 1
              and links_created(case["id"]) == 1 and len(rec.to("anna")) == 1)


async def s_smart(run: Run) -> None:
    """«Напомните через два часа» → задача на точное время → напоминание с той же ссылкой."""
    engine, rec = fresh()
    case = await declined_case(engine, rec, run)
    if not case:
        return
    first_url = link_of(rec.to("anna")[-1][1])
    day = (store.now() + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    store.shift_clock((day - store.now()).total_seconds())  # днём: «через два часа» не попадает в тихие часы
    reply, _ = await say(engine, "anna", "сейчас неудобно, напомните через два часа")
    task = store.one("SELECT * FROM tasks WHERE case_id=? AND kind='agreed_reminder' AND status='pending'", case["id"])
    run.check("агент поставил напоминание на согласованное время", task, reply[:90])
    if not task:
        return
    store.shift_clock(2 * 3600 + 120)
    await engine.tick()
    msgs = rec.to("anna")
    last_url = link_of(msgs[-1][1])
    run.check("в согласованное время пришло напоминание", "напомина" in msgs[-1][0].lower() or last_url, msgs[-1][0][:70])
    run.check("напоминание ведёт на ту же ссылку, новый платёж не создан",
              last_url == first_url and links_created(case["id"]) == 1)
    await engine.tick()
    run.check("второго напоминания нет", len(rec.to("anna")) == len(msgs))


async def s_silence(run: Run) -> None:
    """Покупатель молчит → одно напоминание через заданный интервал, не больше лимита."""
    engine, rec = fresh()
    case = await declined_case(engine, rec, run)
    if not case:
        return
    hours = int(policy.POLICY.get("reminder_after_hours", 24))
    store.shift_clock(hours * 3600 + 120)
    await engine.tick()
    run.check(f"через {hours} ч молчания пришло напоминание", len(rec.to("anna")) == 2,
              rec.to("anna")[-1][0][:70])
    store.shift_clock(hours * 3600 + 120)
    await engine.tick()
    run.check("лимит напоминаний соблюдён (больше не пишем)",
              len(rec.to("anna")) == 1 + int(policy.POLICY.get("max_reminders", 1)))


async def pay_part_by_card(engine: Engine, case: dict, amount: float) -> dict:
    """Вместо оплаты страницы ЮKassa (нужен браузер): снимаем ссылку и списываем ту же сумму с сохранённой
    тестовой карты — ядро зачитывает часть так же, как оплату по ссылке."""
    go_id = engine.go_case_id(case)
    remote = await go_core.get_case(go_id)
    if remote["active_payment_id"]:
        await go_core.detach(go_id, remote["active_payment_id"])
    p = await yk.autopay(CARD_OK, amount, f"Тест: оплата части {amount}", f"e2e-part-{uuid.uuid4().hex[:8]}")
    await go_core.attach(go_id, p["id"])
    return p


async def s_split(run: Run) -> None:
    """Оплата частями в кейсе из ядра: ссылка на половину, зачёт части, напоминание о второй, закрытие."""
    engine, rec = fresh()
    case = await declined_case(engine, rec, run)
    if not case:
        return
    reply, buttons = await say(engine, "anna", "давайте половину сейчас, а половину через неделю")
    tools = [d["tool"] for d in store.all_("SELECT tool FROM decisions WHERE actor='agent' AND case_id=?", case["id"])]
    half = round(case["amount"] / 2, 2)
    remote = await go_core.get_case(engine.go_case_id(case))
    part_url = link_of(buttons)
    run.check("агент разбил оплату на части", "split_payment" in tools, reply[:100])
    active = store.one("SELECT amount FROM payments WHERE payment_id=?", remote["active_payment_id"] or "")
    run.check(f"в ядре активна ссылка на первую часть {half} ₽, ссылка на всю сумму снята",
              active and abs(active["amount"] - half) < 0.01 and part_url
              and store.one("SELECT COUNT(*) n FROM payments WHERE case_id=? AND purpose='superseded'", case["id"])["n"] == 1)
    task = store.one("SELECT * FROM tasks WHERE case_id=? AND kind='remind_link' AND status='pending'", case["id"])
    run.check("напоминание о второй части запланировано", task and abs(task["amount"] - half) < 0.01,
              task and task["due_at"][:10])
    if not task:
        return
    await pay_part_by_card(engine, store.case(case["id"]), half)
    await asyncio.sleep(1)
    await engine.tick()
    remote = await go_core.get_case(engine.go_case_id(case))
    run.check("ядро зачло первую часть, кейс открыт", remote["status"] == "open" and remote["remaining_minor"] == round(half * 100))
    run.check("покупателю: «получили, осталось»", "Осталось" in rec.to("anna")[-1][0], rec.to("anna")[-1][0][:80])
    store.shift_clock((datetime.fromisoformat(task["due_at"]) - store.now()).total_seconds() + 60)
    await engine.tick()
    second_url = link_of(rec.to("anna")[-1][1])
    run.check("в назначенный день пришла ссылка на вторую часть", second_url and second_url != part_url,
              rec.to("anna")[-1][0][:70])
    await pay_part_by_card(engine, store.case(case["id"]), half)
    await asyncio.sleep(1)
    await engine.tick()
    remote = await go_core.get_case(engine.go_case_id(case))
    run.check("после второй части кейс закрыт и в ядре, и у агента",
              remote["status"] == "paid" and store.case(case["id"])["status"] == "paid")
    run.check("покупатель получил «оплата получена»", "получена" in rec.to("anna")[-1][0], rec.to("anna")[-1][0][:60])


async def agree_retry(engine: Engine, rec: Recorder, run: Run, case: dict) -> dict | None:
    day = (store.now() + timedelta(days=3)).date()
    reply, _ = await say(engine, "anna", f"спишите с карты {day:%d.%m}, к этому дню деньги будут")
    task = store.one("SELECT * FROM tasks WHERE case_id=? AND kind='retry' AND status='pending'", case["id"])
    run.check("агент договорился о повторе списания с карты", task, reply[:100])
    notice = store.one("SELECT * FROM tasks WHERE case_id=? AND kind='retry_notice' AND status='pending'", case["id"])
    run.check("запланировано предупреждение накануне", notice, notice and notice["due_at"][:16])
    return task


async def s_retry_fail(run: Run) -> None:
    """Повтор списания в согласованный день не прошёл → предупреждение накануне, сообщение агента, ссылка."""
    engine, rec = fresh()
    case = await declined_case(engine, rec, run)
    if not case:
        return
    task = await agree_retry(engine, rec, run, case)
    if not task:
        return
    due = datetime.fromisoformat(task["due_at"])
    store.shift_clock((due - timedelta(days=1) - store.now()).total_seconds() + 60)
    before = len(rec.to("anna"))
    await engine.tick()
    run.check("накануне покупатель получил предупреждение", len(rec.to("anna")) == before + 1
              and "повторим" in rec.to("anna")[-1][0], rec.to("anna")[-1][0][:80])
    store.shift_clock((due - store.now()).total_seconds() + 60)
    await engine.tick()
    retries = store.all_("SELECT status FROM payments WHERE case_id=? AND purpose='retry'", case["id"])
    run.check("в согласованный день прошла одна попытка списания через MCP", len(retries) == 1, str(retries))
    run.check("менеджер получил итог повтора", any("Повтор списания" in m and "не прошёл" in m for m in rec.manager))
    run.check("агент написал покупателю, что делать дальше", len(rec.to("anna")) == before + 2, rec.to("anna")[-1][0][:90])
    remote = await go_core.get_case(engine.go_case_id(case))
    run.check("кейс в ядре открыт, долг не изменился", remote["status"] == "open"
              and remote["remaining_minor"] == round(case["amount"] * 100))


async def s_retry_success(run: Run) -> None:
    """Повтор списания прошёл (покупатель привязал рабочую карту) → ядро зачло, кейс закрыт, «спасибо»."""
    engine, rec = fresh()
    case = await declined_case(engine, rec, run)
    if not case:
        return
    task = await agree_retry(engine, rec, run, case)
    if not task:
        return
    store.run("UPDATE cases SET method_id=? WHERE id=?", CARD_OK, case["id"])  # к дню списания деньги на карте есть
    store.shift_clock((datetime.fromisoformat(task["due_at"]) - store.now()).total_seconds() + 60)
    await engine.tick()
    remote = await go_core.get_case(engine.go_case_id(case))
    run.check("ядро зачло повтор списания и закрыло кейс", remote["status"] == "paid", f"остаток {remote['remaining_minor']}")
    run.check("агент закрыл случай и поблагодарил", store.case(case["id"])["status"] == "paid"
              and "получена" in rec.to("anna")[-1][0], rec.to("anna")[-1][0][:60])
    run.check("менеджер получил итог повтора", any("прошёл" in m and "Повтор" in m for m in rec.manager))


async def s_retry_manager(run: Run) -> None:
    """Повтор с подтверждением менеджера; после отписки повтор не выполняется."""
    from . import overrides
    engine, rec = fresh()
    overrides.save("policy", {"retry_needs_manager": True})
    try:
        case = await declined_case(engine, rec, run)
        if not case:
            return
        task = await agree_retry(engine, rec, run, case)
        if not task:
            return
        store.run("UPDATE cases SET method_id=? WHERE id=?", CARD_OK, case["id"])
        store.shift_clock((datetime.fromisoformat(task["due_at"]) - store.now()).total_seconds() + 60)
        await engine.tick()
        appr = store.one("SELECT * FROM approvals WHERE kind='retry' AND status='pending'")
        run.check("в день списания повтор ждёт подтверждения менеджера, денег не списано", appr
                  and not store.all_("SELECT 1 FROM payments WHERE case_id=? AND purpose='retry'", case["id"]))
        if appr:
            await engine.approve(appr["id"], True)
            remote = await go_core.get_case(engine.go_case_id(case))
            run.check("после подтверждения списание прошло, кейс закрыт", remote["status"] == "paid")
        # отписка до даты повтора: списания нет
        engine2, rec2 = fresh()
        overrides.save("policy", {"retry_needs_manager": False})
        case2 = await declined_case(engine2, rec2, run)
        task2 = case2 and await agree_retry(engine2, rec2, run, case2)
        if task2:
            await say(engine2, "anna", "передумала, отпишите меня и ничего не списывайте")
            store.shift_clock((datetime.fromisoformat(task2["due_at"]) - store.now()).total_seconds() + 60)
            await engine2.tick()
            run.check("после отписки повтор не выполнен", not store.all_(
                "SELECT 1 FROM payments WHERE case_id=? AND purpose='retry'", case2["id"]))
    finally:
        overrides.save("policy", {"retry_needs_manager": False})


async def s_refund(run: Run) -> None:
    """«Верните деньги и отпишите» → отписка сразу, заявка, подтверждение менеджера, возврат через MCP."""
    engine, rec = fresh()
    p = await shop_autopay("boris", CARD_OK, 10, "Подписка «Аналитик данных», декабрь")
    store.run("INSERT INTO payments(payment_id,customer_id,kind,purpose,amount,description,status,created_at)"
              " VALUES(?,?,?,?,?,?,?,?)", p["id"], "boris", "autopay", "history", 10, p["description"], p["status"],
              store.ts())
    run.check("у покупателя есть оплаченное списание", p["status"] == "succeeded", p["id"][:8])
    reply, _ = await say(engine, "boris", "верните деньги за последнее списание и отпишите меня")
    tools = [d["tool"] for d in store.all_("SELECT tool FROM decisions WHERE actor='agent'")]
    run.check("агент отписал покупателя и оформил заявку", {"stop_autopayments", "request_refund"} <= set(tools),
              ", ".join(tools))
    run.check("автосписания отключены сразу", store.customer("boris")["opted_out"] == 1)
    appr = store.one("SELECT * FROM approvals WHERE status='pending'")
    if not run.check("заявка ждёт менеджера, деньги ещё не ушли", appr):
        return
    note = await engine.approve(appr["id"], True)
    refunds = await wait_refunds(p["id"])
    run.check("после подтверждения менеджера возврат прошёл (видно в MCP get_refunds)",
              any(r["status"] in ("succeeded", "pending") for r in refunds), note[:70])
    run.check("покупатель получил сообщение о возврате", "Возврат" in rec.to("boris")[-1][0])
    again = await engine.approve(appr["id"], True)
    run.check("повторное подтверждение не делает второй возврат",
              "уже обработана" in again and len(await wait_refunds(p["id"], at_least=len(refunds))) == len(refunds))


async def s_attach_failure(run: Run) -> None:
    """Сбой при привязке ссылки к ядру → повтор берёт уже созданный платёж, второй не создаётся."""
    engine, rec = fresh()
    real_attach, calls = go_core.attach, {"n": 0}

    async def flaky(case_id, payment_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise yk.YooKassaError("Go API недоступен или вернул неверный ответ.")
        await real_attach(case_id, payment_id)

    go_core.attach = flaky
    try:
        case = await declined_case(engine, rec, run)
        if not case:
            return
        url, _ = await engine.pay_link(store.case(case["id"]))
        remote = await go_core.get_case(engine.go_case_id(case))
        run.check("после сбоя ссылка привязалась со второй попытки", remote["active_payment_id"] and url)
        run.check("создан ровно один платёж для ссылки", links_created(case["id"]) == 1)
    finally:
        go_core.attach = real_attach


async def s_pending(run: Run) -> None:
    """Брошенная оплата на сайте → ядро открывает случай через заданный срок → одно напоминание по исходной ссылке."""
    engine, rec = fresh()
    print("   (ждём срок незавершённой оплаты в ядре — CORE_PENDING_REMINDER_MINUTES)", flush=True)
    note = await engine.simulate("checkout", "anna")
    original = store.one("SELECT * FROM payments WHERE purpose='order' ORDER BY created_at DESC LIMIT 1")
    run.check("покупатель начал оплату на сайте (платёж pending)", original and original["status"] == "pending", note[:60])
    await engine.tick()  # регистрирует исходный платёж в ядре
    remote = await wait_go_case(original["payment_id"], timeout=180)
    if not run.check("ядро открыло случай по незавершённой оплате", remote, remote and str(remote.get("next_action"))):
        return
    await engine.tick()
    await engine.tick()
    msgs = rec.to("anna")
    run.check("покупатель получил одно напоминание", len(msgs) == 1, msgs[-1][0][:70] if msgs else "")
    run.check("напоминание ведёт на исходную ссылку — новый платёж не создан",
              msgs and link_of(msgs[-1][1]) == original["url"] and links_created(store.one(
                  "SELECT id FROM cases WHERE payment_id=?", original["payment_id"])["id"]) == 0)


SCENARIOS = {
    "decline": ("Отказ автосписания → ссылка через MCP, привязанная к ядру", s_decline),
    "smart": ("Умное напоминание в согласованное время", s_smart),
    "silence": ("Повтор при молчании и лимит", s_silence),
    "split": ("Оплата частями: часть, напоминание о второй, закрытие", s_split),
    "retry_fail": ("Повтор списания не прошёл: предупреждение, сообщение агента", s_retry_fail),
    "retry_ok": ("Повтор списания прошёл: ядро зачло, кейс закрыт", s_retry_success),
    "retry_manager": ("Повтор с подтверждением менеджера; отписка отменяет повтор", s_retry_manager),
    "refund": ("Отписка и возврат через менеджера", s_refund),
    "attach": ("Сбой привязки ссылки не создаёт второй платёж", s_attach_failure),
    "pending": ("Брошенная оплата → напоминание по исходной ссылке", s_pending),
}


async def main(names: list[str]) -> None:
    if not GO_CORE_URL:
        sys.exit("Нужен GO_CORE_URL запущенного ядра.")
    print(f"MCP: {MCP_URL} | возможности: {await yk.mcp_capabilities()}\nЯдро: {GO_CORE_URL}\n")
    runs = []
    for name in names or list(SCENARIOS):
        title, fn = SCENARIOS[name]
        print(f"▶ {title}", flush=True)
        run = Run(title)
        started = time.monotonic()
        try:
            await fn(run)
        except Exception as e:  # noqa: BLE001
            run.check("сценарий дошёл до конца", False, repr(e)[:200])
        print(f"   ({time.monotonic() - started:.0f} с)\n", flush=True)
        runs.append(run)
    ok = sum(1 for r in runs if r.checks and all(c[1] for c in r.checks))
    print(f"Итого: {ok} из {len(runs)} сценариев без замечаний, "
          f"{sum(c[1] for r in runs for c in r.checks)} из {sum(len(r.checks) for r in runs)} проверок.")
    lines = ["# Сквозная проверка сценариев", "", f"Ядро Go + оркестратор + тестовый магазин ЮKassa ({MCP_URL}).", ""]
    for r in runs:
        lines.append(f"## {'✅' if r.checks and all(c[1] for c in r.checks) else '❌'} {r.name}")
        lines += [f"- {'✅' if okc else '❌'} {t}{' — ' + d.replace(chr(10), ' ') if d else ''}" for t, okc, d in r.checks]
        lines.append("")
    (ROOT.parent / "docs" / "e2e_report.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
