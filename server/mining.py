"""Mine audit-log SQL for joins someone actually wrote, as *candidates* only.

SQLGlot parses the statement; regular expressions do not decide what is a join.
That keeps strings, comments, OR branches, NOT IN / NOT EXISTS subqueries,
derived tables and same-table self joins from turning into invented edges.

Only top-level equality conjuncts are considered:
* explicit JOIN ... ON equalities between base tables in one query scope;
* WHERE equalities for a comma-separated FROM list;
* the projection of a positive IN (SELECT column ...) predicate;
* WHERE correlations inside a positive EXISTS (SELECT ...) subquery.

Qualified aliases are resolved per scope. An unqualified column is accepted only
when its scope has exactly one base-table source, never as a guess between tables.
Schema qualifiers and table names are kept lower-case; derived-table and CTE
aliases are not resolved through projections.

A mined pair is evidence that a join was written, not proof that it is a foreign
key. `candidates` is pure (audit records in, candidate metadata out) and never
executes a statement. Each result includes a statement fingerprint and predicate
for review; duplicates across spellings are one canonical pair with a hit count.
"""

from __future__ import annotations

import hashlib
import re

try:
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope
except ImportError as error:  # pragma: no cover - exercised only on broken installs
    raise ImportError(
        "relation mining needs sqlglot; install the server requirements into the runtime venv "
        "(python -m pip install -r server/requirements.txt)"
    ) from error

OUTER_MARK = re.compile(r"\(\s*\+\s*\)")
EVIDENCE_PER_PAIR = 20
MAX_SQL_CHARS = 200_000
DIALECTS = ("postgres", "mysql", "oracle", "tsql", "sqlite", "bigquery", "snowflake", "duckdb", "spark", "clickhouse")
_TOKEN = re.compile(r"\b(join|in|exists)\b|,", re.IGNORECASE)


def _clean(name: str | None) -> str:
    return str(name or "").strip().strip('"`[]').casefold()


def _canonical(left: dict, right: dict) -> tuple[dict, dict]:
    def order(side: dict) -> tuple[str, str, str]:
        return (side.get("table", ""), side.get("column", ""), side.get("schema", ""))

    return (left, right) if order(left) <= order(right) else (right, left)


def _key(left: dict, right: dict) -> tuple[str, str, str, str, str, str]:
    left, right = _canonical(left, right)
    return (
        left.get("schema", ""), left["table"], left["column"],
        right.get("schema", ""), right["table"], right["column"],
    )


def _parse(sql: str):
    """Parse with the generic grammar, then a few common vendor dialects.

    Oracle's ``(+)`` outer-join marker is removed first so the equality remains
    visible as an ordinary EQ node. Any statement sqlglot cannot parse is skipped
    rather than guessed at.
    """
    text = OUTER_MARK.sub("", sql)
    attempts = (None,) + DIALECTS
    for dialect in attempts:
        try:
            statements = sqlglot.parse(text, read=dialect) if dialect else sqlglot.parse(text)
        except Exception:
            continue
        usable = [statement for statement in statements if statement is not None]
        if usable:
            return usable, dialect or "generic"
    return None, None


def _base_source(source) -> exp.Table | None:
    return source if isinstance(source, exp.Table) else None


def _resolve_column(column, scope) -> tuple[dict, object] | None:
    """Resolve a direct exp.Column against this scope or a containing scope."""
    if not isinstance(column, exp.Column):
        return None
    name = _clean(column.name)
    if not name:
        return None
    qualifier = _clean(column.table)
    if qualifier:
        current = scope
        while current is not None:
            sources = getattr(current, "sources", {}) or {}
            match = next((value for key, value in sources.items() if _clean(key) == qualifier), None)
            if match is not None:
                table = _base_source(match)
                if table is None:
                    return None  # derived table / CTE alias: do not guess its lineage
                return _side(table, name), current
            current = getattr(current, "parent", None)
        return None
    sources = getattr(scope, "sources", {}) or {}
    if len(sources) != 1:
        return None
    table = _base_source(next(iter(sources.values())))
    if table is None:
        return None
    return _side(table, name), scope


