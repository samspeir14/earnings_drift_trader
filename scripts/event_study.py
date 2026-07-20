"""Pre-registered event study on the config-B qualifying events.

PRE-REGISTERED before the run, no iteration:
  - universe: the exact per-event screen decisions serialized from the
    reproduced B/tbill gate run (identical code/config to the gate report);
  - entry reference: T+1 open, same as the sim (next trading day after the
    reaction day; events with no bar at T+1 are excluded and counted);
  - horizons: 5/10/20/30/40/60 trading days, counted on SPY's bar calendar;
    horizons extending past the cache end are excluded (window truncation);
  - stock leg at a horizon: last close at-or-before the target date (a
    delisted/halted name carries its last traded close — dropping it would
    reintroduce survivorship); SPY leg: open at entry day -> close at target;
  - SPY-adjusted return = stock return - SPY return; NET subtracts 30 bps
    (round-trip costs, 15 bps/side);
  - STANDARD: the signal is ALIVE iff the qualifying set's 40d SPY-adjusted
    mean NET of 30 bps is > +0.5% with t >= 2. Anything less: DEAD.

    .venv/bin/python scripts/event_study.py <run_b_tbill.json> <run_b_spy.json> [out.txt]
"""

from __future__ import annotations

import json
import sqlite3
import sys
from bisect import bisect_left, bisect_right
from datetime import date
from math import sqrt
from pathlib import Path
from statistics import median, stdev

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from drifttrader.data.trading_calendar import next_trading_day

CACHE = Path("data/fmp_cache.sqlite")
HORIZONS = [5, 10, 20, 30, 40, 60]
ROUND_TRIP_COST = 0.0030  # 15 bps/side, both sides
ALIVE_MEAN = 0.005
ALIVE_T = 2.0
BUCKETS = [
    (0, 3e8, "<300M"),
    (3e8, 1e9, "300M-1B"),
    (1e9, 3e9, "1B-3B"),
    (3e9, 1e10, "3B-10B"),
    (1e10, float("inf"), ">10B"),
]


class Series:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._cache: dict[str, tuple[list[str], list[float], list[float]]] = {}

    def get(self, symbol: str) -> tuple[list[str], list[float], list[float]]:
        if symbol not in self._cache:
            rows = self.conn.execute(
                "SELECT date, open, close FROM bars WHERE symbol=? ORDER BY date", (symbol,)
            ).fetchall()
            self._cache[symbol] = (
                [r[0] for r in rows],
                [r[1] if r[1] is not None else r[2] for r in rows],
                [r[2] for r in rows],
            )
        return self._cache[symbol]


def mcap_lookup(conn: sqlite3.Connection):
    cache: dict[str, tuple[list[str], list[float]]] = {}

    def at(symbol: str, day: str) -> float | None:
        if symbol not in cache:
            rows = conn.execute(
                "SELECT date, market_cap FROM mcap WHERE symbol=? ORDER BY date", (symbol,)
            ).fetchall()
            cache[symbol] = ([r[0] for r in rows], [r[1] for r in rows])
        dates, vals = cache[symbol]
        idx = bisect_left(dates, day) - 1
        return vals[idx] if idx >= 0 else None

    return at


def bucket_of(cap: float | None) -> str:
    if cap is None:
        return "unknown"
    for lo, hi, label in BUCKETS:
        if lo <= cap < hi:
            return label
    return "unknown"


def stats(xs: list[float]) -> dict:
    n = len(xs)
    if n < 2:
        return {
            "n": n,
            "mean": xs[0] if xs else None,
            "median": xs[0] if xs else None,
            "t": None,
            "pos": None,
        }
    m = sum(xs) / n
    sd = stdev(xs)
    return {
        "n": n,
        "mean": m,
        "median": median(xs),
        "t": m / (sd / sqrt(n)) if sd > 0 else None,
        "pos": sum(1 for x in xs if x > 0) / n,
    }


def fmt_row(label: str, s: dict) -> str:
    if s["n"] == 0:
        return f"  {label:14s}{'n=0':>8s}"
    t = f"{s['t']:+6.2f}" if s["t"] is not None else "   n/a"
    pos = f"{s['pos']:5.1%}" if s["pos"] is not None else "  n/a"
    return (
        f"  {label:14s}{s['n']:>7,}  mean {s['mean']:+7.3%}  med {s['median']:+7.3%}  "
        f"t {t}  pos {pos}"
    )


