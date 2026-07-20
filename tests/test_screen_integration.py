"""End-to-end screen over the bundled fixtures. Every fixture company must land
exactly where its scenario scripts it."""

from datetime import UTC, date, datetime, time

import pytest
from sqlalchemy import select

from drifttrader.adapters.mock import MockDataProvider
from drifttrader.data.ingest import (
    resolve_unknown_timings,
    seed_guidance_history,
    sync_earnings_calendar,
    sync_estimates,
)
from drifttrader.data.models import (
    AuditLog,
    Company,
    EarningsEvent,
    Guidance,
    GuidanceOverride,
    Metric,
    ScreenResult,
)
from drifttrader.screen.quant_screen import screen_event
from drifttrader.settings import Config

WINDOW = (date(2026, 7, 13), date(2026, 7, 17))


def _decision(reaction: date) -> datetime:
    return datetime.combine(reaction, time(20, 15), tzinfo=UTC)  # 16:15 ET


@pytest.fixture
def screened(session):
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
    resolve_unknown_timings(session, provider)

    config = Config()
    results = {}
    for event in session.scalars(select(EarningsEvent)).all():
        symbol = session.get(Company, event.company_id).symbol
        results[symbol] = screen_event(
            session, provider, event, config, _decision(event.reaction_date)
        )
    return session, results


class TestScriptedOutcomes:
    def test_acme_passes_with_outsized_raise(self, screened):
        _, results = screened
        r = results["ACME"]
        assert r.passed
        assert r.eps_surprise_pct == pytest.approx(0.1478, abs=1e-3)
        assert r.sue == pytest.approx((1.32 - 1.15) / 0.05)
        assert r.revenue_surprise_pct == pytest.approx(0.0281, abs=1e-3)
        assert r.guidance_delta == pytest.approx(0.02)
        assert r.guided_period == "2026FY"
        assert r.raise_z > 3.0  # outsized vs its ~1% history

    def test_bolt_serial_sandbagger_passes_with_raise_z_near_zero(self, screened):
        _, results = screened
        r = results["BOLT"]
        assert r.passed
        assert r.guidance_delta == pytest.approx((918 - 905) / 905, abs=1e-3)
        assert abs(r.raise_z) < 0.05  # routine ~2% raise vs ~2% history

    def test_crwn_rejected_by_gap_and_fade(self, screened):
        _, results = screened
        r = results["CRWN"]
        assert not r.passed and not r.unconfirmed
        assert "gap-and-fade" in r.reject_reason
        assert r.guidance_delta is not None and r.guidance_delta > 0  # beat sold off anyway

    def test_delt_rejected_on_eps_miss(self, screened):
        _, results = screened
        r = results["DELT"]
        assert not r.passed
        assert "EPS beat below threshold" in r.reject_reason

    def test_eggo_passes_via_absolute_fallback(self, screened):
        _, results = screened
        r = results["EGGO"]
        assert r.passed
        assert r.eps_used_abs_fallback
        assert r.eps_surprise_pct is None
        assert r.eps_surprise_abs == pytest.approx(0.04)

    def test_mega_rejected_on_universe(self, screened):
        _, results = screened
        r = results["MEGA"]
        assert not r.passed and not r.unconfirmed
        assert "market cap" in r.reject_reason

    def test_flux_raise_below_consensus_rejected(self, screened):
        _, results = screened
        r = results["FLUX"]
        assert not r.passed
        assert "guidance midpoint below consensus" in r.reject_reason
        assert r.guidance_delta == pytest.approx(-0.0333, abs=1e-3)
        # it WAS a raise vs prior guide — that must not rescue it
        assert r.inputs["current_raise_pct"] == pytest.approx(0.0357, abs=1e-3)

    def test_gyro_passes_on_approximately_point_guide(self, screened):
        _, results = screened
        r = results["GYRO"]
        assert r.passed
        assert r.guidance_delta == pytest.approx((1.2e9 - 1.15e9) / 1.15e9, abs=1e-4)

    def test_halo_fy_guide_with_quarterly_only_consensus_is_unconfirmed(self, screened):
        _, results = screened
        r = results["HALO"]
        assert not r.passed
        assert r.unconfirmed
        assert "no REVENUE consensus for guided period 2026FY" in r.reject_reason

    def test_juno_qualitative_guidance_is_unconfirmed(self, screened):
        _, results = screened
        r = results["JUNO"]
        assert not r.passed
        assert r.unconfirmed
        assert "guidance unresolved" in r.reject_reason


