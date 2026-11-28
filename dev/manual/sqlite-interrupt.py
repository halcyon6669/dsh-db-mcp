"""Does SQLite's limit actually interrupt a long statement?

The black-hole probe cannot answer this: SQLite opens a file, not a socket. So
this measures the one thing that matters — a statement that would otherwise run
for several seconds must come back near the statement timeout instead of
finishing.

It arms the progress handler the same way the query helpers do
(`engines._arm_sqlite_timeout` before, `_disarm_sqlite_timeout` after), because
`engines.connect` alone never arms it and a probe that skips the arming would
report a missing limit that is in fact installed.

Run: python dev/manual/sqlite-interrupt.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2] / "server"
sys.path.insert(0, str(SERVER))

os.environ.setdefault(
    "DB_MCP_RUNTIME",
    str(Path(os.environ.get("TEMP") or "/tmp") / "dbmcp-sqlite-probe"),
)

# Calibrated on this machine at roughly 12M virtual-machine steps per second, so
# this is several seconds of pure computation — long enough that finishing
# normally cannot be mistaken for being interrupted.
STEPS = 80_000_000


def slow_cte(steps: int) -> str:
    return (
        "with recursive spin(n) as (select 1 union all select n + 1 from spin where n < "
        f"{steps}) select count(*) from spin"
    )


def connect(engines, database: Path):
    profile = {
        "id": "sqlite-probe",
        "kind": "sqlite",
        "readOnly": False,
        "config": {"file": str(database)},
    }
    connection, close = engines.connect(profile, None)
    return connection, close


def main() -> int:
    import engines

    limit = engines.STATEMENT_TIMEOUT_MS
    print(f"statement timeout the engine will use: {limit} ms")
    work = Path(os.environ.get("TEMP") or "/tmp") / "dbmcp-sqlite-interrupt"
    work.mkdir(parents=True, exist_ok=True)
    database = work / "probe.db"
    if database.exists():
        database.unlink()
    with sqlite3.connect(database) as handle:
        handle.execute("create table t_order (id integer primary key, code text)")
        handle.execute("insert into t_order (code) values ('A001')")

    # 1. An ordinary read through a real helper: must be fast and unaffected.
    connection, close = connect(engines, database)
    started = time.monotonic()
    try:
        engines.scan_bounded(
            {"id": "sqlite-probe", "kind": "sqlite", "config": {"file": str(database)}},
            connection,
            "t_order",
            limit=5,
        )
        print(f"a normal read through a helper   {round((time.monotonic() - started) * 1000)} ms")
    finally:
        close()

    # 2. The long statement, armed exactly as a helper arms it.
    connection, close = connect(engines, database)
    started = time.monotonic()
    verdict = "unknown"
    detail = ""
    try:
        engines._arm_sqlite_timeout(connection)
        cursor = connection.execute(slow_cte(STEPS))
        cursor.fetchall()
        cursor.close()
        elapsed = round((time.monotonic() - started) * 1000)
        verdict = "NOT INTERRUPTED — the statement ran to the end"
        detail = f"{elapsed} ms, no error"
    except Exception as error:  # noqa: BLE001 - either outcome is the measurement
        elapsed = round((time.monotonic() - started) * 1000)
        verdict = "INTERRUPTED" if engines._is_timeout(error) else "STOPPED for another reason"
        detail = f"{elapsed} ms, {type(error).__name__}: {error}"
    finally:
        engines._disarm_sqlite_timeout(connection)
        close()

    print(f"an ~{STEPS // 12_000_000}-second statement     {detail}")
    print(f"verdict                          {verdict}")
    if limit <= 0:
        print()
        print("The limit is off (0), so finishing normally is the correct result.")
        return 0
    return 0 if verdict == "INTERRUPTED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
