"""Share a relation graph and its scenes as a bundle.

A bundle is a file somebody chose to hand to somebody else. It is *not* a
database backup: it carries the joins we believe exist and the scenes we read
through, but no connection details, no credentials and no local trust. Trust is
earned in the reader's own graph, one confirmation at a time.

Two rules shape this module:

* ``import_bundle`` is pure. It computes what *would* change and hands the new
  documents back; it never touches disk. The panel previews those numbers, and
  only ``apply_import`` writes — atomically, so a failure leaves both files as
  they were.
* Nothing in a bundle is trusted as identity. A join's id is recomputed from
  its endpoints with the local ``relations.edge_id``; a scene's id is always
  regenerated. The whole-bundle fingerprint is only a hint that the two sides
  are looking at the same set of tables.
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
import scenes
import store

SCHEMA_VERSION = 1
KIND = "db-mcp-bundle"

# Bounds are constants so there is one number to test and one to change.
MAX_EDGES = relations.EDGE_LIMIT          # 500 joins is already a big graph
MAX_SCENES = scenes.SCENE_LIMIT           # 50 scenes per datasource
MAX_STRING = 2000                         # a note, condition or name
MAX_PACKAGE_BYTES = 5 * 1024 * 1024       # five megabytes of text is plenty

# Only these scene fields travel. Anything else in a bundle is future data (or
# somebody's private note) and is dropped rather than persisted.
SCENE_FIELDS = {
    "id", "name", "tables", "note", "stages", "aliases", "inputAlias",
    "weakMatch", "createdAt", "updatedAt", "statusColumn", "displayColumns",
    "amountColumn", "timeColumn",
}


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


def _wire_scene(scene: dict) -> dict:
    return {key: copy.deepcopy(value) for key, value in scene.items() if key in SCENE_FIELDS}


def export_bundle(relations_doc: dict | None, scenes_doc: dict | None, datasource: str | None = None) -> dict:
    """Build a portable bundle from the two on-disk documents.

    Pure: neither document is changed. A missing document exports as empty.
    """
    edges = [_wire_edge(edge) for edge in (relations_doc or {}).get("edges", []) if isinstance(edge, dict)]
    items = [_wire_scene(scene) for scene in (scenes_doc or {}).get("scenes", []) if isinstance(scene, dict)]
    return {
        "schemaVersion": SCHEMA_VERSION,
        "kind": KIND,
        "datasource": datasource or (relations_doc or {}).get("datasource"),
        "edges": edges,
        "scenes": items,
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
    scenes_doc: dict | None = None,
    expected_revision: str | None = None,
) -> dict:
    """Calculate an import without writing anything.

    ``relations_doc``/``scenes_doc`` let a caller preview against documents it
    already holds (for instance a previous preview). When they are omitted the
    current files are read, but never changed. No connection is opened and no
    data is queried. Shared edges always arrive as candidates: sender status,
    approvals, verification and measurements are ignored. The returned documents
    are what ``apply_import`` will write.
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
    raw_scenes = payload.get("scenes")
    if not isinstance(raw_edges, list) or not isinstance(raw_scenes, list):
        raise store.StoreError("user_error", "a bundle needs edges and scenes arrays", "export one from the sharing page")
    if len(raw_edges) > MAX_EDGES:
        raise store.StoreError("user_error", f"the bundle has more than {MAX_EDGES} edges", "split it into smaller bundles")
    if len(raw_scenes) > MAX_SCENES:
        raise store.StoreError("user_error", f"the bundle has more than {MAX_SCENES} scenes", "split it into smaller bundles")
    _check_strings(payload)

    current_rel = copy.deepcopy(relations_doc) if relations_doc is not None else copy.deepcopy(relations.load(profile))
    current_scn = copy.deepcopy(scenes_doc) if scenes_doc is not None else copy.deepcopy(scenes.load(profile))
    current_rel["schemaVersion"] = relations.SCHEMA_VERSION
    current_scn["schemaVersion"] = scenes.SCHEMA_VERSION

    # A revision is a fingerprint of what the preview actually looked at. If the
    # caller re-imports with a stale one, it must recompute against the latest
    # files instead of committing a plan made over documents that changed.
    revision = _revision(current_rel, current_scn)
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

    stale: list[str] = []
    # A scene carries its name, and a datasource allows one scene per name:
    # `scenes.find` resolves a name to the first match, so a second "order to
    # cash" is a copy nobody edits while a trace reads it. Appending a fresh id
    # for every arrival did exactly that — importing the same file three times
    # left three scenes with one name. An arrival whose name the graph already
    # holds is therefore skipped, the same way an edge whose join is already
    # there is skipped: the local copy wins and the plan says so. Overwriting
    # instead would make "Undo this import" delete a scene that predates it.
    by_scene_name = {scenes._fold(item.get("name")): item for item in current_scn.get("scenes", []) if isinstance(item, dict)}
    scene_conflicts: list[dict] = []
    scenes_added = 0
    for wire in raw_scenes:
        if not isinstance(wire, dict):
            unknown.append("a scene was not an object")
            continue
        scene = _wire_scene(wire)
        held = by_scene_name.get(scenes._fold(scene.get("name")))
        if held is not None:
            scene_conflicts.append({"name": scene.get("name"), "id": held.get("id")})
            skipped += 1
            continue
        scene["id"] = scenes._new_id()
        scene["importId"] = import_id
        scene["createdAt"] = scene.get("createdAt") or _now()
        scene["updatedAt"] = _now()
        members = {scenes._fold(table) for table in (scene.get("tables") or []) if isinstance(table, str)}
        for key, columns in (scene.get("aliases") or {}).items():
            if not isinstance(columns, list):
                continue
            for item in columns:
                if not isinstance(item, dict):
                    continue
                if scenes._fold(item.get("table")) not in members:
                    stale.append(f"key {key}: {item.get('table')}.{item.get('column')}")
        for match in scene.get("weakMatch") or []:
            if not isinstance(match, dict):
                continue
            target = str(match.get("toColumn") or "")
            table = target.split(".", 1)[0]
            if scenes._fold(table) not in members:
                stale.append(f"weak {match.get('fromStage')}: {target}")
        current_scn.setdefault("scenes", []).append(scene)
        # Two scenes of one name inside a single bundle collide the same way.
        by_scene_name[scenes._fold(scene.get("name"))] = scene
        scenes_added += 1

    fingerprint = bundle_fingerprint(raw_edges)
    return {
        "imported": imported,
        "updated": updated,
        "skipped": skipped,
        "conflicts": conflicts,
        "unknown": unknown,
        "stale": stale,
        # How many scenes this preview would add. The panel used to read a
        # top-level `scenes` array that the plan never carried, so it always
        # reported zero; the count belongs in the plan beside `imported`. It
        # counts what import would *write*, so a package re-imported into the
        # same graph says "0 scenes" instead of promising copies it skips.
        "scenes": scenes_added,
        # Names this bundle asks for that the graph already holds. The panel says
        # so rather than silently dropping them, the same way it lists edges whose
        # condition disagrees.
        "sceneConflicts": scene_conflicts,
        "revision": revision,
        "stalePreview": stale_preview,
        "fingerprint": fingerprint,
        "fingerprintMatches": str(payload.get("fingerprint") or "") == fingerprint,
        "importId": import_id,
        "relationsDoc": current_rel,
        "scenesDoc": current_scn,
    }


