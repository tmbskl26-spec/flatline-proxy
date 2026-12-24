from contextlib import asynccontextmanager
import asyncio
import os, time
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
import httpx

_shared_client: httpx.AsyncClient | None = None
_HTTP_LIMITS = httpx.Limits(max_keepalive_connections=40, max_connections=100, keepalive_expiry=30.0)


def _get_client() -> httpx.AsyncClient:
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(timeout=15.0, limits=_HTTP_LIMITS)
    return _shared_client


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _get_client()
    try:
        from v9_16_mm_desk import load_mm_state_from_blob
        await load_mm_state_from_blob()
    except Exception:
        pass
    try:
        yield
    finally:
        try:
            from v9_16_mm_desk import flush_mm_state_to_blob
            await flush_mm_state_to_blob()
        except Exception:
            pass
        clients = [_shared_client]
        for mod_name, attr in (
            ("proxy_upgrades", "_UPGRADES_CLIENT"),
            ("ops_v9_0", "_OPS_CLIENT"),
            ("v9_16_mm_desk", "_MM_CLIENT"),
            ("v9_9_edges", "_EDGES_CLIENT"),
            ("edgeforce_ports", "_PORTS_CLIENT"),
            ("analytics_v9_1", "_ANALYTICS_CLIENT"),
        ):
            try:
                mod = __import__(mod_name)
                clients.append(getattr(mod, attr, None))
            except Exception:
                pass
        for c in clients:
            if c is not None and not c.is_closed:
                await c.aclose()


app = FastAPI(title="FlatLine Proxy", lifespan=_lifespan)
_env_origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(CORSMiddleware, allow_origins=_env_origins or ["*"], allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["*"])
from kalshi_pro_router import router as kalshi_pro_router
app.include_router(kalshi_pro_router)
_cache = {}
ESPN = {
    "nba": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
    "nfl": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
    "cbb": "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard",
    "cfb": "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard",
    "nhl": "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard",
    "soccer": "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard",
}

async def _get(url, params=None):
    now = time.monotonic()
    if len(_cache) > 200:
        for ek in [ek for ek, (exp, _) in _cache.items() if now >= exp]:
            _cache.pop(ek, None)
    k = f"{url}?{sorted((params or {}).items())}"
    if k in _cache and now < _cache[k][0]:
        return _cache[k][1]
    r = await _get_client().get(url, params=params, headers={"Accept": "application/json"})
    r.raise_for_status()
    d = r.json()
    _cache[k] = (time.monotonic() + 15, d)
    return d

@app.get("/health")
async def health():
    from ops_v9_0 import FLATLINE_VERSION
    return {"status": "ok", "version": FLATLINE_VERSION, "execution_mode": os.getenv("EXECUTION_MODE", "paper"), "kalshi_use_demo": os.getenv("KALSHI_USE_DEMO", "true"), "timestamp": datetime.now(timezone.utc).isoformat()}

@app.get("/kalshi/markets")
async def kalshi_markets(req: Request):
    return await _get("https://api.elections.kalshi.com/trade-api/v2/markets", dict(req.query_params))

@app.get("/kalshi/events")
async def kalshi_events(req: Request):
    return await _get("https://api.elections.kalshi.com/trade-api/v2/events", dict(req.query_params))

@app.get("/polymarket/markets")
async def poly_markets(req: Request):
    return await _get("https://gateway.polymarket.us/v1/markets", dict(req.query_params))

@app.get("/polymarket/events")
async def poly_events(req: Request):
    return await _get("https://gateway.polymarket.us/v1/events", dict(req.query_params))

@app.get("/polymarket/bbo/{slug}")
async def poly_bbo(slug: str):
    return await _get(f"https://gateway.polymarket.us/v1/markets/{slug}/bbo")

@app.get("/polymarket/book/{slug}")
async def poly_book(slug: str):
    return await _get(f"https://gateway.polymarket.us/v1/markets/{slug}/book")

@app.get("/espn/{sport}")
async def espn(sport: str, req: Request):
    u = ESPN.get(sport.lower())
    if not u: raise HTTPException(400, f"Unsupported sport: {sport}")
    return await _get(u, dict(req.query_params))

_CRYPTO_CG_IDS = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "XRP": "ripple",
    "DOGE": "dogecoin",
    "SUI": "sui",
    "AVAX": "avalanche-2",
    "LINK": "chainlink",
    "ADA": "cardano",
}

@app.get("/crypto/spot")
async def crypto():
    try:
        d = await _get(
            "https://api.coingecko.com/api/v3/simple/price",
            {"ids": ",".join(_CRYPTO_CG_IDS.values()), "vs_currencies": "usd", "include_24hr_change": "true"},
        )
        p = {}
        chg = {}
        for sym, cg_id in _CRYPTO_CG_IDS.items():
            row = d.get(cg_id) or {}
            if row.get("usd") is not None:
                p[sym] = row["usd"]
            if row.get("usd_24h_change") is not None:
                chg[sym] = round(float(row["usd_24h_change"]), 2)
        return {
            "source": "coingecko",
            "prices_usd": p,
            "change_24h_pct": chg,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except Exception:
        p = {}
        client = _get_client()

        async def _cb_spot(sym: str) -> tuple[str, float | None]:
            try:
                r = await client.get(f"https://api.coinbase.com/v2/prices/{sym}-USD/spot", timeout=6.0)
                if r.status_code == 200:
                    amt = (r.json().get("data") or {}).get("amount")
                    if amt is not None:
                        return sym, float(amt)
            except Exception:
                pass
            return sym, None

        for sym, val in await asyncio.gather(*(_cb_spot(s) for s in _CRYPTO_CG_IDS)):
            if val is not None:
                p[sym] = val
        return {"source": "coinbase", "prices_usd": p, "change_24h_pct": {}, "timestamp": datetime.now(timezone.utc).isoformat()}


@app.get("/")
async def home():
    return FileResponse("index.html")


from proxy_upgrades import router as upgrades_router
from edge_scanners_v8_5 import router as v8_5_router
from hit_rate_gate_v8_6 import router as v8_6_router
from backtester_v8_7 import router as v8_7_router
from orderbook_v8_8 import router as v8_8_router
from rules_diff_v8_10 import router as v8_10_router
from ops_v9_0 import router as v9_0_router
from analytics_v9_1 import router as v9_1_router
from preflight_v9_2 import router as v9_2_router
from game_dip_sim_v9_3 import router as v9_3_router
from hedge_ev_v9_4 import router as v9_4_router
from v9_6_quant import router as v9_6_router
from v9_9_edges import router as v9_9_router
from v9_15_research import router as v9_15_router
from v9_16_mm_desk import router as v9_16_router
from edgeforce_ports import router as edgeforce_ports_router
app.include_router(upgrades_router)
app.include_router(v8_5_router)
app.include_router(v8_6_router)
app.include_router(v8_7_router)
app.include_router(v8_8_router)
app.include_router(v8_10_router)
app.include_router(v9_0_router)
app.include_router(v9_1_router)
app.include_router(v9_2_router)
app.include_router(v9_3_router)
app.include_router(v9_4_router)
app.include_router(v9_6_router)
app.include_router(v9_9_router)
app.include_router(v9_15_router)
app.include_router(v9_16_router)
app.include_router(edgeforce_ports_router)
