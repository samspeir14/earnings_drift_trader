"""IBES transform tests over IBES-shaped fixture rows. Zero network."""

from datetime import date

import pytest

from drifttrader.adapters.ibes_transforms import (
    NoConsensusError,
    announcement_window,
    consensus_from_detail,
    consensus_from_summary,
    factor_anchor,
    fpi_to_period,
    guidance_midpoint_from_ibes,
    link_ibes_to_permno,
    point_in_time_factors,
    to_report_basis,
)
from drifttrader.adapters.wrds import CredentialsMissing, WRDSDataProvider

Q2_END = date(2018, 6, 30)
FY_END = date(2018, 12, 31)


def _det(analyst, value, anndats, revdats=None, fpedats=Q2_END, estimator=100):
    return {
        "ticker": "FB",
        "estimator": estimator,
        "analys": analyst,
        "value": value,
        "fpedats": fpedats,
        "fpi": "6",
        "anndats": anndats,
        "revdats": revdats,
    }


DETAIL = [
    _det(1, 1.70, date(2018, 6, 1)),
    _det(2, 1.74, date(2018, 6, 20)),
    _det(3, 1.66, date(2018, 5, 15), revdats=date(2018, 7, 2)),  # revised in July
    _det(4, 1.80, date(2018, 7, 26)),  # published AFTER the 07-25 announcement
    _det(5, 1.60, date(2018, 1, 5)),  # stale: >105 days without revision
]


class TestDetailConsensus:
    def test_point_in_time_excludes_post_announcement_estimates(self):
        # Anchor: trading day before the 2018-07-25 announcement = 07-24
        snap = consensus_from_detail(DETAIL, date(2018, 7, 24), Q2_END)
        # analysts 1,2,3 live; 4 is in the future; 5 is stale
        assert snap.n_estimates == 3
        assert snap.mean == pytest.approx((1.70 + 1.74 + 1.66) / 3)

    def test_revision_moves_estimate_forward_in_time(self):
        # Before analyst 3's July revision date, their May estimate still counts
        snap = consensus_from_detail(DETAIL, date(2018, 6, 25), Q2_END)
        assert snap.n_estimates == 3  # 1, 2, 3 (May vintage)
        # As of 07-24, analyst 3's row speaks from its 07-02 revision date — included
        snap2 = consensus_from_detail(DETAIL, date(2018, 7, 24), Q2_END)
        assert snap2.n_estimates == 3

    def test_latest_estimate_per_analyst_wins(self):
        rows = [
            _det(1, 1.50, date(2018, 6, 1)),
            _det(1, 1.90, date(2018, 7, 10)),  # same analyst, later estimate
        ]
        snap = consensus_from_detail(rows, date(2018, 7, 24), Q2_END)
        assert snap.n_estimates == 1
        assert snap.mean == pytest.approx(1.90)

    def test_stale_estimates_dropped(self):
        rows = [_det(9, 1.00, date(2018, 1, 2))]
        with pytest.raises(NoConsensusError):
            consensus_from_detail(rows, date(2018, 7, 24), Q2_END)

    def test_wrong_period_invisible(self):
        with pytest.raises(NoConsensusError):
            consensus_from_detail(DETAIL, date(2018, 7, 24), FY_END)

    def test_dispersion_and_median(self):
        snap = consensus_from_detail(DETAIL, date(2018, 7, 24), Q2_END)
        assert snap.median == pytest.approx(1.70)
        assert snap.std is not None and snap.std > 0

    def test_single_estimate_has_no_dispersion(self):
        snap = consensus_from_detail([_det(1, 1.7, date(2018, 7, 1))], date(2018, 7, 24), Q2_END)
        assert snap.std is None


SUMMARY_ROWS = [
    {
        "ticker": "FB",
        "statpers": date(2018, 6, 14),
        "fpedats": Q2_END,
        "fpi": "6",
        "meanest": 1.71,
        "medest": 1.72,
        "stdev": 0.04,
        "numest": 30,
    },
    {
        "ticker": "FB",
        "statpers": date(2018, 7, 19),
        "fpedats": Q2_END,
        "fpi": "6",
        "meanest": 1.72,
        "medest": 1.72,
        "stdev": 0.05,
        "numest": 31,
    },
    {
        "ticker": "FB",
        "statpers": date(2018, 8, 16),
        "fpedats": Q2_END,
        "fpi": "6",
        "meanest": 1.74,
        "medest": 1.74,
        "stdev": 0.01,
        "numest": 31,
    },  # post-report
]


class TestSummaryConsensus:
    def test_latest_snapshot_at_or_before_asof(self):
        snap = consensus_from_summary(SUMMARY_ROWS, date(2018, 7, 24), Q2_END)
        assert snap.mean == pytest.approx(1.72)
        assert snap.as_of == date(2018, 7, 19)  # NOT the August restatement

    def test_no_snapshot_before_asof(self):
        with pytest.raises(NoConsensusError):
            consensus_from_summary(SUMMARY_ROWS, date(2018, 6, 1), Q2_END)


