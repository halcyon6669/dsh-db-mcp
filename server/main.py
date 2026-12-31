"""db-mcp: the MCP server that lets the agent read the databases registered in
the dsh-db-mcp plugin panel.

Run over stdio (the plugin Host half spawns it):

    python main.py

Every tool re-reads `datasources.json` and `secrets.json`, so sources added or
edited in the panel are visible without a restart. Tools never return passwords.
"""

from __future__ import annotations

import functools
import inspect
import json
import os
import sys
import time
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP

import aggregate
import audit
import engines
import writes
import store

DEFAULT_MAX_ROWS = int(os.environ.get("DB_MCP_MAX_ROWS") or 200)
HARD_MAX_ROWS = int(os.environ.get("DB_MCP_MAX_ROWS_HARD") or 2000)
# A table listing is a menu, not a result set: `list_tables` answers with names
# and types, so the same row cap that bounds a query is far too small for a
# catalogue that legitimately holds a few thousand tables. The panel asks for
# `limit` only when it needs the whole list, and this is the ceiling it hits.
TABLE_LIST_DEFAULT = 500
TABLE_LIST_MAX = int(os.environ.get("DB_MCP_MAX_TABLES") or 5000)

USAGE = """usage: main.py [--stdio | --http | --sse] [--host HOST] [--port PORT] [--path PATH]

  --stdio     speak MCP over stdin/stdout (default; what the DSH plugin spawns)
  --http      serve streamable HTTP at --path (for VS Code, Cursor, Codex, Claude)
  --sse       serve the older SSE transport at /sse
  --host      interface to bind for --http/--sse (default 127.0.0.1)
  --port      port to bind for --http/--sse (default 8000)
  --path      streamable-HTTP path (default /dsh-db-mcp)

The same registry is read in every mode, so an HTTP client sees exactly the
data sources the panel manages. DB_MCP_TRANSPORT, DB_MCP_HOST, DB_MCP_PORT and
DB_MCP_PATH set the same four options through the environment.
"""

TRANSPORTS = {"stdio", "sse", "streamable-http"}
DEFAULT_PATH = "/dsh-db-mcp"

# Who may bypass the connect retry window. The panel's Test button is a person
# asking *now*, so it must not be answered from a window an earlier automatic
# attempt left behind. Nothing on the wire can distinguish that press from an
# agent's call: both arrive as `test_connection` with `manual`, and the schema
# has to keep advertising the argument because the panel sends it. The only
# place the difference is real is *who started this process*. The Host sets
# this variable for the stdio child it spawns itself, which is the child the
# panel's Test button talks to; the HTTP child and an outside client's stdio
# entry never carry it, so `manual` from them changes nothing.
HOST_STDIO_MARKER = "DB_MCP_HOST_STDIO"


def _transport_args(argv: list[str]) -> dict:
    """Parse the transport flags without pulling in argparse at import time."""
    options = {
        "transport": (os.environ.get("DB_MCP_TRANSPORT") or "stdio").strip() or "stdio",
        "host": os.environ.get("DB_MCP_HOST") or "127.0.0.1",
        "port": os.environ.get("DB_MCP_PORT") or "8000",
        "path": os.environ.get("DB_MCP_PATH") or DEFAULT_PATH,
        "help": False,
    }
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("--help", "-h"):
            options["help"] = True
            index += 1
        elif arg == "--stdio":
            options["transport"] = "stdio"
            index += 1
        elif arg in ("--http", "--streamable-http"):
            options["transport"] = "streamable-http"
            index += 1
        elif arg == "--sse":
            options["transport"] = "sse"
            index += 1
        elif arg in ("--transport", "--host", "--port", "--path"):
            if index + 1 >= len(argv):
                raise SystemExit(f"{arg} needs a value\n{USAGE}")
            options[arg[2:]] = argv[index + 1]
            index += 2
        elif arg.startswith("--transport=") or arg.startswith("--host=") or arg.startswith("--port=") or arg.startswith("--path="):
            name, _, value = arg[2:].partition("=")
            options[name] = value
            index += 1
        else:
            raise SystemExit(f"unknown argument: {arg}\n{USAGE}")
    normalised = options["transport"].strip().lower()
    if normalised == "http":
        normalised = "streamable-http"
    if normalised not in TRANSPORTS:
        raise SystemExit(f"unknown transport: {options['transport']}\n{USAGE}")
    options["transport"] = normalised
    try:
        port = int(options["port"])
    except (TypeError, ValueError):
        raise SystemExit(f"port must be a number, got {options['port']!r}\n{USAGE}")
    if not 1 <= port <= 65535:
        raise SystemExit(f"port must be between 1 and 65535, got {port}\n{USAGE}")
    options["port"] = port
    options["host"] = str(options["host"]).strip() or "127.0.0.1"
    path = str(options["path"]).strip() or DEFAULT_PATH
    if not path.startswith("/"):
        path = "/" + path
    options["path"] = path
    return options


