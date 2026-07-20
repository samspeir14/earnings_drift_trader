.PHONY: setup test lint format demo backtest clean

PY := .venv/bin/python

setup:
	uv venv --python 3.12 .venv || python3.12 -m venv .venv
	uv pip install -e ".[dev]" || .venv/bin/pip install -e ".[dev]"

test:
	$(PY) -m pytest

lint:
	.venv/bin/ruff check src tests
	.venv/bin/ruff format --check src tests

format:
	.venv/bin/ruff format src tests
	.venv/bin/ruff check --fix src tests

# Fully offline demo on bundled fixtures
demo:
	.venv/bin/drifttrader sync-calendar --mock --start 2026-07-13 --end 2026-07-17
	.venv/bin/drifttrader calendar

# Offline end-to-end: both configs, both idle-cash variants, SPY benchmark.
backtest:
	.venv/bin/drifttrader backtest

clean:
	rm -f drifttrader.db drifttrader.db-wal drifttrader.db-shm KILL
