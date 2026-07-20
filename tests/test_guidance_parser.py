from drifttrader.screen.guidance_parser import parse_guidance

ACME_TEXT = (
    "Acme reported second quarter 2026 revenue of $512 million and diluted EPS of $1.32. "
    "The company is raising its full-year 2026 revenue guidance to a range of $2.02 to "
    "$2.06 billion, from its prior range of $1.95 to $2.00 billion, and raising full-year "
    "EPS guidance to $5.10 to $5.30."
)


class TestRangeParsing:
    def test_range_with_prior_and_unit_inheritance(self):
        result = parse_guidance(ACME_TEXT, event_year=2026)
        rev = next(g for g in result.parsed if g.metric == "REVENUE")
        assert rev.period == "2026FY"
        assert rev.low == 2.02e9 and rev.high == 2.06e9  # $2.02 inherited 'billion'
        assert rev.midpoint == 2.04e9
        assert rev.prior_midpoint == 1.975e9

    def test_compound_sentence_yields_both_metrics(self):
        result = parse_guidance(ACME_TEXT, event_year=2026)
        eps = next(g for g in result.parsed if g.metric == "EPS")
        assert eps.period == "2026FY"  # year inherited from event
        assert eps.low == 5.10 and eps.high == 5.30
        assert eps.prior_midpoint is None

    def test_reported_results_not_mistaken_for_guidance(self):
        result = parse_guidance(ACME_TEXT, event_year=2026)
        # $512M / $1.32 actuals must not appear as guides
        assert all(g.midpoint not in (512e6, 1.32) for g in result.parsed)

    def test_plain_range_without_the_word_range(self):
        text = "The company is initiating full-year 2026 revenue guidance of $800 to $820 million."
        result = parse_guidance(text, event_year=2026)
        assert len(result.parsed) == 1
        g = result.parsed[0]
        assert (g.low, g.high, g.period) == (800e6, 820e6, "2026FY")


class TestPointEstimates:
    def test_approximately_point_estimate(self):
        text = "The company now expects full-year 2026 revenue of approximately $1.2 billion."
        result = parse_guidance(text, event_year=2026)
        assert len(result.parsed) == 1
        g = result.parsed[0]
        assert g.low == g.high == g.midpoint == 1.2e9
        assert g.approx is True
        assert g.period == "2026FY"

    def test_point_estimate_with_prior_outlook(self):
        text = (
            "The company now expects full-year 2026 revenue of approximately $252 million, "
            "up from its prior outlook of approximately $246 million."
        )
        result = parse_guidance(text, event_year=2026)
        g = result.parsed[0]
        assert g.midpoint == 252e6
        assert g.prior_midpoint == 246e6


class TestPeriodAttachment:
    def test_quarter_period(self):
        text = "For the third quarter of 2026, the company expects revenue of $150 to $160 million."
        result = parse_guidance(text, event_year=2026)
        assert result.parsed[0].period == "2026Q3"

    def test_q_notation(self):
        text = "The company expects Q4 2026 revenue of approximately $180 million."
        result = parse_guidance(text, event_year=2026)
        assert result.parsed[0].period == "2026Q4"

    def test_missing_period_is_a_failure_not_a_guess(self):
        text = "The company expects revenue of approximately $500 million."
        result = parse_guidance(text, event_year=2026)
        assert result.parsed == []
        assert any("without period" in f for f in result.failures)
        assert result.needs_override

    def test_missing_metric_is_a_failure(self):
        text = "The company expects full-year 2026 results of approximately $500 million."
        result = parse_guidance(text, event_year=2026)
        assert result.parsed == []
        assert any("without metric" in f for f in result.failures)


class TestQualitativeAndEdgeCases:
    def test_qualitative_guidance_flagged(self):
        text = (
            "We expect continued strong momentum and meaningful margin improvement in the "
            "second half of the year."
        )
        result = parse_guidance(text, event_year=2026)
        assert result.parsed == []
        assert result.qualitative
        assert result.needs_override

    def test_reiterated_guidance_ignored(self):
        text = "The company reiterates its full-year 2026 revenue guidance of $370 to $390 million."
        result = parse_guidance(text, event_year=2026)
        assert result.parsed == []
        assert not result.needs_override  # reiteration is not a parse failure

    def test_no_guidance_at_all(self):
        text = "Revenue was $100 million. EPS was $0.50. The board declared a dividend."
        result = parse_guidance(text, event_year=2026)
        assert result.parsed == []
        assert not result.qualitative
