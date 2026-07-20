"""Performance metrics over equity curves and trade lists. Pure functions."""

from __future__ import annotations

import statistics
from datetime import date


def daily_returns(curve: list[tuple[date, float]]) -> list[float]:
    return [curve[i][1] / curve[i - 1][1] - 1 for i in range(1, len(curve)) if curve[i - 1][1] > 0]


def cagr(curve: list[tuple[date, float]]) -> float | None:
    if len(curve) < 2 or curve[0][1] <= 0:
        return None
    days = (curve[-1][0] - curve[0][0]).days
    if days <= 0:
        return None
    return (curve[-1][1] / curve[0][1]) ** (365.25 / days) - 1


def sharpe(curve: list[tuple[date, float]], rf_annual: float) -> float | None:
    rets = daily_returns(curve)
    if len(rets) < 2:
        return None
    rf_daily = rf_annual / 252
    excess = [r - rf_daily for r in rets]
    std = statistics.stdev(excess)
    if std == 0:
        return None
    return statistics.mean(excess) / std * (252**0.5)


def max_drawdown(curve: list[tuple[date, float]]) -> float:
    peak = float("-inf")
    worst = 0.0
    for _, equity in curve:
        peak = max(peak, equity)
        if peak > 0:
            worst = min(worst, equity / peak - 1)
    return worst


def total_return(curve: list[tuple[date, float]]) -> float | None:
    if len(curve) < 2 or curve[0][1] <= 0:
        return None
    return curve[-1][1] / curve[0][1] - 1


def hit_rate(trade_returns: list[float]) -> float | None:
    if not trade_returns:
        return None
    return sum(1 for r in trade_returns if r > 0) / len(trade_returns)


def avg_win_loss(trade_returns: list[float]) -> tuple[float | None, float | None]:
    wins = [r for r in trade_returns if r > 0]
    losses = [r for r in trade_returns if r <= 0]
    return (
        statistics.mean(wins) if wins else None,
        statistics.mean(losses) if losses else None,
    )


def drift_decay(trade_close_paths: list[list[float]], max_days: int = 60) -> list[float]:
    """Average cumulative return by holding day across trades.

    Each path is [entry_fill, close_d1, close_d2, ...]; trades shorter than a
    given day simply drop out of that day's average (standard event-study
    handling)."""
    out: list[float] = []
    for day in range(1, max_days + 1):
        rets = [path[day] / path[0] - 1 for path in trade_close_paths if len(path) > day]
        if not rets:
            break
        out.append(statistics.mean(rets))
    return out


def cap_bucket(market_cap: float | None) -> str:
    if market_cap is None:
        return "unknown"
    if market_cap < 1e9:
        return "300M-1B"
    if market_cap < 3e9:
        return "1B-3B"
    if market_cap <= 10e9:
        return "3B-10B"
    return ">10B"
