"""Настройки: секреты из .env, правила магазина из config/company.yaml."""
import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if value[:1] in ('"', "'"):
            value = value.strip('"').strip("'")
        elif " #" in value or value.startswith("#"):  # комментарий в конце строки, как в .env.example
            value = value.split(" #", 1)[0].strip() if not value.startswith("#") else ""
        os.environ.setdefault(key.strip(), value)


_load_env(ROOT / ".env")

# ЮKassa и wellflow доступны напрямую и так в разы быстрее; через VPN-прокси идёт только Telegram
_DIRECT = "localhost,127.0.0.1,yookassa.ru,.yookassa.ru,wellflow.dev,.wellflow.dev"
for _var in ("NO_PROXY", "no_proxy"):
    os.environ[_var] = ",".join(filter(None, [os.environ.get(_var, ""), _DIRECT]))


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name) or default


CONFIG = yaml.safe_load(Path(env("COMPANY_CONFIG", str(ROOT / "config" / "company.yaml"))).read_text(encoding="utf-8"))
COMPANY: dict = CONFIG["company"]
POLICY: dict = CONFIG["policy"]
TEMPLATES: dict = CONFIG["templates"]
DEFAULT_TEMPLATE_VARS = ["name", "signature", "company", "product", "amount"]  # подстановки в шаблонах
LLM_CFG: dict = CONFIG.get("llm", {})

DB_PATH = Path(env("DB_PATH", str(ROOT / "data" / "agent.db")))

YK_SHOP_ID = env("YOOKASSA_SHOP_ID")
YK_SECRET_KEY = env("YOOKASSA_SECRET_KEY")
MCP_URL = env("YOOKASSA_MCP_URL", "https://mcp.yookassa.ru")
MCP_TOKEN = env("YOOKASSA_MCP_TOKEN")
GO_CORE_URL = env("GO_CORE_URL")
CORE_INTERNAL_TOKEN = env("CORE_INTERNAL_TOKEN")

TG_TOKEN = env("TELEGRAM_BOT_TOKEN")
MANAGER_CODE = env("MANAGER_CODE", "")

LLM_API_KEY = env("LLM_API_KEY")
LLM_BASE_URL = env("LLM_BASE_URL")          # адрес посредника (wellflow); пусто — API Anthropic напрямую
LLM_AUTH = env("LLM_AUTH", "x-api-key")     # x-api-key или bearer — как требует посредник
LLM_MODEL = env("LLM_MODEL", LLM_CFG.get("model", "claude-opus-5-5"))


def mask(secret: str | None) -> str:
    if not secret:
        return "<нет>"
    return secret[:4] + "…" + secret[-3:] if len(secret) > 10 else "***"
