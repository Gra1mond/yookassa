"""Telegram-бот магазина: чат с покупателями и инбокс менеджера (отдельный чат с тем же ботом).

python -m agent.tg_bot
Менеджер регистрирует свой чат командой /manager <MANAGER_CODE из .env>.
"""
import asyncio
import logging
import re

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Message,
                           WebAppInfo)

import json

from . import brain as brain_mod
from . import overrides, policy, report, store, webapp
from .brain import Brain
from .engine import Engine
from .settings import COMPANY, MANAGER_CODE, POLICY, TG_TOKEN, env
from .yookassa import YooKassaError

log = logging.getLogger("bot")
TICK_SECONDS = int(env("TICK_SECONDS", "10"))
WEBAPP_PORT = int(env("WEBAPP_PORT", "8088"))
WEBAPP_URL = (env("WEBAPP_URL") or "").rstrip("/")  # публичный HTTPS-адрес мини-приложения (туннель или сервер)


def keyboard(buttons: list[policy.Button]) -> InlineKeyboardMarkup | None:
    rows = [[InlineKeyboardButton(text=b.label, url=b.url) if b.url else
             InlineKeyboardButton(text=b.label, callback_data=b.action)] for b in buttons]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def manager_chat() -> int | None:
    value = store.kv_get("manager_chat_id")
    return int(value) if value else None


class TelegramChannel:
    def __init__(self, bot: Bot):
        self.bot = bot

    async def send(self, customer: dict, text: str, buttons: list[policy.Button]) -> None:
        await self.bot.send_message(customer["tg_chat_id"], text, reply_markup=keyboard(buttons))

    async def to_manager(self, text: str, buttons: list[policy.Button], case_id: int | None = None) -> None:
        chat = manager_chat()
        if not chat:
            log.info("менеджер не подключён: %s", text)
            return
        msg = await self.bot.send_message(chat, text[:4000], reply_markup=keyboard(buttons))
        if case_id:
            store.run("INSERT OR REPLACE INTO mgr_msgs(msg_id,case_id) VALUES(?,?)", msg.message_id, case_id)


dp = Dispatcher()
engine: Engine
bot_username = ""

MANAGER_HELP = """Вы менеджер. Сюда приходят карточки случаев, подтверждения возвратов и подсказки.
Ответ на карточку (reply) уходит покупателю от имени менеджера.

/links — ссылки привязки Telegram для демо-покупателей
/sim autopay anna — автосписание с карты, которая откажет
/sim checkout vera — покупатель начал оплату на сайте и ушёл
/sim fake:card_expired boris — отказ без ЮKassa (для причин, которые тестом не получить)
/time +3d — перемотать время магазина (+2h, +30m)
/cases — открытые случаи · /stats — метрики · /calls — карта вызовов MCP/API
/bind_case 4 anna — связать кейс Go с привязанным тестовым покупателем

⚙️ /admin — мини-приложение: правила, ограничения, шаблоны, сводка

Правила агента командами:
/rules — текущие правила и переключатели
/setrules — заменить правила общения: ответьте этой командой на своё сообщение с новым текстом
/resetrules — вернуть правила по умолчанию
/set allow_postpone нет — поменять переключатель (список — в /rules)
/core — обязательные правила, которые менять нельзя"""

SWITCHES = {
    "allow_postpone": ("перенос оплаты разрешён", bool),
    "max_postpone_days": ("перенос не дальше, дней", int),
    "max_postpones": ("переносов не больше", int),
    "allow_split": ("оплата частями разрешена", bool),
    "split_parts": ("частей при оплате частями", int),
    "allow_refund_requests": ("агент сам оформляет заявку на возврат", bool),
    "manager_threshold_rub": ("дороже этой суммы первое сообщение — через менеджера, ₽", int),
}
YES = {"да", "yes", "true", "1", "on", "вкл"}
NO = {"нет", "no", "false", "0", "off", "выкл"}


def rules_card() -> str:
    lines = ["⚙️ Переключатели — их соблюдает код, уговорить агента нарушить их нельзя:"]
    for key, (label, kind) in SWITCHES.items():
        value = POLICY.get(key)
        shown = ("да" if value else "нет") if kind is bool else value
        lines.append(f"• {label}: {shown}   (/set {key} …)")
    custom = "свои" if store.kv_get("business_rules") else "по умолчанию"
    lines += ["", f"📝 Правила общения ({custom}). Чтобы заменить — пришлите новый текст и ответьте на него /setrules:",
              "", brain_mod.business_rules()]
    return "\n".join(lines)


