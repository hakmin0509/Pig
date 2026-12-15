"""Sector context for Pig: is the symbol's sector rising?

Optional helper. Never places orders. Without KRX keys or pykrx,
returns None so the bot keeps its old behavior.

Sector index codes (KRX): use pykrx index OHLCV when available.
"""
from __future__ import annotations

import os
from datetime import date, timedelta
from typing import Optional

# symbol prefix -> sector name (small starter map, extend as needed)
SECTOR_BY_SYMBOL = {
    "005930": "반도체",  # 삼성전자
    "000660": "반도체",  # SK하이닉스
    "035420": "인터넷",  # NAVER
    "035720": "인터넷",  # 카카오
    "005380": "자동차",  # 현대차
    "000270": "자동차",  # 기아
    "051910": "화학",    # LG화학
    "006400": "2차전지", # 삼성SDI
    "373220": "2차전지", # LG에너지솔루션
    "207940": "바이오",  # 삼성바이오로직스
}

# KRX sector index tickers
SECTOR_INDEX = {
    "반도체": "1028",   # KRX 반도체
    "인터넷": "1029",
    "자동차": "1030",
    "화학": "1026",
    "2차전지": "1031",
    "바이오": "1032",
}


def sector_of(symbol: str) -> Optional[str]:
    return SECTOR_BY_SYMBOL.get(str(symbol).strip())


def sector_momentum_pct(symbol: str, days: int = 20) -> Optional[float]:
    """Sector index change (%) over `days`, or None if unavailable."""
    sector = sector_of(symbol)
    if not sector:
        return None
    if not (os.environ.get("KRX_ID") and os.environ.get("KRX_PW")):
        return None
    try:
        from pykrx import stock
    except ImportError:
        return None
    ticker = SECTOR_INDEX.get(sector)
    if not ticker:
        return None
    end = date.today()
    start = end - timedelta(days=days + 10)
    try:
        frame = stock.get_index_ohlcv_by_date(
            start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), ticker)
    except Exception:
        return None
    if frame is None or frame.empty or "종가" not in frame.columns:
        return None
    closes = [float(c) for c in frame["종가"] if c and float(c) > 0]
    if len(closes) < 2:
        return None
    base = closes[-min(days, len(closes) - 1) - 1] if len(closes) > days else closes[0]
    if base <= 0:
        return None
    return round((closes[-1] / base - 1.0) * 100.0, 2)


def sector_score_adjustment(symbol: str) -> float:
    """-5..+5 points from sector momentum. Missing data adds 0."""
    mom = sector_momentum_pct(symbol)
    if mom is None:
        return 0.0
    if mom >= 5:
        return 5.0
    if mom >= 2:
        return 3.0
    if mom <= -5:
        return -5.0
    if mom <= -2:
        return -3.0
    return 0.0
