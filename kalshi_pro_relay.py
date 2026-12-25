from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from typing import Any

import httpx
import websockets

DEFAULT_WS_URL = "wss://api.elections.kalshi.com/trade-api/ws/v2"
DEFAULT_INGEST_URL = (
    "https://flatline-proxy.calmstone-6d76d6b8.westus2.azurecontainerapps.io/mm/pro/ingest"
)


def build_subscribe_payload(
    tickers: list[str],
    channels: list[str] | None = None,
    cmd_id: int = 1,
) -> dict[str, Any]:
    return {
        "id": cmd_id,
        "cmd": "subscribe",
        "params": {
            "channels": channels or ["ticker", "trade"],
            "market_tickers": [t.strip().upper() for t in tickers if t.strip()],
        },
    }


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


async def run_relay(
    tickers: list[str],
    ws_url: str = DEFAULT_WS_URL,
    ingest_url: str = DEFAULT_INGEST_URL,
    channels: list[str] | None = None,
    batch_size: int = 25,
    flush_interval: float = 1.0,
    max_messages: int | None = None,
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
                async with websockets.connect(ws_url, ping_interval=20, ping_timeout=20) as ws:
                    await ws.send(json.dumps(sub))
                    print(f"[relay] subscribed {len(clean_tickers)} tickers -> {ingest_url}", flush=True)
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
                                    f"[relay] flushed ingested={res.get('ingested')} total={res.get('messages_total')}",
                                    flush=True,
                                )
                        if max_messages is not None and seen >= max_messages:
                            await flush_batch(client, ingest_url, batch)
                            return
            except (OSError, websockets.WebSocketException, httpx.HTTPError) as exc:
                print(f"[relay] reconnect after error: {exc}", flush=True)
                await asyncio.sleep(3.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Kalshi v2 WS -> FlatLine /mm/pro/ingest relay")
    parser.add_argument(
        "--tickers",
        default=os.getenv("KALSHI_PRO_TICKERS", ""),
        help="Comma-separated Kalshi market tickers",
    )
    parser.add_argument("--ws-url", default=os.getenv("KALSHI_WS_URL", DEFAULT_WS_URL))
    parser.add_argument("--ingest-url", default=os.getenv("FLATLINE_INGEST_URL", DEFAULT_INGEST_URL))
    parser.add_argument("--channels", default="ticker,trade")
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--flush-interval", type=float, default=1.0)
    args = parser.parse_args()
    tickers = [t for t in args.tickers.split(",") if t.strip()]
    channels = [c.strip() for c in args.channels.split(",") if c.strip()]
    asyncio.run(
        run_relay(
            tickers=tickers,
            ws_url=args.ws_url,
            ingest_url=args.ingest_url,
            channels=channels,
            batch_size=args.batch_size,
            flush_interval=args.flush_interval,
        )
    )


if __name__ == "__main__":
    main()
