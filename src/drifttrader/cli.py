"""DriftTrader CLI. `drifttrader --help` for commands."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import structlog
import typer
from sqlalchemy import select

import drifttrader
from drifttrader.data import ingest
from drifttrader.data.db import init_db, make_engine, make_session_factory, session_scope
from drifttrader.data.models import (
    Company,
    EarningsEvent,
    EstimateSnapshot,
    GuidanceOverride,
    Metric,
    ScreenResult,
)
from drifttrader.log import configure_logging
from drifttrader.ops import killswitch
from drifttrader.ops.scheduler import default_calendar_window
from drifttrader.settings import load_config, load_secrets

app = typer.Typer(no_args_is_help=True, add_completion=False)
log = structlog.get_logger(__name__)


def _db_url() -> str:
    secrets = load_secrets()
    return secrets.database_url or load_config().database.url


def _session_factory():
    engine = make_engine(_db_url())
    init_db(engine)
    return make_session_factory(engine)


def _make_provider(mock: bool):
    if mock:
        from drifttrader.adapters.mock import MockDataProvider

        return MockDataProvider()
    from drifttrader.adapters.fmp import FMPDataProvider

    return FMPDataProvider(api_key=load_secrets().fmp_api_key)


@app.callback()
def _init() -> None:
    configure_logging()


@app.command()
def version() -> None:
    typer.echo(drifttrader.__version__)


@app.command(name="init-db")
def init_db_cmd() -> None:
    """Create all tables."""
    engine = make_engine(_db_url())
    init_db(engine)
    typer.echo(f"Initialized database at {_db_url()}")


@app.command(name="sync-calendar")
def sync_calendar(
    start: str | None = typer.Option(None, help="YYYY-MM-DD; default: 7 days back"),
    end: str | None = typer.Option(None, help="YYYY-MM-DD; default: 21 days ahead"),
    mock: bool = typer.Option(False, help="Use bundled fixture data (offline)"),
    with_estimates: bool = typer.Option(True, help="Also snapshot consensus estimates"),
) -> None:
    """Sync the earnings calendar (and estimate snapshots) into the DB."""
    default_start, default_end = default_calendar_window()
    start_d = date.fromisoformat(start) if start else default_start
    end_d = date.fromisoformat(end) if end else default_end
    provider = _make_provider(mock)
    factory = _session_factory()
    with session_scope(factory) as session:
        touched = ingest.sync_earnings_calendar(session, provider, start_d, end_d)
        pairs = [
            (e.company.symbol, e.fiscal_period)
            for e in session.scalars(
                select(EarningsEvent).where(
                    EarningsEvent.announce_date >= start_d,
                    EarningsEvent.announce_date <= end_d,
                )
            )
        ]
        snaps = ingest.sync_estimates(session, provider, pairs) if with_estimates else 0
    typer.echo(f"Calendar: {touched} events touched, {snaps} estimate snapshots inserted.")


@app.command()
def calendar(limit: int = typer.Option(20)) -> None:
    """Show upcoming/known earnings events with reaction days."""
    factory = _session_factory()
    with session_scope(factory) as session:
        events = session.scalars(
            select(EarningsEvent).order_by(EarningsEvent.announce_date).limit(limit)
        ).all()
        if not events:
            typer.echo("No events. Run: drifttrader sync-calendar --mock")
            return
        for e in events:
            company = session.get(Company, e.company_id)
            n_est = len(
                session.scalars(
                    select(EstimateSnapshot).where(
                        EstimateSnapshot.company_id == e.company_id,
                        EstimateSnapshot.fiscal_period == e.fiscal_period,
                    )
                ).all()
            )
            typer.echo(
                f"{company.symbol:6s} {e.fiscal_period}  announce={e.announce_date} "
                f"{e.timing:7s} reaction={e.reaction_date}  estimates={n_est}"
            )


@app.command()
def screen(
    start: str | None = typer.Option(None, help="Reaction-date window start (YYYY-MM-DD)"),
    end: str | None = typer.Option(None, help="Reaction-date window end (YYYY-MM-DD)"),
    mock: bool = typer.Option(False, help="Run fully offline on bundled fixtures"),
) -> None:
    """Run the quant screen for events whose reaction day falls in the window,
    each scored at 16:15 ET on its own reaction day (point-in-time)."""
    from datetime import UTC, datetime
    from datetime import time as dtime

    from drifttrader.screen.quant_screen import screen_event

    config = load_config()
    provider = _make_provider(mock)
    factory = _session_factory()
    with session_scope(factory) as session:
        if mock:
            from drifttrader.adapters.mock import MockDataProvider

            ingest.sync_earnings_calendar(session, provider, date(2026, 7, 13), date(2026, 7, 17))
            events_all = session.scalars(select(EarningsEvent)).all()
            pairs = []
            for e in events_all:
                sym = session.get(Company, e.company_id).symbol
                pairs.append((sym, e.fiscal_period))
                pairs.append((sym, f"{e.fiscal_period[:4]}FY"))
            ingest.sync_estimates(session, provider, pairs)
            ingest.seed_guidance_history(
                session, provider, MockDataProvider.guidance_history_fixture()
            )
        corrected = ingest.resolve_unknown_timings(session, provider)
        if corrected:
            typer.echo(f"Timing corrections applied: {corrected} (see audit_log)")

        query = select(EarningsEvent).order_by(EarningsEvent.reaction_date)
        if start:
            query = query.where(EarningsEvent.reaction_date >= date.fromisoformat(start))
        if end:
            query = query.where(EarningsEvent.reaction_date <= date.fromisoformat(end))
        events = session.scalars(query).all()
        if not events:
            typer.echo("No events to screen.")
            return

        header = (
            f"{'SYMBOL':7s} {'REACT':10s} {'EPS%':>7s} {'SUE':>5s} {'REV%':>6s} "
            f"{'GUIDE%':>7s} {'PERIOD':7s} {'RAISEz':>6s} {'RET':>6s} {'CLV':>5s} "
            f"{'VOLx':>5s} {'RESULT':11s} REASON"
        )
        typer.echo(header)
        typer.echo("-" * len(header))
        for event in events:
            decision = datetime.combine(event.reaction_date, dtime(20, 15), tzinfo=UTC)  # 16:15 ET
            r = screen_event(session, provider, event, config, decision)
            symbol = session.get(Company, event.company_id).symbol

            def fmt(v, spec=".1%", fallback="-"):
                return format(v, spec) if v is not None else fallback

            eps_txt = (
                f"+{r.eps_surprise_abs:.2f}$"
                if r.eps_used_abs_fallback
                else fmt(r.eps_surprise_pct)
            )
            outcome = "PASS" if r.passed else ("UNCONFIRMED" if r.unconfirmed else "REJECT")
            typer.echo(
                f"{symbol:7s} {event.reaction_date!s:10s} {eps_txt:>7s} "
                f"{fmt(r.sue, '.1f'):>5s} {fmt(r.revenue_surprise_pct):>6s} "
                f"{fmt(r.guidance_delta):>7s} {r.guided_period or '-':7s} "
                f"{fmt(r.raise_z, '.2f'):>6s} {fmt(r.reaction_return):>6s} "
                f"{fmt(r.clv, '.2f'):>5s} {fmt(r.volume_ratio, '.1f'):>5s} "
                f"{outcome:11s} {r.reject_reason or ''}"
            )


@app.command(name="add-override")
def add_override(
    symbol: str = typer.Argument(help="Ticker, e.g. JUNO"),
    event_period: str = typer.Argument(help="Reporting period of the event, e.g. 2026Q2"),
    guided_period: str = typer.Option(..., help="Period the guidance applies to, e.g. 2026FY"),
    metric: str = typer.Option("REVENUE", help="REVENUE or EPS"),
    low: float | None = typer.Option(None),
    high: float | None = typer.Option(None),
    midpoint: float = typer.Option(..., help="Guide midpoint in dollars"),
    prior_midpoint: float | None = typer.Option(None, help="Prior guide midpoint, for raise_z"),
    note: str = typer.Option("", help="Where in the release this came from"),
) -> None:
    """Manually record guidance the parser could not handle. The next screen
    run picks it up and clears the UNCONFIRMED flag."""
    factory = _session_factory()
    with session_scope(factory) as session:
        company = session.scalars(select(Company).where(Company.symbol == symbol)).first()
        if company is None:
            typer.echo(f"Unknown symbol {symbol}; sync the calendar first.")
            raise typer.Exit(1)
        existing = session.scalars(
            select(GuidanceOverride).where(
                GuidanceOverride.company_id == company.id,
                GuidanceOverride.event_fiscal_period == event_period,
                GuidanceOverride.metric == Metric(metric),
            )
        ).first()
        row = existing or GuidanceOverride(
            company_id=company.id, event_fiscal_period=event_period, metric=Metric(metric)
        )
        row.guided_period = guided_period
        row.low, row.high, row.midpoint = low, high, midpoint
        row.prior_midpoint = prior_midpoint
        row.note = note or None
        if existing is None:
            session.add(row)
    typer.echo(f"Override recorded for {symbol} {event_period} ({metric} {guided_period}).")


@app.command(name="screen-results")
def screen_results(limit: int = typer.Option(20)) -> None:
    """Show the latest persisted screen results."""
    factory = _session_factory()
    with session_scope(factory) as session:
        rows = session.scalars(
            select(ScreenResult).order_by(ScreenResult.id.desc()).limit(limit)
        ).all()
        for r in rows:
            event = session.get(EarningsEvent, r.event_id)
            symbol = session.get(Company, event.company_id).symbol
            outcome = "PASS" if r.passed else ("UNCONFIRMED" if r.unconfirmed else "REJECT")
            typer.echo(
                f"#{r.id:4d} {symbol:6s} {event.fiscal_period} {outcome:11s} "
                f"{r.reject_reason or ''}"
            )


@app.command()
def backtest(
    start: str = typer.Option("2026-07-06", help="Backtest window start (YYYY-MM-DD)"),
    end: str = typer.Option("2026-10-15", help="Backtest window end (YYYY-MM-DD)"),
    variant: str = typer.Option("both", help="a (full screen) | b (no guidance) | both"),
    idle_cash: str = typer.Option("both", help="tbill | spy | both"),
    live_data: bool = typer.Option(
        False,
        help="Use the local FMP cache (build with scripts/fmp_cache.py) instead "
        "of bundled fixtures. Valid window per the 2026-07-17 audit: 2022-01 on.",
    ),
) -> None:
    """Run the event-driven backtest and print the full report.

    Offline by default: bundled fixtures, in-memory DB, zero network."""
    from drifttrader.backtest.engine import BacktestEngine
    from drifttrader.backtest.reports import (
        delist_sensitivity_report,
        render_report,
        spy_benchmark,
    )

    config = load_config()
    if live_data:
        from drifttrader.adapters.fmp_cache import FMPCacheProvider

        typer.echo(
            "live-data mode: reading the local FMP cache. Audit verdict 2026-07-17: "
            "EPS consensus frozen (PASS); revenue consensus FAILED -> EPS-only gating "
            "(screen.require_revenue_beat=false); survivorship-safe window starts 2022-01."
        )
        provider = FMPCacheProvider()
    else:
        provider = _make_provider(mock=True)

    start_d, end_d = date.fromisoformat(start), date.fromisoformat(end)
    variants = ["A", "B"] if variant.lower() == "both" else [variant.upper()]
    idle_modes = ["tbill", "spy"] if idle_cash == "both" else [idle_cash]
    results = []
    for v in variants:
        for mode in idle_modes:
            engine = BacktestEngine(provider, config, start_d, end_d, variant=v, idle_mode=mode)
            results.append(engine.run())
    benchmark = spy_benchmark(provider, config, start_d, end_d)
    typer.echo(render_report(results, benchmark, config, on_fixtures=not live_data))
    typer.echo(
        delist_sensitivity_report(
            provider,
            config,
            start_d,
            end_d,
            variant=variants[0],
            idle_mode=idle_modes[0],
        )
    )


@app.command()
def kill(
    release: bool = typer.Option(False, help="Release the kill switch instead of engaging it"),
    reason: str = typer.Option("manual", help="Why the switch is being engaged"),
) -> None:
    """Engage (default) or release the KILL file."""
    kill_file = load_config().ops.kill_file
    if release:
        released = killswitch.release(Path.cwd(), kill_file)
        typer.echo("Kill switch released." if released else "Kill switch was not engaged.")
    else:
        path = killswitch.engage(Path.cwd(), kill_file, reason=reason)
        typer.echo(f"Kill switch ENGAGED at {path}. No new orders will be placed.")


if __name__ == "__main__":
    app()