def _side(table: exp.Table, column: str) -> dict:
    side = {"table": _clean(table.name), "column": column}
    schema = _clean(table.db)
    if schema:
        side["schema"] = schema
    return side


def _unwrap(node):
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _conjuncts(condition):
    if condition is None:
        return
    condition = _unwrap(condition)
    if isinstance(condition, exp.And):
        yield from _conjuncts(condition.this)
        yield from _conjuncts(condition.expression)
    elif isinstance(condition, exp.Where):
        yield from _conjuncts(condition.this)
    else:
        yield condition


def _equalities(condition) -> list[exp.EQ]:
    """Only AND-joined EQ predicates; an equality under OR is not mandatory."""
    return [node for node in _conjuncts(condition) if isinstance(node, exp.EQ)]


def _pair_from_equal(equality: exp.EQ, left_scope, right_scope=None) -> tuple[dict, dict, str] | None:
    right_scope = right_scope or left_scope
    left_node = _unwrap(equality.this)
    right_node = _unwrap(equality.expression)
    if not isinstance(left_node, exp.Column) or not isinstance(right_node, exp.Column):
        return None
    resolved_left = _resolve_column(left_node, left_scope)
    resolved_right = _resolve_column(right_node, right_scope)
    if not resolved_left or not resolved_right:
        return None
    left, _ = resolved_left
    right, _ = resolved_right
    same_table = left["table"] == right["table"] and left.get("schema", "") == right.get("schema", "")
    if same_table and left["column"].casefold() == right["column"].casefold():
        return None
    left, right = _canonical(left, right)
    predicate = f"{_display(left)} = {_display(right)}"
    return left, right, predicate


def _display(side: dict) -> str:
    table = f"{side['schema']}.{side['table']}" if side.get("schema") else side["table"]
    return f"{table}.{side['column']}"


def _is_implicit_join(join: exp.Join) -> bool:
    return (
        not join.args.get("side")
        and not join.args.get("kind")
        and not join.args.get("method")
        and join.args.get("on") is None
        and not join.args.get("using")
    )


def _scope_link(scope):
    """Return (container, negated) for a subquery scope relative to its parent."""
    parent = getattr(scope, "parent", None)
    stop = parent.expression if parent is not None else None
    node = scope.expression.parent
    container = None
    negated = False
    while node is not None and node is not stop:
        if container is None and isinstance(node, (exp.In, exp.Exists)):
            container = node
        if isinstance(node, exp.Not):
            negated = True
        node = node.parent
    return container, negated


