from __future__ import annotations

import argparse
import asyncio
import base64
from datetime import datetime, timezone
import json
import os
import ssl
import time
from typing import Any
from urllib.parse import urlparse

import httpx
import websockets

try:
    import certifi
    _SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    _SSL_CTX = ssl.create_default_context()

DEFAULT_WS_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
DEMO_WS_URL = "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"
DEFAULT_REST_BASE = "https://api.elections.kalshi.com/trade-api/v2"
DEMO_REST_BASE = "https://external-api.demo.kalshi.co/trade-api/v2"
ALLOWED_READ_ONLY_CHANNELS = frozenset({"ticker", "trade", "orderbook_delta"})
DEFAULT_INGEST_URL = (
    "https://flatline-proxy.calmstone-6d76d6b8.westus2.azurecontainerapps.io/mm/pro/ingest"
)


def build_subscribe_payload(
    tickers: list[str],
    channels: list[str] | None = None,
    cmd_id: int = 1,
) -> dict[str, Any]:
    ch_list = [c.strip() for c in (channels or ["ticker", "trade"]) if c.strip()]
    blocked = [c for c in ch_list if c not in ALLOWED_READ_ONLY_CHANNELS]
    if blocked:
        raise ValueError(f"Blocked non-read-only Kalshi WS channel(s): {blocked}")
    return {
        "id": cmd_id,
        "cmd": "subscribe",
        "params": {
            "channels": ch_list,
            "market_tickers": [t.strip().upper() for t in tickers if t.strip()],
        },
    }


