"""FMPCacheProvider over a synthetic cache DB + the audit-fallback wiring.
Zero network; the cache schema is imported from the builder so tests break
loudly if the two drift."""

import importlib.util
import sqlite3
from datetime import UTC, date, datetime, time
from pathlib import Path

import pytest
from sqlalchemy import select

from drifttrader.adapters.fmp_cache import CacheMissing, FMPCacheProvider
from drifttrader.adapters.mock import MockDataProvider
from drifttrader.data.ingest import (
    seed_guidance_history,
    sync_earnings_calendar,
    sync_estimates,
)
from drifttrader.data.models import Company, EarningsEvent
from drifttrader.data.trading_calendar import EventTiming
from drifttrader.screen.quant_screen import screen_event
from drifttrader.settings import Config

_spec = importlib.util.spec_from_file_location(
    "fmp_cache_builder", Path(__file__).resolve().parent.parent / "scripts" / "fmp_cache.py"
)
_builder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_builder)


@pytest.fixture
def cache_db(tmp_path):
    path = tmp_path / "cache.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(_builder.SCHEMA)
    conn.executemany(
        "INSERT INTO profiles VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "AAA",
                "Alpha Co",
                "1",
                "NYSE",
                "Industrials",
                "Machinery",
                "US",
                "USD",
                0,
                0,
                0,
                1,
                "2010-01-01",
                1,
            ),
            ("BBB", "Beta Co", "2", "NASDAQ", "Tech", "Software", "US", "USD", 0, 0, 0, 1, None, 1),
            ("OUT", "OutOfBand Co", "3", "NYSE", "Energy", "Oil", "US", "USD", 0, 0, 0, 1, None, 1),
        ],
    )
    conn.executemany(
        "INSERT INTO symbol_stages(symbol, profile_done, mcap_done, band, bars_done) "
        "VALUES(?,1,1,?,1)",
        [("AAA", 1), ("BBB", 1), ("OUT", 0)],
    )
    conn.executemany(
        "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "AAA",
                "2024Q1",
                "2024-04-25",
                "amc",
                "2024-03-31",
                1.00,
                1.20,
                5.0e8,
                5.3e8,
                "2024-04-26",
                1,
            ),
            (
                "BBB",
                "2024Q1",
                "2024-04-26",
                "bmo",
                "2024-03-31",
                0.50,
                0.70,
                None,
                2.1e8,
                "2024-04-27",
                1,
            ),
            ("AAA", "2024Q2", "2024-07-25", "", None, 1.05, None, None, None, None, 0),
            ("OUT", "2024Q1", "2024-04-25", "amc", "2024-03-31", 2.0, 2.5, 1e9, 1.1e9, None, 1),
        ],
    )
    conn.executemany(
        "INSERT INTO bars VALUES(?,?,?,?,?,?,?,?)",
        [
            ("AAA", "2024-04-24", 10.0, 10.5, 9.8, 10.2, 1e6, 10.1),
            ("AAA", "2024-04-25", 10.3, 10.9, 10.2, 10.8, 1.5e6, 10.6),
            ("AAA", "2024-04-26", 11.5, 12.2, 11.4, 12.0, 4e6, 11.9),
        ],
    )
    conn.executemany(
        "INSERT INTO mcap VALUES(?,?,?)",
        [
            ("AAA", "2024-04-24", 8.0e8),
            ("AAA", "2024-04-25", 8.2e8),
            ("AAA", "2024-04-26", 9.5e8),
        ],
    )
    conn.executemany(
        "INSERT INTO raw_close VALUES(?,?,?)",
        [("AAA", "2024-04-24", 4.0), ("AAA", "2024-04-25", 4.1)],
    )
    conn.executemany(
        "INSERT INTO tbill VALUES(?,?)",
        [("2024-04-24", 5.2), ("2024-04-26", 5.3)],
    )
    conn.executemany(
        "INSERT INTO dividends VALUES(?,?,?)",
        [("SPY", "2024-03-15", 1.60), ("SPY", "2024-06-21", 1.75)],
    )
    conn.execute("INSERT INTO meta VALUES('build_started','2026-07-17')")
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def provider(cache_db):
    return FMPCacheProvider(cache_db)