ARGS = _transport_args(sys.argv[1:])

mcp = FastMCP(
    "db-mcp",
    instructions=(
        "Work with the databases the user registered in the DSH Data sources panel. "
        "Start with list_datasources, then list_tables, describe_table and finally "
        "execute_sql. execute_sql runs any single statement: SELECT and EXPLAIN when "
        "the source is read-only, INSERT/UPDATE/DELETE/DDL only when writes are "
        "enabled. Prefer these tools over guessing table names. describe_table reports "
        "indexes and keys the engine declares; check them before writing a join."
    ),
    host=ARGS["host"],
    port=ARGS["port"],
    streamable_http_path=ARGS["path"],
)


def manual_probe_allowed() -> bool:
    """Whether this process was started by the Host for the panel's own use.

    The retry window exists so a burst of automatic attempts does not each wait
    out the same connect deadline; a person pressing Test should always get a
    real attempt. `manual` on the wire cannot express that difference — an agent
    or any outside client can send it too — so the answer comes from how this
    process was started: only the Host's own stdio child carries the marker, and
    only over stdio. The HTTP endpoint is a listening port by definition, and an
    outside client's stdio entry is spawned from a config file we do not control.
    """
    if ARGS["transport"] != "stdio":
        return False
    return (os.environ.get(HOST_STDIO_MARKER) or "").strip() == "1"


# `limits` holds two numbers, and each tool owns exactly one of them: the panel
# labels them "rows per sample" and "rows per query". Reading only `maxRows` for
# both made the panel's sample number decorative — a `sample_rows` with no
# argument answered 20 no matter what the panel said.
ROW_DEFAULTS = {"sampleRows": 20, "maxRows": DEFAULT_MAX_ROWS}


def _row_default(key: str = "maxRows") -> int:
    """The default row cap for one setting, re-read per call.

    The panel writes `limits.<key>` into `settings.json`, and a process that an
    outside client started cannot be restarted by us — so the number is read here
    rather than captured when the interpreter came up.
    """
    limits = store.load_settings().get("limits")
    if isinstance(limits, dict):
        value = limits.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return min(value, HARD_MAX_ROWS)
    return ROW_DEFAULTS.get(key, DEFAULT_MAX_ROWS)


def _clamp_rows(limit: Optional[int], key: str = "maxRows") -> int:
    """Bound a caller's row count, falling back to the panel's number for `key`.

    An explicit number is the caller's own choice up to `HARD_MAX_ROWS`; only the
    unnamed case takes the panel's setting. That separation is what keeps a model
    able to ask for more rows while a bare call still obeys the panel.
    """
    default = _row_default(key)
    try:
        value = int(limit) if limit is not None else default
    except (TypeError, ValueError):
        value = default
    if value <= 0:
        value = default
    return min(value, HARD_MAX_ROWS)


def _table_limit(limit: Optional[int]) -> int:
    """Bound how many tables one listing carries.

    Unlike `_clamp_rows` this does not read the panel's row settings: a row cap
    of 200 would cut a 714-table catalogue down to its first schema, and the
    structure view has no reason to obey a query cap. `TABLE_LIST_MAX` is the
    only ceiling, and it is high enough that "the whole catalogue" fits.
    """
    try:
        value = int(limit) if limit is not None else TABLE_LIST_DEFAULT
    except (TypeError, ValueError):
        value = TABLE_LIST_DEFAULT
    if value <= 0:
        value = TABLE_LIST_DEFAULT
    return min(value, TABLE_LIST_MAX)