class TestOverrideFlow:
    def test_override_clears_unconfirmed_on_rescreen(self, screened):
        session, _results = screened
        juno = session.scalars(select(Company).where(Company.symbol == "JUNO")).first()
        session.add(
            GuidanceOverride(
                company_id=juno.id,
                event_fiscal_period="2026Q2",
                guided_period="2026FY",
                metric=Metric.REVENUE,
                low=510e6,
                high=520e6,
                midpoint=515e6,
                note="CFO gave FY revenue range verbally on the call",
            )
        )
        session.flush()
        event = session.scalars(
            select(EarningsEvent).where(EarningsEvent.company_id == juno.id)
        ).first()
        r = screen_event(
            session, MockDataProvider(), event, Config(), _decision(event.reaction_date)
        )
        assert r.passed
        assert not r.unconfirmed
        assert r.guidance_from_override
        assert r.guidance_delta == pytest.approx((515 - 505) / 505, abs=1e-4)


class TestTimingResolutionInPipeline:
    def test_mega_reclassified_to_bmo_with_audit(self, screened):
        session, _ = screened
        mega = session.scalars(select(Company).where(Company.symbol == "MEGA")).first()
        event = session.scalars(
            select(EarningsEvent).where(EarningsEvent.company_id == mega.id)
        ).first()
        assert str(event.timing) == "BMO"  # press release at 07:00 ET
        assert event.timing_confirmed
        assert event.reaction_date == date(2026, 7, 14)  # was 07-15 under AMC assumption
        corrections = [
            a for a in session.scalars(select(AuditLog)).all() if a.action == "timing_corrected"
        ]
        assert len(corrections) == 1
        assert corrections[0].outputs["old_reaction_date"] == "2026-07-15"
        assert corrections[0].outputs["new_reaction_date"] == "2026-07-14"

    def test_resync_does_not_undo_correction(self, screened):
        session, _ = screened
        provider = MockDataProvider()
        sync_earnings_calendar(session, provider, *WINDOW)  # calendar still says UNKNOWN
        mega = session.scalars(select(Company).where(Company.symbol == "MEGA")).first()
        event = session.scalars(
            select(EarningsEvent).where(EarningsEvent.company_id == mega.id)
        ).first()
        assert str(event.timing) == "BMO"
        assert event.reaction_date == date(2026, 7, 14)


class TestPersistenceAndAudit:
    def test_all_subscores_persisted(self, screened):
        session, results = screened
        stored = session.scalars(select(ScreenResult)).all()
        assert len(stored) == len(results)
        acme = results["ACME"]
        for field in (
            "eps_surprise_pct",
            "sue",
            "revenue_surprise_pct",
            "guidance_delta",
            "raise_z",
            "reaction_return",
            "clv",
            "volume_ratio",
        ):
            assert getattr(acme, field) is not None
        assert acme.inputs["eps_consensus"] == 1.15  # PIT consensus, not the revision
        assert acme.decision_time is not None

    def test_guidance_rows_written(self, screened):
        session, _ = screened
        acme = session.scalars(select(Company).where(Company.symbol == "ACME")).first()
        rows = session.scalars(
            select(Guidance).where(Guidance.company_id == acme.id, Guidance.event_id.is_not(None))
        ).all()
        assert len(rows) == 1
        assert rows[0].guided_period == "2026FY"
        assert rows[0].consensus_at_time == 2.0e9
        assert rows[0].prior_midpoint == pytest.approx(1.975e9)

    def test_screen_writes_audit_rows(self, screened):
        session, results = screened
        audits = [a for a in session.scalars(select(AuditLog)).all() if a.action == "screen_result"]
        assert len(audits) == len(results)