@dp.message(CommandStart())
async def on_start(message: Message, command: CommandObject) -> None:
    token = (command.args or "").strip()
    if token == "admin":
        await on_admin(message)
        return
    customer = store.customer_by_token(token) if token else None
    if not customer:
        await message.answer(f"Здравствуйте! Это {COMPANY['signature']}. Чтобы получать сообщения об оплате, "
                             f"откройте ссылку из письма школы.")
        return
    store.run("UPDATE customers SET tg_chat_id=NULL WHERE tg_chat_id=?", message.chat.id)
    store.run("UPDATE customers SET tg_chat_id=? WHERE id=?", message.chat.id, customer["id"])
    await message.answer(f"{policy.first_name(customer)}, здравствуйте! Это {COMPANY['signature']}. "
                         f"Сюда буду писать по вопросам оплаты «{customer['product']}».")
    case = store.open_case_for(customer["id"])
    pending_go = case and case["reason"] == "abandoned" and engine.go_case_id(case)
    if case and case["kind"] != "request" and case["mode"] == "agent" and not pending_go:
        text, buttons = await engine.first_message(case)
        await engine.deliver(case, text, buttons)


@dp.message(Command("manager"))
async def on_manager(message: Message, command: CommandObject) -> None:
    if not MANAGER_CODE or (command.args or "").strip() != MANAGER_CODE:
        await message.answer("Неверный код менеджера.")
        return
    store.kv_set("manager_chat_id", message.chat.id)
    users = set(json.loads(store.kv_get("manager_users", "[]")))
    users.add(message.from_user.id)
    store.kv_set("manager_users", json.dumps(sorted(users)))
    await message.answer(MANAGER_HELP)
    await set_menu_button(message.bot, message.from_user.id)


def is_manager(message: Message) -> bool:
    return manager_chat() == message.chat.id


@dp.message(Command("links"), is_manager)
async def on_links(message: Message) -> None:
    rows = store.all_("SELECT * FROM customers ORDER BY id")
    await message.answer("\n".join(f"{c['name']} ({c['id']}): https://t.me/{bot_username}?start={c['start_token']}"
                                   f"{' — привязан' if c['tg_chat_id'] else ''}" for c in rows))


@dp.message(Command("sim"), is_manager)
async def on_sim(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    if len(parts) != 2:
        await message.answer("Формат: /sim autopay anna")
        return
    await message.answer(await engine.simulate(parts[0], parts[1]))
    await engine.tick()


@dp.message(Command("bind_case"), is_manager)
async def on_bind_case(message: Message, command: CommandObject) -> None:
    if not is_manager_user(message.from_user.id):
        return
    args = (command.args or "").split()
    if len(args) != 2 or not re.fullmatch(r"[1-9][0-9]*", args[0]):
        await message.answer("Формат: /bind_case 4 anna")
        return
    try:
        await message.answer(await engine.bind_go_customer(*args))
    except YooKassaError as exc:
        await message.answer(str(exc))


@dp.message(Command("time"), is_manager)
async def on_time(message: Message, command: CommandObject) -> None:
    m = re.fullmatch(r"\+(\d+)([dhm])", (command.args or "").strip())
    if m:
        store.shift_clock(int(m.group(1)) * {"d": 86400, "h": 3600, "m": 60}[m.group(2)])
    await message.answer(f"Время магазина: {store.now():%d.%m.%Y %H:%M}")
    await engine.tick()


@dp.message(Command("stats"), is_manager)
async def on_stats(message: Message) -> None:
    await message.answer(report.stats())


@dp.message(Command("cases"), is_manager)
async def on_cases(message: Message) -> None:
    await message.answer(report.open_cases())


@dp.message(Command("calls"), is_manager)
async def on_calls(message: Message) -> None:
    await message.answer(report.calls_map())


def is_manager_user(user_id: int) -> bool:
    return user_id in json.loads(store.kv_get("manager_users", "[]"))


async def set_menu_button(bot: Bot, user_id: int) -> None:
    """Кнопка «Настройки» в личном чате менеджера с ботом открывает мини-приложение."""
    if not WEBAPP_URL:
        return
    try:
        await bot.set_chat_menu_button(chat_id=user_id, menu_button=MenuButtonWebApp(
            text="Настройки", web_app=WebAppInfo(url=f"{WEBAPP_URL}/admin")))
    except Exception as e:  # noqa: BLE001 — менеджер мог ещё не писать боту в личку
        log.info("кнопку меню для %s не поставил: %s", user_id, e)


@dp.message(Command("admin"))
async def on_admin(message: Message) -> None:
    if not (is_manager(message) or is_manager_user(message.from_user.id)):
        await message.answer("Мини-приложение доступно менеджерам: отправьте /manager <код> в чате менеджера.")
        return
    if not WEBAPP_URL:
        await message.answer(f"Мини-приложение запущено локально: http://localhost:{WEBAPP_PORT}/admin\n"
                             f"Чтобы открыть его в Telegram, нужен публичный HTTPS-адрес (WEBAPP_URL в .env).")
        return
    if message.chat.type == "private":
        await set_menu_button(message.bot, message.from_user.id)
        await message.answer("Настройки агента:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⚙️ Открыть настройки", web_app=WebAppInfo(url=f"{WEBAPP_URL}/admin"))]]))
    else:  # в группах Telegram не разрешает web_app-кнопки — открываем через личный чат с ботом
        await message.answer("Настройки открываются в личном чате с ботом: кнопка «Настройки» слева от поля ввода "
                             "или команда /admin там.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Перейти к боту", url=f"https://t.me/{bot_username}?start=admin")]]))


