"""Regression tests for `server/bundle.py`: sharing a graph as a bundle.

A bundle is data the owner chose to hand to somebody else. It must be checked
before it is trusted: limits, a known version, and known fields only. Importing
is a pure calculation until the panel confirms it, so a preview can never touch
the relation file. Run through `dev/engines.test.mjs` (`npm test`).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent

# Refuse a runtime directory someone actually uses, before any test runs.
# See dev/runtimedir.py for why this is a hard failure rather than a note.
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtimedir as _runtimedir  # noqa: E402  (path first, then the helper)

_runtimedir.require_test_runtime(__file__)
sys.path.insert(0, str(PACKAGE / "server"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, PACKAGE / "server" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# Load the modules bundle.py imports BEFORE bundle itself. `import store` inside
# bundle picks up whatever is in sys.modules at that moment; loading bundle first
# would give it a different StoreError class than the one these tests assert on.
store = _load("store")
relations = _load("relations")
bundle = _load("bundle")


def _edge(frm_table, frm_column, to_table, to_column, **extra):
    frm = relations._endpoint(frm_table, frm_column, "from")
    to = relations._endpoint(to_table, to_column, "to")
    edge = relations._blank_edge(frm, to, "inferred", None)
    edge.update(extra)
    return edge



class BundleShape(unittest.TestCase):
    def test_a_fingerprint_is_the_sha1_of_sorted_endpoints(self):
        first = _edge("T_ORDER", "id", "t_line", "order_id")
        second = _edge("t_line", "order_id", "t_order", "id")
        # The two written directions are the same pair of endpoints.
        self.assertEqual(bundle.bundle_fingerprint([first]), bundle.bundle_fingerprint([second]))
        seed = "t_line.order_id->t_order.id"
        import hashlib

        self.assertEqual(
            bundle.bundle_fingerprint([first]), hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
        )


    def test_export_does_not_carry_confirm_count_or_history(self):
        edge = _edge("t_order", "id", "t_line", "order_id", status="confirmed")
        edge["stats"]["confirmCount"] = 3
        edge["history"] = [{"at": "x", "what": "trusted"}]
        exported = bundle.export_bundle({"edges": [edge]})
        self.assertNotIn("confirmCount", json.dumps(exported["edges"][0]))
        self.assertNotIn("history", exported["edges"][0])
        self.assertNotIn("stats", exported["edges"][0])

    def test_a_missing_source_file_is_an_empty_bundle(self):
        result = bundle.export_bundle(
            {"edges": [], "schemaVersion": relations.SCHEMA_VERSION},
        )
        self.assertEqual(result["edges"], [])


class ImportingABundle(unittest.TestCase):
    def setUp(self):
        self.saved = dict(os.environ)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        os.environ["DB_MCP_RUNTIME"] = str(self.dir)
        self.profile = {"id": "trace-demo", "kind": "gauss"}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def _bundle(self, edges=None, **extra):
        payload = {
            "schemaVersion": bundle.SCHEMA_VERSION,
            "kind": bundle.KIND,
            "edges": edges if edges is not None else [],
        }
        payload.update(extra)
        return payload

    def _wire(self, edge):
        return {
            "from": dict(edge["from"]),
            "to": dict(edge["to"]),
            "condition": edge.get("condition"),
            "note": edge.get("note"),
            "places": list(edge.get("places") or []),
        }

    # -- dry run and idempotence -------------------------------------------

    def test_dry_run_changes_nothing_on_disk(self):
        edge = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        relations.save(self.profile, relations._blank(self.profile))
        before = relations.path_of(self.profile).read_bytes()
        result = bundle.import_bundle(self.profile, self._bundle(edges=[edge]))
        self.assertEqual(result["imported"], 1)
        self.assertEqual(relations.path_of(self.profile).read_bytes(), before)
        self.assertIn("relationsDoc", result)

    def test_two_round_trips_are_idempotent(self):
        edge = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        first = bundle.import_bundle(self.profile, self._bundle(edges=[edge]))
        exported = bundle.export_bundle(first["relationsDoc"])
        again = bundle.import_bundle(self.profile, exported, first["relationsDoc"])
        self.assertEqual(again["imported"], 0)
        self.assertEqual(again["updated"], 0)
        self.assertEqual(again["skipped"], 1)
        again_exported = bundle.export_bundle(again["relationsDoc"])
        self.assertEqual(exported["fingerprint"], again_exported["fingerprint"])

    def test_a_forged_edge_fingerprint_is_ignored(self):
        edge = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        edge["fingerprint"] = "e_deadbe"
        edge["id"] = "e_deadbe"
        result = bundle.import_bundle(self.profile, self._bundle(edges=[edge]))
        expected = relations.edge_id(edge["from"], edge["to"])
        self.assertEqual(result["relationsDoc"]["edges"][0]["id"], expected)
        self.assertNotIn("e_deadbe", json.dumps(result["relationsDoc"]["edges"][0]))

    def test_a_whole_bundle_fingerprint_mismatch_is_only_a_hint(self):
        edge = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        payload = self._bundle(edges=[edge], fingerprint="not-this-bundle")
        result = bundle.import_bundle(self.profile, payload)
        self.assertFalse(result["fingerprintMatches"])
        self.assertEqual(result["imported"], 1)

    # -- trust and conflicts ------------------------------------------------


    def test_a_different_condition_keeps_the_local_one(self):
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        wire["condition"] = "o.state = 'PAID'"
        local_edges = [_edge("t_order", "id", "t_line", "order_id", condition="o.state = 'NEW'")]
        result = bundle.import_bundle(
            self.profile,
            self._bundle(edges=[wire]),
            {"edges": local_edges, "schemaVersion": relations.SCHEMA_VERSION},
        )
        self.assertEqual(result["relationsDoc"]["edges"][0]["condition"], "o.state = 'NEW'")
        self.assertEqual(len(result["conflicts"]), 1)
        self.assertEqual(result["updated"], 0)

    def test_a_condition_the_local_edge_lacks_is_a_conflict_too(self):
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        wire["condition"] = "o.state = 'PAID'"
        local_edges = [_edge("t_order", "id", "t_line", "order_id")]
        result = bundle.import_bundle(
            self.profile,
            self._bundle(edges=[wire]),
            {"edges": local_edges, "schemaVersion": relations.SCHEMA_VERSION},
        )
        self.assertIsNone(result["relationsDoc"]["edges"][0]["condition"])
        self.assertEqual(len(result["conflicts"]), 1)

    def test_an_identical_condition_is_not_a_conflict(self):
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        wire["condition"] = "o.state = 'PAID'"
        local_edges = [_edge("t_order", "id", "t_line", "order_id", condition="o.state = 'PAID'")]
        result = bundle.import_bundle(
            self.profile,
            self._bundle(edges=[wire]),
            {"edges": local_edges, "schemaVersion": relations.SCHEMA_VERSION},
        )
        self.assertEqual(result["conflicts"], [])

    # -- limits and validation ---------------------------------------------

    def test_an_unknown_schema_version_is_rejected(self):
        with self.assertRaises(store.StoreError) as caught:
            bundle.import_bundle(self.profile, self._bundle(schemaVersion=999))
        self.assertEqual(caught.exception.code, "user_error")

    def test_too_many_edges_is_rejected(self):
        edges = [self._wire(_edge("t_a", "id", "t_b", "a_id")) for _ in range(bundle.MAX_EDGES + 1)]
        with self.assertRaises(store.StoreError):
            bundle.import_bundle(self.profile, self._bundle(edges=edges))

    def test_an_oversized_string_is_rejected(self):
        wire = self._wire(_edge("t_a", "id", "t_b", "a_id"))
        wire["note"] = "x" * (bundle.MAX_STRING + 1)
        with self.assertRaises(store.StoreError):
            bundle.import_bundle(self.profile, self._bundle(edges=[wire]))

    def test_unknown_fields_are_ignored_and_not_persisted(self):
        wire = self._wire(_edge("t_a", "id", "t_b", "a_id"))
        wire["someFutureField"] = "whatever"
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire], futureTopLevel=1))
        self.assertNotIn("someFutureField", result["relationsDoc"]["edges"][0])
        self.assertNotIn("futureTopLevel", json.dumps(result["relationsDoc"]))

    # -- applying and undoing ----------------------------------------------

    def test_apply_writes_and_undo_removes_only_that_import(self):
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        bundle.apply_import(self.profile, result)
        self.assertEqual(len(relations.load(self.profile)["edges"]), 1)
        undo = bundle.undo_import(self.profile, result["importId"])
        bundle.apply_import(self.profile, undo)
        self.assertEqual(relations.load(self.profile)["edges"], [])
        # The undo reports what it took away, not what survived: a panel that
        # reads these counts has to see 1 and 1 here, not the document totals.
        self.assertEqual(undo["removedEdges"], 1)

    def test_undoing_an_import_that_left_nothing_is_an_error(self):
        # No import ever ran, so an undo has nothing to undo. Reporting success
        # would tell the reader their import was reverted while the graph still
        # holds it.
        with self.assertRaises(store.StoreError) as caught:
            bundle.undo_import(self.profile, "i_never_happened")
        self.assertEqual(caught.exception.code, "user_error")
        self.assertIn("i_never_happened", caught.exception.message)

    def test_a_written_document_is_private_on_posix(self):
        if os.name == "nt":
            self.skipTest("POSIX permission bits are not meaningful on Windows")
        relations.save(self.profile, relations._blank(self.profile))
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        bundle.apply_import(self.profile, result)
        for path in (relations.path_of(self.profile),):
            self.assertEqual(path.stat().st_mode & 0o077, 0, f"{path.name} is readable by others")

    def test_a_failed_write_leaves_no_temp_files(self):
        original_replace = bundle.os.replace
        calls = {"n": 0}

        def _fail_on_first(src, dst):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk full")
            return original_replace(src, dst)

        relations.save(self.profile, relations._blank(self.profile))
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        bundle.os.replace = _fail_on_first
        try:
            with self.assertRaises(OSError):
                bundle.apply_import(self.profile, result)
        finally:
            bundle.os.replace = original_replace
        leftovers = list(relations.path_of(self.profile).parent.glob("*.bundle.tmp"))
        self.assertEqual(leftovers, [])

    def test_a_second_import_is_refused_while_a_lock_is_held(self):
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        lock = bundle.acquire_lock(self.profile)
        self.assertTrue(lock)
        try:
            with self.assertRaises(store.StoreError) as caught:
                bundle.apply_import(self.profile, result)
            self.assertIn("lock", caught.exception.message.lower())
        finally:
            bundle.release_lock(self.profile, lock)

    def test_a_released_lock_can_be_taken_again(self):
        lock = bundle.acquire_lock(self.profile)
        self.assertTrue(lock)
        bundle.release_lock(self.profile, lock)
        again = bundle.acquire_lock(self.profile)
        self.assertTrue(again)
        bundle.release_lock(self.profile, again)

    def test_a_preview_against_changed_files_is_flagged_stale(self):
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        payload = self._bundle(edges=[wire])
        relations.save(self.profile, relations._blank(self.profile))
        preview = bundle.import_bundle(self.profile, payload)
        revision = preview["revision"]
        # Somebody edits the graph between preview and apply.
        other = bundle.import_bundle(self.profile, self._bundle(edges=[self._wire(_edge("t_a", "id", "t_b", "a_id"))]))
        bundle.apply_import(self.profile, other)
        result = bundle.import_bundle(self.profile, payload, expected_revision=revision)
        self.assertTrue(result["stalePreview"])
        self.assertEqual(result["imported"], 1)

    def test_a_preview_against_unchanged_files_is_fresh(self):
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        payload = self._bundle(edges=[wire])
        relations.save(self.profile, relations._blank(self.profile))
        preview = bundle.import_bundle(self.profile, payload)
        result = bundle.import_bundle(self.profile, payload, expected_revision=preview["revision"])
        self.assertFalse(result["stalePreview"])

    def test_an_import_does_not_swallow_a_proposal_that_landed_after_the_plan(self):
        relations.save(self.profile, relations._blank(self.profile))
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        # A person confirms one edge in the panel while the bundle is still being
        # shown. The import was planned before it, so publishing the plan's
        # documents would erase it without a word — that was 60 out of 60 rounds.
        relations.propose(self.profile, "t_a", "id", "t_b", "a_id")
        with self.assertRaises(store.StoreError) as caught:
            bundle.apply_import(self.profile, result)
        self.assertEqual(caught.exception.code, "stale_preview")
        kept = [edge["from"]["table"] for edge in relations.load(self.profile).get("edges", [])]
        self.assertIn("t_a", kept, "the proposal made after the preview was erased")
        self.assertNotIn("t_order", kept, "a refused import still wrote its edges")

    def test_an_import_drops_a_rejected_edge_that_landed_after_the_plan(self):
        relations.save(self.profile, relations._blank(self.profile))
        edge = relations.propose(self.profile, "t_order", "customer_id", "t_customer", "id")["edge"]
        # The bundle is planned while that edge is still pending, then the panel
        # rejects it. Confirming the stale plan would republish it as pending, so
        # the rejection has to win and the import has to be refused.
        result = bundle.import_bundle(
            self.profile, self._bundle(edges=[self._wire(_edge("t_line", "id", "t_order", "id"))])
        )
        relations.feedback(self.profile, edge["id"], "irrelevant")
        with self.assertRaises(store.StoreError) as caught:
            bundle.apply_import(self.profile, result)
        self.assertEqual(caught.exception.code, "stale_preview")
        statuses = {item["id"]: item["status"] for item in relations.load(self.profile)["edges"]}
        self.assertEqual(statuses.get(edge["id"]), "rejected")
        self.assertNotIn("t_line", [item["from"]["table"] for item in relations.load(self.profile)["edges"]])

    def test_an_undo_carries_the_revision_it_was_computed_from(self):
        relations.save(self.profile, relations._blank(self.profile))
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        bundle.apply_import(self.profile, result)
        plan = bundle.undo_import(self.profile, result["importId"])
        self.assertRegex(plan.get("revision") or "", r"^[0-9a-f]{12}$")
        self.assertEqual(
            plan["revision"],
            bundle._revision(relations.load(self.profile)),
        )

    def test_an_undo_does_not_swallow_a_proposal_that_landed_after_the_plan(self):
        relations.save(self.profile, relations._blank(self.profile))
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        bundle.apply_import(self.profile, result)
        plan = bundle.undo_import(self.profile, result["importId"])
        relations.propose(self.profile, "t_a", "id", "t_b", "a_id")
        with self.assertRaises(store.StoreError) as caught:
            bundle.apply_import(self.profile, plan)
        self.assertEqual(caught.exception.code, "stale_preview")
        kept = [edge["from"]["table"] for edge in relations.load(self.profile).get("edges", [])]
        self.assertIn("t_a", kept, "the proposal made after the plan was erased by the undo")

    def test_a_failed_write_leaves_the_graph_unchanged(self):
        original_replace = bundle.os.replace
        calls = {"n": 0}

        def _fail_on_first(src, dst):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk full")
            return original_replace(src, dst)

        relations.save(self.profile, relations._blank(self.profile))
        before = relations.path_of(self.profile).read_bytes()
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        bundle.os.replace = _fail_on_first
        try:
            with self.assertRaises(OSError):
                bundle.apply_import(self.profile, result)
        finally:
            bundle.os.replace = original_replace
        self.assertEqual(relations.path_of(self.profile).read_bytes(), before)


class TrustBoundary(unittest.TestCase):
    """Bundle contents are untrusted input; local trust is never imported."""

    def setUp(self):
        self.saved = dict(os.environ)
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name
        self.profile = {"id": "trace-demo", "kind": "gauss"}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def _wire(self, **extra):
        wire = {
            "from": {"table": "t_order", "column": "id"},
            "to": {"table": "t_line", "column": "order_id"},
            "condition": "t_order.id > 0",
            "note": "shared note",
            "places": ["checkout"],
            "evidence": [{"kind": "audit_sql", "predicate": "t_order.id = t_line.order_id", "sql": "select 1"}],
        }
        wire.update(extra)
        return wire

    def _payload(self, *wires):
        return {"schemaVersion": bundle.SCHEMA_VERSION, "kind": bundle.KIND, "edges": list(wires)}

    def test_export_carries_context_but_no_local_trust_or_measurements(self):
        edge = _edge("t_order", "id", "t_line", "order_id")
        edge.update({
            "status": "approved",
            "approval": {"by": "human", "at": "now"},
            "verification": {"valid": True, "checkedBy": "catalog"},
            "id": "e_forged",
            "source": "manual",
            "importId": "i_local",
            "evidence": [{"kind": "audit_sql", "predicate": "t_order.id = t_line.order_id", "sql": "select 1"}],
        })
        edge["stats"].update({"confirmCount": 9, "hitCount": 4, "avgMs": 12})
        edge["history"] = [{"action": "approved", "by": "human"}]
        exported = bundle.export_bundle({"edges": [edge]})
        wire = exported["edges"][0]
        self.assertEqual(set(wire), {"from", "to", "condition", "note", "places", "evidence"})
        text = json.dumps(exported)
        for local in ("approval", "verification", "stats", "history", "confirmCount", "hitCount", "importId", "e_forged"):
            self.assertNotIn(local, text)
        self.assertEqual(wire["evidence"][0]["kind"], "audit_sql")

    def test_forged_status_approval_verification_and_id_are_ignored(self):
        wire = self._wire(
            id="e_forged",
            status="approved",
            source="fk",
            approval={"by": "human", "reviewer": "admin"},
            verification={"valid": True, "checkedBy": "catalog"},
            stats={"confirmCount": 99, "hitCount": 77, "avgFanout": 0.1},
            history=[{"action": "approved", "by": "human"}],
        )
        result = bundle.import_bundle(self.profile, self._payload(wire))
        self.assertEqual(result["imported"], 1)
        self.assertNotIn("downgraded", result)
        self.assertNotIn("respectStatus", result)
        edge = result["relationsDoc"]["edges"][0]
        expected_id = relations.edge_id(
            relations._endpoint("t_order", "id", "from"),
            relations._endpoint("t_line", "order_id", "to"),
        )
        self.assertEqual(edge["id"], expected_id)
        self.assertNotEqual(edge["id"], "e_forged")
        self.assertEqual(edge["status"], "candidate")
        self.assertEqual(edge["source"], "imported")
        self.assertIsNone(edge["approval"])
        self.assertIsNone(edge["verification"])
        self.assertEqual(edge["stats"]["confirmCount"], 0)
        self.assertEqual(edge["stats"]["hitCount"], 0)
        self.assertEqual([item["action"] for item in edge["history"]], ["created"])
        self.assertTrue(edge["importId"].startswith("i_"))
        self.assertNotIn("approved", [item.get("action") for item in edge["history"]])

    def test_import_keeps_only_bounded_sanitized_shared_evidence(self):
        evidence = [{"kind": "audit_sql", "predicate": f"p{p}", "sql": "x" * 50} for p in range(70)]
        evidence.insert(0, {"kind": "manual_claim", "ok": True, "extra": None})
        wire = self._wire(evidence=evidence)
        result = bundle.import_bundle(self.profile, self._payload(wire))
        saved = result["relationsDoc"]["edges"][0]["evidence"]
        self.assertEqual(len(saved), relations.EVIDENCE_LIMIT)
        self.assertEqual(saved[0]["predicate"], "p20")
        self.assertEqual(saved[-1]["predicate"], "p69")
        self.assertEqual(saved[-1]["kind"], "audit_sql")

    def test_import_never_overwrites_existing_local_trust_or_measurements(self):
        local = _edge("t_order", "id", "t_line", "order_id", condition="t_order.id > 0")
        local.update({"status": "approved", "approval": {"by": "human"}, "source": "manual"})
        local["stats"].update({"confirmCount": 2, "hitCount": 3})
        result = bundle.import_bundle(
            self.profile,
            self._payload(self._wire(status="rejected", evidence=[{"kind": "audit_sql", "predicate": "new"}])),
            relations_doc={"edges": [local], "schemaVersion": relations.SCHEMA_VERSION},
        )
        self.assertEqual(result["imported"], 0)
        self.assertEqual(result["skipped"], 1)
        kept = result["relationsDoc"]["edges"][0]
        self.assertEqual(kept["status"], "approved")
        self.assertEqual(kept["approval"], {"by": "human"})
        self.assertEqual(kept["stats"]["hitCount"], 3)
        self.assertEqual(kept["evidence"], [])

    def test_condition_conflict_keeps_the_local_edge_even_for_rejected_input(self):
        local = _edge("t_order", "id", "t_line", "order_id", condition="t_order.id > 1")
        result = bundle.import_bundle(
            self.profile,
            self._payload(self._wire(condition="t_order.id > 0", status="rejected")),
            relations_doc={"edges": [local], "schemaVersion": relations.SCHEMA_VERSION},
        )
        self.assertEqual(result["imported"], 0)
        self.assertEqual(len(result["conflicts"]), 1)
        self.assertEqual(result["relationsDoc"]["edges"][0]["condition"], "t_order.id > 1")

    def test_plan_is_pure_and_preview_staleness_still_works(self):
        before = relations.path_of(self.profile).exists()
        payload = self._payload(self._wire())
        preview = bundle.import_bundle(self.profile, payload, expected_revision="old-revision")
        self.assertTrue(preview["stalePreview"])
        self.assertFalse(preview["relationsDoc"]["edges"][0]["status"] == "approved")
        self.assertEqual(relations.path_of(self.profile).exists(), before)


class CatalogCache(unittest.TestCase):
    """The metadata cache is still reusable by the catalog refresh feature."""

    def setUp(self):
        self.saved = dict(os.environ)
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name
        self.profile = {"id": "trace-demo", "kind": "gauss"}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def _catalog(self):
        return {
            "savedAt": "2026-01-01T00:00:00.000Z",
            "tables": {"t_order": {"columns": {"id": "integer"}}, "t_line": {"columns": {"order_id": "integer"}}},
        }

    def test_a_catalog_cache_round_trips_and_missing_is_none(self):
        catalog = self._catalog()
        self.assertIsNone(store.load_catalog(self.profile))
        store.save_catalog(self.profile, catalog)
        loaded = store.load_catalog(self.profile)
        self.assertEqual(loaded["tables"], catalog["tables"])
        self.assertTrue(loaded.get("savedAt"))

    def test_reading_a_table_clears_its_unread_mark(self):
        store.save_catalog(self.profile, {"tables": {}, "unread": ["t_line"]})
        store.save_catalog(self.profile, {"tables": {"t_line": {"columns": {"order_id": "integer"}}}}, read=[("t_line", {"order_id": "integer"})])
        loaded = store.load_catalog(self.profile)
        self.assertNotIn("t_line", loaded.get("unread") or [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
