import base64
import json
import os
import ssl
import time
import urllib.request
from pathlib import Path

import certifi

KEY_PATH = Path("/tmp/kalshi_ro.key")
SERIES = [
    "KXNBAGAME", "KXWNBAGAME", "KXNFLGAME", "KXNHLGAME",
    "KXNCAAMBGAME", "KXNCAAWBGAME", "KXNCAAFGAME", "KXMLBGAME",
    "KXEPLGAME", "KXUCLGAME", "KXLALIGAGAME", "KXSERIEAGAME",
    "KXBUNDESLIGAGAME", "KXLIGUE1GAME", "KXMLSGAME",
    "KXATPMATCH", "KXWTAMATCH", "KXATPCHALLENGERMATCH",
    "KXUFCFIGHT", "KXF1RACE", "KXPGATOUR",
]

def write_key() -> str:
    b64 = os.environ.get("KALSHI_PRIVATE_KEY_B64", "").strip()
    if not b64:
        raise RuntimeError("Missing KALSHI_PRIVATE_KEY_B64")
    raw = base64.b64decode(b64)
    KEY_PATH.write_bytes(raw)
    os.chmod(KEY_PATH, 0o600)
    return str(KEY_PATH)

def discover_tickers() -> list[str]:
    ctx = ssl.create_default_context(cafile=certifi.where())
    picked: list[str] = []
    for s in SERIES:
        url = f"https://external-api.kalshi.com/trade-api/v2/markets?series_ticker={s}&status=open&limit=25"
        try:
            with urllib.request.urlopen(url, context=ctx, timeout=8) as r:
                ms = json.loads(r.read().decode()).get("markets", [])
            mid = [m for m in ms if 0.10 <= float(m.get("yes_bid_dollars") or 0) <= 0.90]
            mid.sort(key=lambda m: (
                m.get("close_time") or m.get("expiration_time") or "9999",
                abs((float(m.get("yes_bid_dollars") or 0) + float(m.get("yes_ask_dollars") or 0)) / 2 - 0.5),
            ))
            if mid:
                picked.extend(m["ticker"] for m in mid[:4])
        except Exception:
            pass
        time.sleep(0.2)
    return list(dict.fromkeys(picked))

def main() -> None:
    key_id = os.environ.get("KALSHI_API_KEY_ID", "").strip()
    if not key_id:
        raise RuntimeError("Missing KALSHI_API_KEY_ID")
    key_path = write_key()
    tickers = discover_tickers()
    if not tickers:
        raise RuntimeError("No open Kalshi tickers discovered")
    print(f"[relay-runner] starting 24/7 read-only WS relay for {len(tickers)} tickers", flush=True)
    ingest_url = os.environ.get(
        "FLATLINE_INGEST_URL",
        "https://flatline-proxy.calmstone-6d76d6b8.westus2.azurecontainerapps.io/mm/pro/ingest",
    )
    os.execvp(
        "python3",
        [
            "python3", "kalshi_pro_relay.py",
            "--mode", "ws",
            "--api-key-id", key_id,
            "--private-key-path", key_path,
            "--ingest-url", ingest_url,
            "--tickers", ",".join(tickers),
        ],
    )

if __name__ == "__main__":
    main()
