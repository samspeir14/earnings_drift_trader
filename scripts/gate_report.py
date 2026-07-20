"""Phase 3 GATE report on the real FMP cache (2022-01 -> present).

Runs config A and B x both idle-cash variants plus the delisting-recovery
sensitivity scenarios (six engine runs, parallel), benchmarks against SPY
price-return AND total-return, and renders the full gate report with the
provenance stamp, sample-size accounting, and the strict verdict the user
set: PASS requires beating SPY on return AND Sharpe on BOTH idle-cash
variants, with margin; marginal = FAIL.

    .venv/bin/python scripts/gate_report.py
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime
from pathlib import Path

import structlog

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from drifttrader.adapters.fmp_cache import FMPCacheProvider
from drifttrader.backtest.engine import BacktestEngine, BacktestResult
from drifttrader.backtest.metrics import (
    cagr,
    max_drawdown,
    sharpe,
    total_return,
)
from drifttrader.backtest.reports import render_report, spy_benchmark
from drifttrader.settings import load_config

AUDIT_FILE = Path("docs/audit_runs/fmp_audit_premium_2026-07-17T195249.txt")

# "With margin" operationalized (stated in the report): the strategy must beat
# SPY total-return by at least these amounts on BOTH idle-cash variants.
MARGIN_TOTAL_RETURN = 0.05  # +5pp over the full window
MARGIN_SHARPE = 0.25

JOBS = [
    ("A", "tbill", 1.0),
    ("A", "spy", 1.0),
    ("B", "tbill", 1.0),
    ("B", "spy", 1.0),
    ("B", "tbill", 0.5),
    ("B", "tbill", 0.0),
]


def _quiet_logs() -> None:
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))


def _run_job(args: tuple[str, str, str, str, float]) -> tuple[str, BacktestResult]:
    _quiet_logs()
    start_s, end_s, variant, idle, recovery = args
    config = load_config()
    config.backtest.delist_recovery_pct = recovery
    provider = FMPCacheProvider()
    engine = BacktestEngine(
        provider,
        config,
        date.fromisoformat(start_s),
        date.fromisoformat(end_s),
        variant=variant,
        idle_mode=idle,
    )
    return f"{variant}/{idle}/r{recovery:g}", engine.run()


def spy_total_return_curve(
    provider: FMPCacheProvider, config, start: date, end: date
) -> list[tuple[date, float]]:
    """SPY buy-and-hold with dividends reinvested at the ex-date close,
    same per-side entry costs as the strategy."""
    bars = provider.get_daily_bars("SPY", start, end)
    if not bars:
        return []
    from drifttrader.backtest.costs import fill_price

    divs = dict(provider.spy_dividends())
    buy = fill_price(
        bars[0].open, "buy", config.backtest.commission_bps, config.backtest.slippage_bps
    )
    qty = config.portfolio.capital_base / buy
    curve = []
    for b in bars:
        amount = divs.get(b.bar_date)
        if amount:
            qty *= 1 + amount / b.close
        curve.append((b.bar_date, qty * b.close))
    return curve


def _bench_block(label: str, curve: list[tuple[date, float]], rf: float) -> list[str]:
    return [
        f"  {label}",
        f"    total return   {total_return(curve):+.2%}",
        f"    CAGR           {cagr(curve):+.2%}",
        f"    Sharpe (ann.)  {sharpe(curve, rf):.2f}",
        f"    max drawdown   {max_drawdown(curve):.2%}",
    ]


def _provenance(provider: FMPCacheProvider, config) -> list[str]:
    meta = provider.meta()
    stats = provider.cache_stats()
    audit_sha = (
        hashlib.sha256(AUDIT_FILE.read_bytes()).hexdigest()[:16]
        if AUDIT_FILE.exists()
        else "MISSING"
    )
    return [
        "--- Provenance ---",
        "  vendor:        Financial Modeling Prep, Premium tier, /stable API",
        f"  cache:         data/fmp_cache.sqlite (built {meta.get('build_started', '?')}, "
        f"finished {meta.get('build_finished', '?')}, "
        f"{meta.get('api_calls_last_build', '?')} API calls, "
        f"sha256[:16] {meta.get('verified_sha16', '?')})",
        f"  cache rows:    {stats['events']:,} events | {stats['bars']:,} bars | "
        f"{stats['mcap']:,} mcap | {stats['raw_close']:,} raw closes | "
        f"{stats['in_band_symbols']:,} in-band symbols",
        f"  audit:         {AUDIT_FILE} (sha256[:16] {audit_sha})",
        "  verdict history:",
        "    2026-07-17  free-tier audit: recent window clean, deep history unreachable "
        "-> AMBIGUOUS",
        "    2026-07-17  Premium audit: EPS consensus frozen PASS (6.3% cent-level exact); "
        "revenue consensus FAIL (FB Q2'18 decisive pin below actual, dollar-exact matches, "
        "2-8%/yr full-precision matches 2019-2021); survivorship FAIL pre-2022 "
        "(delisted-list cliff, calendar wall, BBBY symbol reuse)",
        "    2026-07-17  user decision: WRDS lane dead (institutional pricing); scope "
        "approved 2022-01 -> present on the clean FMP window; no new data purchases",
        f"  gating:        EPS-only (screen.require_revenue_beat="
        f"{config.screen.require_revenue_beat}) per the pre-agreed revenue-FAIL fallback; "
        "revenue surprise recorded lower-confidence, never gates",
    ]


def _reconstruction_block(a_result: BacktestResult) -> list[str]:
    rows = a_result.screen_rows
    covered = sum(1 for r in rows if r["guidance_covered"])
    return [
        "--- Config A point-in-time reconstruction on this cache ---",
        f"  guidance coverage: {covered}/{len(rows)} events ({covered / max(len(rows), 1):.1%})",
        "  reconstructable:     EPS surprise (frozen earnings-row consensus), price",
        "                       confirmation (bars), point-in-time market cap,",
        "                       unadjusted $5 price gate, BMO/AMC where stamped",
        "  NOT reconstructable: guidance_delta and raise_z (FMP has no as-of estimate",
        "                       vintages and no press-release archive -> the guidance",
        "                       gate can never pass), SUE (no estimate dispersion;",
        "                       ranking used the eps_surprise_pct fallback), calendar",
        "                       vintages (announce-date moves not replayable),",
        "                       UNKNOWN->press-release timing resolution",
        f"  consequence: config A took {len(a_result.trades)} trades — every event fails",
        "  the guidance gate as unresolved, so A degenerates on this source. Config B",
        "  (surprise + price, no guidance) is the only meaningful configuration and",
        "  carries the gate, exactly as anticipated by the audit fallback.",
    ]


def _sample_block(b: BacktestResult, provider: FMPCacheProvider) -> list[str]:
    rows = b.screen_rows
    qualifying = sum(1 for r in rows if r["passed_ex_guidance"])
    closed = [t for t in b.trades if t.ret is not None]
    delisted = [t for t in b.trades if t.exit_reason == "delisted"]
    no_time = provider._conn.execute(
        "SELECT COUNT(*) FROM events e JOIN symbol_stages s ON s.symbol=e.symbol "
        "WHERE s.band=1 AND e.eps_act IS NOT NULL AND e.announce_date >= '2022-01-01' "
        "AND (e.time IS NULL OR e.time NOT IN ('bmo','amc'))"
    ).fetchone()[0]
    total_ev = len(rows)
    return [
        "--- Sample size (config B, T-bill idle) ---",
        f"  events screened:            {total_ev:,}",
        f"  qualifying (pass B screen): {qualifying:,} ({qualifying / max(total_ev, 1):.2%})",
        f"  trades taken:               {len(b.trades)} ({len(closed)} closed)",
        f"  mid-hold delistings:        {len(delisted)} "
        f"({len(delisted) / max(len(b.trades), 1):.1%} of trades) — the sensitivity",
        "  table below carries this denominator",
        f"  events lacking a BMO/AMC stamp in the cache: {no_time:,} — these ran the",
        "  spec's assumed-AMC rule; misclassified BMO events measure the reaction one",
        "  day late and mostly fail the screen (lost candidates, not false entries)",
    ]


def _delist_block(
    base: BacktestResult, half: BacktestResult, zero: BacktestResult, rf: float
) -> list[str]:
    out = [
        "--- Delisting exit-price sensitivity (config B, T-bill idle) ---",
        "  ASSUMPTION: a holding with no bars for 3 sessions closes at",
        "  recovery x last traded close (base recovery = 100%).",
        f"  {'SCENARIO':20s}{'CAGR':>9s}{'dCAGR':>9s}{'SHARPE':>8s}{'dSHRP':>7s}"
        f"{'MAXDD':>9s}{'dMDD':>8s}",
    ]
    b_c = cagr(base.equity_curve) or 0.0
    b_s = sharpe(base.equity_curve, rf) or 0.0
    b_m = max_drawdown(base.equity_curve)
    for label, res in (
        ("last close (base)", base),
        ("50% haircut", half),
        ("zero recovery", zero),
    ):
        c = cagr(res.equity_curve) or 0.0
        s = sharpe(res.equity_curve, rf) or 0.0
        m = max_drawdown(res.equity_curve)
        out.append(
            f"  {label:20s}{c:>9.2%}{c - b_c:>+9.2%}{s:>8.2f}{s - b_s:>+7.2f}"
            f"{m:>9.2%}{m - b_m:>+8.2%}"
        )
    delisted = [t for t in base.trades if t.exit_reason == "delisted"]
    out.append(
        f"  denominator: {len(delisted)} mid-hold delistings out of {len(base.trades)} "
        f"trades ({len(delisted) / max(len(base.trades), 1):.1%})"
    )
    for t in delisted:
        out.append(f"    {t.symbol:6s} entered {t.entry_date}, ret {t.ret:+.1%} at base recovery")
    if not delisted:
        out.append("    (none — recovery scenarios are identical by construction)")
    return out


def _verdict(
    b_tbill: BacktestResult,
    b_spy: BacktestResult,
    spy_tr: list[tuple[date, float]],
    spy_pr: list[tuple[date, float]],
    rf: float,
) -> list[str]:
    closed = sum(1 for t in b_tbill.trades if t.ret is not None)
    tr_bench = total_return(spy_tr) or 0.0
    sh_bench = sharpe(spy_tr, rf) or 0.0
    lines = [
        "--- VERDICT (strict standard for the short window) ---",
        "  standard: config B must beat SPY TOTAL-return on return AND Sharpe on BOTH",
        f"  idle-cash variants, with margin (>= +{MARGIN_TOTAL_RETURN:.0%} window total "
        f"return, >= +{MARGIN_SHARPE:.2f} Sharpe). Marginal = FAIL.",
        f"  SPY total-return benchmark: {tr_bench:+.2%} total, Sharpe {sh_bench:.2f} "
        f"(price-only: {total_return(spy_pr) or 0:+.2%})",
    ]
    overall = True
    for res in (b_tbill, b_spy):
        tr = total_return(res.equity_curve) or 0.0
        sh = sharpe(res.equity_curve, rf) or 0.0
        ret_ok = tr >= tr_bench + MARGIN_TOTAL_RETURN
        sh_ok = sh >= sh_bench + MARGIN_SHARPE
        overall = overall and ret_ok and sh_ok
        lines.append(
            f"  B/{res.idle_mode:5s}: {tr:+.2%} total (need >= {tr_bench + MARGIN_TOTAL_RETURN:+.2%}) "
            f"{'PASS' if ret_ok else 'FAIL'}; Sharpe {sh:.2f} "
            f"(need >= {sh_bench + MARGIN_SHARPE:.2f}) {'PASS' if sh_ok else 'FAIL'}"
        )
    lines.append(
        f"  closed trades: {closed}" + ("  — SAMPLE IS THIN (<100)" if closed < 100 else "")
    )
    lines.append(f"  GATE: {'PASS' if overall else 'FAIL'}")
    return lines


PROPOSED_EXPERIMENTS = [
    "--- Proposed experiments (NOT run — listed per the no-tuning rule) ---",
    "  1. volume_ratio_min at 1.5x/2.5x: 2.0x is the spec value; the qualifying-",
    "     event count is sensitive to it and the right value is regime-dependent.",
    "  2. reaction_return_min at 2%/4%: the +3% cut plus the gap-fade veto may",
    "     double-count the same information on low-beta names.",
    "  3. trailing stop 15% vs 20% vs off: PEAD literature holds through noise;",
    "     the 15% stop may be harvesting losses inside normal small-cap vol.",
    "  4. restore the revenue gate on a trusted consensus source (IBES/Zacks) and",
    "     A/B it against EPS-only — the audit, not the strategy, forced EPS-only.",
    "  5. SUE with real dispersion from a source with as-of estimates, replacing",
    "     the eps_surprise_pct ranking fallback.",
    "  6. min_price gate on unadjusted closes pre-2024 reverse-splitters:",
    "     quantify how many entries the adjusted-basis distortion would have added.",
]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2022-01-03")
    parser.add_argument("--end", default=None, help="default: last cached SPY bar")
    args = parser.parse_args()
    _quiet_logs()

    config = load_config()
    provider = FMPCacheProvider()
    if args.end is None:
        row = provider._conn.execute("SELECT MAX(date) FROM bars WHERE symbol='SPY'").fetchone()
        args.end = row[0]
    start_d, end_d = date.fromisoformat(args.start), date.fromisoformat(args.end)

    # Risk-free rate for Sharpe: mean 13-week T-bill over the window (the
    # accrual inside the engine uses the daily series).
    tb = provider._conn.execute(
        "SELECT AVG(month3) FROM tbill WHERE date >= ? AND date <= ?",
        (args.start, args.end),
    ).fetchone()[0]
    rf = (tb or 4.5) / 100.0

    print(
        f"Gate report: {args.start} -> {args.end}, rf={rf:.2%} (mean 13w T-bill). "
        f"Running {len(JOBS)} engine jobs..."
    )
    job_args = [(args.start, args.end, v, i, r) for v, i, r in JOBS]
    results: dict[str, BacktestResult] = {}
    with ProcessPoolExecutor(max_workers=min(6, len(JOBS))) as pool:
        for key, res in pool.map(_run_job, job_args):
            results[key] = res
            print(f"  done: {key} ({len(res.trades)} trades)")

    a_tbill = results["A/tbill/r1"]
    b_tbill = results["B/tbill/r1"]
    b_spy = results["B/spy/r1"]
    ordered = [a_tbill, results["A/spy/r1"], b_tbill, b_spy]

    spy_pr = spy_benchmark(provider, config, start_d, end_d)
    spy_tr = spy_total_return_curve(provider, config, start_d, end_d)

    out: list[str] = []
    out.append("=" * 78)
    out.append(f"DriftTrader PHASE 3 GATE REPORT  |  real data  |  {args.start} -> {args.end}")
    out.append("=" * 78)
    out += _provenance(provider, config)
    out.append("")
    out += _sample_block(b_tbill, provider)
    out.append("")
    out += _reconstruction_block(a_tbill)
    out.append("")
    out.append(render_report(ordered, spy_pr, config, on_fixtures=False))
    out.append("")
    out.append("--- SPY benchmarks (same window, same entry costs) ---")
    out += _bench_block("SPY total-return (dividends reinvested):", spy_tr, rf)
    out += _bench_block("SPY price-return only:", spy_pr, rf)
    out.append("  note: strategy P&L is price-return too (no dividend credit on")
    out.append("  holdings) — comparing it to SPY total-return is the conservative,")
    out.append("  user-mandated comparison.")
    out.append("")
    out += _delist_block(b_tbill, results["B/tbill/r0.5"], results["B/tbill/r0"], rf)
    out.append("")
    out += _verdict(b_tbill, b_spy, spy_tr, spy_pr, rf)
    out.append("")
    out += PROPOSED_EXPERIMENTS

    text = "\n".join(out)
    ts = datetime.now().strftime("%Y-%m-%dT%H%M%S")
    dest = Path("docs/gate_reports")
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / f"gate_report_{ts}.txt"
    path.write_text(text)
    print(text)
    print(f"\nSaved: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
