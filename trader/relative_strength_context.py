"""Relative-strength context for Pig: symbol vs KOSPI.

Optional helper. Never places orders. Without KRX keys or pykrx,
returns 0 so the bot keeps its old behavior.

Idea: keep strong symbols, drop weak ones. If the symbol rose more
than KOSPI over 20 trading days, add points. If it rose less or fell
more, subtract points.
"""
from __future__ import annotations

import os
from datetime import date, timedelta
from typing import Optional, Sequence


def _return_pct(closes: Sequence[float], days: int = 20) -> Optional[float]:
    clean = [float(c) for c in closes if c and float(c) > 0]
    if len(clean) < 2:
        return None
    base = clean[-min(days, len(clean) - 1) - 1] if len(clean) > days else clean[0]
    if base <= 0:
        return None
    return (clean[-1] / base - 1.0) * 100.0


def kospi_closes(days: int = 20) -> Optional[list[float]]:
    """Recent KOSPI closes via pykrx, or None if unavailable."""
    if not (os.environ.get("KRX_ID") and os.environ.get("KRX_PW")):
        return None
    try:
        from pykrx import stock
    except ImportError:
        return None
    end = date.today()
    start = end - timedelta(days=days + 15)
    try:
        frame = stock.get_index_ohlcv_by_date(
            start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), "1001")
    except Exception:
        return None
    if frame is None or frame.empty or "종가" not in frame.columns:
        return None
    closes = [float(c) for c in frame["종가"] if c and float(c) > 0]
    return closes or None


def relative_strength_pct(symbol_closes: Sequence[float],
                          index_closes: Optional[Sequence[float]] = None,
                          days: int = 20) -> Optional[float]:
    """Symbol return minus KOSPI return, in percentage points."""
    symbol_ret = _return_pct(symbol_closes, days)
    if symbol_ret is None:
        return None
    idx = index_closes if index_closes is not None else kospi_closes(days)
    if not idx:
        return None
    index_ret = _return_pct(idx, days)
    if index_ret is None:
        return None
    return round(symbol_ret - index_ret, 2)


def relative_strength_adjustment(symbol_closes: Sequence[float]) -> float:
    """-5..+5 points from relative strength. Missing data adds 0."""
    rs = relative_strength_pct(symbol_closes)
    if rs is None:
        return 0.0
    if rs >= 5:
        return 5.0
    if rs >= 2:
        return 3.0
    if rs <= -5:
        return -5.0
    if rs <= -2:
        return -3.0
    return 0.0
