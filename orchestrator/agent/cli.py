"""Консольный стенд: тот же агент без Telegram. Покупатель и менеджер — в одном терминале.

python -m agent.cli
  sim autopay anna          автосписание с карты *4642 (откажет insufficient_funds)
  sim checkout vera         покупатель открыл оплату на сайте и ушёл
  sim fake:card_expired boris   отказ, который тестовыми картами не получить
  tg anna                   считать, что у anna привязан Telegram (иначе ей уходят «письма»)
  tick                      найти отказы, выполнить запланированное
  say anna <текст>          покупатель пишет
  btn anna pay:1            покупатель жмёт кнопку
  mgr m:send:1 | a:1:ok     менеджер жмёт кнопку
  reply 1 <текст>           менеджер отвечает в случай
  time +3d | +2h            перемотать время магазина
  stats | cases | calls
"""
import asyncio
import re
import shlex

from . import report, store
from .brain import Brain
from .engine import Engine


class Console:
    async def send(self, customer, text, buttons):
        print(f"\n💬 → {customer['name']}: {text}")
        for b in buttons:
            print(f"     [{b.label}] {b.url or b.action}")

    async def to_manager(self, text, buttons, case_id=None):
        print(f"\n👔 менеджеру: {text}")
        for b in buttons:
            print(f"     [{b.label}] {b.action}")


async def main() -> None:
    engine = Engine(Console())
    Brain(engine)
    print(__doc__)
    while True:
        try:
            line = (await asyncio.to_thread(input, "\n> ")).strip()
        except EOFError:
            break
        if not line:
            continue
        cmd, _, rest = line.partition(" ")
        try:
            if cmd == "sim":
                scenario, cid = shlex.split(rest)
                print(await engine.simulate(scenario, cid))
            elif cmd == "tg":
                store.run("UPDATE customers SET tg_chat_id=-1 WHERE id=?", rest.strip())
            elif cmd == "tick":
                await engine.tick()
            elif cmd == "say":
                cid, _, text = rest.partition(" ")
                await engine.on_customer_text(store.customer(cid), text)
            elif cmd == "btn":
                cid, action = rest.split()
                print(await engine.on_button(store.customer(cid), action) or "")
            elif cmd == "mgr":
                print(await engine.on_manager_button(rest.strip()))
            elif cmd == "reply":
                case_id, _, text = rest.partition(" ")
                await engine.manager_reply(int(case_id), text)
            elif cmd == "time":
                m = re.fullmatch(r"\+(\d+)([dhm])", rest.strip())
                store.shift_clock(int(m.group(1)) * {"d": 86400, "h": 3600, "m": 60}[m.group(2)])
                print("Время магазина:", store.now().strftime("%d.%m.%Y %H:%M"))
                await engine.tick()
            elif cmd == "stats":
                print(report.stats())
            elif cmd == "cases":
                print(report.open_cases())
            elif cmd == "calls":
                print(report.calls_map())
            elif cmd in ("quit", "exit"):
                break
            else:
                print(__doc__)
        except Exception as e:
            print("Ошибка:", repr(e))


if __name__ == "__main__":
    asyncio.run(main())
