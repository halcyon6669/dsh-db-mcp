"""One SQL statement run against several datasources at once.

The panel and the MCP client both grew the same request: one schema deployed on
several shards, and one question to ask each of them, because the shards really
do hold different rows. Doing that by hand costs one tool call per source and a
merge done in the caller's head, so this module resolves a set of datasources,
runs one statement on each, and returns each source's own answer.

One statement per call. A fan-out is not a distributed query: nothing is
coordinated, so a second statement could only mean "run A everywhere, then B
everywhere", and whether B sees A's write depends on which shard got there first.
That is a plan, not a query, and it is not what anyone asked for.
`engines.statements_of()` already splits a string into statements, so the refusal
costs nothing.

Reads need no ceremony. A statement that changes data does, once it reaches more
than one source: there is no cross-database transaction here, so one shard can
commit what another refuses and no rollback can undo it. Each source still passes
its own gates — the global write switch, that source's `readOnly` flag — but the
caller has to say out loud that it accepts the split, which is why a multi-source
write takes explicit consent.

Sources are always named, never guessed. There is no "every source" mode: a call
that names nothing is refused, because the safe-looking default is the one that
writes to a database nobody meant to touch. Resolution reuses `store.resolve()`
per name, so an id resolves here by exactly the rules it resolves by everywhere
else — and a mistake is reported with the wording a single-source call uses.
"""

from __future__ import annotations

import concurrent.futures
import decimal
import functools
import re
import time
from collections.abc import Callable

import engines
import store
import writes

# How many sources one fan-out may name. A multi-source call opens a connection
# per source; past this many it is a batch job wearing a query's clothes, and the
# caller should split it rather than have one call hold a thread pool open against
# a list whose results nobody could read in one answer.
MAX_FANOUT = 16

# A column's type is a fact about one source, and the merged table keeps the
# shape the sources sent: `numeric(12,2)` arrives as the string `"9.00"` because
# `engines._cell` stringifies `Decimal`, and sqlite sends numbers as numbers. So
# a numeric column can be TEXT on one shard and a number on the next, and sorting
# that column as text puts `"10"` before `"9"`. This recognises a value that is a
# number even though it arrived as text; anything that is not matched stays text,
# including `"0x10"`, `"inf"`, `"nan"`, `"1_0"` and the empty string.
_NUMBER_TEXT = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")


def _as_number(value):
    """`value` as a `decimal.Decimal`, or `None` when it is not a number as text.

    `bool` is excluded on purpose: it is an `int` in Python, and `True` sorting
    between 0 and 2 would order a flag column as though it were a quantity.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, decimal.Decimal)):
        return decimal.Decimal(str(value))
    if isinstance(value, str):
        text = value.strip()
        if _NUMBER_TEXT.match(text):
            try:
                return decimal.Decimal(text)
            except decimal.InvalidOperation:
                return None
    return None



def _store_call(function, *arguments):
    """Call the registry, and let only `DbError` out of this module.

    `store` and `engines` each own an exception type with the same three fields.
    A caller of the fan-out should have one to catch, so the store's is converted
    here rather than leaking a second type through one function. The fields are
    carried over verbatim: the code, the message and the hint are what the panel
    shows, and a rewritten hint would be a worse error than the original.
    """
    try:
        return function(*arguments)
    except store.StoreError as error:
        raise engines.DbError(error.code, error.message, error.hint) from error


def _declared_groups() -> list[str]:
    """The group names the registry declares at the top level, in file order.

    Only used to tell "that group is empty" from "there is no such group": who is
    *in* a group is read from each profile's own `group` field. A name is kept as
    written — the panel's spelling is what a caller copies — and a case-insensitive
    duplicate is dropped rather than offered twice.
    """
    document = _store_call(store.load_registry)
    declared = document.get("groups") if isinstance(document, dict) else None
    names: list[str] = []
    seen: set[str] = set()
    for item in declared if isinstance(declared, list) else ():
        text = str(item or "").strip()
        if not text or text.casefold() in seen:
            continue
        seen.add(text.casefold())
        names.append(text)
    return names


def _resolve_named(named: list[str]) -> list[dict]:
    """Resolve each name, keeping the caller's order and dropping repeats."""
    profiles: list[dict] = []
    seen: set[str] = set()
    for name in named:
        profile = _store_call(store.resolve, name)[0]
        key = str(profile.get("id") or "")
        if key in seen:
            continue
        seen.add(key)
        profiles.append(profile)
    return profiles


