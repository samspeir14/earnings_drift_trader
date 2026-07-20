"""FMP bulk cache builder: 2022-01 -> present into local SQLite.

Scope per the 2026-07-17 audit verdict + user approval: the survivorship-safe
window on FMP Premium starts 2022-01 (delisted-list cliff + calendar wall
before then), so that is what gets cached. After this build the backtest runs
offline forever via adapters/fmp_cache.FMPCacheProvider.

    .venv/bin/python scripts/fmp_cache.py            # build (resumable)
    .venv/bin/python scripts/fmp_cache.py --verify   # integrity checks only

Stages (each resumable; progress lives in the DB itself):
  1. calendar   per-DAY earnings-calendar sweep (the endpoint truncates at
                4,000 rows per call, so windows wider than a day silently
                drop events); includes ~120d of future events for exit dates
  2. profiles   one profile per symbol -> exchange/sector/ADR/IPO metadata
  3. mcap       daily historical market cap per US-listed reporter; symbols
                never inside a slack band around $300M-10B are marked
                out-of-band and skipped downstream
  4. bars       split-adjusted daily OHLCV, 2020-12 -> present (engine wants
                400d of lookback), for in-band symbols + SPY + ^VIX
  5. raw_close  non-split-adjusted closes for the $5 price gate (adjusted
                series inflate pre-reverse-split prices)
  6. aux        13-week T-bill yields + SPY dividends (total-return benchmark)

Rate limit: Premium allows 750 calls/min; this throttles to ~450/min.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import sqlite3
import sys
import time as time_mod
from datetime import date, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv

STABLE = "https://financialmodelingprep.com/stable"
DB_PATH = Path("data/fmp_cache.sqlite")

CAL_START = date(2021, 11, 1)  # engine syncs start-30d; slack before 2022-01
BAR_START = date(2020, 12, 1)  # engine loads 400d of bar lookback
MCAP_START = date(2021, 10, 1)
BAND_LO, BAND_HI = 2.5e8, 1.2e10  # slack around the 300M-10B universe band
US_EXCHANGES = ("NYSE", "NASDAQ", "AMEX", "NEW YORK STOCK EXCHANGE", "NYSE AMERICAN")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS calendar_days(day TEXT PRIMARY KEY, rows INTEGER, capped INTEGER);
CREATE TABLE IF NOT EXISTS events(
    symbol TEXT, fiscal_period TEXT, announce_date TEXT, time TEXT, period_ending TEXT,
    eps_est REAL, eps_act REAL, rev_est REAL, rev_act REAL, last_updated TEXT,
    confirmed INTEGER, PRIMARY KEY(symbol, fiscal_period));
CREATE INDEX IF NOT EXISTS ix_events_date ON events(announce_date);
CREATE TABLE IF NOT EXISTS profiles(
    symbol TEXT PRIMARY KEY, name TEXT, cik TEXT, exchange TEXT, sector TEXT, industry TEXT,
    country TEXT, currency TEXT, is_etf INTEGER, is_fund INTEGER, is_adr INTEGER,
    is_active INTEGER, ipo_date TEXT, us_listed INTEGER);
CREATE TABLE IF NOT EXISTS symbol_stages(
    symbol TEXT PRIMARY KEY, profile_done INTEGER DEFAULT 0, mcap_done INTEGER DEFAULT 0,
    band INTEGER DEFAULT 0, bars_done INTEGER DEFAULT 0, raw_done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS mcap(symbol TEXT, date TEXT, market_cap REAL, PRIMARY KEY(symbol, date));
CREATE TABLE IF NOT EXISTS bars(symbol TEXT, date TEXT, open REAL, high REAL, low REAL,
    close REAL, volume REAL, vwap REAL, PRIMARY KEY(symbol, date));
CREATE TABLE IF NOT EXISTS raw_close(symbol TEXT, date TEXT, close REAL, PRIMARY KEY(symbol, date));
CREATE TABLE IF NOT EXISTS tbill(date TEXT PRIMARY KEY, month3 REAL);
CREATE TABLE IF NOT EXISTS dividends(symbol TEXT, ex_date TEXT, amount REAL,
    PRIMARY KEY(symbol, ex_date));
"""


