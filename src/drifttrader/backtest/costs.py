"""Execution-cost and order-feasibility arithmetic. Pure functions."""

from __future__ import annotations


def fill_price(reference: float, side: str, commission_bps: float, slippage_bps: float) -> float:
    """Reference price adjusted for per-side costs: buys pay up, sells receive less."""
    adj = (commission_bps + slippage_bps) / 10_000
    return reference * (1 + adj) if side == "buy" else reference * (1 - adj)


def chase_ok(open_price: float, decision_price: float, max_chase_pct: float) -> bool:
    """Limit-on-open discipline: cancel if the open exceeds the decision price
    by more than the chase band."""
    if decision_price <= 0:
        return False
    return open_price <= decision_price * (1 + max_chase_pct)


def liquidity_capped_notional(
    target_notional: float, adv20_notional: float, max_adv_fraction: float
) -> float:
    """Cap order notional at a fraction of 20-day ADV (default 1%).
    Returns the allowed notional, possibly scaled down to the cap."""
    cap = adv20_notional * max_adv_fraction
    return min(target_notional, cap)