def _error(error: Exception) -> dict:
    if isinstance(error, (engines.DbError, store.StoreError, writes.WriteBlocked)):
        payload = {"ok": False, "error": {"code": error.code, "message": error.message}}
        if error.hint:
            payload["error"]["hint"] = error.hint
        schemas = getattr(error, "schemas", None)
        if schemas:
            # Top level on purpose: the panel reads `schemas` beside `error`, the
            # same shape the Host's own `needs_schema` answer uses.
            payload["schemas"] = [str(name) for name in schemas]
        return payload
    # A driver exception that reached this far is almost always about the SQL
    # itself (a syntax error, a missing table) rather than about the plugin's own
    # machinery, so it is a `db_error`. `infra_error` is reserved for the cases
    # that really are ours — see `engines` where the driver is imported and the
    # connection is opened.
    return {
        "ok": False,
        "error": {"code": "db_error", "message": f"{type(error).__name__}: {error}"},
    }


def _open(datasource: Optional[str]):
    profile, secrets = store.resolve(datasource)
    password = store.password_of(profile, secrets)
    return profile, engines.connect(profile, password)


def _source(profile: dict) -> dict:
    config = profile.get("config") or {}
    kind = profile.get("kind")
    if kind == "sqlite":
        target = config.get("file") or ""
    elif kind == "oracle":
        target = f"{config.get('host')}:{config.get('port') or 1521}/{config.get('serviceName') or config.get('sid') or ''}"
    elif kind in ("gauss", "mysql", "postgres") and isinstance(config.get("hosts"), list) and len(config["hosts"]) > 1:
        default_port = config.get("port") or (5432 if kind in ("gauss", "postgres") else 3306)
        nodes = ",".join(str(node.get("host")) for node in config["hosts"] if isinstance(node, dict))
        target = f"{nodes}:{default_port}/{config.get('database') or ''}"
    else:
        target = f"{config.get('host')}:{config.get('port') or ''}/{config.get('database') or ''}"
    return {
        "id": profile.get("id"),
        "name": profile.get("name"),
        "kind": kind,
        "readOnly": bool(profile.get("readOnly")),
        "target": target,
    }


def _remember_catalog(profile: dict, tables=(), columns=()) -> None:
    """Fold metadata just read into the local catalog cache, without querying data.

    `list_tables` contributes table names and `describe_table` contributes typed
    columns. Each call merges into what is already cached, so browsing through
    the panel builds a usable directory over time, and only the tables this call
    actually looked at get a fresh read time — a filtered listing cannot make the
    rest look new.

    Every table is keyed by its schema as well as its name: ``sales.orders`` and
    ``archive.orders`` are different tables, and a cache that stored both as
    ``orders`` let the second describe overwrite the first. Callers hand over the
    schema the engine reported beside the name — ``(schema, table)`` and
    ``(schema, table, column, type)`` — and a caller that only has a bare name
    still works. SQLite keeps plain names (see ``store.catalog_key``).

    The write is best-effort: a broken cache must not turn a successful metadata
    read into an error. It is not silent, though: a failed write is counted and
    the last reason kept, so the diagnostics page can explain why previews keep
    saying "not checked".
    """
    touched: list = []
    payload: dict | None = None
    schema = store.catalog_schema(profile)
    try:
        # Read, merge and write under one lock: two describe_table calls running
        # on different worker threads would otherwise each load the cache, each
        # merge their own table, and the second write would drop the first.
        # `document_lock` is reentrant, so save_catalog may take it again.
        with store.document_lock(store.catalog_path(profile, schema)):
            catalog = store.load_catalog(profile, schema) or {"tables": {}}
            known = catalog.get("tables")
            if not isinstance(known, dict):
                known = {}
                catalog["tables"] = known
            kind = profile.get("kind")

            def keyed(owner, name) -> str:
                return store.catalog_key(owner if isinstance(owner, str) else None, str(name), kind=kind)

            typed: dict[str, dict] = {}
            for item in tables or ():
                if isinstance(item, (tuple, list)) and not isinstance(item, str):
                    owner = item[0] if len(item) > 0 else None
                    name = item[1] if len(item) > 1 else None
                else:
                    owner, name = None, item
                key = keyed(owner, "" if name is None else name)
                if not key:
                    continue
                entry = known.setdefault(key, {})
                if not isinstance(entry, dict):
                    entry = {}
                    known[key] = entry
                entry.setdefault("columns", {})
                touched.append(key)
            for item in columns or ():
                if isinstance(item, (tuple, list)) and not isinstance(item, str) and len(item) >= 4:
                    owner, table, column, type_name = item[0], item[1], item[2], item[3]
                else:
                    owner = None
                    table, column, type_name = item
                table_key = keyed(owner, "" if table is None else table)
                if not table_key:
                    continue
                entry = known.setdefault(table_key, {})
                if not isinstance(entry, dict):
                    entry = {}
                    known[table_key] = entry
                cols = entry.get("columns")
                if not isinstance(cols, dict):
                    cols = {}
                    entry["columns"] = cols
                key = str(column)
                # A union from foreign keys has no type; never let it erase a type
                # a describe_table call already recorded for the same column.
                if key not in cols or cols[key] is None or type_name is not None:
                    cols[key] = type_name
                typed.setdefault(table_key, {})[key] = cols[key]
            payload = typed
            # `read` names exactly what this call saw, so save_catalog restamps
            # those tables and leaves every other table's read time alone.
            read = [(name, payload.get(name) if payload else None) for name in touched]
            for table, columns_seen in (payload or {}).items():
                if all(name != table for name in touched):
                    read.append((table, columns_seen))
            store.save_catalog(profile, catalog, schema=schema, read=read)
    except Exception as error:  # noqa: BLE001 - the cache is an aid, never the answer
        store.note_catalog_failure(f"{type(error).__name__}: {error}")
        return
    store.note_catalog_success()


