"""Press-release guidance parser.

Design constraints, in order:
1. Every parsed guide carries the PERIOD it applies to ("2026FY" / "2026Q3").
   A guide without an attachable period is a parse failure, never a guess.
2. Failure is loud: anything unparseable lands in `failures` / `qualitative`
   so the screen routes it to the manual-override table — it never passes.
3. Prior guidance ("from its prior range of ...") is captured separately so
   the sandbag raise_z has a raise% to work with.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_UNIT = {
    "billion": 1e9,
    "bn": 1e9,
    "b": 1e9,
    "million": 1e6,
    "mm": 1e6,
    "m": 1e6,
    "thousand": 1e3,
    "k": 1e3,
}

_AMOUNT = r"\$\s*([\d][\d,]*(?:\.\d+)?)\s*(billion|million|thousand|bn|mm|[bmk])?\b"
_RANGE = re.compile(
    rf"(?:(?:in\s+)?(?:a\s+|the\s+)?range\s+of\s+)?{_AMOUNT}\s*(?:to|-|–|—)\s*{_AMOUNT}",  # noqa: RUF001 — releases use en/em dashes
    re.IGNORECASE,
)
_POINT = re.compile(
    rf"(?:approximately|about|around|roughly|~)\s*{_AMOUNT}",
    re.IGNORECASE,
)
_PRIOR = re.compile(
    rf"from\s+(?:its|our|the)?\s*(?:prior|previous|earlier)\s+"
    rf"(?:range\s+of|guidance\s+of|outlook\s+of|range|guidance|outlook)\s*"
    rf"(?:approximately\s*)?{_AMOUNT}(?:\s*(?:to|-|–|—)\s*{_AMOUNT})?",  # noqa: RUF001 — releases use en/em dashes
    re.IGNORECASE,
)
_FY = re.compile(r"(?:full[\s-]?year|fiscal\s+year|fiscal|FY)\s*'?(\d{4}|\d{2})?", re.IGNORECASE)
_QTR = re.compile(
    r"(?:(first|second|third|fourth)\s+quarter(?:\s+of)?\s*(\d{4})?)|(?:Q([1-4])\s*'?(\d{4}|\d{2})?)",
    re.IGNORECASE,
)
_QTR_WORD = {"first": 1, "second": 2, "third": 3, "fourth": 4}

_GUIDANCE_CUES = re.compile(
    r"guidance|outlook|(?:now\s+)?expects?|forecast|anticipates?|raising|raises?|initiating",
    re.IGNORECASE,
)
_QUALITATIVE_CUES = re.compile(
    r"expects?|anticipates?|momentum|improvement|outlook|guidance", re.IGNORECASE
)
_REVENUE_CUE = re.compile(r"revenues?|sales", re.IGNORECASE)
_EPS_CUE = re.compile(r"\bEPS\b|earnings\s+per\s+share|loss\s+per\s+share", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedGuidance:
    metric: str  # "REVENUE" | "EPS"
    period: str  # e.g. "2026FY", "2026Q3" — always attached, never inferred loosely
    low: float
    high: float
    midpoint: float
    prior_low: float | None = None
    prior_high: float | None = None
    prior_midpoint: float | None = None
    approx: bool = False
    raw_sentence: str = ""


@dataclass
class GuidanceParseResult:
    parsed: list[ParsedGuidance] = field(default_factory=list)
    qualitative: bool = False  # guidance-like language with no parsable numbers
    failures: list[str] = field(default_factory=list)

    @property
    def needs_override(self) -> bool:
        return not self.parsed and (self.qualitative or bool(self.failures))


def _to_value(num: str, unit: str | None) -> float:
    value = float(num.replace(",", ""))
    if unit:
        value *= _UNIT[unit.lower()]
    return value


def _normalize_year(raw: str | None, default_year: int) -> int:
    if not raw:
        return default_year
    year = int(raw)
    return year + 2000 if year < 100 else year


def _find_period(sentence: str, default_year: int) -> str | None:
    """Attach the guided period. FY beats quarter if both appear before the
    amount (e.g. 'full-year 2026 revenue ... second quarter results' preambles
    are handled by sentence splitting)."""
    fy = _FY.search(sentence)
    qtr = _QTR.search(sentence)
    if fy and (not qtr or fy.start() < qtr.start()):
        return f"{_normalize_year(fy.group(1), default_year)}FY"
    if qtr:
        if qtr.group(1):
            q = _QTR_WORD[qtr.group(1).lower()]
            year = _normalize_year(qtr.group(2), default_year)
        else:
            q = int(qtr.group(3))
            year = _normalize_year(qtr.group(4), default_year)
        return f"{year}Q{q}"
    return None


def _detect_metric(clause: str) -> str | None:
    """Metric owning this clause: the cue closest BEFORE the amount wins."""
    eps = [m.start() for m in _EPS_CUE.finditer(clause)]
    rev = [m.start() for m in _REVENUE_CUE.finditer(clause)]
    if eps and rev:
        return "EPS" if max(eps) > max(rev) else "REVENUE"
    if eps:
        return "EPS"
    if rev:
        return "REVENUE"
    return None


def _split_clauses(sentence: str) -> list[str]:
    """Split compound guidance sentences ('raising revenue guidance to X..Y
    ... and raising EPS guidance to A..B') so each clause has one metric."""
    parts = re.split(
        r",?\s+and\s+(?=(?:is\s+)?(?:raising|lowering|expects?|now expects?))",
        sentence,
        flags=re.IGNORECASE,
    )
    return [p for p in parts if p.strip()]


def _range_with_unit_inheritance(clause: str) -> tuple[float, float, int] | None:
    """Parse '$2.02 to $2.06 billion' — a first amount with no unit inherits
    the second's. Returns (low, high, match_end)."""
    m = _RANGE.search(clause)
    if not m:
        return None
    n1, u1, n2, u2 = m.group(1), m.group(2), m.group(3), m.group(4)
    low = _to_value(n1, u1 or u2)
    high = _to_value(n2, u2 or u1)
    if low > high:
        return None
    return low, high, m.end()


def parse_guidance(text: str, event_year: int) -> GuidanceParseResult:
    """Extract forward guidance from a press release. `event_year` anchors
    periods stated without a year ('full-year guidance' -> event's year)."""
    result = GuidanceParseResult()
    sentences = re.split(r"(?<=[a-z0-9%])\.\s+(?=[A-Z])", text)
    for sentence in sentences:
        if not _GUIDANCE_CUES.search(sentence):
            continue
        # Reiterated guidance is not a raise; skip but don't call it a failure.
        if re.search(r"reiterat|reaffirm|maintain", sentence, re.IGNORECASE):
            continue
        got_numbers = False
        for clause in _split_clauses(sentence):
            prior_m = _PRIOR.search(clause)
            prior_low = prior_high = prior_mid = None
            if prior_m:
                pn1, pu1, pn2, pu2 = prior_m.groups()
                prior_low = _to_value(pn1, pu1 or pu2)
                prior_high = _to_value(pn2, pu2 or pu1) if pn2 else prior_low
                prior_mid = (prior_low + prior_high) / 2
                clause = clause[: prior_m.start()] + clause[prior_m.end() :]

            rng = _range_with_unit_inheritance(clause)
            if rng:
                low, high, _ = rng
                approx = False
            else:
                pt = _POINT.search(clause)
                if not pt:
                    continue
                low = high = _to_value(pt.group(1), pt.group(2))
                approx = True
            got_numbers = True

            metric = _detect_metric(clause)
            if metric is None:
                result.failures.append(f"amount without metric: {clause.strip()[:120]}")
                continue
            period = _find_period(clause, event_year)
            if period is None:
                result.failures.append(f"amount without period: {clause.strip()[:120]}")
                continue
            result.parsed.append(
                ParsedGuidance(
                    metric=metric,
                    period=period,
                    low=low,
                    high=high,
                    midpoint=(low + high) / 2,
                    prior_low=prior_low,
                    prior_high=prior_high,
                    prior_midpoint=prior_mid,
                    approx=approx,
                    raw_sentence=sentence.strip()[:400],
                )
            )
        if not got_numbers and _QUALITATIVE_CUES.search(sentence):
            result.qualitative = True
    return result
