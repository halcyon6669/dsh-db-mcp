"""Regression tests for `server/bundle.py`: sharing a graph as a bundle.

A bundle is data the owner chose to hand to somebody else. It must be checked
before it is trusted: limits, a known version, and known fields only. Importing
is a pure calculation until the panel confirms it, so a preview can never touch
the relation or scene files. Run through `dev/engines.test.mjs` (`npm test`).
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
scenes = _load("scenes")
bundle = _load("bundle")


def _edge(frm_table, frm_column, to_table, to_column, **extra):
    frm = relations._endpoint(frm_table, frm_column, "from")
    to = relations._endpoint(to_table, to_column, "to")
    edge = relations._blank_edge(frm, to, "inferred", None)
    edge.update(extra)
    return edge


def _scene(name="订单到收款", tables=None, **extra):
    scene = {
        "id": scenes._new_id(),
        "name": name,
        "tables": tables or ["t_order", "t_payment"],
        "note": "a shared scene",
        "createdAt": "2026-01-01T00:00:00.000Z",
        "updatedAt": "2026-01-01T00:00:00.000Z",
    }
    scene.update(extra)
    return scene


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

    def test_export_carries_the_shape_and_not_the_local_counters(self):
        edge = _edge("t_order", "id", "t_line", "order_id", status="trusted")
        edge["stats"]["confirmCount"] = 3
        exported = bundle.export_bundle(
            {"edges": [edge], "schemaVersion": relations.SCHEMA_VERSION},
            {"scenes": [_scene()], "schemaVersion": scenes.SCHEMA_VERSION},
            datasource="trace-demo",
        )
        self.assertEqual(exported["schemaVersion"], bundle.SCHEMA_VERSION)
        self.assertEqual(exported["datasource"], "trace-demo")
        self.assertEqual(len(exported["edges"]), 1)
        self.assertEqual(len(exported["scenes"]), 1)
        # Trust is local: a shared edge arrives pending, with zero confirmations.
        self.assertNotIn("confirmCount", json.dumps(exported["edges"][0]))
        self.assertIn("fingerprint", exported)
        # The status travels only as a *hint* — the recipient recomputes its own.
        self.assertEqual(exported["edges"][0]["status"], "trusted")

    def test_export_does_not_carry_confirm_count_or_history(self):
        edge = _edge("t_order", "id", "t_line", "order_id", status="confirmed")
        edge["stats"]["confirmCount"] = 3
        edge["history"] = [{"at": "x", "what": "trusted"}]
        exported = bundle.export_bundle({"edges": [edge]}, {"scenes": []})
        self.assertNotIn("confirmCount", json.dumps(exported["edges"][0]))
        self.assertNotIn("history", exported["edges"][0])
        self.assertNotIn("stats", exported["edges"][0])

    def test_a_missing_source_file_is_an_empty_bundle(self):
        result = bundle.export_bundle(
            {"edges": [], "schemaVersion": relations.SCHEMA_VERSION},
            {"scenes": [], "schemaVersion": scenes.SCHEMA_VERSION},
        )
        self.assertEqual(result["edges"], [])
        self.assertEqual(result["scenes"], [])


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

    def _bundle(self, edges=None, scenes_list=None, **extra):
        payload = {
            "schemaVersion": bundle.SCHEMA_VERSION,
            "kind": bundle.KIND,
            "edges": edges if edges is not None else [],
            "scenes": scenes_list if scenes_list is not None else [],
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
        scenes.save(self.profile, scenes._blank(self.profile))
        before = (relations.path_of(self.profile).read_bytes(), scenes.path_of(self.profile).read_bytes())
        result = bundle.import_bundle(self.profile, self._bundle(edges=[edge]))
        self.assertEqual(result["imported"], 1)
        self.assertEqual((relations.path_of(self.profile).read_bytes(), scenes.path_of(self.profile).read_bytes()), before)
        self.assertIn("relationsDoc", result)
        self.assertIn("scenesDoc", result)

    def test_two_round_trips_are_idempotent(self):
        edge = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        first = bundle.import_bundle(self.profile, self._bundle(edges=[edge]))
        exported = bundle.export_bundle(first["relationsDoc"], first["scenesDoc"])
        again = bundle.import_bundle(self.profile, exported, first["relationsDoc"], first["scenesDoc"])
        self.assertEqual(again["imported"], 0)
        self.assertEqual(again["updated"], 0)
        self.assertEqual(again["skipped"], 1)
        again_exported = bundle.export_bundle(again["relationsDoc"], again["scenesDoc"])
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

    def test_an_imported_edge_starts_pending_with_zero_confirmations(self):
        edge = self._wire(_edge("t_order", "id", "t_line", "order_id", status="trusted"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[edge]))
        imported = result["relationsDoc"]["edges"][0]
        self.assertEqual(imported["status"], "pending")
        self.assertEqual(imported["stats"]["confirmCount"], 0)
        self.assertEqual(imported["source"], "imported")
        self.assertTrue(imported.get("importId"))
        self.assertTrue(relations.needs_confirm(imported["stats"]) is False)

    def test_a_different_condition_keeps_the_local_one(self):
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        wire["condition"] = "o.state = 'PAID'"
        local_edges = [_edge("t_order", "id", "t_line", "order_id", condition="o.state = 'NEW'")]
        result = bundle.import_bundle(
            self.profile,
            self._bundle(edges=[wire]),
            {"edges": local_edges, "schemaVersion": relations.SCHEMA_VERSION},
            {"scenes": [], "schemaVersion": scenes.SCHEMA_VERSION},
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
            {"scenes": [], "schemaVersion": scenes.SCHEMA_VERSION},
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
            {"scenes": [], "schemaVersion": scenes.SCHEMA_VERSION},
        )
        self.assertEqual(result["conflicts"], [])

    # -- scenes -------------------------------------------------------------

    def test_scene_ids_are_regenerated(self):
        old = _scene()
        result = bundle.import_bundle(self.profile, self._bundle(scenes_list=[old]))
        imported = result["scenesDoc"]["scenes"][0]
        self.assertNotEqual(imported["id"], old["id"])
        self.assertEqual(imported["importId"], result["importId"])

    def test_a_scene_with_a_missing_table_is_marked_stale_and_reported(self):
        scene = _scene(
            tables=["t_order", "t_payment"],
            aliases={"serial": [{"table": "t_gone", "column": "order_no"}]},
            weakMatch=[{"fromStage": "Paid", "fromColumn": "paid_at", "toColumn": "t_ghost.code", "op": "eq"}],
            stages=[{"name": "Paid", "table": "t_payment", "locate": "edge"}],
        )
        result = bundle.import_bundle(self.profile, self._bundle(scenes_list=[scene]))
        self.assertTrue(result["stale"])
        self.assertTrue(any("t_gone" in str(item) for item in result["stale"]))
        self.assertTrue(any("t_ghost" in str(item) for item in result["stale"]))

    def test_unknown_scene_fields_are_dropped(self):
        scene = _scene(secretOwner="someone-else")
        result = bundle.import_bundle(self.profile, self._bundle(scenes_list=[scene]))
        self.assertNotIn("secretOwner", result["scenesDoc"]["scenes"][0])

    # -- limits and validation ---------------------------------------------

    def test_an_unknown_schema_version_is_rejected(self):
        with self.assertRaises(store.StoreError) as caught:
            bundle.import_bundle(self.profile, self._bundle(schemaVersion=999))
        self.assertEqual(caught.exception.code, "user_error")

    def test_too_many_edges_is_rejected(self):
        edges = [self._wire(_edge("t_a", "id", "t_b", "a_id")) for _ in range(bundle.MAX_EDGES + 1)]
        with self.assertRaises(store.StoreError):
            bundle.import_bundle(self.profile, self._bundle(edges=edges))

    def test_too_many_scenes_is_rejected(self):
        many = [_scene(name=f"s{i}") for i in range(bundle.MAX_SCENES + 1)]
        with self.assertRaises(store.StoreError):
            bundle.import_bundle(self.profile, self._bundle(scenes_list=many))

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
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire], scenes_list=[_scene()]))
        bundle.apply_import(self.profile, result)
        self.assertEqual(len(relations.load(self.profile)["edges"]), 1)
        self.assertEqual(len(scenes.load(self.profile)["scenes"]), 1)
        undo = bundle.undo_import(self.profile, result["importId"])
        bundle.apply_import(self.profile, undo)
        self.assertEqual(relations.load(self.profile)["edges"], [])
        self.assertEqual(scenes.load(self.profile)["scenes"], [])
        # The undo reports what it took away, not what survived: a panel that
        # reads these counts has to see 1 and 1 here, not the document totals.
        self.assertEqual(undo["removedEdges"], 1)
        self.assertEqual(undo["removedScenes"], 1)

    def test_undoing_an_import_that_left_nothing_is_an_error(self):
        # No import ever ran, so an undo has nothing to undo. Reporting success
        # would tell the reader their import was reverted while the graph still
        # holds it.
        with self.assertRaises(store.StoreError) as caught:
            bundle.undo_import(self.profile, "i_never_happened")
        self.assertEqual(caught.exception.code, "user_error")
        self.assertIn("i_never_happened", caught.exception.message)

    def test_the_plan_counts_the_scenes_it_will_write(self):
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire], scenes_list=[_scene()]))
        self.assertEqual(result["scenes"], 1)

    def test_importing_the_same_bundle_twice_does_not_pile_up_scenes(self):
        # A scene is named, and a datasource keeps one scene per name: resolving
        # a name takes the first match, so a second copy is a scene nobody edits
        # while the trace page reads it. Importing the same file three times left
        # three "订单到收款" before this; the second and third arrivals are now
        # skipped and the plan says so.
        payload = self._bundle(scenes_list=[_scene(name="order to cash")])
        for _ in range(3):
            result = bundle.import_bundle(self.profile, payload)
            bundle.apply_import(self.profile, result)
        kept = scenes.load(self.profile)["scenes"]
        self.assertEqual(len(kept), 1, f"scenes piled up: {[item.get('name') for item in kept]}")

    def test_a_second_arrival_of_a_known_scene_is_reported_not_dropped(self):
        payload = self._bundle(scenes_list=[_scene(name="order to cash")])
        bundle.apply_import(self.profile, bundle.import_bundle(self.profile, payload))
        again = bundle.import_bundle(self.profile, payload)
        self.assertEqual(again["scenes"], 0, "a scene the graph already holds is not written again")
        self.assertEqual([item["name"] for item in again["sceneConflicts"]], ["order to cash"])

    def test_two_scenes_of_one_name_inside_one_bundle_collapse(self):
        payload = self._bundle(scenes_list=[_scene(name="twice"), _scene(name="Twice")])
        result = bundle.import_bundle(self.profile, payload)
        self.assertEqual(result["scenes"], 1)
        self.assertEqual(len(result["sceneConflicts"]), 1)

    def test_a_re_import_does_not_claim_scenes_it_skipped(self):
        # `applied` used to report the total the file now holds, so re-importing
        # a known bundle said "1 scene" while nothing was written — the answer to
        # "what did this import do" has to be its own count.
        payload = self._bundle(scenes_list=[_scene(name="order to cash")])
        first = bundle.apply_import(self.profile, bundle.import_bundle(self.profile, payload))
        self.assertEqual(first["scenes"], 1)
        second = bundle.apply_import(self.profile, bundle.import_bundle(self.profile, payload))
        self.assertEqual(second["scenes"], 0, "a skipped scene is not counted as written")
        self.assertEqual(len(scenes.load(self.profile)["scenes"]), 1)

    def test_an_undone_import_leaves_a_scene_that_predates_it(self):
        # Skipping rather than overwriting is what makes undo safe: a scene the
        # person wrote before importing must survive "undo this import". The
        # second bundle carries the same scene plus a join the graph does not
        # have yet, so the undo has something of its own to take away.
        first = self._bundle(edges=[self._wire(_edge("t_order", "id", "t_line", "order_id"))], scenes_list=[_scene(name="kept")])
        bundle.apply_import(self.profile, bundle.import_bundle(self.profile, first))
        second = self._bundle(
            edges=[
                self._wire(_edge("t_order", "id", "t_line", "order_id")),
                self._wire(_edge("t_payment", "order_id", "t_order", "id")),
            ],
            scenes_list=[_scene(name="kept")],
        )
        plan = bundle.import_bundle(self.profile, second)
        self.assertEqual(plan["scenes"], 0, "the known scene is not written again")
        self.assertEqual(plan["imported"], 1, "the new join still arrives")
        bundle.apply_import(self.profile, plan)
        bundle.apply_import(self.profile, bundle.undo_import(self.profile, plan["importId"]))
        names = [item.get("name") for item in scenes.load(self.profile)["scenes"]]
        self.assertEqual(names, ["kept"], f"undo took away a scene it did not add: {names}")

    def test_a_written_document_is_private_on_posix(self):
        if os.name == "nt":
            self.skipTest("POSIX permission bits are not meaningful on Windows")
        relations.save(self.profile, relations._blank(self.profile))
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        bundle.apply_import(self.profile, result)
        for path in (relations.path_of(self.profile), scenes.path_of(self.profile)):
            self.assertEqual(path.stat().st_mode & 0o077, 0, f"{path.name} is readable by others")

    def test_a_failed_second_write_leaves_no_temp_files(self):
        original_replace = bundle.os.replace
        calls = {"n": 0}

        def _fail_on_second(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full")
            return original_replace(src, dst)

        relations.save(self.profile, relations._blank(self.profile))
        scenes.save(self.profile, scenes._blank(self.profile))
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        bundle.os.replace = _fail_on_second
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
        scenes.save(self.profile, scenes._blank(self.profile))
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
        scenes.save(self.profile, scenes._blank(self.profile))
        preview = bundle.import_bundle(self.profile, payload)
        result = bundle.import_bundle(self.profile, payload, expected_revision=preview["revision"])
        self.assertFalse(result["stalePreview"])

    def test_an_import_does_not_swallow_a_proposal_that_landed_after_the_plan(self):
        relations.save(self.profile, relations._blank(self.profile))
        scenes.save(self.profile, scenes._blank(self.profile))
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
        scenes.save(self.profile, scenes._blank(self.profile))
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
        scenes.save(self.profile, scenes._blank(self.profile))
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire]))
        bundle.apply_import(self.profile, result)
        plan = bundle.undo_import(self.profile, result["importId"])
        self.assertRegex(plan.get("revision") or "", r"^[0-9a-f]{12}$")
        self.assertEqual(
            plan["revision"],
            bundle._revision(relations.load(self.profile), scenes.load(self.profile)),
        )

    def test_an_undo_does_not_swallow_a_proposal_that_landed_after_the_plan(self):
        relations.save(self.profile, relations._blank(self.profile))
        scenes.save(self.profile, scenes._blank(self.profile))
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

    def test_a_failed_second_write_leaves_both_files_unchanged(self):
        original_replace = bundle.os.replace
        calls = {"n": 0}

        def _fail_on_second(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full")
            return original_replace(src, dst)

        relations.save(self.profile, relations._blank(self.profile))
        scenes.save(self.profile, scenes._blank(self.profile))
        before = (relations.path_of(self.profile).read_bytes(), scenes.path_of(self.profile).read_bytes())
        wire = self._wire(_edge("t_order", "id", "t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._bundle(edges=[wire], scenes_list=[_scene()]))
        bundle.os.replace = _fail_on_second
        try:
            with self.assertRaises(OSError):
                bundle.apply_import(self.profile, result)
        finally:
            bundle.os.replace = original_replace
        self.assertEqual((relations.path_of(self.profile).read_bytes(), scenes.path_of(self.profile).read_bytes()), before)


class StatusFromCatalog(unittest.TestCase):
    """Trust is local: a shared status is a hint, checked against a local catalog.

    The catalog is a *cached* table/column directory passed in by the caller. No
    connection is opened here. With no catalog the reader cannot compare, so all
    edges arrive pending with a reason the panel can show.
    """

    def setUp(self):
        self.saved = dict(os.environ)
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = str(self.tmp.name)
        self.profile = {"id": "trace-demo", "kind": "gauss"}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def _catalog(self):
        return {
            "savedAt": bundle._now(),
            "tables": {
                "t_order": {"columns": {"id": "integer", "code": "character varying(16)"}},
                "t_line": {"columns": {"order_id": "integer", "sku": "character varying(32)"}},
            }
        }

    def _wire(self, status, frm=("t_order", "id"), to=("t_line", "order_id")):
        edge = _edge(frm[0], frm[1], to[0], to[1], status=status)
        wire = {
            "from": dict(edge["from"]),
            "to": dict(edge["to"]),
            "condition": None,
            "note": None,
            "places": [],
            "status": status,
        }
        return wire

    def _payload(self, *wires):
        return {"schemaVersion": bundle.SCHEMA_VERSION, "edges": list(wires), "scenes": []}

    def test_no_catalog_means_all_pending_with_a_reason(self):
        result = bundle.import_bundle(self.profile, self._payload(self._wire("trusted")))
        edge = result["relationsDoc"]["edges"][0]
        self.assertEqual(edge["status"], "pending")
        self.assertFalse(result.get("catalogChecked"))
        self.assertTrue(result.get("catalogHint"))
        self.assertTrue(any(item.get("reason") == "not_checked" for item in result.get("downgraded", [])))

    def test_catalog_checked_confirmed_stays_confirmed_with_zero_count(self):
        wire = self._wire("confirmed")
        wire["stats"] = {"confirmCount": 3}
        result = bundle.import_bundle(self.profile, self._payload(wire), catalog=self._catalog())
        edge = result["relationsDoc"]["edges"][0]
        self.assertTrue(result.get("catalogChecked"))
        self.assertEqual(edge["status"], "confirmed")
        self.assertEqual(edge["stats"]["confirmCount"], 0)
        self.assertEqual(result.get("downgraded"), [])

    def test_catalog_checked_trusted_becomes_confirmed(self):
        result = bundle.import_bundle(self.profile, self._payload(self._wire("trusted")), catalog=self._catalog())
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "confirmed")

    def test_pending_stays_pending_even_with_catalog(self):
        result = bundle.import_bundle(self.profile, self._payload(self._wire("pending")), catalog=self._catalog())
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "pending")

    def test_missing_table_is_pending_with_a_reason(self):
        wire = self._wire("trusted", frm=("t_order", "id"), to=("t_ghost", "order_id"))
        result = bundle.import_bundle(self.profile, self._payload(wire), catalog=self._catalog())
        edge = result["relationsDoc"]["edges"][0]
        self.assertEqual(edge["status"], "pending")
        self.assertTrue(edge.get("stale"))
        self.assertTrue(any(item.get("reason") == "missing_table" for item in result.get("downgraded", [])))

    def test_missing_column_is_pending_with_a_reason(self):
        wire = self._wire("trusted", frm=("t_order", "id"), to=("t_line", "no_such_col"))
        result = bundle.import_bundle(self.profile, self._payload(wire), catalog=self._catalog())
        edge = result["relationsDoc"]["edges"][0]
        self.assertEqual(edge["status"], "pending")
        self.assertTrue(any(item.get("reason") == "missing_column" for item in result.get("downgraded", [])))

    def test_type_incompatible_is_pending_with_a_reason(self):
        wire = self._wire("trusted", frm=("t_order", "code"), to=("t_line", "order_id"))
        result = bundle.import_bundle(self.profile, self._payload(wire), catalog=self._catalog())
        edge = result["relationsDoc"]["edges"][0]
        self.assertEqual(edge["status"], "pending")
        self.assertTrue(any(item.get("reason") == "type_incompatible" for item in result.get("downgraded", [])))

    def test_catalog_lookup_is_case_insensitive(self):
        wire = self._wire("confirmed", frm=("T_ORDER", "ID"), to=("T_LINE", "ORDER_ID"))
        result = bundle.import_bundle(self.profile, self._payload(wire), catalog=self._catalog())
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "confirmed")

    def test_toggle_pending_all_forces_everything_pending(self):
        result = bundle.import_bundle(
            self.profile, self._payload(self._wire("trusted")), catalog=self._catalog(), respect_status=False
        )
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "pending")
        self.assertTrue(any(item.get("reason") == "pending_all" for item in result.get("downgraded", [])))

    def test_rejected_with_condition_conflict_keeps_the_local_edge(self):
        wire = self._wire("rejected")
        wire["condition"] = "o.state = 'PAID'"
        local = [_edge("t_order", "id", "t_line", "order_id", condition="o.state = 'NEW'")]
        result = bundle.import_bundle(
            self.profile,
            self._payload(wire),
            relations_doc={"edges": local, "schemaVersion": relations.SCHEMA_VERSION},
            scenes_doc={"scenes": [], "schemaVersion": scenes.SCHEMA_VERSION},
            catalog=self._catalog(),
        )
        self.assertEqual(result["relationsDoc"]["edges"][0]["condition"], "o.state = 'NEW'")
        self.assertEqual(len(result["conflicts"]), 1)

    def test_a_catalog_cache_round_trips_and_missing_is_none(self):
        catalog = self._catalog()
        self.assertIsNone(store.load_catalog(self.profile))
        store.save_catalog(self.profile, catalog)
        loaded = store.load_catalog(self.profile)
        self.assertEqual(loaded["tables"], catalog["tables"])
        self.assertTrue(loaded.get("savedAt"), "a written cache carries its read time")

    def test_a_fresh_timestamped_catalog_keeps_a_confirmation(self):
        catalog = self._catalog()
        catalog["savedAt"] = bundle._now()
        result = bundle.import_bundle(self.profile, self._payload(self._wire("trusted")), catalog=catalog)
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "confirmed")
        self.assertFalse(result.get("catalogStale"))

    def test_a_catalog_without_a_timestamp_is_old_and_downgrades_with_a_reason(self):
        # A cache written before timestamps existed is honest about being old:
        # it cannot vouch for today's types, so nothing is promoted from it.
        catalog = self._catalog()
        catalog.pop("savedAt")
        result = bundle.import_bundle(self.profile, self._payload(self._wire("trusted")), catalog=catalog)
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "pending")
        self.assertTrue(result.get("catalogStale"))
        self.assertTrue(any(item.get("reason") == "stale_cache" for item in result.get("downgraded", [])))

    def test_a_seven_day_old_catalog_is_stale(self):
        import datetime

        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=8)).isoformat()
        catalog = self._catalog()
        catalog["savedAt"] = old
        result = bundle.import_bundle(self.profile, self._payload(self._wire("trusted")), catalog=catalog)
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "pending")
        self.assertTrue(result.get("catalogStale"))
        self.assertTrue(any(item.get("reason") == "stale_cache" for item in result.get("downgraded", [])))

    def test_a_recent_catalog_is_fresh_and_reports_its_age(self):
        catalog = self._catalog()
        catalog["savedAt"] = bundle._now()
        result = bundle.import_bundle(self.profile, self._payload(self._wire("trusted")), catalog=catalog)
        self.assertFalse(result.get("catalogStale"))
        self.assertEqual(result.get("catalogSavedAt"), catalog["savedAt"])


class SchemaAwarePreview(unittest.TestCase):
    """The cache is keyed by datasource + schema, so a lookup has an order.

    A table can live in more than one schema and carry different columns in each
    — a currency code as ``char(3)`` in one and ``integer`` in another. Taking
    either one silently would bind a join to a column it does not match, so the
    lookup tries the configured schema first, then the other cached schemas, and
    refuses to decide when they disagree: ``pending`` with ``ambiguous_schema``.
    """

    def setUp(self):
        import os
        import tempfile

        self.saved = os.environ.get("DB_MCP_RUNTIME")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name
        self.profile = {"id": "trace-demo", "kind": "gauss"}

    def tearDown(self):
        import os

        if self.saved is None:
            os.environ.pop("DB_MCP_RUNTIME", None)
        else:
            os.environ["DB_MCP_RUNTIME"] = self.saved
        self.tmp.cleanup()

    def _payload(self, status="confirmed"):
        wire = {
            "from": {"table": "t_order", "column": "id"},
            "to": {"table": "t_line", "column": "order_id"},
            "status": status,
        }
        return {"schemaVersion": bundle.SCHEMA_VERSION, "edges": [wire], "scenes": []}

    def _catalog(self, columns_line, stamp=None):
        return {
            "savedAt": stamp or bundle._now(),
            "tables": {
                "t_order": {"columns": {"id": "integer"}},
                "t_line": {"columns": dict(columns_line)},
            },
        }

    def test_the_configured_schema_is_asked_for_first(self):
        result = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=self._catalog({"order_id": "integer"}),
            schemas={"sales": self._catalog({"order_id": "integer"})},
            preferred_schema="sales",
        )
        self.assertEqual(result.get("catalogSchema"), "sales")
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "confirmed")

    def test_another_cached_schema_is_tried_when_the_first_lacks_the_table(self):
        result = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=None,
            schemas={"public": self._catalog({"order_id": "integer"})},
            preferred_schema="sales",
        )
        self.assertEqual(result.get("catalogSchema"), "public")
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "confirmed")

    def test_disagreeing_columns_across_schemas_are_ambiguous_not_a_guess(self):
        result = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=self._catalog({"order_id": "character varying(8)"}),
            schemas={"sales": self._catalog({"order_id": "integer"})},
            preferred_schema="public",
        )
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "pending")
        reasons = [item.get("reason") for item in result.get("downgraded", [])]
        self.assertIn("ambiguous_schema", reasons)

    def test_agreement_across_schemas_is_not_ambiguous(self):
        result = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=self._catalog({"order_id": "integer"}),
            schemas={"sales": self._catalog({"order_id": "integer"})},
            preferred_schema="public",
        )
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "confirmed")

    def test_a_table_no_cached_schema_holds_is_still_missing(self):
        empty = {"savedAt": bundle._now(), "tables": {"t_order": {"columns": {"id": "integer"}}}}
        result = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=empty,
            schemas={"sales": empty},
            preferred_schema="public",
        )
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "pending")
        reasons = [item.get("reason") for item in result.get("downgraded", [])]
        self.assertIn("missing_table", reasons)

    def test_a_table_whose_stamp_is_old_downgrades_even_when_the_file_is_new(self):
        import datetime

        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=30)).isoformat()
        catalog = self._catalog({"order_id": "integer"})
        catalog["tables"]["t_line"]["readAt"] = old
        result = bundle.import_bundle(self.profile, self._payload(), catalog=catalog)
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "pending")
        reasons = [item.get("reason") for item in result.get("downgraded", [])]
        self.assertIn("stale_cache", reasons)

    def test_a_table_stamp_is_compared_on_its_own_not_on_the_file_stamp(self):
        catalog = self._catalog({"order_id": "integer"})
        catalog["tables"]["t_line"]["readAt"] = bundle._now()
        result = bundle.import_bundle(self.profile, self._payload(), catalog=catalog)
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "confirmed")

    def test_a_column_only_another_schema_holds_is_named_not_adopted(self):
        # The configured schema knows both tables but not `t_line.order_id`; the
        # `sales` cache holds that column. Switching to `sales` would silently
        # answer from a schema the caller did not configure, so the answer is
        # "pending" with a reason that names where the column was seen.
        result = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=self._catalog({"sku": "text"}),
            schemas={"sales": self._catalog({"order_id": "integer"})},
            preferred_schema="public",
        )
        edge = result["relationsDoc"]["edges"][0]
        self.assertEqual(edge["status"], "pending")
        reasons = [item.get("reason") for item in result.get("downgraded", [])]
        self.assertIn("column_in_other_schema", reasons)
        self.assertEqual(result.get("catalogSchema"), "public", "the configured schema stays the answer")
        self.assertIn("sales", json.dumps(result, ensure_ascii=False), "the reason names the schema")
        # The schema name is data, not prose: the panel has to be able to point at
        # it without parsing a sentence, so it travels in `detail`.
        self.assertEqual(edge.get("downgradeDetail"), "sales", "the edge carries the schema")
        entry = [item for item in result["downgraded"] if item.get("reason") == "column_in_other_schema"][0]
        self.assertEqual(entry.get("detail"), "sales", "the plan entry carries the schema")

    def test_a_column_two_other_schemas_hold_names_both_of_them(self):
        # With the column in `sales` and in `archive`, naming only the first one
        # found would be a half-truth: the reader would go to `sales` and find the
        # join still not working in `archive`. Both are listed, in a stable order.
        result = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=self._catalog({"sku": "text"}),
            schemas={
                "sales": self._catalog({"order_id": "integer"}),
                "archive": self._catalog({"order_id": "bigint"}),
            },
            preferred_schema="public",
        )
        edge = result["relationsDoc"]["edges"][0]
        self.assertEqual(edge["status"], "pending")
        entry = [item for item in result["downgraded"] if item.get("reason") == "column_in_other_schema"][0]
        self.assertEqual(entry.get("detail"), "archive, sales", "every schema holding the column is named")
        self.assertEqual(edge.get("downgradeDetail"), "archive, sales")
        self.assertEqual(result.get("catalogSchema"), "public", "the configured schema still answers")

    def test_the_schema_list_does_not_depend_on_cache_insertion_order(self):
        # Two caches in the other order must produce the same sentence, otherwise
        # the message changes between two identical runs.
        first = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=self._catalog({"sku": "text"}),
            schemas={
                "sales": self._catalog({"order_id": "integer"}),
                "archive": self._catalog({"order_id": "bigint"}),
            },
            preferred_schema="public",
        )
        second = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=self._catalog({"sku": "text"}),
            schemas={
                "archive": self._catalog({"order_id": "bigint"}),
                "sales": self._catalog({"order_id": "integer"}),
            },
            preferred_schema="public",
        )
        pick = lambda result: [
            item.get("detail") for item in result["downgraded"] if item.get("reason") == "column_in_other_schema"
        ]
        self.assertEqual(pick(first), pick(second))

    def test_a_column_no_cached_schema_holds_is_plainly_missing(self):
        # Neither schema carries the column: this is not a schema question at all.
        result = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=self._catalog({"sku": "text"}),
            schemas={"sales": self._catalog({"sku": "text"})},
            preferred_schema="public",
        )
        reasons = [item.get("reason") for item in result.get("downgraded", [])]
        self.assertIn("missing_column", reasons)

    def test_two_schemas_with_different_column_sets_do_not_merge(self):
        # `t_line` carries sku in `public` and order_id in `sales`. A reader that
        # unioned the two would think this table holds both columns and confirm a
        # join the configured schema cannot serve.
        result = bundle.import_bundle(
            self.profile,
            self._payload(),
            catalog=self._catalog({"sku": "text"}),
            schemas={"sales": self._catalog({"order_id": "integer"})},
            preferred_schema="public",
        )
        sales = self._catalog({"order_id": "integer"})
        self.assertIsNone(
            bundle._schema_columns(sales, "t_line", "sku"),
            "a cache only claims the columns it read itself",
        )
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "pending")
        reasons = [item.get("reason") for item in result.get("downgraded", [])]
        self.assertIn("column_in_other_schema", reasons)


class UnreadTables(unittest.TestCase):
    """Unknown and absent are different words, so the cache has to keep them apart.

    A refresh that timed out, gave up on its deadline, or failed did not learn
    that a table is absent — it only failed to look. Recording those tables under
    ``unread`` lets a preview say "not checked" instead of "missing table", which
    is the difference between "your join is wrong" and "look again".
    """

    def setUp(self):
        import os
        import tempfile

        self.saved = os.environ.get("DB_MCP_RUNTIME")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name
        self.profile = {"id": "trace-demo", "kind": "gauss"}

    def tearDown(self):
        import os

        if self.saved is None:
            os.environ.pop("DB_MCP_RUNTIME", None)
        else:
            os.environ["DB_MCP_RUNTIME"] = self.saved
        self.tmp.cleanup()

    def _payload(self):
        wire = {
            "from": {"table": "t_order", "column": "id"},
            "to": {"table": "t_line", "column": "order_id"},
            "status": "confirmed",
        }
        return {"schemaVersion": bundle.SCHEMA_VERSION, "edges": [wire], "scenes": []}

    def _catalog(self, unread=()):
        return {
            "savedAt": bundle._now(),
            "unread": list(unread),
            "tables": {"t_order": {"columns": {"id": "integer"}}},
        }

    def test_a_table_the_refresh_never_read_is_not_checked(self):
        result = bundle.import_bundle(self.profile, self._payload(), catalog=self._catalog(["t_line"]))
        self.assertEqual(result["relationsDoc"]["edges"][0]["status"], "pending")
        reasons = [item.get("reason") for item in result.get("downgraded", [])]
        self.assertIn("not_checked", reasons)
        self.assertNotIn("missing_table", reasons)

    def test_a_table_that_was_read_and_absent_is_still_missing(self):
        result = bundle.import_bundle(self.profile, self._payload(), catalog=self._catalog([]))
        reasons = [item.get("reason") for item in result.get("downgraded", [])]
        self.assertIn("missing_table", reasons)

    def test_the_plan_lists_what_was_not_checked(self):
        result = bundle.import_bundle(self.profile, self._payload(), catalog=self._catalog(["t_line"]))
        self.assertEqual(result.get("catalogNotChecked"), ["t_line"])

    def test_a_table_read_later_stops_being_unread(self):
        import store

        store.save_catalog(self.profile, self._catalog(["t_line"]))
        store.save_catalog(self.profile, {"tables": {"t_line": {"columns": {"order_id": "integer"}}}}, read=[("t_line", {"order_id": "integer"})])
        loaded = store.load_catalog(self.profile)
        self.assertNotIn("t_line", loaded.get("unread") or [], "reading a table clears its unread mark")


if __name__ == "__main__":
    unittest.main(verbosity=2)
