"""Read-only DataProvider over the local FMP cache (scripts/fmp_cache.py).

Point-in-time semantics on this source, stated once here and surfaced in the
gate report:

- Estimates are the frozen-at-report earnings-row consensus (EPS passed the
  freeze audit; revenue FAILED it and is recorded lower-confidence — the
  screen's require_revenue_beat=false fallback applies). Snapshots are dated
  midnight UTC of the announce date, so they are visible at the 16:15 ET
  decision and never before their event.
- No estimate dispersion exists, so SUE is unavailable; ranking uses the
  eps_surprise_pct fallback throughout.
- FMP keeps no calendar vintages (`calendar_is_static`): announce-date moves
  and the UNKNOWN->press-release timing reclassification cannot be replayed.
  Events without a BMO/AMC stamp run the spec's assumed-AMC unconfirmed rule.
- `market_cap_at` serves market cap as of the last day strictly before the
  reaction day; `raw_close_before` serves the unadjusted close for the $5
  gate. Guidance is not reconstructable from FMP at any tier: no press
  releases are served, so config A's guidance gate can never pass here.
"""

from __future__ import annotations

import re
import sqlite3
from bisect import bisect_left, bisect_right
from datetime import UTC, date, datetime, time
from pathlib import Path

from drifttrader.adapters.base import (
    Bar,
    CompanyProfile,
    EarningsCalendarItem,
    EstimateData,
    PressRelease,
)
from drifttrader.data.trading_calendar import EventTiming

DEFAULT_CACHE_PATH = Path("data/fmp_cache.sqlite")

_TIMING = {"bmo": EventTiming.BMO, "amc": EventTiming.AMC}

# Preferreds (-PA..), warrants (-WT/-WS/-WSA), units (-U/-UN), rights (-R/-RT):
# not common equity, out of the strategy universe. Single-letter class shares
# (BRK-B, BF-B) stay in.
_NON_COMMON = re.compile(r"-(P[A-Z]?|W[ST]A?|UN?|RT?)$")


class CacheMissing(RuntimeError):
    pass


