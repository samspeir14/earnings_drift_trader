"""Backtest report assembly: metrics, tables, drift decay, benchmark, verdict."""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import date

from drifttrader.adapters.base import DataProvider
from drifttrader.backtest.costs import fill_price
from drifttrader.backtest.engine import BacktestResult
from drifttrader.backtest.metrics import (
    avg_win_loss,
    cagr,
    cap_bucket,
    drift_decay,
    hit_rate,
    max_drawdown,
    sharpe,
    total_return,
)
from drifttrader.settings import Config


def spy_benchmark(
    provider: DataProvider, config: Config, start: date, end: date
) -> list[tuple[date, float]]:
    """SPY buy-and-hold over the window with the same per-side costs.
    On fixtures this is a synthetic price series (no dividends); on real data
    use a total-return series or note the gap."""
    bars = provider.get_daily_bars("SPY", start, end)
    if not bars:
        return []
    capital = config.portfolio.capital_base
    buy = fill_price(
        bars[0].open, "buy", config.backtest.commission_bps, config.backtest.slippage_bps
    )
    qty = capital / buy
    return [(b.bar_date, qty * b.close) for b in bars]


def _fmt(v: float | None, spec: str = ".2%", na: str = "  n/a") -> str:
    return format(v, spec) if v is not None else na


def _metrics_block(result: BacktestResult, rf: float) -> list[str]:
    closed = [t for t in result.trades if t.ret is not None]
    rets = [t.ret for t in closed]
    win, loss = avg_win_loss(rets)
    avg_equity = statistics.mean(e for _, e in result.equity_curve)
    exposure = statistics.mean(result.invested_fraction) if result.invested_fraction else 0.0
    turnover = (result.traded_notional / 2) / avg_equity if avg_equity else 0.0
    window_days = (result.end - result.start).days
    lines = [
        f"  total return      {_fmt(total_return(result.equity_curve))}",
        f"  CAGR              {_fmt(cagr(result.equity_curve))}",
        f"  Sharpe (ann.)     {_fmt(sharpe(result.equity_curve, rf), '.2f')}",
        f"  max drawdown      {_fmt(max_drawdown(result.equity_curve))}",
        f"  hit rate          {_fmt(hit_rate(rets))} ({len(closed)} closed trades)",
        f"  avg win / loss    {_fmt(win)} / {_fmt(loss)}",
        f"  exposure          {exposure:.1%}",
        f"  turnover          {turnover:.2f}x period ({turnover * 365 / max(window_days, 1):.2f}x ann.)",
    ]
    if result.idle_mode == "spy":
        lines.append(f"  SPY-parking realized P&L  {result.parking_pnl:+.2f}")
    return lines


def _trade_table(result: BacktestResult) -> list[str]:
    lines = [
        f"  {'SYMBOL':7s}{'ENTRY':11s}{'EXIT':11s}{'DAYS':>5s}{'ENTRY$':>9s}"
        f"{'EXIT$':>9s}{'RET':>8s}{'REASON':>14s}"
    ]
    for t in sorted(result.trades, key=lambda t: t.entry_date):
        days = (t.exit_date - t.entry_date).days if t.exit_date else None
        exit_str = str(t.exit_date) if t.exit_date else "open"
        lines.append(
            f"  {t.symbol:7s}{t.entry_date!s:11s}{exit_str:11s}"
            f"{days if days is not None else '-':>5}{t.entry_fill:>9.2f}"
            f"{t.exit_fill if t.exit_fill else 0:>9.2f}"
            f"{_fmt(t.ret, '.1%'):>8s}{t.exit_reason or '-':>14s}"
        )
    return lines


def _by_group(result: BacktestResult, keyfn) -> list[str]:
    groups: dict[str, list[float]] = defaultdict(list)
    for t in result.trades:
        if t.ret is not None:
            groups[keyfn(t)].append(t.ret)
    return [
        f"  {name:10s} trades={len(rets):3d}  avg ret={statistics.mean(rets):+.2%}  "
        f"hit={_fmt(hit_rate(rets), '.0%')}"
        for name, rets in sorted(groups.items())
    ]


def _drift_decay_block(result: BacktestResult) -> list[str]:
    curve = drift_decay([t.close_path for t in result.trades])
    if not curve:
        return ["  (no trades)"]
    lines = []
    for i in range(0, len(curve), 5):
        chunk = curve[i : i + 5]
        cells = "  ".join(f"d{i + j + 1:02d} {v:+.2%}" for j, v in enumerate(chunk))
        lines.append(f"  {cells}")
    return lines


def _guidance_coverage(rows: list[dict]) -> list[str]:
    table: dict[tuple[int, str], list[bool]] = defaultdict(list)
    for row in rows:
        table[(row["year"], cap_bucket(row["market_cap"]))].append(row["guidance_covered"])
    lines = [f"  {'YEAR':6s}{'BUCKET':10s}{'EVENTS':>8s}{'COVERED':>9s}{'RATE':>7s}"]
    for (year, bucket), covered in sorted(table.items()):
        lines.append(
            f"  {year:<6d}{bucket:10s}{len(covered):>8d}{sum(covered):>9d}"
            f"{sum(covered) / len(covered):>7.0%}"
        )
    return lines


def _skips_block(result: BacktestResult) -> list[str]:
    counts: dict[str, list[str]] = defaultdict(list)
    for s in result.skipped:
        counts[s.reason].append(f"{s.symbol}@{s.entry_date}")
    if not counts:
        return ["  none"]
    return [
        f"  {reason:18s} {len(v):2d}  ({', '.join(v[:6])})" for reason, v in sorted(counts.items())
    ]


