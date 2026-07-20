"""WRDS lane entry: connectivity + schema smoke test. Run once registration
is approved and WRDS_USERNAME is in .env.

    .venv/bin/python scripts/wrds_smoke.py

Pulls 3 rows from each table the IBES lane needs, prints the actual column
names next to what ibes_transforms expects, and flags any drift — the
confirm-before-wiring step for the columns marked provisional (det_guidance).
Zero writes; ~7 tiny queries.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

TABLES = {
    "ibes.actu_epsus": ["ticker", "pends", "value", "anndats", "anntims"],
    "ibes.detu_epsus": [
        "ticker",
        "estimator",
        "analys",
        "value",
        "fpedats",
        "fpi",
        "anndats",
        "revdats",
    ],
    "ibes.statsumu_epsus": [
        "ticker",
        "statpers",
        "fpedats",
        "fpi",
        "meanest",
        "medest",
        "stdev",
        "numest",
    ],
    "ibes.det_guidance": ["ticker", "anndats", "measure", "prd_yr", "prd_mon", "val_1", "val_2"],
    "wrdsapps.ibcrsphist": ["ticker", "permno", "sdate", "edate", "score"],
    "crsp.dsf": ["permno", "date", "prc", "cfacpr", "cfacshr", "vol"],
    "crsp.dsedelist": ["permno", "dlstdt", "dlret", "dlstcd"],
}


def main() -> int:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    username = os.environ.get("WRDS_USERNAME", "")
    if not username:
        print("WRDS_USERNAME is not set in .env — nothing to do until registration lands.")
        return 1
    import wrds  # requires: uv pip install wrds

    db = wrds.Connection(wrds_username=username)
    print(f"Connected as {username}.\n")
    drift = False
    for table, expected in TABLES.items():
        library, name = table.split(".")
        try:
            frame = db.get_table(library=library, table=name, obs=3)
        except Exception as exc:
            print(f"  {table:24s} ERROR: {str(exc)[:120]}")
            drift = True
            continue
        actual = list(frame.columns)
        missing = [c for c in expected if c not in actual]
        status = "OK" if not missing else f"MISSING {missing}"
        if missing:
            drift = True
        print(f"  {table:24s} {status}")
        print(f"    columns: {', '.join(actual[:14])}")
    print(
        "\nAll expected columns present — wire wrds.py remaining methods."
        if not drift
        else "\nSchema drift found — update _SQL/ibes_transforms field names before wiring."
    )
    return 0 if not drift else 2


if __name__ == "__main__":
    sys.exit(main())