class FMPCacheProvider:
    """Serves the backtest entirely from the local SQLite cache. Zero network."""

    calendar_is_static = True

    def __init__(self, db_path: str | Path = DEFAULT_CACHE_PATH) -> None:
        path = Path(db_path)
        if not path.exists():
            raise CacheMissing(f"{path} not found — build it with scripts/fmp_cache.py")
        self._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        self._mcap: dict[str, tuple[list[str], list[float]]] = {}
        self._raw: dict[str, tuple[list[str], list[float]]] = {}
        self._tbill: tuple[list[str], list[float]] | None = None

    # ---------- DataProvider ----------

    def get_company_profile(self, symbol: str) -> CompanyProfile | None:
        row = self._conn.execute(
            "SELECT name, cik, sector, industry, is_adr, ipo_date FROM profiles WHERE symbol=?",
            (symbol,),
        ).fetchone()
        if row is None:
            return None
        name, cik, sector, industry, is_adr, ipo = row
        return CompanyProfile(
            symbol=symbol,
            name=name,
            cik=cik,
            sector=sector,
            industry=industry,
            # market_cap deliberately unset: the static profile cap is today's
            # (lookahead); the screen uses market_cap_at() per event instead.
            market_cap=None,
            is_adr=bool(is_adr),
            ipo_date=date.fromisoformat(ipo) if ipo else None,
        )

    def get_earnings_calendar(
        self, start: date, end: date, as_of: date | None = None
    ) -> list[EarningsCalendarItem]:
        # as_of intentionally ignored: FMP keeps no calendar vintages. The
        # engine sees this via calendar_is_static and syncs exactly once.
        rows = self._conn.execute(
            "SELECT e.symbol, e.fiscal_period, e.announce_date, e.time, e.eps_act, e.rev_act "
            "FROM events e JOIN symbol_stages s ON s.symbol = e.symbol "
            "WHERE s.band = 1 AND e.announce_date >= ? AND e.announce_date <= ?",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
        items = []
        for symbol, period, ann, stamp, eps_act, rev_act in rows:
            if _NON_COMMON.search(symbol):
                continue
            timing = _TIMING.get(stamp or "", EventTiming.UNKNOWN)
            items.append(
                EarningsCalendarItem(
                    symbol=symbol,
                    announce_date=date.fromisoformat(ann),
                    timing=timing,
                    timing_confirmed=timing is not EventTiming.UNKNOWN,
                    fiscal_period=period,
                    actual_eps=eps_act,
                    actual_revenue=rev_act,
                )
            )
        return items

    def get_estimates(self, symbol: str, fiscal_period: str) -> list[EstimateData]:
        row = self._conn.execute(
            "SELECT announce_date, eps_est, rev_est FROM events WHERE symbol=? AND fiscal_period=?",
            (symbol, fiscal_period),
        ).fetchone()
        if row is None or row[0] is None:
            return []
        as_of = datetime.combine(date.fromisoformat(row[0]), time(0, 0), tzinfo=UTC)
        out = []
        if row[1] is not None:
            out.append(
                EstimateData(
                    symbol=symbol,
                    fiscal_period=fiscal_period,
                    metric="EPS",
                    consensus=row[1],
                    std_dev=None,  # no dispersion on FMP -> SUE unavailable
                    as_of=as_of,
                )
            )
        if row[2] is not None:
            # Lower-confidence: revenue consensus failed the freeze audit.
            # Recorded for the report; require_revenue_beat=false keeps it
            # out of the gate.
            out.append(
                EstimateData(
                    symbol=symbol,
                    fiscal_period=fiscal_period,
                    metric="REVENUE",
                    consensus=row[2],
                    std_dev=None,
                    as_of=as_of,
                )
            )
        return out

    def get_daily_bars(self, symbol: str, start: date, end: date) -> list[Bar]:
        rows = self._conn.execute(
            "SELECT date, open, high, low, close, volume FROM bars "
            "WHERE symbol=? AND date >= ? AND date <= ? ORDER BY date",
            (symbol, start.isoformat(), end.isoformat()),
        ).fetchall()
        return [
            Bar(
                bar_date=date.fromisoformat(d),
                open=o if o is not None else c,
                high=h if h is not None else c,
                low=lo if lo is not None else c,
                close=c,
                volume=v or 0.0,
            )
            for d, o, h, lo, c, v in rows
        ]

    def get_press_release(self, symbol: str, fiscal_period: str) -> PressRelease | None:
        return None  # not cached; guidance is unreconstructable from FMP

    # ---------- point-in-time hooks (consumed via getattr) ----------

    def _series(
        self, cache: dict, table: str, col: str, symbol: str
    ) -> tuple[list[str], list[float]]:
        if symbol not in cache:
            rows = self._conn.execute(
                f"SELECT date, {col} FROM {table} WHERE symbol=? ORDER BY date",
                (symbol,),
            ).fetchall()
            cache[symbol] = ([d for d, _ in rows], [v for _, v in rows])
        return cache[symbol]

    def market_cap_at(self, symbol: str, day: date) -> float | None:
        """Market cap on the last cached day STRICTLY BEFORE `day` (the
        reaction-day pop must not decide universe membership)."""
        dates, values = self._series(self._mcap, "mcap", "market_cap", symbol)
        idx = bisect_left(dates, day.isoformat()) - 1
        return values[idx] if idx >= 0 else None

    def raw_close_before(self, symbol: str, day: date) -> float | None:
        """Unadjusted close strictly before `day`, for the $5 price gate."""
        dates, values = self._series(self._raw, "raw_close", "close", symbol)
        idx = bisect_left(dates, day.isoformat()) - 1
        return values[idx] if idx >= 0 else None

    def tbill_annual_rate_on(self, day: date) -> float | None:
        """13-week T-bill yield (as a fraction) on the latest date <= day."""
        if self._tbill is None:
            rows = self._conn.execute(
                "SELECT date, month3 FROM tbill WHERE month3 IS NOT NULL ORDER BY date"
            ).fetchall()
            self._tbill = ([d for d, _ in rows], [v for _, v in rows])
        dates, values = self._tbill
        idx = bisect_right(dates, day.isoformat()) - 1
        return values[idx] / 100.0 if idx >= 0 else None

    # ---------- report helpers ----------

    def spy_dividends(self) -> list[tuple[date, float]]:
        rows = self._conn.execute(
            "SELECT ex_date, amount FROM dividends WHERE symbol='SPY' ORDER BY ex_date"
        ).fetchall()
        return [(date.fromisoformat(d), a) for d, a in rows if a]

    def meta(self) -> dict[str, str]:
        return dict(self._conn.execute("SELECT key, value FROM meta"))

    def cache_stats(self) -> dict[str, int]:
        stats = {}
        for table in ("events", "bars", "mcap", "raw_close", "profiles"):
            stats[table] = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        stats["in_band_symbols"] = self._conn.execute(
            "SELECT COUNT(*) FROM symbol_stages WHERE band=1"
        ).fetchone()[0]
        return stats
