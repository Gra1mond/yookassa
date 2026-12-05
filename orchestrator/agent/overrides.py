"""Правки настроек магазина из чата/мини-приложения поверх config/company.yaml.

Хранятся в kv (policy_override, templates_override, company_override) и применяются к живым словарям
POLICY / TEMPLATES / COMPANY, поэтому действуют сразу, без перезапуска.
"""
import copy
import json

from . import store
from .settings import COMPANY, POLICY, TEMPLATES

TARGETS = {"policy": POLICY, "templates": TEMPLATES, "company": COMPANY}
DEFAULTS = {kind: copy.deepcopy(target) for kind, target in TARGETS.items()}


def apply() -> None:
    for kind, target in TARGETS.items():
        target.clear()
        target.update(copy.deepcopy(DEFAULTS[kind]))
        target.update(json.loads(store.kv_get(f"{kind}_override", "{}")))


def save(kind: str, values: dict) -> None:
    key = f"{kind}_override"
    current = json.loads(store.kv_get(key, "{}"))
    current.update(values)
    store.kv_set(key, json.dumps(current, ensure_ascii=False))
    TARGETS[kind].update(values)


def reset(kind: str, keys: list[str] | None = None) -> None:
    key = f"{kind}_override"
    current = json.loads(store.kv_get(key, "{}"))
    for k in keys or list(current):
        current.pop(k, None)
    store.kv_set(key, json.dumps(current, ensure_ascii=False))
    apply()


def changed(kind: str) -> set[str]:
    return set(json.loads(store.kv_get(f"{kind}_override", "{}")))
