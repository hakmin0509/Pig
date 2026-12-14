"""qlib-style helpers for Pig.

Inspired by Microsoft qlib's workflow (score -> rank -> backtest with
costs -> position limits), simplified for Pig's single-symbol bot.
No qlib code is copied; this is a small original implementation.

Safety: these helpers never place orders. They only score, estimate
costs, and cap position size.
"""
from __future__ import annotations

import math
import statistics
from typing import Dict, Iterable, List, Sequence


def _pct_change(values: Sequence[float], periods: int) -> float:
    if len(values) <= periods or values[-periods - 1] == 0:
        return 0.0
    return (values[-1] / values[-periods - 1] - 1.0) * 100.0


def score_symbol(closes: Sequence[float], volumes: Sequence[float] | None = None) -> float:
    """Score one symbol 0-100 from daily closes (oldest first).

    Momentum (5d/20d) raises the score, high volatility lowers it,
    and rising volume adds a small bonus. Needs at least 21 closes
    for a full score; shorter history returns a neutral 50.
    """
    closes = [float(c) for c in closes if c and float(c) > 0]
    if len(closes) < 21:
        return 50.0
    mom5 = _pct_change(closes, 5)
    mom20 = _pct_change(closes, 20)
    returns = [
        (closes[i] / closes[i - 1] - 1.0) * 100.0
        for i in range(max(1, len(closes) - 20), len(closes))
    ]
    vol = statistics.pstdev(returns) if len(returns) > 1 else 0.0

    score = 50.0
    score += max(-15.0, min(15.0, mom5 * 1.5))
    score += max(-15.0, min(15.0, mom20 * 0.75))
    score -= max(0.0, min(15.0, (vol - 1.5) * 3.0))

    if volumes:
        vols = [float(v) for v in volumes if v and float(v) > 0]
        if len(vols) >= 10:
            recent = statistics.mean(vols[-5:])
            prior = statistics.mean(vols[-10:-5])
            if prior > 0:
                ratio = recent / prior
                score += max(-5.0, min(5.0, (ratio - 1.0) * 5.0))
    return round(max(0.0, min(100.0, score)), 2)


def rank_symbols(history: Dict[str, Sequence[float]]) -> List[Dict[str, object]]:
    """Rank symbols by score, highest first. history: symbol -> closes."""
    rows = [{"symbol": s, "score": score_symbol(c)} for s, c in history.items()]
    return sorted(rows, key=lambda r: float(r["score"]), reverse=True)


def trade_cost_krw(amount_krw: float, fee_bps: float = 1.5,
                   slippage_bps: float = 5.0, sell_tax_bps: float = 0.0) -> float:
    """Estimated one-way cost in KRW. 1 bp = 0.01%."""
    total_bps = max(0.0, fee_bps) + max(0.0, slippage_bps) + max(0.0, sell_tax_bps)
    return abs(float(amount_krw)) * total_bps / 10_000.0


def net_return_pct(gross_return_pct: float, fee_bps: float = 1.5,
                   slippage_bps: float = 5.0, sell_tax_bps: float = 15.0) -> float:
    """Round-trip return after buy+sell costs, in percent."""
    buy_cost_pct = (max(0.0, fee_bps) + max(0.0, slippage_bps)) / 100.0
    sell_cost_pct = (max(0.0, fee_bps) + max(0.0, slippage_bps)
                     + max(0.0, sell_tax_bps)) / 100.0
    gross_factor = 1.0 + float(gross_return_pct) / 100.0
    net_factor = gross_factor * (1.0 - sell_cost_pct / 100.0) / (1.0 + buy_cost_pct / 100.0)
    return round((net_factor - 1.0) * 100.0, 4)


def position_cap_krw(budget_krw: float, max_position_pct: float = 60.0) -> int:
    """Max KRW for one symbol, as a percent of the budget."""
    pct = max(1.0, min(100.0, float(max_position_pct or 60.0)))
    return int(max(0.0, float(budget_krw)) * pct / 100.0)


def capped_per_buy_krw(per_buy_krw: float, budget_krw: float,
                       max_position_pct: float = 60.0) -> int:
    """Per-buy amount, never above the single-symbol cap."""
    return int(min(max(0.0, float(per_buy_krw)),
                   position_cap_krw(budget_krw, max_position_pct)))


def backtest_summary(gross_returns_pct: Iterable[float], fee_bps: float = 1.5,
                     slippage_bps: float = 5.0, sell_tax_bps: float = 15.0) -> Dict[str, object]:
    """Summarize trades after costs: count, win rate, avg net, worst net."""
    nets = [net_return_pct(r, fee_bps, slippage_bps, sell_tax_bps)
            for r in gross_returns_pct]
    if not nets:
        return {"trades": 0, "win_rate_pct": 0.0, "avg_net_pct": 0.0, "worst_net_pct": 0.0}
    wins = sum(1 for n in nets if n > 0)
    return {
        "trades": len(nets),
        "win_rate_pct": round(wins / len(nets) * 100.0, 2),
        "avg_net_pct": round(statistics.mean(nets), 4),
        "worst_net_pct": round(min(nets), 4),
        "total_net_pct": round((math.prod(1.0 + n / 100.0 for n in nets) - 1.0) * 100.0, 4),
    }
