from datetime import UTC, date, datetime

from drifttrader.adapters.base import OrderRequest, OrderSide, OrderType
from drifttrader.adapters.mock import (
    MockBroker,
    MockDataProvider,
    MockFilingProvider,
    MockTranscriptProvider,
)

WINDOW_START = date(2026, 7, 13)
WINDOW_END = date(2026, 7, 17)


class TestMockDataProvider:
    def test_calendar_window(self):
        provider = MockDataProvider()
        items = provider.get_earnings_calendar(WINDOW_START, WINDOW_END)
        assert {i.symbol for i in items} == {
            "ACME",
            "BOLT",
            "CRWN",
            "DELT",
            "EGGO",
            "MEGA",
            "FLUX",
            "GYRO",
            "HALO",
            "JUNO",
            "KAPT",
            "TRIP",
            "DIPR",
        }

    def test_profile(self):
        provider = MockDataProvider()
        profile = provider.get_company_profile("ACME")
        assert profile is not None
        assert profile.sector == "Industrials"
        assert profile.market_cap == 2_100_000_000
        assert provider.get_company_profile("NOPE") is None

    def test_bars_deterministic(self):
        a = MockDataProvider().get_daily_bars("ACME", date(2026, 6, 1), date(2026, 7, 20))
        b = MockDataProvider().get_daily_bars("ACME", date(2026, 6, 1), date(2026, 7, 20))
        assert a == b
        assert len(a) > 25

    def test_bars_skip_non_trading_days(self):
        bars = MockDataProvider().get_daily_bars("ACME", date(2026, 7, 1), date(2026, 7, 10))
        days = {b.bar_date for b in bars}
        assert date(2026, 7, 3) not in days  # observed July 4th
        assert date(2026, 7, 5) not in days  # Sunday

    def test_acme_reaction_day_confirms(self):
        provider = MockDataProvider()
        bars = provider.get_daily_bars("ACME", date(2026, 6, 1), date(2026, 7, 15))
        reaction = bars[-1]
        assert reaction.bar_date == date(2026, 7, 15)
        prev_close = bars[-2].close
        day_return = reaction.close / prev_close - 1
        clv = (reaction.close - reaction.low) / (reaction.high - reaction.low)
        adv20 = sum(b.volume for b in bars[-22:-2]) / 20
        assert day_return > 0.03
        assert abs(clv - 0.85) < 0.02
        assert reaction.volume / adv20 >= 2.0

    def test_crwn_reaction_is_gap_and_fade(self):
        provider = MockDataProvider()
        bars = provider.get_daily_bars("CRWN", date(2026, 6, 1), date(2026, 7, 16))
        reaction = bars[-1]
        assert reaction.bar_date == date(2026, 7, 16)
        prev_close = bars[-2].close
        gap = reaction.open / prev_close - 1
        day_return = reaction.close / prev_close - 1
        clv = (reaction.close - reaction.low) / (reaction.high - reaction.low)
        assert gap >= 0.03
        assert day_return < 0.01
        assert clv < 0.4

    def test_estimates_carry_historical_as_of(self):
        provider = MockDataProvider()
        estimates = provider.get_estimates("ACME", "2026Q2")
        eps = [e for e in estimates if e.metric == "EPS"]
        assert len(eps) == 3
        assert eps[0].as_of < eps[-1].as_of


class TestMockTranscriptProvider:
    def test_lag_simulation(self):
        provider = MockTranscriptProvider()
        # 16:15 ET scoring pass on reaction day: transcript not yet available
        early = provider.get_transcript(
            "ACME", "2026Q2", as_of=datetime(2026, 7, 14, 21, 30, tzinfo=UTC)
        )
        assert early is None
        # 20:00 ET retry (2026-07-15 00:00+ UTC): still not posted (01:30 UTC)
        later = provider.get_transcript(
            "ACME", "2026Q2", as_of=datetime(2026, 7, 15, 2, 0, tzinfo=UTC)
        )
        assert later is not None
        assert later.qa_text and "margin bridge" in later.qa_text

    def test_no_as_of_returns_transcript(self):
        assert MockTranscriptProvider().get_transcript("ACME", "2026Q2") is not None

    def test_missing_symbol(self):
        assert MockTranscriptProvider().get_transcript("BOLT", "2026Q2") is None


class TestMockFilingProvider:
    def test_list_and_fetch(self):
        provider = MockFilingProvider()
        refs = provider.list_filings("ACME", ["10-Q", "10-K"], since=date(2026, 1, 1))
        assert len(refs) == 2
        assert refs[0].filed_date < refs[1].filed_date
        text = provider.get_filing_text(refs[1])
        assert "Item 1A. Risk Factors" in text
        assert "customs inquiry" in text  # the new risk factor added in Q2


class TestMockBroker:
    def test_auto_fill_limit_on_open(self):
        broker = MockBroker(cash=10_000)
        result = broker.submit_order(
            OrderRequest(
                symbol="ACME",
                side=OrderSide.BUY,
                qty=10,
                order_type=OrderType.LIMIT_ON_OPEN,
                limit_price=105.0,
            )
        )
        assert result.status == "filled"
        assert result.filled_avg_price == 105.0
        account = broker.get_account()
        assert account.cash == 10_000 - 1050
        positions = broker.get_positions()
        assert len(positions) == 1 and positions[0].qty == 10

    def test_cancel_unfilled(self):
        broker = MockBroker(auto_fill=False)
        result = broker.submit_order(
            OrderRequest(
                symbol="ACME",
                side=OrderSide.BUY,
                qty=5,
                order_type=OrderType.LIMIT,
                limit_price=100.0,
            )
        )
        assert result.status == "accepted"
        broker.cancel_order(result.broker_order_id)
        refreshed = broker.get_order(result.broker_order_id)
        assert refreshed is not None and refreshed.status == "canceled"

    def test_sell_closes_position(self):
        broker = MockBroker(cash=10_000)
        buy = broker.submit_order(
            OrderRequest(
                symbol="ACME",
                side=OrderSide.BUY,
                qty=10,
                order_type=OrderType.LIMIT,
                limit_price=100.0,
            )
        )
        assert buy.status == "filled"
        broker.submit_order(
            OrderRequest(
                symbol="ACME",
                side=OrderSide.SELL,
                qty=10,
                order_type=OrderType.LIMIT,
                limit_price=110.0,
            )
        )
        assert broker.get_positions() == []
        assert broker.get_account().cash == 10_000 - 1000 + 1100