def resolve_sources(datasources: list[str] | None = None, group: str | None = None) -> list[dict]:
    """The profiles a fan-out runs against, in a stable order, at most `MAX_FANOUT`.

    `datasources` is an explicit list of ids (or names, resolved exactly as a
    single-source call resolves them) and keeps the order it was given. `group`
    expands to every profile whose own `group` field matches case-insensitively,
    in registry order. When both are passed the list wins without complaint: the
    panel sends one or the other, and a call that sends both meant the list.
    """
    named = [str(item).strip() for item in (datasources or []) if str(item).strip()]

    if named:
        profiles = _resolve_named(named)
    else:
        label = str(group or "").strip()
        if not label:
            raise engines.DbError(
                "user_error",
                "a multi-source run must name its sources",
                'pass datasources: ["id", ...] or group: "name"',
            )
        folded = label.casefold()
        members = [
            source
            for source in _store_call(store.all_sources)
            if str(source.get("group") or "").casefold() == folded
        ]
        if not members:
            known = _declared_groups()
            if folded not in {name.casefold() for name in known}:
                raise engines.DbError(
                    "user_error",
                    f"unknown group: {label}",
                    f"known groups: {', '.join(known)}" if known else "no group is defined yet",
                )
            raise engines.DbError(
                "user_error",
                f"group {label} has no sources",
                "add a source to that group in the Data sources panel",
            )
        profiles = members

    if len(profiles) > MAX_FANOUT:
        raise engines.DbError(
            "user_error",
            f"at most {MAX_FANOUT} sources per call, {len(profiles)} were named",
        )
    return profiles


# How many connections a fan-out holds open at once. A fan-out's whole point is
# concurrency, and `MAX_FANOUT` is already the user's own declaration of how many
# shards they meant to ask: one connection per source. Splitting into waves would
# let a legitimate 16-source call run past the statement deadline the caller set,
# so the failure would look like a broken tool rather than a slow statement.
MAX_PARALLEL = MAX_FANOUT


def _source_card(profile: dict) -> dict:
    """The five facts a caller needs to label this source's answer.

    Deliberately the same shape `server/main.py:_source` builds, so a fan-out
    result and a single-source result label a datasource identically in the panel.
    Copied rather than imported: `main` imports this module, and the panel-facing
    helper must not be the reason a shared library cannot be loaded on its own.
    """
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


def _error_body(error) -> dict:
    """The `{code, message, hint?}` body every per-source failure carries."""
    if isinstance(error, (engines.DbError, store.StoreError, writes.WriteBlocked)):
        body = {"code": error.code, "message": error.message}
        hint = getattr(error, "hint", None)
        if hint:
            body["hint"] = hint
        return body
    # Same fallback `server/main.py:_error` uses, so an unexpected driver fault
    # reads the same way whether it arrived through one source or through a fan-out.
    return {"code": "db_error", "message": f"{type(error).__name__}: {error}"}


def _open(profile: dict, secrets: dict):
    """Open one connection for a profile that is already resolved.

    `server/main.py:_open` resolves a name first; here the fan-out already holds
    the profiles, so only the password lookup and the connect are left.
    """
    password = _store_call(store.password_of, profile, secrets)
    return engines.connect(profile, password)