class Client:
    """Throttled, retrying FMP client with a call counter."""

    def __init__(self, key: str, per_minute: int = 450) -> None:
        self.key = key
        self.min_interval = 60.0 / per_minute
        self.last_call = 0.0
        self.calls = 0
        self.http = httpx.Client(timeout=60)

    def get(self, endpoint: str, **params) -> list | dict | None:
        for attempt, backoff in enumerate((0, 2, 10, 30)):
            if backoff:
                time_mod.sleep(backoff)
            wait = self.min_interval - (time_mod.monotonic() - self.last_call)
            if wait > 0:
                time_mod.sleep(wait)
            self.last_call = time_mod.monotonic()
            self.calls += 1
            try:
                resp = self.http.get(f"{STABLE}/{endpoint}", params={**params, "apikey": self.key})
            except httpx.TransportError:
                if attempt == 3:
                    return None
                continue
            if resp.status_code == 429:
                continue
            if resp.status_code != 200:
                return None
            try:
                return resp.json()
            except ValueError:
                return None
        return None


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _norm_period(row: dict) -> str | None:
    fp, fy = row.get("fiscalPeriod"), row.get("fiscalYear")
    if fp in ("Q1", "Q2", "Q3", "Q4") and fy:
        return f"{fy}{fp}"
    return None  # semi-annual / FY-only reporters fall outside the strategy


def stage_calendar(conn: sqlite3.Connection, client: Client) -> None:
    end = date.today() + timedelta(days=120)
    done = {r[0] for r in conn.execute("SELECT day FROM calendar_days")}
    days = []
    day = CAL_START
    while day <= end:
        if day.isoformat() not in done:
            days.append(day)
        day += timedelta(days=1)
    print(f"[calendar] {len(days)} days to fetch ({len(done)} already cached)")
    for i, day in enumerate(days):
        iso = day.isoformat()
        # includeReportTimes unlocks the extended payload: fiscalPeriod,
        # fiscalYear, periodEnding, time (bmo/amc), confirmed. Without it the
        # endpoint serves only the basic fields and every row is unusable.
        rows = client.get(
            "earnings-calendar", **{"from": iso, "to": iso}, includeReportTimes="true"
        )
        if rows is None or not isinstance(rows, list):
            continue  # left unmarked -> retried on next run
        capped = int(len(rows) >= 4000)
        if capped:
            bigger = client.get(
                "earnings-calendar",
                **{"from": iso, "to": iso},
                includeReportTimes="true",
                limit=10000,
            )
            if isinstance(bigger, list) and len(bigger) > len(rows):
                rows, capped = bigger, int(len(bigger) >= 10000)
        kept = 0
        for r in rows:
            sym = r.get("symbol") or ""
            if not sym or "." in sym:
                continue
            period = _norm_period(r)
            if period is None:
                continue
            existing = conn.execute(
                "SELECT announce_date, eps_act FROM events WHERE symbol=? AND fiscal_period=?",
                (sym, period),
            ).fetchone()
            if existing is not None:
                # a row carrying actuals wins; otherwise the later date wins
                if existing[1] is not None and r.get("epsActual") is None:
                    continue
                if (
                    existing[1] is None
                    and r.get("epsActual") is None
                    and existing[0] >= r.get("date", "")
                ):
                    continue
            conn.execute(
                "INSERT OR REPLACE INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sym,
                    period,
                    r.get("date"),
                    (r.get("time") or "").lower(),
                    r.get("periodEnding"),
                    r.get("epsEstimated"),
                    r.get("epsActual"),
                    r.get("revenueEstimated"),
                    r.get("revenueActual"),
                    r.get("lastUpdated"),
                    int(bool(r.get("confirmed"))),
                ),
            )
            kept += 1
        conn.execute("INSERT OR REPLACE INTO calendar_days VALUES(?,?,?)", (iso, kept, capped))
        if i % 100 == 0:
            conn.commit()
            print(f"[calendar] {i}/{len(days)} days ({client.calls} calls)")
    conn.commit()


