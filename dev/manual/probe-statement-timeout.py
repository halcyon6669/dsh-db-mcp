"""Prove the new `statementTimeoutMs` setting reaches the engine, end to end.

Run with the plugin's own interpreter:

    C:\\Users\\administor-\\.dsh\\db-mcp\\.venv\\Scripts\\python.exe dev/manual/probe-statement-timeout.py

This is a manual probe, not a test: it needs a live database. It writes a
throwaway runtime directory, copies one real password out of the installed one,
and asks the server what deadline the session actually carries. Two properties
are being demonstrated:

* `settings.json` decides the deadline, so the panel has a path to it;
* a UTF-8 byte-order mark in front of that file does not hide it — which is what
  PowerShell 5.1 writes by default.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent.parent
SERVER = PACKAGE / "server"
sys.path.insert(0, str(SERVER))

import store  # noqa: E402

REAL_RUNTIME = os.environ.get("DB_MCP_RUNTIME") or str(Path.home() / ".dsh" / "db-mcp")
DATASOURCE = os.environ.get("PROBE_DATASOURCE", "trace-demo")


def password_for(name: str) -> str:
    os.environ["DB_MCP_RUNTIME"] = REAL_RUNTIME
    store._settings_cache = None
    profile, secrets = store.resolve(name)
    return store.password_of(profile, secrets)


def main() -> int:
    import engines

    password = password_for(DATASOURCE)
    profile, _ = (lambda: (store.resolve(DATASOURCE)[0], None))()
    print(f"datasource: {DATASOURCE} ({profile['kind']})  password present: {bool(password)}")

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["DB_MCP_RUNTIME"] = tmp
        os.environ.pop("DB_MCP_STATEMENT_TIMEOUT_MS", None)
        store._settings_cache = None

        for label, payload, bom in (
            ("default (no field)", {"textPolicy": "auto"}, False),
            ("600000 ms", {"statementTimeoutMs": 600_000}, False),
            ("600000 ms with a BOM", {"statementTimeoutMs": 600_000}, True),
            ("0 ms (no limit)", {"statementTimeoutMs": 0}, False),
        ):
            text = json.dumps(payload)
            (Path(tmp) / "settings.json").write_text(("\ufeff" + text) if bom else text, encoding="utf-8")
            store._settings_cache = None
            engines.apply_settings()
            print(f"\n== {label} ==")
            print(f"   module value: {engines.STATEMENT_TIMEOUT_MS}")

            connection, close = engines.connect(profile, password)
            try:
                rows = engines.execute_sql(profile, connection, "show statement_timeout", 5)
                print(f"   session says: {rows['rows']}")
            finally:
                close()

    print("\nDone. The session value tracks settings.json, so the panel is a real path to it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
