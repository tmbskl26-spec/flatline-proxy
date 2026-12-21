"""
FlatLine Pro v8.10 — Automated Settlement-Rule Diff Check
Compares live Kalshi v2 and Polymarket US contract wording to flag
overtime/regulation, postponement/void, tie/push, reference-source,
and expiry-window mismatches before treating a pair as an arb.
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query

router = APIRouter(tags=["flatline-v8-10-rules-diff"])

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
POLY_US_BASE = "https://gateway.polymarket.us/v1"
HTTP_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
HEADERS = {"Accept": "application/json", "User-Agent": "FlatLinePro-Proxy/2.10"}


def _parse_iso(val: Any) -> datetime | None:
    if not val or not isinstance(val, str):
        return None
    s = val.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _norm_text(*parts: Any) -> str:
    return " ".join(str(p).strip() for p in parts if p).strip()


def _detect_ot(text: str) -> str:
    t = text.lower()
    if re.search(r"\b(regulation only|excluding overtime|excludes overtime|90\s*min(?:ute)?s?\s*only)\b", t):
        return "REGULATION_ONLY"
    if re.search(r"\b(including overtime|includes overtime|overtime and shootout|extra time|including ot|\bot\b|shootout)\b", t):
        return "INCLUDES_OT"
    if re.search(r"\bovertime\b", t):
        return "MENTIONS_OT"
    return "UNSPECIFIED"


def _detect_postpone(text: str) -> str:
    t = text.lower()
    if re.search(r"\b(void|refund|return(?:ed)?|cancel(?:l?ed)?.*no\s*action|resolve.*50)\b", t):
        return "VOID_OR_REFUND"
    if re.search(r"\b(postpon|reschedul|abandon|suspend|forfeit)\b", t):
        return "HAS_POSTPONE_RULE"
    return "UNSPECIFIED"


def _detect_tie(text: str) -> str:
    t = text.lower()
    if re.search(r"\b(50-50|50/50|fifty-fifty|split evenly|dead heat)\b", t):
        return "SPLIT_50_50"
    if re.search(r"\b(push|tie.*void|draw.*void|resolve.*no\b)\b", t):
        return "PUSH_OR_NO"
    if re.search(r"\b(tie|draw)\b", t):
        return "MENTIONS_TIE"
    return "UNSPECIFIED"


def _detect_sources(text: str) -> list[str]:
    t = text.lower()
    known = [
        ("CF Benchmarks / BRTI", r"\b(cf benchmarks|brti|rti)\b"),
        ("Coinbase", r"\bcoinbase\b"),
        ("Binance", r"\bbinance\b"),
        ("Kraken", r"\bkraken\b"),
        ("ESPN", r"\bespn\b"),
        ("NBA Official", r"\bnba\.com\b|\bofficial nba\b"),
        ("NHL Official", r"\bnhl\.com\b|\bofficial nhl\b"),
        ("NFL Official", r"\bnfl\.com\b|\bofficial nfl\b"),
        ("Associated Press", r"\bassociated press\b|\bap\b"),
        ("Reuters", r"\breuters\b"),
        ("Bloomberg", r"\bbloomberg\b"),
    ]
    return [label for label, pat in known if re.search(pat, t)]


def _analyze_diff(
    k_text: str,
    p_text: str,
    k_exp: str | None,
    p_exp: str | None,
) -> tuple[str, list[dict[str, Any]]]:
    flags: list[dict[str, Any]] = []

    k_ot, p_ot = _detect_ot(k_text), _detect_ot(p_text)
    if k_ot != p_ot and {k_ot, p_ot} == {"REGULATION_ONLY", "INCLUDES_OT"}:
        flags.append({
            "dimension": "overtime",
            "severity": "HIGH",
            "kalshi_signal": k_ot,
            "poly_signal": p_ot,
            "note": "One leg is regulation-only while the other includes overtime/shootout — NOT a true arb.",
        })
    elif k_ot != p_ot and "UNSPECIFIED" not in (k_ot, p_ot):
        flags.append({
            "dimension": "overtime",
            "severity": "WARN",
            "kalshi_signal": k_ot,
            "poly_signal": p_ot,
            "note": "Overtime wording differs; confirm both settle identically if the game goes to OT.",
        })

    k_pp, p_pp = _detect_postpone(k_text), _detect_postpone(p_text)
    if k_pp != p_pp and "UNSPECIFIED" not in (k_pp, p_pp):
        flags.append({
            "dimension": "postponement_void",
            "severity": "WARN",
            "kalshi_signal": k_pp,
            "poly_signal": p_pp,
            "note": "Postponement/cancellation wording differs; check how delayed/voided events settle.",
        })

    k_tie, p_tie = _detect_tie(k_text), _detect_tie(p_text)
    if k_tie != p_tie and {k_tie, p_tie} == {"SPLIT_50_50", "PUSH_OR_NO"}:
        flags.append({
            "dimension": "tie_push",
            "severity": "HIGH",
            "kalshi_signal": k_tie,
            "poly_signal": p_tie,
            "note": "Tie/push handling conflicts (50-50 split vs. void/NO resolution).",
        })
    elif k_tie != p_tie and "UNSPECIFIED" not in (k_tie, p_tie):
        flags.append({
            "dimension": "tie_push",
            "severity": "WARN",
            "kalshi_signal": k_tie,
            "poly_signal": p_tie,
            "note": "Tie/draw language differs; verify exact resolution before sizing.",
        })

    k_src, p_src = _detect_sources(k_text), _detect_sources(p_text)
    if k_src and p_src and not set(k_src).intersection(p_src):
        flags.append({
            "dimension": "reference_source",
            "severity": "HIGH",
            "kalshi_signal": ", ".join(k_src),
            "poly_signal": ", ".join(p_src),
            "note": "Different official reference sources/indexes — prices can diverge at settlement.",
        })

    dt_k, dt_p = _parse_iso(k_exp), _parse_iso(p_exp)
    if dt_k and dt_p:
        diff_hrs = abs((dt_k - dt_p).total_seconds()) / 3600.0
        if diff_hrs >= 6.0:
            flags.append({
                "dimension": "expiry_window",
                "severity": "HIGH",
                "kalshi_signal": k_exp,
                "poly_signal": p_exp,
                "note": f"Expiry timestamps differ by {diff_hrs:.1f}h — verify same event window.",
            })
        elif diff_hrs >= 1.0:
            flags.append({
                "dimension": "expiry_window",
                "severity": "WARN",
                "kalshi_signal": k_exp,
                "poly_signal": p_exp,
                "note": f"Expiry timestamps differ by {diff_hrs:.1f}h — likely settlement timer or cutoff offset.",
            })

    high_n = sum(1 for f in flags if f["severity"] == "HIGH")
    warn_n = sum(1 for f in flags if f["severity"] == "WARN")
    verdict = "MISMATCH_RISK" if high_n > 0 else ("REVIEW" if warn_n > 0 else "COMPATIBLE")
    return verdict, flags


async def _fetch_kalshi(client: httpx.AsyncClient, ticker: str) -> dict[str, Any]:
    tk = ticker.strip().upper()
    resp = await client.get(f"{KALSHI_BASE}/markets/{tk}")
    if resp.status_code != 200:
        return {"ok": False, "ticker": tk, "error": f"Kalshi HTTP {resp.status_code}"}
    m = (resp.json() or {}).get("market") or {}
    rules = _norm_text(m.get("rules_primary"), m.get("rules_secondary"))
    return {
        "ok": True,
        "ticker": tk,
        "title": m.get("title") or tk,
        "subtitle": m.get("subtitle") or m.get("yes_sub_title") or "",
        "status": m.get("status"),
        "expiration_time": m.get("expiration_time") or m.get("close_time"),
        "rules_excerpt": rules[:450],
        "full_text": _norm_text(m.get("title"), m.get("subtitle"), rules),
    }


async def _fetch_poly(client: httpx.AsyncClient, slug: str) -> dict[str, Any]:
    sl = slug.strip()
    resp = await client.get(f"{POLY_US_BASE}/markets/{sl}")
    if resp.status_code != 200:
        return {"ok": False, "slug": sl, "error": f"Poly US HTTP {resp.status_code}"}
    raw = resp.json() or {}
    m = raw.get("market") if isinstance(raw.get("market"), dict) else raw
    rules = _norm_text(m.get("description"), m.get("rules"), m.get("resolutionSource"))
    return {
        "ok": True,
        "slug": sl,
        "title": m.get("question") or m.get("title") or sl,
        "status": m.get("status") or ("open" if m.get("active") else None),
        "expiration_time": m.get("endDate") or m.get("expirationDate") or m.get("closeDate"),
        "rules_excerpt": rules[:450],
        "full_text": _norm_text(m.get("question"), m.get("title"), rules),
    }


@router.get("/rules/diff")
async def rules_diff(
    kalshi_ticker: str = Query(..., min_length=2),
    polymarket_slug: str = Query(..., min_length=2),
) -> dict[str, Any]:
    """Compare settlement wording between a Kalshi v2 ticker and Polymarket US slug."""
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=HEADERS) as client:
        k_data, p_data = await asyncio.gather(
            _fetch_kalshi(client, kalshi_ticker),
            _fetch_poly(client, polymarket_slug),
        )

    if not k_data.get("ok") and not p_data.get("ok"):
        raise HTTPException(
            status_code=502,
            detail=f"Both venues failed ({k_data.get('error')}; {p_data.get('error')})",
        )

    if k_data.get("ok") and p_data.get("ok"):
        verdict, flags = _analyze_diff(
            k_data["full_text"],
            p_data["full_text"],
            k_data.get("expiration_time"),
            p_data.get("expiration_time"),
        )
    else:
        verdict = "INCOMPLETE"
        flags = [{
            "dimension": "fetch",
            "severity": "WARN",
            "kalshi_signal": "OK" if k_data.get("ok") else k_data.get("error"),
            "poly_signal": "OK" if p_data.get("ok") else p_data.get("error"),
            "note": "Could not load both contract rulebooks — verify missing leg manually.",
        }]

    return {
        "verdict": verdict,
        "flag_count": len(flags),
        "flags": flags,
        "kalshi": {k: v for k, v in k_data.items() if k != "full_text"},
        "polymarket_us": {k: v for k, v in p_data.items() if k != "full_text"},
        "timestamp": int(time.time()),
    }