def build_kalshi_ws_headers(
    api_key_id: str,
    private_key_pem: bytes | str,
    ws_path: str = "/trade-api/ws/v2",
    timestamp_ms: int | None = None,
) -> dict[str, str]:
    """Build signed read-only Kalshi WS v2 handshake headers (supports Ed25519 & RSA-PSS)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

    pem_bytes = private_key_pem.encode("utf-8") if isinstance(private_key_pem, str) else private_key_pem
    key = serialization.load_pem_private_key(pem_bytes, password=None)
    ts_str = str(int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms))
    msg = f"{ts_str}GET{ws_path}".encode("utf-8")

    if isinstance(key, ed25519.Ed25519PrivateKey):
        sig = key.sign(msg)
    elif isinstance(key, rsa.RSAPrivateKey):
        sig = key.sign(
            msg,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
    else:
        raise ValueError(f"Unsupported Kalshi private key type: {type(key).__name__}")

    return {
        "KALSHI-ACCESS-KEY": api_key_id.strip(),
        "KALSHI-ACCESS-TIMESTAMP": ts_str,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode("ascii"),
    }


def load_ws_auth_headers(ws_url: str, key_id: str | None, key_path: str | None) -> dict[str, str] | None:
    if not key_id or not key_path:
        return None
    pem = Path_read_bytes(key_path)
    ws_path = urlparse(ws_url).path or "/trade-api/ws/v2"
    return build_kalshi_ws_headers(key_id, pem, ws_path=ws_path)


def Path_read_bytes(path_str: str) -> bytes:
    with open(os.path.expanduser(path_str), "rb") as fh:
        return fh.read()


def _to_dollars(val: Any) -> float | None:
    if val is None:
        return None
    f = float(val)
    return f if f <= 1.0 else round(f / 100.0, 4)


def minutes_to_expiry_from_iso(close_time: str | None, now_ts: float | None = None) -> float | None:
    if not close_time or not isinstance(close_time, str):
        return None
    try:
        dt = datetime.fromisoformat(close_time.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = time.time() if now_ts is None else now_ts
        return round(max(0.0, (dt.timestamp() - now) / 60.0), 1)
    except ValueError:
        return None


def _normalize_book_levels(levels: Any) -> list[list[float]]:
    out: list[list[float]] = []
    if not isinstance(levels, list):
        return out
    for lvl in levels:
        if isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
            px = _to_dollars(lvl[0])
            try:
                qty = float(lvl[1])
            except (TypeError, ValueError):
                continue
            if px is not None and qty > 0:
                out.append([px, qty])
    return out


async def flush_batch(
    client: httpx.AsyncClient,
    ingest_url: str,
    batch: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not batch:
        return None
    resp = await client.post(ingest_url, json={"messages": batch})
    resp.raise_for_status()
    batch.clear()
    return resp.json()


async def run_rest_poll(
    tickers: list[str],
    rest_base: str = DEFAULT_REST_BASE,
    ingest_url: str = DEFAULT_INGEST_URL,
    poll_interval: float = 10.0,
    book_depth: int = 10,
) -> None:
    clean_tickers = [t.strip().upper() for t in tickers if t.strip()]
    if not clean_tickers:
        raise ValueError("Provide at least one market ticker.")
    seen_trade_ids: set[str] = set()
    async with httpx.AsyncClient(timeout=15.0) as client:
        while True:
            batch: list[dict[str, Any]] = []
            now_ts = time.time()
            for tk in clean_tickers:
                try:
                    mr, obr, tr = await asyncio.gather(
                        client.get(f"{rest_base}/markets/{tk}"),
                        client.get(f"{rest_base}/markets/{tk}/orderbook", params={"depth": book_depth}),
                        client.get(f"{rest_base}/markets/trades", params={"ticker": tk, "limit": 25}),
                    )
                    mr.raise_for_status()
                    mkt = mr.json().get("market", {})
                    yb = _to_dollars(mkt.get("yes_bid_dollars", mkt.get("yes_bid")))
                    ya = _to_dollars(mkt.get("yes_ask_dollars", mkt.get("yes_ask")))
                    close_time = mkt.get("close_time") or mkt.get("expiration_time")
                    batch.append({
                        "type": "ticker",
                        "msg": {
                            "market_ticker": tk,
                            "yes_bid_dollars": yb,
                            "yes_ask_dollars": ya,
                            "volume": mkt.get("volume"),
                            "open_interest": mkt.get("open_interest"),
                            "close_time": close_time,
                            "minutes_to_expiry": minutes_to_expiry_from_iso(close_time, now_ts=now_ts),
                        },
                    })
                    if obr.status_code == 200:
                        ob = obr.json().get("orderbook_fp") or obr.json().get("orderbook") or {}
                        yes_lvls = _normalize_book_levels(ob.get("yes_dollars") or ob.get("yes"))
                        no_lvls = _normalize_book_levels(ob.get("no_dollars") or ob.get("no"))
                        if yes_lvls or no_lvls:
                            batch.append({
                                "type": "orderbook_snapshot",
                                "msg": {
                                    "market_ticker": tk,
                                    "yes_dollars": yes_lvls,
                                    "no_dollars": no_lvls,
                                },
                            })
                    tr.raise_for_status()
                    for trade in tr.json().get("trades", []):
                        tid = str(trade.get("trade_id") or "")
                        if tid and tid in seen_trade_ids:
                            continue
                        if tid:
                            seen_trade_ids.add(tid)
                        yp = _to_dollars(trade.get("yes_price_dollars", trade.get("yes_price")))
                        batch.append({
                            "type": "trade",
                            "msg": {
                                "market_ticker": tk,
                                "count_fp": trade.get("count_fp", trade.get("count", 0)),
                                "yes_price_dollars": yp,
                                "taker_side": trade.get("taker_side"),
                                "ts": trade.get("created_time"),
                            },
                        })
                except httpx.HTTPError as exc:
                    print(f"[relay-rest] {tk} error: {exc}", flush=True)
            if len(seen_trade_ids) > 5000:
                seen_trade_ids.clear()
            if batch:
                res = await flush_batch(client, ingest_url, batch)
                if res:
                    print(
                        f"[relay-rest] flushed ingested={res.get('ingested')} total={res.get('messages_total')}",
                        flush=True,
                    )
            await asyncio.sleep(poll_interval)


async def run_relay(
    tickers: list[str],
    ws_url: str = DEFAULT_WS_URL,
    ingest_url: str = DEFAULT_INGEST_URL,
    channels: list[str] | None = None,
    batch_size: int = 25,
    flush_interval: float = 1.0,
    max_messages: int | None = None,
    api_key_id: str | None = None,
    private_key_path: str | None = None,
) -> None:
    clean_tickers = [t.strip().upper() for t in tickers if t.strip()]
    if not clean_tickers:
        raise ValueError("Provide at least one market ticker.")
    sub = build_subscribe_payload(clean_tickers, channels=channels)
    batch: list[dict[str, Any]] = []
    seen = 0
    last_flush = time.monotonic()

    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            try:
                auth_headers = load_ws_auth_headers(ws_url, api_key_id, private_key_path)
                async with websockets.connect(
                    ws_url,
                    ssl=_SSL_CTX,
                    additional_headers=auth_headers,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    await ws.send(json.dumps(sub))
                    print(f"[relay-ws] subscribed {len(clean_tickers)} tickers -> {ingest_url}", flush=True)
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(msg, dict) and msg.get("type") in {
                            "ticker",
                            "trade",
                            "orderbook_snapshot",
                            "orderbook_delta",
                        }:
                            batch.append(msg)
                            seen += 1
                        now = time.monotonic()
                        if batch and (len(batch) >= batch_size or (now - last_flush) >= flush_interval):
                            res = await flush_batch(client, ingest_url, batch)
                            last_flush = now
                            if res:
                                print(
                                    f"[relay-ws] flushed ingested={res.get('ingested')} total={res.get('messages_total')}",
                                    flush=True,
                                )
                        if max_messages is not None and seen >= max_messages:
                            await flush_batch(client, ingest_url, batch)
                            return
            except (OSError, websockets.WebSocketException, httpx.HTTPError) as exc:
                print(f"[relay-ws] reconnect after error: {exc}", flush=True)
                await asyncio.sleep(3.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Kalshi v2 -> FlatLine /mm/pro/ingest relay")
    parser.add_argument("--mode", choices=["rest", "ws"], default="rest")
    parser.add_argument("--tickers", default=os.getenv("KALSHI_PRO_TICKERS", ""))
    parser.add_argument("--demo", action="store_true", help="Use Kalshi demo endpoints (mock funds only)")
    parser.add_argument("--ws-url", default=os.getenv("KALSHI_WS_URL", ""))
    parser.add_argument("--rest-base", default=os.getenv("KALSHI_REST_BASE", ""))
    parser.add_argument("--api-key-id", default=os.getenv("KALSHI_API_KEY_ID", ""))
    parser.add_argument("--private-key-path", default=os.getenv("KALSHI_PRIVATE_KEY_PATH", ""))
    parser.add_argument("--ingest-url", default=os.getenv("FLATLINE_INGEST_URL", DEFAULT_INGEST_URL))
    parser.add_argument("--channels", default="ticker,trade")
    parser.add_argument("--poll-interval", type=float, default=10.0)
    parser.add_argument("--book-depth", type=int, default=10)
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--flush-interval", type=float, default=1.0)
    args = parser.parse_args()
    tickers = [t for t in args.tickers.split(",") if t.strip()]
    channels = [c.strip() for c in args.channels.split(",") if c.strip()]
    ws_url = args.ws_url or (DEMO_WS_URL if args.demo else DEFAULT_WS_URL)
    rest_base = args.rest_base or (DEMO_REST_BASE if args.demo else DEFAULT_REST_BASE)
    if args.mode == "rest":
        asyncio.run(
            run_rest_poll(
                tickers=tickers,
                rest_base=rest_base,
                ingest_url=args.ingest_url,
                poll_interval=args.poll_interval,
                book_depth=args.book_depth,
            )
        )
    else:
        asyncio.run(
            run_relay(
                tickers=tickers,
                ws_url=ws_url,
                ingest_url=args.ingest_url,
                channels=channels,
                batch_size=args.batch_size,
                flush_interval=args.flush_interval,
                api_key_id=args.api_key_id or None,
                private_key_path=args.private_key_path or None,
            )
        )


if __name__ == "__main__":
    main()
