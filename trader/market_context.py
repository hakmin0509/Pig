"""Market context for Pig: investor flow (수급) + base rate (금리).

Optional helpers. They never place orders. If keys are missing or a
request fails, they return None so the bot keeps its old behavior.

Keys (put in trader/.env, never commit):
  ECOS_API_KEY  - Bank of Korea ECOS key (free: ecos.bok.or.kr/api)
  KRX_ID/KRX_PW - KRX data account for pykrx investor flow (optional)

Install for flow: pip install pykrx
"""
from __future__ import annotations

import os
from datetime import date, timedelta
from typing import Dict, Optional

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore[assignment]


def base_rate_pct(api_key: Optional[str] = None, days: int = 60) -> Optional[float]:
    """Latest Bank of Korea base rate (%) via ECOS, or None."""
    key = api_key or os.environ.get("ECOS_API_KEY", "")
    if not key or requests is None:
        return None
    end = date.today()
    start = end - timedelta(days=days)
    url = (
        f"https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/100/"
        f"722Y001/D/{start:%Y%m%d}/{end:%Y%m%d}/0101000"
    )
    try:
        data = requests.get(url, timeout=10).json()
        rows = data.get("StatisticSearch", {}).get("row", [])
        if not rows:
            return None
        return float(rows[-1]["DATA_VALUE"])
    except Exception:
        return None


def investor_flow_krw(market: str = "KOSPI") -> Optional[Dict[str, int]]:
    """Latest foreign/institution/individual net buying (KRW) via pykrx.

    Needs KRX_ID/KRX_PW in the environment. Returns None if unavailable.
    """
    if not (os.environ.get("KRX_ID") and os.environ.get("KRX_PW")):
        return None
    try:
        from pykrx import stock
    except ImportError:
        return None
    for back in range(0, 10):
        day = (date.today() - timedelta(days=back)).strftime("%Y%m%d")
        try:
            frame = stock.get_market_trading_value_by_investor(day, day, market)
        except Exception:
            continue
        if frame is None or frame.empty:
            continue
        out: Dict[str, int] = {}
        for name in ("외국인", "기관합계", "개인"):
            if name in frame.index:
                out[name] = int(frame.loc[name, "순매수"])
        if out:
            out["date"] = int(day)  # type: ignore[assignment]
            return out
    return None


def market_score_adjustment(flow: Optional[Dict[str, int]],
                            rate_pct: Optional[float]) -> float:
    """Small score adjustment (-10..+10) from flow and rate level.

    Foreign+institution net buying adds points; a high base rate
    subtracts a few. Missing data adds nothing.
    """
    adj = 0.0
    if flow:
        smart = flow.get("외국인", 0) + flow.get("기관합계", 0)
        if smart > 0:
            adj += 5.0
        elif smart < 0:
            adj -= 5.0
    if rate_pct is not None:
        if rate_pct >= 3.5:
            adj -= 3.0
        elif rate_pct <= 2.0:
            adj += 3.0
    return max(-10.0, min(10.0, adj))
