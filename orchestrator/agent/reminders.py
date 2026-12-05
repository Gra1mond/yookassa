"""Настройки фраз и проверка времени согласованного напоминания."""
import json
from datetime import datetime, timedelta
from string import Formatter

from . import policy, store
from .settings import POLICY

DEFAULTS = {
    "schedule_examples": "напомните через два часа\nсмогу оплатить завтра в 19:00",
    "clarify_examples": "оплачу после зарплаты\nнапомните вечером",
    "confirmation": "Хорошо, напомню {when}. Вы сможете оплатить по кнопке.",
    "clarification": "В какой день и во сколько вам удобно получить напоминание?",
}


def settings() -> dict:
    return {**DEFAULTS, **json.loads(store.kv_get("smart_reminders", "{}"))}


def validate_settings(values: dict) -> dict:
    result = {}
    for key in DEFAULTS:
        value = values.get(key)
        limit = 1000 if key.endswith("_examples") else 300
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError(f"Поле {key} должно содержать от 1 до {limit} символов.")
        result[key] = value.strip()
    fields = [(field, spec, conversion) for _, field, spec, conversion
              in Formatter().parse(result["confirmation"]) if field is not None]
    if not fields or any(field != "when" or spec or conversion for field, spec, conversion in fields):
        raise ValueError("В подтверждении нужна подстановка {when}.")
    return result


def format_when(when: datetime) -> str:
    return when.strftime("%d.%m.%Y в %H:%M")


def validate_time(raw: str, now: datetime) -> datetime:
    if not POLICY.get("allow_postpone", True):
        raise ValueError("Магазин отключил согласование времени оплаты.")
    if not isinstance(raw, str) or "T" not in raw:
        raise ValueError("Уточните точный день и время.")
    try:
        when = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("Уточните точный день и время.") from exc
    when = when.replace(tzinfo=store.TZ) if when.tzinfo is None else when.astimezone(store.TZ)
    when = when.replace(second=0, microsecond=0)
    if when <= now:
        raise ValueError("Это время уже прошло. Уточните другое время.")
    if when.date() > now.date() + timedelta(days=int(POLICY["max_postpone_days"])):
        raise ValueError("Дата выходит за пределы срока магазина. Уточните более близкую дату.")
    if policy.is_quiet(when):
        raise ValueError(f"Это тихие часы. Предложите {format_when(policy.quiet_end(when))} "
                         "и дождитесь согласия покупателя.")
    return when


def prompt(can_retry: bool = False) -> str:
    config = settings()
    examples = {key: config[key].splitlines() for key in ("schedule_examples", "clarify_examples")}
    return ("Используй schedule_reminder только когда из ответа и истории ясны день и время. "
            "Относительное время вычисляй от текущего времени магазина. Не додумывай час и не обещай "
            "напоминание до сохранения задачи. Для неоднозначного времени вызови ask_reminder_time. "
            + ("Если покупатель просит списать деньги с карты в определённый день, используй schedule_payment — это повтор "
               "списания с сохранённой карты; schedule_reminder — только сообщение со ссылкой.\n" if can_retry else
               "Договорённость означает только сообщение со ссылкой. Сохранённой карты нет — списать сам не можешь.\n")
            + "Примеры фраз покупателя:\n" + json.dumps(examples, ensure_ascii=False))
