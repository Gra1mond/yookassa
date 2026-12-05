#!/usr/bin/env python3
"""Вызов MCP ЮKassa из консоли.

  python3 tools/mcp_call.py list
  python3 tools/mcp_call.py get_payments '{"limit":5,"status":"canceled"}'
  python3 tools/mcp_call.py get_invoice '{"id":"in-..."}'
Токен берётся из .env (YOOKASSA_MCP_TOKEN), в вывод не попадает.
"""
import json, os, sys, urllib.request
from pathlib import Path

def load_env():
    env = Path(__file__).resolve().parent.parent / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

def rpc(method, params, rid=1):
    req = urllib.request.Request(
        os.environ.get("YOOKASSA_MCP_URL", "https://mcp.yookassa.ru"),
        data=json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["YOOKASSA_MCP_TOKEN"],
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())

def main():
    load_env()
    if len(sys.argv) < 2 or sys.argv[1] == "list":
        for t in rpc("tools/list", {})["result"]["tools"]:
            print(t["name"], list(t.get("inputSchema", {}).get("properties", {})))
        return
    args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    res = rpc("tools/call", {"name": sys.argv[1], "arguments": args})["result"]
    out = res.get("structuredContent") or [c.get("text") for c in res.get("content", [])]
    print(json.dumps({"isError": res.get("isError"), "data": out}, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
