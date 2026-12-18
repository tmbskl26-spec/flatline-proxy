import os, time
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
import httpx

app = FastAPI(title="FlatLine Proxy")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "OPTIONS"], allow_headers=["*"])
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
    k = f"{url}?{sorted((params or {}).items())}"
    if k in _cache and time.monotonic() < _cache[k][0]:
        return _cache[k][1]
    async with httpx.AsyncClient(timeout=15.0) as c:
        r = await c.get(url, params=params, headers={"Accept": "application/json"})
        r.raise_for_status()
        d = r.json()
    _cache[k] = (time.monotonic() + 15, d)
    return d

@app.get("/health")
async def health():
    return {"status": "ok", "execution_mode": os.getenv("EXECUTION_MODE", "paper"), "kalshi_use_demo": os.getenv("KALSHI_USE_DEMO", "true"), "timestamp": datetime.now(timezone.utc).isoformat()}

@app.get("/kalshi/markets")
async def kalshi(req: Request):
    return await _get("https://api.elections.kalshi.com/trade-api/v2/markets", dict(req.query_params))

@app.get("/polymarket/markets")
async def poly(req: Request):
    return await _get("https://gateway.polymarket.us/v1/markets", dict(req.query_params))

@app.get("/espn/{sport}")
async def espn(sport: str, req: Request):
    u = ESPN.get(sport.lower())
    if not u: raise HTTPException(400, f"Unsupported sport: {sport}")
    return await _get(u, dict(req.query_params))

@app.get("/crypto/spot")
async def crypto():
    try:
        d = await _get("https://api.coingecko.com/api/v3/simple/price", {"ids": "bitcoin,ethereum,solana", "vs_currencies": "usd"})
        p = {"BTC": d["bitcoin"]["usd"], "ETH": d["ethereum"]["usd"], "SOL": d["solana"]["usd"]}
        return {"source": "coingecko", "prices_usd": p, "timestamp": datetime.now(timezone.utc).isoformat()}
    except Exception:
        p = {}
        async with httpx.AsyncClient(timeout=10.0) as c:
            for s in ("BTC", "ETH", "SOL"):
                r = await c.get(f"https://api.coinbase.com/v2/prices/{s}-USD/spot")
                p[s] = float(r.json()["data"]["amount"])
        return {"source": "coinbase", "prices_usd": p, "timestamp": datetime.now(timezone.utc).isoformat()}

@app.get("/polymarket/bbo/{slug}")
async def poly_bbo(slug: str):
    return await _get(f"https://gateway.polymarket.us/v1/markets/{slug}/bbo")
