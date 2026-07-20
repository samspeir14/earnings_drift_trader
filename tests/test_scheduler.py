from datetime import date

from drifttrader.ops.scheduler import build_scheduler, default_calendar_window
from drifttrader.settings import Config

EXPECTED_JOBS = {
    "calendar_sync",
    "reaction_scoring",
    "nlp_rescore",
    "order_submit_check",
    "exit_management",
    "weekly_universe_refresh",
}


def test_all_jobs_registered():
    scheduler = build_scheduler(Config())
    assert {job.id for job in scheduler.get_jobs()} == EXPECTED_JOBS


def test_job_override_is_used():
    fired: list[str] = []

    def custom() -> None:
        fired.append("yes")

    scheduler = build_scheduler(Config(), jobs={"calendar_sync": custom})
    job = scheduler.get_job("calendar_sync")
    job.func()
    assert fired == ["yes"]


def test_default_calendar_window_spans_past_and_future():
    start, end = default_calendar_window(today=date(2026, 7, 17))
    assert start == date(2026, 7, 10)
    assert end == date(2026, 8, 7)
