"""Trace one value through the relation graph.

The walker is deliberately dumb. It never invents a join: it only follows edges
approved by a human or declared by a database foreign key, it reads rows with
bound parameters, and it reports every place the walk stopped instead of quietly
returning a shorter answer.

Two rules keep the output honest:

* a value never enters the SQL text. `fetch_matching` binds it, so the statement
  reported next to a step is the statement that ran, and a value containing a
  quote cannot change it.
* a step that found nothing is a step. `status: "empty"` is the chain breaking,
  and the caller sees it instead of a silently missing branch.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import deque

import engines
import relations
import scenes
import store

MAX_DEPTH_LIMIT = 6
MAX_ROWS_LIMIT = 200
MAX_STEPS = 200
PROBE_COLUMNS = 8
PROBE_ROWS = 5
PROBE_SECONDS = 3.0
SAMPLE_ROWS = 10
SAMPLE_COLUMNS = 6

# Only a human approval or a database-declared foreign key is walked. A candidate
# or verified edge is waiting for approval, stale needs re-verification, and a
# rejected one is on the blacklist; following any of them would make the trace
# assert a join the graph does not claim.
WALK_STATUSES = ("approved", "declared")
HINT_STATUSES = ("candidate", "verified")
DIRECTIONS = ("down", "up", "both")

# The status a step carries when the walker stopped to ask instead of paying for
# a full table scan. It is not an error and not a hit: nothing ran.
NEEDS_CONFIRM = "needs_confirm"


def _clamp(value, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _fold(text) -> str:
    return str(text or "").casefold()


def _node_key(table, schema) -> tuple[str, str]:
    """What makes two mentions of a table the same table.

    A bare name is not an identity: `sales.customer` and `archive.customer` are
    two different tables that a walk must not merge, or a value found in one is
    reported as if it had been found in the other. The key is therefore
    (schema, table), both folded, and an unknown schema is the empty string —
    which sorts before any real schema and never equals one.
    """
    return _fold(schema), _fold(table)


def _same_table(left, right) -> bool:
    """Whether two (schema, table) pairs can be the same table.

    An unknown schema matches anything: an edge that predates schema support (or
    a scene written by hand) names no schema, and dropping those joins would hide
    the graph that is already there. A known schema must agree.
    """
    left_schema, left_table = left
    right_schema, right_table = right
    if left_table != right_table:
        return False
    return not left_schema or not right_schema or left_schema == right_schema


def _spelled(pair: tuple[str, str]) -> str:
    """A (schema, table) pair as a reader types it: `sales.customer` or `customer`.

    Folded on purpose: the pair is a comparison key, and a warning that shouts
    `SALES.customer` because the catalogue stores upper case reads like a
    different table from the one in the panel.
    """
    schema, table = pair
    return f"{schema}.{table}" if schema else table


def _in_scene(schema, table, scene_tables) -> bool:
    """Whether (schema, table) is inside a scene's table set.

    A scene stores what its author typed: `customer` or `sales.customer`. Both
    have to match the pair the graph carries, and a scene entry with no schema
    keeps matching the bare name (an existing scene file must not stop working).
    """
    if scene_tables is None:
        return True
    return any(_same_table(_node_key(table, schema), pair) for pair in scene_tables)


def _direction(value) -> str:
    text = str(value or "").strip().lower() or "both"
    if text not in DIRECTIONS:
        raise store.StoreError(
            "user_error",
            f"unknown direction: {value}",
            "use one of: " + ", ".join(DIRECTIONS),
        )
    return text


def _edge_summary(edge: dict) -> dict:
    return {
        "id": edge.get("id"),
        "source": edge.get("source"),
        "status": edge.get("status"),
        "from": dict(edge.get("from") or {}),
        "to": dict(edge.get("to") or {}),
        # The cost facts travel with every step, so the panel can label it without
        # a second round trip.
        "cost": relations.cost_of(edge),
    }


def _pending_hints(pending: list[dict], visited: set[tuple[str, str]]) -> list[dict]:
    """The unapproved edges that touch a table this walk actually read.

    An edge hanging off a table the walk never reached is not a useful hint — the
    caller cannot act on it from here, and listing it clutters the panel. Only the
    edges with one end in `visited` are reported.

    Both sides are matched as (schema, table) pairs, so a pending edge on
    `sales.customer` is not offered as a hint because the walk read
    `archive.customer`.
    """
    hints: list[dict] = []
    for edge in pending:
        frm = edge.get("from") or {}
        to = edge.get("to") or {}
        if _node_key(frm.get("table"), frm.get("schema")) in visited:
            hints.append(
                {
                    "edge": _edge_summary(edge),
                    "wouldReach": {
                        "table": to.get("table"),
                        "schema": to.get("schema"),
                        "column": to.get("column"),
                    },
                    "reason": "the edge is not approved — verify it and approve it in the panel to let the trace follow it",
                }
            )
        elif _node_key(to.get("table"), to.get("schema")) in visited:
            hints.append(
                {
                    "edge": _edge_summary(edge),
                    "wouldReach": {
                        "table": frm.get("table"),
                        "schema": frm.get("schema"),
                        "column": frm.get("column"),
                    },
                    "reason": "the edge is not approved — verify it and approve it in the panel to let the trace follow it",
                }
            )
    return hints


def _walkable(edges) -> list[dict]:
    return [edge for edge in edges if edge.get("status") in WALK_STATUSES]


def _schema_failure(error: BaseException) -> bool:
    """Whether a driver error is a missing column, table, view or schema."""
    if not error or engines._is_timeout(error):
        return False
    sqlstate = engines._sqlstate_of(error)
    if sqlstate in ("42703", "42P01", "42S22", "42S02", "3F000"):
        return True
    if engines._error_number_of(error) in (1049, 1051, 1054, 1146):
        return True
    text = str(error).lower()
    if any(code in text for code in ("ora-00904", "ora-00942", "ora-00980", "error 1054", "error 1146")):
        return True
    return bool(
        re.search(
            r"(?:no such (?:column|table|view|schema|index))"
            r"|(?:unknown (?:column|table))"
            r"|(?:(?:column|relation|table|view|schema|index)[^\n]{0,100}(?:does not exist|doesn't exist))",
            text,
        )
    )


def _incident(edges, table: str, schema: str | None = None) -> list[tuple]:
    """Edges touching `table`, each with the endpoint on that table's side.

    The tuple is (edge, side, here, there): `here` is the endpoint in `table`,
    `there` the endpoint in the other table. `side` says which side of the edge
    `table` sits on, which is what the direction filter needs.

    A self-reference (`ticket.parent_id -> ticket.id`) touches the same table on
    both sides, so it is reported twice — once per side. Reporting only the
    `from` side would make every parent/child hierarchy untraceable, because the
    walker would never see the half that leads to the children.

    `schema` disambiguates a name that exists more than once. Without it an edge
    is matched on the bare table name, which is the historical behaviour and the
    only thing an edge written before schema support can be matched on.
    """
    wanted = _node_key(table, schema)
    found = []
    for edge in edges:
        frm = edge.get("from") or {}
        to = edge.get("to") or {}
        if _same_table(_node_key(frm.get("table"), frm.get("schema")), wanted):
            found.append((edge, "from", frm, to))
        if _same_table(_node_key(to.get("table"), to.get("schema")), wanted):
            found.append((edge, "to", to, frm))
    return found


def _follows(side: str, direction: str) -> bool:
    """Whether a hop off `side` is allowed in `direction`.

    `to` is the referenced side (the one side), so leaving it walks towards the
    rows that point at it — `down`, the direction data flows. `from` holds the
    value, so leaving it follows the foreign key to the row it names — `up`.
    """
    if side == "to":
        return direction in ("down", "both")
    return direction in ("up", "both")


def _column_index(columns, name):
    wanted = _fold(name)
    for index, label in enumerate(columns):
        if _fold(label) == wanted:
            return index
    return None


def _entry_tables(edges) -> list[tuple[str, str | None]]:
    """Tables worth probing for an entry point, most connected first.

    A table nobody joins to is a bad guess, so the order follows how many edges
    touch a table. Ties go by name to keep the report stable.

    The result is (schema, table) pairs, not bare names: when `customer` exists
    in two schemas, probing "customer" cannot say which one it read. A pair
    carries the answer the edge already holds.
    """
    tally: dict[tuple[str, str], int] = {}
    spelling: dict[tuple[str, str], tuple[str, str | None]] = {}
    for edge in edges:
        for endpoint in (edge.get("from") or {}, edge.get("to") or {}):
            table = endpoint.get("table")
            if not table:
                continue
            schema = endpoint.get("schema")
            key = _node_key(table, schema)
            tally[key] = tally.get(key, 0) + 1
            spelling.setdefault(key, (str(table), schema))
    order = sorted(tally, key=lambda key: (-tally[key], key))
    return [spelling[key] for key in order]


def _known_columns(edges, table: str, schema: str | None = None) -> list[str]:
    """Columns of `table` that an edge already points at."""
    wanted = _node_key(table, schema)
    names = []
    for edge in edges:
        for endpoint in (edge.get("from") or {}, edge.get("to") or {}):
            if _same_table(_node_key(endpoint.get("table"), endpoint.get("schema")), wanted) and endpoint.get("column"):
                names.append(str(endpoint["column"]))
    return names


def _schema_candidates(profile, connection, table: str, cache: dict) -> list[str]:
    """Every schema that holds `table`, asked once per walk.

    `engines.table_schemas` is a catalogue round trip, and a walk reaches the same
    table from several edges, so the answer is kept for the length of the walk.
    """
    key = _fold(table)
    if key not in cache:
        try:
            cache[key] = list(engines.table_schemas(profile, connection, table))
        except Exception:  # noqa: BLE001 - a catalogue that cannot answer
            cache[key] = []
    return cache[key]


def _schema_for(profile, connection, table: str, schema: str | None, info: dict,
                cache: dict) -> tuple[str | None, list[str]]:
    """The schema a bare table name has to be read from, and every candidate.

    A bare name is a question, not an identity: `sales_order` lives in `sales` and
    in `archive` on the sample server, and a statement that names neither asks the
    driver for a table no schema holds — `relation "sales_order" does not exist`
    (42P01), which is how a trace over an unqualified legacy edge used to fail
    instead of walking.

    The order of answers is: what the caller (or the edge) named, then what the
    catalogue already resolved while describing the table, then the only schema
    that holds the name. Several candidates are returned with `None` so the caller
    can say so — inheriting a sibling's schema is the walk's decision, not this
    function's, because only the walk knows where it came from.
    """
    if schema:
        return schema, [schema]
    resolved = (info or {}).get("schema")
    if resolved:
        return resolved, [resolved]
    candidates = _schema_candidates(profile, connection, table, cache)
    if len(candidates) == 1:
        return candidates[0], candidates
    return None, candidates


def _probe(profile, connection, edges, value, entry_table, entry_column, tables=None,
           entry_schema=None):
    """Find where the value enters. Returns (picked, candidates, warnings).

    `tables` restricts the search to a scene. A value usually lives in more than
    one column — an order id is on the order, its lines and its payments — so every
    column that held it is reported with how many rows it held, and the first one
    is the one the walk starts from. The caller chooses between them instead of
    the walker guessing and hiding the alternatives.

    `entry_schema` and the schema an edge carries are passed down to the probe:
    a bare table name that exists in two schemas cannot be read, and the old code
    silently probed `public` instead — which is how a two-schema database ends up
    reporting "no column held this value" for a key that is right there.
    """
    warnings = []
    candidates: list[dict] = []
    if entry_table:
        candidates = engines.entry_candidates(
            profile,
            connection,
            entry_table,
            column=entry_column,
            value=value,
            known=_known_columns(edges, entry_table, entry_schema),
            schema=entry_schema,
            limit=PROBE_COLUMNS,
        )
        if not candidates and not entry_schema:
            # A bare name that lives in two schemas describes as nothing:
            # `entry_candidates` tells the catalogue not to guess (ask=False), so
            # the describe failed and the empty list used to be reported as "no
            # column held this value" — a dead end for a key that is right there.
            # Ask the catalogue which schemas hold the name and say so instead:
            # the caller can answer this, and a wrong guess would probe a
            # different table than the one they meant.
            try:
                names = list(engines.table_schemas(profile, connection, entry_table))
            except Exception:  # noqa: BLE001 - a catalogue that cannot answer
                names = []
            if len(names) > 1:
                listed = ", ".join(names)
                spelling = f"{names[0]}.{entry_table}"
                warnings.append(
                    {
                        "code": "schema_ambiguous",
                        "message": (
                            f"{entry_table} is in {len(names)} schemas ({listed}) and the entry "
                            f"names none, so nothing was probed. Pass '{spelling}' as entry_table, "
                            "or pass a schema, to say which one the value should be looked for in"
                        ),
                    }
                )
    else:
        order = _entry_tables(edges)
        if tables is not None:
            kept = [item for item in order if _in_scene(item[1], item[0], tables)]
            if kept:
                order = kept
            else:
                warnings.append(
                    {
                        "code": "scene_empty",
                        "message": (
                            "no table of the scene carries a join — name the entry "
                            "table and column, or widen the scene"
                        ),
                    }
                )
                order = []
        for table, schema in order:
            candidates.extend(
                engines.entry_candidates(
                    profile,
                    connection,
                    table,
                    value=value,
                    known=_known_columns(edges, table, schema),
                    schema=schema,
                    limit=PROBE_COLUMNS,
                )
            )
            if len(candidates) >= PROBE_COLUMNS:
                break
    started = time.perf_counter()
    tried = []
    for candidate in candidates[:PROBE_COLUMNS]:
        if time.perf_counter() - started > PROBE_SECONDS:
            warnings.append(
                {
                    "code": "probe_timeout",
                    "message": (
                        f"stopped probing after {PROBE_SECONDS:g}s; "
                        "name the entry table and column to skip the search"
                    ),
                }
            )
            break
        entry = dict(candidate)
        entry["matches"] = 0
        tried.append(entry)
        # The candidate carries the column's type, so the value can be converted
        # to it without a second metadata read. Probing `id` (integer) with the
        # text '1' is a bind error on openGauss, not an empty result: the probe
        # would report "no column held this value" for a key that is right there.
        binds, dropped = _bind_values([value], engines.column_family(candidate.get("type")))
        if dropped:
            warnings.append(
                {
                    "code": "probe_bind_failed",
                    "message": (
                        f"{candidate['table']}.{candidate['column']}: {value!r} is not a "
                        f"{engines.column_family(candidate.get('type'))} value; this column was not probed"
                    ),
                }
            )
            continue
        try:
            found = engines.fetch_matching(
                profile,
                connection,
                candidate["table"],
                candidate["column"],
                binds,
                PROBE_ROWS,
                schema=candidate.get("schema"),
            )
        except engines.DbError as error:
            warnings.append(
                {
                    "code": "probe_failed",
                    "message": f"{candidate['table']}.{candidate['column']}: {error}",
                }
            )
            continue
        entry["matches"] = len(found["rows"])
        entry["truncated"] = bool(found.get("truncated"))
        if found["rows"]:
            return entry, tried, warnings
    return None, tried, warnings


def _sample(columns, rows, primary, current_column) -> dict:
    """A few readable cells per row: the keys first, then the rest."""
    if not rows:
        return {"columns": [], "rows": []}
    preferred = []
    for name in list(primary or []) + [current_column]:
        if name and _column_index(columns, name) is not None and _fold(name) not in {
            _fold(item) for item in preferred
        }:
            preferred.append(name)
    chosen = list(preferred)
    for label in columns:
        if len(chosen) >= SAMPLE_COLUMNS:
            break
        if _fold(label) not in {_fold(item) for item in chosen}:
            chosen.append(label)
    indexes = [index for index in (_column_index(columns, name) for name in chosen) if index is not None]
    return {
        "columns": [columns[index] for index in indexes],
        "rows": [[row[index] for index in indexes] for row in rows[:SAMPLE_ROWS]],
    }


def _nodes(steps) -> list[dict]:
    """The walk as a tree, keeping the flat `steps` list as the source of truth.

    A step already carries everything a node shows; the tree is just the parent
    link and the child list, so the panel can indent without re-deriving the
    shape from `parent` indexes itself.
    """
    by_index = {step["index"]: step for step in steps}
    children: dict[int, list[int]] = {}
    roots: list[int] = []
    for step in steps:
        parent = step.get("parent")
        if parent and parent in by_index:
            children.setdefault(parent, []).append(step["index"])
        else:
            roots.append(step["index"])

    def node_of(index: int) -> dict:
        step = by_index[index]
        return {
            "index": index,
            "parent": step.get("parent"),
            "depth": step.get("depth"),
            "table": step.get("table"),
            "schema": step.get("schema"),
            "column": (step.get("condition") or {}).get("column"),
            # The panel shows the bound values, the sample rows and the statement
            # straight off the node; without them it can only print a placeholder
            # dash for every step, which is exactly what made the tree unreadable.
            "condition": step.get("condition"),
            "sql": step.get("sql"),
            "sample": step.get("sample"),
            "rows": step.get("rows"),
            "status": step.get("status"),
            "truncated": step.get("truncated"),
            "inside": step.get("inside", True),
            "ms": step.get("ms"),
            "fanout": step.get("fanout"),
            "edge": step.get("edge"),
            "note": step.get("note"),
            "cost": step.get("cost"),
            "confirmed": step.get("confirmed", False),
            "timedOut": step.get("timedOut", False),
            "children": [node_of(child) for child in children.get(index, [])],
        }

    return [node_of(index) for index in roots]


def _convert_binding(value, family):
    """Coerce one bind value into a target column's family.

    The rule lives in `engines.bind_value` so a trace bind and a preview bind can
    never drift apart: char and date values stay text (so a leading-zero business
    key keeps its zeros), a numeric target gets a real number, and a value that
    cannot be coerced returns None — the caller skips that key with a warning
    rather than failing the whole walk.
    """
    return engines.bind_value(value, family)


def _column_family(info: dict, column: str) -> str:
    for item in (info.get("columns") or []):
        if _fold(item.get("name")) == _fold(column):
            return engines.column_family(item.get("type"))
    return "any"


def _bind_values(values, family: str):
    """Coerce one step's values into the family of the column they search.

    A value the caller typed is always text, and a value carried over from an
    earlier row keeps whatever type that column had. Neither is guaranteed to be
    the type of the column the next step searches, and the driver packs a bind
    by the Python type it is handed: passing the string '1' where the column is
    an integer is not a portable request — openGauss rejects the statement
    outright with `could not pack parameter $1::INTEGER for transfer` — and
    passing an integer to a varchar column fails the mirror way. Convert here,
    once per step, so the entry probe, the walk and the retry after a failed
    condition all bind the same way.

    Returns `(binds, dropped)`. A value the family cannot represent is dropped
    and reported by the caller; it is never turned into some other value that
    happens to bind, because that would search for a key nobody asked about.
    A native value (a number, a Decimal, a datetime) is left alone: it already
    matches what the driver should send.
    """
    binds: list = []
    dropped: list = []
    for value in values:
        if value is None:
            continue
        if family == "number" and isinstance(value, str):
            converted = engines.bind_value(value, family)
            if converted is None:
                dropped.append(value)
                continue
            binds.append(converted)
        elif family == "char" and not isinstance(value, str):
            binds.append(str(value))
        else:
            binds.append(value)
    return binds, dropped


# Queries with no relation edge behind them (an alias lookup, a weak match)
# still have to obey the same full-scan gate as a walked edge. They cannot use an
# edge id, so the identifier is derived from exactly what the query would run:
# a hash over the casefolded parts. Change any part and the old approval expires
# on its own; identical queries share one id and appear once in confirmTargets.
def _query_id(prefix: str, parts) -> str:
    normal = [str(part or "").casefold() for part in parts]
    digest = hashlib.sha1(
        json.dumps(normal, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    return f"{prefix}:{digest}"


def _alias_query_id(table: str, column: str, schema: str | None = None) -> str:
    return _query_id("alias", [schema, table, column])


def _weak_query_id(
    from_table, from_column, dest_table, dest_column, op, minutes,
    from_schema=None, dest_schema=None,
) -> str:
    return _query_id(
        "weak",
        [from_schema, from_table, from_column, dest_schema, dest_table, dest_column, op, minutes],
    )


def _confirm_target(targets: list, entry: dict) -> None:
    """Collect a refused query once; one decision can cover every refusal."""
    if not any(item.get("edge") == entry["edge"] for item in targets):
        targets.append(entry)


def _query_cost(profile, connection, table, column, schema=None) -> dict:
    """The full-scan decision for one column, using the same rule as an edge."""
    cost = engines.column_cost(profile, connection, table, column, schema)
    return {
        "indexed": cost.get("indexed"),
        "rowEstimate": cost.get("rowEstimate"),
        "needsConfirm": relations.needs_confirm(cost),
    }


def _alias_rows(
    profile, connection, chosen_scene, text, row_limit, describe, warnings,
    approved=None, allow_all=False, confirm_targets=None,
) -> list[dict]:
    """Locate alias stages straight on the scene's input business key.

    Only the input alias is used, with the scene input value (decision 3): an
    alias stage never depends on a graph edge, so it still runs when the edge
    chain breaks. Each query is bounded by LIMIT and the statement timeout; a
    timeout becomes a flagged, incomplete stage rather than a silent zero. Each
    target column is cost-checked on its own: one expensive column is refused
    without losing the rows a cheap column already found.
    """
    if not chosen_scene:
        return []
    approved = approved or set()
    confirm_targets = confirm_targets if confirm_targets is not None else []
    declared = scenes._stage_list(chosen_scene.get("stages"))
    aliases = chosen_scene.get("aliases") or {}
    input_alias = chosen_scene.get("inputAlias")
    if not any(stage.get("locate") == "alias" for stage in declared):
        return []
    if not input_alias or input_alias not in aliases:
        return []
    rows: list[dict] = []
    for stage in declared:
        if stage.get("locate") != "alias":
            continue
        table = stage["table"]
        schema = stage.get("schema")
        # Same rule as `_same_table`: a side that names no schema means "whichever
        # schema holds this table", so it matches. Requiring equality made an
        # unqualified alias entry invisible to a schema-qualified stage (and the
        # other way round), which is exactly the alias a multi-schema scene is
        # written to carry.
        targets = [
            c
            for c in aliases[input_alias]
            if _same_table(_node_key(c.get("table"), c.get("schema")), _node_key(table, schema))
        ]
        if not targets:
            warnings.append(
                {
                    "code": "alias_no_column",
                    "message": f"stage {stage['name']}: input alias {input_alias!r} has no column on {table}",
                }
            )
            continue
        binds = []
        columns_used = []
        for target in targets:
            column = target["column"]
            info = describe(table, schema)
            value = _convert_binding(text, _column_family(info, column))
            if value is None:
                warnings.append(
                    {
                        "code": "alias_bind_failed",
                        "message": f"{table}.{column}: could not convert {text!r} for this column; skipped",
                    }
                )
                continue
            binds.append(value)
            columns_used.append(column)
        if not binds:
            continue
        # One query per distinct column; combine the results into one stage.
        combined = {"columns": [], "rows": [], "sql": "", "truncated": False}
        timed_out = False
        pending_confirm = False
        total_ms = 0
        for column, value in zip(columns_used, binds):
            # A column is cost-checked on its own. Only a query that would
            # actually run is worth asking about: the value bound cleanly and we
            # are about to search it. Refusing one column leaves the rows found
            # by the others intact — the stage reads "待确认", never 0 / missed.
            query_id = _alias_query_id(table, column, schema)
            cost = _query_cost(profile, connection, table, column, schema)
            if cost["needsConfirm"] and not allow_all and query_id not in approved:
                pending_confirm = True
                _confirm_target(
                    confirm_targets,
                    {
                        "table": table,
                        "schema": schema,
                        "column": column,
                        "rowEstimate": cost["rowEstimate"],
                        "edge": query_id,
                        "reason": relations.why_confirm(cost),
                    },
                )
                warnings.append(
                    {
                        "code": "alias_needs_confirm",
                        "message": (
                            f"{table}.{column}: {relations.why_confirm(cost)} — this alias "
                            "lookup needs confirmation before it can scan the table"
                        ),
                    }
                )
                continue
            started = time.perf_counter()
            try:
                found = engines.fetch_matching(
                    profile, connection, table, column, [value], row_limit, schema=schema
                )
            except Exception as error:
                # DBAPI drivers raise their own exception types with no common
                # base alongside DbError (sqlite3.OperationalError, psycopg
                # errors, ...). One bad column must be a warning on this stage,
                # never a failure of the whole walk.
                if engines._is_timeout(error):
                    timed_out = True
                    warnings.append(
                        {
                            "code": "alias_timeout",
                            "message": f"{table}.{column}: the alias lookup timed out; stage left incomplete",
                        }
                    )
                else:
                    warnings.append(
                        {"code": "alias_failed", "message": f"{table}.{column}: {error}"}
                    )
                continue
            if not combined["columns"]:
                combined["columns"] = found["columns"]
            for row in found["rows"]:
                if row not in combined["rows"]:
                    combined["rows"].append(row)
            combined["sql"] = combined["sql"] + ("\n" if combined["sql"] else "") + found["sql"]
            combined["truncated"] = combined["truncated"] or found["truncated"]
            total_ms += int((time.perf_counter() - started) * 1000)
        rows.append(
            {
                "stage": stage["name"],
                "table": table,
                "schema": schema,
                "locate": "alias",
                "found": len(combined["rows"]),
                # A refused column is not a miss: the stage is waiting on a
                # decision, so it reads 待确认 while keeping any rows a cheap
                # column already found. Never show it as 0 rows / missed.
                "missed": not combined["rows"] and not timed_out and not pending_confirm,
                "incomplete": timed_out,
                "pendingConfirm": pending_confirm,
                "matchRule": f"input alias {input_alias}",
                "parent": None,
                "step": None,
                "sample": _sample(combined["columns"], combined["rows"], [], columns_used[0]),
                "_full": {"columns": combined["columns"], "rows": combined["rows"]},
                "sql": combined["sql"],
                "ms": total_ms,
                "truncated": combined["truncated"],
                "display": stage.get("displayColumns", []),
                "statusLabels": stage.get("statusLabels", {}),
                "amountColumn": stage.get("amountColumn"),
                "timeColumn": stage.get("timeColumn"),
                "statusColumn": stage.get("statusColumn"),
            }
        )
    return rows


def _weak_rows(
    profile, connection, chosen_scene, declared, stage_steps, warnings,
    approved=None, allow_all=False, confirm_targets=None,
) -> list[dict]:
    """Read loose (weak) stage matches without feeding them back into the walk.

    Weak rows are not BFS seeds, are not counted in the hit tables, and never
    write a relation edge (decision 2). They are read with a bounded scan and a
    statement timeout, and carry the match rule text so a reader can see why
    they are only weak. The loose rule lives in SQL with bound values (so a
    match past the first page is still found and an index can still be used).
    Like an alias lookup, a weak scan obeys the full-scan gate: an expensive
    target column is refused until its query id is approved.
    """
    if not chosen_scene or not declared:
        return []
    approved = approved or set()
    confirm_targets = confirm_targets if confirm_targets is not None else []
    weak = chosen_scene.get("weakMatch") or []
    if not weak:
        return []
    by_name = {stage["name"]: stage for stage in declared}
    rows: list[dict] = []
    for match in weak:
        stage = by_name.get(match.get("fromStage"))
        if stage is None:
            continue
        # toColumn is "table.column"; the stage whose table it names is the one
        # this weak match fills. A loose match between two declared stages is
        # reported on the destination stage.
        dest_table, dest_column = _split_table_column(match.get("toColumn"))
        if not dest_table or not dest_column:
            warnings.append(
                {"code": "weak_bad_column", "message": f"weak match {match!r} has no table.column target"}
            )
            continue
        # `toColumn` may spell the schema (`sales.t_order.order_no`); the pair is
        # what identifies the table, so split it here rather than comparing a
        # qualified name against the stage's bare one.
        dest_table, dest_schema = engines.split_qualified(dest_table, match.get("toSchema"))
        dest_stage = next(
            (
                s
                for s in declared
                if _same_table(_node_key(s["table"], s.get("schema")), (dest_schema, dest_table))
            ),
            None,
        )
        source = stage_steps.get(stage["name"])
        if not source:
            continue
        op = match.get("op")
        minutes = match.get("minutes") or 60
        rule_text = _weak_rule(match, op, minutes)
        # Source values come from the fromStage hit rows. With no values there
        # is no query to run, so there is nothing to ask about either.
        src_values = _row_values(source, match.get("fromColumn"))
        if not src_values:
            continue
        # The id is derived from the actual query, with the op and minute
        # window baked in: the same source/target under two different rules are
        # two independent decisions. Only run the cost gate when a query would
        # really go to the database.
        query_id = _weak_query_id(
            stage["table"], match.get("fromColumn"), dest_table, dest_column,
            op, minutes if op == "within_minutes" else None,
            from_schema=stage.get("schema"), dest_schema=dest_schema,
        )
        cost = _query_cost(profile, connection, dest_table, dest_column, dest_schema)
        if cost["needsConfirm"] and not allow_all and query_id not in approved:
            _confirm_target(
                confirm_targets,
                {
                    "table": dest_table,
                    "schema": dest_schema,
                    "column": dest_column,
                    "rowEstimate": cost["rowEstimate"],
                    "edge": query_id,
                    "reason": relations.why_confirm(cost),
                },
            )
            warnings.append(
                {
                    "code": "weak_needs_confirm",
                    "message": (
                        f"{dest_table}.{dest_column}: {relations.why_confirm(cost)} — this "
                        "weak match needs confirmation before it can scan the table"
                    ),
                }
            )
            rows.append(
                {
                    "stage": (dest_stage or {}).get("name", dest_table),
                    "table": dest_table,
                    "schema": dest_schema,
                    "locate": "weak",
                    "found": 0,
                    "missed": False,
                    "incomplete": False,
                    "pendingConfirm": True,
                    "matchRule": rule_text,
                    "parent": stage["name"],
                    "step": None,
                    "sample": {"columns": [], "rows": []},
                    "sql": "",
                    "ms": 0,
                    "truncated": False,
                    "weak": True,
                }
            )
            continue
        started = time.perf_counter()
        try:
            # The loose rule is pushed into SQL with bound values, so a match
            # past the first page is still found. `found["rows"]` are already
            # the matches; no Python-side filter over a WHERE-less scan.
            found = engines.weak_candidates(
                profile,
                connection,
                dest_table,
                dest_column,
                src_values[: scenes.IN_VALUE_CAP],
                op,
                minutes,
                scenes.IN_VALUE_CAP,
                schema=dest_schema,
            )
        except Exception as error:
            # Same as the alias lookup: a raw driver exception (a bad table, a
            # real SQLite "interrupted" from the timeout handler) is one bad
            # weak match, not the end of the trace.
            flag = engines._is_timeout(error)
            warnings.append(
                {
                    "code": "weak_timeout" if flag else "weak_failed",
                    "message": f"{dest_table}: weak lookup {'timed out; stage left incomplete' if flag else str(error)}",
                }
            )
            rows.append(
                {
                    "stage": (dest_stage or {}).get("name", dest_table),
                    "table": dest_table,
                    "schema": dest_schema,
                    "locate": "weak",
                    "found": 0,
                    "missed": False,
                    "incomplete": flag,
                    "pendingConfirm": False,
                    "matchRule": rule_text,
                    "parent": stage["name"],
                    "step": None,
                    "sample": {"columns": [], "rows": []},
                    "sql": "",
                    "ms": int((time.perf_counter() - started) * 1000),
                    "truncated": False,
                    "weak": True,
                }
            )
            continue
        matched = found["rows"]  # the SQL already applied the loose rule
        truncated = bool(found.get("truncated")) or len(src_values) > scenes.IN_VALUE_CAP
        rows.append(
            {
                "stage": (dest_stage or {}).get("name", dest_table),
                "table": dest_table,
                "schema": dest_schema,
                "locate": "weak",
                "found": len(matched),
                "missed": not matched,
                "weak": True,
                "pendingConfirm": False,
                "matchRule": rule_text,
                "parent": stage["name"],
                "step": None,
                "sample": _sample(found["columns"], matched, [], dest_column),
                "sql": found["sql"],
                "ms": int((time.perf_counter() - started) * 1000),
                "truncated": truncated,
                "inValues": src_values[: scenes.IN_VALUE_CAP],
                "inTruncated": len(src_values) > scenes.IN_VALUE_CAP,
            }
        )
    return rows


def _split_table_column(value):
    text = str(value or "").strip()
    if "." not in text:
        return None, None
    table, column = text.rsplit(".", 1)
    return table.strip(), column.strip()


def _without_full(rows):
    """Drop the private `_full` result rows before a list is reported.

    The full row is an internal read aid for a stage's amount/status/weak
    source column; it must never be handed to the panel with the result.
    """
    return [
        {key: value for key, value in row.items() if key != "_full"}
        for row in rows
    ]


def _full_sample(source):
    """The full result columns/rows for a stage, or the display sample.

    The `sample` a step carries is capped at SAMPLE_COLUMNS cells for the panel,
    but a declared amount/status/time or weak source column may sit further
    right. `_full` is kept internally for those reads and stripped before the
    report goes out, so the whole row never reaches the client (item 12).
    """
    return source.get("_full") or source.get("sample") or {}


def _row_values(source, column):
    data = _full_sample(source)
    columns = [str(name) for name in (data.get("columns") or [])]
    index = _column_index(columns, column)
    if index is None:
        return []
    values = []
    for row in data.get("rows") or []:
        if index < len(row) and row[index] is not None and str(row[index]) not in {str(v) for v in values}:
            values.append(row[index])
    return values


def _weak_compare(candidate, sources, op, minutes):
    if candidate is None:
        return False
    for source in sources:
        if op == "eq":
            if str(candidate) == str(source):
                return True
        elif op == "same_day":
            if str(candidate)[:10] == str(source)[:10]:
                return True
        elif op == "within_minutes":
            try:
                import datetime
                a = datetime.datetime.fromisoformat(str(candidate)[:19])
                b = datetime.datetime.fromisoformat(str(source)[:19])
                if abs((a - b).total_seconds()) <= minutes * 60:
                    return True
            except (ValueError, TypeError):
                continue
    return False


def _weak_rule(match, op, minutes):
    parts = [f"{match.get('fromStage')}.{match.get('fromColumn')} → {match.get('toColumn')}"]
    if op == "same_day":
        parts.append("same day")
    elif op == "within_minutes":
        parts.append(f"within {minutes} minutes")
    else:
        parts.append("equal")
    return " + ".join(parts)


def _stage_display(stage, sample):
    """Pull the reader-facing cells out of one sample for a declared stage."""
    columns = [str(name) for name in (sample.get("columns") or [])]
    first_row = (sample.get("rows") or [None])[0]
    display = {}
    if first_row is not None:
        for name in stage.get("displayColumns", []):
            for index, column in enumerate(columns):
                if _fold(column) == _fold(name):
                    display[name] = first_row[index] if index < len(first_row) else None
                    break
    status_value = None
    status_text = None
    status_column = stage.get("statusColumn")
    if status_column:
        for index, column in enumerate(columns):
            if _fold(column) == _fold(status_column):
                status_value = first_row[index] if first_row and index < len(first_row) else None
                status_text = stage.get("statusLabels", {}).get(str(status_value), status_value)
                break
    amount = None
    amount_column = stage.get("amountColumn")
    if amount_column:
        for index, column in enumerate(columns):
            if _fold(column) == _fold(amount_column):
                amount = first_row[index] if first_row and index < len(first_row) else None
                break
    when = None
    time_column = stage.get("timeColumn")
    if time_column:
        for index, column in enumerate(columns):
            if _fold(column) == _fold(time_column):
                when = first_row[index] if first_row and index < len(first_row) else None
                break
    return display, status_text, status_value, amount, when


def _stage_view(chosen_scene, steps, alias_rows=None, weak_rows=None) -> dict | None:
    """The walk read in the scene's business order, one row per declared stage.

    The BFS walk answers "what value reaches what", which is the right shape for a
    free trace but not for a reader following an order through payment and
    shipment. Where the scene declares stages, this groups the steps by table in
    declaration order: the same hit is never printed twice, a stage the walk did
    not reach becomes a grey placeholder, and the expensive detail (SQL, binds,
    timing, edge) stays on the step for the panel to unfold on demand.

    With Phase C a stage's declared `locate` decides where its row comes from:
    `edge` uses the BFS step, `alias` the input-alias lookup, `weak` the loose
    match. Only one of them is read per table (decision 9), so a table reachable
    both ways is never reported twice.
    """
    if not chosen_scene:
        return None
    declared = scenes._stage_list(chosen_scene.get("stages"))
    if not declared:
        return None
    alias_by_name = {row["stage"]: row for row in (alias_rows or [])}
    weak_by_name = {row["stage"]: row for row in (weak_rows or [])}
    by_table: dict[tuple[str, str], list[dict]] = {}
    for step in steps:
        by_table.setdefault(
            _node_key(step.get("table"), step.get("schema")), []
        ).append(step)
    used: set[int] = set()
    rows: list[dict] = []
    previous: str | None = None
    for stage in declared:
        locate = stage.get("locate", "edge")
        # Claim all BFS steps for this table up front: a stage's declared locate
        # wins, so a table reachable both by edge and by alias is read once only
        # (decision 9). Unclaimed steps are listed under "other" at the end.
        table_steps = by_table.get(_node_key(stage["table"], stage.get("schema")), [])
        for item in table_steps:
            used.add(item["index"])
        base = {
            "stage": stage["name"],
            "table": stage["table"],
            "schema": stage.get("schema"),
            "locate": locate,
            "found": 0,
            "missed": True,
            "parent": previous,
            "step": None,
            "detail": None,
            "display": stage.get("displayColumns", []),
            "statusLabels": stage.get("statusLabels", {}),
            "amountColumn": stage.get("amountColumn"),
            "timeColumn": stage.get("timeColumn"),
        }

        if locate in ("alias", "weak"):
            source = (alias_by_name if locate == "alias" else weak_by_name).get(stage["name"])
            if source:
                display, status, status_value, amount, when = _stage_display(
                    stage, _full_sample(source)
                )
                base.update(
                    {
                        "found": source.get("found", 0),
                        "missed": bool(source.get("missed")),
                        "incomplete": bool(source.get("incomplete")),
                        "pendingConfirm": bool(source.get("pendingConfirm")),
                        "matchRule": source.get("matchRule"),
                        "weak": locate == "weak",
                        "status": status,
                        "statusValue": status_value,
                        "amount": amount,
                        "time": when,
                        "display": display,
                        "detail": {
                            "sql": source.get("sql"),
                            "ms": source.get("ms"),
                            "truncated": source.get("truncated"),
                            "inValues": source.get("inValues"),
                            "inTruncated": source.get("inTruncated"),
                        },
                    }
                )
            rows.append(base)
            previous = stage["name"]
            continue

        step = table_steps[0] if table_steps else None
        if step is not None:
            display, status, status_value, amount, when = _stage_display(
                stage, _full_sample(step)
            )
            base.update(
                {
                    "found": step.get("rows") or 0,
                    "missed": False,
                    "step": step["index"],
                    "status": status,
                    "statusValue": status_value,
                    "amount": amount,
                    "time": when,
                    "display": display,
                    "detail": {
                        "sql": step.get("sql"),
                        "condition": step.get("condition"),
                        "ms": step.get("ms"),
                        "edge": step.get("edge"),
                        "fanout": step.get("fanout"),
                        "values": (step.get("condition") or {}).get("binds") or [],
                    },
                    "feedback": {
                        "pending": bool((step.get("edge") or {}).get("status") in ("candidate", "verified", "stale")),
                        "abnormalFanout": bool((step.get("fanout") or 0) > 10),
                        "empty": not (step.get("rows") or 0),
                    },
                }
            )
        rows.append(base)
        previous = stage["name"]

    # A table outside the declared stages is still a hit; list it under an
    # explicit tail group rather than dropping it from the report.
    extra = []
    for step in steps:
        if step["index"] in used:
            continue
        extra.append(
            {
                "stage": step.get("table"),
                "table": step.get("table"),
                "schema": step.get("schema"),
                "locate": "edge",
                "found": step.get("rows") or 0,
                "missed": False,
                "parent": None,
                "step": step["index"],
                "detail": {
                    "sql": step.get("sql"),
                    "condition": step.get("condition"),
                    "ms": step.get("ms"),
                    "edge": step.get("edge"),
                    "fanout": step.get("fanout"),
                },
            }
        )
        used.add(step["index"])
    return {
        "mode": "scene",
        "scene": chosen_scene.get("name"),
        "rows": rows,
        "other": extra,
        "weak": weak_rows or [],
    }


def trace(
    profile: dict,
    connection,
    value,
    entry_table: str | None = None,
    entry_column: str | None = None,
    max_depth=3,
    max_rows_per_table=20,
    direction="both",
    confirm_slow: bool | list | None = False,
    scene: str | None = None,
    entry_schema: str | None = None,
) -> dict:
    """Follow one value across every approved or declared join that touches it."""
    started = time.perf_counter()
    text = str(value if value is not None else "").strip()
    if not text:
        raise store.StoreError(
            "user_error",
            "trace_by_key needs a value to look for",
            "pass the key itself, for example an order id or a customer code",
        )
    # `sales.customer` is what list_tables just printed, so it is what the caller
    # types back. Split it here once, before the entry is reported or probed, so
    # the rest of the walk deals in (schema, table) rather than in a string that
    # may or may not carry a schema.
    entry_table, entry_schema = engines.split_qualified(entry_table, entry_schema)
    # `confirm_slow` names the steps the caller has agreed to pay for. The panel
    # sends the edge ids it showed as checkboxes, so approving one expensive hop
    # does not approve the next one; `True` stays accepted for an older panel and
    # for a caller that really does mean "all of them".
    approved: set[str] = set()
    if isinstance(confirm_slow, (list, tuple, set, frozenset)):
        approved = {str(item) for item in confirm_slow if item}
    allow_all = confirm_slow is True
    depth_limit = _clamp(max_depth, 1, MAX_DEPTH_LIMIT, 3)
    row_limit = _clamp(max_rows_per_table, 1, MAX_ROWS_LIMIT, 20)
    heading = _direction(direction)

    chosen_scene = scenes.resolve(profile, scene)
    inside = scenes.table_set(chosen_scene)
    scene_report = (
        {
            "id": chosen_scene.get("id"),
            "name": chosen_scene.get("name"),
            "tables": list(chosen_scene.get("tables") or []),
        }
        if chosen_scene
        else None
    )

    doc = relations.load(profile)
    all_edges = doc.get("edges") or []
    walkable = _walkable(all_edges)
    pending = [edge for edge in all_edges if edge.get("status") in HINT_STATUSES]

    warnings: list[dict] = []

    # One metadata read per table, reused for the sample, the pending hints, and
    # the alias locators. Defined before the entry probe so an alias-only scene
    # (no edges to probe) can still resolve its input key on the early path.
    described: dict[tuple[str, str], dict] = {}

    def describe(table: str, schema: str | None = None) -> dict:
        key = _node_key(table, schema)
        if key not in described:
            try:
                # The walk reports what it managed to read; an ambiguous table name
                # must not stop it at the first step. ask=False keeps the fallback
                # for a graph that predates schema support, but a schema the edge
                # carries is used as-is — that is the whole point of carrying it.
                described[key] = engines.describe_table(
                    profile, connection, table, schema, ask=False
                )
            except engines.DbError:
                described[key] = {}
        return described[key]

    if not walkable:
        # With nothing but unapproved edges, "run discover_relations" sends the
        # caller back to a step they just completed. Name the real next move:
        # verify the candidate, then have a human approve it in the panel.
        if pending:
            warnings.append(
                {
                    "code": "edges_pending",
                    "message": (
                        f"{len(pending)} edge(s) in this graph are unapproved and none is approved "
                        "or declared, so the walk had nothing to follow — call verify_relation, "
                        "then approve the joins in the panel, or trace with an entry point"
                    ),
                }
            )
        else:
            warnings.append(
                {
                    "code": "no_edges",
                    "message": (
                        "no approved or declared edge to follow — run discover_relations to import "
                        "the declared foreign keys, or propose_relation for a join the "
                        "catalog does not declare"
                    ),
                }
            )

    picked, tried, probe_warnings = _probe(
        profile, connection, walkable, text, entry_table, entry_column, tables=inside,
        entry_schema=entry_schema,
    )
    warnings.extend(probe_warnings)
    entry = {
        "table": (picked or {}).get("table") or entry_table,
        "schema": (picked or {}).get("schema") or entry_schema,
        "column": (picked or {}).get("column") or entry_column,
        "picked": picked is not None,
        "candidates": tried,
    }
    if picked is None:
        # The advice has to match what the caller already did: telling someone who
        # named the table and column to "name the entry table and column" is a
        # dead end — their value simply is not in that column.
        #
        # An ambiguous entry is a third case: nothing was probed at all, so
        # "check the value" would send the caller looking at the wrong thing —
        # and a second warning would only repeat what `schema_ambiguous` said.
        ambiguous_entry = any(
            warning.get("code") == "schema_ambiguous" for warning in warnings
        )
        if not ambiguous_entry:
            if entry_table or entry_column:
                where = ".".join(
                    part for part in (entry_schema, entry_table, entry_column) if part
                )
                message = (
                    f"no row held {text!r} in {where} — check the value, "
                    "or clear the entry table and column to let every column be probed"
                )
            else:
                message = (
                    f"no column held {text!r} in any table worth probing — "
                    "name the entry table and column if you know where it lives"
                )
            warnings.append({"code": "no_entry", "message": message})
        # The caller stopped here, but the pending edges are still the next thing
        # they can turn on — report the same hints the walk would have, or the
        # warning above says "N edges are waiting" while `pending` claims there are
        # none. A pending edge counts as adjacent when either end was one of the
        # columns actually probed.
        probed = {
            _node_key((item or {}).get("table"), (item or {}).get("schema"))
            for item in tried
        } - {("", "")}
        early_hints = _pending_hints(pending, probed)
        # Even with no graph entry an alias-only scene can still resolve the
        # input key, and a refused alias lookup still needs the same approval
        # gate as a walked edge. Carry the decision through this path too.
        early_targets: list[dict] = []
        early_alias = _alias_rows(
            profile, connection, chosen_scene, text, row_limit, describe, warnings,
            approved, allow_all, early_targets,
        )
        early_stages = _stage_view(chosen_scene, [], early_alias, [])
        early_pending = sum(
            1 for row in (early_stages or {}).get("rows", []) if row.get("pendingConfirm")
        ) + sum(
            1 for row in (early_stages or {}).get("weak", []) if row.get("pendingConfirm")
        )
        return {
            "value": text,
            "direction": heading,
            "elapsedMs": int((time.perf_counter() - started) * 1000),
            "scene": scene_report,
            "entry": entry,
            "summary": {
                "tablesHit": 0,
                "tablesVisited": 0,
                "rowsRead": 0,
                "steps": 0,
                "depthReached": 0,
                "needsConfirm": early_pending,
                "outside": 0,
            },
            "nodes": [],
            "steps": [],
            "outside": [],
            "pending": early_hints,
            "warnings": warnings,
            "stoppedAt": [],
            "stages": early_stages,
            "confirmTargets": early_targets,
        }

    # `describe` is defined above the entry probe so alias stages also work
    # when the walk has no edge to follow.

    steps: list[dict] = []
    observations: list[dict] = []
    stopped: list[dict] = []
    outside: list[dict] = []
    # Every expensive hop this walk refused to pay for, so one decision can cover
    # all of them instead of one trace per step.
    confirm_targets: list[dict] = []
    seen: set[tuple[str, str, str, str]] = set()
    hit_tables: set[tuple[str, str]] = set()
    visited_tables: set[tuple[str, str]] = set()
    expanded: set[tuple[str, str]] = set()
    # Tables the depth cap kept out of the walk, collected while walking and judged
    # once it ends: the report names only the ones still unread, so a cycle that
    # makes every step sit at the cap does not produce five lines of noise.
    capped: set[tuple[str, str]] = set()
    capped_names: list[tuple[str, str]] = []
    rows_read = 0
    depth_reached = 0
    # One catalogue answer per table for the whole walk (see `_schema_candidates`).
    schema_cache: dict[str, list[str]] = {}
    # Tables whose bare name could not be read because it lives in more than one
    # schema, collected so the report can name them once instead of once per hop.
    ambiguous: list[tuple[str, list[str]]] = []

    queue = deque(
        [
            {
                "table": entry["table"],
                "schema": entry.get("schema"),
                "column": entry["column"],
                "values": [text],
                "depth": 0,
                "edge": None,
                "side": None,
                "parent": None,
            }
        ]
    )

    while queue and len(steps) < MAX_STEPS:
        node = queue.popleft()
        table = node["table"]
        schema = node.get("schema")
        here_key = _node_key(table, schema)
        column = node["column"]
        depth = node["depth"]
        fresh = []
        for candidate in node["values"]:
            key = (here_key[0], here_key[1], _fold(column), str(candidate))
            if key in seen:
                continue
            seen.add(key)
            fresh.append(candidate)
        if not fresh:
            continue

        edge = node["edge"]
        # A condition describes the side holding the value, so it only narrows a
        # query against that side. Applying it to the referenced table would ask
        # for a column that lives somewhere else.
        extra = None
        if edge and edge.get("condition"):
            here = _node_key(
                (edge.get("from") or {}).get("table"),
                (edge.get("from") or {}).get("schema"),
            )
            if here == here_key:
                extra = edge["condition"]

        # A table the walk already read is not read or reported again. Its rows
        # were fetched upstream, so a second box would only repeat data the reader
        # already holds; the walk goes on along the other branches instead.
        #
        # The one exception is a table reached straight from itself: a
        # self-referencing key (a manager_id pointing at its own table) reads new
        # rows on every hop, so it is a continuation of the same chain rather than
        # the same table showing up twice. Only the immediate parent counts, so a
        # table that comes back after a detour through other tables is skipped.
        parent = None
        if node["parent"]:
            previous = steps[node["parent"] - 1]
            parent = _node_key(previous["table"], previous.get("schema"))
        if here_key in expanded and parent != here_key:
            continue

        info = describe(table, schema)

        # Which schema this step reads is decided before the statement is built.
        # A node that came off an unqualified (legacy) edge carries no schema, and
        # reading the bare name asks the driver for a table no schema holds: the
        # walk then reports `relation "sales_order" does not exist` for a table
        # that is right there in `sales`. The schema is inherited from where the
        # walk came from first — a same-schema join is the overwhelming default —
        # then taken from what the catalogue resolved while describing the table.
        resolved, candidates = _schema_for(
            profile, connection, table, schema, info, schema_cache
        )
        if resolved is None and schema is None:
            inherited = None
            if node["parent"]:
                inherited = steps[node["parent"] - 1].get("schema")
            if inherited and inherited in candidates:
                resolved = inherited
        # The metadata read above may have landed on nothing (an ambiguous name is
        # not describable), so once the schema is known the table is described
        # again: the column types, the primary key and the sample all come from it,
        # and guessing them from an empty dict would bind the values wrongly.
        if resolved and _fold(info.get("schema")) != _fold(resolved):
            info = describe(table, resolved)
        if resolved is None and len(candidates) > 1:
            # Still no answer: the name is genuinely ambiguous and picking one
            # would read a different table than the caller asked about. Report the
            # hop as unread with the choices spelled out, rather than letting the
            # driver fail with a message that mentions no schema at all.
            #
            # An empty candidate list is not this case: sqlite has no schemas at
            # all, and a catalogue that cannot answer must not turn every step into
            # a refusal. Those keep the old bare-name read.
            if not any(_fold(item[0]) == _fold(table) for item in ambiguous):
                ambiguous.append((table, list(candidates)))
            steps.append(
                {
                    "index": len(steps) + 1,
                    "parent": node["parent"],
                    "depth": depth,
                    "table": table,
                    "schema": None,
                    "condition": {
                        "column": column,
                        "operator": "in",
                        "binds": list(fresh),
                        "extra": extra,
                    },
                    "sql": "",
                    "rows": 0,
                    "truncated": False,
                    "status": "error",
                    "edge": _edge_summary(edge) if edge else None,
                    "sample": {"columns": [], "rows": []},
                    "fanout": None,
                    "ms": 0,
                    "note": "the table name is ambiguous and this edge names no schema",
                    "failure": (
                        f"{table} is in {len(candidates)} schemas and neither this edge nor "
                        f"the walk names one: {', '.join(candidates)}"
                    ),
                    "inside": _in_scene(schema, table, inside),
                }
            )
            warnings.append(
                {
                    "code": "schema_ambiguous",
                    "message": (
                        f"{table} is in {len(candidates)} schemas ({', '.join(candidates)}); "
                        "the edge carries no schema, so this step was not read. Name the entry "
                        "as schema.table, or re-run discover_relations with a schema so the "
                        "edges carry one"
                    ),
                }
            )
            stopped.append(
                {
                    "table": table,
                    "schema": None,
                    "reason": f"{table} is in {len(candidates)} schemas and this edge names none",
                }
            )
            continue

        # The value arrives as text from the caller and as a column's own type
        # from the row that carried it, so it is converted to the type of the
        # column this step searches before any statement is built. A step whose
        # values cannot all be converted is still reported: it read nothing, and
        # saying so is better than binding something nobody asked for.
        binds, dropped = _bind_values(fresh, _column_family(info, column))
        if dropped:
            warnings.append(
                {
                    "code": "step_bind_failed",
                    "message": (
                        f"{table}.{column}: {', '.join(repr(item) for item in dropped[:3])} "
                        f"cannot be a {_column_family(info, column)} value; this step was skipped"
                    ),
                }
            )
            stopped.append({"table": table, "schema": resolved, "reason": f"no value could be bound to {column}"})
            continue

        # An unindexed column on a big table turns one hop into a full scan. That
        # is a cost the operator should agree to, not one a trace spends on their
        # behalf: stop here, say so, and let the panel run it again with the edges
        # this reader ticked off (`confirm_slow` as a list of ids). The step is
        # reported rather than skipped, so the answer still shows where the walk
        # wanted to go — and every refusal in this walk is listed in
        # `summary.confirmTargets`, so five expensive hops need one decision
        # instead of five separate traces.
        cost = relations.cost_of(edge) if edge is not None else {}
        edge_id = (edge or {}).get("id")
        if cost.get("needsConfirm") and not allow_all and edge_id not in approved:
            if not any(item.get("edge") == edge_id for item in confirm_targets):
                confirm_targets.append(
                    {
                        "table": table,
                        "schema": resolved,
                        "column": column,
                        "rowEstimate": cost.get("rowEstimate"),
                        "edge": edge_id,
                        "reason": relations.why_confirm(edge) if edge else None,
                    }
                )
            steps.append(
                {
                    "index": len(steps) + 1,
                    "parent": node["parent"],
                    "depth": depth,
                    "table": table,
                    "schema": resolved,
                    "condition": {
                        "column": column,
                        "operator": "in",
                        "binds": list(binds),
                        "extra": extra,
                    },
                    "sql": "",
                    "rows": 0,
                    "truncated": False,
                    "status": NEEDS_CONFIRM,
                    "edge": _edge_summary(edge) if edge else None,
                    "sample": {"columns": [], "rows": []},
                    "fanout": None,
                    "ms": 0,
                    "note": "this step would scan the whole table",
                    "cost": cost,
                    "inside": True,
                }
            )
            warnings.append(
                {
                    "code": "needs_confirm",
                    "message": (
                        f"{table}.{column}: {relations.why_confirm(edge) if edge else 'this step is expensive'}"
                        " — that step is a full scan. Approve it in the panel, or run "
                        "the trace again with confirm_slow set to its edge id."
                    ),
                }
            )
            stopped.append({"table": table, "schema": info.get("schema"), "reason": "a full table scan needs confirmation"})
            continue

        failure = None
        failure_error = None
        # This step is being paid for because the caller approved it. Marking it
        # is not decoration: a step that ran after a confirmation has to be
        # distinguishable from one that ran because it was cheap, and if the
        # approved scan then times out the reader must see that it was cut short
        # rather than that the table held nothing.
        approved_here = bool(cost.get("needsConfirm")) and (allow_all or edge_id in approved)
        step_started = time.perf_counter()
        timed_out = False
        try:
            found = engines.fetch_matching(
                profile,
                connection,
                table,
                column,
                binds,
                row_limit,
                extra_condition=extra,
                schema=resolved,
            )
            status = "hit" if found["rows"] else "empty"
        except engines.DbError as error:
            found = {"columns": [], "rows": [], "truncated": False, "sql": "", "binds": binds}
            status = "error"
            failure = str(error)
            failure_error = error
            timed_out = engines._is_timeout(error)
        except Exception as error:  # a driver error the guard did not classify
            found = {"columns": [], "rows": [], "truncated": False, "sql": "", "binds": binds}
            status = "error"
            failure = str(error)
            failure_error = error
            timed_out = False
        # A condition is a user's guess about a column that may not exist. Losing
        # the whole trace over a typo in it would be worse than losing the
        # narrowing: retry without it, say so, and keep walking. The step then
        # reports the statement that actually ran, so `extra` is cleared.
        if status == "error" and extra:
            try:
                found = engines.fetch_matching(
                    profile, connection, table, column, binds, row_limit, schema=resolved
                )
                status = "hit" if found["rows"] else "empty"
                failure = None
                failure_error = None
                warnings.append(
                    {
                        "code": "condition_failed",
                        "message": (
                            f"{table}: the condition {extra!r} could not be applied, "
                            "so this step ran without it"
                        ),
                    }
                )
                extra = None
            except Exception:
                pass
        if failure is not None:
            warnings.append(
                {
                    "code": "step_failed",
                    "message": f"{table}.{column}: {failure}",
                }
            )
        step_ms = int((time.perf_counter() - step_started) * 1000)

        rows = found["rows"]
        visited_tables.add(here_key)
        if rows:
            hit_tables.add(here_key)
        rows_read += len(rows)
        depth_reached = max(depth_reached, depth)

        # Fanout is rows-per-value, and it only means something measured on the
        # referencing side: how many children one parent value pulled in. Measured
        # while walking the other way it would say "how many parents one child
        # has", which is not the number that makes a join expensive, so the walker
        # reports nothing there rather than a misleading figure.
        fanout = None
        if edge is not None and _node_key(
            (edge.get("from") or {}).get("table"), (edge.get("from") or {}).get("schema")
        ) == here_key and fresh:
            fanout = round(len(rows) / len(fresh), 2)

        step = {
            "index": len(steps) + 1,
            "parent": node["parent"],
            "depth": depth,
            "table": table,
            "schema": resolved,
            "condition": {
                "column": column,
                "operator": "in",
                "binds": list(found.get("binds") or fresh),
                "extra": extra,
            },
            "sql": found["sql"],
            "rows": len(rows),
            "truncated": bool(found["truncated"]),
            "status": status,
            "edge": _edge_summary(edge) if edge else None,
            "sample": _sample(found["columns"], rows, info.get("primaryKey"), column),
            "_full": {"columns": found["columns"], "rows": rows},
            "fanout": fanout,
            "ms": step_ms,
            "note": None,
            "inside": _in_scene(resolved, table, inside),
        }
        if failure is not None:
            # The step that raised and the step that read nothing are different
            # answers. Without this the failure only reached `warnings`, and the
            # renderer showed `0 row(s)` for a table that was never read at all.
            step["failure"] = failure
            if timed_out:
                step["timedOut"] = True
        if approved_here:
            step["confirmed"] = True
            if timed_out:
                # The caller said yes to a full scan and the statement was still cut
                # off by the timeout. That is not "the table held nothing" and not
                # "the scan finished": say so, and keep the step out of the timing
                # window it would otherwise poison.
                step["timedOut"] = True
                step["note"] = (
                    "the approved scan hit the statement timeout; this step is unfinished"
                )
        if status == "empty":
            step["note"] = "0 rows, the chain breaks here"
            stopped.append({"table": table, "schema": info.get("schema"), "reason": f"no row held the value in {column}"})
        elif found["truncated"]:
            step["note"] = f"stopped at {row_limit} rows; the value has more matches than that"
        steps.append(step)
        if edge_id:
            if status in ("hit", "empty") and not timed_out:
                observation = {
                    "edgeId": edge_id,
                    "status": status,
                    "rows": len(rows),
                    "ms": step_ms,
                }
                if fanout is not None:
                    observation["maxFanout"] = fanout
            elif timed_out:
                observation = {"edgeId": edge_id, "status": "timeout", "reason": failure}
            elif failure is not None and _schema_failure(failure_error):
                observation = {"edgeId": edge_id, "status": "invalid", "reason": failure}
            elif failure is not None:
                observation = {"edgeId": edge_id, "status": "error", "reason": failure}
            else:
                observation = None
            if observation:
                observations.append(observation)

        if not rows:
            continue
        expanded.add(here_key)
        if depth >= depth_limit:
            # A depth cap is only worth reporting when it actually hid a table. In a
            # graph with a cycle (order_item -> sales_order -> order_item) every step
            # sits at the cap and raising it would walk the same tables again, so one
            # warning per capped step would be five lines saying nothing happened.
            # The tables are collected here and judged after the walk, because a table
            # this step could not reach may still be reached from a sibling.
            for other_edge, side, here, there in _incident(walkable, table, resolved):
                if not _follows(side, heading):
                    continue
                other = _node_key(there.get("table"), there.get("schema"))
                if other[1] and other not in capped:
                    capped.add(other)
                    capped_names.append(other)
            continue

        for other_edge, side, here, there in _incident(walkable, table, resolved):
            if not _follows(side, heading):
                continue
            other_table = there.get("table")
            other_column = there.get("column")
            # An edge written before the graph could tell schemas apart names no
            # schema on this side. A same-schema join is the overwhelming default,
            # so the schema this step just read is carried over — the child node is
            # then read as `sales.sales_order` instead of the bare name that no
            # schema holds. The step-time check still refuses when the target table
            # does not exist in that schema at all.
            other_schema = there.get("schema") or resolved
            if not other_table or not other_column:
                continue
            index = _column_index(found["columns"], here.get("column"))
            if index is None:
                continue
            values = []
            for row in rows:
                cell = row[index]
                if cell is None:
                    continue
                if str(cell) not in {str(item) for item in values}:
                    values.append(cell)
            if not values:
                continue
            # A scene narrows what the walk is allowed to read. The join is not
            # hidden — it is listed as `outside`, so the reader sees the table the
            # value would have reached and can add it to the scene deliberately
            # instead of wondering why the walk stopped.
            other_key = _node_key(other_table, other_schema)
            if not _in_scene(other_schema, other_table, inside):
                if not any(
                    _node_key(item["table"], item.get("schema")) == other_key
                    for item in outside
                ):
                    outside.append(
                        {
                            "table": other_table,
                            "schema": other_schema,
                            "column": other_column,
                            "rows": len(values),
                            "from": {"table": table, "schema": schema, "column": here.get("column")},
                            "edge": _edge_summary(other_edge),
                            "reason": (
                                f"{other_table} is not in the scene "
                                f"{chosen_scene.get('name')!r}"
                            ),
                        }
                    )
                continue
            queue.append(
                {
                    "table": other_table,
                    "schema": other_schema,
                    "column": other_column,
                    "values": values,
                    "depth": depth + 1,
                    "edge": other_edge,
                    "side": side,
                    "parent": step["index"],
                }
            )

    if queue and len(steps) >= MAX_STEPS:
        warnings.append(
            {
                "code": "step_limit",
                "message": f"stopped after {MAX_STEPS} steps; narrow the value or lower max_depth",
            }
        )

    # One line for the whole depth cap, and only for the tables the walk never read:
    # "customer and region are still unread" is actionable, five lines that each name
    # a table already on screen are noise.
    unread = [name for name in capped_names if name not in expanded]
    if unread:
        warnings.append(
            {
                "code": "depth_limit",
                "message": (
                    f"max_depth {depth_limit} left {len(unread)} table(s) unread: "
                    f"{', '.join(_spelled(pair) for pair in unread)}; "
                    "raise max_depth to read further"
                ),
            }
        )

    # Every executed step is reported back as a runtime observation. Hits and
    # empties carry the measured timing/fanout; only a real schema failure makes
    # an approved edge stale, without touching its structural verification.
    try:
        relations.record_observations(profile, observations)
    except store.StoreError:
        pass

    # Unapproved edges are reported, not followed: they are the next thing the
    # caller can act on, and silently ignoring them looks like a missing join.
    hints = _pending_hints(pending, visited_tables)

    # Phase C: alias stages are located straight on the input business key and
    # weak stages are loose, look-ahead matches. Neither feeds the BFS queue, so
    # both run after the walk and are reported only in the stage view.
    declared_stages = scenes._stage_list(chosen_scene.get("stages")) if chosen_scene else []
    alias_rows = _alias_rows(
        profile, connection, chosen_scene, text, row_limit, describe, warnings,
        approved, allow_all, confirm_targets,
    )
    # Weak matches read their source values from the hit rows of an earlier
    # stage, which came from the BFS walk (alias stages have no step).
    stage_steps = {}
    for stage in declared_stages:
        wanted = _node_key(stage["table"], stage.get("schema"))
        match = next(
            (item for item in steps if _node_key(item.get("table"), item.get("schema")) == wanted),
            None,
        )
        if match:
            stage_steps[stage["name"]] = match
    weak_rows = _weak_rows(
        profile, connection, chosen_scene, declared_stages, stage_steps, warnings,
        approved, allow_all, confirm_targets,
    )

    stages = _stage_view(chosen_scene, steps, alias_rows, weak_rows)
    if stages:
        # The weak list is reported as returned by `_weak_rows`; strip any
        # internal full-row aid the same way as the steps.
        stages["weak"] = _without_full(stages.get("weak") or [])
    # A refused alias/weak lookup is as much a "needs confirmation" as a refused
    # walk step, and must show up in the same count so the panel shows its bar
    # even when the walk itself produced no steps (an alias-only scene).
    pending_stage_confirms = sum(
        1 for row in (stages or {}).get("rows", []) if row.get("pendingConfirm")
    ) + sum(1 for row in (stages or {}).get("weak", []) if row.get("pendingConfirm"))
    return {
        "value": text,
        "direction": heading,
        "elapsedMs": int((time.perf_counter() - started) * 1000),
        "scene": scene_report,
        "entry": entry,
        "summary": {
            "tablesHit": len(hit_tables),
            "tablesVisited": len(visited_tables),
            "rowsRead": rows_read,
            "steps": len(steps),
            "depthReached": depth_reached,
            "needsConfirm": sum(1 for step in steps if step.get("status") == NEEDS_CONFIRM)
            + pending_stage_confirms,
            "outside": len(outside),
        },
        "confirmTargets": confirm_targets,
        "nodes": _nodes(steps),
        "steps": _without_full(steps),
        "outside": outside,
        "pending": hints,
        "warnings": warnings,
        "stoppedAt": stopped,
        "stages": stages,
    }