def _gate(sql: str, profiles: list[dict], confirm_no_transaction: bool) -> tuple[str, bool]:
    """Admit the statement, or refuse it before any connection opens.

    Returns `(statement, changed)`. The one-statement rule and the wording of
    every refusal are `engines.ensure_readable()`'s, so a caller cannot tell which
    of the two paths answered it — a fan-out that named one source behaves exactly
    like that source's own tool.
    """
    kind = profiles[0].get("kind")
    parts = engines.statements_of(sql, kind)
    if not parts:
        raise engines.DbError("user_error", "the statement is empty", "pass one SQL statement")
    if len(parts) > 1:
        raise engines.DbError(
            "user_error",
            f"this call carries {len(parts)} statements; only one runs per call",
            "send the statements one at a time — a batch would apply halfway and cannot be undone here",
        )
    statement = parts[0]
    # One statement, one kind per source: a statement that reads on every named
    # source opens no gate at all, whatever the sources are.
    changed = any(
        not engines.read_only_statement(statement, profile.get("kind")) for profile in profiles
    )
    if not changed:
        return statement, False

    keyword = writes.keyword(statement) or "this"
    if len(profiles) > 1 and not confirm_no_transaction:
        raise engines.DbError(
            "user_error",
            f"a multi-source run has no cross-database transaction; `{keyword}` would land on some shards and not others",
            "each shard commits on its own — pass confirm_no_transaction: true if you accept that, "
            "or run the statement against one datasource",
        )
    if len(profiles) == 1:
        # The single-source path is `ensure_readable()` itself, in its own order.
        # Only the connection-level work is skipped: nothing here touches a socket.
        profile = profiles[0]
        if not engines.allow_write():
            raise engines.DbError(
                "user_error",
                f"writes are disabled for the whole plugin; `{keyword}` statements are refused",
                "turn on the global write switch in the Data sources panel first",
            )
        if profile.get("readOnly"):
            raise engines.DbError(
                "user_error",
                f"datasource {profile.get('id')} is read-only; `{keyword}` statements are refused",
                "uncheck read-only for this source in the Data sources panel to allow writes",
            )
        try:
            writes.check(statement, profile)
        except writes.WriteBlocked as blocked:
            raise engines.DbError("user_error", blocked.message, blocked.hint) from blocked
    return statement, True


def _one(profile: dict, statement: str, secrets: dict, max_rows: int, full_text: bool) -> dict:
    """Run the statement on one source, reporting a failure rather than raising.

    A fan-out is several independent answers to one question: a shard that is
    down, or refuses its half of a write, must not hide the shards that answered.
    `engines.execute_sql` is kept as the executor because it re-applies this
    source's own gates — that is exactly the per-source behaviour wanted here.
    """
    started = time.perf_counter()
    card = {"datasource": _source_card(profile)}
    connection = None
    close = None
    try:
        connection, close = _open(profile, secrets)
        result = engines.execute_sql(profile, connection, statement, max_rows, full_text)
    except Exception as error:  # noqa: BLE001 - reported as this source's answer
        return {**card, "ok": False, "error": _error_body(error)}
    finally:
        if close is not None:
            try:
                close()
            except Exception:  # noqa: BLE001 - a connection that will not close is not the answer
                pass
    answer = {
        **card,
        "ok": True,
        "columns": result["columns"],
        "rows": result["rows"],
        "rowCount": result["rowCount"],
        "truncated": result["truncated"],
        "elapsedMs": int((time.perf_counter() - started) * 1000),
    }
    if "affectedRows" in result:
        answer["affectedRows"] = result["affectedRows"]
    return answer


def _column_lists_agree(answered: list[dict]) -> str | None:
    """Why the successful sources cannot be zipped, or `None` when they can.

    The columns have to agree by position, not just by name: a fan-out answers one
    question, and two sources whose second column means different things would
    produce a table where half the cells are nonsense. The comparison is
    case-insensitive because a shard may spell `Amount` where another spells
    `amount` — that is one schema with different handwriting, not a drift.
    """
    first = answered[0]
    reference = [str(name).casefold() for name in first["columns"]]
    for item in answered[1:]:
        columns = [str(name) for name in item["columns"]]
        if [name.casefold() for name in columns] == reference:
            continue
        # The wording names both sides, so the caller can see which shard drifted
        # instead of only that something did.
        return (
            f"{item['datasource']['id']} returned {', '.join(columns)} "
            f"while {first['datasource']['id']} returned {', '.join(map(str, first['columns']))}"
        )
    return None


