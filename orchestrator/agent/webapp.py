"""Мини-приложение менеджера (Telegram Mini App): правила агента, ограничения, шаблоны, сводка.

Сервер aiohttp внутри процесса бота. Доступ:
- из Telegram — подпись initData проверяется токеном бота, пользователь должен быть зарегистрирован как менеджер
  (/manager <код> в чате менеджера);
- из браузера (показ на защите, отладка) — заголовок X-Admin-Key = MANAGER_CODE из .env.
"""
import hmac
import json
import logging
import time
from pathlib import Path

from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

from . import brain as brain_mod
from . import overrides, policy, reminders, report, store
from .llm import LLMError
from .settings import COMPANY, DEFAULT_TEMPLATE_VARS, MANAGER_CODE, POLICY, TEMPLATES, TG_TOKEN

log = logging.getLogger("webapp")
STATIC = Path(__file__).parent / "static"

FIELDS = [
    {"key": "allow_postpone", "type": "bool", "label": "Перенос оплаты",
     "hint": "Агент переносит оплату на дату, которую назвал покупатель"},
    {"key": "max_postpone_days", "type": "int", "min": 1, "max": 60, "dep": "allow_postpone",
     "label": "Не дальше, дней", "hint": "Сколько дней от сегодня можно отложить оплату"},
    {"key": "max_postpones", "type": "int", "min": 1, "max": 5, "dep": "allow_postpone",
     "label": "Сколько раз можно переносить"},
    {"key": "allow_split", "type": "bool", "label": "Оплата частями",
     "hint": "Ссылка на первую часть сейчас, напоминание о второй — в согласованную дату"},
    {"key": "split_parts", "type": "int", "min": 2, "max": 6, "dep": "allow_split", "label": "Частей"},
    {"key": "allow_refund_requests", "type": "bool", "label": "Агент оформляет заявки на возврат",
     "hint": "Деньги всё равно возвращает менеджер кнопкой. Выключено — возвраты сразу передаются менеджеру"},
    {"key": "manager_threshold_rub", "type": "int", "min": 0, "max": 10_000_000, "label": "Порог суммы для менеджера, ₽",
     "hint": "Если долг больше — первое сообщение не уходит само, а приходит менеджеру как подсказка"},
    {"key": "max_reminders", "type": "int", "min": 0, "max": 3, "label": "Напоминаний, если покупатель молчит"},
    {"key": "reminder_after_hours", "type": "int", "min": 1, "max": 168, "label": "Напомнить через, часов"},
    {"key": "abandoned_after_min", "type": "int", "min": 5, "max": 1440, "label": "Брошенная оплата — написать через, минут",
     "hint": "Покупатель начал оплату на сайте и не завершил"},
    {"key": "quiet_start", "type": "int", "min": 0, "max": 23, "label": "Тихие часы: с", "hint": "Сами не пишем ночью"},
    {"key": "quiet_end", "type": "int", "min": 0, "max": 23, "label": "Тихие часы: до"},
]

TEMPLATE_META = [
    ("no_funds", "Не хватило денег или превышен лимит"),
    ("other_method", "Карта не подходит: истекла, заблокирована, подозрение на мошенничество"),
    ("client_error", "Ошибка при вводе карты или 3-D Secure"),
    ("unclear", "Банк отклонил без объяснения"),
    ("abandoned", "Начал оплату на сайте и не завершил"),
    ("do_not_push", "Отозвал согласие на списания — пишем один раз"),
    ("reminder", "Напоминание, если покупатель молчит"),
    ("paid", "Оплата получена"),
    ("stopped", "Автосписания отключены"),
    ("handoff", "Вопрос передан менеджеру"),
]

COMPANY_FIELDS = [("name", "Название магазина"), ("signature", "Как подписывается агент"),
                  ("tone", "Тон общения (коротко)")]


def _policy_value(key: str):
    if key == "quiet_start":
        return POLICY.get("quiet_hours", [22, 9])[0]
    if key == "quiet_end":
        return POLICY.get("quiet_hours", [22, 9])[1]
    return POLICY.get(key)


def _is_manager(user_id: int) -> bool:
    return user_id in json.loads(store.kv_get("manager_users", "[]"))


@web.middleware
async def compress(request: web.Request, handler):
    """gzip: бесплатные туннели режут скорость, а страница и состояние сжимаются в 3–4 раза."""
    resp = await handler(request)
    if isinstance(resp, web.Response) and not isinstance(resp, web.FileResponse) and "gzip" in request.headers.get("Accept-Encoding", ""):
        resp.enable_compression()
    return resp


