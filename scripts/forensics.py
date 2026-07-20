"""Trade forensics on the B/tbill gate run — bug hunt, not tuning.

Verifies, against the raw cache and the saved gate report:
  1. the reproduced run matches the saved report's trade table row-for-row;
  2. every entry fill equals the cached T+1 open x (1 + per-side costs) and
     every exit fill equals the cached exit-day open x (1 - per-side costs);
  3. every recorded close path equals the cached closes (stops and fills on
     the SAME adjustment basis, numerically demonstrated);
  4. every exit date+reason is reproduced by an INDEPENDENT replay of the
     exit rules straight from cached bars (no engine objects);
  5. raw/adjusted price ratio at entry vs exit per trade (mid-hold split
     detector — a basis change inside a hold would show here);
and dumps 5 full trade narratives (3 trailing-stop losers from 2022-23,
one max-hold winner, one pre-earnings exit) bar by bar with the running
peak close and stop level per day.

    .venv/bin/python scripts/forensics.py <run_b_tbill.json> [out.txt]
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from drifttrader.data.trading_calendar import add_trading_days, is_trading_day, next_trading_day
from drifttrader.settings import load_config

REPORT = Path("docs/gate_reports/gate_report_2026-07-17T223809.txt")
CACHE = Path("data/fmp_cache.sqlite")
NARRATIVE_PICKS = [
    ("FC", "2022-01-10"),  # trailing-stop loser, 2022
    ("ACCD", "2022-01-12"),  # trailing-stop loser, 2022 (2-day hold)
    ("WAL", "2023-04-20"),  # trailing-stop loser, 2023 (exit far below stop level)
    ("CBT", "2022-02-02"),  # max-hold winner, 2022
    ("LQDA", "2023-03-17"),  # pre-earnings exit, 2023
]

ROW_RE = re.compile(
    r"^\s+(\S+)\s+(\d{4}-\d{2}-\d{2}) (\d{4}-\d{2}-\d{2})\s+\d+\s+"
    r"([\d.]+)\s+([\d.]+)\s+(-?[\d.]+)%\s+(\w+)\s*$"
)


def parse_saved_table(text: str, section: str) -> list[dict]:
    rows, active = [], False
    for line in text.splitlines():
        if line.startswith(
            f"--- Config B (surprise+price only (no guidance)), idle cash: {section}"
        ):
            active = True
            continue
        if active and line.strip().startswith("by cap bucket:"):
            break
        if active:
            m = ROW_RE.match(line)
            if m:
                rows.append(
                    {
                        "symbol": m.group(1),
                        "entry_date": m.group(2),
                        "exit_date": m.group(3),
                        "entry_fill": float(m.group(4)),
                        "exit_fill": float(m.group(5)),
                        "ret": float(m.group(6)) / 100,
                        "reason": m.group(7),
                    }
                )
    return rows


class Cache:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(f"file:{CACHE}?mode=ro", uri=True)
        self._bars: dict[str, dict[str, tuple]] = {}
        self._bar_dates: dict[str, list[str]] = {}

    def bars(self, symbol: str) -> dict[str, tuple]:
        if symbol not in self._bars:
            rows = self.conn.execute(
                "SELECT date, open, high, low, close, volume FROM bars "
                "WHERE symbol=? ORDER BY date",
                (symbol,),
            ).fetchall()
            self._bars[symbol] = {r[0]: r[1:] for r in rows}
            self._bar_dates[symbol] = [r[0] for r in rows]
        return self._bars[symbol]

    def bar(self, symbol: str, day: date) -> tuple | None:
        return self.bars(symbol).get(day.isoformat())

    def raw_close(self, symbol: str, day: str) -> float | None:
        row = self.conn.execute(
            "SELECT close FROM raw_close WHERE symbol=? AND date<=? ORDER BY date DESC LIMIT 1",
            (symbol, day),
        ).fetchone()
        return row[0] if row else None

    def next_announce(self, symbol: str, after: date) -> date | None:
        row = self.conn.execute(
            "SELECT MIN(announce_date) FROM events WHERE symbol=? AND announce_date>?",
            (symbol, after.isoformat()),
        ).fetchone()
        return date.fromisoformat(row[0]) if row and row[0] else None


def replay_exit(
    cache: Cache, cfg, symbol: str, entry_date: date, entry_fill: float, window_end: date
) -> tuple[date, str, float] | None:
    """Independent replay of the exit rules from cached bars alone.
    Returns (exit_date, reason, ref_open)."""
    peak = entry_fill
    last_close = entry_fill
    missing = 0
    scheduled: tuple[date, str] | None = None
    max_hold_breach = entry_date + timedelta(days=cfg.exit.max_hold_calendar_days)
    max_hold_due = (
        max_hold_breach if is_trading_day(max_hold_breach) else next_trading_day(max_hold_breach)
    )
    day = entry_date
    while day <= window_end:
        bar = cache.bar(symbol, day)
        if bar is None and day > entry_date:
            missing += 1
            if missing >= cfg.backtest.delist_after_missing_sessions:
                return (day, "delisted", last_close)
            day = next_trading_day(day)
            continue
        if bar is not None and day > entry_date:
            missing = 0
            if scheduled and scheduled[0] <= day:
                return (day, scheduled[1], bar[0])  # exits at the open
        if bar is not None:
            close = bar[3]
            last_close = close
            peak = max(peak, close)
            candidates: list[tuple[date, int, str]] = []
            nxt = cache.next_announce(symbol, day)
            if nxt is not None:
                due = add_trading_days(nxt, -cfg.exit.days_before_next_earnings)
                candidates.append((max(due, next_trading_day(day)), 0, "pre_earnings"))
            candidates.append((max_hold_due, 1, "max_hold"))
            if cfg.exit.trailing_stop_enabled and last_close < peak * (
                1 - cfg.exit.trailing_stop_pct
            ):
                candidates.append((next_trading_day(day), 2, "trailing_stop"))
            due_date, _, reason = min(candidates)
            scheduled = (due_date, reason)
        day = next_trading_day(day)
    return None


def narrative(cache: Cache, cfg, trade: dict, event: dict | None, out: list[str]) -> None:
    sym = trade["symbol"]
    entry = date.fromisoformat(trade["entry_date"])
    exit_d = date.fromisoformat(trade["exit_date"])
    side = (cfg.backtest.commission_bps + cfg.backtest.slippage_bps) / 10_000
    stop_pct = cfg.exit.trailing_stop_pct
    out.append("")
    out.append(
        f"=== {sym}  {trade['entry_date']} -> {trade['exit_date']}  "
        f"({trade['exit_reason']}, ret {trade['exit_fill'] / trade['entry_fill'] - 1:+.2%}) ==="
    )
    if event:
        out.append(
            f"  event: announced {event['announce_date']} ({event['timing'].split('.')[-1]}), "
            f"reaction day {event['reaction_date']}, fiscal {event['fiscal_period']}"
        )
        rb = cache.bar(sym, date.fromisoformat(event["reaction_date"]))
        out.append(
            f"  decision price (sim) {trade['decision_price']:.4f} vs cached reaction-day "
            f"close {rb[3]:.4f}  -> {'MATCH' if abs(trade['decision_price'] - rb[3]) < 1e-9 else 'MISMATCH'}"
        )
    eb = cache.bar(sym, entry)
    out.append(
        f"  entry: cached T+1 open {eb[0]:.4f} x (1+{side:.4%}) = {eb[0] * (1 + side):.6f}; "
        f"sim entry fill {trade['entry_fill']:.6f}  -> "
        f"{'MATCH' if abs(eb[0] * (1 + side) - trade['entry_fill']) < 1e-6 else 'MISMATCH'}"
    )
    nxt = cache.next_announce(sym, entry)
    max_hold_breach = entry + timedelta(days=cfg.exit.max_hold_calendar_days)
    mh_due = (
        max_hold_breach if is_trading_day(max_hold_breach) else next_trading_day(max_hold_breach)
    )
    out.append(
        f"  standing exits at entry: max_hold due {mh_due}; next announce {nxt} "
        f"-> pre_earnings due {add_trading_days(nxt, -cfg.exit.days_before_next_earnings) if nxt else 'n/a'}"
    )
    r_in, r_out = (
        cache.raw_close(sym, trade["entry_date"]),
        cache.raw_close(sym, trade["exit_date"]),
    )
    if r_in and r_out and eb:
        xb = cache.bar(sym, exit_d)
        out.append(
            f"  basis check: raw/adjusted close ratio {r_in / eb[3]:.4f} at entry vs "
            f"{r_out / xb[3]:.4f} at exit "
            f"({'no split mid-hold' if abs(r_in / eb[3] - r_out / xb[3]) / (r_in / eb[3]) < 0.01 else 'SPLIT MID-HOLD'})"
        )
    out.append(
        f"  {'DATE':11s}{'OPEN':>9s}{'HIGH':>9s}{'LOW':>9s}{'CLOSE':>9s}{'PEAK':>9s}"
        f"{'STOP':>9s}  NOTE"
    )
    peak = trade["entry_fill"]
    day = entry
    path_idx = 1
    path = trade["close_path"]
    while day <= exit_d:
        bar = cache.bar(sym, day)
        if bar is None:
            out.append(
                f"  {day.isoformat():11s}{'--- no bar (halt/closure): stale mark, no signals ---':>56s}"
            )
            day = next_trading_day(day)
            continue
        o, h, lo, c, _v = bar
        note = ""
        if day == entry:
            note = f"ENTRY at open, fill {trade['entry_fill']:.4f} (peak seeded at fill)"
        if day == exit_d:
            out.append(
                f"  {day.isoformat():11s}{o:>9.2f}{h:>9.2f}{lo:>9.2f}{c:>9.2f}{'':>9s}{'':>9s}"
                f"  EXIT {trade['exit_reason']} at open: {o:.4f} x (1-{side:.4%}) = "
                f"{o * (1 - side):.6f}; sim exit fill {trade['exit_fill']:.6f} -> "
                f"{'MATCH' if abs(o * (1 - side) - trade['exit_fill']) < 1e-6 else 'MISMATCH'}"
            )
            break
        peak = max(peak, c)
        stop = peak * (1 - stop_pct)
        if c < stop:
            note += (
                "  " if note else ""
            ) + f"SIGNAL close {c:.2f} < stop {stop:.4f} -> exit next open"
        if path_idx < len(path):
            if abs(path[path_idx] - c) > 1e-9:
                note += f"  CLOSE-PATH MISMATCH sim={path[path_idx]:.4f}"
            path_idx += 1
        out.append(
            f"  {day.isoformat():11s}{o:>9.2f}{h:>9.2f}{lo:>9.2f}{c:>9.2f}{peak:>9.2f}"
            f"{stop:>9.2f}  {note}"
        )
        day = next_trading_day(day)


def main() -> int:
    run_path = Path(sys.argv[1])
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    run = json.loads(run_path.read_text())
    cfg = load_config()
    cache = Cache()
    side = (cfg.backtest.commission_bps + cfg.backtest.slippage_bps) / 10_000
    window_end = date.fromisoformat(run["end"])
    saved = parse_saved_table(REPORT.read_text(), run["idle"])
    trades = run["trades"]
    out: list[str] = []
    out.append("=" * 78)
    out.append(
        f"TRADE FORENSICS  |  config B / {run['idle']} idle  |  window {run['start']} -> {run['end']}"
    )
    out.append(f"reproduction of the saved gate run ({REPORT.name}) with IDENTICAL code+config")
    out.append("=" * 78)

    # --- 1. reproduction vs saved report table ---
    out.append("")
    out.append(
        f"[1] Reproduction check vs saved report ({len(saved)} saved rows, "
        f"{len(trades)} reproduced trades)"
    )
    mismatches = 0
    if len(saved) != len(trades):
        mismatches += 1
        out.append(f"  COUNT MISMATCH: saved {len(saved)} vs reproduced {len(trades)}")
    for s, t in zip(saved, trades, strict=False):
        ok = (
            s["symbol"] == t["symbol"]
            and s["entry_date"] == t["entry_date"]
            and s["exit_date"] == t["exit_date"]
            and abs(s["entry_fill"] - t["entry_fill"]) < 0.005
            and abs(s["exit_fill"] - t["exit_fill"]) < 0.005
            and s["reason"] == t["exit_reason"]
        )
        if not ok:
            mismatches += 1
            out.append(
                f"  MISMATCH: saved {s} vs reproduced "
                f"{t['symbol']} {t['entry_date']}->{t['exit_date']} "
                f"{t['entry_fill']:.2f}/{t['exit_fill']:.2f} {t['exit_reason']}"
            )
    out.append(f"  -> {'ALL ROWS MATCH' if mismatches == 0 else f'{mismatches} MISMATCHES'}")

    # --- 2+3. every fill vs cached opens; every close path vs cached closes ---
    out.append("")
    out.append(
        "[2] Entry fills vs cached T+1 opens, exit fills vs cached exit-day opens "
        f"(per-side cost factor {side:.4%}), all {len(trades)} trades"
    )
    fill_bad = path_bad = 0
    for t in trades:
        eb = cache.bar(t["symbol"], date.fromisoformat(t["entry_date"]))
        if eb is None or abs(eb[0] * (1 + side) - t["entry_fill"]) > 1e-6:
            fill_bad += 1
            out.append(
                f"  ENTRY MISMATCH {t['symbol']} {t['entry_date']}: cached open "
                f"{eb[0] if eb else None} vs fill {t['entry_fill']}"
            )
        if t["exit_reason"] != "delisted" and t["exit_date"]:
            xb = cache.bar(t["symbol"], date.fromisoformat(t["exit_date"]))
            if xb is None or abs(xb[0] * (1 - side) - t["exit_fill"]) > 1e-6:
                fill_bad += 1
                out.append(
                    f"  EXIT MISMATCH {t['symbol']} {t['exit_date']}: cached open "
                    f"{xb[0] if xb else None} vs fill {t['exit_fill']}"
                )
        # close path: [entry_fill, close(entry_day), ..., close(exit-1)]
        day = date.fromisoformat(t["entry_date"])
        end_d = date.fromisoformat(t["exit_date"])
        expected = []
        while day < end_d:
            b = cache.bar(t["symbol"], day)
            if b is not None:
                expected.append(b[3])
            day = next_trading_day(day)
        got = t["close_path"][1:]
        if len(got) != len(expected) or any(
            abs(a - b) > 1e-9 for a, b in zip(got, expected, strict=False)
        ):
            path_bad += 1
            out.append(
                f"  CLOSE-PATH MISMATCH {t['symbol']} {t['entry_date']}: "
                f"sim {len(got)} closes vs cache {len(expected)}"
            )
    out.append(
        f"  -> fills: {'ALL MATCH' if fill_bad == 0 else f'{fill_bad} MISMATCHES'}; "
        f"close paths (stop inputs == fill source == bars table): "
        f"{'ALL MATCH' if path_bad == 0 else f'{path_bad} MISMATCHES'}"
    )

    # --- 4. independent exit replay for every trade ---
    out.append("")
    out.append(f"[3] Independent exit replay from cached bars alone, all {len(trades)} trades")
    replay_bad = 0
    for t in trades:
        r = replay_exit(
            cache,
            cfg,
            t["symbol"],
            date.fromisoformat(t["entry_date"]),
            t["entry_fill"],
            window_end,
        )
        if r is None:
            out.append(
                f"  {t['symbol']} {t['entry_date']}: replay reached window end without exit "
                f"(sim: {t['exit_reason']} {t['exit_date']})"
            )
            replay_bad += 1
            continue
        rd, rr, ref = r
        ok = (
            rd.isoformat() == t["exit_date"]
            and rr == t["exit_reason"]
            and (t["exit_reason"] == "delisted" or abs(ref * (1 - side) - t["exit_fill"]) < 1e-6)
        )
        if not ok:
            replay_bad += 1
            out.append(
                f"  REPLAY MISMATCH {t['symbol']} {t['entry_date']}: replay says "
                f"{rr}@{rd} ref {ref:.4f}; sim says {t['exit_reason']}@{t['exit_date']} "
                f"fill {t['exit_fill']:.4f}"
            )
    out.append(
        f"  -> {'ALL EXITS REPRODUCED INDEPENDENTLY' if replay_bad == 0 else f'{replay_bad} MISMATCHES'}"
    )

    # --- 5. adjustment-basis / mid-hold split check across all trades ---
    out.append("")
    out.append("[4] Mid-hold split check (raw/adjusted close ratio at entry vs exit)")
    split_flags = 0
    for t in trades:
        eb = cache.bar(t["symbol"], date.fromisoformat(t["entry_date"]))
        xb = cache.bar(t["symbol"], date.fromisoformat(t["exit_date"]))
        r_in = cache.raw_close(t["symbol"], t["entry_date"])
        r_out = cache.raw_close(t["symbol"], t["exit_date"])
        if not (eb and xb and r_in and r_out):
            out.append(f"  {t['symbol']}: raw series unavailable for ratio check")
            continue
        a, b = r_in / eb[3], r_out / xb[3]
        if abs(a - b) / a > 0.01:
            split_flags += 1
            out.append(
                f"  SPLIT MID-HOLD {t['symbol']}: ratio {a:.4f} -> {b:.4f} "
                "(stops+fills still share the adjusted basis; qty realism only)"
            )
    out.append(
        f"  -> {split_flags} mid-hold splits; stops, fills, and marks all read the single "
        "split-adjusted bars table (one basis by construction, verified numerically in [2])"
    )

    # --- narratives ---
    out.append("")
    out.append("=" * 78)
    out.append("FULL TRADE NARRATIVES (5)")
    out.append(
        f"stop rule: close < peak_close x (1 - {cfg.exit.trailing_stop_pct:.0%}), peak = "
        "highest CLOSE since entry, seeded with the entry fill; signal on close, exit at "
        "NEXT session's open; pre_earnings/max_hold exits also execute at the open"
    )
    out.append("=" * 78)
    events = {(e["symbol"], e["reaction_date"]): e for e in run["screen_events"]}
    for sym, entry_s in NARRATIVE_PICKS:
        t = next((t for t in trades if t["symbol"] == sym and t["entry_date"] == entry_s), None)
        if t is None:
            out.append(f"\n=== {sym} {entry_s}: NOT FOUND in reproduced trades ===")
            continue
        prev_day = add_trading_days(date.fromisoformat(entry_s), -1)
        ev = events.get((sym, prev_day.isoformat()))
        narrative(cache, cfg, t, ev, out)

    verdict_clean = mismatches == 0 and fill_bad == 0 and path_bad == 0 and replay_bad == 0
    out.append("")
    out.append("=" * 78)
    out.append(f"FORENSICS VERDICT: {'CLEAN' if verdict_clean else 'DEFECT FOUND — STOP'}")
    if verdict_clean:
        out.append("  - saved report reproduced row-for-row from identical code+config")
        out.append(
            "  - all entry fills == cached T+1 open x (1 + 15bps); all exit fills == "
            "cached exit-day open x (1 - 15bps)"
        )
        out.append(
            "  - all stop inputs (close paths) == cached closes: stops and fills share "
            "the single split-adjusted bars table"
        )
        out.append("  - all exit dates+reasons reproduced by an independent bar-level replay")
    out.append("=" * 78)

    text = "\n".join(out)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text)
    print(text)
    return 0 if verdict_clean else 1


if __name__ == "__main__":
    sys.exit(main())
