"""Жизненный цикл случая. Всё, что двигает деньги или считает суммы и даты, — здесь, в коде.

Кнопки покупателя и инструменты модели вызывают одни и те же действия, поэтому проверки одинаковы.
При подключённом ядре Go поставляет открытые случаи и подтверждает итоговую оплату.
"""
import asyncio
import json
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Protocol

from . import go_core, overrides, policy, reminders, store
from . import yookassa as yk
from .policy import Button
from .settings import GO_CORE_URL, POLICY, TEMPLATES


class Channel(Protocol):
    async def send(self, customer: dict, text: str, buttons: list[Button]) -> None: ...
    async def to_manager(self, text: str, buttons: list[Button], case_id: int | None = None) -> None: ...


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


class Engine:
    def __init__(self, channel: Channel):
        overrides.apply()  # правки из чата и мини-приложения поверх config/company.yaml
        self.ch = channel
        self.lock = asyncio.Lock()
        self.link_lock = asyncio.Lock()
        self.brain = None  # подключается в brain.attach(), чтобы не было циклического импорта

    # ================= доставка =================
    async def deliver(self, case: dict, text: str, buttons: list[Button] | None = None, role: str = "agent") -> None:
        customer = store.customer(case["customer_id"])
        buttons = buttons or []
        if customer.get("tg_chat_id"):
            await self.ch.send(customer, text, buttons)
            channel = "telegram"
        else:  # Telegram не привязан — письмо (в демо показываем его менеджеру)
            links = "\n".join(f"[{b.label}] {b.url or 'кнопка на странице восстановления'}" for b in buttons)
            await self.ch.to_manager(f"📧 Письмо для {customer.get('email')}:\n\n{text}\n\n{links}", [], case["id"])
            channel = "email"
        store.add_message(case["id"], role, text, channel)

    async def proactive(self, case: dict, text: str, buttons: list[Button] | None = None) -> None:
        """Сообщение не в ответ покупателю: уважаем тихие часы и отказ от рассылки."""
        customer = store.customer(case["customer_id"])
        if customer.get("opted_out") and case["reason_group"] != "request":
            store.log_decision(case["id"], "code", "proactive_skip", {}, "покупатель отказался — молчим", False)
            return
        if policy.is_quiet():
            payload = json.dumps({"text": text, "buttons": [b.__dict__ for b in buttons or []]}, ensure_ascii=False)
            store.run("INSERT INTO tasks(case_id,kind,due_at,payload,created_at) VALUES(?,?,?,?,?)",
                      case["id"], "notify", _iso(policy.quiet_end()), payload, store.ts())
            return
        await self.deliver(case, text, buttons)

    # ================= поиск отказов =================
    async def scan(self) -> None:
        if GO_CORE_URL:
            await self.sync_go_cases()
            return
        since = _iso(datetime.now(timezone.utc) - timedelta(days=3)).replace("+00:00", "Z")
        for p in await yk.mcp_list_payments("canceled", since):
            if store.one("SELECT 1 AS x FROM seen WHERE payment_id=?", p["id"]):
                continue
            known = store.one("SELECT * FROM payments WHERE payment_id=?", p["id"]) or await self.adopt(p["id"])
            store.run("INSERT OR IGNORE INTO seen(payment_id) VALUES(?)", p["id"])
            if not known:  # платёж не нашего покупателя (нет metadata.customer_id) — не трогаем
                continue
            if known["case_id"]:  # брошенная оплата отменилась (~через час) — теперь известна причина
                await self.enrich_reason(known)
            elif known["purpose"] in ("subscription", "order"):
                await self.open_case(p["id"], known)

        # оплаты на сайте магазина, которые ещё висят: запоминаем, чтобы через порог открыть «брошенную оплату»
        for p in await yk.mcp_list_payments("pending", since):
            if store.one("SELECT 1 AS x FROM seen WHERE payment_id=?", p["id"]) or \
                    store.one("SELECT 1 AS x FROM payments WHERE payment_id=?", p["id"]):
                continue
            if not await self.adopt(p["id"]):
                store.run("INSERT OR IGNORE INTO seen(payment_id) VALUES(?)", p["id"])

        # платёж на форме висит дольше порога — покупатель ушёл (причину ЮKassa наружу не отдаёт)
        threshold = store.now() - timedelta(minutes=int(POLICY["abandoned_after_min"]))
        for row in store.all_("SELECT * FROM payments WHERE purpose='order' AND status='pending' AND case_id IS NULL"):
            if _parse(row["created_at"]) > threshold:
                continue
            live = await yk.mcp_get_payment(row["payment_id"])
            store.run("UPDATE payments SET status=? WHERE payment_id=?", live["status"], row["payment_id"])
            if live["status"] == "pending":
                await self.open_case(row["payment_id"], row, reason="abandoned")
            elif live["status"] == "succeeded":
                store.run("INSERT OR IGNORE INTO seen(payment_id) VALUES(?)", row["payment_id"])

        # наши ссылки и брошенные оплаты со случаем: оплатил ли покупатель
        for row in store.all_("SELECT * FROM payments WHERE status='pending' AND case_id IS NOT NULL AND "
                              "purpose IN ('recovery_link','split_part','order')"):
            live = await yk.mcp_get_payment(row["payment_id"], row["case_id"])
            if live["status"] != "pending":
                store.run("UPDATE payments SET status=? WHERE payment_id=?", live["status"], row["payment_id"])
                store.run("INSERT OR IGNORE INTO seen(payment_id) VALUES(?)", row["payment_id"])
            if live["status"] == "succeeded":
                await self.on_paid(store.case(row["case_id"]), float(live["amount"]["value"]))

    async def adopt(self, payment_id: str) -> dict | None:
        """Платёж, созданный сайтом магазина: покупателя берём из metadata.customer_id (магазин добавляет его
        при создании платежа). MCP metadata не отдаёт, поэтому — API."""
        miss = store.kv_get(f"adopt_miss:{payment_id}")
        if miss and (store.now() - datetime.fromisoformat(miss)).total_seconds() < 600:
            return None  # недавно уже искали — не дёргаем API на каждом опросе
        try:
            full = await yk.api_get_payment(payment_id)
        except yk.YooKassaError:
            return None
        customer_id = str((full.get("metadata") or {}).get("customer_id") or "")
        if not customer_id or not store.customer(customer_id):
            store.kv_set(f"adopt_miss:{payment_id}", store.ts())
            return None
        method = full.get("payment_method") or {}
        autopay = not full.get("confirmation")  # автосписание по сохранённой карте идёт без участия покупателя
        store.run("INSERT OR IGNORE INTO payments(payment_id,customer_id,kind,purpose,amount,description,status,method_id,url,"
                  "created_at) VALUES(?,?,?,?,?,?,?,?,?,?)", payment_id, customer_id, "autopay" if autopay else "checkout",
                  "subscription" if autopay else "order", float(full["amount"]["value"]), full.get("description"),
                  full["status"], method.get("id") if method.get("saved") else None,
                  (full.get("confirmation") or {}).get("confirmation_url"), store.ts())
        store.log_decision(0, "code", "adopt_payment", {"payment_id": payment_id, "customer_id": customer_id},
                           "платёж магазина связан с покупателем по metadata", True)
        return store.one("SELECT * FROM payments WHERE payment_id=?", payment_id)

    async def sync_go_cases(self) -> None:
        for order in store.all_("SELECT payment_id FROM payments WHERE purpose='order' AND status='pending' "
                                "AND NOT EXISTS (SELECT 1 FROM kv WHERE k='go_registered:' || payment_id)"):
            try:
                await self.register_go_order(order["payment_id"])
            except yk.YooKassaError as exc:
                store.log_call("go", "register_original", None, False, str(exc))

        active = set()
        for remote in await go_core.open_cases():
            active.add(remote["id"])
            original = remote["original_payment_id"]
            known = store.one("SELECT * FROM payments WHERE payment_id=?", original)
            if not known and remote["currency"] == "RUB":
                known = await self.adopt(original)  # платёж сайта магазина: покупатель из metadata.customer_id
                if known:
                    store.kv_set(f"go_registered:{original}", "1")  # ядро о нём уже знает
            if not known or remote["currency"] != "RUB":
                continue
            store.run("INSERT OR IGNORE INTO go_cases VALUES(?,?)", original, remote["id"])
            if not known["case_id"]:
                known["amount"] = remote["amount_minor"] / 100
                await self.open_case(original, known, reason=remote["cancellation_reason"] or "abandoned")
            elif remote["cancellation_reason"]:
                case = store.case(known["case_id"])
                if case and case["reason"] == "abandoned":
                    reason = remote["cancellation_reason"]
                    store.update_case(case["id"], reason=reason, reason_group=policy.group_of(reason))
                    store.run("UPDATE payments SET status='canceled' WHERE payment_id=?", original)
                    store.run("UPDATE tasks SET status='canceled' WHERE case_id=? AND kind='pending_reminder' "
                              "AND status='pending'", case["id"])
            if known["case_id"]:
                case = store.case(known["case_id"])
                if case and case["status"] == "open":
                    await self.apply_go_progress(case, remote)

        for case in store.all_("SELECT c.*, g.go_case_id FROM cases c JOIN go_cases g "
                               "ON c.payment_id=g.original_payment_id WHERE c.status='open'"):
            if case["go_case_id"] in active:
                continue
            remote = await go_core.get_case(case["go_case_id"])
            if remote["status"] == "paid":
                if case["reason"] == "abandoned":
                    store.run("UPDATE payments SET status='succeeded' WHERE payment_id=?", case["payment_id"])
                await self.on_paid(case, policy.remaining(case))
                await self.handle_overpaid(store.case(case["id"]), remote)
            elif remote["status"] == "closed":
                store.update_case(case["id"], status="closed", closed_at=store.ts())

        # уже закрытые кейсы: покупатель мог оплатить снятую ссылку позже — это переплата
        recent = _iso(store.now() - timedelta(days=3))
        for case in store.all_("SELECT c.*, g.go_case_id FROM cases c JOIN go_cases g ON c.payment_id=g.original_payment_id "
                               "WHERE c.status='paid' AND c.closed_at>=?", recent):
            await self.handle_overpaid(case, await go_core.get_case(case["go_case_id"]))

    async def apply_go_progress(self, case: dict, remote: dict) -> None:
        """Ядро зачло часть долга (оплата частями) — сообщаем покупателю, сколько осталось."""
        left = round(remote["remaining_minor"] / 100, 2)
        if left < policy.remaining(case) - 0.004:
            await self.on_paid(case, round(policy.remaining(case) - left, 2))
        await self.handle_overpaid(store.case(case["id"]), remote)

    async def handle_overpaid(self, case: dict, remote: dict) -> None:
        """Оплатили снятую ссылку сверх остатка: ядро зафиксировало переплату — заявка менеджеру на возврат."""
        over = round((remote.get("overpaid_minor") or 0) / 100, 2)
        seen = float(store.kv_get(f"overpaid_seen:{case['id']}", "0"))
        if over <= seen + 0.004:
            return
        store.kv_set(f"overpaid_seen:{case['id']}", over)
        extra = round(over - seen, 2)
        target = None
        for row in reversed(store.all_("SELECT payment_id FROM payments WHERE case_id=? AND purpose IN "
                                       "('recovery_link','split_part','superseded') ORDER BY created_at", case["id"])):
            live = await yk.mcp_get_payment(row["payment_id"], case["id"])
            if live["status"] == "succeeded" and float(live["amount"]["value"]) >= extra:
                target = row["payment_id"]
                break
        customer = store.customer(case["customer_id"])
        text = (f"⚠️ Переплата {policy.fmt_amount(extra)} ₽ по случаю #{case['id']}, {customer['name']}: "
                f"оплачена ссылка, которую заменили оплатой частями.")
        buttons = []
        if target:
            payload = json.dumps({"payment_id": target, "amount": extra, "reason": "Переплата: оплачена заменённая ссылка"},
                                 ensure_ascii=False)
            approval_id = store.run("INSERT INTO approvals(case_id,kind,payload,created_at) VALUES(?,?,?,?)",
                                    case["id"], "refund", payload, store.ts())
            buttons = [Button(f"Вернуть {policy.fmt_amount(extra)} ₽", f"a:{approval_id}:ok"),
                       Button("Отклонить", f"a:{approval_id}:no")]
        else:
            text += " Платёж для возврата не найден — проверьте в личном кабинете ЮKassa."
        await self.ch.to_manager(text, buttons, case["id"])

    async def register_go_order(self, payment_id: str) -> None:
        await go_core.register_original(payment_id)
        store.kv_set(f"go_registered:{payment_id}", "1")

    async def bind_go_customer(self, go_case_id: str, customer_id: str) -> str:
        async with self.lock:
            customer = store.customer(customer_id)
            if not customer or not customer["tg_chat_id"]:
                return "Сначала привяжите Telegram тестового покупателя через /links."
            remote = await go_core.get_case(go_case_id)
            if remote["status"] != "open" or remote["currency"] != "RUB":
                return "Нужен открытый кейс в RUB."
            original = remote["original_payment_id"]
            store.run("INSERT OR IGNORE INTO payments(payment_id,customer_id,kind,purpose,amount,description,status,created_at)"
                      " VALUES(?,?,?,?,?,?,?,?)", original, customer_id, "checkout", "order",
                      remote["amount_minor"] / 100, "Заказ из Go",
                      "canceled" if remote["cancellation_reason"] else "pending", store.ts())
            store.kv_set(f"go_registered:{original}", "1")
            known = store.one("SELECT * FROM payments WHERE payment_id=?", original)
            if known["customer_id"] != customer_id:
                return "Исходный платёж уже связан с другим покупателем."
            await self.sync_go_cases()
            return f"Кейс Go #{go_case_id} связан с {customer_id}."

    def go_case_id(self, case: dict) -> str | None:
        if not GO_CORE_URL:
            return None
        row = store.one("SELECT go_case_id FROM go_cases WHERE original_payment_id=?", case["payment_id"])
        return row["go_case_id"] if row else None

    async def enrich_reason(self, known: dict) -> None:
        store.run("UPDATE payments SET status='canceled' WHERE payment_id=?", known["payment_id"])
        case = store.case(known["case_id"])
        if not case or case["reason"] != "abandoned":
            return
        try:
            details = (await yk.api_get_payment(known["payment_id"], case["id"])).get("cancellation_details") or {}
        except yk.YooKassaError:
            return
        reason = details.get("reason", "abandoned")
        store.update_case(case["id"], reason=reason, party=details.get("party"))
        store.log_decision(case["id"], "code", "enrich_reason", {"reason": reason}, "причина пришла после отмены", True)

    async def open_case(self, payment_id: str, known: dict, reason: str | None = None) -> None:
        customer = store.customer(known["customer_id"])
        party = None
        if reason is None:  # причину отказа даёт только API (MCP её не отдаёт)
            try:
                full = await yk.api_get_payment(payment_id)
                details = full.get("cancellation_details") or {}
                reason, party = details.get("reason", "unknown"), details.get("party")
            except yk.YooKassaError:
                reason = "unknown"
        group = policy.group_of(reason)
        case_id = store.run(
            "INSERT INTO cases(customer_id,payment_id,kind,amount,description,product,reason,reason_group,party,"
            "method_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            customer["id"], payment_id, known["kind"], known["amount"], known["description"], customer["product"],
            reason, group, party, known.get("method_id") or customer.get("method_id"), store.ts(), store.ts())
        store.run("UPDATE payments SET case_id=?, status='canceled' WHERE payment_id=?", case_id, payment_id) \
            if reason != "abandoned" else store.run("UPDATE payments SET case_id=? WHERE payment_id=?", case_id, payment_id)
        case = store.case(case_id)
        store.log_decision(case_id, "code", "open_case", {"reason": reason, "group": group}, "случай заведён", True)
        await self.ch.to_manager(f"🆕 Случай #{case_id}: {customer['name']}, {policy.fmt_amount(case['amount'])} ₽, "
                                 f"{reason} — {policy.REASON_RU.get(reason, '')}", [], case_id)

        if self.go_case_id(case) and customer["opted_out"]:
            return
        if self.go_case_id(case) and reason == "abandoned":
            due = policy.quiet_end() if policy.is_quiet() else store.now()
            store.run("INSERT INTO tasks(case_id,kind,due_at,created_at) VALUES(?,?,?,?)",
                      case_id, "pending_reminder", _iso(due), store.ts())
            return

        if group == "technical" and case["method_id"] and POLICY.get("silent_retry_technical"):
            if await self.autopay(case, "silent"):
                return
            store.update_case(case_id, reason_group="unclear")
            case = store.case(case_id)

        if self.go_case_id(case) and policy.is_quiet():
            text, buttons = policy.first_message(case, customer)
        else:
            text, buttons = await self.first_message(case)
        if case["amount"] > float(POLICY["manager_threshold_rub"]):
            store.kv_set(f"draft:{case_id}", text)
            store.update_case(case_id, manager_touched=1)
            await self.ch.to_manager(f"💡 Подсказка (сумма выше порога), случай #{case_id}:\n\n{text}",
                                     [Button("Отправить", f"m:send:{case_id}")], case_id)
        else:
            await self.proactive(case, text, buttons)
        if int(POLICY.get("max_reminders", 0)) > 0:
            due = store.now() + timedelta(hours=int(POLICY["reminder_after_hours"]))
            store.run("INSERT INTO tasks(case_id,kind,due_at,created_at) VALUES(?,?,?,?)",
                      case_id, "reminder", _iso(due), store.ts())

    # ================= действия (кнопки и инструменты модели) =================
    async def make_link(self, case: dict, amount: float | None = None, purpose: str = "recovery_link") -> tuple[str, float]:
        go_case_id = self.go_case_id(case)
        if go_case_id:
            async with self.link_lock:
                return await self.make_go_link(case, go_case_id, amount)
        amount = round(amount if amount is not None else policy.remaining(case), 2)
        if amount <= 0:
            raise ValueError("Долг уже оплачен.")
        description = f"«{case['product']}»: оплата по заказу {case['payment_id'][:8]}"
        save_card = POLICY.get("link_via") == "api" or case["reason_group"] == "other_method"
        if save_card:  # новая карта нужна для следующих автосписаний — MCP сохранять карту не умеет
            p = await yk.payment_link_saving_card(amount, description, f"case{case['id']}-link-{secrets.token_hex(4)}", case["id"])
            url = p["confirmation"]["confirmation_url"]
        else:
            p = await yk.mcp_create_payment(amount, description, case["id"])
            url = p["confirmation_url"]
        store.run("INSERT INTO payments(payment_id,customer_id,kind,purpose,amount,description,status,case_id,url,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?,?,?)", p["id"], case["customer_id"], "checkout", purpose, amount,
                  description, "pending", case["id"], url, store.ts())
        return url, amount

    async def make_go_link(self, case: dict, go_case_id: str, amount: float | None) -> tuple[str, float]:
        remote = await go_core.get_case(go_case_id)
        remaining = round(remote["remaining_minor"] / 100, 2)
        if remote["status"] != "open" or remaining <= 0:
            raise ValueError("Долг уже закрыт.")
        amount = remaining if amount is None else round(amount, 2)
        if amount <= 0 or amount > remaining + 0.004:
            raise ValueError("Сумма ссылки больше остатка долга.")
        purpose = "recovery_link" if abs(amount - remaining) < 0.005 else "split_part"
        key = f"go_link_candidate:{go_case_id}"
        candidate = store.kv_get(key)
        active = remote["active_payment_id"]
        if active:
            row = store.one("SELECT url, amount FROM payments WHERE payment_id=?", active)
            saved = json.loads(candidate) if candidate else None
            if saved and saved["id"] == active:
                url, active_amount = saved["confirmation_url"], saved.get("amount", amount)
                self.save_go_link(case, saved, active_amount, purpose)
                store.run("DELETE FROM kv WHERE k=?", key)
            elif row:
                url, active_amount = row["url"], row["amount"]
            else:
                live = await yk.mcp_get_payment(active, case["id"])
                url, active_amount = live.get("confirmation_url"), float(live["amount"]["value"])
            if abs(active_amount - amount) < 0.005:
                if not url:
                    raise ValueError("У активной попытки пока нет ссылки.")
                return url, active_amount
            if active == remote["original_payment_id"]:
                raise ValueError("Пока открыта исходная оплата, сумму изменить нельзя — дай её ссылку.")
            # Нужна другая сумма (например, часть вместо всей суммы): снимаем неоплаченную попытку в ядре.
            await go_core.detach(go_case_id, active)
            store.run("UPDATE payments SET purpose='superseded' WHERE payment_id=?", active)
            store.log_decision(case["id"], "code", "detach_link", {"payment_id": active}, "ссылка заменена", True)
            remote = await go_core.get_case(go_case_id)
        if remote["next_action"] != "offer_payment_link":
            raise ValueError("Go пока не разрешает создать новую ссылку.")

        # Храним созданную ссылку до PUT, чтобы сетевой сбой не породил ещё один платёж.
        saved = json.loads(candidate) if candidate else None
        if saved and abs(saved.get("amount", amount) - amount) < 0.005:
            p = saved
        else:
            note = "" if purpose == "recovery_link" else " (часть)"
            p = await yk.mcp_create_payment(amount, f"Оплата заказа {case['payment_id'][:8]}{note}", case["id"])
            store.kv_set(key, json.dumps({"id": p["id"], "confirmation_url": p["confirmation_url"], "amount": amount}))
        await go_core.attach(go_case_id, p["id"])
        self.save_go_link(case, p, amount, purpose)
        store.run("DELETE FROM kv WHERE k=?", key)
        return p["confirmation_url"], amount

    def save_go_link(self, case: dict, p: dict, amount: float, purpose: str = "recovery_link") -> None:
        store.run("INSERT OR IGNORE INTO payments(payment_id,customer_id,kind,purpose,amount,status,case_id,url,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?,?)", p["id"], case["customer_id"], "checkout", purpose,
                  amount, "pending", case["id"], p["confirmation_url"], store.ts())

    async def pay_link(self, case: dict) -> tuple[str, float]:
        """Ссылка на остаток долга: живую неоплаченную переиспользуем, иначе создаём через MCP."""
        if self.go_case_id(case):
            return await self.make_link(case)
        # Брошенная оплата на сайте: исходный платёж ещё pending (ЮKassa отменит его сама ~через час) и по
        # его ссылке можно заплатить. Новая ссылка рядом с живой = риск двойной оплаты, поэтому даём исходную.
        original = store.one("SELECT url, amount FROM payments WHERE payment_id=? AND purpose='order' AND status='pending'",
                             case["payment_id"])
        if original and original["url"] and not case["paid"]:
            return original["url"], original["amount"]
        row = store.one("SELECT url, amount FROM payments WHERE case_id=? AND purpose='recovery_link' AND status='pending' "
                        "AND amount=? ORDER BY created_at DESC LIMIT 1", case["id"], policy.remaining(case))
        if row and row["url"]:
            return row["url"], row["amount"]
        return await self.make_link(case)

    async def first_message(self, case: dict) -> tuple[str, list[Button]]:
        customer = store.customer(case["customer_id"])
        try:
            url, _ = await self.pay_link(case)
        except (yk.YooKassaError, ValueError):
            url = None  # кнопка тогда создаст ссылку по нажатию
        return policy.first_message(case, customer, url)

    def schedule(self, case: dict, when: date) -> str:
        customer = store.customer(case["customer_id"])
        if self.go_case_id(case) and not (case["method_id"] and not customer["opted_out"]):
            return ("ОТКАЗ: сохранённой карты нет — повторить списание нельзя. Договорись о напоминании "
                    "(schedule_reminder) или дай ссылку на оплату.")
        if not POLICY.get("allow_postpone", True):
            return "ОТКАЗ: правила магазина не разрешают переносить оплату."
        error = policy.check_postpone(case, when)
        if error:
            return "ОТКАЗ: " + error
        customer = store.customer(case["customer_id"])
        due = datetime.combine(when, datetime.min.time(), tzinfo=store.TZ).replace(hour=10)
        if case["method_id"] and not customer["opted_out"]:
            kind, what = "retry", "повторим списание с сохранённой карты"
        else:
            kind, what = "remind_link", "пришлём ссылку на оплату"
        store.run("INSERT INTO tasks(case_id,kind,due_at,amount,created_at) VALUES(?,?,?,?,?)",
                  case["id"], kind, _iso(due), policy.remaining(case), store.ts())
        notice = ""
        if kind == "retry":  # предупреждаем о списании накануне — покупатель успеет пополнить карту или отказаться
            notice_at = due - timedelta(days=1)
            if notice_at > store.now() + timedelta(hours=1):
                store.run("INSERT INTO tasks(case_id,kind,due_at,amount,created_at) VALUES(?,?,?,?,?)",
                          case["id"], "retry_notice", _iso(notice_at), policy.remaining(case), store.ts())
                notice = " Накануне пришлём напоминание."
        store.run("UPDATE tasks SET status='canceled' WHERE case_id=? AND kind IN ('reminder','agreed_reminder') "
                  "AND status='pending'", case["id"])
        store.update_case(case["id"], postpones=case["postpones"] + 1)
        return f"Готово: {when:%d.%m.%Y} в 10:00 {what} на {policy.fmt_amount(policy.remaining(case))} ₽.{notice}"

    async def schedule_reminder(self, case: dict, raw_time: str) -> str:
        go_case_id = self.go_case_id(case)
        customer = store.customer(case["customer_id"])
        if not go_case_id or case["status"] != "open" or case["mode"] != "agent" or customer["opted_out"]:
            raise ValueError("Для этого случая нельзя поставить напоминание.")
        when = reminders.validate_time(raw_time, store.now())
        remote = await go_core.get_case(go_case_id)
        if remote["status"] != "open" or not (remote["active_payment_id"] or remote["next_action"] == "offer_payment_link"):
            raise ValueError("Сейчас для этого заказа нет доступной оплаты.")
        confirmation = reminders.settings()["confirmation"].format(when=reminders.format_when(when))

        # Повтор той же договорённости не тратит лимит. Новое время заменяет прежнее.
        due = _iso(when)
        db = store.db()
        db.execute("BEGIN IMMEDIATE")
        try:
            current = store.one("SELECT due_at FROM tasks WHERE case_id=? AND kind='agreed_reminder' "
                                "AND status='pending'", case["id"])
            if not current or current["due_at"] != due:
                if store.case(case["id"])["postpones"] >= int(POLICY["max_postpones"]):
                    raise ValueError("Для этого заказа исчерпан лимит переносов.")
                store.run("UPDATE tasks SET status='canceled' WHERE case_id=? AND status='pending' "
                          "AND kind IN ('reminder','pending_reminder','agreed_reminder')", case["id"])
                store.run("INSERT INTO tasks(case_id,kind,due_at,created_at) VALUES(?,?,?,?)",
                          case["id"], "agreed_reminder", due, store.ts())
                store.run("UPDATE cases SET postpones=postpones+1, updated_at=? WHERE id=?", store.ts(), case["id"])
            db.commit()
        except Exception:
            db.rollback()
            raise
        return confirmation

    async def split(self, case: dict, second_date: date) -> tuple[str, str | None]:
        if not POLICY.get("allow_split"):
            return "ОТКАЗ: магазин не разрешает оплату частями. Это может решить только менеджер.", None
        error = policy.check_postpone(case, second_date)
        if error:
            return "ОТКАЗ: " + error, None
        parts = int(POLICY.get("split_parts", 2))
        first = round(policy.remaining(case) / parts, 2)
        url, _ = await self.make_link(case, first, "split_part")
        due = datetime.combine(second_date, datetime.min.time(), tzinfo=store.TZ).replace(hour=10)
        store.run("INSERT INTO tasks(case_id,kind,due_at,amount,created_at) VALUES(?,?,?,?,?)",
                  case["id"], "remind_link", _iso(due), round(policy.remaining(case) - first, 2), store.ts())
        store.update_case(case["id"], postpones=case["postpones"] + 1)
        return (f"Первая часть {policy.fmt_amount(first)} ₽ — по ссылке сейчас, вторая "
                f"{policy.fmt_amount(policy.remaining(case) - first)} ₽ — напомним {second_date:%d.%m.%Y}."), url

    async def stop_autopay(self, case: dict) -> str:
        customer = store.customer(case["customer_id"])
        store.run("UPDATE customers SET opted_out=1, method_id=NULL WHERE id=?", customer["id"])
        store.kv_set(f"opted_out_at:{customer['id']}", store.ts())
        store.run("UPDATE tasks SET status='canceled' WHERE status='pending' AND kind IN "
                  "('retry','retry_notice','reminder','pending_reminder','agreed_reminder') AND case_id IN "
                  "(SELECT id FROM cases WHERE customer_id=?)", customer["id"])
        store.run("UPDATE cases SET method_id=NULL WHERE customer_id=?", customer["id"])
        await self.ch.to_manager(f"⛔ {customer['name']} отключил автосписания (376-ФЗ). Сохранённая карта больше не используется.",
                                 [], case["id"])
        return "Автосписания отключены, сохранённая карта отвязана, запланированные списания отменены."

    async def handoff(self, case: dict, reason: str, summary: str, draft: str) -> str:
        store.update_case(case["id"], mode="manager", manager_touched=1)
        store.kv_set(f"draft:{case['id']}", draft)
        customer = store.customer(case["customer_id"])
        card = (f"🙋 Нужен менеджер — случай #{case['id']}, {customer['name']}\n"
                f"Причина: {reason}\nДолг: {policy.fmt_amount(policy.remaining(case))} ₽, отказ: "
                f"{policy.REASON_RU.get(case['reason'] or '', case['reason'] or '—')}\n\n"
                f"Пересказ: {summary}\n\nЧерновик ответа: {draft}\n\n"
                f"Ответьте на это сообщение — ответ уйдёт покупателю.")
        await self.ch.to_manager(card, [Button("Отправить черновик", f"m:send:{case['id']}"),
                                        Button("Вернуть агенту", f"m:back:{case['id']}")], case["id"])
        return "Передано менеджеру, агент в этом чате молчит, пока менеджер не вернёт разговор."

    async def customer_payments(self, case: dict) -> list[dict]:
        rows = store.all_("SELECT * FROM payments WHERE customer_id=? ORDER BY created_at DESC LIMIT 6", case["customer_id"])
        out = []
        for row in rows:
            live = await yk.mcp_get_payment(row["payment_id"], case["id"])
            item = {"payment_id": row["payment_id"], "description": live.get("description"),
                    "amount": live["amount"]["value"], "status": live["status"], "created_at": live.get("created_at")}
            if live["status"] == "succeeded":
                refunds = await yk.mcp_get_refunds(row["payment_id"], case["id"])
                item["refunded"] = sum(float(r["amount"]["value"]) for r in refunds if r["status"] != "canceled")
            out.append(item)
        return out

    async def request_refund(self, case: dict, payment_id: str, reason: str) -> str:
        if not POLICY.get("allow_refund_requests", True):
            return "ОТКАЗ: по правилам магазина возвраты решает только менеджер — передай разговор ему."
        row = store.one("SELECT * FROM payments WHERE payment_id=? AND customer_id=?", payment_id, case["customer_id"])
        if not row:
            return "ОТКАЗ: такого платежа у этого покупателя нет."
        live = await yk.mcp_get_payment(payment_id, case["id"])
        if live["status"] != "succeeded":
            return f"ОТКАЗ: платёж в статусе {live['status']}, возвращать нечего."
        refunded = sum(float(r["amount"]["value"]) for r in await yk.mcp_get_refunds(payment_id, case["id"]) if r["status"] != "canceled")
        amount = round(float(live["amount"]["value"]) - refunded, 2)
        if amount <= 0:
            return "ОТКАЗ: по этому платежу деньги уже возвращены."
        payload = json.dumps({"payment_id": payment_id, "amount": amount, "reason": reason}, ensure_ascii=False)
        approval_id = store.run("INSERT INTO approvals(case_id,kind,payload,created_at) VALUES(?,?,?,?)",
                                case["id"], "refund", payload, store.ts())
        store.update_case(case["id"], manager_touched=1)
        customer = store.customer(case["customer_id"])
        await self.ch.to_manager(
            f"💸 Запрос на возврат — случай #{case['id']}, {customer['name']}\n"
            f"Платёж {payment_id[:8]}… «{live.get('description')}», вернуть {policy.fmt_amount(amount)} ₽\n"
            f"Причина со слов покупателя: {reason}\nПроверено через MCP: платёж оплачен, возвратов не было.",
            [Button(f"Вернуть {policy.fmt_amount(amount)} ₽", f"a:{approval_id}:ok"), Button("Отклонить", f"a:{approval_id}:no")],
            case["id"])
        return f"Заявка на возврат {policy.fmt_amount(amount)} ₽ передана менеджеру на подтверждение."

    async def approve(self, approval_id: int, ok: bool) -> str:
        appr = store.one("SELECT * FROM approvals WHERE id=?", approval_id)
        if not appr or appr["status"] != "pending":
            return "Заявка уже обработана."
        case = store.case(appr["case_id"])
        data = json.loads(appr["payload"])
        store.run("UPDATE approvals SET status=?, decided_at=? WHERE id=?", "approved" if ok else "rejected", store.ts(), approval_id)
        if appr["kind"] == "retry":
            if not ok:
                return "Повтор списания отменён."
            await self.run_retry(store.case(case["id"]))
            return "Повтор списания выполнен — результат пришлю отдельно."
        if not ok:
            await self.deliver(case, "Менеджер посмотрел запрос на возврат и свяжется с вами, чтобы обсудить детали.", role="manager")
            return "Отклонено, покупателю сообщили."
        refund = await yk.refund(data["payment_id"], data["amount"], data["reason"], f"refund-{approval_id}", case["id"])
        check = await yk.mcp_get_refunds(data["payment_id"], case["id"])  # убеждаемся, что возврат виден в ЮKassa
        status = next((r["status"] for r in check if r["id"] == refund["id"]), refund.get("status"))
        store.log_decision(case["id"], "manager", "refund", data, f"возврат {refund['id']} {status}", True)
        await self.deliver(case, f"Возврат {policy.fmt_amount(data['amount'])} ₽ оформлен. Срок зачисления на карту зависит от банка.",
                           role="manager")
        if case["status"] == "open" and case["kind"] == "request":
            store.update_case(case["id"], status="closed", outcome="refunded", closed_at=store.ts())
        return f"Возврат {refund['id'][:8]}… — {status}. Покупателю сообщили."

    async def check_status(self, case: dict) -> dict | None:
        row = store.one("SELECT * FROM payments WHERE case_id=? AND purpose IN ('recovery_link','split_part','retry') "
                        "ORDER BY created_at DESC LIMIT 1", case["id"])
        if not row:
            return None
        live = await yk.mcp_get_payment(row["payment_id"], case["id"])
        return {"payment_id": row["payment_id"], "status": live["status"], "amount": live["amount"]["value"]}

    async def autopay(self, case: dict, tag: str) -> bool:
        """Списание с сохранённой карты (только API). True — прошло."""
        amount = policy.remaining(case)
        p = await yk.autopay(case["method_id"], amount, f"«{case['product']}»: повтор списания",
                                 f"case{case['id']}-{tag}-{case['retries']}", case["id"])
        store.run("INSERT OR IGNORE INTO payments(payment_id,customer_id,kind,purpose,amount,description,status,case_id,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?,?)", p["id"], case["customer_id"], "autopay", "retry", amount,
                  p.get("description"), p["status"], case["id"], store.ts())
        store.run("INSERT OR IGNORE INTO seen(payment_id) VALUES(?)", p["id"])
        store.update_case(case["id"], retries=case["retries"] + 1)
        store.log_decision(case["id"], "code", "autopay", {"tag": tag, "amount": amount}, p["status"], True)
        customer = store.customer(case["customer_id"])
        if p["status"] == "succeeded":
            go_case_id = self.go_case_id(case)
            if go_case_id:
                try:
                    await go_core.attach(go_case_id, p["id"])  # ядро сверит платёж и зачтёт сумму
                except yk.YooKassaError as e:
                    await self.ch.to_manager(f"⚠️ Повтор списания по случаю #{case['id']} прошёл, но ядро его не приняло: "
                                             f"{e}. Проверьте кейс.", [], case["id"])
            await self.ch.to_manager(f"🔁 Повтор списания {policy.fmt_amount(amount)} ₽ у {customer['name']} прошёл.",
                                     [], case["id"])
            await self.on_paid(store.case(case["id"]), amount, silent=(tag == "silent"))
            return True
        reason = (p.get("cancellation_details") or {}).get("reason", "unknown")
        store.kv_set(f"last_retry_reason:{case['id']}", reason)
        await self.ch.to_manager(f"🔁 Повтор списания {policy.fmt_amount(amount)} ₽ у {customer['name']} не прошёл: "
                                 f"{policy.REASON_RU.get(reason, reason)}.", [], case["id"])
        return False

    async def run_retry(self, case: dict) -> None:
        """Повтор списания в согласованную дату. Деньги двигает только код; при отказе пишет агент."""
        customer = store.customer(case["customer_id"])
        if customer["opted_out"] or not case["method_id"] or case["status"] != "open":
            return
        go_case_id = self.go_case_id(case)
        if go_case_id:
            remote = await go_core.get_case(go_case_id)
            if remote["status"] != "open" or not remote["cancellation_reason"]:
                return
            active = remote["active_payment_id"]
            if active and active != remote["original_payment_id"]:
                await go_core.detach(go_case_id, active)  # неоплаченная ссылка больше не нужна — списываем с карты
                store.run("UPDATE payments SET purpose='superseded' WHERE payment_id=?", active)
        if not await self.autopay(case, "retry"):
            reason = store.kv_get(f"last_retry_reason:{case['id']}", "unknown")
            event = (f"Наступила согласованная дата. Повтор списания {policy.fmt_amount(policy.remaining(case))} ₽ "
                     f"с сохранённой карты не прошёл: {policy.REASON_RU.get(reason, reason)}. "
                     f"Напиши покупателю, что делать дальше.")
            reply, buttons = await self.brain.respond(store.case(case["id"]), event)
            if reply:
                await self.proactive(store.case(case["id"]), reply, buttons)

    async def on_paid(self, case: dict, amount: float, silent: bool = False) -> None:
        paid = round((case["paid"] or 0) + amount, 2)
        store.update_case(case["id"], paid=paid)
        case = store.case(case["id"])
        customer = store.customer(case["customer_id"])
        if policy.remaining(case) > 0:
            await self.deliver(case, f"Получили {policy.fmt_amount(amount)} ₽, спасибо! Осталось "
                                     f"{policy.fmt_amount(policy.remaining(case))} ₽ — напомним в согласованную дату.")
            return
        outcome = "recovered_silent" if silent else ("recovered_with_manager" if case["manager_touched"] else "recovered_auto")
        store.update_case(case["id"], status="paid", outcome=outcome, closed_at=store.ts())
        store.run("UPDATE tasks SET status='done' WHERE case_id=? AND status='pending'", case["id"])
        if not silent:
            await self.deliver(case, policy.render("paid", case, customer, amount=case["amount"]))
        await self.ch.to_manager(f"✅ Случай #{case['id']} закрыт: {customer['name']} оплатил "
                                 f"{policy.fmt_amount(case['amount'])} ₽ ({outcome}).", [], case["id"])

    # ================= покупатель пишет / нажимает =================
    async def on_customer_text(self, customer: dict, text: str) -> None:
        case = store.open_case_for(customer["id"])
        if case is None:  # вопрос без открытого отказа (например, «верните деньги и отпишите»)
            case_id = store.run("INSERT INTO cases(customer_id,kind,amount,product,reason_group,created_at,updated_at) "
                                "VALUES(?,?,?,?,?,?,?)", customer["id"], "request", 0, customer["product"], "request",
                                store.ts(), store.ts())
            case = store.case(case_id)
        store.add_message(case["id"], "customer", text)
        store.run("UPDATE tasks SET status='canceled' WHERE case_id=? AND kind='reminder' AND status='pending'", case["id"])
        if case["mode"] == "manager":
            await self.ch.to_manager(f"✉️ {customer['name']} (случай #{case['id']}): {text}\n\nОтветьте на это сообщение.",
                                     [Button("Вернуть агенту", f"m:back:{case['id']}")], case["id"])
            return
        reply, buttons = await self.brain.respond(case, f"Покупатель написал: «{text}»")
        if reply:
            await self.deliver(store.case(case["id"]), reply, buttons)

    async def on_button(self, customer: dict, action: str) -> str | None:
        parts = action.split(":")
        kind, case_id = parts[0], int(parts[1])
        case = store.case(case_id)
        if not case or case["customer_id"] != customer["id"]:
            return "Этот вопрос уже закрыт."
        if case["status"] != "open":
            return "Оплата уже получена, спасибо!" if case["status"] == "paid" else "Этот вопрос уже закрыт."
        store.log_decision(case_id, "customer", f"button:{kind}", {"action": action}, "", True)
        if kind == "pay":
            url, amount = await self.make_link(case)
            await self.deliver(case, f"Ссылка на оплату {policy.fmt_amount(amount)} ₽ — откроется страница ЮKassa.",
                               [Button(f"Оплатить {policy.fmt_amount(amount)} ₽", url=url)])
        elif kind == "later":
            options = [Button(f"{d:%d.%m}", f"date:{case_id}:{d:%Y%m%d}") for d in policy.postpone_options(case)]
            await self.deliver(case, "Когда вам удобно оплатить?", options)
        elif kind == "date":
            result = self.schedule(case, datetime.strptime(parts[2], "%Y%m%d").date())
            await self.deliver(case, result.replace("ОТКАЗ: ", ""))
        elif kind == "split":
            result, url = await self.split(case, policy.postpone_limit(case))
            await self.deliver(case, result.replace("ОТКАЗ: ", ""),
                               [Button("Оплатить первую часть", url=url)] if url else [])
        elif kind == "stop":
            await self.stop_autopay(case)
            await self.deliver(case, TEMPLATES["stopped"])
        elif kind == "human":
            summary = await self.brain.summarize(case)
            await self.handoff(case, "покупатель нажал «Позвать менеджера»", summary, "")
            await self.deliver(case, TEMPLATES["handoff"])
        return None

    # ================= менеджер =================
    async def on_manager_button(self, action: str) -> str:
        parts = action.split(":")
        if parts[0] == "a":
            return await self.approve(int(parts[1]), parts[2] == "ok")
        cmd, case_id = parts[1], int(parts[2])
        case = store.case(case_id)
        if cmd == "send":
            draft = store.kv_get(f"draft:{case_id}")
            if not draft:
                return "Черновика нет — ответьте на карточку своим текстом."
            if case["mode"] == "manager":
                await self.deliver(case, draft, role="manager")
            else:
                _, buttons = await self.first_message(case)
                await self.deliver(case, draft, buttons)
            return "Отправлено."
        if cmd == "back":
            store.update_case(case_id, mode="agent")
            return f"Случай #{case_id} снова ведёт агент."
        if cmd == "take":
            store.update_case(case_id, mode="manager", manager_touched=1)
            return f"Случай #{case_id} ведёте вы, агент молчит."
        return "?"

    async def manager_reply(self, case_id: int, text: str) -> None:
        case = store.case(case_id)
        store.update_case(case_id, mode="manager", manager_touched=1)
        await self.deliver(case, f"Менеджер школы: {text}", role="manager")

    # ================= планировщик =================
    async def tick(self) -> None:
        async with self.lock:
            try:
                await self.scan()
            except yk.YooKassaError as e:  # сбой сети до ЮKassa не должен останавливать планировщик
                store.log_call("tick", "scan", None, False, str(e))
            for task in store.all_("SELECT * FROM tasks WHERE status='pending' AND due_at<=? ORDER BY due_at", store.ts()):
                case = store.case(task["case_id"])
                if task["kind"] in ("pending_reminder", "agreed_reminder") and case and case["status"] == "open":
                    try:
                        if task["kind"] == "agreed_reminder":
                            await self.send_agreed_reminder(task, case)
                        else:
                            await self.send_pending_reminder(task, case)
                    except (yk.YooKassaError, ValueError) as exc:
                        store.log_call("go", task["kind"], case["id"], False, str(exc))
                    continue
                store.run("UPDATE tasks SET status='done' WHERE id=?", task["id"])
                if not case or case["status"] != "open":
                    continue
                await self.run_task(task, case)

    async def send_agreed_reminder(self, task: dict, case: dict) -> None:
        customer = store.customer(case["customer_id"])
        if customer["opted_out"] or case["mode"] != "agent" or not customer["tg_chat_id"] or policy.is_quiet():
            store.run("UPDATE tasks SET status='canceled' WHERE id=?", task["id"])
            return
        remote = await go_core.get_case(self.go_case_id(case))
        active = remote["active_payment_id"]
        if remote["status"] != "open" or not (active or remote["next_action"] == "offer_payment_link"):
            store.run("UPDATE tasks SET status='canceled' WHERE id=?", task["id"])
            return
        if active and (await yk.mcp_get_payment(active, case["id"]))["status"] != "pending":
            return
        url, amount = await self.pay_link(case)
        store.run("UPDATE tasks SET status='done' WHERE id=?", task["id"])
        await self.deliver(case, policy.render("reminder", case, customer, amount=amount),
                           [Button(f"Оплатить {policy.fmt_amount(amount)} ₽", url=url)])

    async def send_pending_reminder(self, task: dict, case: dict) -> None:
        customer = store.customer(case["customer_id"])
        remote = await go_core.get_case(self.go_case_id(case))
        if customer["opted_out"] or case["mode"] != "agent" or remote["status"] != "open" or remote["next_action"] != "remind_existing_link":
            store.run("UPDATE tasks SET status='canceled' WHERE id=?", task["id"])
            return
        if policy.is_quiet() or not customer["tg_chat_id"]:
            due = policy.quiet_end() if policy.is_quiet() else store.now() + timedelta(minutes=1)
            store.run("UPDATE tasks SET due_at=? WHERE id=?", _iso(due), task["id"])
            return
        live = await yk.mcp_get_payment(remote["original_payment_id"], case["id"])
        if live["status"] != "pending":
            return
        original = store.one("SELECT url FROM payments WHERE payment_id=?", remote["original_payment_id"])
        url = (original["url"] if original else None) or live.get("confirmation_url")
        if not url:
            return
        text, buttons = policy.first_message(case, customer, url)
        store.run("UPDATE tasks SET status='done' WHERE id=?", task["id"])
        if case["amount"] > float(POLICY["manager_threshold_rub"]):
            store.kv_set(f"draft:{case['id']}", text)
            store.update_case(case["id"], manager_touched=1)
            await self.ch.to_manager(text, [Button("Отправить", f"m:send:{case['id']}")], case["id"])
        else:
            await self.deliver(case, text, buttons)

    async def run_task(self, task: dict, case: dict) -> None:
        customer = store.customer(case["customer_id"])
        if task["kind"] == "notify":
            data = json.loads(task["payload"])
            await self.deliver(case, data["text"], [Button(**b) for b in data["buttons"]])
        elif task["kind"] == "reminder":
            if case["reminders"] >= int(POLICY.get("max_reminders", 0)) or customer["opted_out"]:
                return
            store.update_case(case["id"], reminders=case["reminders"] + 1)
            url, amount = await self.pay_link(case)
            await self.proactive(case, policy.render("reminder", case, customer),
                                 [Button(f"Оплатить {policy.fmt_amount(amount)} ₽", url=url)])
        elif task["kind"] == "remind_link":
            url, amount = await self.make_link(case, task["amount"], "split_part" if task["amount"] < policy.remaining(case) else "recovery_link")
            await self.proactive(case, policy.render("reminder", case, customer, amount=amount),
                                 [Button(f"Оплатить {policy.fmt_amount(amount)} ₽", url=url)])
        elif task["kind"] == "retry_notice":
            pending = store.one("SELECT 1 AS x FROM tasks WHERE case_id=? AND kind='retry' AND status='pending'", case["id"])
            if pending and not customer["opted_out"] and case["method_id"]:
                due = store.one("SELECT due_at FROM tasks WHERE case_id=? AND kind='retry' AND status='pending'", case["id"])
                when = datetime.fromisoformat(due["due_at"])
                await self.proactive(case, f"{policy.first_name(customer)}, напоминаем: {when:%d.%m} в {when:%H:%M} повторим "
                                           f"списание {policy.fmt_amount(policy.remaining(case))} ₽ с сохранённой карты. "
                                           f"Если удобнее оплатить иначе или вы передумали — просто напишите.")
        elif task["kind"] == "retry":
            if customer["opted_out"] or not case["method_id"]:
                return
            if POLICY.get("retry_needs_manager"):
                payload = json.dumps({"amount": policy.remaining(case)}, ensure_ascii=False)
                approval_id = store.run("INSERT INTO approvals(case_id,kind,payload,created_at) VALUES(?,?,?,?)",
                                        case["id"], "retry", payload, store.ts())
                await self.ch.to_manager(
                    f"🔁 Повтор списания {policy.fmt_amount(policy.remaining(case))} ₽ у {customer['name']} "
                    f"(случай #{case['id']}) ждёт подтверждения: покупатель согласовал эту дату.",
                    [Button(f"Списать {policy.fmt_amount(policy.remaining(case))} ₽", f"a:{approval_id}:ok"),
                     Button("Не списывать", f"a:{approval_id}:no")], case["id"])
                return
            await self.run_retry(case)

    # ================= симуляция для демо =================
    async def simulate(self, scenario: str, customer_id: str) -> str:
        customer = store.customer(customer_id)
        if not customer:
            return "Нет такого покупателя."
        price = customer["price"]
        description = f"Подписка «{customer['product']}», следующий месяц"
        if scenario == "autopay":
            if not customer["method_id"]:
                return "У покупателя нет сохранённой карты."
            p = await yk.autopay(customer["method_id"], price, description, f"sim-{secrets.token_hex(6)}")
            store.run("INSERT INTO payments(payment_id,customer_id,kind,purpose,amount,description,status,method_id,created_at)"
                      " VALUES(?,?,?,?,?,?,?,?,?)", p["id"], customer_id, "autopay", "subscription", price, description,
                      p["status"], customer["method_id"], store.ts())
            return f"Автосписание {policy.fmt_amount(price)} ₽ с карты {customer['name']}: {p['status']}"
        if scenario == "checkout":
            p = await yk.mcp_create_payment(price, f"Заказ: курс «{customer['product']}»")
            store.run("INSERT INTO payments(payment_id,customer_id,kind,purpose,amount,description,status,url,created_at)"
                      " VALUES(?,?,?,?,?,?,?,?,?)", p["id"], customer_id, "checkout", "order", price, p.get("description"),
                      "pending", p["confirmation_url"], store.ts())
            return f"Покупатель открыл оплату на сайте: {p['confirmation_url']}"
        if scenario.startswith("fake:"):  # причина, которую тестовыми картами при автосписании не получить
            reason = scenario.split(":", 1)[1]
            pid = "sim-" + secrets.token_hex(14)
            store.run("INSERT INTO payments(payment_id,customer_id,kind,purpose,amount,description,status,method_id,created_at)"
                      " VALUES(?,?,?,?,?,?,?,?,?)", pid, customer_id, "autopay", "subscription", price,
                      description + " (симуляция)", "canceled", customer["method_id"], store.ts())
            await self.open_case(pid, store.one("SELECT * FROM payments WHERE payment_id=?", pid), reason=reason)
            return f"Симулирован отказ {reason} (без ЮKassa)."
        return "Сценарии: autopay, checkout, fake:<причина>"
