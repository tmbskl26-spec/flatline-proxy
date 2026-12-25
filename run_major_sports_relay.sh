#!/usr/bin/env zsh
set -euo pipefail

source ~/.kalshi/env

TICKERS=$(python3 - << 'EOF'
import json, ssl, time, certifi, urllib.request

ctx = ssl.create_default_context(cafile=certifi.where())
series = [
    # US Major Pro & College
    "KXNBAGAME", "KXWNBAGAME", "KXNFLGAME", "KXNHLGAME",
    "KXNCAAMBGAME", "KXNCAAWBGAME", "KXNCAAFGAME", "KXMLBGAME",
    # Major Soccer
    "KXEPLGAME", "KXUCLGAME", "KXLALIGAGAME", "KXSERIEAGAME",
    "KXBUNDESLIGAGAME", "KXLIGUE1GAME", "KXMLSGAME",
    # Tennis & Other Majors
    "KXATPMATCH", "KXWTAMATCH", "KXATPCHALLENGERMATCH",
    "KXUFCFIGHT", "KXF1RACE", "KXPGATOUR",
]

picked = []
for s in series:
    url = f"https://external-api.kalshi.com/trade-api/v2/markets?series_ticker={s}&status=open&limit=20"
    try:
        with urllib.request.urlopen(url, context=ctx, timeout=8) as r:
            ms = json.loads(r.read().decode()).get("markets", [])
        mid = [m for m in ms if 0.15 <= float(m.get("yes_bid_dollars") or 0) <= 0.85]
        mid.sort(key=lambda m: abs((float(m.get("yes_bid_dollars") or 0) + float(m.get("yes_ask_dollars") or 0)) / 2 - 0.5))
        if mid:
            picked.extend(m["ticker"] for m in mid[:3])
    except Exception:
        pass
    time.sleep(0.25)

print(",".join(dict.fromkeys(picked)))
EOF
)

if [ -z "$TICKERS" ]; then
  echo "No open tickers found."
  exit 1
fi

echo "Starting read-only WS relay for: $TICKERS"
exec python3 kalshi_pro_relay.py \
  --mode ws \
  --api-key-id "$KALSHI_API_KEY_ID" \
  --private-key-path ~/.kalshi/prod_readonly.key \
  --tickers "$TICKERS"