def _inline_profile(kind: str, config: Any, read_only: Optional[bool]) -> dict:
    if not isinstance(config, dict):
        raise store.StoreError("user_error", "inline test needs a config object", "pass kind plus config")
    if kind not in ("sqlite", "postgres", "gauss", "mysql", "oracle"):
        raise store.StoreError("user_error", f"unsupported datasource kind: {kind}")
    return {
        "id": None,
        "name": "inline test",
        "kind": kind,
        "config": config,
        "readOnly": True if read_only is None else bool(read_only),
        "tags": [],
    }


def _audited(fn):
    """Record one audit line per call, when this process owns the log.

    Every tool goes through here, and whoever started this process decides
    whether the log is ours: the Host sets `DB_MCP_AUDIT=1` for the process it
    starts for an outside client, and leaves it unset for its own stdio child,
    whose calls the Host records itself. One call is logged once, by whoever owns
    it — `audit.record` is a no-op when this process does not.

    The same wrapper refreshes the switches that live in `settings.json`, so a
    change made in the panel is in force on the next call rather than at the next
    restart this process may never get.

    `functools.wraps` keeps the signature FastMCP reads for the tool schema.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        started = time.time()
        engines.apply_settings()
        # FastMCP calls tools by keyword, but a direct call in the tests may not:
        # zip the extra positional ones back onto the parameter names so the
        # recorded line always carries `datasource`, `sql` and `table`.
        call = dict(kwargs)
        names = list(inspect.signature(fn).parameters)
        for index, value in enumerate(args):
            if index < len(names):
                call.setdefault(names[index], value)
        outcome = None
        failure = None
        try:
            outcome = fn(*args, **kwargs)
            return outcome
        except BaseException as error:  # noqa: BLE001 - re-raised, but logged first
            failure = error
            raise
        finally:
            audit.record(fn.__name__, call, started, outcome, failure)

    return wrapper


@mcp.tool()
@_audited
def test_connection(
    datasource: Optional[str] = None,
    kind: Optional[str] = None,
    config: Optional[dict] = None,
    password: Optional[str] = None,
    read_only: Optional[bool] = None,
    manual: Optional[bool] = None,
) -> dict:
    """Log in to a database and run one trivial query, without returning data.

    Use a stored `datasource` id, or pass `kind` plus `config` (and optionally
    `password`, `read_only`) to test a connection that has not been saved yet.
    Returns the server banner, the connected user, the database/schema and how
    long the login took.

    `manual` is set by the panel's Test button: it clears the retry window a
    previous timeout left on that datasource, so an explicit press always gets a
    real attempt. Without it the window still answers immediately, which is what
    keeps a burst of automatic attempts from each waiting out the same deadline.

    Only the Host's own stdio child — the one the panel talks to — honours it.
    Over HTTP, or from a client that spawned this process from its own config,
    `manual` is accepted and ignored, so no outside caller can decide to skip the
    window.
    """
    try:
        if kind and config is not None:
            profile = _inline_profile(kind, config, read_only)
            secret = password
        else:
            profile, secrets = store.resolve(datasource)
            secret = password if password is not None else store.password_of(profile, secrets)
        result = engines.probe(profile, secret, manual=manual is True and manual_probe_allowed())
        return {**result, "datasource": _source(profile)}
    except Exception as error:  # noqa: BLE001 - reported as structured data
        payload = _error(error)
        payload["latencyMs"] = 0
        return payload


@mcp.tool()
@_audited
def list_datasources() -> dict:
    """List the database connections the user registered in DSH.

    Call this first. Use the returned `id` as the `datasource` argument of the
    other tools. There is no default source: with one configured you may omit
    `datasource`, with several you must name it.

    Each source also carries its `group` — the name it was filed under in the
    Data sources panel, or `""` when it has none. That is the value
    `execute_sql_many` accepts to run one statement across the whole group.
    """
    try:
        sources = store.all_sources()
        return {
            "ok": True,
            # The group is added here, not in `_source()`: every other tool
            # answers with the same source card it always has.
            "datasources": [
                {**_source(source), "group": source.get("group") or ""} for source in sources
            ],
            "count": len(sources),
        }
    except Exception as error:  # noqa: BLE001 - reported as structured data
        return _error(error)


@mcp.tool()
@_audited
def list_tables(
    datasource: Optional[str] = None,
    schema: Optional[str] = None,
    limit: Optional[int] = None,
) -> dict:
    """List the tables and views of one datasource.

    `datasource` is an id from list_datasources; when only one source is
    configured it may be omitted. `schema` narrows the listing when the engine
    has several schemas.

    The engine's own schemas (`pg_catalog`, `dbe_perf`, `mysql`, …) are listed
    along with the user's tables: on a server like openGauss they can outnumber
    them several times over, so read `schemas` — which always names every schema
    in the catalogue — and pass `schema` to narrow the listing when you only want
    one.

    `limit` caps how many table entries come back (default 500). `total` is the
    real count and `truncated` says the cap was hit; `schemas` always covers the
    whole catalogue, so a schema whose tables fell past the cap is still named.
    """
    try:
        profile, (connection, close) = _open(datasource)
        try:
            result = engines.list_tables(profile, connection, schema, limit=_table_limit(limit))
        finally:
            close()
        _remember_catalog(profile, tables=[
            (t.get("schema"), t.get("name")) for t in (result.get("tables") or []) if isinstance(t, dict)
        ])
        return {"ok": True, "datasource": _source(profile), **result}
    except Exception as error:  # noqa: BLE001
        return _error(error)


@mcp.tool()
@_audited
def describe_table(table: str, datasource: Optional[str] = None, schema: Optional[str] = None) -> dict:
    """Describe one table: columns, types, nullability, defaults and primary key.

    Also reports `indexes` (name, columns, whether unique), `comment` and the
    per-column `comment`, and `rowEstimate` — the planner's row count, not a
    `count(*)`. Any of those the engine or the permissions cannot answer comes
    back as `[]` or `null`; the describe call still succeeds. Call this before
    writing SQL so the column names are exact.

    `schema` names the one to read. A source pointed at a whole server can hold
    the same table name twice — `sales.customer` next to `archive.customer` — so a
    call that names neither a schema nor a source pinned to one is answered from
    the catalogue when exactly one schema holds the name, and refused with both
    candidates otherwise. Ask which one the caller means rather than picking.
    """
    try:
        profile, (connection, close) = _open(datasource)
        try:
            result = engines.describe_table(profile, connection, table, schema)
        finally:
            close()
        _remember_catalog(profile, columns=[
            (result.get("schema"), result.get("table"), c.get("name"), c.get("type"))
            for c in (result.get("columns") or []) if isinstance(c, dict)
        ])
        return {"ok": True, "datasource": _source(profile), **result}
    except Exception as error:  # noqa: BLE001
        return _error(error)


@mcp.tool()
@_audited
def sample_rows(
    table: str,
    datasource: Optional[str] = None,
    limit: Optional[int] = None,
    schema: Optional[str] = None,
) -> dict:
    """Return a few rows from one table, to see what the data looks like.

    `limit` defaults to the panel's "rows per sample" setting (`limits.sampleRows`,
    20 out of the box). Naming a number overrides it up to `DB_MCP_MAX_ROWS_HARD`.

    `schema` names the one to read; an ambiguous table name is refused with the
    candidates rather than sampled from whichever schema `search_path` happens to
    hold (see describe_table for the rule).
    """
    try:
        rows = _clamp_rows(limit, "sampleRows")
        profile, (connection, close) = _open(datasource)
        try:
            result = engines.sample_rows(profile, connection, table, rows, schema)
        finally:
            close()
        return {"ok": True, "datasource": _source(profile), **result}
    except Exception as error:  # noqa: BLE001
        return _error(error)


@mcp.tool()
@_audited
def execute_sql(
    sql: str,
    datasource: Optional[str] = None,
    max_rows: Optional[int] = None,
    full_text: Optional[bool] = None,
) -> dict:
    """Execute one SQL statement — a query or, when writes are enabled, a change.

    Read-only datasources accept SELECT/WITH/SHOW/EXPLAIN statements only; every
    other statement is refused before it reaches the database. Results are capped by
    `max_rows` (default 200) and `truncated` says whether more rows existed. Writes
    (INSERT/UPDATE/DELETE/DDL) are committed and report `affectedRows` instead of a
    result set. One statement per call: no scripts, no `;`-separated batches.

    Long text cells are summarised so a wide table cannot flood the context; pass
    `full_text: true` when the whole value matters (for example before writing it
    somewhere else). The setting in the panel decides the default.
    """
    try:
        limit = _clamp_rows(max_rows)
        profile, (connection, close) = _open(datasource)
        try:
            result = engines.execute_sql(profile, connection, sql, limit, bool(full_text))
        finally:
            close()
        return {"ok": True, "datasource": _source(profile), **result}
    except Exception as error:  # noqa: BLE001
        return _error(error)


@mcp.tool()
@_audited
def execute_sql_many(
    sql: str,
    datasources: Optional[list[str]] = None,
    group: Optional[str] = None,
    max_rows: Optional[int] = None,
    full_text: Optional[bool] = None,
    merge: Optional[bool] = None,
    order_by: Optional[list[str]] = None,
    confirm_no_transaction: Optional[bool] = None,
) -> dict:
    """Run one SQL statement against several sources, in parallel.

    This is `execute_sql` for a fan-out: the same statement on every source you
    name, one connection each, all at once. Name them with `datasources` (ids
    from list_datasources) or with `group`, and `list_datasources` shows each
    source's `group`. There is no "all sources" mode: a call that names nothing
    is refused, and so is one naming more than 16.

    Every source answers for itself. One that fails appears in `sources[]` with
    `ok: false` and its own error and is listed in `failed[]`, while the call as
    a whole stays `ok`. Only when nothing at all answered is `ok` false.

    A statement that only reads is fine on any number of sources. A statement
    that changes data is allowed on one source under that source's own switches
    (the global write switch, its `readOnly` flag, `allowDdl`), and across
    several **only** with `confirm_no_transaction: true` — there is no
    cross-database transaction, so a fan-out write can half-succeed and cannot be
    rolled back. Ask the user before setting it, and check `partial`: it is true
    when such a run left some sources changed and others failed.

    `max_rows` caps the rows each source returns, not the total, and falls back
    to the panel's `maxRows` setting, itself capped at the hard limit.

    `merge` (on unless you pass false) adds one combined table in `merged`,
    stacking only the sources whose columns line up; `order_by` sorts it, with
    `"col"` ascending and `"-col"` descending, NULLs last. A column that does not
    exist in the merged table is a user_error naming the ones that do. When the
    sources cannot be stacked, or the statement returns counts rather than rows,
    `mergeSkipped` says why instead. `merged.partial` is the table's own flag and
    means it is not the whole answer: a source failed, or one was cut at
    `max_rows` — rows are stacked in source order and never deduplicated.

    This is a fan-out, not a distributed query. Each source runs the whole
    statement on its own, so a `LIMIT` inside it applies per source and
    `count(*)` comes back as one count per source: a merged table of counts is a
    table of counts, not a total. Aggregate in SQL where a single source can
    answer, or add the numbers up yourself.

    One statement per call, exactly as execute_sql: no scripts, no batches.
    """
    try:
        limit = _clamp_rows(max_rows)
        result = aggregate.run(
            sql,
            datasources=datasources,
            group=group,
            max_rows=limit,
            full_text=bool(full_text),
            merge=True if merge is None else bool(merge),
            order_by=order_by,
            confirm_no_transaction=bool(confirm_no_transaction),
            merge_limit=HARD_MAX_ROWS,
        )
        return result
    except Exception as error:  # noqa: BLE001
        return _error(error)


@mcp.tool()
@_audited
def explain_query(sql: str, datasource: Optional[str] = None) -> dict:
    """Show the query plan of one statement, without running it.

    One statement per call, the same as execute_sql.
    """
    try:
        profile, (connection, close) = _open(datasource)
        try:
            result = engines.explain_query(profile, connection, sql)
        finally:
            close()
        return {"ok": True, "datasource": _source(profile), **result}
    except Exception as error:  # noqa: BLE001
        return _error(error)


@mcp.tool()
@_audited
def get_ddl(table: str, datasource: Optional[str] = None, schema: Optional[str] = None) -> dict:
    """Show the CREATE TABLE statement of one table.

    SQLite returns the statement recorded at creation time; PostgreSQL, MySQL
    and Oracle have theirs rebuilt from the column metadata.

    The statement is qualified with the schema the table was found in, so an
    ambiguous name is refused with the candidates rather than described from the
    wrong one (see describe_table for the rule).
    """
    try:
        profile, (connection, close) = _open(datasource)
        try:
            result = engines.table_ddl(profile, connection, table, schema)
        finally:
            close()
        return {"ok": True, "datasource": _source(profile), **result}
    except Exception as error:  # noqa: BLE001
        return _error(error)


def _offload_blocking_tools() -> int:
    """Run every synchronous tool on a worker thread instead of the event loop.

    FastMCP awaits an async tool but calls a synchronous one directly
    (`func_metadata.call_fn_with_arg_validation`), so a plain `def` tool blocks
    the whole server for as long as it runs. That is fine when the work is
    microseconds; it is not fine here, where one `list_tables` against an
    unreachable host sits in a driver for the full connect deadline. Measured
    before this change: a `list_datasources` issued 300ms after a slow
    `list_tables` still took 10.2s, because it was queued behind it on the one
    thread that serves every tool.

    The tools stay synchronous functions — they call blocking drivers, which is
    what a thread is for. This just swaps the callable FastMCP invokes for an
    async one that hands the real function to a worker thread, so the event loop
    stays free to accept and answer the next request. The tool's schema, name and
    description are untouched: `fn_metadata` is built once at registration and is
    not consulted for the callable itself.
    """
    manager = getattr(mcp, "_tool_manager", None)
    if manager is None:  # pragma: no cover - a FastMCP without a tool manager
        return 0
    try:
        import anyio.to_thread
    except ImportError:  # pragma: no cover - mcp depends on anyio, but never fail here
        return 0
    swapped = 0
    for tool in manager.list_tools():
        if getattr(tool, "is_async", False):
            continue
        function = tool.fn

        async def _offloaded(*args, _fn=function, **kwargs):
            return await anyio.to_thread.run_sync(functools.partial(_fn, *args, **kwargs))

        functools.update_wrapper(_offloaded, function)
        tool.fn = _offloaded
        tool.is_async = True
        swapped += 1
    return swapped


def main() -> None:
    args = _transport_args(sys.argv[1:])
    if args["help"]:
        print(USAGE)
        return
    _offload_blocking_tools()
    mcp.run(transport=args["transport"])


if __name__ == "__main__":
    main()