class TestMappings:
    def test_fpi_annual_vs_quarterly(self):
        assert fpi_to_period("1", date(2026, 12, 31)) == "2026FY"
        assert fpi_to_period("6", date(2026, 6, 30)) == "2026Q2"
        assert fpi_to_period("7", date(2026, 9, 30)) == "2026Q3"

    def test_split_adjustment_to_report_basis(self):
        # 4-for-1 split between estimate and report: cfacshr 4.0 -> 1.0
        assert to_report_basis(4.00, 4.0, 1.0) == pytest.approx(1.00)
        assert to_report_basis(1.00, 1.0, 1.0) == pytest.approx(1.00)
        with pytest.raises(ValueError):
            to_report_basis(1.0, 0.0, 1.0)

    def test_iclink_best_valid_score_wins(self):
        rows = [
            {
                "ticker": "FB",
                "permno": 13407,
                "sdate": date(2012, 5, 18),
                "edate": date(2030, 1, 1),
                "score": 1,
            },
            {
                "ticker": "FB",
                "permno": 99999,
                "sdate": date(2012, 5, 18),
                "edate": date(2030, 1, 1),
                "score": 4,
            },  # weak link ignored
            {
                "ticker": "FB",
                "permno": 88888,
                "sdate": date(2031, 1, 1),
                "edate": None,
                "score": 0,
            },  # not valid yet at as_of
        ]
        assert link_ibes_to_permno(rows, "FB", date(2018, 7, 24)) == 13407
        assert link_ibes_to_permno(rows, "ZZZZ", date(2018, 7, 24)) is None


class TestFactorReconstruction:
    def test_anchor_is_prior_trading_day(self):
        assert factor_anchor(date(2018, 7, 25)) == date(2018, 7, 24)
        assert factor_anchor(date(2026, 9, 8)) == date(2026, 9, 4)  # Labor Day weekend

    def test_sue_and_guidance_delta_point_in_time(self):
        fy_rows = [
            _det(11, 7.00, date(2018, 6, 15), fpedats=FY_END),
            _det(12, 7.20, date(2018, 7, 10), fpedats=FY_END),
            _det(13, 9.00, date(2018, 7, 26), fpedats=FY_END),  # post-announcement: invisible
        ]
        factors = point_in_time_factors(
            announce_date=date(2018, 7, 25),
            actual_eps=1.74,
            reporting_period_end=Q2_END,
            detail_rows=DETAIL,
            guide_midpoint=7.31,
            guided_period_end=FY_END,
            guided_detail_rows=fy_rows,
        )
        assert factors.anchor_date == date(2018, 7, 24)
        consensus = (1.70 + 1.74 + 1.66) / 3
        assert factors.eps_surprise_pct == pytest.approx((1.74 - consensus) / consensus)
        assert factors.sue == pytest.approx((1.74 - consensus) / factors.consensus.std)
        # guided consensus = mean(7.00, 7.20) — the 9.00 post-print row must not leak
        assert factors.guided_consensus.mean == pytest.approx(7.10)
        assert factors.guidance_delta == pytest.approx((7.31 - 7.10) / 7.10)

    def test_no_guide_means_no_delta(self):
        factors = point_in_time_factors(
            announce_date=date(2018, 7, 25),
            actual_eps=1.74,
            reporting_period_end=Q2_END,
            detail_rows=DETAIL,
        )
        assert factors.guidance_delta is None
        assert factors.guided_consensus is None

    def test_announcement_window_covers_staleness_horizon(self):
        start, end = announcement_window(date(2018, 7, 25))
        assert end == date(2018, 7, 25)
        assert (end - start).days == 112


GUIDANCE_ROWS = [
    {
        "ticker": "FB",
        "anndats": date(2018, 4, 25),
        "measure": "EPS",
        "prd_yr": 2018,
        "prd_mon": 12,
        "val_1": 7.00,
        "val_2": 7.30,
    },
    {
        "ticker": "FB",
        "anndats": date(2018, 7, 25),
        "measure": "EPS",
        "prd_yr": 2018,
        "prd_mon": 12,
        "val_1": 7.20,
        "val_2": 7.42,
    },
]


class TestIbesGuidance:
    def test_latest_guide_at_asof(self):
        mid = guidance_midpoint_from_ibes(GUIDANCE_ROWS, date(2018, 7, 25), 2018, 12)
        assert mid == pytest.approx(7.31)

    def test_earlier_asof_sees_earlier_guide(self):
        mid = guidance_midpoint_from_ibes(GUIDANCE_ROWS, date(2018, 5, 1), 2018, 12)
        assert mid == pytest.approx(7.15)

    def test_point_estimate_when_high_missing(self):
        rows = [
            {
                "ticker": "FB",
                "anndats": date(2018, 4, 25),
                "measure": "SAL",
                "prd_yr": 2018,
                "prd_mon": 12,
                "val_1": 55.0,
                "val_2": None,
            }
        ]
        assert guidance_midpoint_from_ibes(rows, date(2018, 5, 1), 2018, 12) == 55.0

    def test_no_guide_for_period(self):
        assert guidance_midpoint_from_ibes(GUIDANCE_ROWS, date(2018, 5, 1), 2019, 12) is None


class TestCredentialGate:
    def test_data_calls_require_credentials(self, monkeypatch):
        monkeypatch.delenv("WRDS_USERNAME", raising=False)
        provider = WRDSDataProvider()
        assert not provider.has_credentials()
        with pytest.raises(CredentialsMissing, match="WRDS_USERNAME"):
            provider.get_earnings_calendar(date(2018, 1, 1), date(2018, 12, 31))
        with pytest.raises(CredentialsMissing):
            provider.get_estimates("FB", "2018Q2")
        with pytest.raises(CredentialsMissing):
            provider.get_daily_bars("FB", date(2018, 1, 1), date(2018, 12, 31))
