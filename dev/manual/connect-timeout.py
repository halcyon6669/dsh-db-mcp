"""Does a bare `engines.connect` give up on a socket that never answers?

The refresh watchdog is a second layer, so a probe that goes through
`bundle_cli.refresh_with_watchdog` cannot tell whether the *driver* was bounded
or the watchdog simply cut the run short. This probe removes the watchdog: it
calls `engines.connect` once, with a two-second deadline, against a TCP server
that accepts and then says nothing. Every socket engine must fail on its own
within roughly that deadline, and the error must carry the hint that names the
setting.

SQLite is skipped: a datasource is a file, and opening a file cannot hang the
way a TCP handshake can.

    python dev/manual/connect-timeout.py --kind postgres
    python dev/manual/connect-timeout.py --all --timeout-ms 2000

Each engine runs in a child process with a hard cap, because "the connect never
returned" is the failure under test and it has to be a result, not a hang.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2] / "server"
sys.path.insert(0, str(SERVER))

SOCKET_KINDS = ("postgres", "gauss", "mysql", "oracle")

# Enough shape for each driver to get as far as opening the socket. Oracle
# rejects a login with no password before it dials, which would pass for the
# wrong reason, so the probe always supplies one.
SHAPES = {
    "postgres": {},
    "gauss": {},
    "mysql": {},
    "oracle": {"serviceName": "FREE"},
}

PROBE_PASSWORD = "probe-only-not-a-secret"

# The child is capped at the deadline plus this, so a driver that ignores the
# deadline is reported instead of holding the shell open.
GRACE_MS = 8_000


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
            # Hold it open. Closing would let the driver report "server closed
            # the connection", a different and much easier case.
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
    return {"id": f"connect-{kind}", "kind": kind, "readOnly": True, "config": config}


def run_once(kind: str, timeout_ms: int) -> dict:
    """One bare connect against the sink; returns what happened."""
    import engines

    sink = Sink()
    outcome: dict = {"kind": kind, "timeoutMs": timeout_ms}
    started = time.perf_counter()
    try:
        connection, close = engines.connect(profile_for(kind, sink.port), PROBE_PASSWORD, timeout_ms=timeout_ms)
    except Exception as error:  # noqa: BLE001 - the failure is the expected result
        outcome["elapsedMs"] = round((time.perf_counter() - started) * 1000)
        outcome["failed"] = True
        outcome["code"] = getattr(error, "code", type(error).__name__)
        outcome["message"] = str(getattr(error, "message", error))[:300]
        outcome["hint"] = getattr(error, "hint", None)
        outcome["traceback"] = traceback.format_exc(limit=3)
    else:
        outcome["elapsedMs"] = round((time.perf_counter() - started) * 1000)
        outcome["failed"] = False
        try:
            close()
        except Exception:  # noqa: BLE001 - a stub close may not exist
            pass
    finally:
        sink.close()
    return outcome


def verdict_for(outcome: dict, timeout_ms: int) -> tuple[bool, str]:
    """PASS means: it gave up on its own, inside the deadline, with the hint."""
    if outcome.get("failed") is False:
        return False, "FAIL — the connect succeeded against a server that says nothing"
    deadline = timeout_ms + 2_000  # whole-second rounding plus scheduling slack
    elapsed = outcome.get("elapsedMs") or 0
    if elapsed > deadline:
        return False, f"FAIL — took {elapsed} ms, past the {deadline} ms deadline (the driver ignored it)"
    if not outcome.get("hint"):
        return False, "FAIL — it gave up, but the error carries no hint naming the setting"
    if "连接超时" not in str(outcome["hint"]):
        return False, "FAIL — the hint does not say the connection timed out"
    return True, f"PASS — gave up in {elapsed} ms with the connect-timeout hint"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", default="postgres", help="postgres, gauss, mysql or oracle")
    parser.add_argument("--all", action="store_true", help="run every socket engine")
    parser.add_argument("--timeout-ms", type=int, default=2000)
    parser.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.inner:
        print(json.dumps(run_once(args.kind, args.timeout_ms), ensure_ascii=False))
        return 0

    kinds = SOCKET_KINDS if args.all else (args.kind,)
    if any(kind not in SOCKET_KINDS for kind in kinds):
        print(f"only {', '.join(SOCKET_KINDS)} open a socket; sqlite has no connect deadline")
        return 2

    failures = 0
    results = []
    for kind in kinds:
        outcome = spawn(kind, args.timeout_ms)
        passed, verdict = verdict_for(outcome, args.timeout_ms)
        outcome["verdict"] = verdict
        outcome["pass"] = passed
        results.append(outcome)
        if not passed:
            failures += 1

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for outcome in results:
            print(f"engine            {outcome['kind']}")
            print(f"deadline          {outcome['timeoutMs']} ms")
            if outcome.get("returned") is False:
                print("returned          no")
            else:
                print(f"wall clock        {outcome.get('wallMs', outcome.get('elapsedMs'))} ms")
                print(f"error             {outcome.get('code')}")
                print(f"message           {str(outcome.get('message'))[:160]}")
                print(f"hint              {str(outcome.get('hint'))[:160]}")
            print()
            print(f"verdict           {outcome['verdict']}")
            print()
    return 0 if failures == 0 else 1


def spawn(kind: str, timeout_ms: int) -> dict:
    """Run one connect in a child so "never returned" is a result, not a hang."""
    allowance = timeout_ms + GRACE_MS
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--inner",
        "--kind",
        kind,
        "--timeout-ms",
        str(timeout_ms),
    ]
    started = time.perf_counter()
    try:
        # Decode the child's JSON as UTF-8 explicitly: the hint it reports is
        # Chinese, and the console codepage on a Chinese Windows is gbk, so a
        # text=True call would raise in its reader thread and hand back None.
        finished = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=allowance / 1000.0,
            env=dict(os.environ),
        )
    except subprocess.TimeoutExpired:
        return {
            "kind": kind,
            "timeoutMs": timeout_ms,
            "allowanceMs": allowance,
            "elapsedMs": round((time.perf_counter() - started) * 1000),
            "returned": False,
        }

    lines = [line for line in finished.stdout.splitlines() if line.strip()]
    if not lines:
        return {
            "kind": kind,
            "timeoutMs": timeout_ms,
            "returned": False,
            "stderr": finished.stderr[-400:],
        }
    outcome = json.loads(lines[-1])
    outcome["wallMs"] = round((time.perf_counter() - started) * 1000)
    outcome["allowanceMs"] = allowance
    outcome["returned"] = True
    return outcome


if __name__ == "__main__":
    sys.exit(main())
