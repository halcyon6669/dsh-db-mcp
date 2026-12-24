"""The relation graph: which columns join, who proved it, and who approved it.

An edge is directional like a foreign key: ``from`` is the many side that holds
the value, ``to`` is the one side it points at. Truth and cost are deliberately
separate. Correctness travels through candidate -> verified -> approved (or is
declared by the database catalog). Latency, fanout and scan cost are recorded
from server-observed trace steps and only decide whether a step needs a cost
confirmation; they never make a relation trustworthy.

Only the Host review CLI may approve, reject or revoke an edge. MCP callers may
propose, ask the server to check columns and report failures, but cannot submit
timing/fanout measurements or confirm their own proposals.
"""
from __future__ import annotations

import functools
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import store

SCHEMA_VERSION = 3
STATUSES = ("candidate", "verified", "approved", "declared", "stale", "rejected")
# Kept for callers that imported the old names.
AUTO_STATUSES = ("approved", "declared")
SOURCES = ("fk", "manual", "inferred", "audit_mined", "imported", "profiled")
HISTORY_LIMIT = 50
EDGE_LIMIT = 500
PLACES_LIMIT = 10
EVIDENCE_LIMIT = 50
SOURCE_RANK = {"inferred": 0, "profiled": 1, "audit_mined": 1, "imported": 1, "manual": 2, "fk": 3}

# Cost thresholds only gate whether a trace step needs a cost confirmation;
# they never change relation trust.
SLOW_MS = 200
TIMING_WINDOW = 5
SLOW_FACTOR = 5
BIG_TABLE_ROWS = 1_000_000
COST_DEFAULTS = {
    "slowMs": SLOW_MS,
    "timingWindow": TIMING_WINDOW,
    "bigTableRows": BIG_TABLE_ROWS,
}
COST_CAPS = {
    "slowMs": (10, 60_000),
    "timingWindow": (1, 20),
    "bigTableRows": (1_000, 1_000_000_000),
}
PROFILE_DEFAULTS = {
    "maxPairs": 20,
    "rowCap": 500,
    "batchSize": 50,
    "budgetMs": 15_000,
    "lowCardMax": 8,
    "lowCardPercent": 5,
    "minSample": 20,
    "sampleTtlHours": 24,
    "fullTtlDays": 7,
    "confirmTtlSeconds": 120,
}
# Hard upper bounds: settings may lower a budget, never widen these.
PROFILE_CAPS = {
    "maxPairs": (1, 20),
    "rowCap": (10, 500),
    "batchSize": (1, 50),
    "budgetMs": (500, 15_000),
    "lowCardMax": (1, 100),
    "lowCardPercent": (1, 100),
    "minSample": (1, 500),
    "sampleTtlHours": (1, 168),
    "fullTtlDays": (1, 30),
    "confirmTtlSeconds": (10, 300),
}
VERDICTS = ("too_many", "missing", "irrelevant", "withdrawn")
# Compatibility export: old graphs are read without discarding what they knew.
LEGACY_STATUS = {"pending": "candidate", "confirmed": "verified", "trusted": "verified"}
TOO_MANY_REASONS = ("wrong_column", "needs_condition", "not_unique")