def _statement_pairs(tree) -> dict[tuple, tuple[dict, dict, str]]:
    """All safe candidate pairs in one parsed statement, keyed canonically."""
    found: dict[tuple, tuple[dict, dict, str]] = {}
    for scope in traverse_scope(tree):
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        joins = list(select.args.get("joins") or [])

        # Explicit JOIN ... ON: only its ON clause, never the WHERE clause.
        for join in joins:
            on = join.args.get("on")
            if on is None:
                continue
            for equality in _equalities(on):
                pair = _pair_from_equal(equality, scope)
                if pair:
                    found.setdefault(_key(pair[0], pair[1]), pair)

        # Legacy comma FROM lists: WHERE equalities are their join predicates.
        if any(_is_implicit_join(join) for join in joins):
            where = select.args.get("where")
            if where is not None:
                for equality in _equalities(where.this):
                    pair = _pair_from_equal(equality, scope)
                    if pair:
                        found.setdefault(_key(pair[0], pair[1]), pair)

        # Correlated subqueries: only positive IN projections and positive EXISTS.
        parent = getattr(scope, "parent", None)
        if parent is None:
            continue
        container, negated = _scope_link(scope)
        if negated or container is None:
            continue
        if isinstance(container, exp.In):
            query = container.args.get("query")
            if not isinstance(query, exp.Subquery) or _unwrap(query.this) is not select:
                continue
            outer = _unwrap(container.this)
            projections = list(select.expressions or [])
            if not isinstance(outer, exp.Column) or len(projections) != 1:
                continue
            inner = _unwrap(projections[0])
            if not isinstance(inner, exp.Column):
                continue
            outer_resolved = _resolve_column(outer, parent)
            inner_resolved = _resolve_column(inner, scope)
            if not outer_resolved or not inner_resolved:
                continue
            outer_side, outer_owner = outer_resolved
            inner_side, inner_owner = inner_resolved
            if outer_owner is not parent or inner_owner is not scope:
                continue
            if outer_side["table"] == inner_side["table"] and outer_side.get("schema", "") == inner_side.get("schema", ""):
                continue
            left, right = _canonical(outer_side, inner_side)
            found.setdefault(_key(left, right), (left, right, f"{_display(left)} = {_display(right)}"))
        elif isinstance(container, exp.Exists):
            where = select.args.get("where")
            if where is None:
                continue
            for equality in _equalities(where.this):
                left_node = _unwrap(equality.this)
                right_node = _unwrap(equality.expression)
                if not isinstance(left_node, exp.Column) or not isinstance(right_node, exp.Column):
                    continue
                left_resolved = _resolve_column(left_node, scope)
                right_resolved = _resolve_column(right_node, scope)
                if not left_resolved or not right_resolved:
                    continue
                left, left_owner = left_resolved
                right, right_owner = right_resolved
                # One side belongs to the EXISTS query, the other to the outer query.
                if (left_owner is scope) == (right_owner is scope):
                    continue
                if left_owner is not scope and left_owner is not parent:
                    continue
                if right_owner is not scope and right_owner is not parent:
                    continue
                if left["table"] == right["table"] and left.get("schema", "") == right.get("schema", ""):
                    continue
                one, two = _canonical(left, right)
                found.setdefault(_key(one, two), (one, two, f"{_display(one)} = {_display(two)}"))
    return found


def candidates(rows, datasources=(), include_anonymous: bool = False, limit: int = 500) -> list[dict]:
    """Return candidate column pairs mined from audit records.

    `rows` are parsed audit records from execute_sql / explain_query. `datasources`
    limits the scan to matching datasource keys; an empty sequence scans all.
    `include_anonymous` keeps lines that named no datasource; the server passes
    False because an anonymous line cannot be attributed to any graph.

    Each result has canonical `left` and `right` base-table columns (lower-case,
    optional schema), `hits`, and recent `evidence` entries with the statement
    fingerprint, dialect and exact equality predicate. A pair written in several
    spellings is one result; the count is the number of statements containing it.
    """
    wanted = {str(item).casefold() for item in datasources if item}
    seen: dict[tuple, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("tool") not in ("mcp__db__execute_sql", "mcp__db__explain_query"):
            continue
        owner = row.get("datasource")
        if not isinstance(owner, str) or not owner.strip():
            if not include_anonymous:
                continue
        elif wanted and owner.strip().casefold() not in wanted:
            continue
        sql = row.get("sql")
        if not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_SQL_CHARS:
            continue
        if not _TOKEN.search(sql):
            continue
        statements, dialect = _parse(sql)
        if not statements:
            continue
        digest = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        for tree in statements:
            try:
                pairs = _statement_pairs(tree)
            except Exception:
                continue
            for key, (left, right, predicate) in pairs.items():
                entry = seen.setdefault(key, {"left": left, "right": right, "hits": 0, "evidence": []})
                entry["hits"] += 1
                evidence = {
                    "kind": "audit_sql",
                    "statementSha256": digest,
                    "dialect": dialect,
                    "predicate": predicate,
                    "sql": sql[:4000],
                }
                if not any(
                    old.get("statementSha256") == digest and old.get("predicate") == predicate
                    for old in entry["evidence"]
                ):
                    entry["evidence"].append(evidence)
                    del entry["evidence"][:-EVIDENCE_PER_PAIR]
    ordered = sorted(seen.items(), key=lambda item: (-item[1]["hits"], item[0]))
    return [entry for _, entry in ordered[: max(1, int(limit))]]