class TestCalendar:
    def test_missing_cache_raises(self, tmp_path):
        with pytest.raises(CacheMissing):
            FMPCacheProvider(tmp_path / "nope.sqlite")

    def test_band_filter_and_timing(self, provider):
        items = provider.get_earnings_calendar(date(2024, 4, 1), date(2024, 8, 1))
        by = {(i.symbol, i.fiscal_period): i for i in items}
        assert ("OUT", "2024Q1") not in by  # out-of-band symbols never enter
        amc = by[("AAA", "2024Q1")]
        assert amc.timing is EventTiming.AMC and amc.timing_confirmed
        assert amc.actual_eps == 1.20 and amc.actual_revenue == 5.3e8
        bmo = by[("BBB", "2024Q1")]
        assert bmo.timing is EventTiming.BMO and bmo.timing_confirmed
        unknown = by[("AAA", "2024Q2")]
        assert unknown.timing is EventTiming.UNKNOWN and not unknown.timing_confirmed
        assert unknown.actual_eps is None  # future event: no actuals leak

    def test_static_calendar_declared(self, provider):
        assert provider.calendar_is_static is True
        assert provider.get_press_release("AAA", "2024Q1") is None


class TestEstimates:
    def test_eps_and_revenue_with_announce_asof(self, provider):
        ests = provider.get_estimates("AAA", "2024Q1")
        assert {e.metric for e in ests} == {"EPS", "REVENUE"}
        eps = next(e for e in ests if e.metric == "EPS")
        assert eps.consensus == 1.00 and eps.std_dev is None
        assert eps.as_of == datetime.combine(date(2024, 4, 25), time(0, 0), tzinfo=UTC)

    def test_missing_revenue_estimate_omitted(self, provider):
        ests = provider.get_estimates("BBB", "2024Q1")
        assert [e.metric for e in ests] == ["EPS"]

    def test_unknown_period_empty(self, provider):
        assert provider.get_estimates("AAA", "2030Q1") == []


class TestPointInTimeHooks:
    def test_market_cap_strictly_before(self, provider):
        # reaction day 2024-04-26: the 04-26 pop (9.5e8) must not count
        assert provider.market_cap_at("AAA", date(2024, 4, 26)) == 8.2e8
        assert provider.market_cap_at("AAA", date(2024, 4, 24)) is None
        assert provider.market_cap_at("ZZZ", date(2024, 4, 26)) is None

    def test_raw_close_strictly_before(self, provider):
        assert provider.raw_close_before("AAA", date(2024, 4, 26)) == 4.1
        assert provider.raw_close_before("AAA", date(2024, 4, 24)) is None

    def test_tbill_latest_at_or_before(self, provider):
        assert provider.tbill_annual_rate_on(date(2024, 4, 25)) == pytest.approx(0.052)
        assert provider.tbill_annual_rate_on(date(2024, 4, 26)) == pytest.approx(0.053)
        assert provider.tbill_annual_rate_on(date(2020, 1, 1)) is None

    def test_bars_and_dividends(self, provider):
        bars = provider.get_daily_bars("AAA", date(2024, 4, 24), date(2024, 4, 25))
        assert [b.bar_date.day for b in bars] == [24, 25]
        assert provider.spy_dividends()[0] == (date(2024, 3, 15), 1.60)


WINDOW = (date(2026, 7, 13), date(2026, 7, 17))


def _decision(reaction):
    return datetime.combine(reaction, time(20, 15), tzinfo=UTC)


@pytest.fixture
def acme(session):
    provider = MockDataProvider()
    sync_earnings_calendar(session, provider, *WINDOW)
    events = session.scalars(select(EarningsEvent)).all()
    pairs = []
    for e in events:
        sym = session.get(Company, e.company_id).symbol
        pairs.append((sym, e.fiscal_period))
        pairs.append((sym, f"{e.fiscal_period[:4]}FY"))
    sync_estimates(session, provider, pairs)
    seed_guidance_history(session, provider, MockDataProvider.guidance_history_fixture())
    event = next(e for e in events if session.get(Company, e.company_id).symbol == "ACME")
    return session, provider, event