def _revision(relations_doc: dict, scenes_doc: dict) -> str:
    """Fingerprint the two documents a preview was calculated against."""
    payload = json.dumps(
        {
            "edges": [
                    [edge.get("id"), edge.get("status"), edge.get("condition"), edge.get("importId"), edge.get("updatedAt")]
                for edge in (relations_doc or {}).get("edges", [])
                if isinstance(edge, dict)
            ],
            "scenes": [
                [scene.get("id"), scene.get("name"), scene.get("tables"), scene.get("importId")]
                for scene in (scenes_doc or {}).get("scenes", [])
                if isinstance(scene, dict)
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
    """Commit a calculated import atomically across both files.

    Both temporary files are prepared before either target is replaced, and the
    original bytes are kept in memory. If the second replace fails, the first
    file is restored, so a half-written share never leaves one file new and the
    other old.
    """
    if not isinstance(result, dict) or "relationsDoc" not in result or "scenesDoc" not in result:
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
    took only `*.bundle.lock` and then replaced both files with documents computed
    from an earlier read. A proposal that landed in between was simply gone — 60
    out of 60 rounds reproduced it.

    So this holds both document locks across the check and the replace. Ordering
    is fixed (graph before scenes) and no mutator ever takes two, so there is no
    cycle. With the locks held, a concurrent propose either finishes first (its
    edge is in the documents we are about to publish, so the revision no longer
    matches and the import is refused) or waits and lands on top of ours.
    """
    rpath = relations.path_of(profile)
    spath = scenes.path_of(profile)
    with store.document_lock(rpath), store.document_lock(spath):
        # The plan was computed from a snapshot. If a proposal, a confirmation or
        # a scene save landed between that read and now, publishing the plan's
        # documents would erase it. Refusing is the honest answer: the caller
        # previews again and sees the join it was about to drop.
        claimed = result.get("revision")
        if claimed:
            current = _revision(relations.load(profile), scenes.load(profile))
            if str(claimed) != current:
                raise store.StoreError(
                    "stale_preview",
                    "the graph changed since the preview",
                    "look at the new preview and confirm it again",
                )
        return _publish_documents(rpath, spath, result)


def _publish_documents(rpath: Path, spath: Path, result: dict) -> dict:
    """Write both documents and swap them in, with both document locks held."""
    originals = {}
    for path in (rpath, spath):
        try:
            originals[path] = path.read_bytes()
        except FileNotFoundError:
            originals[path] = None
    rtmp = rpath.with_name(rpath.name + ".bundle.tmp")
    stmp = spath.with_name(spath.name + ".bundle.tmp")
    _write_document(rtmp, result["relationsDoc"])
    _write_document(stmp, result["scenesDoc"])
    try:
        os.replace(rtmp, rpath)
        os.replace(stmp, spath)
    except Exception:
        for path, raw in originals.items():
            try:
                if raw is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(raw)
            except OSError:
                pass
        for temporary in (rtmp, stmp):
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return {
        "ok": True,
        "importId": result.get("importId"),
        "imported": result.get("imported", 0),
        # How many scenes THIS import wrote, not how many the file now holds.
        # Reporting the total made a re-import of a known bundle say "1 scene"
        # while nothing was added, which reads like the skip did not happen.
        "scenes": result.get("scenes", 0),
    }


def undo_import(profile: dict, import_id: str) -> dict:
    """Calculate the removal of one import. Pure; apply with ``apply_import``.

    An id that matches nothing is an error, not a no-op: reporting success would
    tell the reader their import is gone while every edge is still there.
    """
    if not import_id:
        raise store.StoreError("user_error", "there is no import to undo", "choose an import from the sharing page")
    rdoc = copy.deepcopy(relations.load(profile))
    sdoc = copy.deepcopy(scenes.load(profile))
    # The same snapshot fingerprint `import_bundle` reports: `apply_import` replays
    # it under both document locks and refuses if anything landed in between, so an
    # undo cannot silently drop a join proposed while the panel was asking.
    revision = _revision(rdoc, sdoc)
    edges_before = list(rdoc.get("edges", []))
    scenes_before = list(sdoc.get("scenes", []))
    rdoc["edges"] = [edge for edge in edges_before if edge.get("importId") != import_id]
    sdoc["scenes"] = [scene for scene in scenes_before if scene.get("importId") != import_id]
    removed_edges = len(edges_before) - len(rdoc["edges"])
    removed_scenes = len(scenes_before) - len(sdoc["scenes"])
    if removed_edges == 0 and removed_scenes == 0:
        raise store.StoreError(
            "user_error",
            f"no join or scene in this graph came from import {import_id}",
            "preview and import a bundle first, then undo that import",
        )
    return {
        "relationsDoc": rdoc,
        "scenesDoc": sdoc,
        "importId": import_id,
        "revision": revision,
        "removedEdges": removed_edges,
        "removedScenes": removed_scenes,
        # Kept for readers that describe the resulting documents; the counts
        # above are the ones that mean "what this undo took away".
        "edgesAfter": len(rdoc.get("edges", [])),
        "scenesAfter": len(sdoc.get("scenes", [])),
    }