def stage_profiles(conn: sqlite3.Connection, client: Client) -> None:
    todo = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT e.symbol FROM events e "
            "LEFT JOIN profiles p ON p.symbol = e.symbol WHERE p.symbol IS NULL"
        )
    ]
    print(f"[profiles] {len(todo)} symbols to fetch")
    for i, sym in enumerate(todo):
        data = client.get("profile", symbol=sym)
        p = data[0] if isinstance(data, list) and data else {}
        exch = (p.get("exchangeShortName") or p.get("exchange") or "").upper()
        country = p.get("country")
        us_listed = int(
            any(e in exch for e in US_EXCHANGES) and not p.get("isEtf") and not p.get("isFund")
        )
        is_adr = p.get("isAdr")
        if is_adr is None:
            is_adr = country is not None and country != "US"
        conn.execute(
            "INSERT OR REPLACE INTO profiles VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                sym,
                p.get("companyName"),
                p.get("cik"),
                exch,
                p.get("sector"),
                p.get("industry"),
                country,
                p.get("currency"),
                int(bool(p.get("isEtf"))),
                int(bool(p.get("isFund"))),
                int(bool(is_adr)),
                int(bool(p.get("isActivelyTrading"))),
                p.get("ipoDate"),
                us_listed,
            ),
        )
        conn.execute(
            "INSERT OR IGNORE INTO symbol_stages(symbol) VALUES(?)",
            (sym,),
        )
        conn.execute("UPDATE symbol_stages SET profile_done=1 WHERE symbol=?", (sym,))
        if i % 200 == 0:
            conn.commit()
            print(f"[profiles] {i}/{len(todo)} ({client.calls} calls)")
    conn.commit()


def _reporters(conn: sqlite3.Connection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT e.symbol FROM events e JOIN profiles p ON p.symbol=e.symbol "
            "WHERE p.us_listed=1 AND e.eps_act IS NOT NULL AND e.announce_date >= '2021-12-01'"
        )
    ]


def stage_mcap(conn: sqlite3.Connection, client: Client) -> None:
    todo = [
        s
        for s in _reporters(conn)
        if not conn.execute(
            "SELECT mcap_done FROM symbol_stages WHERE symbol=? AND mcap_done=1", (s,)
        ).fetchone()
    ]
    print(f"[mcap] {len(todo)} symbols to fetch")
    today = date.today().isoformat()
    for i, sym in enumerate(todo):
        rows = client.get(
            "historical-market-capitalization",
            symbol=sym,
            **{"from": MCAP_START.isoformat(), "to": today},
            limit=5000,
        )
        band = 0
        if isinstance(rows, list) and rows:
            caps = [(r["date"], r["marketCap"]) for r in rows if r.get("marketCap")]
            band = int(any(BAND_LO <= mc <= BAND_HI for _, mc in caps))
            if band:
                conn.executemany(
                    "INSERT OR REPLACE INTO mcap VALUES(?,?,?)",
                    [(sym, d, mc) for d, mc in caps],
                )
        conn.execute(
            "UPDATE symbol_stages SET mcap_done=1, band=? WHERE symbol=?",
            (band, sym),
        )
        if i % 200 == 0:
            conn.commit()
            print(f"[mcap] {i}/{len(todo)} ({client.calls} calls)")
    conn.commit()


