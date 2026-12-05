"""Доступ к ЮKassa.

MCP — основной путь: найти платежи, создать ссылку на оплату, проверить оплату и возвраты. На адресе MCP
для хакатона (`/hackathon`) через MCP идут и денежные операции: повтор автосписания по сохранённой карте,
ссылка с сохранением новой карты, возврат. Что умеет текущий адрес, код узнаёт из tools/list сам.
API — только то, чего в MCP нет: причина отказа (cancellation_details), а на обычном адресе MCP — и деньги.
Каждый вызов пишется в журнал calls — из него строится карта вызовов.
"""
import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from . import store
from .settings import COMPANY, MCP_TOKEN, MCP_URL, YK_SECRET_KEY, YK_SHOP_ID


class YooKassaError(Exception):
    def __init__(self, message: str, network: bool = False):
        super().__init__(message)
        self.network = network  # сеть оборвалась: операция могла выполниться на стороне ЮKassa


def money(value: float) -> dict:
    return {"value": f"{value:.2f}", "currency": "RUB"}


# ---------------- MCP ----------------
async def mcp_call(name: str, args: dict, case_id: int | None = None) -> dict:
    http = create_mcp_http_client(headers={"Authorization": f"Bearer {MCP_TOKEN}"})
    try:
        async with http, streamable_http_client(MCP_URL, http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                result = await session.call_tool(name, args)
    except Exception as e:  # сеть, протокол
        store.log_call("mcp", name, case_id, False, repr(e))
        raise YooKassaError(f"MCP {name}: {e!r}", network=True) from e

    texts = [c.text for c in (result.content or []) if getattr(c, "type", "") == "text"]
    if result.is_error:
        store.log_call("mcp", name, case_id, False, " | ".join(texts))
        raise YooKassaError(f"MCP {name}: {' | '.join(texts)}")
    data = result.structured_content
    if data is None and texts:
        data = json.loads(texts[0])
    store.log_call("mcp", name, case_id, True, json.dumps(args, ensure_ascii=False))
    return data or {}


async def mcp_get_payment(payment_id: str, case_id: int | None = None) -> dict:
    return await mcp_call("get_payment", {"id": payment_id}, case_id)


async def mcp_list_payments(status: str | None = None, since_iso: str | None = None, limit: int = 100) -> list[dict]:
    args: dict = {"limit": limit}
    if status:
        args["status"] = status
    if since_iso:
        args["created_at_gte"] = since_iso
    return (await mcp_call("get_payments", args)).get("items", [])


async def mcp_create_payment(amount: float, description: str, case_id: int | None = None) -> dict:
    return await mcp_call("create_payment", {"amount": money(amount), "description": description[:128]}, case_id)


async def mcp_get_refunds(payment_id: str, case_id: int | None = None) -> list[dict]:
    """Возвраты по платежу: сначала MCP; у тестового токена get_refunds отвечает forbidden — тогда API."""
    try:
        return (await mcp_call("get_refunds", {"payment_id": payment_id}, case_id)).get("items", [])
    except YooKassaError:
        return (await _api("GET", f"/refunds?payment_id={payment_id}", "refunds (MCP запрещён)", case_id)).get("items", [])


# ---------------- API ----------------
API = "https://api.yookassa.ru/v3"


async def _api(method: str, path: str, name: str, case_id: int | None, body: dict | None = None,
               idem_key: str | None = None) -> dict:
    headers = {"Idempotence-Key": idem_key or str(uuid.uuid4())} if method == "POST" else {}
    try:
        async with httpx.AsyncClient(timeout=40, auth=(YK_SHOP_ID, YK_SECRET_KEY)) as http:
            r = await http.request(method, API + path, json=body, headers=headers)
        data = r.json()
    except Exception as e:
        store.log_call("api", name, case_id, False, repr(e))
        raise YooKassaError(f"API {name}: {e!r}") from e
    if r.status_code >= 400:
        store.log_call("api", name, case_id, False, f"{r.status_code} {data.get('description', '')}")
        raise YooKassaError(f"API {name}: {r.status_code} {data.get('description', data)}")
    store.log_call("api", name, case_id, True, path)
    return data


async def api_get_payment(payment_id: str, case_id: int | None = None) -> dict:
    """Полный объект платежа — в нём есть cancellation_details, которых MCP не отдаёт."""
    return await _api("GET", f"/payments/{payment_id}", "get_payment(причина)", case_id)


async def api_autopay(method_id: str, amount: float, description: str, idem_key: str,
                      case_id: int | None = None) -> dict:
    body = {"amount": money(amount), "capture": True, "payment_method_id": method_id,
            "description": description[:128]}
    return await _api("POST", "/payments", "автосписание", case_id, body, idem_key)


async def api_payment_link(amount: float, description: str, save_method: bool, idem_key: str,
                           case_id: int | None = None) -> dict:
    body = {"amount": money(amount), "capture": True, "save_payment_method": save_method,
            "confirmation": {"type": "redirect", "return_url": COMPANY.get("return_url", "https://example.com")},
            "description": description[:128]}
    return await _api("POST", "/payments", "ссылка с сохранением карты", case_id, body, idem_key)


async def api_refund(payment_id: str, amount: float, description: str, idem_key: str,
                     case_id: int | None = None) -> dict:
    body = {"payment_id": payment_id, "amount": money(amount), "description": description[:250]}
    return await _api("POST", "/refunds", "возврат", case_id, body, idem_key)


# ---------------- деньги: MCP, если адрес это умеет, иначе API ----------------
_caps: dict | None = None


async def mcp_capabilities() -> dict:
    """Какие денежные операции умеет MCP по текущему адресу. Кэшируем только успешный ответ."""
    global _caps
    if _caps is not None:
        return _caps
    http = create_mcp_http_client(headers={"Authorization": f"Bearer {MCP_TOKEN}"})
    try:
        async with http, streamable_http_client(MCP_URL, http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
    except Exception:  # noqa: BLE001 — не знаем, что умеет MCP: деньги пойдут через API
        return {"autopay": False, "save_card": False, "refund": False}
    props = {t.name: set((t.input_schema or {}).get("properties", {})) for t in tools}
    create = props.get("create_payment", set())
    _caps = {"autopay": "payment_method_id" in create, "save_card": "save_payment_method" in create,
             "refund": "create_refund" in props}
    return _caps


def _mark(key: str) -> str:
    """Короткая метка операции в описании: в MCP нет ключа идемпотентности, по метке находим уже созданное."""
    return "#" + hashlib.sha1(key.encode()).hexdigest()[:6]


def _with_mark(description: str, key: str, limit: int = 128) -> str:
    mark = _mark(key)
    return description[: limit - len(mark) - 1] + " " + mark


async def _find_created_payment(mark: str, case_id: int | None, attempts: int = 6) -> dict | None:
    """Новый платёж появляется в списке MCP примерно через 9 с (замер 05.12), поэтому ищем ~20 с."""
    since = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat(timespec="seconds").replace("+00:00", "Z")
    for attempt in range(attempts):
        if attempt:
            await asyncio.sleep(4)
        try:
            items = await mcp_list_payments(None, since)
        except YooKassaError:
            continue
        for p in items:
            if mark in (p.get("description") or ""):
                store.log_call("mcp", "get_payments (поиск после сбоя сети)", case_id, True, mark)
                return p
    return None


async def _mcp_create_payment_safely(args: dict, key: str, case_id: int | None) -> dict:
    """create_payment с деньгами без повтора вслепую: при обрыве связи ищем платёж по метке."""
    try:
        return await mcp_call("create_payment", args, case_id)
    except YooKassaError as e:
        if not e.network:
            raise
        found = await _find_created_payment(_mark(key), case_id)
        if found:
            return found
        raise


async def autopay(method_id: str, amount: float, description: str, idem_key: str, case_id: int | None = None) -> dict:
    """Повтор списания по сохранённой карте без участия покупателя. Ответ в форме API: id, status,
    cancellation_details (причину отказа MCP не отдаёт — её дописываем из API)."""
    if (await mcp_capabilities())["autopay"]:
        p = await _mcp_create_payment_safely(
            {"amount": money(amount), "description": _with_mark(description, idem_key), "payment_method_id": method_id},
            idem_key, case_id)
        if p.get("status") == "canceled":
            p["cancellation_details"] = (await api_get_payment(p["id"], case_id)).get("cancellation_details")
        return p
    return await api_autopay(method_id, amount, description, idem_key, case_id)


async def payment_link_saving_card(amount: float, description: str, idem_key: str, case_id: int | None = None) -> dict:
    """Ссылка на оплату, после которой карта сохраняется для следующих списаний. Ответ в форме API."""
    if (await mcp_capabilities())["save_card"]:
        p = await _mcp_create_payment_safely(
            {"amount": money(amount), "description": _with_mark(description, idem_key),
             "save_payment_method": "required"},  # карта нужна для следующих списаний подписки
            idem_key, case_id)
        p["confirmation"] = {"type": "redirect", "confirmation_url": p.get("confirmation_url")}
        return p
    return await api_payment_link(amount, description, True, idem_key, case_id)


async def refund(payment_id: str, amount: float, description: str, idem_key: str, case_id: int | None = None) -> dict:
    """Возврат (только после подтверждения менеджера — это проверяет engine)."""
    if not (await mcp_capabilities())["refund"]:
        return await api_refund(payment_id, amount, description, idem_key, case_id)
    marked = _with_mark(description, idem_key, limit=250)
    args = {"payment_id": payment_id, "amount": money(amount), "description": marked}
    try:
        return await mcp_call("create_refund", args, case_id)
    except YooKassaError as e:
        if not e.network:
            raise
        for r in await mcp_get_refunds(payment_id, case_id):  # возврат мог пройти до обрыва связи
            if _mark(idem_key) in (r.get("description") or ""):
                return r
        raise