class TestRevenueGateFallback:
    """The pre-agreed audit fallback: revenue surprise recorded, never gating."""

    def _force_revenue_miss(self, session, event):
        event.actual_revenue = 1.0  # far below any consensus
        session.flush()

    def test_default_config_still_gates_on_revenue(self, acme):
        session, provider, event = acme
        self._force_revenue_miss(session, event)
        result = screen_event(session, provider, event, Config(), _decision(event.reaction_date))
        assert not result.passed and not result.passed_ex_guidance
        assert "revenue beat below threshold" in (result.reject_reason or "")

    def test_fallback_records_but_does_not_gate(self, acme):
        session, provider, event = acme
        self._force_revenue_miss(session, event)
        config = Config()
        config.screen.require_revenue_beat = False
        result = screen_event(session, provider, event, config, _decision(event.reaction_date))
        assert result.passed and result.passed_ex_guidance
        assert result.revenue_surprise_pct is not None  # still computed
        assert result.inputs["revenue_gate_enforced"] is False
        assert "revenue beat below threshold" in result.inputs["revenue_gate_notes"]


class TestScreenProviderHooks:
    def test_pit_market_cap_overrides_profile(self, acme):
        session, provider, event = acme

        class PitProvider:
            def __getattr__(self, name):
                return getattr(provider, name)

            def market_cap_at(self, symbol, day):
                return 50e9  # mega cap at event time -> universe reject

        result = screen_event(
            session, PitProvider(), event, Config(), _decision(event.reaction_date)
        )
        assert not result.passed
        assert "outside universe" in (result.reject_reason or "")

    def test_raw_close_feeds_price_gate(self, acme):
        session, provider, event = acme

        class RawProvider:
            def __getattr__(self, name):
                return getattr(provider, name)

            def raw_close_before(self, symbol, day):
                return 3.0  # unadjusted price below the $5 gate

        result = screen_event(
            session, RawProvider(), event, Config(), _decision(event.reaction_date)
        )
        assert not result.passed
        assert "price 3.00 < 5.0" in (result.reject_reason or "")


class TestEngineHooks:
    def test_static_calendar_and_tbill_series(self):
        from drifttrader.backtest.engine import BacktestEngine

        calls = []

        class StaticProvider(MockDataProvider):
            calendar_is_static = True

            def tbill_annual_rate_on(self, day):
                calls.append(day)
                return 0.05

        result = BacktestEngine(
            StaticProvider(),
            Config(),
            date(2026, 7, 6),
            date(2026, 8, 14),
            variant="B",
            idle_mode="tbill",
        ).run()
        assert result.trades  # engine completes and trades on the fixtures
        assert calls  # the daily accrual consumed the provider series


class TestUniverseHygiene:
    def test_non_common_share_classes_excluded(self, cache_db):
        conn = sqlite3.connect(cache_db)
        conn.executemany(
            "INSERT INTO symbol_stages(symbol, band) VALUES(?,1)",
            [("BANC-PF",), ("ACHR-WT",), ("AACT-UN",), ("BRK-B",)],
        )
        conn.executemany(
            "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            [
                (s, "2024Q1", "2024-04-25", "amc", None, 1.0, 1.2, None, None, None, 1)
                for s in ("BANC-PF", "ACHR-WT", "AACT-UN", "BRK-B")
            ],
        )
        conn.commit()
        conn.close()
        items = FMPCacheProvider(cache_db).get_earnings_calendar(date(2024, 4, 1), date(2024, 5, 1))
        symbols = {i.symbol for i in items}
        assert {"BANC-PF", "ACHR-WT", "AACT-UN"}.isdisjoint(symbols)
        assert "BRK-B" in symbols  # class shares are common equity, kept


class TestMissingSpyBarMark:
    def test_adhoc_closure_uses_stale_mark_not_zero(self):
        from drifttrader.backtest.engine import BacktestEngine

        gap = date(2026, 7, 22)  # pretend ad-hoc closure: drop SPY's bar

        class GappedProvider(MockDataProvider):
            def get_daily_bars(self, symbol, start, end):
                bars = super().get_daily_bars(symbol, start, end)
                if symbol == "SPY":
                    bars = [b for b in bars if b.bar_date != gap]
                return bars

        result = BacktestEngine(
            GappedProvider(),
            Config(),
            date(2026, 7, 6),
            date(2026, 8, 14),
            variant="B",
            idle_mode="spy",
        ).run()
        equities = dict(result.equity_curve)
        assert gap in equities
        prev = [e for d, e in result.equity_curve if d < gap][-1]
        # stale-marked, not zeroed: the gap day stays within a sane band
        assert equities[gap] > prev * 0.5
