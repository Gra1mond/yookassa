"""HTTP-контракт с ядром восстановления платежей."""
import httpx

from . import yookassa as yk
from .settings import CORE_INTERNAL_TOKEN, GO_CORE_URL


async def request(method: str, path: str):
    if not GO_CORE_URL or not CORE_INTERNAL_TOKEN:
        raise yk.YooKassaError("Настройте GO_CORE_URL и CORE_INTERNAL_TOKEN.")
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.request(method, GO_CORE_URL.rstrip("/") + "/internal" + path,
                                            headers={"Authorization": f"Bearer {CORE_INTERNAL_TOKEN}"})
        response.raise_for_status()
        return None if response.status_code == 204 else response.json()
    except httpx.HTTPStatusError as exc:
        raise yk.YooKassaError(f"Go API: HTTP {exc.response.status_code}") from exc
    except (httpx.RequestError, ValueError) as exc:
        raise yk.YooKassaError("Go API недоступен или вернул неверный ответ.") from exc


async def open_cases() -> list[dict]:
    return await request("GET", "/cases?status=open")


async def get_case(case_id: str) -> dict:
    return await request("GET", f"/cases/{case_id}")


async def attach(case_id: str, payment_id: str) -> None:
    await request("PUT", f"/cases/{case_id}/payments/{payment_id}")


async def register_original(payment_id: str) -> None:
    await request("PUT", f"/original-payments/{payment_id}")


async def detach(case_id: str, payment_id: str) -> None:
    """Снять неоплаченную попытку с кейса (например, ссылку на всю сумму, когда выбрали оплату частями)."""
    await request("DELETE", f"/cases/{case_id}/payments/{payment_id}")
