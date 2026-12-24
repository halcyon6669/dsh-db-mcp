"""Read-only local exploration of data-driven relation candidates.

    profile_cli.py --datasource <id> --plan
    profile_cli.py --datasource <id> --sample [--schema s] [--table t ...] [--limit n]
    profile_cli.py --datasource <id> --confirm probe_xxx [...]

Plan ranks eligible column pairs without touching data. Sample runs the same
bounded shallow profiling as the MCP tool but persists nothing: no graph edges,
no audit rows, no pending server plans. Confirmation is intentionally only
available for server-issued probe ids still pending in this process; a fresh
CLI invocation has none, so human-approved deep scans belong in the panel/MCP
server session where those plans were created.
"""

from __future__ import annotations

import argparse
import json
import sys

import engines
import profiling
import relations
import store


def _fail(code: str, message: str, hint: str | None = None) -> dict:
    error = {"code": code, "message": message}
    if hint:
        error["hint"] = hint
    return {"ok": False, "error": error}


def _open(datasource: str | None):
    profile, secrets = store.resolve(datasource)
    password = store.password_of(profile, secrets)
    connection, close = engines.connect(profile, password)
    return profile, connection, close


def _plan(profile: dict, connection, schema: str | None, tables: list[str] | None, limit: int) -> dict:
    settings = relations.profiling_settings()
    profiler = profiling._Profiler(profile, connection, settings)
    try:
        infos = profiling._scope_tables(profile, connection, schema, tables, profiler)
        ranked = profiling._rank_pairs(infos)
        cap = max(1, min(int(limit), int(settings["maxPairs"])))
        return {
            "ok": True,
            "action": "plan",
            "persisted": False,
            "tables": [info.get("table") for info in infos],
            "totalPairs": len(ranked),
            "pairs": [
                {
                    "from": pair.child.endpoint_dict(),
                    "to": pair.parent.endpoint_dict(),
                    "score": pair.score,
                    "indexed": pair.indexed,
                    "parentPrimary": pair.parent_primary,
                }
                for pair in ranked[:cap]
            ],
        }
    finally:
        profiler.close()


def run(argv: list[str]) -> dict:
    parser = argparse.ArgumentParser(prog="profile_cli.py", description="Read-only relation profiling on a registered datasource.")
    parser.add_argument("--datasource", help="datasource id or display name")
    parser.add_argument("--schema", help="one schema to inspect")
    parser.add_argument("--table", action="append", dest="tables", help="limit scope to this table (repeatable)")
    parser.add_argument("--limit", type=int, default=20, help="maximum column pairs (1..20)")
    parser.add_argument("--plan", action="store_true", help="rank eligible pairs without running queries")
    parser.add_argument("--sample", action="store_true", help="bounded shallow sample; writes nothing")
    parser.add_argument("--confirm", nargs="+", metavar="PROBE_ID", help="run pending full probes (server session only)")
    args = parser.parse_args(argv)
    if not (args.plan or args.sample or args.confirm):
        return _fail("user_error", "choose --plan, --sample or --confirm", "run with --help for examples")
    if args.plan and (args.sample or args.confirm):
        return _fail("user_error", "--plan cannot be combined with --sample or --confirm")
    if args.confirm:
        # Pending plans deliberately live only in the MCP server process.
        return _fail(
            "user_error",
            "confirmation plans are held in the MCP server's memory, not this fresh CLI process",
            "keep the opaque probeId from the MCP/panel result and confirm it in that same server session",
        )
    profile, connection, close = _open(args.datasource)
    try:
        if args.plan:
            return _plan(profile, connection, args.schema, args.tables, args.limit)
        result = profiling.profile_relations(
            profile, connection, schema=args.schema, tables=args.tables,
            limit=args.limit, persist=False,
        )
        return {"ok": True, "action": "sample", "persisted": False, **result}
    finally:
        close()


def main() -> None:
    try:
        response = run(sys.argv[1:])
    except SystemExit:
        raise
    except store.StoreError as error:
        response = _fail(error.code, error.message, getattr(error, "hint", None))
    except Exception as error:  # one JSON line always reaches the caller
        response = _fail("infra_error", f"{type(error).__name__}: {error}")
    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