def main() -> int:
    run_tbill = json.loads(Path(sys.argv[1]).read_text())
    run_spy = json.loads(Path(sys.argv[2]).read_text())
    out_path = Path(sys.argv[3]) if len(sys.argv) > 3 else None
    conn = sqlite3.connect(f"file:{CACHE}?mode=ro", uri=True)
    series = Series(conn)
    mcap_at = mcap_lookup(conn)

    spy_dates, spy_opens, spy_closes = series.get("SPY")
    spy_idx = {d: i for i, d in enumerate(spy_dates)}
    events = run_tbill["screen_events"]

    # ---- forward SPY-adjusted NET returns per event ----
    excluded_no_entry_bar = 0
    rows = []  # {symbol, reaction, entry_day, year, bucket, qual, ret: {h: net}}
    for ev in events:
        sym = ev["symbol"]
        entry_day = next_trading_day(date.fromisoformat(ev["reaction_date"])).isoformat()
        dts, opens, closes = series.get(sym)
        i = bisect_left(dts, entry_day)
        if i >= len(dts) or dts[i] != entry_day or not opens[i]:
            excluded_no_entry_bar += 1
            continue
        si = spy_idx.get(entry_day)
        if si is None:
            si = bisect_left(spy_dates, entry_day)
            if si >= len(spy_dates):
                excluded_no_entry_bar += 1
                continue
        entry_open, spy_entry_open = opens[i], spy_opens[si]
        rets: dict[int, float] = {}
        for h in HORIZONS:
            ti = si + h
            if ti >= len(spy_dates):
                continue  # window truncation: horizon past cache end
            target = spy_dates[ti]
            j = bisect_right(dts, target) - 1
            if j < i:
                continue
            stock_ret = closes[j] / entry_open - 1
            spy_ret = spy_closes[ti] / spy_entry_open - 1
            rets[h] = stock_ret - spy_ret - ROUND_TRIP_COST
        rows.append(
            {
                "symbol": sym,
                "reaction": ev["reaction_date"],
                "entry_day": entry_day,
                "year": int(ev["reaction_date"][:4]),
                "cap": mcap_at(sym, ev["reaction_date"]),
                "qual": ev["passed_ex_guidance"],
                "rets": rets,
            }
        )

    qual = [r for r in rows if r["qual"]]
    out: list[str] = []
    out.append("=" * 78)
    out.append(
        "PRE-REGISTERED EVENT STUDY  |  config-B qualifying events  |  "
        f"{run_tbill['start']} -> {run_tbill['end']}"
    )
    out.append("=" * 78)
    out.append(
        "entry ref: T+1 open (same as sim). Returns are SPY-adjusted and NET of "
        f"{ROUND_TRIP_COST:.2%} round-trip costs (gross shown where labeled)."
    )
    out.append("horizons on SPY's bar calendar; past-cache-end horizons excluded; delisted")
    out.append("names carry their last traded close (dropping them = survivorship bias).")
    out.append(
        f"screened events: {len(events):,}; with T+1 entry bar: {len(rows):,} "
        f"({excluded_no_entry_bar:,} excluded, no T+1 bar); qualifying: {len(qual):,}"
    )
    out.append("")
    out.append(
        f"STANDARD (pre-registered, one run): ALIVE iff 40d mean (net) > "
        f"+{ALIVE_MEAN:.1%} AND t >= {ALIVE_T:.0f}. Anything less: DEAD."
    )

    for label, subset in (("QUALIFYING (config-B pass)", qual), ("ALL SCREENED (baseline)", rows)):
        out.append("")
        out.append(f"--- {label}: SPY-adjusted forward returns, net of 30 bps ---")
        for h in HORIZONS:
            xs = [r["rets"][h] for r in subset if h in r["rets"]]
            s = stats(xs)
            gross = (s["mean"] + ROUND_TRIP_COST) if s["mean"] is not None else None
            line = fmt_row(f"{h:>3d}d", s)
            if gross is not None:
                line += f"  (gross mean {gross:+7.3%})"
            out.append(line)

    # ---- breakdowns at each horizon, qualifying set ----
    for dim, keyfn in (
        ("year", lambda r: str(r["year"])),
        ("cap bucket", lambda r: bucket_of(r["cap"])),
    ):
        out.append("")
        out.append(f"--- Qualifying set by {dim} (mean net SPY-adj; n and t at 40d) ---")
        keys = sorted({keyfn(r) for r in qual})
        header = (
            f"  {'':10s}"
            + "".join(f"{str(h) + 'd':>9s}" for h in HORIZONS)
            + f"{'n(40d)':>8s}{'t(40d)':>8s}"
        )
        out.append(header)
        for k in keys:
            sub = [r for r in qual if keyfn(r) == k]
            cells = ""
            for h in HORIZONS:
                xs = [r["rets"][h] for r in sub if h in r["rets"]]
                cells += f"{(sum(xs) / len(xs)):>+9.2%}" if xs else f"{'--':>9s}"
            xs40 = [r["rets"][40] for r in sub if 40 in r["rets"]]
            s40 = stats(xs40)
            t40 = f"{s40['t']:+7.2f}" if s40["t"] is not None else "    n/a"
            out.append(f"  {k:10s}{cells}{s40['n']:>8,}{t40:>8s}")
        out.append("")
        out.append(f"--- Baseline (all screened) by {dim} (mean net SPY-adj) ---")
        out.append(header)
        for k in sorted({keyfn(r) for r in rows}):
            sub = [r for r in rows if keyfn(r) == k]
            cells = ""
            for h in HORIZONS:
                xs = [r["rets"][h] for r in sub if h in r["rets"]]
                cells += f"{(sum(xs) / len(xs)):>+9.2%}" if xs else f"{'--':>9s}"
            xs40 = [r["rets"][40] for r in sub if 40 in r["rets"]]
            s40 = stats(xs40)
            t40 = f"{s40['t']:+7.2f}" if s40["t"] is not None else "    n/a"
            out.append(f"  {k:10s}{cells}{s40['n']:>8,}{t40:>8s}")

    # ---- 40d histogram, qualifying ----
    out.append("")
    out.append("--- 40d net SPY-adjusted histogram, qualifying set ---")
    xs40 = sorted(r["rets"][40] for r in qual if 40 in r["rets"])
    if xs40:
        edges = (
            [(-999, -0.50)] + [(x / 100, x / 100 + 0.05) for x in range(-50, 50, 5)] + [(0.50, 999)]
        )
        peak = 1
        counts = []
        for lo, hi in edges:
            c = sum(1 for x in xs40 if lo <= x < hi)
            counts.append(c)
            peak = max(peak, c)
        for (lo, hi), c in zip(edges, counts, strict=True):
            lab = "< -50%" if lo == -999 else ">= +50%" if hi == 999 else f"{lo:+.0%}..{hi:+.0%}"
            out.append(f"  {lab:>13s} {c:>5,} {'#' * max(1 if c else 0, round(c / peak * 50))}")

    # ---- selection check: what the sim took vs what the breaker excluded ----
    by_entry = {(r["symbol"], r["entry_day"]): r for r in rows}
    out.append("")
    out.append(
        "--- Selection check: sim-taken vs breaker/max-positions-excluded (40d net SPY-adj) ---"
    )
    for run in (run_tbill, run_spy):
        out.append(f"  [B/{run['idle']}]")
        taken = [(t["symbol"], t["entry_date"]) for t in run["trades"]]
        groups: dict[str, list[tuple[str, str]]] = {"taken by sim": taken}
        for sym, d, reason in run["skipped"]:
            groups.setdefault(reason, []).append((sym, d))
        order = ["taken by sim", "circuit_breaker", "max_positions", "regime_filter"]
        rest = sorted(k for k in groups if k not in order)
        unmatched = 0
        for key in order + rest:
            if key not in groups:
                continue
            xs = []
            for sym, d in groups[key]:
                r = by_entry.get((sym, d))
                if r is None:
                    unmatched += 1
                elif 40 in r["rets"]:
                    xs.append(r["rets"][40])
            out.append(fmt_row(key, stats(xs)))
        if unmatched:
            out.append(f"  ({unmatched} entries not matchable to a screened event)")

    # ---- verdict ----
    xs = [r["rets"][40] for r in qual if 40 in r["rets"]]
    s = stats(xs)
    alive = (
        s["mean"] is not None
        and s["t"] is not None
        and s["mean"] > ALIVE_MEAN
        and s["t"] >= ALIVE_T
    )
    out.append("")
    out.append("=" * 78)
    out.append(f"PRE-REGISTERED VERDICT: {'ALIVE' if alive else 'DEAD'}")
    out.append(
        f"  40d qualifying, net of 30 bps: mean {s['mean']:+.3%} "
        f"(need > +{ALIVE_MEAN:.1%}), t {s['t']:+.2f} (need >= {ALIVE_T:.0f}), "
        f"n {s['n']:,}"
    )
    out.append("=" * 78)

    text = "\n".join(out)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
