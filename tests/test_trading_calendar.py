from datetime import date

from drifttrader.data.trading_calendar import (
    EventTiming,
    add_trading_days,
    entry_day,
    is_trading_day,
    market_holidays,
    next_trading_day,
    prev_trading_day,
    reaction_day,
)


class TestHolidays:
    def test_good_friday_2026(self):
        assert date(2026, 4, 3) in market_holidays(2026)

    def test_thanksgiving_2026(self):
        assert date(2026, 11, 26) in market_holidays(2026)

    def test_july_4_2026_saturday_observed_friday(self):
        assert date(2026, 7, 3) in market_holidays(2026)
        assert not is_trading_day(date(2026, 7, 3))

    def test_juneteenth_2026(self):
        assert date(2026, 6, 19) in market_holidays(2026)

    def test_juneteenth_not_observed_before_2022(self):
        assert date(2021, 6, 18) not in market_holidays(2021)
        assert date(2021, 6, 21) not in market_holidays(2021)

    def test_saturday_new_years_2022_not_observed(self):
        # Jan 1 2022 was a Saturday; NYSE did not close Dec 31 2021 or Jan 3 2022.
        assert is_trading_day(date(2021, 12, 31))
        assert is_trading_day(date(2022, 1, 3))

    def test_sunday_new_years_2023_observed_monday(self):
        assert date(2023, 1, 2) in market_holidays(2023)

    def test_christmas_2026_friday(self):
        assert date(2026, 12, 25) in market_holidays(2026)


class TestDayMath:
    def test_weekend_not_trading(self):
        assert not is_trading_day(date(2026, 7, 11))  # Saturday
        assert not is_trading_day(date(2026, 7, 12))  # Sunday
        assert is_trading_day(date(2026, 7, 13))  # Monday

    def test_next_trading_day_over_weekend(self):
        assert next_trading_day(date(2026, 7, 17)) == date(2026, 7, 20)

    def test_next_trading_day_over_holiday(self):
        # Thursday 2026-07-02 -> Friday 7/3 observed holiday, weekend -> Monday 7/6
        assert next_trading_day(date(2026, 7, 2)) == date(2026, 7, 6)

    def test_prev_trading_day(self):
        assert prev_trading_day(date(2026, 7, 20)) == date(2026, 7, 17)

    def test_add_trading_days_negative(self):
        assert add_trading_days(date(2026, 7, 20), -2) == date(2026, 7, 16)

    def test_add_trading_days_zero(self):
        assert add_trading_days(date(2026, 7, 15), 0) == date(2026, 7, 15)


class TestReactionDay:
    def test_amc_reaction_is_next_day(self):
        assert reaction_day(date(2026, 7, 14), EventTiming.AMC) == date(2026, 7, 15)

    def test_bmo_reaction_is_same_day(self):
        assert reaction_day(date(2026, 7, 15), EventTiming.BMO) == date(2026, 7, 15)

    def test_amc_friday_reaction_is_monday(self):
        assert reaction_day(date(2026, 7, 17), EventTiming.AMC) == date(2026, 7, 20)

    def test_bmo_on_non_trading_day_rolls_forward(self):
        assert reaction_day(date(2026, 7, 18), EventTiming.BMO) == date(2026, 7, 20)

    def test_unknown_treated_as_amc(self):
        assert reaction_day(date(2026, 7, 14), EventTiming.UNKNOWN) == date(2026, 7, 15)

    def test_amc_before_holiday_weekend(self):
        # AMC on Thursday 2026-07-02; Friday observed holiday -> reaction Monday 7/6
        assert reaction_day(date(2026, 7, 2), EventTiming.AMC) == date(2026, 7, 6)

    def test_entry_day_after_reaction(self):
        # AMC on T -> reaction T+1 -> entry T+2 open
        reaction = reaction_day(date(2026, 7, 14), EventTiming.AMC)
        assert entry_day(reaction) == date(2026, 7, 16)