def _now() -> str:
    stamp = datetime.now(timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{stamp.microsecond // 1000:03d}Z"


def _clamp_cost(key: str, value) -> int:
    low, high = COST_CAPS[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return COST_DEFAULTS[key]
    number = int(value)
    return max(low, min(high, number))


def cost_settings() -> dict:
    """The cost thresholds, read fresh from settings.json on every call."""
    values = dict(COST_DEFAULTS)
    try:
        with (store.runtime_dir() / "settings.json").open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return values
    cost = data.get("cost") if isinstance(data, dict) else None
    if not isinstance(cost, dict):
        return values
    for key in COST_DEFAULTS:
        if key in cost:
            values[key] = _clamp_cost(key, cost[key])
    return values


def profiling_settings() -> dict:
    """Profiling budgets, read fresh from settings.json and clamped to hard caps."""
    values = dict(PROFILE_DEFAULTS)
    try:
        with (store.runtime_dir() / "settings.json").open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return values
    configured = data.get("profiling") if isinstance(data, dict) else None
    if not isinstance(configured, dict):
        return values
    for key, (low, high) in PROFILE_CAPS.items():
        raw = configured.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        values[key] = max(low, min(high, int(raw)))
    return values


def _source_key(profile: dict) -> str:
    identity = profile.get("id")
    if identity:
        return str(identity)
    seed = json.dumps(
        {"kind": profile.get("kind"), "name": profile.get("name"), "config": profile.get("config")},
        sort_keys=True,
        default=str,
    )
    return "inline-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def path_of(profile: dict) -> Path:
    return store.runtime_dir() / "relations" / f"{_source_key(profile)}.json"


def _blank(profile: dict) -> dict:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "datasource": profile.get("id") or _source_key(profile),
        "kind": profile.get("kind"),
        "updatedAt": None,
        "edges": [],
    }


def _normalize_edge(edge: dict) -> dict:
    """Repair fields written by older versions, conservatively.

    Old pending rows become candidates. Old confirmed/trusted rows become
    verified, never approved: their previous self-reported evidence is not a
    human approval. Old catalog pending rows are declared constraints.
    """
    if not isinstance(edge.get("stats"), dict):
        edge["stats"] = {}
    stats = _stats_of(edge)
    raw = str(edge.get("status") or "candidate").lower()
    if raw in LEGACY_STATUS:
        edge["status"] = "declared" if raw == "pending" and edge.get("source") == "fk" else LEGACY_STATUS[raw]
        if raw in ("confirmed", "trusted"):
            stats["legacyStatus"] = raw
    elif raw not in STATUSES:
        edge["status"] = "candidate"
    if not isinstance(edge.get("places"), list):
        edge["places"] = []
    if not isinstance(edge.get("evidence"), list):
        edge["evidence"] = []
    if not isinstance(edge.get("history"), list):
        edge["history"] = []
    if "approval" not in edge:
        edge["approval"] = None
    if "verification" not in edge:
        edge["verification"] = None
    if not isinstance(edge.get("profile"), dict):
        edge["profile"] = None
    return edge


def load(profile: dict) -> dict:
    """Read the graph, or start an empty one. A corrupt file is an error."""
    target = path_of(profile)
    try:
        with target.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return _blank(profile)
    except json.JSONDecodeError as error:
        raise store.StoreError(
            "infra_error",
            f"{target.name} is not valid JSON: {error}",
            f"repair or delete {target} — deleting it starts an empty relation graph",
        ) from error
    if not isinstance(data, dict) or not isinstance(data.get("edges"), list):
        raise store.StoreError(
            "infra_error",
            f"{target.name} has no edges array",
            f"repair or delete {target} — deleting it starts an empty relation graph",
        )
    doc = _blank(profile)
    doc.update({key: value for key, value in data.items() if key != "edges"})
    doc["schemaVersion"] = SCHEMA_VERSION
    doc["edges"] = [_normalize_edge(edge) for edge in data["edges"] if isinstance(edge, dict)]
    return doc


def save(profile: dict, doc: dict) -> None:
    doc["schemaVersion"] = SCHEMA_VERSION
    doc["updatedAt"] = _now()
    store.write_document(path_of(profile), doc)


def _serialized(function):
    @functools.wraps(function)
    def wrapper(profile, *args, **kwargs):
        with store.document_lock(path_of(profile)):
            return function(profile, *args, **kwargs)

    return wrapper


def _endpoint(table: str, column: str, side: str, schema: str | None = None) -> dict:
    table = str(table or "").strip()
    column = str(column or "").strip()
    if "." in table:
        owner, _, rest = table.rpartition(".")
        owner = owner.strip().strip('"`[]')
        rest = rest.strip().strip('"`[]')
        if owner and rest:
            table = rest
            schema = schema or owner
    if not table or not column:
        raise store.StoreError(
            "user_error",
            f"an edge needs a table and a column on both sides ({side} is incomplete)",
            "pass from_table, from_column, to_table and to_column",
        )
    endpoint = {"table": table, "column": column}
    owner = str(schema or "").strip()
    if owner:
        endpoint["schema"] = owner
    return endpoint


def _spelled(endpoint: dict) -> str:
    owner = str(endpoint.get("schema") or "").strip()
    name = f"{endpoint['table']}.{endpoint['column']}"
    return f"{owner}.{name}" if owner else name


def _bare(endpoint: dict) -> dict:
    return {"table": endpoint.get("table"), "column": endpoint.get("column")}


def _bare_match(edge: dict, frm: dict, to: dict) -> bool:
    for side, wanted in (("from", frm), ("to", to)):
        stored = edge.get(side) or {}
        if str(stored.get("schema") or "").strip():
            return False
        if str(stored.get("table") or "").casefold() != str(wanted.get("table") or "").casefold():
            return False
        if str(stored.get("column") or "").casefold() != str(wanted.get("column") or "").casefold():
            return False
    return True


def _adopt_schema(edge: dict, frm: dict, to: dict) -> dict:
    edge["from"] = dict(edge.get("from") or {}, **{"table": frm.get("table"), "column": frm.get("column")})
    edge["to"] = dict(edge.get("to") or {}, **{"table": to.get("table"), "column": to.get("column")})
    for side, wanted in (("from", frm), ("to", to)):
        owner = str(wanted.get("schema") or "").strip()
        if owner:
            edge[side]["schema"] = owner
    edge["id"] = edge_id(edge["from"], edge["to"])
    return edge


def edge_id(frm: dict, to: dict) -> str:
    seed = f"{_spelled(frm)}->{_spelled(to)}".casefold()
    return "e_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:6]


def _blank_edge(frm: dict, to: dict, source: str, note: str | None) -> dict:
    now = _now()
    return {
        "id": edge_id(frm, to),
        "from": frm,
        "to": to,
        "source": source,
        "status": "candidate",
        "condition": None,
        "note": note,
        "places": [],
        "evidence": [],
        "verification": None,
        "approval": None,
        "profile": None,
        "stats": {
            "confirmCount": 0,
            "rejectCount": 0,
            "lastVerifiedAt": None,
            "avgFanout": None,
            "maxFanout": None,
            "hitCount": 0,
            "emptyCount": 0,
            "inconclusiveCount": 0,
            "indexed": None,
            "unique": None,
            "rowEstimate": None,
            "timings": [],
            "lastMs": None,
            "avgMs": None,
        },
        "history": [{"at": now, "action": "created", "by": "agent", "note": note}],
        "createdAt": now,
        "updatedAt": now,
    }


def _record(edge: dict, action: str, by: str = "agent", note: str | None = None, **extra) -> None:
    now = _now()
    edge["updatedAt"] = now
    history = edge.setdefault("history", [])
    entry = {"at": now, "action": action, "by": by, "note": note}
    entry.update({key: value for key, value in extra.items() if value is not None})
    history.append(entry)
    del history[:-HISTORY_LIMIT]


def find(profile: dict, target_id: str) -> tuple[dict, dict]:
    doc = load(profile)
    wanted = str(target_id or "").strip()
    for edge in doc["edges"]:
        if edge.get("id") == wanted:
            return doc, edge
    known = ", ".join(str(edge.get("id")) for edge in doc["edges"][:10])
    raise store.StoreError(
        "user_error",
        f"unknown edge: {target_id}",
        f"call list_edges to see the ids ({known or 'none yet'})",
    )


def counts(edges: list[dict]) -> dict:
    tally = {status: 0 for status in STATUSES}
    for edge in edges:
        status = edge.get("status")
        if status in tally:
            tally[status] += 1
    return tally


def _sort_key(edge: dict) -> tuple:
    frm = edge.get("from") or {}
    to = edge.get("to") or {}
    return (
        str(frm.get("table") or "").casefold(),
        str(frm.get("column") or "").casefold(),
        str(to.get("table") or "").casefold(),
        str(to.get("column") or "").casefold(),
    )


def list_edges(
    profile: dict,
    status: str | None = None,
    source: str | None = None,
    limit: int = EDGE_LIMIT,
) -> dict:
    doc = load(profile)
    wanted_status = str(status or "").strip().lower() or None
    if wanted_status in LEGACY_STATUS:
        wanted_status = LEGACY_STATUS[wanted_status]
    if wanted_status and wanted_status not in STATUSES:
        raise store.StoreError("user_error", f"unknown status: {status}", "use one of: " + ", ".join(STATUSES))
    wanted_source = str(source or "").strip().lower() or None
    if wanted_source and wanted_source not in SOURCES:
        raise store.StoreError("user_error", f"unknown source: {source}", "use one of: " + ", ".join(SOURCES))
    edges = doc["edges"]
    tally = counts(edges)
    selected = [
        edge for edge in edges
        if (wanted_status is None or edge.get("status") == wanted_status)
        and (wanted_source is None or edge.get("source") == wanted_source)
    ]
    selected.sort(key=_sort_key)
    total = len(selected)
    cap = max(1, int(limit))
    shown = selected[:cap]
    return {
        "edges": [dict(edge, cost=cost_of(edge)) for edge in shown],
        "counts": tally,
        "total": total,
        "truncated": total > cap,
    }


def _evidence_items(items) -> list[dict]:
    if items is None:
        return []
    if isinstance(items, (dict, str)):
        items = [items]
    if not isinstance(items, list):
        return []
    result = []
    for item in items:
        if isinstance(item, dict):
            clean = {str(key): value for key, value in item.items() if value is not None}
            if clean:
                result.append(clean)
        elif isinstance(item, str) and item.strip():
            result.append({"kind": "note", "summary": item.strip()[:1000]})
    return result


def _append_evidence(edge: dict, items, limit: int = EVIDENCE_LIMIT) -> bool:
    current = edge.setdefault("evidence", [])
    if not isinstance(current, list):
        current = []
        edge["evidence"] = current
    changed = False
    for item in _evidence_items(items):
        fingerprint = json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
        if any(json.dumps(old, sort_keys=True, ensure_ascii=False, default=str) == fingerprint for old in current):
            continue
        if len(current) >= limit:
            # Keep the newest evidence, not just whichever was read first.
            del current[0]
        current.append(item)
        changed = True
    return changed


def _carry_places(edge: dict, row: dict) -> bool:
    incoming = row.get("places")
    if not isinstance(incoming, list):
        return False
    current = edge.get("places")
    if not isinstance(current, list):
        current = []
    merged = list(current)
    for place in incoming:
        text = str(place or "").strip()
        if text and text not in merged and len(merged) < PLACES_LIMIT:
            merged.append(text)
    if merged == current:
        return False
    edge["places"] = merged
    return True


def _carry_cost(edge: dict, row: dict) -> None:
    indexed = row.get("indexed")
    estimate = row.get("rowEstimate")
    if not isinstance(indexed, bool) and not isinstance(estimate, (int, float)):
        return
    stats = _stats_of(edge)
    if isinstance(indexed, bool):
        stats["indexed"] = indexed
    if isinstance(estimate, (int, float)) and not isinstance(estimate, bool):
        stats["rowEstimate"] = int(estimate)


def _clean_profile(value) -> dict | None:
    """Keep aggregate profile evidence only; raw samples never reach disk."""
    if not isinstance(value, dict) or value.get("method") != "server_profile":
        return None
    grade = str(value.get("grade") or "")
    if grade not in ("A", "B", "C", "D"):
        return None

    def integer(raw) -> int | None:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        return max(0, int(raw))

    sampling_raw = value.get("sampling") if isinstance(value.get("sampling"), dict) else {}
    observed_raw = value.get("observed") if isinstance(value.get("observed"), dict) else {}
    coverage_raw = value.get("coverage") if isinstance(value.get("coverage"), dict) else {}
    cleaning = {
        "method": "server_profile",
        "policy": "strict-v1",
        "runId": str(value.get("runId") or "")[:128],
        "profiledAt": str(value.get("profiledAt") or "")[:40],
        "expiresAt": str(value.get("expiresAt") or "")[:40],
        "sourceVersion": str(value.get("sourceVersion") or "")[:160],
        "depth": "full" if value.get("depth") == "full" else "shallow",
        "grade": grade,
        "sampling": {
            "mode": "head",
            "rowCap": integer(sampling_raw.get("rowCap")) or 0,
            "observedRows": integer(sampling_raw.get("observedRows")) or 0,
            "observedDistinct": integer(sampling_raw.get("observedDistinct")) or 0,
            "truncated": bool(sampling_raw.get("truncated")),
        },
        "observed": {
            key: integer(observed_raw.get(key)) or 0
            for key in (
                "probedDistinct",
                "matchedDistinct",
                "unmatchedDistinct",
                "parentFoundDistinct",
                "unmatchedRows",
                "orphanRows",
            )
        },
        "coverage": {
            "complete": bool(coverage_raw.get("complete")),
            "reason": str(coverage_raw.get("reason") or "")[:80],
            "ms": integer(coverage_raw.get("ms")) or 0,
            "queries": integer(coverage_raw.get("queries")) or 0,
        },
        "flags": [flag for flag in (value.get("flags") or []) if flag in ("commonDomain", "directionAmbiguous")],
    }
    return cleaning


@_serialized
def record_profile(profile: dict, findings: list[dict]) -> dict:
    """Attach aggregate observations without touching trust or reopening rejections."""
    doc = load(profile)
    edges = doc["edges"]
    created = 0
    updated = 0
    skipped = 0
    rejected = 0
    touched_edges: list[dict] = []
    items: list[dict] = []
    for row in findings or []:
        if not isinstance(row, dict):
            skipped += 1
            items.append({"edge": None, "rejected": False})
            continue
        evidence = _clean_profile(row.get("profile"))
        if evidence is None:
            skipped += 1
            items.append({"edge": None, "rejected": False})
            continue
        try:
            frm = _endpoint(row.get("table"), row.get("column"), "from", row.get("schema"))
            to = _endpoint(row.get("refTable"), row.get("refColumn"), "to", row.get("refSchema"))
        except store.StoreError:
            skipped += 1
            items.append({"edge": None, "rejected": False})
            continue
        wanted = edge_id(frm, to)
        edge = next((item for item in edges if item.get("id") == wanted), None)
        if edge is None:
            legacy = [item for item in edges if _bare_match(item, frm, to)]
            if len(legacy) == 1:
                edge = legacy[0]
        if edge is None:
            edge = _blank_edge(frm, to, "profiled", None)
            _carry_cost(edge, row)
            edge["profile"] = evidence
            _record(edge, "profiled from data", by="server", note=f"evidence grade {evidence['grade']}")
            edges.append(edge)
            created += 1
            touched_edges.append(edge)
            items.append({"edge": edge, "rejected": False})
            continue
        _carry_cost(edge, row)
        if edge.get("status") == "rejected":
            # Profiling is an observation, never an appeal against a human no.
            rejected += 1
            skipped += 1
            items.append({"edge": None, "rejected": True})
            continue
        if edge.get("profile") == evidence:
            skipped += 1
            touched_edges.append(edge)
            items.append({"edge": edge, "rejected": False})
            continue
        edge["profile"] = evidence
        _record(edge, "profile updated", by="server", note=f"evidence grade {evidence['grade']}")
        updated += 1
        touched_edges.append(edge)
        items.append({"edge": edge, "rejected": False})
    if created or updated:
        save(profile, doc)
    return {
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "rejected": rejected,
        "edges": touched_edges,
        "items": items,
    }


@_serialized
def propose(
    profile: dict,
    from_table: str,
    from_column: str,
    to_table: str,
    to_column: str,
    condition: str | None = None,
    note: str | None = None,
    source: str = "manual",
    indexed: bool | None = None,
    row_estimate: int | None = None,
    from_schema: str | None = None,
    to_schema: str | None = None,
    evidence=None,
) -> dict:
    """Add or update a proposal. It is a candidate, never self-confirmed."""
    frm = _endpoint(from_table, from_column, "from", from_schema)
    to = _endpoint(to_table, to_column, "to", to_schema)
    if source not in ("manual", "inferred"):
        raise store.StoreError("user_error", f"unknown proposal source: {source}", "use manual or inferred")
    doc = load(profile)
    wanted = edge_id(frm, to)
    for edge in doc["edges"]:
        if edge.get("id") == wanted:
            stats = _stats_of(edge)
            changed = False
            if isinstance(indexed, bool) and stats.get("indexed") != indexed:
                stats["indexed"] = indexed
                changed = True
            if isinstance(row_estimate, (int, float)) and not isinstance(row_estimate, bool):
                if stats.get("rowEstimate") != int(row_estimate):
                    stats["rowEstimate"] = int(row_estimate)
                    changed = True
            if condition is not None and edge.get("condition") != (condition or None):
                edge["condition"] = condition or None
                if edge.get("status") == "approved":
                    edge["status"] = "verified" if (edge.get("verification") or {}).get("valid") else "candidate"
                    edge["approval"] = None
                    _record(edge, "approval revoked", by="server", note="the join condition changed")
                changed = True
            if note is not None and edge.get("note") != (note or None):
                edge["note"] = note or None
                changed = True
            if _append_evidence(edge, evidence):
                changed = True
            reopened = False
            if edge.get("status") == "rejected":
                edge["status"] = "candidate"
                stats["rejectCount"] = 0
                edge["approval"] = None
                edge["verification"] = None
                _record(edge, "reopened", note=note)
                changed = True
                reopened = True
            elif edge.get("status") == "stale":
                edge["status"] = "candidate"
                stats["rejectCount"] = 0
                edge["approval"] = None
                edge["verification"] = None
                _record(edge, "reopened", note=note)
                changed = True
                reopened = True
            elif changed:
                _record(edge, "edited", note=note)
            if changed and edge.get("status") != "rejected":
                save(profile, doc)
            return {"edge": edge, "created": False, "reopened": reopened}
    edge = _blank_edge(frm, to, source, note)
    stats = _stats_of(edge)
    if isinstance(indexed, bool):
        stats["indexed"] = indexed
    if isinstance(row_estimate, (int, float)) and not isinstance(row_estimate, bool):
        stats["rowEstimate"] = int(row_estimate)
    if condition:
        edge["condition"] = condition
    _append_evidence(edge, evidence)
    doc["edges"].append(edge)
    save(profile, doc)
    return {"edge": edge, "created": True, "reopened": False}


@_serialized
def import_edges(profile: dict, found: list[dict], source: str = "fk") -> dict:
    """Merge catalog/AST evidence without ever downgrading or self-approving.

    A database-declared foreign key is ``declared`` and can be auto-walked.
    Mined SQL is only a candidate with provenance; it never inherits approval.
    """
    if source not in SOURCES:
        raise store.StoreError("user_error", f"unknown source: {source}", "use one of: " + ", ".join(SOURCES))
    doc = load(profile)
    by_id = {edge.get("id"): edge for edge in doc["edges"]}
    variants: dict[str, set[tuple[str, str]]] = {}
    for row in found:
        try:
            frm = _endpoint(row.get("table"), row.get("column"), "from", row.get("schema"))
            to = _endpoint(row.get("refTable"), row.get("refColumn"), "to", row.get("refSchema"))
        except store.StoreError:
            continue
        key = edge_id(_bare(frm), _bare(to))
        variants.setdefault(key, set()).add((str(frm.get("schema") or ""), str(to.get("schema") or "")))
    imported = 0
    updated = 0
    skipped = 0

    def attach_evidence(edge: dict, row: dict) -> bool:
        items = _evidence_items(row.get("evidence"))
        if not items and row.get("sql"):
            items = [{"kind": "audit_sql", "sql": str(row.get("sql"))[:2000]}]
        if not items and source == "fk":
            items = [{"kind": "catalog_fk", "constraint": row.get("name")}]
        return _append_evidence(edge, items)

    for row in found:
        try:
            frm = _endpoint(row.get("table"), row.get("column"), "from", row.get("schema"))
            to = _endpoint(row.get("refTable"), row.get("refColumn"), "to", row.get("refSchema"))
        except store.StoreError:
            skipped += 1
            continue
        wanted = edge_id(frm, to)
        edge = by_id.get(wanted)
        if edge is None:
            legacy_key = edge_id(_bare(frm), _bare(to))
            legacy = by_id.get(legacy_key)
            if legacy is not None and legacy.get("id") != wanted and _bare_match(legacy, frm, to) and len(variants.get(legacy_key) or ()) == 1:
                by_id.pop(legacy["id"], None)
                edge = _adopt_schema(legacy, frm, to)
                by_id[wanted] = edge
                updated += 1
                attach_evidence(edge, row)
                _record(edge, "schema adopted", note=f"{_spelled(frm)} -> {_spelled(to)}")
                _carry_cost(edge, row)
                _carry_places(edge, row)
                continue
            edge = _blank_edge(frm, to, source, row.get("name") or None)
            if source == "fk":
                edge["source"] = "fk"
                edge["status"] = "declared"
                edge["approval"] = None
                edge["verification"] = {
                    "valid": True,
                    "checkedAt": _now(),
                    "checkedBy": "catalog",
                    "reasons": [],
                    "evidence": ["database foreign key"],
                }
                edge["places"] = []
            else:
                edge["source"] = source
            _carry_cost(edge, row)
            _carry_places(edge, row)
            attach_evidence(edge, row)
            doc["edges"].append(edge)
            by_id[wanted] = edge
            imported += 1
            continue
        _carry_cost(edge, row)
        legacy_key = edge_id(_bare(frm), _bare(to))
        legacy = by_id.get(legacy_key)
        if legacy is not None and legacy is not edge and _bare_match(legacy, frm, to) and len(variants.get(legacy_key) or ()) == 1:
            _absorb(edge, legacy)
            doc["edges"].remove(legacy)
            by_id.pop(legacy_key, None)
            updated += 1
            _record(edge, "legacy duplicate merged", note=f"{_spelled(frm)} -> {_spelled(to)}")
        touched = attach_evidence(edge, row)
        if _carry_places(edge, row):
            touched = True
        if edge.get("status") == "rejected":
            # A human blacklisted this join. Re-reading the catalog or mining
            # the same SQL again is not an explicit request to reopen it.
            skipped += 1
            continue
        if source == "fk":
            current = edge.get("source")
            changed = False
            if edge.get("status") not in ("declared", "approved"):
                # A real FK is safer than an unapproved guess; it does not discard
                # a human's explicit approval, which is already auto-walkable.
                edge["status"] = "declared"
                changed = True
            edge["source"] = "fk"
            edge["approval"] = None if edge.get("status") == "declared" else edge.get("approval")
            edge["verification"] = {
                "valid": True,
                "checkedAt": _now(),
                "checkedBy": "catalog",
                "reasons": [],
                "evidence": ["database foreign key"],
            }
            if changed or current != "fk" or touched:
                if row.get("name"):
                    edge["note"] = row["name"]
                _record(edge, "declared by database foreign key", note=row.get("name"))
                updated += 1
            else:
                skipped += 1
            continue
        current = edge.get("source") if edge.get("source") in SOURCE_RANK else "inferred"
        changed = touched
        if edge.get("status") == "stale":
            edge["status"] = "candidate"
            edge["approval"] = None
            edge["verification"] = None
            _record(edge, "rediscovered", note="new SQL evidence; needs fresh verification")
            changed = True
        if SOURCE_RANK.get(source, 0) > SOURCE_RANK.get(current, 0):
            edge["source"] = source
            if row.get("name"):
                edge["note"] = row["name"]
            _record(edge, f"source {current} -> {source}")
            changed = True
        if changed:
            if touched:
                _record(edge, "evidence added", note=(row.get("name") or "new provenance"))
            updated += 1
        else:
            skipped += 1
    if imported or updated:
        save(profile, doc)
    edges = sorted(doc["edges"], key=_sort_key)
    return {
        "imported": imported,
        "updated": updated,
        "skipped": skipped,
        "edges": [dict(edge, cost=cost_of(edge)) for edge in edges],
        "counts": counts(edges),
    }


def _absorb(edge: dict, legacy: dict) -> None:
    order = {"candidate": 0, "stale": 0, "verified": 1, "approved": 2, "declared": 2, "rejected": 0}
    if order.get(legacy.get("status"), 0) > order.get(edge.get("status"), 0):
        edge["status"] = legacy["status"]
    if legacy.get("status") == "rejected":
        edge["status"] = "rejected"
    mine = _stats_of(edge)
    theirs = _stats_of(legacy)
    for key in ("hitCount", "emptyCount", "inconclusiveCount", "rowsRead"):
        if (theirs.get(key) or 0) > (mine.get(key) or 0):
            mine[key] = theirs[key]
    for key in ("lastObservedAt", "avgFanout", "maxFanout", "lastMs", "avgMs", "indexed", "rowEstimate", "unique"):
        if mine.get(key) is None and theirs.get(key) is not None:
            mine[key] = theirs[key]
    if theirs.get("timings") and not mine.get("timings"):
        mine["timings"] = list(theirs["timings"])
    if legacy.get("verification") and not edge.get("verification"):
        edge["verification"] = legacy["verification"]
    if legacy.get("approval") and not edge.get("approval"):
        edge["approval"] = legacy["approval"]
    places = list(edge.get("places") or [])
    for place in legacy.get("places") or []:
        if place not in places:
            places.append(place)
    edge["places"] = places[:PLACES_LIMIT]
    _append_evidence(edge, legacy.get("evidence"))
    if legacy.get("condition") and not edge.get("condition"):
        edge["condition"] = legacy["condition"]


def _stats_of(edge: dict) -> dict:
    stats = edge.get("stats")
    if not isinstance(stats, dict):
        stats = {}
        edge["stats"] = stats
    for key in ("confirmCount", "rejectCount", "hitCount", "emptyCount", "inconclusiveCount", "rowsRead"):
        if not isinstance(stats.get(key), (int, float)) or isinstance(stats.get(key), bool):
            stats[key] = 0
    for key in ("lastVerifiedAt", "avgFanout", "maxFanout", "lastObservedAt", "lastOutcome", "lastFailure", "indexed", "unique", "rowEstimate", "lastMs", "avgMs"):
        stats.setdefault(key, None)
    if not isinstance(stats.get("timings"), list):
        stats["timings"] = []
    return stats


def _timed(stats: dict, ms, window: int | None = None) -> None:
    if not isinstance(ms, (int, float)) or isinstance(ms, bool):
        return
    if window is None:
        window = cost_settings()["timingWindow"]
    value = max(0, int(round(float(ms))))
    timings = stats.get("timings")
    if not isinstance(timings, list):
        timings = []
        stats["timings"] = timings
    timings.append(value)
    del timings[:-window]
    stats["lastMs"] = value
    stats["avgMs"] = round(sum(timings) / len(timings), 1) if timings else None


def _samples(stats: dict) -> list[float]:
    timings = stats.get("timings")
    if not isinstance(timings, list):
        return []
    return [float(sample) for sample in timings if isinstance(sample, (int, float)) and not isinstance(sample, bool)]


def mostly_slow(stats: dict) -> bool:
    samples = _samples(stats)
    if not samples:
        return False
    slow = sum(1 for sample in samples if sample >= cost_settings()["slowMs"])
    return slow * 2 > len(samples)


def persistently_slow(stats: dict) -> bool:
    samples = _samples(stats)
    if len(samples) < 2:
        return False
    limit = cost_settings()["slowMs"] * SLOW_FACTOR
    return all(sample > limit for sample in samples)


def _earns_trust(stats: dict) -> bool:
    """Deprecated: confirmations and latency never establish correctness."""
    return False


def needs_confirm(stats: dict) -> bool:
    if persistently_slow(stats):
        return True
    row_estimate = stats.get("rowEstimate")
    if not isinstance(row_estimate, (int, float)):
        return False
    if float(row_estimate) < cost_settings()["bigTableRows"]:
        return False
    return stats.get("indexed") is False


def why_confirm(edge: dict) -> str | None:
    stats = _stats_of(edge)
    if persistently_slow(stats):
        slow = cost_settings()["slowMs"]
        return f"the recent steps are all over {slow * SLOW_FACTOR}ms"
    if needs_confirm(stats):
        return f"no index, and the table holds about {stats.get('rowEstimate')} rows"
    return None


def cost_of(edge: dict) -> dict:
    stats = _stats_of(edge)
    return {
        "indexed": stats.get("indexed"),
        "unique": stats.get("unique"),
        "rowEstimate": stats.get("rowEstimate"),
        "lastMs": stats.get("lastMs"),
        "avgMs": stats.get("avgMs"),
        "timings": list(stats.get("timings") or []),
        "needsConfirm": needs_confirm(stats),
        "hitCount": stats.get("hitCount", 0),
        "emptyCount": stats.get("emptyCount", 0),
        "inconclusiveCount": stats.get("inconclusiveCount", 0),
        "rowsRead": stats.get("rowsRead", 0),
        "avgFanout": stats.get("avgFanout"),
        "maxFanout": stats.get("maxFanout"),
        "slow": mostly_slow(stats),
        "persistentlySlow": persistently_slow(stats),
    }


@_serialized
def record_verification(profile: dict, target_id: str, result: dict) -> dict:
    """Store a server-side structural check. Never approves an edge."""
    if not isinstance(result, dict) or "valid" not in result:
        raise store.StoreError("user_error", "a verification result needs valid", "call verify_relation")
    doc, edge = find(profile, target_id)
    previous = edge.get("status")
    now = _now()
    valid = bool(result.get("valid"))
    reasons = result.get("reasons") or []
    provenance = result.get("provenance") or []
    if isinstance(reasons, str):
        reasons = [reasons]
    if isinstance(provenance, str):
        provenance = [provenance]
    verification = {
        "valid": valid,
        "checkedAt": now,
        "checkedBy": "server",
        "reasons": list(reasons),
        "fromColumn": result.get("fromColumn"),
        "toColumn": result.get("toColumn"),
        "fromType": result.get("fromType"),
        "toType": result.get("toType"),
        "typeCompatible": result.get("typeCompatible"),
        "targetUnique": result.get("targetUnique"),
        "fromExists": result.get("fromExists"),
        "toExists": result.get("toExists"),
        "provenance": list(provenance),
        "note": result.get("note"),
    }
    # Keep only JSON-safe values.
    verification = json.loads(json.dumps(verification, default=str))
    edge["verification"] = verification
    if valid:
        if edge.get("status") in ("candidate", "stale", "verified"):
            # A previously approved edge that went invalid had its approval
            # cleared; re-verification only returns it to verified for re-review.
            edge["status"] = "verified"
        _record(edge, "server verified", by="server", note=", ".join(verification["provenance"]) or None)
    else:
        if edge.get("status") in ("candidate", "verified", "approved", "declared"):
            edge["status"] = "stale"
            edge["approval"] = None
            _record(
                edge,
                "verification failed" if previous == "candidate" else "verification invalidated",
                by="server",
                note=", ".join(verification["reasons"]) or None,
            )
        else:
            _record(edge, "verification failed", by="server", note=", ".join(verification["reasons"]) or None)
    save(profile, doc)
    return {"edge": edge, "previousStatus": previous, "valid": valid}


@_serialized
def approve(profile: dict, target_id: str, reviewer: str = "host", note: str | None = None) -> dict:
    """Human-only approval entry point used by the Host review CLI."""
    if str(reviewer or "").strip().lower() not in ("host", "user", "human"):
        raise store.StoreError("user_error", "approval must come from a human reviewer", "use the relation review panel")
    doc, edge = find(profile, target_id)
    previous = edge.get("status")
    if previous == "approved":
        return {"edge": edge, "previousStatus": previous, "changed": False}
    verification = edge.get("verification") or {}
    if not verification.get("valid"):
        raise store.StoreError(
            "user_error",
            f"edge {target_id} is not verified: {', '.join(verification.get('reasons') or ['not verified yet'])}",
            "run verify_relation first, fix the reported problem, then review again",
        )
    if previous != "verified":
        raise store.StoreError("user_error", f"cannot approve an edge that is {previous}", "only a verified candidate can be approved")
    now = _now()
    edge["status"] = "approved"
    edge["approval"] = {
        "approvedAt": now,
        "approvedBy": str(reviewer).strip().lower(),
        "note": note,
        "verifiedAt": verification.get("checkedAt"),
    }
    _record(edge, "approved by human", by="human", note=note)
    save(profile, doc)
    return {"edge": edge, "previousStatus": previous, "changed": True}


@_serialized
def reject(profile: dict, target_id: str, reason: str | None = None, note: str | None = None, reviewer: str = "host") -> dict:
    """Human rejection: blacklist a candidate and withdraw any approval."""
    doc, edge = find(profile, target_id)
    previous = edge.get("status")
    edge["status"] = "rejected"
    edge["approval"] = None
    edge["rejection"] = {"rejectedAt": _now(), "rejectedBy": str(reviewer), "reason": reason, "note": note}
    _record(edge, "rejected by human", by="human", note=note or reason)
    save(profile, doc)
    return {"edge": edge, "previousStatus": previous}


@_serialized
def revoke(profile: dict, target_id: str, reason: str | None = None, note: str | None = None, reviewer: str = "host") -> dict:
    """Withdraw an approval without calling the join structurally wrong."""
    doc, edge = find(profile, target_id)
    previous = edge.get("status")
    if previous != "approved":
        raise store.StoreError("user_error", f"nothing to revoke: the edge is {previous}", "only an approved edge can be revoked")
    valid = bool((edge.get("verification") or {}).get("valid"))
    edge["status"] = "verified" if valid else "candidate"
    edge["approval"] = None
    edge["revocation"] = {"revokedAt": _now(), "revokedBy": str(reviewer), "reason": reason, "note": note}
    _record(edge, "approval revoked by human", by="human", note=note or reason)
    save(profile, doc)
    return {"edge": edge, "previousStatus": previous}


def _observation_status(value) -> str:
    status = str(value or "").strip().lower()
    return status if status in ("hit", "empty", "invalid", "error", "timeout") else "error"


@_serialized
def record_observations(profile: dict, observations: list[dict]) -> int:
    """Record only measurements made by the in-process tracer.

    ``hit`` proves that rows were returned, not that the business relation is
    correct. ``empty`` is inconclusive: the value may simply not exist. Neither
    promotes trust. A real schema failure makes an approved/verified edge stale
    without overwriting the separate structural verification record.
    """
    if not isinstance(observations, list) or not observations:
        return 0
    doc = load(profile)
    touched = 0
    for obs in observations:
        if not isinstance(obs, dict):
            continue
        edge = next((item for item in doc["edges"] if item.get("id") == obs.get("edgeId")), None)
        if edge is None:
            continue
        stats = _stats_of(edge)
        outcome = _observation_status(obs.get("status"))
        now = _now()
        stats["lastObservedAt"] = now
        stats["lastOutcome"] = outcome
        if outcome in ("hit", "empty"):
            _timed(stats, obs.get("ms"))
            stats["rowsRead"] = int(stats.get("rowsRead") or 0) + max(0, int(obs.get("rows") or 0))
            if outcome == "hit":
                stats["hitCount"] = int(stats.get("hitCount") or 0) + 1
                stats["lastVerifiedAt"] = now  # last observed hit; NOT trust
                fanout = obs.get("maxFanout")
                if isinstance(fanout, (int, float)) and not isinstance(fanout, bool):
                    stats["maxFanout"] = max(float(stats.get("maxFanout") or 0), float(fanout))
                    avg = stats.get("avgFanout")
                    stats["avgFanout"] = round((float(avg) + float(fanout)) / 2, 2) if isinstance(avg, (int, float)) else round(float(fanout), 2)
                    stats["lastFanout"] = round(float(fanout), 2)
            else:
                stats["emptyCount"] = int(stats.get("emptyCount") or 0) + 1
                stats["inconclusiveCount"] = int(stats.get("inconclusiveCount") or 0) + 1
        elif outcome == "invalid":
            stats["inconclusiveCount"] = int(stats.get("inconclusiveCount") or 0) + 1
            stats["lastFailure"] = {"verdict": "invalid_schema", "reason": obs.get("reason"), "at": now}
            if edge.get("status") in ("verified", "approved", "declared"):
                edge["status"] = "stale"
                edge["approval"] = None
                _record(edge, "stale", by="server", note=str(obs.get("reason") or "schema no longer matches"))
        elif outcome == "timeout":
            # A timeout is not evidence about correctness or a completed timing.
            stats["inconclusiveCount"] = int(stats.get("inconclusiveCount") or 0) + 1
        touched += 1
    if touched:
        save(profile, doc)
    return touched


@_serialized
def note_timings(profile: dict, measured: dict[str, float]) -> int:
    """Legacy timing-only writer; never changes correctness status."""
    if not measured:
        return 0
    doc = load(profile)
    touched = 0
    for edge in doc["edges"]:
        ms = measured.get(edge.get("id"))
        if ms is None:
            continue
        _timed(_stats_of(edge), ms)
        touched += 1
    if touched:
        save(profile, doc)
    return touched


@_serialized
def feedback(
    profile: dict,
    target_id: str,
    verdict: str,
    reason: str | None = None,
    note: str | None = None,
) -> dict:
    """Report a failed observation. Clients cannot confirm or supply metrics.

    ``too_many``/``missing`` mark the edge stale; ``irrelevant`` blacklists it.
    ``withdrawn`` takes back an approval/verification to candidate/verified.
    Runtime observations never overwrite the separate catalog verification.
    """
    wanted = str(verdict or "").strip().lower()
    if wanted == "ok":
        raise store.StoreError(
            "user_error",
            "feedback_relation can no longer confirm a relation",
            "trace_by_key records real probe evidence on the server; a human approves verified candidates in the panel",
        )
    if wanted not in VERDICTS:
        raise store.StoreError("user_error", f"unknown verdict: {verdict}", "use one of: " + ", ".join(VERDICTS))
    wanted_reason = str(reason or "").strip().lower() or None
    if wanted == "too_many" and wanted_reason not in TOO_MANY_REASONS:
        raise store.StoreError("user_error", f"too_many needs a reason, got: {reason or 'nothing'}", "use one of: " + ", ".join(TOO_MANY_REASONS))
    doc, edge = find(profile, target_id)
    stats = _stats_of(edge)
    previous = edge.get("status")
    now = _now()
    if wanted == "withdrawn":
        if previous not in ("approved", "verified"):
            raise store.StoreError("user_error", f"nothing to withdraw: the edge is {previous}", "only an approved or verified edge can be withdrawn")
        edge["status"] = "verified" if previous == "approved" and (edge.get("verification") or {}).get("valid") else "candidate"
        edge["approval"] = None
        _record(edge, "withdrawn", note=note)
    elif wanted == "irrelevant":
        edge["status"] = "rejected"
        edge["approval"] = None
        stats["rejectCount"] = int(stats.get("rejectCount") or 0) + 1
        stats["lastFailure"] = {"verdict": wanted, "reason": wanted_reason, "at": now}
        _record(edge, "rejected", note=note or wanted_reason)
    else:
        stats["rejectCount"] = int(stats.get("rejectCount") or 0) + 1
        stats["lastFailure"] = {"verdict": wanted, "reason": wanted_reason, "at": now}
        if previous == "rejected":
            # A failed re-check does not lift a human's rejection.
            _record(edge, "still rejected", note=note or wanted_reason or wanted)
        else:
            edge["status"] = "stale"
            edge["approval"] = None
            _record(edge, "stale", note=note or wanted_reason or wanted)
    save(profile, doc)
    return {"edge": edge, "previousStatus": previous}


@_serialized
def set_condition(profile: dict, target_id: str, condition: str | None) -> dict:
    doc, edge = find(profile, target_id)
    text = (condition or "").strip() or None
    if edge.get("condition") == text:
        return {"edge": edge, "changed": False}
    edge["condition"] = text
    if edge.get("status") == "approved":
        edge["status"] = "verified" if (edge.get("verification") or {}).get("valid") else "candidate"
        edge["approval"] = None
        _record(edge, "approval revoked", by="server", note="the join condition changed")
    _record(edge, "condition cleared" if text is None else "condition set", note=text)
    save(profile, doc)
    return {"edge": edge, "changed": True}


@_serialized
def delete_edge(profile: dict, target_id: str) -> dict:
    doc, edge = find(profile, target_id)
    doc["edges"] = [candidate for candidate in doc["edges"] if candidate.get("id") != edge.get("id")]
    save(profile, doc)
    return {"deleted": edge, "counts": counts(doc["edges"])}
