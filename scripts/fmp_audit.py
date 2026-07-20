"""FMP data audit: tier probe + frozen-consensus check. Run BEFORE subscribing.

Usage:
    .venv/bin/python scripts/fmp_audit.py            # needs FMP_API_KEY in .env
    .venv/bin/python scripts/fmp_audit.py --symbols AAPL,TSLA,AMZN

With a FREE key this answers, without spending a dollar:
  1. Which endpoints the free tier can reach, and which return FMP's
     "premium endpoint" error (that error names the wall — the definitive
     per-endpoint tier map the pricing page doesn't publish).
  2. Whether epsEstimated / revenueEstimated look FROZEN at report time on the
     free sandbox symbols (large caps back to 2015):
       - exact-match rate: estimated == actual is the classic backfill red flag
         (real pre-report consensus almost never lands exactly on actuals;
         a few % of rows is noise, tens of % is contamination)
       - lastUpdated vs report date: rows touched long after the report mean
         the record is not immutable (FMP documents lastUpdated as "the date
         this entry was last updated")
       - null-estimate rate: coverage holes that would silently shrink the
         backtest universe
  3. Whether delisted tickers have price bars (survivorship check) — only
     testable on a paid key if delisted names sit outside the sandbox set.

Uses ~25 API calls; the free tier allows 250/day.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv

CALLS = Counter()  # endpoint -> API calls made (printed at exit)

STABLE = "https://financialmodelingprep.com/stable"
V3 = "https://financialmodelingprep.com/api/v3"

DEFAULT_SYMBOLS = ["AAPL", "TSLA", "AMZN", "MSFT", "NVDA", "GOOGL", "META", "NFLX"]

PROBES: list[tuple[str, str, dict]] = [
    (
        "earnings-calendar (window)",
        f"{STABLE}/earnings-calendar",
        {"from": "2024-01-02", "to": "2024-02-15", "includeReportTimes": "true"},
    ),
    (
        "earnings (per-symbol history)",
        f"{STABLE}/earnings",
        {"symbol": "AAPL", "limit": 60, "includeReportTimes": "true"},
    ),
    (
        "analyst-estimates quarterly",
        f"{STABLE}/analyst-estimates",
        {"symbol": "AAPL", "period": "quarter", "limit": 10},
    ),
    (
        "analyst-estimates annual",
        f"{STABLE}/analyst-estimates",
        {"symbol": "AAPL", "period": "annual", "limit": 5},
    ),
    ("delisted-companies", f"{STABLE}/delisted-companies", {"page": 0, "limit": 10}),
    (
        "historical-price-eod full",
        f"{STABLE}/historical-price-eod/full",
        {"symbol": "AAPL", "from": "2015-01-01", "to": "2015-03-01"},
    ),
    ("press-releases", f"{STABLE}/news/press-releases", {"symbols": "AAPL", "limit": 5}),
    (
        "earning-call-transcript",
        f"{STABLE}/earning-call-transcript",
        {"symbol": "AAPL", "year": 2024, "quarter": 1},
    ),
    ("v3 earnings-surprises (legacy)", f"{V3}/earnings-surprises/AAPL", {}),
]


def call(client: httpx.Client, url: str, params: dict, key: str):
    CALLS[url.rsplit("/", 1)[-1]] += 1
    params = {**params, "apikey": key}
    try:
        resp = client.get(url, params=params)
    except httpx.TransportError as exc:
        return "TRANSPORT-ERROR", str(exc)
    if resp.status_code in (402, 403):
        return "LOCKED", _err(resp)
    if resp.status_code == 429:
        return "RATE-LIMITED", _err(resp)
    if resp.status_code != 200:
        return f"HTTP-{resp.status_code}", _err(resp)
    data = resp.json()
    if isinstance(data, dict) and "Error Message" in data:
        msg = data["Error Message"]
        if any(w in msg.lower() for w in ("exclusive", "premium", "upgrade", "special")):
            return "LOCKED", msg
        return "ERROR", msg
    return "OK", data


def _err(resp: httpx.Response) -> str:
    try:
        return json.dumps(resp.json())[:200]
    except Exception:
        return resp.text[:200]


# Contemporaneous consensus from press coverage at the time (CNBC/TechCrunch/
# Zacks), pinned by the user. MSFT/NVDA figures are adjusted-EPS basis; the
# comparison below maps reference consensus into FMP's basis via the actual-EPS
# ratio, which neutralizes splits and proportional basis differences.
PINNED = [
    {
        "symbol": "AMZN",
        "date": "2015-04-23",
        "label": "AMZN Q1'15",
        "eps_cons": -0.13,
        "rev_cons": 22.39e9,
        "eps_act": -0.12,
        "rev_act": 22.72e9,
    },
    {
        "symbol": "MSFT",
        "date": "2016-10-20",
        "label": "MSFT FY17Q1 (adj basis)",
        "eps_cons": 0.68,
        "rev_cons": 21.71e9,
        "eps_act": 0.76,
        "rev_act": 22.33e9,
    },
    {
        "symbol": "NVDA",
        "date": "2017-11-09",
        "label": "NVDA FY18Q3 (~adj)",
        "eps_cons": 0.92,
        "rev_cons": None,
        "eps_act": 1.33,
        "rev_act": 2.64e9,
    },
    {
        "symbol": "META",
        "date": "2018-07-25",
        "label": "FB Q2'18 (rev MISS - decisive)",
        "eps_cons": 1.72,
        "rev_cons": 13.36e9,
        "eps_act": 1.74,
        "rev_act": 13.23e9,
    },
    {
        "symbol": "AAPL",
        "date": "2018-11-01",
        "label": "AAPL FY18Q4",
        "eps_cons": 2.79,
        "rev_cons": 61.49e9,
        "eps_act": 2.91,
        "rev_act": 62.90e9,
    },
    {
        "symbol": "NVDA",
        "date": "2021-11-17",
        "label": "NVDA FY22Q3 (~adj)",
        "eps_cons": 1.11,
        "rev_cons": 6.8e9,
        "eps_act": 1.17,
        "rev_act": 7.1e9,
    },
]


def _nearest(est: float, cons: float, act: float) -> tuple[str, float]:
    """Classify estimate as sitting at consensus vs at actual.

    Returns (verdict, t) where t is the position of the estimate on the
    actual->consensus axis: t~1 means at consensus (frozen), t~0 at actual
    (backfilled)."""
    if cons == act:
        return "INDISTINGUISHABLE", float("nan")
    t = (est - act) / (cons - act)
    if abs(est - act) < 1e-12:
        return "== ACTUAL (backfill)", t
    if abs(est - cons) <= abs(est - act):
        return "near CONSENSUS (frozen)", t
    return "near ACTUAL (backfill?)", t


def pinned_spot_check(client: httpx.Client, key: str) -> None:
    print("\n== 2b. Pinned spot-checks vs contemporaneous consensus " + "=" * 13)
    cache: dict[str, list] = {}
    for ev in PINNED:
        sym = ev["symbol"]
        if sym not in cache:
            status, data = call(
                client,
                f"{STABLE}/earnings",
                {"symbol": sym, "limit": 200, "includeReportTimes": "true"},
                key,
            )
            cache[sym] = data if status == "OK" else []
            if status != "OK":
                print(f"  {ev['label']:32s} FETCH {status}: {str(data)[:100]}")
            time.sleep(0.35)
        target = date.fromisoformat(ev["date"])
        row = None
        for r in cache[sym]:
            if not r.get("date"):
                continue
            delta = abs((date.fromisoformat(r["date"][:10]) - target).days)
            if delta <= 2:
                row = r
                break
        print(f"  --- {ev['label']}  ({sym} {ev['date']})")
        if row is None:
            print("      NO ROW within +/-2 days — coverage gap")
            continue
        print(
            f"      FMP row: date={row.get('date')} epsEst={row.get('epsEstimated')} "
            f"epsAct={row.get('epsActual')} revEst={row.get('revenueEstimated')} "
            f"revAct={row.get('revenueActual')} lastUpdated={row.get('lastUpdated')}"
        )
        eps_est, eps_act_fmp = row.get("epsEstimated"), row.get("epsActual")
        if eps_est is None or eps_act_fmp in (None, 0):
            print("      EPS: estimate or actual missing -> coverage gap")
        else:
            basis = eps_act_fmp / ev["eps_act"]  # split/basis factor ref -> FMP
            cons_fmp = ev["eps_cons"] * basis
            verdict, t = _nearest(eps_est, cons_fmp, eps_act_fmp)
            print(
                f"      EPS: basis x{basis:.4g}; ref consensus in FMP basis = "
                f"{cons_fmp:.4f}; estimate {eps_est} -> {verdict} (t={t:.2f})"
            )
        rev_est, rev_act_fmp = row.get("revenueEstimated"), row.get("revenueActual")
        if ev["rev_cons"] is None:
            print("      REV: no contemporaneous consensus pinned (count only)")
        elif rev_est is None or rev_act_fmp in (None, 0):
            print("      REV: estimate or actual missing -> coverage gap")
        else:
            basis = rev_act_fmp / ev["rev_act"]
            cons_fmp = ev["rev_cons"] * basis
            verdict, t = _nearest(rev_est, cons_fmp, rev_act_fmp)
            print(
                f"      REV: ref consensus in FMP basis = {cons_fmp / 1e9:.2f}B; "
                f"estimate {rev_est / 1e9:.2f}B -> {verdict} (t={t:.2f})"
            )
            if ev["symbol"] == "META":
                above = rev_est > rev_act_fmp
                print(
                    "      DECISIVE: revenue consensus must sit ABOVE actual "
                    f"(it was a miss) -> estimate {'ABOVE actual: PASS' if above else 'AT/BELOW actual: CONTAMINATION'}"
                )


def tier_probe(client: httpx.Client, key: str) -> None:
    print("\n== 1. Endpoint / tier probe " + "=" * 40)
    for name, url, params in PROBES:
        status, payload = call(client, url, params, key)
        note = ""
        if status == "OK":
            n = len(payload) if isinstance(payload, list) else 1
            note = f"{n} rows"
            if isinstance(payload, list) and payload:
                note += " | fields: " + ", ".join(sorted(payload[0].keys())[:10])
        else:
            note = str(payload)[:160]
        print(f"  {name:32s} {status:14s} {note}")
        time.sleep(0.35)


def freeze_audit(client: httpx.Client, key: str, symbols: list[str], since: date) -> None:
    print("\n== 2. Frozen-consensus audit (earnings history) " + "=" * 20)
    print(f"  symbols: {', '.join(symbols)}   window: {since} ->")
    rows_all: list[dict] = []
    for sym in symbols:
        status, data = call(
            client,
            f"{STABLE}/earnings",
            {"symbol": sym, "limit": 100, "includeReportTimes": "true"},
            key,
        )
        if status == "LOCKED":
            # Free tier caps limit at 5: recent rows only, still worth auditing.
            status, data = call(
                client,
                f"{STABLE}/earnings",
                {"symbol": sym, "limit": 5, "includeReportTimes": "true"},
                key,
            )
            if status == "OK":
                print(f"  {sym:6s} free-tier cap: recent 5 rows only")
        if status != "OK":
            print(f"  {sym:6s} {status}: {str(data)[:120]}")
            continue
        past = [
            r
            for r in data
            if r.get("date")
            and r["date"] >= since.isoformat()
            and r["date"] < date.today().isoformat()
            and r.get("epsActual") is not None
        ]
        rows_all.extend(past)
        print(f"  {sym:6s} {len(past)} reported events since {since}")
        time.sleep(0.35)
    if not rows_all:
        print("  No rows — nothing to audit at this tier.")
        return

    def rate(pred) -> str:
        hits = sum(1 for r in rows_all if pred(r))
        return f"{hits}/{len(rows_all)} = {hits / len(rows_all):.1%}"

    exact_eps = rate(
        lambda r: r.get("epsEstimated") is not None and r["epsEstimated"] == r["epsActual"]
    )
    exact_rev = rate(
        lambda r: (
            r.get("revenueEstimated") is not None
            and r.get("revenueActual") is not None
            and r["revenueEstimated"] == r["revenueActual"]
        )
    )
    null_eps = rate(lambda r: r.get("epsEstimated") is None)
    null_rev = rate(lambda r: r.get("revenueEstimated") is None)

    def updated_after(r, days: int) -> bool:
        lu = r.get("lastUpdated")
        if not lu:
            return False
        report = datetime.fromisoformat(r["date"]).date()
        updated = datetime.fromisoformat(lu[:10]).date()
        return updated > report + timedelta(days=days)

    late3 = rate(lambda r: updated_after(r, 3))
    late90 = rate(lambda r: updated_after(r, 90))

    print("\n  RED-FLAG METRICS (see script docstring for thresholds):")
    print(f"    epsEstimated == epsActual exactly:      {exact_eps}")
    print(f"    revenueEstimated == revenueActual:      {exact_rev}")
    print(f"    epsEstimated missing:                   {null_eps}")
    print(f"    revenueEstimated missing:               {null_rev}")
    print(f"    row lastUpdated > report + 3 days:      {late3}")
    print(f"    row lastUpdated > report + 90 days:     {late90}")

    by_year = Counter(r["date"][:4] for r in rows_all)
    print("  events by year:", dict(sorted(by_year.items())))
    print("\n  Spot-check these against contemporaneous press consensus by hand:")
    for r in rows_all[:6]:
        print(
            f"    {r.get('symbol'):6s} {r.get('date')}  epsEst={r.get('epsEstimated')} "
            f"epsAct={r.get('epsActual')}  revEst={r.get('revenueEstimated')} "
            f"revAct={r.get('revenueActual')}  lastUpdated={r.get('lastUpdated')}"
        )


def delisted_bars_check(client: httpx.Client, key: str) -> None:
    print("\n== 3. Delisted-ticker bar coverage " + "=" * 33)
    status, data = call(client, f"{STABLE}/delisted-companies", {"page": 0, "limit": 5}, key)
    if status != "OK":
        print(f"  delisted-companies: {status}: {str(data)[:140]}")
        return
    for row in data[:3]:
        sym = row.get("symbol")
        delisted = row.get("delistedDate")
        status2, bars = call(
            client,
            f"{STABLE}/historical-price-eod/full",
            {"symbol": sym, "from": "2015-01-01"},
            key,
        )
        n = len(bars) if status2 == "OK" and isinstance(bars, list) else 0
        print(f"  {sym:8s} delisted {delisted}: {status2}, {n} bars")
        time.sleep(0.35)


# Section 3 of docs/data_audit_spec.md — user-pinned delisted small/mid caps.
# `fingerprint` = (date, expected close range) on FMP's SPLIT-ADJUSTED basis, used
# to detect symbol reuse (a successor company's history silently replacing the
# dead company's). RAD's range is the real ~$7.6 Jan-2015 price x20 for its 2019
# 1-for-20 reverse split; the others had no splits in the window.
DELISTED_PINS = [
    {
        "symbol": "BBBY",
        "company": "Bed Bath & Beyond",
        "delisted": "2023-05",
        "fingerprint": ("2015-06-01", 55.0, 95.0),
        "otc": "BBBYQ",
    },
    {
        "symbol": "PRTY",
        "company": "Party City",
        "delisted": "2023-01",
        "fingerprint": ("2015-06-01", 13.0, 25.0),
        "otc": "PRTYQ",
    },
    {
        "symbol": "RAD",
        "company": "Rite Aid",
        "delisted": "2023-10",
        "fingerprint": ("2015-06-01", 120.0, 200.0),
        "otc": "RADCQ",
    },
    {
        "symbol": "TUP",
        "company": "Tupperware",
        "delisted": "2024-10",
        "fingerprint": ("2015-06-01", 45.0, 80.0),
        "otc": "TUPBQ",
    },
    {
        "symbol": "BIG",
        "company": "Big Lots",
        "delisted": "2024-09",
        "fingerprint": ("2015-06-01", 32.0, 55.0),
        "otc": "BIGGQ",
    },
]

BUCKETS = [(3e8, 1e9, "300M-1B"), (1e9, 3e9, "1-3B"), (3e9, 1e10, "3-10B")]


def _bucket(mcap: float) -> str | None:
    for lo, hi, label in BUCKETS:
        if lo <= mcap < hi:
            return label
    return None


def fetch_delisted_list(client: httpx.Client, key: str) -> list[dict]:
    rows: list[dict] = []
    for page in range(120):
        status, data = call(
            client, f"{STABLE}/delisted-companies", {"page": page, "limit": 100}, key
        )
        if status != "OK" or not isinstance(data, list) or not data:
            break
        rows.extend(data)
        time.sleep(0.1)
    return rows


def delisted_list_characterization(delisted: list[dict]) -> None:
    print("\n== 4. delisted-companies list characterization " + "=" * 21)
    dates = sorted(r["delistedDate"] for r in delisted if r.get("delistedDate"))
    print(f"  total rows reachable: {len(delisted)}")
    if dates:
        print(f"  delistedDate range:   {dates[0]} .. {dates[-1]}")
        by_year = Counter(d[:4] for d in dates)
        print(f"  by year: {dict(sorted(by_year.items()))}")
    print(
        "  NOTE: if the range starts after 2015, pre-range delistings are NOT\n"
        "  enumerable at this tier — the early backtest universe cannot be built\n"
        "  survivorship-free from this list alone."
    )


def delisted_pins_audit(client: httpx.Client, key: str, delisted: list[dict]) -> None:
    print("\n== 3. Pinned DELISTED small/mid-cap spot-checks " + "=" * 20)
    listed = {r.get("symbol"): r.get("delistedDate") for r in delisted}
    for pin in DELISTED_PINS:
        sym = pin["symbol"]
        print(f"  --- {sym} ({pin['company']}, delisted ~{pin['delisted']})")

        status, prof = call(client, f"{STABLE}/profile", {"symbol": sym}, key)
        if status == "OK" and prof:
            p = prof[0]
            print(
                f"      profile: '{p.get('companyName')}' active={p.get('isActivelyTrading')} "
                f"cik={p.get('cik')}"
            )

        status, bars = call(
            client,
            f"{STABLE}/historical-price-eod/full",
            {"symbol": sym, "from": "2015-01-01"},
            key,
        )
        reuse = zombie = None
        if status == "OK" and isinstance(bars, list) and bars:
            srt = sorted(bars, key=lambda b: b["date"])
            first, last = srt[0], srt[-1]
            print(
                f"      bars: {first['date']} (close {first['close']}) .. "
                f"{last['date']} (close {last['close']}), n={len(srt)}"
            )
            fp_date, lo, hi = pin["fingerprint"]
            fp = next((b for b in srt if b["date"] >= fp_date), None)
            if fp:
                reuse = not (lo <= fp["close"] <= hi)
                print(
                    f"      identity fingerprint {fp['date']}: close {fp['close']} "
                    f"(expected {lo}-{hi} adj) -> "
                    + (
                        "MISMATCH: history belongs to ANOTHER company (symbol reuse)"
                        if reuse
                        else "matches"
                    )
                )
            cutoff = f"{pin['delisted'][:4]}-12-31"
            tail = [b for b in srt if b["date"] > cutoff]
            zombie = len(tail) > 25
            print(
                f"      bars after {pin['delisted'][:4]} year-end: {len(tail)} -> "
                + ("ZOMBIE/continued prints" if zombie else "series stops (ok)")
            )
        else:
            print(f"      bars: {status} {str(bars)[:100]}")

        status, earn = call(client, f"{STABLE}/earnings", {"symbol": sym, "limit": 200}, key)
        if status == "OK" and isinstance(earn, list):
            rep = [r for r in earn if r.get("epsActual") is not None and r["date"] >= "2015-01-01"]
            n_eps = sum(1 for r in rep if r.get("epsEstimated") is not None)
            n_rev = sum(1 for r in rep if r.get("revenueEstimated") is not None)
            dates_ = sorted(r["date"] for r in rep)
            rng = f"{dates_[0]}..{dates_[-1]}" if dates_ else "-"
            print(
                f"      earnings since 2015: {len(rep)} events ({rng}); "
                f"epsEstimated {n_eps}/{len(rep)}, revenueEstimated {n_rev}/{len(rep)}"
            )
        print(f"      delisted-companies entry: {listed.get(sym, 'NOT LISTED')}")

        status, obars = call(
            client,
            f"{STABLE}/historical-price-eod/full",
            {"symbol": pin["otc"], "from": "2015-01-01"},
            key,
        )
        if status == "OK" and isinstance(obars, list) and obars:
            ds = sorted(b["date"] for b in obars)
            print(f"      OTC successor {pin['otc']}: bars {ds[0]}..{ds[-1]} n={len(obars)}")
        else:
            print(f"      OTC successor {pin['otc']}: no bars")
        time.sleep(0.1)


def null_rate_table(
    client: httpx.Client,
    key: str,
    delisted: list[dict],
    n_active: int = 300,
    n_delisted: int = 150,
) -> None:
    print("\n== 5. Revenue/EPS null-rate + exact-match table, year x cap bucket " + "=" * 5)
    print(
        "  METHOD: seeded random sample of symbols (active US 300M-10B screener +\n"
        "  delisted list), full per-symbol earnings history, bucketed by FMP daily\n"
        "  market cap as of the day BEFORE each report. LIMITATION: the delisted\n"
        "  list only reaches back ~4 years, so early-year cells over-represent\n"
        "  survivors; treat early small-cap cells as best-available, not unbiased."
    )
    status, screener = call(
        client,
        f"{STABLE}/company-screener",
        {
            "marketCapMoreThan": int(3e8),
            "marketCapLowerThan": int(1e10),
            "exchange": "NASDAQ,NYSE,AMEX",
            "isEtf": "false",
            "isFund": "false",
            "limit": 3000,
        },
        key,
    )
    active_syms = (
        [r["symbol"] for r in screener if r.get("symbol") and "." not in r["symbol"]]
        if status == "OK" and isinstance(screener, list)
        else []
    )
    delisted_syms = [r["symbol"] for r in delisted if r.get("symbol") and "." not in r["symbol"]]
    rng = random.Random(42)
    sample = rng.sample(active_syms, min(n_active, len(active_syms))) + rng.sample(
        delisted_syms, min(n_delisted, len(delisted_syms))
    )
    print(
        f"  sample: {len(sample)} symbols ({min(n_active, len(active_syms))} active, "
        f"{min(n_delisted, len(delisted_syms))} delisted); seed=42"
    )

    cells: dict[tuple[str, str], Counter] = defaultdict(Counter)
    dup_events = 0
    total_events = 0
    no_mcap = 0
    for i, sym in enumerate(sample):
        if i and i % 50 == 0:
            print(f"    ... {i}/{len(sample)} symbols, {total_events} events bucketed")
        status, earn = call(client, f"{STABLE}/earnings", {"symbol": sym, "limit": 150}, key)
        if status != "OK" or not isinstance(earn, list):
            continue
        rep = [
            r
            for r in earn
            if r.get("epsActual") is not None
            and r.get("date")
            and "2015-01-01" <= r["date"] < date.today().isoformat()
        ]
        if not rep:
            continue
        status, mrows = call(
            client,
            f"{STABLE}/historical-market-capitalization",
            {"symbol": sym, "from": "2014-12-01", "to": date.today().isoformat(), "limit": 5000},
            key,
        )
        if status != "OK" or not isinstance(mrows, list) or not mrows:
            no_mcap += len(rep)
            continue
        mdates = sorted((r["date"], r["marketCap"]) for r in mrows if r.get("marketCap"))
        keys = [d for d, _ in mdates]
        seen: list[tuple[str, float]] = []
        for r in sorted(rep, key=lambda x: x["date"]):
            idx = bisect_left(keys, r["date"]) - 1  # strictly before report date
            if idx < 0:
                no_mcap += 1
                continue
            mcap = mdates[idx][1]
            bucket = _bucket(mcap)
            if bucket is None:
                continue
            if any(
                abs((date.fromisoformat(r["date"]) - date.fromisoformat(d0)).days) <= 7
                and r["epsActual"] == a0
                for d0, a0 in seen
            ):
                dup_events += 1
            seen.append((r["date"], r["epsActual"]))
            cell = cells[(r["date"][:4], bucket)]
            cell["n"] += 1
            total_events += 1
            if r.get("epsEstimated") is None:
                cell["eps_null"] += 1
            elif r["epsEstimated"] == r["epsActual"]:
                cell["eps_exact"] += 1
            if r.get("revenueEstimated") is None:
                cell["rev_null"] += 1
            elif r.get("revenueActual") is not None and r["revenueEstimated"] == r["revenueActual"]:
                cell["rev_exact"] += 1
        time.sleep(0.05)

    print(
        f"\n  {total_events} in-bucket events; {no_mcap} skipped (no mcap); "
        f"{dup_events} duplicate-row events (same actual within 7 days)"
    )
    print(
        f"\n  {'YEAR':5s} {'BUCKET':8s} {'N':>6s} {'revNull%':>9s} {'epsNull%':>9s} "
        f"{'epsExact%':>10s} {'revExact%':>10s}"
    )
    years = sorted({y for y, _ in cells})
    agg: dict[str, Counter] = defaultdict(Counter)
    for y in years:
        for _, _, label in BUCKETS:
            c = cells.get((y, label))
            if not c:
                continue
            n = c["n"]
            print(
                f"  {y:5s} {label:8s} {n:6d} {c['rev_null'] / n:9.1%} {c['eps_null'] / n:9.1%} "
                f"{c['eps_exact'] / n:10.1%} {c['rev_exact'] / n:10.1%}"
            )
            agg[label].update(c)
    print("  " + "-" * 62)
    for _, _, label in BUCKETS:
        c = agg[label]
        n = c["n"] or 1
        print(
            f"  ALL   {label:8s} {c['n']:6d} {c['rev_null'] / n:9.1%} {c['eps_null'] / n:9.1%} "
            f"{c['eps_exact'] / n:10.1%} {c['rev_exact'] / n:10.1%}"
        )
    tot = Counter()
    for c in agg.values():
        tot.update(c)
    n = tot["n"] or 1
    print(
        f"\n  DECISION INPUTS: epsExact overall {tot['eps_exact'] / n:.1%} "
        f"(rule: >40% suspicious, >60% FAIL); revExact overall {tot['rev_exact'] / n:.1%} "
        f"(rule: full-precision matches should essentially never occur)"
    )


def adjustment_basis_check(client: httpx.Client, key: str) -> None:
    print("\n== 6. Price adjustment basis fingerprint " + "=" * 27)
    status, bars = call(
        client,
        f"{STABLE}/historical-price-eod/full",
        {"symbol": "AAPL", "from": "2015-01-02", "to": "2015-01-05"},
        key,
    )
    if status == "OK" and bars:
        c0 = sorted(bars, key=lambda b: b["date"])[0]["close"]
        print(
            f"  AAPL 2015-01-02 close={c0}; raw traded 109.33; split-only adj 27.33 "
            f"(4:1 in 2020); split+dividend adj ~24.6"
        )
        if abs(c0 - 27.33) < 0.8:
            print(
                "  -> series is SPLIT-adjusted, dividends NOT baked in (total return "
                "needs separate dividend data; price signals are consistent)"
            )
        elif abs(c0 - 24.6) < 0.8:
            print("  -> series is TOTAL-RETURN adjusted (dividends baked in)")
        else:
            print("  -> UNRECOGNIZED basis — investigate before trusting returns")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    parser.add_argument("--since", default="2015-01-01")
    parser.add_argument(
        "--skip-deep",
        action="store_true",
        help="skip paid-tier sections 3-6 (delisted pins, list, null-rate table, basis)",
    )
    args = parser.parse_args()

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    key = os.environ.get("FMP_API_KEY", "")
    if not key:
        print(
            "FMP_API_KEY is not set (create a free key at financialmodelingprep.com, "
            "put it in .env)."
        )
        return 1
    with httpx.Client(timeout=60) as client:
        tier_probe(client, key)
        freeze_audit(client, key, args.symbols.split(","), date.fromisoformat(args.since))
        pinned_spot_check(client, key)
        if not args.skip_deep:
            delisted = fetch_delisted_list(client, key)
            delisted_pins_audit(client, key, delisted)
            delisted_list_characterization(delisted)
            null_rate_table(client, key, delisted)
            adjustment_basis_check(client, key)
        else:
            delisted_bars_check(client, key)
    print(f"\nAPI calls used: {sum(CALLS.values())} total, by endpoint: {dict(CALLS)}")
    print("Done. Apply the decision rules in docs/data_audit_spec.md for the verdict.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