def delist_sensitivity_report(
    provider: DataProvider,
    config: Config,
    start: date,
    end: date,
    variant: str = "A",
    idle_mode: str = "tbill",
) -> str:
    """Rerun the backtest under three delisting exit-price assumptions and
    quantify the impact. The base assumption is stated here, not buried in
    code: delisted holdings exit at `recovery x last traded close`."""
    from drifttrader.backtest.engine import BacktestEngine

    rf = config.backtest.tbill_annual_rate
    scenarios = [("last close (base)", 1.0), ("50% haircut", 0.5), ("zero recovery", 0.0)]
    rows = []
    for label, recovery in scenarios:
        cfg = config.model_copy(deep=True)
        cfg.backtest.delist_recovery_pct = recovery
        result = BacktestEngine(
            provider, cfg, start, end, variant=variant, idle_mode=idle_mode
        ).run()
        delisted = [t for t in result.trades if t.exit_reason == "delisted"]
        rows.append((label, recovery, result, delisted))

    base = rows[0][2]
    base_cagr = cagr(base.equity_curve) or 0.0
    base_sharpe = sharpe(base.equity_curve, rf) or 0.0
    base_mdd = max_drawdown(base.equity_curve)

    out = [
        "\n--- Delisting exit-price sensitivity ---",
        "  ASSUMPTION: a holding whose symbol stops printing bars for "
        f"{config.backtest.delist_after_missing_sessions} sessions is closed at",
        "  recovery x last traded close (base recovery = 100%). The WRDS lane",
        "  replaces this assumption with CRSP delisting returns.",
        f"  (config {variant}, idle cash: {idle_mode})",
        f"  {'SCENARIO':20s}{'CAGR':>9s}{'dCAGR':>9s}{'SHARPE':>8s}{'dSHRP':>7s}"
        f"{'MAXDD':>9s}{'dMDD':>8s}",
    ]
    for label, _recovery, result, _delisted in rows:
        c = cagr(result.equity_curve) or 0.0
        s = sharpe(result.equity_curve, rf) or 0.0
        m = max_drawdown(result.equity_curve)
        out.append(
            f"  {label:20s}{c:>9.2%}{c - base_cagr:>+9.2%}{s:>8.2f}{s - base_sharpe:>+7.2f}"
            f"{m:>9.2%}{m - base_mdd:>+8.2%}"
        )
    out.append("  delisted-trade contribution per scenario:")
    for label, _recovery, _result, delisted in rows:
        if not delisted:
            out.append(f"    {label:20s} (no delisted trades)")
        for t in delisted:
            out.append(
                f"    {label:20s} {t.symbol:6s} ret {_fmt(t.ret, '+.1%')}  "
                f"P&L {t.pnl:+.2f} on {t.qty * t.entry_fill:,.0f} notional"
            )
    return "\n".join(out)


def render_report(
    results: list[BacktestResult],
    benchmark: list[tuple[date, float]],
    config: Config,
    on_fixtures: bool,
) -> str:
    rf = config.backtest.tbill_annual_rate
    out: list[str] = []
    first = results[0]
    out.append("=" * 78)
    out.append(
        f"DriftTrader backtest report  |  window {first.start} -> {first.end}  |  "
        f"capital {config.portfolio.capital_base:,.0f}  |  costs "
        f"{config.backtest.commission_bps:.0f}+{config.backtest.slippage_bps:.0f} bps/side"
    )
    out.append("=" * 78)
    for result in results:
        label = "full screen" if result.variant == "A" else "surprise+price only (no guidance)"
        out.append(f"\n--- Config {result.variant} ({label}), idle cash: {result.idle_mode} ---")
        out += _metrics_block(result, rf)
        out.append("  per-trade table:")
        out += _trade_table(result)
        out.append("  by cap bucket:")
        out += _by_group(result, lambda t: cap_bucket(t.market_cap))
        out.append("  by year:")
        out += _by_group(result, lambda t: str(t.entry_date.year))
        out.append("  drift decay (avg cum. return by holding day):")
        out += _drift_decay_block(result)
        out.append("  skipped/blocked entries:")
        out += _skips_block(result)

    out.append("\n--- Guidance coverage (config A candidates universe) ---")
    out += _guidance_coverage(first.screen_rows)

    out.append("\n--- SPY buy-and-hold benchmark (same window, same costs) ---")
    if benchmark:
        out.append(f"  total return      {_fmt(total_return(benchmark))}")
        out.append(f"  CAGR              {_fmt(cagr(benchmark))}")
        out.append(f"  Sharpe (ann.)     {_fmt(sharpe(benchmark, rf), '.2f')}")
        out.append(f"  max drawdown      {_fmt(max_drawdown(benchmark))}")
    else:
        out.append("  no SPY data")

    out.append("\n--- Verdict ---")
    if on_fixtures:
        out.append(
            "  This run used SYNTHETIC fixture data: prices, estimates and outcomes are\n"
            "  scripted to exercise the machinery (delisting, halts, moved earnings\n"
            "  dates, regime blackouts). No edge conclusion can or should be drawn.\n"
            "  The Phase 3 GATE report requires real point-in-time data (pending the\n"
            "  FMP freeze audit / provider decision). Machinery status: exits, costs,\n"
            "  liquidity caps, regime filter and both configs executed as specified."
        )
    else:
        a = next((r for r in results if r.variant == "A" and r.idle_mode == "tbill"), results[0])
        beats = (
            benchmark
            and total_return(a.equity_curve) is not None
            and total_return(benchmark) is not None
            and total_return(a.equity_curve) > total_return(benchmark)
            and (sharpe(a.equity_curve, rf) or 0) > (sharpe(benchmark, rf) or 0)
        )
        out.append(
            "  Strategy beats SPY on return AND Sharpe after costs: " + ("YES" if beats else "NO")
        )
    return "\n".join(out)