@dp.message(Command("rules"), is_manager)
async def on_rules(message: Message) -> None:
    await message.answer(rules_card()[:4000])


@dp.message(Command("core"), is_manager)
async def on_core(message: Message) -> None:
    await message.answer((brain_mod.core_text() + "\n\n" + brain_mod.limits_text())[:4000])


@dp.message(Command("setrules"), is_manager)
async def on_setrules(message: Message, command: CommandObject) -> None:
    text = (message.reply_to_message.text if message.reply_to_message and message.reply_to_message.text
            else (command.args or "")).strip()
    if len(text) < 20:
        await message.answer("Пришлите новые правила отдельным сообщением и ответьте на него командой /setrules.")
        return
    store.kv_set("business_rules", text[:6000])
    await message.answer("Правила общения обновлены — действуют со следующего сообщения покупателя. Проверить: /rules")


@dp.message(Command("resetrules"), is_manager)
async def on_resetrules(message: Message) -> None:
    store.run("DELETE FROM kv WHERE k='business_rules'")
    await message.answer("Вернул правила общения по умолчанию.")


@dp.message(Command("set"), is_manager)
async def on_set(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    if len(parts) != 2 or parts[0] not in SWITCHES:
        await message.answer("Формат: /set ключ значение. Ключи: " + ", ".join(SWITCHES))
        return
    key, raw = parts[0], parts[1].lower()
    kind = SWITCHES[key][1]
    if kind is bool:
        if raw not in YES | NO:
            await message.answer("Значение: да или нет.")
            return
        value = raw in YES
    else:
        if not raw.isdigit():
            await message.answer("Значение: целое число.")
            return
        value = int(raw)
    overrides.save("policy", {key: value})
    await message.answer(f"Готово: {SWITCHES[key][0]} — {('да' if value else 'нет') if kind is bool else value}.")


@dp.message(F.text, is_manager)
async def on_manager_text(message: Message) -> None:
    if not message.reply_to_message:
        await message.answer("Чтобы ответить покупателю, ответьте (reply) на карточку его случая.")
        return
    row = store.one("SELECT case_id FROM mgr_msgs WHERE msg_id=?", message.reply_to_message.message_id)
    if not row:
        await message.answer("Это сообщение не привязано к случаю.")
        return
    await engine.manager_reply(row["case_id"], message.text)
    await message.answer("Отправлено покупателю. Агент в этом случае молчит, пока вы не нажмёте «Вернуть агенту».")


@dp.message(F.text)
async def on_customer_text(message: Message) -> None:
    customer = store.customer_by_chat(message.chat.id)
    if not customer:
        await message.answer("Не нашёл ваш аккаунт. Откройте ссылку из письма школы, чтобы привязать Telegram.")
        return
    stop = asyncio.Event()
    typing = asyncio.create_task(keep_typing(message.bot, message.chat.id, stop))
    try:
        async with engine.lock:
            await engine.on_customer_text(customer, message.text)
    finally:
        stop.set()
        await typing


async def keep_typing(bot: Bot, chat_id: int, stop: asyncio.Event) -> None:
    """«печатает…» в Telegram гаснет через 5 с — обновляем, пока агент думает."""
    while not stop.is_set():
        try:
            await bot.send_chat_action(chat_id, "typing")
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(stop.wait(), 4.5)
        except asyncio.TimeoutError:
            pass


@dp.callback_query()
async def on_button(query: CallbackQuery) -> None:
    await query.answer()
    data = query.data or ""
    async with engine.lock:
        if query.message and query.message.chat.id == manager_chat() and data[:2] in ("m:", "a:"):
            await query.message.answer(await engine.on_manager_button(data))
            return
        customer = store.customer_by_chat(query.from_user.id)
        if not customer:
            return
        note = await engine.on_button(customer, data)
    if note and query.message:
        await query.message.answer(note)


async def ticker() -> None:
    while True:
        try:
            await engine.tick()
        except Exception:
            log.exception("tick")
        await asyncio.sleep(TICK_SECONDS)


async def main() -> None:
    global engine, bot_username
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    proxy = env("TG_PROXY") or env("HTTPS_PROXY") or env("https_proxy")  # из WSL Telegram доступен только через VPN-прокси
    bot = Bot(TG_TOKEN, session=AiohttpSession(proxy=proxy) if proxy else None)
    engine = Engine(TelegramChannel(bot))
    Brain(engine)
    bot_username = (await bot.get_me()).username
    log.info("бот @%s запущен", bot_username)
    await webapp.start(engine, WEBAPP_PORT)
    for user_id in json.loads(store.kv_get("manager_users", "[]")):
        await set_menu_button(bot, user_id)
    asyncio.create_task(ticker())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
