# DriftTrader — Postmortem

**Date:** 2026-07-20 · **Final state:** ARCHIVED, tag `v1.0-final` · **Outcome:** Phase 3 gate FAIL, event study DEAD per pre-registered standard. No live deployment. Project concluded by owner decision after reading the gate report, forensics, and event study.

---

## 1. Thesis

Long-only post-earnings announcement drift (PEAD) on US small/mid caps ($300M–$10B): buy earnings events with an EPS + revenue beat, raised/positive guidance, confirmed by reaction-day price and volume; rank by surprise magnitude and confirmation strength; hold up to 60 calendar days with a 15% trailing stop and a pre-earnings exit; strict point-in-time discipline; all costs modeled. Planned Phase 4 added an NLP layer (call transcripts, filings) to re-rank and veto. Hard phase gates: no phase advances without showing the owner the gate artifact.

## 2. Architecture (as built, phases 1–3)

- **Data layer:** `DataProvider` protocol; adapters for FMP `/stable`, an offline FMP SQLite cache, deterministic mock fixtures, and WRDS/IBES stubs (engine proven data-source-agnostic). Point-in-time store for estimates/screens; ingest with BMO/AMC timing resolution and guidance-period attachment.
- **Screen:** config A (full spec: EPS+revenue surprise, guidance vs consensus, price/volume confirmation) and config B (surprise + price only, no guidance). Universe gates on PIT market cap and unadjusted $5 price.
- **Backtest engine:** event-driven; stages at 16:15 on reaction day, fills limit-on-open at T+1 with a 2% chase band; marks at close; trailing-stop signals on close, executes next open; handles delistings (3 missing sessions → last close × recovery), halts, moved earnings dates, ad-hoc market closures; idle cash in T-bills or SPY; 5+10 bps per side.
- **Safety (live rails, never deployed):** order sanity caps, decision-price drift rejection, intraday/HWM drawdown circuit breaker with paging.
- 209 tests, offline-deterministic; ruff-clean; ~10.1k lines of Python (5.1k src, 2.3k tests, 2.6k scripts).

## 3. The three data audits

| # | Date | Source | Verdict |
|---|---|---|---|
| 1 | 2026-07-17 | FMP free tier | **AMBIGUOUS** — recent-window estimate freeze clean (0/24 exact matches, misses preserved), but 2015–2021 pins and small/mid history unreachable behind the paywall |
| 2 | 2026-07-17 | FMP Premium (946 calls) | **EPS PASS / revenue FAIL / survivorship FAIL pre-2022** |
| 3 | 2026-07-20 | Post-gate forensics on the cache | **CLEAN** — no engine or data-handling defect behind the FAIL |

Audit 2 detail (raw output: `docs/audit_runs/fmp_audit_premium_2026-07-17T195249.txt`, sha256[:16] `e26febe3fcf0bfa2`):

- **EPS consensus frozen — PASS.** 6.3% cent-resolution exact estimate==actual matches over 8,871 bucketed events (plausible for cent-quantized EPS); 5/6 pinned mega-cap events sit at contemporaneous consensus under a split-neutral ratio mapping.
- **Revenue consensus — FAIL.** The decisive pin: FB Q2 2018 `revenueEstimated` 13.079B sits *below* the 13.231B actual — the real contemporaneous Street consensus was ~13.36B and the quarter was a famous miss; an estimate below the actual on that event is post-hoc contamination. Supporting: AMZN Q1 2015 revenue estimate equals the actual **to the dollar**; full-precision revenue exact matches run 2–8%/yr concentrated 2019–2021, where they should essentially never occur.
- **Survivorship — FAIL pre-2022.** Delisted-companies list has 9 rows for 2015 vs ~1,800/yr recently; earnings-calendar windows walled before ~2022 even on Premium; and BBBY's entire history (bars, profile CIK, earnings dates) had been silently replaced by Overstock's via ticker reuse — the real Bed Bath & Beyond was unreachable under any symbol. (PRTY/RAD/TUP/BIG pins were clean.)

**Consequence:** owner approved a reduced scope — 2022-01→present on the clean window, EPS-only gating (`screen.require_revenue_beat: false`, the pre-agreed fallback) — and a 44,578-call bulk cache (`data/fmp_cache.sqlite`, sha256[:16] `b583b7fc48432847`; 266,961 events, 7.0M bars, PIT market caps, unadjusted closes, T-bill yields, SPY dividends) so every subsequent run was offline and reproducible.

