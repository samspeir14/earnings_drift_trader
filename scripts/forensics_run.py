"""Reproduce a gate-report engine run EXACTLY and serialize its internals.

Identical code, config, and cache as scripts/gate_report.py — this is
forensic reproduction, not a re-run with changes. Captures what the gate
report's rendered tables cannot show: full per-trade close paths, every
skipped entry with its reason, and the per-event screen table (with
reaction dates) straight from the engine's session. Feeds
scripts/forensics.py and scripts/event_study.py.

    .venv/bin/python scripts/forensics_run.py B tbill /path/out.json
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import date
from pathlib import Path

import structlog

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sqlalchemy import select

from drifttrader.adapters.fmp_cache import FMPCacheProvider
from drifttrader.backtest.engine import BacktestEngine
from drifttrader.data.models import Company, EarningsEvent, ScreenResult
from drifttrader.settings import load_config


def main() -> int:
    variant, idle, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    config = load_config()
    provider = FMPCacheProvider()
    end = provider._conn.execute("SELECT MAX(date) FROM bars WHERE symbol='SPY'").fetchone()[0]
    engine = BacktestEngine(
        provider,
        config,
        date.fromisoformat("2022-01-03"),
        date.fromisoformat(end),
        variant=variant,
        idle_mode=idle,
    )
    res = engine.run()

    screen_events = []
    for sr in engine.session.scalars(select(ScreenResult)).all():
        ev = engine.session.get(EarningsEvent, sr.event_id)
        co = engine.session.get(Company, ev.company_id)
        screen_events.append(
            {
                "symbol": co.symbol,
                "fiscal_period": ev.fiscal_period,
                "announce_date": ev.announce_date.isoformat(),
                "timing": str(ev.timing),
                "reaction_date": ev.reaction_date.isoformat(),
                "passed": sr.passed,
                "passed_ex_guidance": sr.passed_ex_guidance,
            }
        )

    payload = {
        "variant": variant,
        "idle": idle,
        "start": "2022-01-03",
        "end": end,
        "equity_curve": [[d.isoformat(), e] for d, e in res.equity_curve],
        "parking_pnl": res.parking_pnl,
        "trades": [
            {
                "symbol": t.symbol,
                "sector": t.sector,
                "market_cap": t.market_cap,
                "entry_date": t.entry_date.isoformat(),
                "entry_fill": t.entry_fill,
                "qty": t.qty,
                "decision_price": t.decision_price,
                "exit_date": t.exit_date.isoformat() if t.exit_date else None,
                "exit_fill": t.exit_fill,
                "exit_reason": t.exit_reason,
                "close_path": t.close_path,
            }
            for t in res.trades
        ],
        "skipped": [[s.symbol, s.entry_date.isoformat(), s.reason] for s in res.skipped],
        "screen_events": screen_events,
    }
    Path(out_path).write_text(json.dumps(payload))
    print(
        f"{variant}/{idle}: {len(res.trades)} trades, {len(res.skipped)} skipped, "
        f"{len(screen_events)} screen rows, final equity {res.equity_curve[-1][1]:.2f}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