def _order_key(order_by: list[str] | None, columns: list[str]) -> Callable[[list, list], int] | None:
    """The comparison `sorted()` should use, or `None` for "leave the order alone".

    Each key is `"column"` or `"-column"`. The column is found case-insensitively
    against the merged columns — the merged list is the first source's columns
    verbatim, so the caller's spelling is a guess about that source, not a fact.
    """
    keys = [str(item).strip() for item in (order_by or []) if str(item).strip()]
    if not keys:
        return None
    folded = {str(name).casefold(): index for index, name in enumerate(columns)}
    plan: list[tuple[int, bool]] = []
    for key in keys:
        descending = key.startswith("-")
        name = key[1:].strip() if descending else key
        index = folded.get(name.casefold())
        if index is None:
            # Refused rather than ignored: a sort the caller asked for and did not
            # get is worse than no answer, because the table looks ordered.
            raise engines.DbError(
                "user_error",
                f"order_by names an unknown column: {name}",
                f"columns are: {', '.join(map(str, columns))}",
            )
        plan.append((index, descending))

    def compare(left: list, right: list) -> int:
        for index, descending in plan:
            one, other = left[index], right[index]
            if one is None or other is None:
                # NULL sorts last in both directions: "no value" is not the
                # smallest value, it is the absence of one, and a reader scanning
                # a descending list still wants the real numbers first.
                if one is None and other is None:
                    continue
                return 1 if one is None else -1
            if one == other:
                continue
            # A pair is compared as numbers only when both sides are numbers:
            # a number beside a word has no numeric order, so it stays text.
            first, second = _as_number(one), _as_number(other)
            if first is not None and second is not None:
                # Numerically equal but differently spelled (`"1.5"` against
                # `"1.50"`) is a tie: it keeps the order the rows were stacked
                # in instead of inventing an order between equal values.
                if first == second:
                    continue
                difference = -1 if first < second else 1
                return -difference if descending else difference
            try:
                difference = -1 if one < other else 1
            except TypeError:
                # Mixed types (`int` against `str`) across shards: compare their
                # text so the sort is total instead of raising on one pair.
                difference = -1 if str(one) < str(other) else 1
            return -difference if descending else difference
        return 0

    return compare


def merge_rows(
    sources: list[dict],
    order_by: list[str] | None = None,
    limit: int = 2000,
) -> tuple[dict | None, str | None]:
    """One table from every source that answered, or why there is no table.

    Returns `(merged, mergeSkipped)`. The rows are concatenated in source order and
    never deduplicated: two shards of one schema legitimately hold different rows,
    and a merge that dropped them would be answering a different question.

    `partial` here is the merged table's own, and it is deliberately wider than
    `run()`'s top-level flag: it means "this table is not the whole answer" — some
    source failed, or a source's own row list was cut at `max_rows`. The top-level
    flag only ever describes a half-applied write.

    `rowSources` is a parallel array of source ids, one per row, because `rows` is
    what every other consumer renders and a row must not grow a column of its own.
    `stackedTotal` is how many rows were stacked before `limit` cut them.
    """
    answered = [item for item in sources if item.get("ok")]
    if not answered:
        return None, "no source answered"

    # `_order_key` runs before the drift check on purpose: drift explains why
    # there is no table, and an unknown column explains what the caller got wrong.
    # Returning the drift first would swallow the typo entirely.
    compare = _order_key(order_by, answered[0]["columns"])
    drift = _column_lists_agree(answered)
    if drift:
        return None, drift

    rows: list[list] = []
    row_sources: list[str] = []
    for item in answered:
        source_id = str(item["datasource"]["id"])
        for row in item["rows"]:
            rows.append(list(row))
            row_sources.append(source_id)
    if compare is not None:
        # Sort by position, not by row: `rows` and `row_sources` are two views of
        # one list, and sorting them separately is how they would come apart.
        order = sorted(
            range(len(rows)),
            key=functools.cmp_to_key(lambda one, other: compare(rows[one], rows[other])),
        )
        rows = [rows[at] for at in order]
        row_sources = [row_sources[at] for at in order]

    stacked_total = len(rows)
    truncated = stacked_total > limit
    if truncated:
        rows = rows[:limit]
        row_sources = row_sources[:limit]

    return {
        "columns": list(answered[0]["columns"]),
        "rows": rows,
        "rowSources": row_sources,
        "rowCount": len(rows),
        "stackedTotal": stacked_total,
        "truncated": truncated,
        "partial": truncated
        or any(item.get("truncated") for item in answered)
        or any(not item.get("ok") for item in sources),
        "order": [str(item).strip() for item in (order_by or []) if str(item).strip()],
    }, None


