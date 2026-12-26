import base64
import json
import os
import signal
import ssl
import subprocess
import time
import urllib.request
from pathlib import Path

import certifi

KEY_PATH = Path("/tmp/kalshi_ro.key")

SERIES_CAPS: dict[str, int] = {
    "KXNBAGAME": 12,
    "KXNFLGAME": 12,
    "KXNHLGAME": 8,
    "KXEPLGAME": 2,
    "KXUCLGAME": 2,
    "KXLALIGAGAME": 1,
    "KXSERIEAGAME": 1,
    "KXBUNDESLIGAGAME": 1,
    "KXLIGUE1GAME": 1,
    "KXMLSGAME": 1,
    "KXNCAAFGAME": 4,
    "KXNCAAMBGAME": 2,
}

OPTIONAL_OTHER_CAPS: dict[str, int] = {
    "KXWNBAGAME": 2,
    "KXNCAAWBGAME": 2,
    "KXMLBGAME": 2,
    "KXATPMATCH": 2,
    "KXWTAMATCH": 2,
    "KXUFCFIGHT": 2,
    "KXF1RACE": 2,
    "KXPGATOUR": 2,
}

def active_series_caps() -> dict[str, int]:
    caps = dict(SERIES_CAPS)
    if os.environ.get("RELAY_INCLUDE_OTHER", "").strip() in ("1", "true", "yes"):
        caps.update(OPTIONAL_OTHER_CAPS)
    return caps

def write_key() -> str:
    b64 = os.environ.get("KALSHI_PRIVATE_KEY_B64", "").strip()
    if not b64:
        raise RuntimeError("Missing KALSHI_PRIVATE_KEY_B64")
    raw = base64.b64decode(b64)
    KEY_PATH.write_bytes(raw)
    os.chmod(KEY_PATH, 0o600)
    return str(KEY_PATH)

def discover_tickers(series_caps: dict[str, int] | None = None) -> list[str]:
    caps = series_caps if series_caps is not None else active_series_caps()
    ctx = ssl.create_default_context(cafile=certifi.where())
    picked: list[str] = []
    for s, cap in caps.items():
        if cap <= 0:
            continue
        url = f"https://external-api.kalshi.com/trade-api/v2/markets?series_ticker={s}&status=open&limit=50"
        try:
            with urllib.request.urlopen(url, context=ctx, timeout=8) as r:
                ms = json.loads(r.read().decode()).get("markets", [])
            mid = [m for m in ms if 0.10 <= float(m.get("yes_bid_dollars") or 0) <= 0.90]
            mid.sort(key=lambda m: (
                m.get("close_time") or m.get("expiration_time") or "9999",
                abs((float(m.get("yes_bid_dollars") or 0) + float(m.get("yes_ask_dollars") or 0)) / 2 - 0.5),
            ))
            if mid:
                picked.extend(m["ticker"] for m in mid[:cap])
        except Exception:
            pass
        time.sleep(0.15)
    return list(dict.fromkeys(picked))

def main() -> None:
    key_id = os.environ.get("KALSHI_API_KEY_ID", "").strip()
    if not key_id:
        raise RuntimeError("Missing KALSHI_API_KEY_ID")
    key_path = write_key()
    ingest_url = os.environ.get(
        "FLATLINE_INGEST_URL",
        "https://flatline-proxy.calmstone-6d76d6b8.westus2.azurecontainerapps.io/mm/pro/ingest",
    )
    refresh_sec = max(300, int(os.environ.get("RELAY_REFRESH_SEC", "21600")))
    stopping = False
    proc: subprocess.Popen | None = None

    def _handle_stop(_signum, _frame):
        nonlocal stopping
        stopping = True
        if proc and proc.poll() is None:
            proc.terminate()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    while not stopping:
        tickers = discover_tickers()
        if not tickers:
            print("[relay-runner] no open tickers found; retrying in 60s", flush=True)
            time.sleep(60)
            continue
        print(f"[relay-runner] starting 24/7 read-only WS relay for {len(tickers)} tickers (refresh={refresh_sec}s)", flush=True)
        proc = subprocess.Popen(
            [
                "python3", "kalshi_pro_relay.py",
                "--mode", "ws",
                "--api-key-id", key_id,
                "--private-key-path", key_path,
                "--ingest-url", ingest_url,
                "--tickers", ",".join(tickers),
            ]
        )
        cycle_start = time.monotonic()
        while not stopping and proc.poll() is None:
            if (time.monotonic() - cycle_start) >= refresh_sec:
                print("[relay-runner] refresh window reached; rotating to fresh tickers", flush=True)
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            time.sleep(5)
        if not stopping and proc.poll() is not None and (time.monotonic() - cycle_start) < refresh_sec:
            print(f"[relay-runner] relay exited (code={proc.returncode}); restarting in 15s", flush=True)
            time.sleep(15)

if __name__ == "__main__":
    main()
