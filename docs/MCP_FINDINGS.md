# MCP ЮKassa: что есть на самом деле (проверено 05.12, 12:10)

Сервер: `https://mcp.yookassa.ru`, JSON-RPC по HTTP POST, заголовок `Authorization: Bearer $YOOKASSA_MCP_TOKEN`.
Сессия не нужна: `tools/list` и `tools/call` работают без `initialize`. Протокол 2025-06-18.
Полный ответ `tools/list` со схемами: `docs/mcp-probes/mcp_tools_list.json`. Вызов из консоли: `python3 orchestrator/tools/mcp_call.py`.

## Инструменты (7 шт.)

| Инструмент | Аргументы | Что отдаёт |
|---|---|---|
| create_payment | amount, description, gateway_id | id, status, confirmation_url |
| get_payment | id | amount, status, payment_method, confirmation_url, description, created_at |
| get_payments | created_at_gte/lte, status, payment_method, limit, next_cursor | items[] |
| create_invoice | amount, cart[], expires_at, description | id (`in-…`), url страницы оплаты |
| get_invoice | id | status, url, payment_details{id,status} после оплаты |
| get_refunds | payment_id, status, даты, limit | items[] |
| get_refund | id | возврат |

## Чего нет

- **Создания возврата нет** (только чтение возвратов).
- **Повторного списания нет**: в create_payment нет `payment_method_id`, `save_payment_method`, `metadata`, `return_url`, `receipt`.
- В схеме ответа get_payment **нет `cancellation_details`** — проверяем на реальном отказе.
- Итог: возвраты, автосписания и сохранение карты — только через API, нужен секретный ключ магазина.

## Что проверено руками

- `create_payment` на 10 ₽ → ошибка `invalid_request: Receipt is missing or illegal`.
  Магазин требует чек по 54-ФЗ, а поля `receipt` в MCP нет (лишнее поле сервер не пропускает).
- `create_invoice` на 10 ₽ → счёт создаётся, ссылка `https://yookassa.ru/my/i/…`.
  Документация пишет, что счета через MCP в тестовом магазине недоступны: создаются, но **оплатить нельзя**.
  12:40: на странице счёта «К оплате» → «Не получилось оплатить счёт, попробуйте ещё раз»; до ввода карты не доходит,
  платёж в get_payments не появляется, счёт остаётся pending.
- **Итог: в тестовом магазине через MCP сейчас нельзя провести ни одного платежа.** Нужно, чтобы организаторы
  отключили чеки в магазине (тогда заработает create_payment) или дали секретный ключ API.
- **13:07: в кабинете выключен «Режим проверки чеков» (Настройки → Онлайн-касса) → create_payment работает**,
  отдаёт `confirmation_url` на `yoomoney.ru/checkout/...` (форма ввода карты). Изменение применилось сразу.

## Тестовые карты (из документации)

Успех: 5555555555554444 (без 3-DS, годится для автоплатежей), 5555555555554477 (с 3-DS).
Срок — любой будущий, CVC и код 3-DS — любые.

Отказы (Mastercard): insufficient_funds 5555555555554600, card_expired 5555555555554543,
3d_secure_failed 5555555555554592, issuer_unavailable 5555555555554501, fraud_suspected 5555555555554568,
call_issuer 5555555555554535, general_decline 5555555555554527, invalid_csc 5555555555554626,
payment_method_limit_exceeded 5555555555554576, payment_method_restricted 5555555555554550.
Отказ автоплатежа после успешного сохранения карты: сохранить карту 5555555555554642, повтор даёт insufficient_funds.

## Проверка отказа (13:15)

- Платёж №1002, карта 4444 → `succeeded`. В ответе нет `payment_method`, хотя он есть в схеме.
- Платёж №1001, карта 4600 (insufficient_funds) → после отказа на форме платёж **остаётся `pending`**,
  а не `canceled`: покупатель может попробовать другую карту по той же ссылке.
- MCP отдаёт только поля из своей схемы. `cancellation_details` в ответе нет, и причину отказа через MCP
  не узнать вообще. Ждём, отдаст ли MCP причину, когда №1001 отменится по таймауту (ожидаем `expired_on_confirmation`).

Выводы для архитектуры:
- Отказ при оплате на форме видно через MCP только как «завис в pending» (покупатель ушёл), без причины.
- Настоящие причины (insufficient_funds, card_expired…) приходят сразу в `canceled` только у платежей
  без участия покупателя, то есть у автосписаний с сохранённой карты.
- Причину отказа ядро берёт из вебхука `payment.canceled` (в нём весь объект платежа) или из API по
  секретному ключу. MCP — для поиска платежей, ссылок на оплату и проверки, что оплата прошла.

## Секретный ключ и автосписания (13:25)