## 4. Phase 3 gate: FAIL (2026-07-17)

Full report: `docs/gate_reports/gate_report_2026-07-17T223809.txt`. Window 2022-01-03 → 2026-07-17, $10k, all costs. Standard: config B must beat SPY **total-return** on return AND Sharpe on **both** idle-cash variants, with margin (+5pp / +0.25); marginal = FAIL.

| | total return | Sharpe | max DD | trades |
|---|---|---|---|---|
| B / T-bill idle | −14.14% | −1.36 | −18.39% | 29 (thin) |
| B / SPY-parked | +1.02% | −0.13 | −27.85% | 111 |
| SPY total-return | +65.38% | 0.49 | −24.50% | |

Config A took zero trades: FMP keeps no as-of estimate vintages and no press releases, so the guidance gate can never resolve — stated, not papered over. The spec's HWM circuit breaker, enforced in-backtest, held the T-bill variant out of the market from spring 2022 (see §6c).

## 5. The event-study kill (2026-07-20)

Pre-registered before the run, executed once, no iteration: **ALIVE iff the qualifying set's 40-trading-day SPY-adjusted mean, net of 30 bps round trip, is > +0.5% with t ≥ 2.** All 3,210 config-B qualifying events (3,208 with a T+1 entry bar), entry at T+1 open exactly as the sim, horizons on SPY's bar calendar, delisted names carry their last close. Full report: `docs/event_studies/event_study_2026-07-20.txt`.

**Qualifying events (config-B pass), SPY-adjusted, net of 30 bps:**

| horizon | n | mean | median | t | % pos | gross mean |
|---|---|---|---|---|---|---|
| 5d | 3,208 | −0.727% | −0.848% | −5.51 | 44.2% | −0.427% |
| 10d | 3,206 | −0.795% | −1.049% | −4.74 | 44.4% | −0.495% |
| 20d | 3,203 | −0.652% | −1.327% | −2.95 | 45.4% | −0.352% |
| 30d | 3,202 | −1.156% | −2.076% | −4.30 | 43.7% | −0.856% |
| **40d** | **3,183** | **−1.293%** | **−2.496%** | **−4.19** | **42.8%** | −0.993% |
| 60d | 3,023 | −2.116% | −3.371% | −5.32 | 40.8% | −1.816% |

**All screened events (baseline, n≈78k):** 40d mean −0.702% (t −4.49), 60d −1.450% — the qualifying set is *worse* than the baseline at nearly every horizon.

**Selection check (40d net):** sim-taken 29 → −9.71%; circuit-breaker-excluded 2,285 → −1.81%; max-positions-excluded 81 → −2.49%; regime-excluded 782 → +0.64% (t 0.9). The breaker did not conceal a winning strategy.

**VERDICT: DEAD.** Mean −1.293% against a +0.5% requirement; t −4.19 against +2. Significantly negative, not marginal.

## 6. Forensics summary (ran before the event study; CLEAN)

`docs/forensics/trade_forensics_2026-07-20.txt`: both gate runs reproduced row-for-row from identical code; every entry fill equals the cached T+1 open × 1.0015 and every exit fill the cached exit-day open × 0.9985; every stop input equals the cached closes (stops, fills, marks all on the single split-adjusted bars table; zero mid-hold splits); every exit date and reason reproduced by an independent bar-level replay outside the engine. The apparent anomalies were real market behavior: ACCD's −17% two-day trade collapsed to 18 cents above the stop on entry day itself; WAL's −22% versus a −15% stop is the First Republic collapse gapping through the stop between the signal close and the next open. **The strategy lost because the events lose, not because the simulator was wrong.**

## 7. Findings

**(a) FMP pre-2022 history is contaminated and survivorship-biased.** Revenue estimates are backfilled toward (or exactly onto) actuals — FB Q2'18 flipped from a real-world miss to an apparent beat; AMZN Q1'15 matches to the dollar. Delisted coverage collapses before 2021 and reused tickers silently splice the successor's history over the corpse's (BBBY→Overstock). Any backtest naively keyed on symbols and vendor estimates over that era would have manufactured edge. The audit-first mandate is what caught it — money spent on the subscription, zero spent trading a fiction.

