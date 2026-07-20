"""Cross-sectional ranking of screened candidates into a buy list.

Composite weights come from config; components missing at ranking time (NLP in
Phases 1-3, guidance factors in config B) are dropped and the remaining weights
renormalized — never silently zero-filled.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class RankInput:
    symbol: str
    sector: str | None
    sue: float | None
    eps_surprise_pct: float | None  # SUE fallback when dispersion was missing
    guidance_delta: float | None
    raise_z: float | None
    reaction_return: float
    clv: float
    volume_ratio: float


@dataclass
class RankedCandidate:
    symbol: str
    sector: str | None
    composite: float
    components: dict[str, float] = field(default_factory=dict)


def _pct_ranks(values: list[float]) -> list[float]:
    """Percentile ranks in [0, 1] with ties averaged; a single element ranks 0.5."""
    n = len(values)
    if n == 1:
        return [0.5]
    order = sorted(range(n), key=lambda i: values[i])
    ranks = [0.0] * n
    pos = 0
    while pos < n:
        tie_end = pos
        while tie_end + 1 < n and values[order[tie_end + 1]] == values[order[pos]]:
            tie_end += 1
        avg = (pos + tie_end) / 2 / (n - 1)
        for k in range(pos, tie_end + 1):
            ranks[order[k]] = avg
        pos = tie_end + 1
    return ranks


def rank_candidates(
    candidates: list[RankInput],
    weights: dict[str, float],
    include_guidance: bool = True,
) -> list[RankedCandidate]:
    """Rank by weighted percentile scores. `weights` uses config keys
    (sue_rank, guidance_delta_rank, raise_z_rank, price_confirm_strength,
    nlp_score); absent components are dropped and weights renormalized."""
    if not candidates:
        return []

    surprise = [c.sue if c.sue is not None else (c.eps_surprise_pct or 0.0) for c in candidates]
    factors: dict[str, list[float]] = {"sue_rank": _pct_ranks(surprise)}
    if include_guidance:
        factors["guidance_delta_rank"] = _pct_ranks(
            [c.guidance_delta if c.guidance_delta is not None else 0.0 for c in candidates]
        )
        factors["raise_z_rank"] = _pct_ranks(
            [c.raise_z if c.raise_z is not None else 0.0 for c in candidates]
        )
    price_strength = [
        (a + b + c) / 3
        for a, b, c in zip(
            _pct_ranks([c.reaction_return for c in candidates]),
            _pct_ranks([c.clv for c in candidates]),
            _pct_ranks([c.volume_ratio for c in candidates]),
            strict=True,
        )
    ]
    factors["price_confirm_strength"] = price_strength

    active = {k: weights[k] for k in factors if weights.get(k, 0) > 0}
    total = sum(active.values())
    if total <= 0:
        raise ValueError("no active ranking weights")

    ranked = []
    for i, cand in enumerate(candidates):
        components = {k: factors[k][i] for k in active}
        composite = sum(w * components[k] for k, w in active.items()) / total
        ranked.append(
            RankedCandidate(
                symbol=cand.symbol,
                sector=cand.sector,
                composite=composite,
                components=components,
            )
        )
    ranked.sort(key=lambda r: r.composite, reverse=True)
    return ranked
