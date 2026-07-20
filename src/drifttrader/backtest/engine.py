"""Event-driven, point-in-time backtest engine.

Data-source-agnostic: everything flows through the DataProvider protocol plus
the same DB/screen/ranker code the live system uses — a WRDS/IBES loader plugs
in without engine changes. Simulation mechanics (fills at the open, marks at
the close) pre-load bar series for speed; DECISIONS only ever see data dated
on or before the decision day (screens go through the point-in-time store,
ADV/decision prices come from bars <= staging day).

Execution model:
- Entries: staged at 16:15 on the reaction day, executed at the next session's
  open as limit-on-open (skipped if the open exceeds decision price + chase
  band). Regime filter is evaluated with staging-day closes. Blocked or
  skipped entries are recorded, never silently dropped.
- Exits: pre-earnings / max-hold dates are recomputed every close (so an
  earnings date that moves mid-hold is honored) and executed at that day's
  open; trailing stops signal on closes and execute at the next open.
- Delistings: a symbol with no bars for N consecutive sessions (config,
  default 3) is closed at its last traded price — no lookahead into the bar
  series. One-day halts therefore just defer marks and exits.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from drifttrader.adapters.base import Bar, DataProvider
from drifttrader.backtest.costs import chase_ok, fill_price, liquidity_capped_notional
from drifttrader.data.db import init_db, make_engine, make_session_factory
from drifttrader.data.ingest import (
    resolve_unknown_timings,
    seed_guidance_history,
    sync_earnings_calendar,
    sync_estimates,
)
from drifttrader.data.models import Company, EarningsEvent, ScreenResult
from drifttrader.data.trading_calendar import (
    add_trading_days,
    is_trading_day,
    next_trading_day,
)
from drifttrader.portfolio.ranker import RankInput, rank_candidates
from drifttrader.screen.quant_screen import screen_event
from drifttrader.settings import Config

log = structlog.get_logger(__name__)


@dataclass
class Trade:
    symbol: str
    sector: str | None
    market_cap: float | None
    entry_date: date
    entry_fill: float
    qty: float
    decision_price: float
    exit_date: date | None = None
    exit_fill: float | None = None
    exit_reason: str | None = None
    close_path: list[float] = field(default_factory=list)  # [entry_fill, close1, ...]

    @property
    def ret(self) -> float | None:
        if self.exit_fill is None:
            return None
        return self.exit_fill / self.entry_fill - 1

    @property
    def pnl(self) -> float | None:
        if self.exit_fill is None:
            return None
        return (self.exit_fill - self.entry_fill) * self.qty


@dataclass
class SkippedEntry:
    symbol: str
    entry_date: date
    reason: str


@dataclass
class _Position:
    trade: Trade
    peak_close: float
    last_close: float
    missing_streak: int = 0
    scheduled_exit: tuple[date, str] | None = None  # (due open date, reason)


@dataclass
class _Staged:
    symbol: str
    sector: str | None
    market_cap: float | None
    decision_price: float
    adv20_notional: float
    composite: float
    regime_blocked: bool


@dataclass
class BacktestResult:
    variant: str
    idle_mode: str
    start: date
    end: date
    equity_curve: list[tuple[date, float]]
    trades: list[Trade]
    skipped: list[SkippedEntry]
    screen_rows: list[dict]
    invested_fraction: list[float]
    traded_notional: float
    parking_pnl: float
    breaker_days: int = 0  # days the live drawdown rail would have blocked entries


class BacktestEngine:
    def __init__(
        self,
        provider: DataProvider,
        config: Config,
        start: date,
        end: date,
        variant: str = "A",
        idle_mode: str = "tbill",
    ) -> None:
        if variant not in ("A", "B"):
            raise ValueError("variant must be 'A' (full screen) or 'B' (no guidance)")
        if idle_mode not in ("tbill", "spy", "none"):
            raise ValueError("idle_mode must be tbill|spy|none")
        self.provider = provider
        self.config = config
        self.start = start
        self.end = end
        self.variant = variant
        self.idle_mode = idle_mode
        engine = make_engine("sqlite:///:memory:")
        init_db(engine)
        self.session: Session = make_session_factory(engine)()
        self._bars: dict[str, dict[date, Bar]] = {}
        self._bar_dates: dict[str, list[date]] = {}

    # ---------- data plumbing ----------

    def _load_bars(self, symbol: str, lookback_days: int = 400) -> dict[date, Bar]:
        if symbol not in self._bars:
            bars = self.provider.get_daily_bars(
                symbol, self.start - timedelta(days=lookback_days), self.end
            )
            self._bars[symbol] = {b.bar_date: b for b in bars}
            self._bar_dates[symbol] = sorted(self._bars[symbol])
        return self._bars[symbol]

    def _bar(self, symbol: str, day: date) -> Bar | None:
        return self._load_bars(symbol).get(day)

    def _last_close_upto(self, symbol: str, day: date) -> float | None:
        """Most recent close at or before `day` — the stale mark for days the
        symbol has no bar (ad-hoc market closures, halts)."""
        self._load_bars(symbol)
        dates = self._bar_dates[symbol]
        idx = bisect_right(dates, day) - 1
        return self._bars[symbol][dates[idx]].close if idx >= 0 else None

    def _closes_upto(self, symbol: str, day: date) -> list[float]:
        series = self._load_bars(symbol)
        return [series[d].close for d in self._bar_dates[symbol] if d <= day]

    def _adv20_notional(self, symbol: str, day: date) -> float:
        series = self._load_bars(symbol)
        window = [series[d] for d in self._bar_dates[symbol] if d < day][-20:]
        if not window:
            return 0.0
        return sum(b.volume * b.close for b in window) / len(window)

    def _regime_blocked(self, day: date) -> bool:
        if not self.config.regime.enabled:
            return False
        spy_closes = self._closes_upto("SPY", day)
        if spy_closes:
            ma_days = self.config.regime.spy_ma_days
            window = spy_closes[-ma_days:]
            if len(window) >= ma_days // 2 and spy_closes[-1] < sum(window) / len(window):
                return True
        vix = self._bar("^VIX", day)
        return vix is not None and vix.close > self.config.regime.vix_max

    # ---------- run ----------

    def run(self) -> BacktestResult:
        cfg = self.config
        cash = cfg.portfolio.capital_base
        spy_qty = 0.0
        spy_cost_basis = 0.0
        positions: dict[str, _Position] = {}
        staged: list[_Staged] = []
        trades: list[Trade] = []
        skipped: list[SkippedEntry] = []
        curve: list[tuple[date, float]] = []
        invested_fraction: list[float] = []
        traded_notional = 0.0
        parking_pnl = 0.0
        breaker_blocked = False
        breaker_days = 0
        prev_session: date | None = None
        commission, slippage = cfg.backtest.commission_bps, cfg.backtest.slippage_bps

        sync_earnings_calendar(
            self.session,
            self.provider,
            self.start - timedelta(days=30),
            self.end + timedelta(days=120),
            as_of=self.start,
        )
        pairs = []
        for event in self.session.scalars(select(EarningsEvent)).all():
            sym = self.session.get(Company, event.company_id).symbol
            pairs.append((sym, event.fiscal_period))
            pairs.append((sym, f"{event.fiscal_period[:4]}FY"))
        sync_estimates(self.session, self.provider, pairs)
        # Guidance history for raise_z: mocks bundle it; live mode reads what the
        # persistent DB has accumulated from parsed press releases.
        history = getattr(self.provider, "guidance_history_fixture", None)
        if callable(history):
            seed_guidance_history(self.session, self.provider, history())
        self.session.commit()

        # Providers without as-of calendar vintages (real vendors don't keep
        # them) declare calendar_is_static: the initial sync is complete and
        # the daily re-sync would be a no-op, so it is skipped. Mocks replay
        # announced-date changes and keep the daily sync.
        static_calendar = bool(getattr(self.provider, "calendar_is_static", False))
        tbill_on = getattr(self.provider, "tbill_annual_rate_on", None)

        day = self.start if is_trading_day(self.start) else next_trading_day(self.start)
        while day <= self.end:
            # 07:00 — calendar as known TODAY (announce dates can move mid-hold)
            if not static_calendar:
                sync_earnings_calendar(
                    self.session,
                    self.provider,
                    self.start - timedelta(days=30),
                    self.end + timedelta(days=120),
                    as_of=day,
                )
                resolve_unknown_timings(self.session, self.provider)
                self.session.commit()

            # ---- open phase ----
            if self.idle_mode == "tbill" and prev_session is not None:
                rate = tbill_on(day) if callable(tbill_on) else None
                if rate is None:
                    rate = cfg.backtest.tbill_annual_rate
                cash *= 1 + rate * (day - prev_session).days / 365

            # exits due at today's open
            for symbol in list(positions):
                pos = positions[symbol]
                bar = self._bar(symbol, day)
                if bar is None:
                    pos.missing_streak += 1
                    if pos.missing_streak >= cfg.backtest.delist_after_missing_sessions:
                        recovery = pos.last_close * cfg.backtest.delist_recovery_pct
                        cash += self._close_position(
                            pos, day, recovery, "delisted", commission, slippage
                        )
                        del positions[symbol]
                    continue
                pos.missing_streak = 0
                if pos.scheduled_exit and pos.scheduled_exit[0] <= day:
                    reason = pos.scheduled_exit[1]
                    cash += self._close_position(pos, day, bar.open, reason, commission, slippage)
                    traded_notional += pos.trade.qty * bar.open
                    del positions[symbol]

            # entries staged yesterday, best composite first
            for cand in staged:
                if cand.regime_blocked:
                    skipped.append(SkippedEntry(cand.symbol, day, "regime_filter"))
                    continue
                if breaker_blocked:
                    skipped.append(SkippedEntry(cand.symbol, day, "circuit_breaker"))
                    continue
                if cand.symbol in positions:
                    skipped.append(SkippedEntry(cand.symbol, day, "already_held"))
                    continue
                if len(positions) >= cfg.portfolio.max_positions:
                    skipped.append(SkippedEntry(cand.symbol, day, "max_positions"))
                    continue
                bar = self._bar(cand.symbol, day)
                if bar is None:
                    skipped.append(SkippedEntry(cand.symbol, day, "no_bar"))
                    continue
                if not chase_ok(bar.open, cand.decision_price, cfg.entry.max_chase_pct):
                    skipped.append(SkippedEntry(cand.symbol, day, "chase_band"))
                    continue
                equity = self._equity(cash, positions, spy_qty, day)
                target = min(
                    equity / cfg.portfolio.max_positions,
                    equity * cfg.portfolio.max_weight_per_position,
                )
                sector_notional = sum(
                    p.trade.qty * p.last_close
                    for p in positions.values()
                    if p.trade.sector == cand.sector
                )
                if (
                    cand.sector is not None
                    and (sector_notional + target) / equity > cfg.portfolio.max_weight_per_sector
                ):
                    skipped.append(SkippedEntry(cand.symbol, day, "sector_cap"))
                    continue
                notional = liquidity_capped_notional(
                    target, cand.adv20_notional, cfg.backtest.max_adv_fraction
                )
                if notional < 100:
                    skipped.append(SkippedEntry(cand.symbol, day, "liquidity_cap"))
                    continue
                if cash < notional:
                    if self.idle_mode == "spy" and spy_qty > 0:
                        cash, spy_qty, pnl_delta = self._unpark_spy(
                            cash,
                            spy_qty,
                            spy_cost_basis,
                            notional - cash,
                            day,
                            commission,
                            slippage,
                        )
                        parking_pnl += pnl_delta
                    notional = min(notional, cash)
                    if notional < 100:
                        skipped.append(SkippedEntry(cand.symbol, day, "insufficient_cash"))
                        continue
                fill = fill_price(bar.open, "buy", commission, slippage)
                qty = notional / fill
                cash -= qty * fill
                traded_notional += qty * fill
                trade = Trade(
                    symbol=cand.symbol,
                    sector=cand.sector,
                    market_cap=cand.market_cap,
                    entry_date=day,
                    entry_fill=fill,
                    qty=qty,
                    decision_price=cand.decision_price,
                    close_path=[fill],
                )
                trades.append(trade)
                positions[cand.symbol] = _Position(trade=trade, peak_close=fill, last_close=fill)
            staged = []

            # park idle cash in SPY
            if self.idle_mode == "spy":
                spy_bar = self._bar("SPY", day)
                if spy_bar is not None and cash > 100:
                    buy_fill = fill_price(spy_bar.open, "buy", commission, slippage)
                    add_qty = cash / buy_fill
                    spy_cost_basis = (
                        (spy_cost_basis * spy_qty + buy_fill * add_qty) / (spy_qty + add_qty)
                        if spy_qty + add_qty > 0
                        else 0.0
                    )
                    spy_qty += add_qty
                    cash = 0.0

            # ---- close phase ----
            open_equity = self._equity(cash, positions, spy_qty, day, use_open=True)
            for symbol, pos in positions.items():
                bar = self._bar(symbol, day)
                if bar is None:
                    continue  # halted: stale mark, no signals
                pos.last_close = bar.close
                pos.peak_close = max(pos.peak_close, bar.close)
                pos.trade.close_path.append(bar.close)
                pos.scheduled_exit = self._next_exit_due(pos, symbol, day)

            equity = self._equity(cash, positions, spy_qty, day)
            curve.append((day, equity))
            invested = sum(p.trade.qty * p.last_close for p in positions.values())
            invested_fraction.append(invested / equity if equity > 0 else 0.0)

            hwm = max(e for _, e in curve)
            would_halt = bool(
                (
                    open_equity > 0
                    and (open_equity - equity) / open_equity > cfg.risk.intraday_drawdown_halt_pct
                )
                or (hwm > 0 and (hwm - equity) / hwm > cfg.risk.hwm_drawdown_halt_pct)
            )
            if would_halt:
                breaker_days += 1
            # The drawdown halt is a live-ops rail; enforced in a backtest the
            # HWM leg is an absorbing state (no trading -> no recovery), so it
            # only blocks entries when explicitly enabled.
            breaker_blocked = would_halt and cfg.risk.enforce_breaker_in_backtest

            # 16:15 — screen today's reaction-day events, stage entries
            staged = self._screen_and_stage(day)

            prev_session = day
            day = next_trading_day(day)

        return BacktestResult(
            variant=self.variant,
            idle_mode=self.idle_mode,
            start=self.start,
            end=self.end,
            equity_curve=curve,
            trades=trades,
            skipped=skipped,
            screen_rows=self._screen_summary(),
            invested_fraction=invested_fraction,
            traded_notional=traded_notional,
            parking_pnl=parking_pnl,
            breaker_days=breaker_days,
        )

    # ---------- helpers ----------

    def _close_position(
        self,
        pos: _Position,
        day: date,
        ref_price: float,
        reason: str,
        commission: float,
        slippage: float,
    ) -> float:
        fill = fill_price(ref_price, "sell", commission, slippage)
        pos.trade.exit_date = day
        pos.trade.exit_fill = fill
        pos.trade.exit_reason = reason
        log.info(
            "backtest_exit",
            symbol=pos.trade.symbol,
            reason=reason,
            date=str(day),
            ret=f"{pos.trade.ret:.3f}",
        )
        return pos.trade.qty * fill

    def _unpark_spy(
        self,
        cash: float,
        spy_qty: float,
        cost_basis: float,
        needed: float,
        day: date,
        commission: float,
        slippage: float,
    ) -> tuple[float, float, float]:
        spy_bar = self._bar("SPY", day)
        if spy_bar is None:
            return cash, spy_qty, 0.0
        sell_fill = fill_price(spy_bar.open, "sell", commission, slippage)
        sell_qty = min(spy_qty, needed / sell_fill + 1e-9)
        pnl = (sell_fill - cost_basis) * sell_qty
        return cash + sell_qty * sell_fill, spy_qty - sell_qty, pnl

    def _equity(
        self,
        cash: float,
        positions: dict[str, _Position],
        spy_qty: float,
        day: date,
        use_open: bool = False,
    ) -> float:
        total = cash
        for symbol, pos in positions.items():
            bar = self._bar(symbol, day)
            price = (bar.open if use_open else bar.close) if bar else pos.last_close
            total += pos.trade.qty * price
        if spy_qty > 0:
            spy_bar = self._bar("SPY", day)
            if spy_bar is not None:
                total += spy_qty * (spy_bar.open if use_open else spy_bar.close)
            else:
                # No SPY bar (ad-hoc closure): stale mark, never a zero mark.
                total += spy_qty * (self._last_close_upto("SPY", day) or 0.0)
        return total

    def _next_exit_due(self, pos: _Position, symbol: str, today: date) -> tuple[date, str] | None:
        cfg = self.config
        candidates: list[tuple[date, int, str]] = []
        next_earn = self._next_earnings_date(symbol, today)
        if next_earn is not None:
            # Exiting N trading days before the announce DATE is correct even
            # when BMO/AMC timing is unconfirmed — the date alone decides it.
            due = add_trading_days(next_earn, -cfg.exit.days_before_next_earnings)
            candidates.append((max(due, next_trading_day(today)), 0, "pre_earnings"))
        max_hold_breach = pos.trade.entry_date + timedelta(days=cfg.exit.max_hold_calendar_days)
        due = (
            max_hold_breach
            if is_trading_day(max_hold_breach)
            else next_trading_day(max_hold_breach)
        )
        candidates.append((due, 1, "max_hold"))
        if cfg.exit.trailing_stop_enabled and pos.last_close < pos.peak_close * (
            1 - cfg.exit.trailing_stop_pct
        ):
            candidates.append((next_trading_day(today), 2, "trailing_stop"))
        due_date, _, reason = min(candidates)
        return (due_date, reason)

    def _next_earnings_date(self, symbol: str, after: date) -> date | None:
        row = self.session.execute(
            select(EarningsEvent.announce_date)
            .join(Company, Company.id == EarningsEvent.company_id)
            .where(
                Company.symbol == symbol,
                EarningsEvent.announce_date > after,
            )
            .order_by(EarningsEvent.announce_date)
            .limit(1)
        ).first()
        return row[0] if row else None

    def _screen_and_stage(self, day: date) -> list[_Staged]:
        events = self.session.scalars(
            select(EarningsEvent).where(
                EarningsEvent.reaction_date == day,
                EarningsEvent.actual_eps.is_not(None),
            )
        ).all()
        if not events:
            return []
        decision_time = datetime.combine(day, time(20, 15), tzinfo=UTC)  # 16:15 ET
        rank_inputs: list[RankInput] = []
        meta: dict[str, tuple[float, float, float | None]] = {}
        for event in events:
            result = screen_event(self.session, self.provider, event, self.config, decision_time)
            self.session.commit()
            qualifies = result.passed if self.variant == "A" else result.passed_ex_guidance
            if not qualifies:
                continue
            company = self.session.get(Company, event.company_id)
            decision_price = self._bar(company.symbol, day).close
            rank_inputs.append(
                RankInput(
                    symbol=company.symbol,
                    sector=company.sector,
                    sue=result.sue,
                    eps_surprise_pct=result.eps_surprise_pct,
                    guidance_delta=result.guidance_delta,
                    raise_z=result.raise_z,
                    reaction_return=result.reaction_return or 0.0,
                    clv=result.clv or 0.0,
                    volume_ratio=result.volume_ratio or 0.0,
                )
            )
            meta[company.symbol] = (
                decision_price,
                self._adv20_notional(company.symbol, day),
                company.market_cap,
            )
        if not rank_inputs:
            return []
        weights = self.config.ranking.weights.model_dump()
        ranked = rank_candidates(rank_inputs, weights, include_guidance=self.variant == "A")
        blocked = self._regime_blocked(day)
        sectors = {c.symbol: c.sector for c in rank_inputs}
        return [
            _Staged(
                symbol=r.symbol,
                sector=sectors[r.symbol],
                market_cap=meta[r.symbol][2],
                decision_price=meta[r.symbol][0],
                adv20_notional=meta[r.symbol][1],
                composite=r.composite,
                regime_blocked=blocked,
            )
            for r in ranked
        ]

    def _screen_summary(self) -> list[dict]:
        rows = []
        for result in self.session.scalars(select(ScreenResult)).all():
            event = self.session.get(EarningsEvent, result.event_id)
            company = self.session.get(Company, event.company_id)
            rows.append(
                {
                    "symbol": company.symbol,
                    "year": event.reaction_date.year,
                    "market_cap": company.market_cap,
                    "passed": result.passed,
                    "passed_ex_guidance": result.passed_ex_guidance,
                    "unconfirmed": result.unconfirmed,
                    "guidance_covered": result.guidance_delta is not None,
                }
            )
        return rows
