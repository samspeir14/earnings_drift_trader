"""APScheduler wiring for the daily ET job cadence. Jobs that belong to later
build phases are registered as logged stubs so the schedule shape is testable
now and each phase only swaps a stub for a real function."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import structlog
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from drifttrader.settings import Config

log = structlog.get_logger(__name__)


def _cron(hhmm: str, timezone: str, day_of_week: str | None = None) -> CronTrigger:
    if " " in hhmm:  # e.g. "sun 10:00"
        day_of_week, hhmm = hhmm.split(" ", 1)
    hour, minute = hhmm.split(":")
    return CronTrigger(
        hour=int(hour), minute=int(minute), day_of_week=day_of_week, timezone=timezone
    )


def _stub(name: str) -> Callable[[], None]:
    def job() -> None:
        log.info("job_stub_fired", job=name)

    job.__name__ = f"stub_{name}"
    return job


def default_calendar_window(today: date | None = None) -> tuple[date, date]:
    """Sync a trailing week (late actuals/corrections) plus three weeks ahead."""
    today = today or datetime.now(UTC).date()
    return today - timedelta(days=7), today + timedelta(days=21)


def build_scheduler(
    config: Config,
    jobs: dict[str, Callable[[], None]] | None = None,
) -> BackgroundScheduler:
    """Register the daily cadence. `jobs` overrides individual jobs by name;
    anything not supplied runs as a logged stub."""
    sched = config.ops.schedule
    tz = config.ops.timezone
    overrides = jobs or {}
    scheduler = BackgroundScheduler(timezone=tz)

    spec: list[tuple[str, str, str | None]] = [
        ("calendar_sync", sched.calendar_sync, "mon-fri"),
        ("reaction_scoring", sched.reaction_scoring, "mon-fri"),
        ("nlp_rescore", sched.nlp_rescore, "mon-fri"),
        ("order_submit_check", sched.order_submit_check, "mon-fri"),
        ("exit_management", sched.exit_management, "mon-fri"),
        ("weekly_universe_refresh", sched.weekly_universe_refresh, None),
    ]
    for name, hhmm, dow in spec:
        scheduler.add_job(
            overrides.get(name, _stub(name)),
            trigger=_cron(hhmm, tz, day_of_week=dow),
            id=name,
            name=name,
            misfire_grace_time=3600,
            coalesce=True,
        )
    return scheduler
