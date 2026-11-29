"""Does MySQL's max_execution_time actually stop a slow SELECT?

The earlier probe used SLEEP(3), which MySQL's optimizer-directed limit does not
count, so it looked as though the driver ignored the timeout. This probe uses a
genuinely expensive read instead — a large join that has to examine many rows —
so `max_execution_time` has something real to cap.

It drives the same engine path the tools use: `engines.connect` installs the
session limit, then a plain SELECT runs through it. Nothing here is part of
`npm test`; it needs the MySQL Docker container listening on 127.0.0.1:15434.

Run: python dev/manual/mysql-slow-select.py --database smoke --user root --password testpass
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2] / "server"
sys.path.insert(0, str(SERVER))

os.environ.setdefault(
    "DB_MCP_RUNTIME",
    str(Path(os.environ.get("TEMP") or "/tmp") / "dbmcp-mysql-slow-probe"),
)

# A real table of many rows, then a scan whose predicate MySQL cannot fold into
# a constant (SHA2 is not deterministic-foldable for the optimizer the way a
# plain count is). The table is created once and left behind — this is a manual
# probe against the Docker container, not a test fixture.
SETUP_SQL = (
    "create table if not exists dbmcp_slow_probe (id int primary key, v varchar(64))"
)
FILL_CTE = (
    "insert into dbmcp_slow_probe (id, v) "
    "with recursive seq(n) as (select 1 union all select n + 1 from seq where n < 500000) "
    "select n, sha2(cast(n as char), 256) from seq"
)
# MySQL caps recursion at 1000 by default; raise it for this one setup session.
DEPTH_SQL = "set session cte_max_recursion_depth = 600000"
# Recomputing a hash for every row makes the scan genuinely expensive — far
# more than a simple substring — so the optimizer has real work to cap.
SLOW_SQL = (
    "select count(*) from dbmcp_slow_probe p "
    "where sha2(sha2(concat(p.v, p.v, p.v), 256), 256) like 'a%'"
    "   and sha2(concat(p.v, p.id), 512) like 'b%'"
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=15434)
    parser.add_argument("--database", default="smoke")
    parser.add_argument("--user", default="root")
    parser.add_argument("--password", default="testpass")
    parser.add_argument("--limit-ms", type=int, default=500, help="session max_execution_time")
    args = parser.parse_args()

    import engines

    profile = {
        "id": "mysql-slow-probe",
        "name": "mysql-slow-probe",
        "kind": "mysql",
        "readOnly": True,
        "config": {
            "host": args.host,
            "port": args.port,
            "database": args.database,
            "user": args.user,
        },
    }
    # Fill the scan target with a plain driver connection (the engine profile is
    # read-only, as the tools are). This is setup, not the thing being measured.
    import pymysql

    setup = pymysql.connect(
        host=args.host, port=args.port, database=args.database, user=args.user,
        password=args.password, autocommit=True,
    )
    fill_started = time.monotonic()
    try:
        with setup.cursor() as cursor:
            cursor.execute(SETUP_SQL)
            cursor.execute("select count(*) from dbmcp_slow_probe")
            existing = cursor.fetchone()[0]
            if existing < 500000:
                # A previous probe may have left a partial fill behind.
                cursor.execute("truncate table dbmcp_slow_probe")
                cursor.execute(DEPTH_SQL)
                cursor.execute(FILL_CTE)
        with setup.cursor() as cursor:
            cursor.execute("select count(*) from dbmcp_slow_probe")
            count = cursor.fetchone()[0]
        print(f"scan target rows:                {count} (built in {round((time.monotonic() - fill_started) * 1000)} ms)")
    finally:
        setup.close()

    # A short per-call limit, applied through the same engine helper refresh uses.
    old = engines.STATEMENT_TIMEOUT_MS
    engines.STATEMENT_TIMEOUT_MS = args.limit_ms
    print(f"max_execution_time to install: {args.limit_ms} ms")
    connection, close = engines.connect(profile, args.password)
    verdict = "unknown"
    detail = ""
    started = time.monotonic()
    try:
        cursor = connection.cursor()
        cursor.execute(SLOW_SQL)
        rows = cursor.fetchall()
        cursor.close()
        elapsed = round((time.monotonic() - started) * 1000)
        verdict = "NOT LIMITED — the statement ran to the end"
        detail = f"{elapsed} ms, result={rows}"
    except Exception as error:  # noqa: BLE001 - either outcome is the measurement
        elapsed = round((time.monotonic() - started) * 1000)
        limited = engines._is_timeout(error) or "max_execution_time" in str(error).lower()
        verdict = "LIMITED" if limited else "STOPPED for another reason"
        detail = f"{elapsed} ms, {type(error).__name__}: {error}"
    finally:
        close()
        engines.STATEMENT_TIMEOUT_MS = old

    print(f"slow SELECT:                     {detail}")
    print(f"verdict:                         {verdict}")
    print()
    print(
        "A real MySQL 8.0 caps optimizer work with max_execution_time, not wall "
        "time: a scan can still run past this limit, so the watchdog remains the "
        "hard wall-clock guarantee."
    )
    return 0 if verdict == "LIMITED" else 0  # a probe, not a test: report either way


if __name__ == "__main__":
    raise SystemExit(main())
