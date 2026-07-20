# DriftTrader

## STATUS: ARCHIVED — RESEARCH COMPLETE (2026-07-20, tag `v1.0-final`)

The strategy was killed at the Phase 3 gate on real data. On the clean
2022-01→2026-07 window (FMP Premium, audited, cached offline), config B lost
−14.14% / +1.02% against SPY total-return's +65.38%, and the pre-registered
event study on all 3,210 qualifying events found significant **anti-drift**:
−1.29% mean SPY-adjusted at 40 trading days net of costs (t = −4.19), worse
than the unscreened baseline — the screen selected *against* returns in this
era. Forensics confirmed the simulator was correct: the events lose, not the
code. Pre-2022 FMP history was separately ruled unusable (revenue-estimate
backfill, survivorship gaps, ticker-reuse splices). Full story, findings, and
what this result does **not** prove: **[docs/POSTMORTEM.md](docs/POSTMORTEM.md)**.
No scheduled jobs, no live API dependencies; everything below runs offline.

---

Long-only equity system trading **post-earnings announcement drift (PEAD)** on
US small/mid caps, with an NLP layer (earnings calls + SEC filings) that
re-ranks and can veto candidates. Stock only — no options, no shorting, no
margin. Alpaca paper first; live mode is hard-gated.

## Status: Phase 3 gate — FAIL (project archived at 3 of 6 phases)

| Phase | Gate | Status |
|---|---|---|
| 1. Skeleton: config, DB, adapters + mocks, calendar sync | tests green | ✅ |
| 2. Quant screen + point-in-time store + guidance parser | — | ✅ |
| 3. Backtester + reports | **show quant-only backtest; stop if no edge after costs** | ❌ GATE FAIL on real data (2026-07-17); event study DEAD (2026-07-20) — see [docs/POSTMORTEM.md](docs/POSTMORTEM.md) |
| 4. NLP module + ablation backtest | **show ablation** | not reached — archived |
| 5. Paper execution on VPS (≥1 full earnings season) | — | not reached — archived |
| 6. Live mode + dashboard | **explicit approval required** | not reached — archived |

## Quick start (offline, no keys needed)

```bash
make setup     # uv venv + editable install
make test      # 209 tests, no network
make demo      # sync fixture earnings calendar into SQLite and print it
.venv/bin/drifttrader screen --mock    # full quant screen over the fixtures
make backtest  # event-driven backtest: configs A+B, T-bill+SPY idle cash, SPY benchmark
```

The backtester is data-source-agnostic (engine consumes only the adapter
protocols + DB): `--live-data` swaps in the FMP adapter, and
`adapters/wrds.py` stubs the WRDS/IBES integration surface for true
point-in-time consensus. Fixture scenarios exercised end-to-end: a mid-hold
delisting (no-lookahead detection after 3 missing sessions), a one-day halt,
an earnings date that moves after entry (daily calendar recheck honors it),
a regime blackout (SPY<200DMA + VIX>30) blocking exactly the entry that lands
inside it, trailing stops, holiday-aware pre-earnings exits, sector caps, and
a 1%-of-ADV20 liquidity cap.

`make demo` uses bundled fixture data (six fake companies with scripted
reaction-day behavior: strong confirms, a gap-and-fade, a miss, a Friday AMC
reporter) so the whole pipeline runs with zero API keys.

## Layout

```
config/config.yaml        every strategy threshold (spec defaults), no secrets
src/drifttrader/
  adapters/               fmp.py, edgar.py, alpaca.py, mock.py (+ fixtures/)
  data/                   models.py (15 tables), db.py, point_in_time.py,
                          trading_calendar.py, ingest.py
  screen/ nlp/ portfolio/ backtest/    (phases 2–4)
  execution/safety.py     order gauntlet, circuit breaker (pure functions)
  ops/                    scheduler.py, killswitch.py, notify.py
  cli.py                  drifttrader init-db | sync-calendar | calendar | kill
tests/                    pytest, mock adapters only, no network
docker/                   Dockerfile + compose (fleshed out in Phase 5)
```

## Core disciplines (enforced in code, not convention)

- **Point-in-time**: consensus estimates are append-only snapshots with
  `as_of` timestamps. `point_in_time.consensus_asof()` is the only read path,
  and it cannot see post-announcement revisions
  (`tests/test_point_in_time.py`, `tests/test_ingest.py`).
- **BMO/AMC**: AMC on day T → reaction day T+1; BMO on day T → reaction day T.
  UNKNOWN timing gets the conservative AMC rule *only until resolution*: once
  the press release exists, its timestamp is definitive — before 09:30 ET =
  BMO, after 16:00 ET = AMC (during-hours releases apply the AMC rule, noted).
  The event is reclassified, its reaction day recomputed, and the correction
  audit-logged (`ingest.resolve_unknown_timings`); a later calendar re-sync
  can never downgrade a resolved timing back to UNKNOWN. Weekend/holiday rolls
  handled by an internal NYSE calendar (`data/trading_calendar.py`); one-off
  closures (mourning days) are a documented limitation.
