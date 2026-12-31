"""Share a relation graph as a bundle.

A bundle is a file somebody chose to hand to somebody else. It is *not* a
database backup: it carries the joins we believe exist, but no connection
details, no credentials and no local trust. Trust is earned in the reader's own
graph, one confirmation at a time.

Two rules shape this module:

* ``import_bundle`` is pure. It computes what *would* change and hands the new
  documents back; it never touches disk. The panel previews those numbers, and
  only ``apply_import`` writes — atomically, so a failure leaves both files as
  they were.
* Nothing in a bundle is trusted as identity. A join's id is recomputed from
  its endpoints with the local ``relations.edge_id``. The whole-bundle
  fingerprint is only a hint that the two sides are looking at the same joins.
* Trust is never inherited. A bundle carries endpoints, conditions, notes and
  the sender's evidence, never approvals, verification results or runtime
  measurements. Every arriving join starts as a ``candidate``; only this
  server's checks and this user's explicit approval can move it forward.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import uuid
from pathlib import Path

import engines
import relations
import store

SCHEMA_VERSION = 1
KIND = "db-mcp-bundle"

# Bounds are constants so there is one number to test and one to change.
MAX_EDGES = relations.EDGE_LIMIT          # 500 joins is already a big graph
MAX_STRING = 2000                         # a note, condition or name
MAX_PACKAGE_BYTES = 5 * 1024 * 1024       # five megabytes of text is plenty


def _now() -> str:
    return relations._now()


def bundle_fingerprint(edges) -> str:
    """A hint of "is this the same set of tables?", not an identity.

    Every endpoint is a ``table.column`` pair; the set of them, case-folded and
    sorted, is hashed. Two bundles describing the same joins from opposite
    directions get the same fingerprint. A forged per-edge fingerprint cannot
    influence it because the ids are not read at all.
    """
    points = set()
    for edge in edges or []:
        try:
            frm = edge["from"]
            to = edge["to"]
            points.add(f"{frm['table']}.{frm['column']}".casefold())
            points.add(f"{to['table']}.{to['column']}".casefold())
        except (KeyError, TypeError):
            continue
    seed = "->".join(sorted(points))
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def _wire_edge(edge: dict) -> dict:
    """The shareable part of an edge: endpoints, condition, note, places, evidence.

    Deliberately absent: status, verification, approval, stats, history and
    source. Those are local decisions and never cross a trust boundary.
    """
    return {
        "from": dict(edge.get("from") or {}),
        "to": dict(edge.get("to") or {}),
        "condition": edge.get("condition"),
        "note": edge.get("note"),
        "places": list(edge.get("places") or []),
        "evidence": copy.deepcopy(relations._evidence_items(edge.get("evidence"))),
    }


def export_bundle(relations_doc: dict | None, datasource: str | None = None) -> dict:
    """Build a portable bundle from the on-disk graph document.

    Pure: the document is not changed. A missing document exports as empty.
    """
    edges = [_wire_edge(edge) for edge in (relations_doc or {}).get("edges", []) if isinstance(edge, dict)]
    return {
        "schemaVersion": SCHEMA_VERSION,
        "kind": KIND,
        "datasource": datasource or (relations_doc or {}).get("datasource"),
        "edges": edges,
        "fingerprint": bundle_fingerprint(edges),
    }


def _check_strings(value, path: str = "$") -> None:
    """Reject an over-long string anywhere in a bundle, keys included."""
    if isinstance(value, str):
        if len(value) > MAX_STRING:
            raise store.StoreError(
                "user_error",
                f"{path} is too long",
                f"keep it under {MAX_STRING} characters",
            )
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_strings(key, path)
            _check_strings(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_strings(item, f"{path}[{index}]")


def import_bundle(
    profile: dict,
    payload: dict,
    relations_doc: dict | None = None,
    expected_revision: str | None = None,
) -> dict:
    """Calculate an import without writing anything.

    ``relations_doc`` lets a caller preview against a document it already holds
    (for instance a previous preview). When it is omitted the current file is
    read, but never changed. No connection is opened and no data is queried.
    Shared edges always arrive as candidates: sender status, approvals,
    verification and measurements are ignored. The returned document is what
    ``apply_import`` will write.
    """
    if not isinstance(payload, dict):
        raise store.StoreError("user_error", "a bundle must be an object", "export one from the sharing page and paste it as-is")
    if payload.get("schemaVersion") != SCHEMA_VERSION:
        raise store.StoreError(
            "user_error",
            f"unknown bundle schemaVersion {payload.get('schemaVersion')!r}",
            f"this plugin reads bundles of version {SCHEMA_VERSION}",
        )
    try:
        size = len(json.dumps(payload, ensure_ascii=False))
    except (TypeError, ValueError):
        size = MAX_PACKAGE_BYTES + 1
    if size > MAX_PACKAGE_BYTES:
        raise store.StoreError(
            "user_error",
            "the bundle is too large",
            f"keep it under {MAX_PACKAGE_BYTES} bytes",
        )
    raw_edges = payload.get("edges")
    if not isinstance(raw_edges, list):
        raise store.StoreError("user_error", "a bundle needs an edges array", "export one from the sharing page")
    if len(raw_edges) > MAX_EDGES:
        raise store.StoreError("user_error", f"the bundle has more than {MAX_EDGES} edges", "split it into smaller bundles")
    _check_strings(payload)

    current_rel = copy.deepcopy(relations_doc) if relations_doc is not None else copy.deepcopy(relations.load(profile))
    current_rel["schemaVersion"] = relations.SCHEMA_VERSION

    # A revision is a fingerprint of what the preview actually looked at. If the
    # caller re-imports with a stale one, it must recompute against the latest
    # files instead of committing a plan made over documents that changed.
    revision = _revision(current_rel)
    stale_preview = bool(expected_revision) and str(expected_revision) != revision

    import_id = "i_" + uuid.uuid4().hex[:10]
    by_id = {edge.get("id"): edge for edge in current_rel.get("edges", [])}
    imported = 0
    updated = 0
    skipped = 0
    conflicts: list[dict] = []
    unknown: list[str] = []

    for wire in raw_edges:
        if not isinstance(wire, dict):
            unknown.append("an edge was not an object")
            continue
        try:
            source = wire.get("from") or {}
            target = wire.get("to") or {}
            frm = relations._endpoint(source.get("table"), source.get("column"), "from", source.get("schema"))
            to = relations._endpoint(target.get("table"), target.get("column"), "to", target.get("schema"))
        except (store.StoreError, AttributeError):
            unknown.append("an edge had incomplete endpoints")
            continue
        # The id is recomputed. Nothing a sender wrote as `id`/`fingerprint`
        # gets a say in which local edge this is.
        target_id = relations.edge_id(frm, to)
        condition = wire.get("condition")
        local = by_id.get(target_id)
        if local is None:
            edge = relations._blank_edge(frm, to, "imported", wire.get("note"))
            edge["condition"] = condition
            edge["importId"] = import_id
            places = wire.get("places")
            if isinstance(places, list):
                edge["places"] = [str(place) for place in places if str(place).strip()][:relations.PLACES_LIMIT]
            # Shared evidence is copied as unverified context. The receiving
            # server checks the columns itself before the edge can be approved.
            relations._append_evidence(edge, wire.get("evidence"), limit=relations.EVIDENCE_LIMIT)
            current_rel.setdefault("edges", []).append(edge)
            by_id[target_id] = edge
            imported += 1
            continue
        # A condition is a decision, not data to merge: keep the local one and
        # report the difference for a person to resolve.
        if (local.get("condition") or None) != (condition or None):
            conflicts.append({
                "edge": target_id,
                "table": frm["table"],
                "column": frm["column"],
                "local": local.get("condition"),
                "incoming": condition,
            })
            if str(frm.get("schema") or "").strip():
                conflicts[-1]["schema"] = str(frm["schema"]).strip()
            skipped += 1
            continue
        skipped += 1

    fingerprint = bundle_fingerprint(raw_edges)
    return {
        "imported": imported,
        "updated": updated,
        "skipped": skipped,
        "conflicts": conflicts,
        "unknown": unknown,
        "revision": revision,
        "stalePreview": stale_preview,
        "fingerprint": fingerprint,
        "fingerprintMatches": str(payload.get("fingerprint") or "") == fingerprint,
        "importId": import_id,
        "relationsDoc": current_rel,
    }


def _revision(relations_doc: dict) -> str:
    """Fingerprint the document a preview was calculated against."""
    payload = json.dumps(
        {
            "edges": [
                    [edge.get("id"), edge.get("status"), edge.get("condition"), edge.get("importId"), edge.get("updatedAt")]
                for edge in (relations_doc or {}).get("edges", [])
                if isinstance(edge, dict)
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def _lock_path(profile: dict) -> Path:
    return Path(store.runtime_dir()) / "relations" / (store._source_key(profile) + ".bundle.lock")


def acquire_lock(profile: dict) -> Path | None:
    """Claim the import lock, or return None if another writer holds it."""
    path = _lock_path(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return None
    try:
        os.write(handle, str(os.getpid()).encode("ascii"))
    finally:
        os.close(handle)
    return path


def release_lock(profile: dict, lock) -> None:
    """Release a lock returned by ``acquire_lock`` (idempotent)."""
    if lock is None:
        return
    try:
        Path(lock).unlink(missing_ok=True)
    except OSError:
        pass


def _write_document(path, document: dict) -> None:
    """Write one document to a private temporary file, then make it private on disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create with 0600 from the start: a bundle can carry another team's table
    # names and join conditions, so it must never be world-readable, not even
    # for the instant before the final chmod.
    descriptor = os.open(str(path), os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
    except Exception:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        os.chmod(str(path), 0o600)
    except OSError:
        # Windows does not implement POSIX mode bits; the ACL inherited from
        # the private runtime directory still restricts access.
        pass


def apply_import(profile: dict, result: dict) -> dict:
    """Commit a calculated import atomically.

    The temporary file is prepared before the target is replaced, and the
    original bytes are kept in memory. If the replace fails, the file is
    restored, so a half-written share never leaves a truncated document.
    """
    if not isinstance(result, dict) or "relationsDoc" not in result:
        raise store.StoreError("user_error", "there is no calculated import to apply", "preview a bundle first")
    lock = acquire_lock(profile)
    if lock is None:
        raise store.StoreError(
            "user_error",
            "the import lock is held by another writer",
            "wait a moment and try again",
        )
    try:
        return _apply_import_locked(profile, result)
    finally:
        release_lock(profile, lock)


def _apply_import_locked(profile: dict, result: dict) -> dict:
    """The commit itself, run with the import lock held.

    Two locks are in play and they were not the same lock, which is how a whole
    bundle used to swallow a single proposal: `relations.propose` takes
    `store.document_lock(graph)` and does load → edit → save, while this function
    took only `*.bundle.lock` and then replaced the file with a document computed
    from an earlier read. A proposal that landed in between was simply gone — 60
    out of 60 rounds reproduced it.

    So this holds the graph document lock across the check and the replace. With
    the lock held, a concurrent propose either finishes first (its edge is in
    the document we are about to publish, so the revision no longer matches and
    the import is refused) or waits and lands on top of ours.
    """
    rpath = relations.path_of(profile)
    with store.document_lock(rpath):
        # The plan was computed from a snapshot. If a proposal, a confirmation or
        # a confirmation landed between that read and now, publishing the plan's
        # document would erase it. Refusing is the honest answer: the caller
        # previews again and sees the join it was about to drop.
        claimed = result.get("revision")
        if claimed:
            current = _revision(relations.load(profile))
            if str(claimed) != current:
                raise store.StoreError(
                    "stale_preview",
                    "the graph changed since the preview",
                    "look at the new preview and confirm it again",
                )
        return _publish_documents(rpath, result)


def _publish_documents(rpath: Path, result: dict) -> dict:
    """Write the document and swap it in, with the document lock held."""
    originals = {}
    try:
        originals[rpath] = rpath.read_bytes()
    except FileNotFoundError:
        originals[rpath] = None
    rtmp = rpath.with_name(rpath.name + ".bundle.tmp")
    _write_document(rtmp, result["relationsDoc"])
    try:
        os.replace(rtmp, rpath)
    except Exception:
        for path, raw in originals.items():
            try:
                if raw is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(raw)
            except OSError:
                pass
        try:
            rtmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {
        "ok": True,
        "importId": result.get("importId"),
        "imported": result.get("imported", 0),
    }


def undo_import(profile: dict, import_id: str) -> dict:
    """Calculate the removal of one import. Pure; apply with ``apply_import``.

    An id that matches nothing is an error, not a no-op: reporting success would
    tell the reader their import is gone while every edge is still there.
    """
    if not import_id:
        raise store.StoreError("user_error", "there is no import to undo", "choose an import from the sharing page")
    rdoc = copy.deepcopy(relations.load(profile))
    # The same snapshot fingerprint `import_bundle` reports: `apply_import` replays
    # it under the document lock and refuses if anything landed in between, so an
    # undo cannot silently drop a join proposed while the panel was asking.
    revision = _revision(rdoc)
    edges_before = list(rdoc.get("edges", []))
    rdoc["edges"] = [edge for edge in edges_before if edge.get("importId") != import_id]
    removed_edges = len(edges_before) - len(rdoc["edges"])
    if removed_edges == 0:
        raise store.StoreError(
            "user_error",
            f"no join in this graph came from import {import_id}",
            "preview and import a bundle first, then undo that import",
        )
    return {
        "relationsDoc": rdoc,
        "importId": import_id,
        "revision": revision,
        "removedEdges": removed_edges,
        # Kept for readers that describe the resulting documents; the counts
        # above are the ones that mean "what this undo took away".
        "edgesAfter": len(rdoc.get("edges", [])),
    }