def run(
    sql: str,
    datasources: list[str] | None = None,
    group: str | None = None,
    max_rows: int = 200,
    full_text: bool = False,
    merge: bool = True,
    order_by: list[str] | None = None,
    confirm_no_transaction: bool = False,
    merge_limit: int = 2000,
) -> dict:
    """Run one statement against every named source, in parallel.

    The statement is admitted once, before any connection opens, so a refusal
    costs no sockets. Then each source gets its own connection and its own answer:
    a source that raises becomes that source's `ok: false` entry instead of
    failing the call, because a half-answered fan-out is still an answer. The call
    only fails when nothing at all came back.

    `merge` asks for one combined table beside the per-source answers, and
    `order_by` sorts it; `merge=False` leaves `merged` empty and `mergeSkipped`
    unset, because nothing was skipped — the caller said not to. `merge_limit` caps
    the combined table, and is a keyword with a default so this module never reads
    a setting of its own: `server/main.py` passes the configured hard cap in.
    """
    started = time.perf_counter()
    profiles = resolve_sources(datasources, group)
    statement, changed = _gate(sql, profiles, confirm_no_transaction)
    # Refused here, beside the other admissions, so it costs no socket: a write
    # answers with a count, so an `order_by` on one is a request nothing can
    # honour — and silently ignoring it would look like a sort that happened.
    if changed and any(str(item).strip() for item in (order_by or [])):
        raise engines.DbError(
            "user_error",
            "order_by has nothing to sort: this statement changes data",
            "drop order_by, or run a statement that returns rows",
        )
    # One secrets read for the whole fan-out: a fan-out naming the same host twice
    # must not read the file twice, and a store error here is still one error.
    secrets = _store_call(store.load_secrets)

    workers = min(len(profiles), MAX_PARALLEL)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_one, profile, statement, secrets, max_rows, full_text) for profile in profiles
        ]
        sources = [future.result() for future in futures]

    failed = [item["datasource"]["id"] for item in sources if not item["ok"]]
    partial = changed and bool(failed)

    # A statement that changes data answers with a count, not a result set, so
    # there is nothing to stack. Said out loud even for one source: a caller that
    # asked for a merge should not have to infer the silence.
    merged: dict | None = None
    merge_skipped: str | None = None
    if merge:
        if changed:
            merge_skipped = "a statement that changes data returns no rows to merge"
        else:
            merged, merge_skipped = merge_rows(sources, order_by, merge_limit)

    answer = {
        "ok": True,
        "sql": statement,
        "sources": sources,
        "failed": failed,
        "changed": changed,
        "partial": partial,
        "merged": merged,
        "mergeSkipped": merge_skipped,
        "elapsedMs": int((time.perf_counter() - started) * 1000),
    }
    if len(failed) == len(sources):
        # Nothing answered, so there is no fan-out to report — only why not. One
        # named source is that source's own call, so its error body is the body:
        # prefixing it would make the same failure read differently depending on
        # which tool ran it. The copy, not the card's dict, because the card is
        # rendered from this same answer and one object in two fields is one edit
        # away from the error rewriting a source that did not change.
        if len(sources) == 1:
            return {**answer, "ok": False, "error": dict(sources[0]["error"])}
        first = sources[0]["error"]
        detail = "; ".join(
            f"{item['datasource']['id']}: {item['error']['message']}" for item in sources
        )
        return {
            **answer,
            "ok": False,
            "mergeSkipped": "no source answered",
            "error": {
                "code": first["code"],
                "message": f"no source answered: {detail}",
                **({"hint": first["hint"]} if "hint" in first else {}),
            },
        }
    return answer