- **Guidance discipline**: every parsed guide carries the period it applies to
  ("2026FY"/"2026Q3"); `guidance_delta` compares against consensus **for that
  period only** and raises on mismatch — cross-period comparison is
  unrepresentable. Unparseable or qualitative guidance never silently passes:
  the candidate is flagged UNCONFIRMED and routed to the `guidance_overrides`
  table (`drifttrader add-override`), and a rescreen picks the override up.
- **Screen audit**: every sub-score (EPS surprise%/abs + fallback flag, SUE,
  revenue surprise, guidance_delta + guided period, raise_z, reaction return,
  CLV, volume ratio) persists to `screen_results` with the decision inputs
  (including which consensus snapshot was used) in JSON. The 20-day ADV is
  computed from bars strictly before the reaction day.
- **Safety before orders**: `LIVE_TRADING=false` default; live requires the
  env flag **and** the typed phrase `"I understand this trades real money"`
  (`adapters/alpaca.py`). KILL file halts new orders (`drifttrader kill`).
  Order gauntlet: notional cap, max 1 order/symbol/day, 2% decision-price
  drift rejection, circuit breaker blocks new entries only — it never
  auto-liquidates (`execution/safety.py`).
- **Trailing stop interpretation**: −15% measured from the highest close since
  entry (initialized at entry price), so it behaves as a plain stop-loss on
  day 1 and trails thereafter.
- **Audit**: every ingest/decision writes `audit_log` with its inputs.

## Data lanes for the Phase 3 gate report

Two candidate sources; the choice is deferred. Lane-entry commands:

```bash
# FMP lane (audit-first, unchanged):
.venv/bin/python scripts/fmp_audit.py
# WRDS lane (once registration is approved and WRDS_USERNAME is in .env):
.venv/bin/python scripts/wrds_smoke.py
```

**If the WRDS lane wins**, the gate report changes in three ways:

1. **Config A becomes fully point-in-time.** `guidance_delta` is computed
   against IBES consensus as of the trading day BEFORE each announcement
   (`ibes_transforms.point_in_time_factors`, unit-tested against IBES-shaped
   fixtures), with the guide side from the IBES Guidance file — no
   press-release parsing needed for history. SUE uses IBES per-snapshot
   estimate dispersion. The FMP-lane caveat ("gate rests on config B")
   disappears.
2. **Delisting stops being an assumption.** CRSP `dsedelist` delisting
   returns replace the `recovery x last close` model that the report's
   sensitivity section quantifies today.
3. **Survivorship is handled at the source** (CRSP includes dead tickers)
   rather than via the delisted-companies endpoint checks in
   docs/data_audit_spec.md.

Remains fixture-only until either lane goes live: press-release **text**
parsing coverage for raise_z on historical events in the FMP lane (WRDS lane
replaces it with IBES Guidance history), the NLP module (Phase 4), and the
BMO/AMC resolution path for events where IBES `anntims` is unpopulated.
All WRDS network access is gated behind `WRDS_USERNAME` — without credentials
every data call raises `CredentialsMissing`; the transform layer
(`adapters/ibes_transforms.py`) runs and is tested with zero network.

## Configuration

Strategy thresholds: `config/config.yaml`. Secrets: copy `.env.example` →
`.env`. Keys you'll eventually need: FMP (data + transcripts), Alpaca paper
keys, Telegram bot token + chat id. EDGAR is free (set a descriptive
`EDGAR_USER_AGENT` with your email — SEC policy).

**Postgres upgrade path**: set `DATABASE_URL=postgresql+psycopg://...` and add
`psycopg[binary]` to dependencies. Models use only portable column types; no
SQLite-isms outside `db.py`'s pragma hook.

## VPS runbook (target: <15 min; finalized in Phase 5)

1. Fresh Ubuntu 24.04: `apt install docker.io docker-compose-v2 git`
2. Clone repo, `cp .env.example .env`, fill in keys
3. `docker compose -f docker/docker-compose.yml build`
4. `docker compose -f docker/docker-compose.yml run --rm drifttrader sync-calendar`
5. Phase 5 adds the scheduler service (07:00 calendar sync, 16:15 reaction
   scoring, 20:00 NLP rescore + staging, 09:20 submit, 16:20 exits, Sunday
   universe refresh — all ET) and the daily Telegram summary.

## Known data pitfalls handled / to handle

- BMO/AMC misclassification → `timing_confirmed` flag, UNKNOWN treated as AMC (done)
- Consensus revision leakage → as-of snapshots (done)
- Transcript lag → `TranscriptProvider.get_transcript(as_of=...)` + retry
  schedule in config; candidates can be scored quant-only at 16:15 and
  NLP-rescored at 20:00 (adapter support done; retry loop in Phase 4)
- Guidance given only qualitatively → routed to NLP inference with
  `low_confidence` flag; `manual_override` column for messy parses (schema done,
  parser in Phase 2)
- Splits/dividends → adjusted closes from provider (FMP `adjClose`)
- Survivorship bias: FMP's calendar covers delisted names imperfectly —
  backtest results will note this limit; ticker changes handled by CIK mapping
  where available
- Holidays/halts → NYSE calendar; halts mid-hold to be handled in exit logic (Phase 2/5)
