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

import engines
import store

# How many sources one fan-out may name. A multi-source call opens a connection
# per source; past this many it is a batch job wearing a query's clothes, and the
# caller should split it rather than have one call hold a thread pool open against
# a list whose results nobody could read in one answer.
MAX_FANOUT = 16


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