**(b) 2022–2026 anti-drift in small/mid caps.** The classic PEAD entry — visible EPS beat plus a confirmed reaction-day pop on volume — was systematically *faded* in this universe and era: qualifying events underperform SPY at every horizon from 5 to 60 days, underperform even the unscreened earnings-event baseline (negative selectivity), in every cap bucket, with the damage concentrated in 2023–2024. The screened "best" events were the most crowded, most-faded ones. Whatever residual PEAD exists in this window sits below the strategy's cap floor (the sub-$300M baseline bucket was the only positive pocket) or beyond its factor set.

**(c) Engineering lessons.**
- **Absorbing-state circuit breaker:** a live-ops halt (block entries until a human restarts) enforced inside a backtest becomes a permanent trap — blocked trading means equity can never recover to release an HWM-anchored halt. It silently reduced the primary variant to 29 trades. Fixed as a measurement bug (`risk.enforce_breaker_in_backtest: false`; the engine now counts `breaker_days` instead); live safety rails untouched.
- **Ad-hoc market closures:** 2025-01-09 (national day of mourning) is generated as a trading day by any rules-based holiday calendar but has no bars; marking absent benchmark holdings at zero fabricated a −100% drawdown. Missing bars must stale-mark, never zero-mark.
- **Ticker reuse:** symbols are not identities. Fingerprint history (price ranges, CIK, corporate events) before trusting a symbol-keyed series; the BBBY splice was invisible to every count-based check.
- **Share-class leakage:** 463 preferreds/warrants/units passed a naive symbol filter and one (BANC-PF) "earned" +19.5% in an early run. Universe hygiene needs explicit security-type exclusion; fixing it made results *worse*, which is the direction honest fixes usually run.
- Also: vendor API params matter enormously (`includeReportTimes=true` or the calendar returns husks; 4,000-row response caps truncate silently); verify vendor pricing claims against primary sources; pre-register evaluation standards before looking at results.

## 8. Limitations — what this result does NOT prove

Stated plainly, because a dead backtest invites overgeneralization:

- **This was a weakened form of the spec.** EPS-only gating (the revenue consensus failed its audit), no SUE (no estimate dispersion on FMP), no guidance factor (config A degenerate — 0% coverage), no NLP layer (Phase 4 never built). The full spec as designed was **never tested** on trustworthy data.
- **4.5 years, one regime.** 2022's rate shock and the 2023–2025 mega-cap concentration are exactly the environment where small/mid caps lagged SPY wholesale. The window contains no small-cap-friendly regime.
- **One consensus source.** The vendor's frozen earnings-row consensus is not IBES detail; a dispersion-scaled SUE on institutional data could rank differently.
- **SPY-relative benchmark.** Against a small/mid-cap benchmark (IWM/IJR) the anti-drift would shrink; the strategy was specced against SPY and judged against SPY.
- **Therefore:** this kills *this implementation on this data in this window*. It does not prove PEAD is dead in micro-caps, in other eras, with institutional point-in-time estimates, or with the untested guidance/NLP factors. Nobody should cite this document as evidence beyond its scope — and nobody should restart it without first solving the data problem that constrained it.

## 9. Final ledger

| item | value |
|---|---|
| Cash spend | one month FMP Premium (monthly rate ≈ $89; the $59/mo figure is annual billing). No other paid services — Alpaca paper, EDGAR, and fixtures were free. No trading losses: no live or paper capital ever deployed. |
| API calls (documented) | 45,524 — 44,578 cache build + 946 Premium audit (plus small untracked free-tier/entitlement probes) |
| Tests | 209, all green, fully offline |
| Code | ~10,089 lines Python (src 5,145 / tests 2,339 / scripts 2,605) + 112-line config |
| Data cache | `data/fmp_cache.sqlite`, 1.7 GB, sha256[:16] `b583b7fc48432847`, read-only |
| Reports preserved | Premium audit, 2 gate reports, forensics, event study — all read-only under `docs/` |
| Phases reached | 3 of 6 (Phase 4 NLP, 5 paper-on-VPS, 6 live: never started, per the gates) |

## 10. Archive state

- Git tag `v1.0-final`; no code changes after that commit.
- Zero scheduled jobs (no cron entries, no VPS, no routines).
- Zero live API dependencies: the backtest and all reports run entirely from the local cache; the FMP network adapter is reachable only via explicit script invocation with a key in `.env` (subscription cancellable immediately).
- Cache and every report artifact set read-only on disk. The 1.7 GB cache is preserved on disk but excluded from git.
