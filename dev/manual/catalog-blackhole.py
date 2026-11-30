"""Does a refresh come back, and does it call the tables "not checked"?

Points a real refresh at a TCP server that accepts the connection and then never
says anything. Nothing here can answer, so every table must end up in
``notChecked`` and the call must return within the run's budget plus a small
allowance — a refresh that blocks forever would hold the panel's request open
and look like a hung plugin.

Run it per engine; it is a manual probe, not part of `npm test`:

    python dev/manual/catalog-blackhole.py --kind postgres
    python dev/manual/catalog-blackhole.py --kind mysql --budget-ms 5000

Every engine is started as a subprocess of itself with a hard cap, because the
interesting failure is precisely "the call never returned" and that has to be
reported as a result rather than hang the shell.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import traceback
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2] / "server"
sys.path.insert(0, str(SERVER))

MARGIN_MS = 5_000

# What each engine needs before it will even try to talk: nothing here is a real
# database, so the values only have to be well-formed. Oracle rejects a login
# with no password before it opens a socket, which would make the probe pass for
# the wrong reason, so it is given one below.
SHAPES = {
    "postgres": {},
    "gauss": {},
    "mysql": {},
    "oracle": {"serviceName": "FREE"},
    "sqlite": {},
}

PROBE_PASSWORD = "probe-only-not-a-secret"

# SQLite is the one engine with no network layer: a datasource is a file, and
# opening a file cannot hang the way a TCP connect can. Pointing it at the sink
# would test nothing, so the probe says so instead of inventing a pass.
NO_SOCKET = {"sqlite": "SQLite opens a file, not a socket — this probe cannot speak to it"}


class Sink:
    """Accept connections, read nothing, answer nothing."""

    def __init__(self) -> None:
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(128)
        self.port = self.server.getsockname()[1]
        self.held: list[socket.socket] = []
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            # Keep it open: closing would let the driver report "server closed
            # the connection", which is a different (and easier) case.
            self.held.append(client)

    def close(self) -> None:
        for client in self.held:
            try:
                client.close()
            except OSError:
                pass
        try:
            self.server.close()
        except OSError:
            pass


def profile_for(kind: str, port: int) -> dict:
    config = {
        "host": "127.0.0.1",
        "port": port,
        "database": "smoke",
        "user": "probe",
    }
    config.update(SHAPES.get(kind) or {})
    return {"id": f"blackhole-{kind}", "kind": kind, "readOnly": True, "config": config}


def payload(tables: int) -> dict:
    edges = []
    for index in range(tables):
        edges.append(
            {
                "from": {"table": f"t_a{index}", "column": "id"},
                "to": {"table": f"t_b{index}", "column": "a_id"},
                "status": "confirmed",
            }
        )
    return {"schemaVersion": 1, "kind": "db-mcp-bundle", "edges": edges, "scenes": []}


def run_once(kind: str, tables: int, budget_ms: int) -> dict:
    """One refresh against the sink; returns what happened, including failure."""
    import bundle_cli  # imported here so the subprocess flag can be parsed first
    import store

    # refresh() asks store for the password of the datasource, and with no
    # secrets file it would stop before opening a socket — a pass for the wrong
    # reason. Patching the module refresh actually reads is the only honest way
    # to get past that without writing a secrets file.
    store.password_of = lambda profile, secrets=None: PROBE_PASSWORD
    store.load_secrets = lambda: {}

    sink = Sink()
    runtime = Path(os.environ.get("TEMP") or "/tmp") / f"dbmcp-blackhole-{os.getpid()}"
    runtime.mkdir(parents=True, exist_ok=True)
    os.environ["DB_MCP_RUNTIME"] = str(runtime)
    # The budget the run should honour is the one the caller asked for, so the
    # settings file carries it rather than a module default.
    (runtime / "settings.json").write_text(
        json.dumps({"catalog": {"perTableMs": budget_ms, "totalMs": budget_ms}}),
        encoding="utf-8",
    )
    profile = profile_for(kind, sink.port)
    started = time.perf_counter()
    outcome: dict = {"kind": kind, "tables": tables, "budgetMs": budget_ms}
    try:
        # The watchdog is the fix under test, and the host reaches it through
        # refresh_with_watchdog (the CLI op calls the same wrapper). Calling the
        # bare refresh here would bypass the wall-clock guarantee entirely and
        # report a hang that the real caller never sees.
        result = bundle_cli.refresh_with_watchdog(
            profile, payload=payload(tables), timeout_ms=budget_ms
        )
        outcome["ok"] = True
        outcome["timedOut"] = bool(result.get("timedOut"))
        outcome["checked"] = len(result.get("checked") or [])
        outcome["missing"] = len(result.get("missing") or [])
        outcome["notChecked"] = len(result.get("notChecked") or [])
        outcome["timing"] = result.get("timing")
    except Exception as error:  # noqa: BLE001 - the point is to see this, not handle it
        outcome["ok"] = False
        outcome["error"] = f"{type(error).__name__}: {error}"
        outcome["traceback"] = traceback.format_exc(limit=3)
    finally:
        outcome["elapsedMs"] = round((time.perf_counter() - started) * 1000)
        sink.close()
    return outcome


def judge(outcome: dict, allowance: int, wanted_tables: int) -> tuple[str, bool]:
    """The verdict and whether it is a pass, from one child's answer.

    A pass needs all of it: no `error`, the deadline was reached (`timedOut`),
    every wanted table left unchecked, nothing read, and the answer inside the
    allowance. Anything less gets a non-zero exit, because a run that proves
    nothing must not look green in a log.
    """
    within = bool(outcome.get("wallMs", allowance) <= allowance)
    all_not_checked = bool(
        outcome.get("ok")
        and outcome.get("notChecked") == wanted_tables
        and outcome.get("checked") == 0
        and outcome.get("missing") == 0
    )
    if outcome.get("error") or not outcome.get("ok"):
        return (
            "UNEXPECTED — the refresh raised instead of reaching its deadline, so this"
            " run says nothing about the budget; see `error`.",
            False,
        )
    if not outcome.get("timedOut"):
        return (
            "UNEXPECTED — the call returned without timing out; the deadline was not"
            " reached, so the watchdog was never exercised.",
            False,
        )
    if not within or not all_not_checked:
        return "FAIL — returned, but the counts or the timing disagree", False
    return "PASS — returned inside the allowance, every table not checked", True


def self_check() -> int:
    """The three verdicts, on answers that were written down once and kept.

    No database and no sockets: these are the shapes a child can print. The
    first one is the case that used to be reported as a pass.
    """
    cases = [
        (
            "raised instead of reaching the deadline",
            {"ok": False, "error": "OperationalError: connection refused"},
            False,
        ),
        (
            "returned without ever timing out",
            {"ok": True, "timedOut": False, "checked": 4, "notChecked": 6, "missing": 0},
            False,
        ),
        (
            "reached the deadline, every table left unchecked",
            {"ok": True, "timedOut": True, "checked": 0, "notChecked": 10, "missing": 0},
            True,
        ),
    ]
    failures = 0
    for label, outcome, wanted in cases:
        verdict, passed = judge(dict(outcome, wallMs=0), 5000, 10)
        ok = passed is wanted
        failures += 0 if ok else 1
        print(f"  {'ok  ' if ok else 'FAIL'} {label}: {verdict.split(' —')[0]}")
    print(f"self-check: {len(cases) - failures}/{len(cases)} verdicts as expected")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", default="postgres", help="postgres, gauss, mysql, oracle, sqlite")
    parser.add_argument("--tables", type=int, default=5)
    parser.add_argument("--budget-ms", type=int, default=3000)
    parser.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help="print the numbers as JSON")
    parser.add_argument("--self-check", action="store_true",
                        help="check the three verdicts against recorded answers, no database")
    args = parser.parse_args()

    if args.self_check:
        return self_check()

    if args.kind in NO_SOCKET and not args.inner:
        emit(
            {
                "kind": args.kind,
                "budgetMs": args.budget_ms,
                "verdict": f"SKIPPED — {NO_SOCKET[args.kind]}",
                "returned": True,
            },
            args.json,
        )
        return 0

    if not args.inner:
        return spawn(args)

    outcome = run_once(args.kind, args.tables, args.budget_ms)
    print(json.dumps(outcome, ensure_ascii=False))
    return 0


def spawn(args) -> int:
    """Run the probe in a child so "never returned" is a result, not a hang."""
    import subprocess

    # The watchdog itself returns at budget + margin. The host's CLI call adds a
    # little grace before it kills the child, so the probe must allow the same:
    # at exactly budget + margin the watchdog's answer races with our own cap and
    # we would report a hang that the real caller never sees.
    allowance = args.budget_ms + MARGIN_MS + 3000
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--inner",
        "--kind",
        args.kind,
        "--tables",
        str(args.tables),
        "--budget-ms",
        str(args.budget_ms),
    ]
    started = time.perf_counter()
    try:
        # Read the child's JSON as UTF-8 explicitly. Its verdict text carries a
        # dash and its errors can carry Chinese, and a pipe on a Chinese Windows
        # is decoded as gbk by default, which raises in the reader thread and
        # hands back None instead of a result.
        finished = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=allowance / 1000.0,
            env=dict(os.environ),
        )
    except subprocess.TimeoutExpired:
        elapsed = round((time.perf_counter() - started) * 1000)
        verdict = {
            "kind": args.kind,
            "budgetMs": args.budget_ms,
            "allowanceMs": allowance,
            "elapsedMs": elapsed,
            "returned": False,
            "verdict": "FAIL — the call never came back, so no budget was honoured",
        }
        emit(verdict, args.json)
        return 1

    elapsed = round((time.perf_counter() - started) * 1000)
    line = [part for part in finished.stdout.splitlines() if part.strip()]
    if not line:
        verdict = {
            "kind": args.kind,
            "budgetMs": args.budget_ms,
            "elapsedMs": elapsed,
            "returned": False,
            "verdict": "FAIL — the child said nothing",
            "stderr": finished.stderr[-400:],
        }
        emit(verdict, args.json)
        return 1

    outcome = json.loads(line[-1])
    outcome["budgetMs"] = args.budget_ms
    outcome["allowanceMs"] = allowance
    outcome["wallMs"] = elapsed
    outcome["withinAllowance"] = elapsed <= allowance
    # Each edge names two endpoints (t_aN from, t_bN to), so the wanted-table
    # set is twice the edge count. Refresh talks about tables, not edges.
    wanted_tables = args.tables * 2
    outcome["wantedTables"] = wanted_tables
    outcome["allNotChecked"] = bool(
        outcome.get("ok")
        and outcome.get("notChecked") == wanted_tables
        and outcome.get("checked") == 0
        and outcome.get("missing") == 0
    )
    outcome["verdict"], passed = judge(outcome, allowance, wanted_tables)
    emit(outcome, args.json)
    return 0 if passed else 1


def emit(outcome: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(outcome, ensure_ascii=False))
        return
    print(f"engine            {outcome['kind']}")
    print(f"budget            {outcome['budgetMs']} ms (+{MARGIN_MS} ms allowance)")
    clock = outcome.get("wallMs", outcome.get("elapsedMs"))
    if clock is not None:
        print(f"wall clock        {clock} ms")
    if outcome.get("returned") is False:
        print(f"returned          no")
    else:
        inside = outcome.get("elapsedMs")
        print(f"returned          yes{f' ({inside} ms inside the child)' if inside is not None else ''}")
        for key in ("checked", "missing", "notChecked"):
            if key in outcome:
                print(f"  {key:<14}{outcome[key]}")
        if "allNotChecked" in outcome:
            print(f"all not checked   {outcome.get('allNotChecked')}")
    if outcome.get("error"):
        print(f"error             {outcome['error'][:160]}")
    print()
    print(f"verdict           {outcome['verdict']}")


if __name__ == "__main__":
    raise SystemExit(main())
