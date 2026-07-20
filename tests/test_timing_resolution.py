from datetime import UTC, datetime

import pytest

from drifttrader.data.trading_calendar import EventTiming, classify_timing_from_timestamp


class TestClassifyTiming:
    def test_pre_open_is_bmo(self):
        # 07:00 ET in July = 11:00 UTC
        timing, note = classify_timing_from_timestamp(datetime(2026, 7, 14, 11, 0, tzinfo=UTC))
        assert timing == EventTiming.BMO
        assert "pre-open" in note

    def test_post_close_is_amc(self):
        # 16:05 ET = 20:05 UTC
        timing, note = classify_timing_from_timestamp(datetime(2026, 7, 14, 20, 5, tzinfo=UTC))
        assert timing == EventTiming.AMC
        assert "post-close" in note

    def test_exactly_market_open_is_not_bmo(self):
        timing, _ = classify_timing_from_timestamp(datetime(2026, 7, 14, 13, 30, tzinfo=UTC))
        assert timing == EventTiming.AMC  # during-market -> next full session rule

    def test_during_market_hours_noted(self):
        timing, note = classify_timing_from_timestamp(datetime(2026, 7, 14, 15, 0, tzinfo=UTC))
        assert timing == EventTiming.AMC
        assert "during market hours" in note

    def test_winter_offset_handled(self):
        # 08:00 ET in January = 13:00 UTC (EST, not EDT)
        timing, _ = classify_timing_from_timestamp(datetime(2026, 1, 20, 13, 0, tzinfo=UTC))
        assert timing == EventTiming.BMO

    def test_naive_timestamp_rejected(self):
        with pytest.raises(ValueError, match="timezone-aware"):
            classify_timing_from_timestamp(datetime(2026, 7, 14, 11, 0))
