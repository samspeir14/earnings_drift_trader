"""structlog configuration: key-value console logs locally, JSON in Docker."""

from __future__ import annotations

import logging
import os
import sys

import structlog


def configure_logging(json_logs: bool | None = None, level: str = "INFO") -> None:
    if json_logs is None:
        json_logs = os.environ.get("LOG_JSON", "").lower() in ("1", "true")
    renderer = (
        structlog.processors.JSONRenderer()
        if json_logs
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        cache_logger_on_first_use=True,
    )
