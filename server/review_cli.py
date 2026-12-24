"""Host-only bridge for human decisions on relation edges.

MCP callers can propose, structurally verify and report runtime failures, but
cannot approve their own work. The panel's approve, reject and revoke buttons
reach this small stdin/stdout CLI instead; the reviewer identity is fixed here
and never comes from the request body.
"""

from __future__ import annotations

import json
import sys

import relations
import store


def run(command: dict) -> dict:
    if not isinstance(command, dict):
        raise store.StoreError("user_error", "the review command must be an object")
    action = str(command.get("op") or "").strip().lower()
    edge_id = str(command.get("edge_id") or "").strip()
    if not edge_id:
        raise store.StoreError("user_error", "edge_id is required", "pick an edge from the relation graph")
    profile, _secrets = store.resolve(command.get("datasource"))
    note = command.get("note") if isinstance(command.get("note"), str) else None
    if action == "approve":
        result = relations.approve(profile, edge_id, reviewer="human", note=note)
    elif action == "reject":
        reason = command.get("reason") if isinstance(command.get("reason"), str) else None
        result = relations.reject(profile, edge_id, reason=reason, note=note, reviewer="human")
    elif action == "revoke":
        reason = command.get("reason") if isinstance(command.get("reason"), str) else None
        result = relations.revoke(profile, edge_id, reason=reason, note=note, reviewer="human")
    else:
        raise store.StoreError("user_error", f"unknown review action: {action}", "use approve, reject or revoke")
    edge = result["edge"]
    return {
        "ok": True,
        "action": action,
        "previousStatus": result.get("previousStatus"),
        "changed": result.get("changed", True),
        "edge": {**edge, "cost": relations.cost_of(edge)},
    }


def _fail(code: str, message: str, hint: str | None = None) -> dict:
    error = {"code": code, "message": message}
    if hint:
        error["hint"] = hint
    return {"ok": False, "error": error}


def main() -> None:
    try:
        command = json.loads(sys.stdin.read() or "{}")
    except (ValueError, TypeError) as error:
        response = _fail("user_error", f"the review command is not JSON: {error}")
    else:
        try:
            response = run(command)
        except store.StoreError as error:
            response = _fail(error.code, error.message, getattr(error, "hint", None))
        except Exception as error:  # one JSON line always reaches the Host parser
            response = _fail("infra_error", f"{type(error).__name__}: {error}")
    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
