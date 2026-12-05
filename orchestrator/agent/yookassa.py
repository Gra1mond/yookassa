"""Доступ к ЮKassa.

MCP (основной путь): найти платежи, создать ссылку на оплату, проверить оплату, посмотреть возвраты.
API (только то, чего нет в MCP): причина отказа, автосписание по сохранённой карте, возврат,
ссылка с сохранением новой карты. Каждый вызов пишется в журнал calls — из него строится карта вызовов.
"""
import json
import uuid

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from . import store
from .settings import COMPANY, MCP_TOKEN, MCP_URL, YK_SECRET_KEY, YK_SHOP_ID


class YooKassaError(Exception):
    pass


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
        raise YooKassaError(f"MCP {name}: {e!r}") from e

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
