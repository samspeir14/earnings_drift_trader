"""The confirmed-triple-play quant screen. Every formula is a small pure
function (unit-tested individually); `screen_event` orchestrates and persists.

Point-in-time rules enforced here:
- Consensus reads go through point_in_time.consensus_asof(decision_time) only.
- The 20-day ADV uses bars strictly BEFORE the reaction day.
- Guidance is compared to consensus FOR THE GUIDED PERIOD — `guidance_delta`
  raises if the periods differ, so a mismatched comparison cannot happen.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from drifttrader.adapters.base import Bar, DataProvider
from drifttrader.data.db import audit
from drifttrader.data.models import (
    Company,
    EarningsEvent,
    EstimateSnapshot,
    Guidance,
    GuidanceOverride,
    Metric,
    ScreenResult,
)
from drifttrader.data.point_in_time import consensus_asof
from drifttrader.screen.guidance_parser import ParsedGuidance, parse_guidance
from drifttrader.settings import Config

log = structlog.get_logger(__name__)


class PeriodMismatchError(ValueError):
    """Guidance compared against consensus for a different period."""


# ---------- pure formula functions ----------


@dataclass(frozen=True)
class EpsCheck:
    surprise_pct: float | None
    surprise_abs: float
    used_abs_fallback: bool
    passed: bool


def eps_surprise(
    actual: float, consensus: float, small_consensus_abs: float, pct_min: float, abs_min: float
) -> EpsCheck:
    """Surprise% vs consensus; near-zero consensus flips to the absolute test."""
    surprise_abs = actual - consensus
    if abs(consensus) < small_consensus_abs:
        return EpsCheck(None, surprise_abs, True, surprise_abs >= abs_min)
    pct = surprise_abs / abs(consensus)
    return EpsCheck(pct, surprise_abs, False, pct >= pct_min)


def sue(actual: float, consensus: float, std_dev: float | None) -> float | None:
    """Standardized unexpected earnings; needs analyst dispersion."""
    if std_dev is None or std_dev <= 0:
        return None
    return (actual - consensus) / std_dev


def revenue_surprise_pct(actual: float, consensus: float) -> float | None:
    if consensus <= 0:
        return None
    return (actual - consensus) / consensus


def guidance_delta(guide: ParsedGuidance, consensus_snap: EstimateSnapshot) -> float:
    """Guide midpoint vs Street consensus FOR THE SAME PERIOD, by construction."""
    if consensus_snap.fiscal_period != guide.period:
        raise PeriodMismatchError(
            f"guide is for {guide.period}, consensus is for {consensus_snap.fiscal_period}"
        )
    if consensus_snap.consensus == 0:
        raise ValueError("zero consensus")
    return (guide.midpoint - consensus_snap.consensus) / abs(consensus_snap.consensus)


def raise_pct(midpoint: float, prior_midpoint: float | None) -> float | None:
    if prior_midpoint is None or prior_midpoint == 0:
        return None
    return midpoint / prior_midpoint - 1


def raise_z(current_raise: float | None, past_raises: list[float], min_history: int) -> float:
    """Sandbag adjustment: z-score of this raise vs the company's own history.
    Too little history (or zero variance) -> 0, per spec."""
    if current_raise is None or len(past_raises) < min_history:
        return 0.0
    std = statistics.stdev(past_raises)
    if std == 0:
        return 0.0
    return (current_raise - statistics.mean(past_raises)) / std


@dataclass(frozen=True)
class PriceConfirm:
    day_return: float
    gap_open: float
    clv: float
    volume_ratio: float
    passed: bool
    veto_reason: str | None


def clv(bar: Bar) -> float:
    """Close location value; a flat bar counts as strong (closed at high)."""
    if bar.high == bar.low:
        return 1.0
    return (bar.close - bar.low) / (bar.high - bar.low)


def price_confirmation(
    prev_close: float,
    reaction_bar: Bar,
    adv20_shares: float,
    reaction_return_min: float,
    clv_min: float,
    volume_ratio_min: float,
    gap_fade_open_min: float,
    gap_fade_close_max: float,
    gap_fade_clv_max: float,
) -> PriceConfirm:
    day_return = reaction_bar.close / prev_close - 1
    gap_open = reaction_bar.open / prev_close - 1
    bar_clv = clv(reaction_bar)
    volume_ratio = reaction_bar.volume / adv20_shares if adv20_shares > 0 else 0.0

    # Gap-and-fade veto first: a beat that sells off is rejected, no overrides.
    if gap_open >= gap_fade_open_min and (
        day_return < gap_fade_close_max or bar_clv < gap_fade_clv_max
    ):
        return PriceConfirm(day_return, gap_open, bar_clv, volume_ratio, False, "gap-and-fade veto")
    if day_return < reaction_return_min:
        return PriceConfirm(
            day_return,
            gap_open,
            bar_clv,
            volume_ratio,
            False,
            f"reaction return {day_return:.1%} < {reaction_return_min:.0%}",
        )
    if bar_clv < clv_min:
        return PriceConfirm(
            day_return, gap_open, bar_clv, volume_ratio, False, f"CLV {bar_clv:.2f} < {clv_min}"
        )
    if volume_ratio < volume_ratio_min:
        return PriceConfirm(
            day_return,
            gap_open,
            bar_clv,
            volume_ratio,
            False,
            f"volume {volume_ratio:.1f}x < {volume_ratio_min}x ADV",
        )
    return PriceConfirm(day_return, gap_open, bar_clv, volume_ratio, True, None)


def universe_check(
    company: Company,
    price: float,
    adv_notional: float,
    actual_revenue: float | None,
    announce_date,
    cfg: Config,
) -> list[str]:
    u = cfg.universe
    failures: list[str] = []
    if company.market_cap is None:
        failures.append("unknown market cap")
    elif not (u.market_cap_min <= company.market_cap <= u.market_cap_max):
        failures.append(f"market cap {company.market_cap / 1e9:.1f}B outside universe")
    if price < u.min_price:
        failures.append(f"price {price:.2f} < {u.min_price}")
    if adv_notional < u.min_adv_notional:
        failures.append(f"ADV notional {adv_notional / 1e6:.1f}M < {u.min_adv_notional / 1e6:.0f}M")
    if u.exclude_adrs and company.is_adr:
        failures.append("ADR excluded")
    if (
        u.exclude_recent_ipos
        and company.ipo_date is not None
        and (announce_date - company.ipo_date).days < u.ipo_seasoning_days
    ):
        failures.append("recent IPO excluded")
    if (
        u.exclude_pre_revenue_biotech
        and (company.industry or "").lower() == "biotechnology"
        and (actual_revenue or 0) < u.pre_revenue_max_revenue
    ):
        failures.append("pre-revenue biotech excluded")
    return failures


# ---------- orchestration ----------


def _past_raises(
    session: Session,
    company_id: int,
    metric: Metric,
    decision_time: datetime,
    exclude_period: str,
) -> list[float]:
    rows = session.scalars(
        select(Guidance).where(
            Guidance.company_id == company_id,
            Guidance.metric == metric,
            Guidance.midpoint.is_not(None),
            Guidance.prior_midpoint.is_not(None),
            Guidance.as_of < decision_time,
            Guidance.guided_period != exclude_period,
        )
    ).all()
    out = []
    for row in rows:
        pct = raise_pct(row.midpoint, row.prior_midpoint)
        if pct is not None:
            out.append(pct)
    return out


def _resolve_guidance(
    session: Session,
    company: Company,
    event: EarningsEvent,
    press_text: str | None,
    decision_time: datetime,
) -> tuple[ParsedGuidance | None, EstimateSnapshot | None, bool, bool, list[str]]:
    """Returns (guide, consensus_snap, from_override, qualitative, notes).
    The consensus lookup ALWAYS uses guide.period — a cross-period comparison
    is unrepresentable."""
    notes: list[str] = []
    qualitative = False
    guide: ParsedGuidance | None = None
    if press_text:
        parsed = parse_guidance(press_text, event_year=int(event.fiscal_period[:4]))
        qualitative = parsed.qualitative
        notes.extend(parsed.failures)
        if qualitative and not parsed.parsed:
            notes.append("qualitative guidance only (needs manual override)")
        for metric in ("REVENUE", "EPS"):
            match = next((g for g in parsed.parsed if g.metric == metric), None)
            if match is not None:
                guide = match
                break
    else:
        notes.append("no press release available")

    if guide is not None:
        snap = consensus_asof(
            session, company.id, guide.period, Metric(guide.metric), decision_time
        )
        if snap is not None:
            return guide, snap, False, qualitative, notes
        notes.append(f"no {guide.metric} consensus for guided period {guide.period}")

    override = session.scalars(
        select(GuidanceOverride)
        .where(
            GuidanceOverride.company_id == company.id,
            GuidanceOverride.event_fiscal_period == event.fiscal_period,
        )
        .order_by(GuidanceOverride.metric)  # EPS < REVENUE alphabetically; prefer REVENUE
    ).all()
    for row in sorted(override, key=lambda r: 0 if r.metric == Metric.REVENUE else 1):
        snap = consensus_asof(
            session, company.id, row.guided_period, Metric(row.metric), decision_time
        )
        if snap is None:
            notes.append(f"override exists but no consensus for {row.guided_period}")
            continue
        guide = ParsedGuidance(
            metric=str(row.metric),
            period=row.guided_period,
            low=row.low if row.low is not None else row.midpoint,
            high=row.high if row.high is not None else row.midpoint,
            midpoint=row.midpoint,
            prior_midpoint=row.prior_midpoint,
            raw_sentence=f"manual override: {row.note or ''}",
        )
        return guide, snap, True, qualitative, notes
    return None, None, False, qualitative, notes


def _upsert_guidance_row(
    session: Session,
    company: Company,
    event: EarningsEvent,
    guide: ParsedGuidance,
    delta: float,
    snap: EstimateSnapshot,
    qualitative: bool,
    from_override: bool,
) -> None:
    existing = session.scalars(
        select(Guidance).where(
            Guidance.company_id == company.id,
            Guidance.event_id == event.id,
            Guidance.metric == Metric(guide.metric),
            Guidance.guided_period == guide.period,
        )
    ).first()
    row = existing or Guidance(
        company_id=company.id,
        event_id=event.id,
        metric=Metric(guide.metric),
        guided_period=guide.period,
    )
    row.low, row.high, row.midpoint = guide.low, guide.high, guide.midpoint
    row.prior_low, row.prior_high = guide.prior_low, guide.prior_high
    row.prior_midpoint = guide.prior_midpoint
    row.consensus_at_time = snap.consensus
    row.guidance_delta = delta
    row.qualitative_only = qualitative
    row.manual_override = from_override
    row.raw_text = guide.raw_sentence
    if existing is None:
        session.add(row)


def screen_event(
    session: Session,
    provider: DataProvider,
    event: EarningsEvent,
    config: Config,
    decision_time: datetime,
) -> ScreenResult:
    """Run the full quant screen for one earnings event and persist the result."""
    s = config.screen
    company = session.get(Company, event.company_id)
    symbol = company.symbol
    failures: list[str] = []
    guidance_failures: list[str] = []  # kept apart so config B can ignore them
    unconfirmed = False

    # --- bars: everything before reaction day is fair game; ADV uses the 20
    # sessions strictly before it.
    bars = provider.get_daily_bars(
        symbol, event.reaction_date - timedelta(days=120), event.reaction_date
    )
    reaction_bar = bars[-1] if bars and bars[-1].bar_date == event.reaction_date else None
    prior_bars = [b for b in bars if b.bar_date < event.reaction_date]
    adv_window = prior_bars[-config.universe.adv_window_days :]
    adv20_shares = sum(b.volume for b in adv_window) / len(adv_window) if adv_window else 0.0
    adv20_notional = (
        sum(b.volume * b.close for b in adv_window) / len(adv_window) if adv_window else 0.0
    )
    prev_close = prior_bars[-1].close if prior_bars else 0.0

    # --- universe. Providers with point-in-time data refine two inputs the
    # static Company row can't supply honestly: market cap as of the day before
    # the reaction (profile caps are today's — lookahead), and the unadjusted
    # close for the $5 gate (split-adjusted series inflate pre-reverse-split
    # prices). Absent the hooks, profile cap and adjusted close apply as before.
    mcap_at = getattr(provider, "market_cap_at", None)
    if callable(mcap_at):
        pit_cap = mcap_at(symbol, event.reaction_date)
        if pit_cap is not None:
            company.market_cap = pit_cap
    gate_price = prev_close
    raw_close_before = getattr(provider, "raw_close_before", None)
    if callable(raw_close_before):
        raw = raw_close_before(symbol, event.reaction_date)
        if raw is not None:
            gate_price = raw
    failures += universe_check(
        company, gate_price, adv20_notional, event.actual_revenue, event.announce_date, config
    )

    # --- EPS beat (point-in-time consensus only)
    eps_snap = consensus_asof(session, company.id, event.fiscal_period, Metric.EPS, decision_time)
    eps_check = None
    sue_val = None
    if event.actual_eps is None:
        failures.append("no actual EPS")
    elif eps_snap is None:
        failures.append("no EPS consensus visible at decision time")
    else:
        eps_check = eps_surprise(
            event.actual_eps,
            eps_snap.consensus,
            s.eps_small_consensus_abs,
            s.eps_surprise_min_pct,
            s.eps_abs_surprise_min,
        )
        sue_val = sue(event.actual_eps, eps_snap.consensus, eps_snap.std_dev)
        if not eps_check.passed:
            failures.append("EPS beat below threshold")

    # --- revenue beat. When require_revenue_beat is off (audit fallback:
    # revenue consensus failed the freeze audit), the surprise is still
    # computed and recorded as lower-confidence but never gates.
    rev_snap = consensus_asof(
        session, company.id, event.fiscal_period, Metric.REVENUE, decision_time
    )
    rev_pct = None
    rev_gate_notes: list[str] = []
    if event.actual_revenue is None:
        rev_gate_notes.append("no actual revenue")
    elif rev_snap is None:
        rev_gate_notes.append("no revenue consensus visible at decision time")
    else:
        rev_pct = revenue_surprise_pct(event.actual_revenue, rev_snap.consensus)
        if rev_pct is None or rev_pct < s.revenue_surprise_min_pct:
            rev_gate_notes.append("revenue beat below threshold")
    if s.require_revenue_beat:
        failures += rev_gate_notes

    # --- guidance raise vs consensus (same period, by construction)
    release = provider.get_press_release(symbol, event.fiscal_period)
    guide, guide_snap, from_override, qualitative, guidance_notes = _resolve_guidance(
        session, company, event, release.text if release else None, decision_time
    )
    delta = None
    current_raise = None
    if guide is not None and guide_snap is not None:
        delta = guidance_delta(guide, guide_snap)
        current_raise = raise_pct(guide.midpoint, guide.prior_midpoint)
        _upsert_guidance_row(
            session, company, event, guide, delta, guide_snap, qualitative, from_override
        )
        if delta <= s.guidance_delta_min:
            guidance_failures.append(f"guidance midpoint below consensus ({delta:.1%})")
    else:
        # Unresolved guidance NEVER silently passes: with everything else clean
        # the candidate is flagged unconfirmed pending a manual override.
        unconfirmed = True  # revoked below if any non-guidance gate also failed
        guidance_failures.append(
            "guidance unresolved: " + ("; ".join(guidance_notes) or "not stated")
        )

    # --- sandbag adjustment
    z = 0.0
    if guide is not None:
        z = raise_z(
            current_raise,
            _past_raises(session, company.id, Metric(guide.metric), decision_time, guide.period),
            s.raise_z_min_history,
        )

    # --- price confirmation
    confirm = None
    price_failures: list[str] = []
    if reaction_bar is None or not prior_bars:
        price_failures.append("no reaction-day bar")
    else:
        confirm = price_confirmation(
            prev_close,
            reaction_bar,
            adv20_shares,
            s.reaction_return_min,
            s.clv_min,
            s.volume_ratio_min,
            s.gap_fade_open_min,
            s.gap_fade_close_max,
            s.gap_fade_clv_max,
        )
        if not confirm.passed:
            price_failures.append(confirm.veto_reason or "price confirmation failed")

    non_guidance_failures = failures + price_failures
    all_failures = failures + guidance_failures + price_failures
    passed = not all_failures
    passed_ex_guidance = not non_guidance_failures
    if non_guidance_failures:
        unconfirmed = False  # a hard gate failed; guidance ambiguity is moot
    result = ScreenResult(
        event_id=event.id,
        eps_surprise_pct=eps_check.surprise_pct if eps_check else None,
        eps_surprise_abs=eps_check.surprise_abs if eps_check else None,
        eps_used_abs_fallback=eps_check.used_abs_fallback if eps_check else False,
        sue=sue_val,
        revenue_surprise_pct=rev_pct,
        guidance_delta=delta,
        guided_period=guide.period if guide else None,
        guidance_from_override=from_override,
        raise_z=z,
        reaction_return=confirm.day_return if confirm else None,
        clv=confirm.clv if confirm else None,
        volume_ratio=confirm.volume_ratio if confirm else None,
        passed=passed,
        passed_ex_guidance=passed_ex_guidance,
        unconfirmed=unconfirmed,
        reject_reason="; ".join(all_failures) if all_failures else None,
        decision_time=decision_time,
        inputs={
            "symbol": symbol,
            "fiscal_period": event.fiscal_period,
            "eps_consensus": eps_snap.consensus if eps_snap else None,
            "eps_consensus_as_of": eps_snap.as_of.isoformat() if eps_snap else None,
            "rev_consensus": rev_snap.consensus if rev_snap else None,
            "revenue_gate_enforced": s.require_revenue_beat,
            "revenue_gate_notes": rev_gate_notes,
            "guide_midpoint": guide.midpoint if guide else None,
            "guide_consensus": guide_snap.consensus if guide_snap else None,
            "current_raise_pct": current_raise,
            "gap_open": confirm.gap_open if confirm else None,
            "adv20_shares": adv20_shares,
            "adv20_notional": adv20_notional,
            "prev_close": prev_close,
            "guidance_notes": guidance_notes,
        },
    )
    session.add(result)
    audit(
        session,
        actor="screen.screen_event",
        action="screen_result",
        inputs={
            "symbol": symbol,
            "fiscal_period": event.fiscal_period,
            "decision_time": decision_time.isoformat(),
        },
        outputs={
            "passed": passed,
            "unconfirmed": unconfirmed,
            "reject_reason": result.reject_reason,
        },
    )
    log.info(
        "screened",
        symbol=symbol,
        passed=passed,
        unconfirmed=unconfirmed,
        reason=result.reject_reason,
    )
    return result
