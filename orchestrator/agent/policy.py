"""Правила, которые исполняет код, а не модель: группа причины, первое сообщение, кнопки, лимиты."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import store
from .settings import COMPANY, POLICY, TEMPLATES

GROUPS = {
    "client_error": ["invalid_csc", "invalid_card_number", "3d_secure_failed"],
    "no_funds": ["insufficient_funds", "payment_method_limit_exceeded"],
    "other_method": ["card_expired", "payment_method_restricted", "fraud_suspected", "country_forbidden"],
    "technical": ["internal_timeout", "issuer_unavailable"],
    "abandoned": ["expired_on_confirmation", "abandoned"],
    "do_not_push": ["permission_revoked", "canceled_by_merchant"],
    "unclear": ["call_issuer", "general_decline", "general_declined", "unknown"],
}

REASON_RU = {
    "insufficient_funds": "на карте не хватило денег",
    "payment_method_limit_exceeded": "превышен лимит по карте",
    "card_expired": "истёк срок действия карты",
    "payment_method_restricted": "банк ограничил операции по карте",
    "fraud_suspected": "банк заподозрил мошенничество и заблокировал платёж",
    "country_forbidden": "оплата картой из этой страны запрещена",
    "invalid_csc": "неверный CVC",
    "invalid_card_number": "неверный номер карты",
    "3d_secure_failed": "не пройдено подтверждение 3-D Secure",
    "internal_timeout": "технический сбой у ЮKassa",
    "issuer_unavailable": "банк карты был недоступен",
    "expired_on_confirmation": "покупатель не завершил оплату вовремя",
    "abandoned": "покупатель начал оплату на сайте и не завершил её (причина неизвестна)",
    "permission_revoked": "покупатель отозвал разрешение на автосписания",
    "canceled_by_merchant": "платёж отменил магазин",
    "call_issuer": "банк отклонил платёж без объяснения",
    "general_decline": "банк отклонил платёж без объяснения",
    "unknown": "причина неизвестна",
}


def group_of(reason: str | None) -> str:
    for group, reasons in GROUPS.items():
        if reason in reasons:
            return group
    return "unclear"


@dataclass
class Button:
    label: str
    action: str | None = None   # callback: обрабатывает код
    url: str | None = None      # ссылка на страницу оплаты ЮKassa


def remaining(case: dict) -> float:
    return round(max(0.0, (case["amount"] or 0) - (case["paid"] or 0)), 2)


def fmt_amount(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".00", "")


def first_name(customer: dict) -> str:
    return (customer.get("name") or "").split()[0] if customer.get("name") else "Здравствуйте"


def render(template_key: str, case: dict, customer: dict, amount: float | None = None) -> str:
    text = TEMPLATES[template_key]
    return text.format(name=first_name(customer), signature=COMPANY["signature"], company=COMPANY["name"],
                       product=case.get("product") or "заказ",
                       amount=fmt_amount(remaining(case) if amount is None else amount))


def first_message(case: dict, customer: dict, pay_url: str | None = None) -> tuple[str, list[Button]]:
    """Первое сообщение: текст по группе причины и одна кнопка оплаты. Всё остальное — разговором с агентом."""
    group = case["reason_group"]
    key = group if group in TEMPLATES else "unclear"
    label = "Завершить оплату" if group == "abandoned" else f"Оплатить {fmt_amount(remaining(case))} ₽"
    button = Button(label, url=pay_url) if pay_url else Button(label, f"pay:{case['id']}")
    return render(key, case, customer), [button]


def postpone_limit(case: dict) -> date:
    return (store.now() + timedelta(days=int(POLICY["max_postpone_days"]))).date()


def check_postpone(case: dict, when: date) -> str | None:
    """None — можно; иначе текст причины отказа (его увидит модель и перескажет покупателю)."""
    today = store.now().date()
    if case["postpones"] >= int(POLICY["max_postpones"]):
        return f"Перенос уже использован ({case['postpones']} из {POLICY['max_postpones']}). Дальше — только менеджер."
    if when <= today:
        return "Дата должна быть позже сегодняшней."
    if when > postpone_limit(case):
        return f"Перенос возможен не позже {postpone_limit(case):%d.%m.%Y}. Более поздняя дата — только через менеджера."
    return None


def postpone_options(case: dict) -> list[date]:
    today = store.now().date()
    days = {3, 7, int(POLICY["max_postpone_days"])}
    return [today + timedelta(days=d) for d in sorted(days)]


def is_quiet(moment: datetime | None = None) -> bool:
    start, end = POLICY.get("quiet_hours", [22, 9])
    hour = (moment or store.now()).hour
    return hour >= start or hour < end


def quiet_end(moment: datetime | None = None) -> datetime:
    moment = moment or store.now()
    start, end = POLICY.get("quiet_hours", [22, 9])
    target = moment.replace(hour=end, minute=0, second=0, microsecond=0)
    return target if moment.hour < end else target + timedelta(days=1)