- Секретный ключ есть в кабинете (Интеграция → Ключи API), лежит в `.env` как `YOOKASSA_SECRET_KEY`. API: `https://api.yookassa.ru/v3`,
  Basic-авторизация `shopId:ключ`, на каждый POST заголовок `Idempotence-Key`. Чеки не нужны (проверка чеков выключена).
- API по платежу в `pending` (№1001) причину тоже не отдаёт: ни `payment_method`, ни ошибки попытки. Причину видно только в кабинете.
- Сохранение карты работает: платёж с `save_payment_method: true` и `confirmation.redirect` → покупатель платит на форме →
  `payment_method.saved = true`, `payment_method.id` = id первого платежа.
  №1003 — карта *4642 (для отказа), №1004 — карта *4444 (для успеха).
- Автосписание: `POST /v3/payments` с `payment_method_id` и `capture: true`, без участия покупателя.
  - с *4642 (№1005) → **сразу `canceled`, `cancellation_details: {party: payment_network, reason: insufficient_funds}`**;
  - с *4444 (№1006) → сразу `succeeded`.
- **MCP по отменённому автосписанию отдаёт `canceled` без причины** (get_payment и get_payments status=canceled).
  Значит, MCP режет ответ до своей схемы, и причину отказа даёт только API или вебхук.

Итого, кто что делает:
| Задача | Через что |
|---|---|
| Найти отказы | MCP `get_payments status=canceled` (+ `pending` дольше N минут) |
| Узнать причину | API `GET /v3/payments/{id}` или вебхук `payment.canceled` |
| Ссылка на оплату | MCP `create_payment` (для сохранения карты — API с `save_payment_method`) |
| Автосписание, повтор | API с `payment_method_id` |
| Возврат | API `POST /v3/refunds`; проверка — MCP `get_refunds` |
| Проверить, что оплачено | MCP `get_payment` |

## Что происходит с брошенной оплатой (14:10)

- Платёж №1001 (на форме карта 4600, покупатель ушёл) висел в `pending` около часа (10:07 → ~11:09 UTC),
  затем ЮKassa отменила его **с причиной последней попытки**: API → `canceled`, `insufficient_funds`, `payment_network`
  (не `expired_on_confirmation`).
- MCP по нему отдаёт `canceled` без причины — как и для автосписаний.
- Вывод: через 30 минут пишем покупателю «оплата не завершилась» (причина неизвестна), а когда примерно через час
  платёж отменится, ядро берёт причину из API и дописывает её в случай — дальше агент знает, что не хватило денег.
- Один раз за час `mcp.yookassa.ru` оборвал TLS-соединение — опрос должен переживать сбои сети.

## get_refunds запрещён (15:00)

- MCP `get_refunds` для нашего токена всегда отвечает `forbidden | Unspecified error. Transaction forbidden`
  (и с `payment_id`, и без). API `GET /v3/refunds?payment_id=…` работает. В коде: сначала MCP, при отказе — API.
- Вопрос организаторам: включить права на возвраты для MCP-токена тестового магазина.

## MCP для хакатона: `https://mcp.yookassa.ru/hackathon` (проверено 05.12, 21:00)

С тем же токеном адрес для хакатона даёт 9 инструментов вместо 7:

| Инструмент | Что нового |
|---|---|
| `create_payment` | `payment_method_id` — повтор списания по сохранённой карте без участия покупателя; `save_payment_method` (`required` / `optional`) — сохранить новую карту; `receipt` — чек |
| `create_refund` | возврат: `payment_id`, `amount`, `description`, `receipt` |
| `get_refunds` | работает (на обычном адресе для нашего токена — `forbidden`) |
| `get_receipts` | чеки по платежу или возврату |

Проверено на тестовом магазине через MCP: автосписание с карты *4444 — `succeeded`, с *4642 — `canceled`;
ссылка с сохранением карты; возврат — `succeeded`, виден в `get_refunds`.

Чего нет и здесь: `cancellation_details` в ответе `get_payment`. Причину отказа по-прежнему даёт только API.

Как это использует оркестратор (`agent/yookassa.py`): что умеет адрес MCP, код узнаёт из `tools/list`;
на адресе для хакатона автосписание, ссылка с сохранением карты и возврат идут через MCP, на обычном —
через API. В MCP нет ключа идемпотентности, поэтому в описание платежа/возврата добавляется короткая метка.
Если связь оборвалась после отправки, код не повторяет операцию, а ищет созданное по метке
(новый платёж появляется в `get_payments` примерно через 9 с — ищем до ~20 с). Не нашли — ошибка уходит
менеджеру, повторного списания нет. Проверено имитацией обрыва: платёж найден за 10 с, второго списания нет.

Итого API нужен только для причины отказа.