@web.middleware
async def auth(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    key = request.headers.get("X-Admin-Key", "")
    if MANAGER_CODE and key and hmac.compare_digest(key, MANAGER_CODE):
        request["who"] = "браузер (ключ менеджера)"
        return await handler(request)
    init_data = request.headers.get("X-Init-Data", "")
    if init_data:
        try:
            data = safe_parse_webapp_init_data(TG_TOKEN, init_data)
        except ValueError:
            raise web.HTTPUnauthorized(text="bad init data")
        if time.time() - data.auth_date.timestamp() > 86400:
            raise web.HTTPUnauthorized(text="init data expired")
        if data.user and _is_manager(data.user.id):
            request["who"] = data.user.first_name or str(data.user.id)
            return await handler(request)
        raise web.HTTPForbidden(text="not a manager")
    raise web.HTTPUnauthorized(text="no credentials")


class AdminApp:
    def __init__(self, engine):
        self.engine = engine

    # ---------- данные ----------
    def state(self) -> dict:
        changed = overrides.changed("policy")
        fields = []
        for f in FIELDS:
            item = dict(f, value=_policy_value(f["key"]))
            item["changed"] = f["key"] in changed or (f["key"].startswith("quiet") and "quiet_hours" in changed)
            fields.append(item)
        cases = store.all_("SELECT c.*, u.name AS customer FROM cases c JOIN customers u ON u.id=c.customer_id "
                           "ORDER BY c.id DESC LIMIT 30")
        approvals = store.all_("SELECT a.*, u.name AS customer FROM approvals a JOIN cases c ON c.id=a.case_id "
                               "JOIN customers u ON u.id=c.customer_id WHERE a.status='pending' ORDER BY a.id")
        for a in approvals:
            a["payload"] = json.loads(a["payload"])
        calls = store.all_("SELECT source, name, COUNT(*) AS n, SUM(ok) AS ok FROM calls GROUP BY source, name "
                           "ORDER BY source, n DESC")
        return {
            "company": {k: COMPANY.get(k, "") for k, _ in COMPANY_FIELDS},
            "company_meta": COMPANY_FIELDS,
            "rules": brain_mod.business_rules(),
            "rules_custom": bool(store.kv_get("business_rules")),
            "core": brain_mod.core_text(),
            "limits_preview": brain_mod.limits_text(),
            "fields": fields,
            "templates": [{"key": k, "label": label, "text": TEMPLATES.get(k, ""),
                           "changed": k in overrides.changed("templates")} for k, label in TEMPLATE_META],
            "template_vars": DEFAULT_TEMPLATE_VARS,
            "smart_reminders": reminders.settings(),
            "metrics": metrics(),
            "approvals": approvals,
            "cases": [{"id": c["id"], "customer": c["customer"], "kind": c["kind"], "amount": c["amount"],
                       "remaining": policy.remaining(c), "reason": c["reason"],
                       "reason_ru": policy.REASON_RU.get(c["reason"] or "", ""), "status": c["status"],
                       "mode": c["mode"], "outcome": c["outcome"], "created_at": c["created_at"]} for c in cases],
            "calls": calls,
            "model": getattr(getattr(self.engine.brain, "llm", None), "model", None),
        }

    # ---------- обработчики ----------
    async def get_state(self, request):
        return web.json_response(self.state())

    async def post_rules(self, request):
        body = await request.json()
        if body.get("reset"):
            store.run("DELETE FROM kv WHERE k='business_rules'")
        else:
            text = (body.get("text") or "").strip()
            if len(text) < 20:
                raise web.HTTPBadRequest(text="Правила слишком короткие")
            store.kv_set("business_rules", text[:6000])
        log.info("правила изменил %s", request["who"])
        return web.json_response(self.state())

    async def post_policy(self, request):
        body = await request.json()
        if body.get("reset"):
            overrides.reset("policy")
            return web.json_response(self.state())
        values, quiet = {}, list(POLICY.get("quiet_hours", [22, 9]))
        meta = {f["key"]: f for f in FIELDS}
        for key, raw in (body.get("values") or {}).items():
            f = meta.get(key)
            if not f:
                continue
            if f["type"] == "bool":
                value = bool(raw)
            else:
                try:
                    value = int(raw)
                except (TypeError, ValueError):
                    raise web.HTTPBadRequest(text=f"{f['label']}: нужно целое число")
                if not f["min"] <= value <= f["max"]:
                    raise web.HTTPBadRequest(text=f"{f['label']}: от {f['min']} до {f['max']}")
            if key == "quiet_start":
                quiet[0] = value
            elif key == "quiet_end":
                quiet[1] = value
            else:
                values[key] = value
        values["quiet_hours"] = quiet
        overrides.save("policy", values)
        log.info("ограничения изменил %s: %s", request["who"], values)
        return web.json_response(self.state())

    async def post_templates(self, request):
        body = await request.json()
        if body.get("reset"):
            overrides.reset("templates", [body["reset"]] if isinstance(body["reset"], str) else None)
            return web.json_response(self.state())
        values = {}
        for key, text in (body.get("values") or {}).items():
            if key not in dict(TEMPLATE_META):
                continue
            text = (text or "").strip()
            try:
                text.format(**{v: "x" for v in DEFAULT_TEMPLATE_VARS})
            except (KeyError, IndexError, ValueError) as e:
                raise web.HTTPBadRequest(text=f"Шаблон «{dict(TEMPLATE_META)[key]}»: неизвестная подстановка {e}")
            if not text:
                raise web.HTTPBadRequest(text="Шаблон не может быть пустым")
            values[key] = text
        overrides.save("templates", values)
        return web.json_response(self.state())

    async def post_smart_reminders(self, request):
        body = await request.json()
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="Нужен объект с настройками.")
        try:
            values = reminders.validate_settings(body)
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from exc
        store.kv_set("smart_reminders", json.dumps(values, ensure_ascii=False))
        return web.json_response(self.state())

    async def preview_smart_reminder(self, request):
        body = await request.json()
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str) or not text.strip() or len(text) > 500:
            raise web.HTTPBadRequest(text="Введите сообщение длиной от 1 до 500 символов.")
        try:
            result = await self.engine.brain.preview_reminder(text.strip())
        except (LLMError, ValueError) as exc:
            raise web.HTTPServiceUnavailable(text="Модель для предпросмотра недоступна.") from exc
        return web.json_response(result)

    async def post_company(self, request):
        body = await request.json()
        values = {k: (body.get(k) or "").strip()[:200] for k, _ in COMPANY_FIELDS if body.get(k)}
        overrides.save("company", values)
        return web.json_response(self.state())

    async def post_approval(self, request):
        body = await request.json()
        async with self.engine.lock:
            note = await self.engine.approve(int(body["id"]), bool(body["ok"]))
        return web.json_response({"note": note, **self.state()})

    async def post_case_mode(self, request):
        body = await request.json()
        mode = "manager" if body.get("mode") == "manager" else "agent"
        store.update_case(int(body["id"]), mode=mode, **({"manager_touched": 1} if mode == "manager" else {}))
        return web.json_response(self.state())

    async def index(self, request):
        return web.Response(body=(STATIC / "admin.html").read_bytes(), content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store"})

    def app(self) -> web.Application:
        app = web.Application(middlewares=[compress, auth])
        app.router.add_get("/", self.index)
        app.router.add_get("/admin", self.index)
        app.router.add_get("/api/state", self.get_state)
        app.router.add_post("/api/rules", self.post_rules)
        app.router.add_post("/api/policy", self.post_policy)
        app.router.add_post("/api/templates", self.post_templates)
        app.router.add_post("/api/smart-reminders", self.post_smart_reminders)
        app.router.add_post("/api/smart-reminders/preview", self.preview_smart_reminder)
        app.router.add_post("/api/company", self.post_company)
        app.router.add_post("/api/approval", self.post_approval)
        app.router.add_post("/api/case_mode", self.post_case_mode)
        return app


def metrics() -> dict:
    cases = store.all_("SELECT * FROM cases WHERE kind != 'request'")
    paid = [c for c in cases if c["status"] == "paid"]
    auto = [c for c in paid if c["outcome"] in ("recovered_auto", "recovered_silent")]
    text = report.stats()
    return {"cases": len(cases), "paid": len(paid), "debt": sum(c["amount"] for c in cases),
            "saved": sum(c["amount"] for c in paid), "auto": len(auto),
            "open": sum(1 for c in cases if c["status"] == "open"),
            "manager": sum(1 for c in cases if c["mode"] == "manager" and c["status"] == "open"),
            "opted_out": store.one("SELECT COUNT(*) AS n FROM customers WHERE opted_out=1")["n"],
            "text": text}


async def start(engine, port: int) -> web.AppRunner:
    runner = web.AppRunner(AdminApp(engine).app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    log.info("мини-приложение: http://localhost:%s/admin", port)
    return runner