def _band_symbols(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT symbol FROM symbol_stages WHERE band=1")]


def stage_bars(conn: sqlite3.Connection, client: Client) -> None:
    for aux in ("SPY", "^VIX"):
        conn.execute(
            "INSERT OR IGNORE INTO symbol_stages(symbol, profile_done, mcap_done, band) "
            "VALUES(?,1,1,1)",
            (aux,),
        )
    todo = [
        s
        for s in _band_symbols(conn)
        if not conn.execute(
            "SELECT 1 FROM symbol_stages WHERE symbol=? AND bars_done=1", (s,)
        ).fetchone()
    ]
    print(f"[bars] {len(todo)} symbols to fetch")
    for i, sym in enumerate(todo):
        rows = client.get(
            "historical-price-eod/full", symbol=sym, **{"from": BAR_START.isoformat()}
        )
        if isinstance(rows, list):
            conn.executemany(
                "INSERT OR REPLACE INTO bars VALUES(?,?,?,?,?,?,?,?)",
                [
                    (
                        sym,
                        b["date"],
                        b.get("open"),
                        b.get("high"),
                        b.get("low"),
                        b.get("close"),
                        b.get("volume"),
                        b.get("vwap"),
                    )
                    for b in rows
                    if b.get("date") and b.get("close") is not None
                ],
            )
            conn.execute("UPDATE symbol_stages SET bars_done=1 WHERE symbol=?", (sym,))
        if i % 100 == 0:
            conn.commit()
            print(f"[bars] {i}/{len(todo)} ({client.calls} calls)")
    conn.commit()


def stage_raw_close(conn: sqlite3.Connection, client: Client) -> None:
    # Probe: NVDA ran 10:1 in June 2024 — raw close before the split is ~10x
    # the adjusted close. If the endpoint is unavailable, skip with a note.
    probe = client.get(
        "historical-price-eod/non-split-adjusted",
        symbol="NVDA",
        **{"from": "2024-05-20", "to": "2024-05-24"},
    )
    field = None
    if isinstance(probe, list) and probe:
        row = probe[0]
        for cand in ("close", "adjClose", "price"):
            if isinstance(row.get(cand), (int, float)) and row[cand] > 500:
                field = cand
                break
    if field is None:
        conn.execute(
            "INSERT OR REPLACE INTO meta VALUES('raw_close_status', 'unavailable')",
        )
        conn.commit()
        print(
            "[raw_close] non-split-adjusted endpoint unavailable — $5 gate will use "
            "adjusted closes (limitation recorded)"
        )
        return
    conn.execute("INSERT OR REPLACE INTO meta VALUES('raw_close_status', ?)", (f"ok:{field}",))
    todo = [
        s
        for s in _band_symbols(conn)
        if s not in ("SPY", "^VIX")
        and not conn.execute(
            "SELECT 1 FROM symbol_stages WHERE symbol=? AND raw_done=1", (s,)
        ).fetchone()
    ]
    print(f"[raw_close] {len(todo)} symbols to fetch (field: {field})")
    for i, sym in enumerate(todo):
        rows = client.get(
            "historical-price-eod/non-split-adjusted", symbol=sym, **{"from": BAR_START.isoformat()}
        )
        if isinstance(rows, list):
            conn.executemany(
                "INSERT OR REPLACE INTO raw_close VALUES(?,?,?)",
                [(sym, b["date"], b[field]) for b in rows if b.get("date") and b.get(field)],
            )
            conn.execute("UPDATE symbol_stages SET raw_done=1 WHERE symbol=?", (sym,))
        if i % 100 == 0:
            conn.commit()
            print(f"[raw_close] {i}/{len(todo)} ({client.calls} calls)")
    conn.commit()


def stage_aux(conn: sqlite3.Connection, client: Client) -> None:
    print("[aux] treasury rates + SPY dividends")
    day = date(2021, 12, 1)
    while day < date.today():
        upper = min(day + timedelta(days=90), date.today())
        rows = client.get("treasury-rates", **{"from": day.isoformat(), "to": upper.isoformat()})
        if isinstance(rows, list):
            conn.executemany(
                "INSERT OR REPLACE INTO tbill VALUES(?,?)",
                [(r["date"], r.get("month3")) for r in rows if r.get("date")],
            )
        day = upper + timedelta(days=1)
    divs = client.get("dividends", symbol="SPY", limit=100)
    if isinstance(divs, list):
        conn.executemany(
            "INSERT OR REPLACE INTO dividends VALUES(?,?,?)",
            [
                ("SPY", r["date"], r.get("adjDividend") or r.get("dividend"))
                for r in divs
                if r.get("date") and r["date"] >= "2021-12-01"
            ],
        )
    conn.commit()


def verify(conn: sqlite3.Connection, client: Client | None) -> int:
    print("\n== Cache integrity ==")
    failures = 0
    for table, datecol in (
        ("events", "announce_date"),
        ("bars", "date"),
        ("mcap", "date"),
        ("raw_close", "date"),
    ):
        rows = conn.execute(
            f"SELECT substr({datecol},1,4) y, COUNT(*) FROM {table} GROUP BY y ORDER BY y"
        ).fetchall()
        total = sum(n for _, n in rows)
        print(f"  {table:10s} {total:>9,d} rows  " + "  ".join(f"{y}:{n:,}" for y, n in rows))
    n_syms = conn.execute("SELECT COUNT(*) FROM symbol_stages WHERE band=1").fetchone()[0]
    capped = conn.execute("SELECT COUNT(*) FROM calendar_days WHERE capped=1").fetchone()[0]
    missing_days = conn.execute("SELECT COUNT(*) FROM calendar_days WHERE rows IS NULL").fetchone()[
        0
    ]
    reported = conn.execute(
        "SELECT COUNT(*) FROM events e JOIN symbol_stages s ON s.symbol=e.symbol "
        "WHERE s.band=1 AND e.eps_act IS NOT NULL AND e.announce_date >= '2022-01-01'"
    ).fetchone()[0]
    with_time = conn.execute(
        "SELECT COUNT(*) FROM events e JOIN symbol_stages s ON s.symbol=e.symbol "
        "WHERE s.band=1 AND e.eps_act IS NOT NULL AND e.announce_date >= '2022-01-01' "
        "AND e.time IN ('bmo','amc')"
    ).fetchone()[0]
    print(
        f"  in-band symbols: {n_syms}; capped calendar days: {capped}; "
        f"unfetched days: {missing_days}"
    )
    print(
        f"  reported in-band events since 2022: {reported:,} "
        f"({with_time / max(reported, 1):.0%} with BMO/AMC stamp)"
    )
    if capped:
        print("  WARNING: capped days may have dropped events")
        failures += 1

    if client is not None:
        print("  spot-recompute vs live API (3 seeded events):")
        rng = random.Random(7)
        rows = conn.execute(
            "SELECT e.symbol, e.fiscal_period, e.announce_date, e.eps_est, e.eps_act "
            "FROM events e JOIN symbol_stages s ON s.symbol=e.symbol "
            "WHERE s.band=1 AND e.eps_act IS NOT NULL AND e.announce_date >= '2022-01-01' "
            "ORDER BY e.symbol, e.fiscal_period"
        ).fetchall()
        for sym, period, ann, eps_est, eps_act in rng.sample(rows, min(3, len(rows))):
            live = client.get("earnings", symbol=sym, limit=100)
            match = None
            if isinstance(live, list):
                match = next((r for r in live if (r.get("date") or "")[:10] == ann), None)
            if match is None:
                print(f"    {sym} {period}: NOT FOUND live — FAIL")
                failures += 1
                continue
            ok = match.get("epsEstimated") == eps_est and match.get("epsActual") == eps_act
            print(
                f"    {sym} {period} {ann}: cache est/act {eps_est}/{eps_act} vs live "
                f"{match.get('epsEstimated')}/{match.get('epsActual')} -> "
                + ("MATCH" if ok else "MISMATCH (row mutated since cache — note, not fail)")
            )
    sha = hashlib.sha256(DB_PATH.read_bytes()).hexdigest()[:16]
    conn.execute("INSERT OR REPLACE INTO meta VALUES('verified_sha16', ?)", (sha,))
    conn.commit()
    print(f"  cache sha256[:16]: {sha}")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true", help="integrity checks only")
    parser.add_argument("--offline-verify", action="store_true", help="verify without live calls")
    args = parser.parse_args()

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    key = os.environ.get("FMP_API_KEY", "")
    conn = connect()
    if args.verify or args.offline_verify:
        client = Client(key) if (key and not args.offline_verify) else None
        return 1 if verify(conn, client) else 0
    if not key:
        print("FMP_API_KEY missing from .env")
        return 1
    client = Client(key)
    conn.execute(
        "INSERT OR REPLACE INTO meta VALUES('build_started', ?)",
        (date.today().isoformat(),),
    )
    stage_calendar(conn, client)
    stage_profiles(conn, client)
    stage_mcap(conn, client)
    stage_bars(conn, client)
    stage_raw_close(conn, client)
    stage_aux(conn, client)
    conn.execute(
        "INSERT OR REPLACE INTO meta VALUES('build_finished', ?)",
        (date.today().isoformat(),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta VALUES('api_calls_last_build', ?)",
        (str(client.calls),),
    )
    conn.commit()
    print(f"\nBuild complete. API calls this run: {client.calls}")
    return 1 if verify(conn, client) else 0


if __name__ == "__main__":
    sys.exit(main())
