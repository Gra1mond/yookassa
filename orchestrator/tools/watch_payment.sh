#!/usr/bin/env bash
# Ждёт, пока платёж выйдет из pending, и сохраняет полный ответ MCP.
# usage: tools/watch_payment.sh <payment_id> [interval_sec] [max_hours]
cd "$(dirname "$0")/.." || exit 1
set -a; . ./.env; set +a
id=$1; iv=${2:-60}; maxh=${3:-6}; end=$(( $(date +%s) + maxh*3600 ))
while [ "$(date +%s)" -lt "$end" ]; do
  raw=$(curl -sS -m 30 -X POST "$YOOKASSA_MCP_URL" -H "Authorization: Bearer $YOOKASSA_MCP_TOKEN" \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -H 'MCP-Protocol-Version: 2025-06-18' \
    --data "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"get_payment\",\"arguments\":{\"id\":\"$id\"}}}")
  st=$(printf '%s' "$raw" | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"].get("structuredContent",{}).get("status","?"))' 2>/dev/null)
  if [ -n "$st" ] && [ "$st" != "pending" ] && [ "$st" != "?" ]; then
    printf '%s\n' "$raw" > "docs/probe_payment_${id}_final.json"
    echo "$(date '+%H:%M:%S') status=$st"; printf '%s\n' "$raw"; exit 0
  fi
  sleep "$iv"
done
echo "still pending after ${maxh}h"; exit 2
