# Real-data audit spec (carried forward from the fixture-only Phase 3 build)

Run this the day a paid data key exists, BEFORE any real-data backtest is
trusted. `scripts/fmp_audit.py` covers steps 1-2 already; steps 3-4 below are
the additions this document pins.

## 1. Pinned mega-cap spot-checks (already scripted)

Six events with contemporaneous consensus from press coverage, including the
decisive FB Q2'18 revenue miss. See `PINNED` in `scripts/fmp_audit.py`.

## 2. Aggregate freeze fingerprints (already scripted)

Exact-match rates, null rates, lastUpdated-vs-report-date distribution,
2015→present, on whatever universe the key can reach.

## 3. Pinned DELISTED small/mid-cap spot-checks (new — requires paid key)

The strategy trades small/mid caps; survivorship is the second classic PEAD
backtest killer after consensus revision. For each name below verify:
(a) earnings rows exist with non-null epsEstimated/revenueEstimated for the
pre-delisting quarters, (b) daily bars run through the delisting date and STOP
(no zombie prices), (c) the delisted-companies endpoint lists the name with a
plausible delistedDate.

| Ticker | Company | Delisted | Notes |
|---|---|---|---|
| BBBY | Bed Bath & Beyond | 2023-05 | chapter 11; heavily covered small/mid |
| PRTY | Party City | 2023 | chapter 11, relisted later — watch for symbol reuse |
| RAD  | Rite Aid | 2023-10 | chapter 11 |
| TUP  | Tupperware | 2024 | chapter 11 |
| BIG  | Big Lots | 2024-12 | chapter 11 |

Failure mode to flag: earnings rows present but estimates all null for
delisted names → the backtest universe silently loses exactly the stocks most
likely to have been shorted-then-delisted, biasing results upward.

## 4. Revenue-consensus null-rate table, year × cap bucket (new)

For each year 2015→present, sample up to 200 reported events per market-cap
bucket (300M–1B, 1–3B, 3–10B) from the historical earnings calendar and count:

- % rows with `revenueEstimated` null
- % rows with `epsEstimated` null
- % rows with estimated == actual exactly (per field)

Deliver as a table. Decision rules (user-set, 2026-07-17):
- EPS exact-match >40% in any year = suspicious, >60% = FAIL (backfilled).
- Revenue exact-match at full precision should essentially never occur;
  frequent matches = FAIL regardless of lastUpdated.
- High null rates are coverage gaps, not fraud — but a null-rate cliff in
  small caps pre-2018 would mean the early backtest years are large-cap-only
  and must be reported as such.

## Fallbacks by outcome

- Revenue FAILS, EPS passes → EPS-only surprise gating; revenue beat becomes a
  recorded lower-confidence flag (config switch exists; never silently
  substitute revised consensus).
- EPS FAILS → stop; no subscription. Alternates with true point-in-time
  consensus: WRDS/IBES (STATPERS-dated summary snapshots + CRSP
  survivorship-free prices; institutional pricing, `adapters/wrds.py` stub is
  the integration surface) or Zacks history via a licensed reseller.
- Guidance-delta history is unreconstructible from FMP at any tier (no as-of
  estimates): config B (surprise + price only) carries the backtest gate;
  config A guidance factors on history are limited to raise-vs-prior-guide
  where press-release archives reach, with coverage stats reported per the
  year × bucket table.
