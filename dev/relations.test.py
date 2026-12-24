"""Regression tests for `server/relations.py`, the per-datasource relation graph.

The bug this guards against: an edge the user confirmed by hand used to be lost
the next time the catalog was re-read, and a rejected edge used to be impossible
to reopen — both make the graph something the user cannot trust as their own.

The module writes under `store.runtime_dir()`, so every test points
`DB_MCP_RUNTIME` at a temporary directory. Run it through `dev/engines.test.mjs`
(`npm run test:engines`), which picks the right interpreter.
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
# `relations.py` reaches `import store`, which is how `main.py` imports it too.
sys.path.insert(0, str(PACKAGE / "server"))
SPEC = importlib.util.spec_from_file_location("db_mcp_relations", PACKAGE / "server" / "relations.py")
relations = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(relations)


def source(identity: str = "shop") -> dict:
    return {"id": identity, "name": identity, "kind": "sqlite", "config": {}, "readOnly": True}


def fk(table, column, ref_table, ref_column, name=None) -> dict:
    return {"table": table, "column": column, "refTable": ref_table, "refColumn": ref_column, "name": name}


class RelationGraph(unittest.TestCase):
    def setUp(self):
        self.saved = os.environ.get("DB_MCP_RUNTIME")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("DB_MCP_RUNTIME", None)
        else:
            os.environ["DB_MCP_RUNTIME"] = self.saved
        self.tmp.cleanup()

    def _file(self, identity: str = "shop") -> Path:
        return Path(self.tmp.name) / "relations" / f"{identity}.json"

    # -- storage -----------------------------------------------------------



    def test_a_corrupt_file_is_reported_rather_than_reset(self):
        # Silently starting over would discard edges the user confirmed by hand.
        target = self._file()
        target.parent.mkdir(parents=True)
        target.write_text("{not json", encoding="utf-8")
        with self.assertRaises(Exception) as caught:
            relations.list_edges(source())
        self.assertEqual(getattr(caught.exception, "code", None), "infra_error")

    def test_two_datasources_do_not_share_a_graph(self):
        relations.propose(source("shop"), "a", "id", "b", "id")
        self.assertEqual(len(relations.list_edges(source("shop"))["edges"]), 1)
        self.assertEqual(len(relations.list_edges(source("crm"))["edges"]), 0)

    def test_an_inline_source_gets_its_own_file(self):
        inline = {"id": None, "name": "inline test", "kind": "sqlite", "config": {"file": "x.db"}}
        relations.propose(inline, "a", "id", "b", "id")
        files = list((Path(self.tmp.name) / "relations").glob("inline-*.json"))
        self.assertEqual(len(files), 1)

    # -- proposing ---------------------------------------------------------


    def test_proposing_the_same_pair_twice_updates_one_edge(self):
        first = relations.propose(source(), "t_trans", "order_id", "t_order", "id")
        second = relations.propose(source(), "t_trans", "order_id", "t_order", "id", note="order lookup")
        self.assertFalse(second["created"])
        self.assertEqual(first["edge"]["id"], second["edge"]["id"])
        self.assertEqual(len(relations.list_edges(source())["edges"]), 1)
        self.assertEqual(second["edge"]["note"], "order lookup")

    def test_the_id_ignores_case_so_one_join_cannot_become_two(self):
        first = relations.propose(source(), "T_TRANS", "ORDER_ID", "T_ORDER", "ID")
        second = relations.propose(source(), "t_trans", "order_id", "t_order", "id")
        self.assertEqual(first["edge"]["id"], second["edge"]["id"])
        self.assertEqual(len(relations.list_edges(source())["edges"]), 1)

    def test_an_incomplete_endpoint_is_a_user_error(self):
        with self.assertRaises(Exception) as caught:
            relations.propose(source(), "t_trans", "", "t_order", "id")
        self.assertEqual(getattr(caught.exception, "code", None), "user_error")

    # -- discovery ---------------------------------------------------------



    def test_discovery_never_weakens_the_source_of_an_edge(self):
        relations.propose(source(), "t_trans", "order_id", "t_order", "id")
        relations.import_edges(source(), [fk("t_trans", "order_id", "t_order", "id")])
        weaker = relations.import_edges(
            source(),
            [{"table": "t_trans", "column": "order_id", "refTable": "t_order", "refColumn": "id"}],
            source="audit_mined",
        )
        self.assertEqual(weaker["edges"][0]["source"], "fk", "a mined guess must not overwrite a declared key")



    def test_discovery_skips_a_row_it_cannot_use(self):
        result = relations.import_edges(source(), [{"table": "a", "column": None, "refTable": "b", "refColumn": "id"}])
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["imported"], 0)

    # -- where the edge was read ------------------------------------------

    def test_a_scanned_edge_keeps_the_places_it_was_read_from(self):
        row = fk("t_trans", "order_id", "t_order", "id")
        row["places"] = ["src/main/resources/mapper/OrderMapper.xml:12", "src/main/java/A.java:40"]
        edge = relations.import_edges(source(), [row], source="audit_mined")["edges"][0]
        self.assertEqual(edge["places"], row["places"])

    def test_a_second_scan_merges_new_places_instead_of_replacing_them(self):
        first = fk("t_trans", "order_id", "t_order", "id")
        first["places"] = ["mapper/A.xml:3"]
        relations.import_edges(source(), [first], source="audit_mined")
        second = fk("t_trans", "order_id", "t_order", "id")
        second["places"] = ["mapper/B.xml:9", "mapper/A.xml:3"]
        edge = relations.import_edges(source(), [second], source="audit_mined")["edges"][0]
        self.assertEqual(edge["places"], ["mapper/A.xml:3", "mapper/B.xml:9"], "a place already known is not repeated")

    def test_places_are_bounded_so_one_edge_cannot_grow_forever(self):
        row = fk("t_trans", "order_id", "t_order", "id")
        row["places"] = [f"mapper/A.xml:{index}" for index in range(40)]
        edge = relations.import_edges(source(), [row], source="audit_mined")["edges"][0]
        self.assertLessEqual(len(edge["places"]), relations.PLACES_LIMIT)

    def test_an_edge_without_places_carries_an_empty_list(self):
        edge = relations.import_edges(source(), [fk("t_trans", "order_id", "t_order", "id")])["edges"][0]
        self.assertEqual(edge["places"], [])

    def test_a_hand_proposal_says_nothing_about_where_it_was_read(self):
        edge = relations.propose(source(), "t_trans", "order_id", "t_order", "id")["edge"]
        self.assertEqual(edge["places"], [])

    # -- two schemas that share a table name -------------------------------

    def test_the_same_join_in_two_schemas_is_two_edges(self):
        # A warehouse keeps `archive.sales_order` beside the live `sales` one and
        # declares `sales_order.customer_id -> customer.id` once per schema. Keying
        # the edge on the bare names collapsed them: the second discovery found the
        # first schema's edge, counted it `skipped`, and the archive copy was never
        # in the graph at all.
        result = relations.import_edges(
            source(),
            [
                fk("sales_order", "customer_id", "customer", "id"),
                {
                    "table": "sales_order", "column": "customer_id", "schema": "sales",
                    "refTable": "customer", "refColumn": "id", "refSchema": "sales",
                },
                {
                    "table": "sales_order", "column": "customer_id", "schema": "archive",
                    "refTable": "customer", "refColumn": "id", "refSchema": "archive",
                },
            ],
        )
        self.assertEqual(result["imported"], 3, "an unqualified edge is its own edge")
        self.assertEqual(result["skipped"], 0)
        spelled = {f"{edge['from'].get('schema') or ''}.{edge['to'].get('schema') or ''}" for edge in result["edges"]}
        self.assertEqual(spelled, {".", "sales.sales", "archive.archive"})

    def test_a_schema_qualified_proposal_matches_its_imported_edge(self):
        relations.import_edges(
            source(),
            [
                {
                    "table": "sales_order", "column": "customer_id", "schema": "sales",
                    "refTable": "customer", "refColumn": "id", "refSchema": "sales",
                }
            ],
        )
        result = relations.propose(
            source(), "sales_order", "customer_id", "customer", "id",
            from_schema="sales", to_schema="sales",
        )
        self.assertFalse(result["created"], "proposing the join the catalog already declared updates it")
        self.assertEqual(len(relations.list_edges(source())["edges"]), 1)

    def test_a_qualified_table_name_is_split_on_propose(self):
        # `sales.customer` is the spelling list_tables printed, so it is what a
        # caller types; storing it as a table literally named `sales.customer`
        # would never match the edge discovery wrote.
        result = relations.propose(source(), "sales.sales_order", "customer_id", "sales.customer", "id")
        edge = result["edge"]
        self.assertEqual(edge["from"], {"table": "sales_order", "column": "customer_id", "schema": "sales"})
        self.assertEqual(edge["to"], {"table": "customer", "column": "id", "schema": "sales"})
        imported = relations.import_edges(
            source(),
            [
                {
                    "table": "sales_order", "column": "customer_id", "schema": "sales",
                    "refTable": "customer", "refColumn": "id", "refSchema": "sales",
                }
            ],
        )
        self.assertEqual(imported["imported"], 0, "the qualified proposal and the imported edge are one edge")

    def test_an_explicit_schema_argument_beats_a_prefix(self):
        result = relations.propose(
            source(), "other.sales_order", "customer_id", "customer", "id",
            from_schema="sales", to_schema="archive",
        )
        self.assertEqual(result["edge"]["from"]["schema"], "sales")
        self.assertEqual(result["edge"]["to"]["schema"], "archive")

    def test_an_unqualified_edge_still_matches_an_unqualified_proposal(self):
        # Every edge written before the graph could tell schemas apart names no
        # schema; a proposal that names none must land on the same edge.
        relations.import_edges(source(), [fk("t_trans", "order_id", "t_order", "id")])
        result = relations.propose(source(), "t_trans", "order_id", "t_order", "id", note="seen in the mapper")
        self.assertFalse(result["created"])
        self.assertEqual(result["edge"]["note"], "seen in the mapper")



    def test_an_edge_that_already_names_a_schema_is_never_rewritten(self):
        # The bare lookup must not match an edge that already belongs to another
        # schema: that is a different join over a different pair of tables.
        relations.import_edges(
            source(),
            [
                {
                    "table": "sales_order", "column": "customer_id", "schema": "archive",
                    "refTable": "customer", "refColumn": "id", "refSchema": "archive",
                }
            ],
        )
        result = relations.import_edges(
            source(),
            [
                {
                    "table": "sales_order", "column": "customer_id", "schema": "sales",
                    "refTable": "customer", "refColumn": "id", "refSchema": "sales",
                }
            ],
        )
        self.assertEqual(result["imported"], 1)
        schemas = sorted(edge["from"]["schema"] for edge in result["edges"])
        self.assertEqual(schemas, ["archive", "sales"])


    # -- filtering and counting --------------------------------------------


    def test_an_unknown_filter_is_a_user_error(self):
        for keyword, value in (("status", "maybe"), ("source", "guess")):
            with self.subTest(keyword=keyword):
                with self.assertRaises(Exception) as caught:
                    relations.list_edges(source(), **{keyword: value})
                self.assertEqual(getattr(caught.exception, "code", None), "user_error")

    def test_a_source_filter_selects_one_kind_of_edge(self):
        relations.import_edges(source(), [fk("a", "id", "b", "id")])
        relations.propose(source(), "c", "id", "d", "id")
        self.assertEqual(len(relations.list_edges(source(), source="manual")["edges"]), 1)
        self.assertEqual(len(relations.list_edges(source(), source="fk")["edges"]), 1)

    def test_the_listing_is_stable_and_can_be_capped(self):
        for table in ("c", "a", "b"):
            relations.propose(source(), table, "id", "z", "id")
        listed = relations.list_edges(source())
        self.assertEqual([edge["from"]["table"] for edge in listed["edges"]], ["a", "b", "c"])
        capped = relations.list_edges(source(), limit=2)
        self.assertEqual(len(capped["edges"]), 2)
        self.assertTrue(capped["truncated"])
        self.assertEqual(capped["total"], 3)

    # -- editing -----------------------------------------------------------

    def test_a_condition_can_be_set_and_cleared(self):
        edge = relations.propose(source(), "t_trans", "order_id", "t_order", "id")["edge"]
        set_result = relations.set_condition(source(), edge["id"], "status = 'POSTED'")
        self.assertTrue(set_result["changed"])
        self.assertEqual(set_result["edge"]["condition"], "status = 'POSTED'")
        cleared = relations.set_condition(source(), edge["id"], "   ")
        self.assertTrue(cleared["changed"])
        self.assertIsNone(cleared["edge"]["condition"])

    def test_setting_the_same_condition_twice_changes_nothing(self):
        edge = relations.propose(source(), "a", "id", "b", "id", condition="x = 1")["edge"]
        result = relations.set_condition(source(), edge["id"], "x = 1")
        self.assertFalse(result["changed"])
        self.assertEqual([entry["action"] for entry in result["edge"]["history"]], ["created"])

    def test_deleting_an_edge_removes_it(self):
        edge = relations.propose(source(), "a", "id", "b", "id")["edge"]
        removed = relations.delete_edge(source(), edge["id"])
        self.assertEqual(removed["deleted"]["id"], edge["id"])
        self.assertEqual(relations.list_edges(source())["edges"], [])

    def test_an_unknown_edge_id_is_a_user_error(self):
        for call in (
            lambda: relations.set_condition(source(), "e_nope", "x"),
            lambda: relations.delete_edge(source(), "e_nope"),
        ):
            with self.assertRaises(Exception) as caught:
                call()
            self.assertEqual(getattr(caught.exception, "code", None), "user_error")

    def test_history_is_bounded(self):
        edge = relations.propose(source(), "a", "id", "b", "id")["edge"]
        for index in range(60):
            relations.set_condition(source(), edge["id"], f"x = {index}")
        stored = relations.list_edges(source())["edges"][0]
        self.assertEqual(len(stored["history"]), relations.HISTORY_LIMIT)
        self.assertEqual(stored["history"][-1]["action"], "condition set")

    # -- feedback and the status machine -----------------------------------

    def _edge(self, **kwargs) -> dict:
        return relations.propose(source(), "t_trans", "order_id", "t_order", "id", **kwargs)["edge"]

    def _stored(self, edge_id: str) -> dict:
        return next(edge for edge in relations.list_edges(source())["edges"] if edge["id"] == edge_id)
















    def test_too_many_needs_a_known_reason(self):
        edge = self._edge()
        for reason in (None, "because"):
            with self.subTest(reason=reason):
                with self.assertRaises(Exception) as caught:
                    relations.feedback(source(), edge["id"], "too_many", reason=reason)
                self.assertEqual(getattr(caught.exception, "code", None), "user_error")

    def test_too_many_makes_the_edge_stale(self):
        edge = self._edge()
        result = relations.feedback(source(), edge["id"], "too_many", reason="needs_condition")
        self.assertEqual(result["edge"]["status"], "stale")
        self.assertEqual(result["edge"]["stats"]["lastFailure"]["reason"], "needs_condition")
        self.assertEqual(result["edge"]["stats"]["rejectCount"], 1)

    def test_missing_makes_the_edge_stale_too(self):
        edge = self._edge()
        result = relations.feedback(source(), edge["id"], "missing")
        self.assertEqual(result["edge"]["status"], "stale")
        self.assertEqual(result["edge"]["stats"]["lastFailure"]["verdict"], "missing")

    def test_irrelevant_puts_the_edge_on_the_blacklist(self):
        edge = self._edge()
        result = relations.feedback(source(), edge["id"], "irrelevant")
        self.assertEqual(result["edge"]["status"], "rejected")
        self.assertEqual(relations.list_edges(source(), status="rejected")["counts"]["rejected"], 1)

    def test_an_unknown_verdict_is_a_user_error(self):
        edge = self._edge()
        with self.assertRaises(Exception) as caught:
            relations.feedback(source(), edge["id"], "great")
        self.assertEqual(getattr(caught.exception, "code", None), "user_error")








class EdgeCost(unittest.TestCase):
    """What an edge costs to walk, and when that cost has to be asked about.

    The whole point of these numbers is to stop a trace from quietly scanning a
    ten-million-row table with no index. So the two decisions have to be separate:
    a big table with no index asks before running, and a fast edge earns trust
    whatever its index says. Mixing the two would either block every unindexed
    join or let one slow edge be trusted forever.
    """

    def setUp(self):
        self.saved = os.environ.get("DB_MCP_RUNTIME")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("DB_MCP_RUNTIME", None)
        else:
            os.environ["DB_MCP_RUNTIME"] = self.saved
        self.tmp.cleanup()

    def _edge(self, indexed=None, rows=None):
        return relations.propose(
            source(), "t_trans", "order_id", "t_order", "id", indexed=indexed, row_estimate=rows
        )["edge"]

    def _stored(self, edge_id: str) -> dict:
        return next(edge for edge in relations.list_edges(source())["edges"] if edge["id"] == edge_id)

    # -- recording the cost ------------------------------------------------

    def test_a_proposal_records_the_index_and_the_row_count(self):
        edge = self._edge(indexed=False, rows=4_000_000)
        self.assertIs(edge["stats"]["indexed"], False)
        self.assertEqual(edge["stats"]["rowEstimate"], 4_000_000)

    def test_a_proposal_without_figures_leaves_them_unknown(self):
        stats = self._edge()["stats"]
        self.assertIsNone(stats["indexed"])
        self.assertIsNone(stats["rowEstimate"])


    def test_rediscovery_carries_the_cost_onto_a_known_edge(self):
        edge = relations.propose(source(), "t_trans", "order_id", "t_order", "id")["edge"]
        row = {"table": "t_trans", "column": "order_id", "refTable": "t_order", "refColumn": "id", "indexed": True, "rowEstimate": 120}
        relations.import_edges(source(), [row], source="fk")
        stats = self._stored(edge["id"])["stats"]
        self.assertIs(stats["indexed"], True)
        self.assertEqual(stats["rowEstimate"], 120)

    # -- the trust badge ---------------------------------------------------



    def test_the_slowest_sample_decides(self):
        stats = {"confirmCount": 3, "rejectCount": 0, "avgFanout": 1.0, "timings": [1, relations.SLOW_MS, 1]}
        self.assertFalse(relations._earns_trust(stats))

    def test_the_timer_counts_whole_milliseconds(self):
        stats = relations._blank_edge(
            {"table": "a", "column": "b"}, {"table": "c", "column": "d"}, "manual", None
        )["stats"]
        relations._timed(stats, 12.4)
        relations._timed(stats, "nonsense")
        self.assertEqual(stats["timings"], [12])
        self.assertEqual(stats["lastMs"], 12)
        self.assertEqual(stats["avgMs"], 12.0)

    def test_trace_timings_land_on_the_edge_they_belong_to(self):
        edge = self._edge()
        relations.note_timings(source(), {edge["id"]: 40})
        relations.note_timings(source(), {edge["id"]: 60})
        stats = self._stored(edge["id"])["stats"]
        self.assertEqual(stats["timings"], [40, 60])
        self.assertEqual(stats["lastMs"], 60)
        self.assertEqual(stats["avgMs"], 50.0)

    def test_timings_for_an_unknown_edge_are_ignored(self):
        self.assertEqual(relations.note_timings(source(), {"e_nope": 10}), 0)

    # -- the full-scan gate ------------------------------------------------

    def test_a_big_unindexed_target_asks_first(self):
        self.assertTrue(relations.needs_confirm({"rowEstimate": relations.BIG_TABLE_ROWS, "indexed": False}))

    def test_a_big_indexed_target_does_not(self):
        self.assertFalse(relations.needs_confirm({"rowEstimate": relations.BIG_TABLE_ROWS, "indexed": True}))

    def test_a_small_unindexed_target_does_not(self):
        self.assertFalse(relations.needs_confirm({"rowEstimate": relations.BIG_TABLE_ROWS - 1, "indexed": False}))

    def test_an_unknown_row_count_never_blocks_the_walk(self):
        self.assertFalse(relations.needs_confirm({"rowEstimate": None, "indexed": False}))

    def test_an_unknown_index_never_blocks_the_walk(self):
        self.assertFalse(
            relations.needs_confirm({"rowEstimate": relations.BIG_TABLE_ROWS * 2, "indexed": None}),
            "blocking on a catalog we could not read would stop every trace",
        )


    def test_the_listing_carries_the_cost_without_being_asked(self):
        edge = self._edge(indexed=True, rows=10)
        listed = next(item for item in relations.list_edges(source())["edges"] if item["id"] == edge["id"])
        self.assertIn("cost", listed)
        self.assertIs(listed["cost"]["indexed"], True)
        self.assertFalse(listed["cost"]["needsConfirm"])


class CostSettings(unittest.TestCase):
    """The four cost thresholds are editable, so where they come from now matters.

    A value written by the panel has to reach the very next decision, without a
    restart — that is the whole point of moving them out of module constants. The
    other half is that a broken file cannot make the rules meaningless: a window
    of zero or a "slow" step of one millisecond would flip every edge, so every
    number is clamped into a range where it still says something.
    """

    def setUp(self):
        self.saved = os.environ.get("DB_MCP_RUNTIME")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name
        self.file = Path(self.tmp.name) / "settings.json"

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("DB_MCP_RUNTIME", None)
        else:
            os.environ["DB_MCP_RUNTIME"] = self.saved
        self.tmp.cleanup()

    def _write(self, payload) -> None:
        self.file.write_text(json.dumps(payload), encoding="utf-8")

    def test_the_defaults_apply_without_a_settings_file(self):
        self.assertEqual(relations.cost_settings(), dict(relations.COST_DEFAULTS))

    def test_a_written_value_reaches_the_next_decision(self):
        self._write({"cost": {"slowMs": 50, "bigTableRows": 2_000}})
        cost = relations.cost_settings()
        self.assertEqual(cost["slowMs"], 50)
        self.assertEqual(cost["bigTableRows"], 2_000)
        # 3_000 rows clears the new threshold, so this stats dict now asks.
        self.assertTrue(relations.needs_confirm({"rowEstimate": 3_000, "indexed": False}))

    def test_a_lowered_large_table_threshold_starts_asking_earlier(self):
        self.assertFalse(relations.needs_confirm({"rowEstimate": 20_000, "indexed": False}))
        self._write({"cost": {"bigTableRows": 10_000}})
        self.assertTrue(relations.needs_confirm({"rowEstimate": 20_000, "indexed": False}))



    def test_out_of_range_and_broken_values_fall_back(self):
        self._write(
            {
                "cost": {
                    "slowMs": 0,
                    "timingWindow": 999,
                    "trustSamples": "legacy value is ignored",
                    "bigTableRows": True,
                }
            }
        )
        cost = relations.cost_settings()
        self.assertEqual(cost["slowMs"], relations.COST_CAPS["slowMs"][0])
        self.assertEqual(cost["timingWindow"], relations.COST_CAPS["timingWindow"][1])
        self.assertNotIn("trustSamples", cost)
        self.assertEqual(cost["bigTableRows"], relations.COST_DEFAULTS["bigTableRows"])

    def test_a_broken_settings_file_falls_back_to_the_defaults(self):
        self.file.write_text("{ not json", encoding="utf-8")
        self.assertEqual(relations.cost_settings(), dict(relations.COST_DEFAULTS))


class RelationTrustModel(unittest.TestCase):
    """Correctness (verified + human approved) is separate from measured cost."""

    def setUp(self):
        self.saved = os.environ.get("DB_MCP_RUNTIME")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name
        self.profile = source()

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("DB_MCP_RUNTIME", None)
        else:
            os.environ["DB_MCP_RUNTIME"] = self.saved
        self.tmp.cleanup()

    def _propose(self, **kwargs):
        return relations.propose(self.profile, "orders", "customer_id", "customers", "id", **kwargs)["edge"]

    def _verified(self):
        edge = self._propose()
        return relations.record_verification(self.profile, edge["id"], {
            "valid": True, "reasons": [], "fromExists": True, "toExists": True,
            "fromColumn": "customer_id", "toColumn": "id",
            "fromType": "integer", "toType": "integer",
            "typeCompatible": True, "targetUnique": True,
            "provenance": ["database catalog"],
        })["edge"]

    def _invalid(self, edge_id):
        return relations.record_verification(self.profile, edge_id, {
            "valid": False, "reasons": ["target is not unique"], "targetUnique": False,
            "fromExists": True, "toExists": True, "provenance": ["database catalog"],
        })["edge"]

    def test_a_proposal_starts_as_candidate_without_trust(self):
        edge = self._propose()
        self.assertEqual(edge["status"], "candidate")
        self.assertIsNone(edge["verification"])
        self.assertIsNone(edge["approval"])
        self.assertEqual(edge["source"], "manual")

    def test_declared_fk_is_walkable_but_mined_sql_is_only_a_candidate(self):
        result = relations.import_edges(self.profile, [fk("orders", "customer_id", "customers", "id", "fk_orders_customer")])
        declared = result["edges"][0]
        self.assertEqual(declared["status"], "declared")
        self.assertEqual(declared["verification"]["checkedBy"], "catalog")
        mined = relations.import_edges(self.profile, [{
            "table": "lines", "column": "order_id", "refTable": "orders", "refColumn": "id",
            "sql": "select * from lines l join orders o on o.id = l.order_id",
        }], source="audit_mined")
        edge = next(item for item in mined["edges"] if item["from"]["table"] == "lines")
        self.assertEqual(edge["status"], "candidate")
        self.assertEqual(edge["source"], "audit_mined")
        self.assertEqual(edge["evidence"][0]["kind"], "audit_sql")

    def test_verification_is_recorded_by_the_server_and_never_approves(self):
        edge = self._propose()
        before = json.loads(json.dumps(edge["stats"]))
        result = relations.record_verification(self.profile, edge["id"], {
            "valid": True, "reasons": [], "targetUnique": True,
            "provenance": ["database catalog"], "checkedBy": "model",
            "status": "approved", "stats": {"hitCount": 99},
        })
        checked = result["edge"]
        self.assertEqual(checked["status"], "verified")
        self.assertEqual(checked["verification"]["checkedBy"], "server")
        self.assertIsNone(checked["approval"])
        self.assertEqual(checked["stats"], before)
        self.assertEqual(checked["stats"]["hitCount"], 0)

    def test_invalid_verification_marks_stale_and_blocks_approval(self):
        edge = self._propose()
        stale = self._invalid(edge["id"])
        self.assertEqual(stale["status"], "stale")
        self.assertFalse(stale["verification"]["valid"])
        self.assertIn("not unique", stale["verification"]["reasons"][0])
        with self.assertRaises(Exception) as caught:
            relations.approve(self.profile, edge["id"], reviewer="human")
        self.assertEqual(getattr(caught.exception, "code", None), "user_error")

    def test_only_a_human_can_approve_a_verified_edge(self):
        edge = self._verified()
        self.assertEqual(edge["status"], "verified")
        with self.assertRaises(Exception):
            relations.approve(self.profile, edge["id"], reviewer="model")
        approved = relations.approve(self.profile, edge["id"], reviewer="human", note="checked the invoice")
        self.assertEqual(approved["edge"]["status"], "approved")
        self.assertEqual(approved["edge"]["approval"]["approvedBy"], "human")
        self.assertEqual(approved["edge"]["approval"]["note"], "checked the invoice")
        again = relations.approve(self.profile, edge["id"], reviewer="human")
        self.assertFalse(again["changed"])

    def test_revocation_keeps_the_structural_verification(self):
        edge = self._verified()
        relations.approve(self.profile, edge["id"], reviewer="host")
        revoked = relations.revoke(self.profile, edge["id"], reason="not this workflow")["edge"]
        self.assertEqual(revoked["status"], "verified")
        self.assertIsNone(revoked["approval"])
        self.assertTrue(revoked["verification"]["valid"])
        with self.assertRaises(Exception):
            relations.revoke(self.profile, edge["id"])

    def test_changing_the_condition_revokes_approval(self):
        edge = self._verified()
        relations.approve(self.profile, edge["id"], reviewer="human")
        changed = relations.propose(
            self.profile, "orders", "customer_id", "customers", "id", condition="status = 'PAID'"
        )["edge"]
        self.assertEqual(changed["status"], "verified")
        self.assertEqual(changed["condition"], "status = 'PAID'")
        self.assertIsNone(changed["approval"])
        relations.approve(self.profile, edge["id"], reviewer="human")
        changed = relations.set_condition(self.profile, edge["id"], "status = 'OPEN'")["edge"]
        self.assertEqual(changed["status"], "verified")
        self.assertIsNone(changed["approval"])

    def test_observations_measure_cost_but_never_promote_trust(self):
        edge = self._propose()
        for _ in range(6):
            changed = relations.record_observations(self.profile, [{
                "edgeId": edge["id"], "status": "hit", "ms": 12, "rows": 1, "maxFanout": 1,
            }])
            self.assertEqual(changed, 1)
        current = relations.find(self.profile, edge["id"])[1]
        self.assertEqual(current["status"], "candidate")
        self.assertEqual(current["stats"]["hitCount"], 6)
        self.assertEqual(current["stats"]["confirmCount"], 0)
        self.assertIsNone(current["verification"])
        relations.record_observations(self.profile, [{
            "edgeId": edge["id"], "status": "empty", "ms": 8, "rows": 0,
        }])
        current = relations.find(self.profile, edge["id"])[1]
        self.assertEqual(current["status"], "candidate")
        self.assertEqual(current["stats"]["emptyCount"], 1)
        self.assertEqual(current["stats"]["inconclusiveCount"], 1)
        self.assertEqual(current["stats"]["hitCount"], 6)

    def test_a_schema_failure_marks_trusted_edges_stale_without_erasing_verification(self):
        edge = self._verified()
        relations.approve(self.profile, edge["id"], reviewer="human")
        relations.record_observations(self.profile, [{
            "edgeId": edge["id"], "status": "invalid", "reason": "column orders.customer_id was dropped",
        }])
        current = relations.find(self.profile, edge["id"])[1]
        self.assertEqual(current["status"], "stale")
        self.assertIsNone(current["approval"])
        self.assertTrue(current["verification"]["valid"], "the old verification is historical, not rewritten")
        self.assertEqual(current["stats"]["inconclusiveCount"], 1)
        self.assertIn("dropped", current["stats"]["lastFailure"]["reason"])

    def test_timeout_is_inconclusive_and_leaves_approval_alone(self):
        edge = self._verified()
        relations.approve(self.profile, edge["id"], reviewer="human")
        relations.record_observations(self.profile, [{
            "edgeId": edge["id"], "status": "timeout", "reason": "cancelled",
        }])
        current = relations.find(self.profile, edge["id"])[1]
        self.assertEqual(current["status"], "approved")
        self.assertEqual(current["stats"]["hitCount"], 0)
        self.assertEqual(current["stats"]["timings"], [])
        self.assertEqual(current["stats"]["inconclusiveCount"], 1)

    def test_feedback_can_only_remove_trust(self):
        edge = self._verified()
        relations.approve(self.profile, edge["id"], reviewer="human")
        with self.assertRaises(Exception):
            relations.feedback(self.profile, edge["id"], "ok")
        with self.assertRaises(Exception):
            relations.feedback(self.profile, edge["id"], "too_many")
        stale = relations.feedback(self.profile, edge["id"], "too_many", reason="wrong_column")["edge"]
        self.assertEqual(stale["status"], "stale")
        self.assertIsNone(stale["approval"])
        self.assertTrue(stale["verification"]["valid"])
        self.assertEqual(stale["stats"]["rejectCount"], 1)
        # Re-verification is possible, but returns to verified for human review.
        checked = relations.record_verification(self.profile, edge["id"], {"valid": True, "reasons": []})["edge"]
        self.assertEqual(checked["status"], "verified")
        withdrawn = relations.feedback(self.profile, edge["id"], "withdrawn")["edge"]
        self.assertEqual(withdrawn["status"], "candidate")
        with self.assertRaises(Exception):
            relations.feedback(self.profile, edge["id"], "withdrawn")
        rejected = relations.feedback(self.profile, edge["id"], "irrelevant")["edge"]
        self.assertEqual(rejected["status"], "rejected")
        with self.assertRaises(Exception):
            relations.approve(self.profile, edge["id"], reviewer="human")

    def test_runtime_withdrawal_from_approved_returns_to_verified(self):
        edge = self._verified()
        relations.approve(self.profile, edge["id"], reviewer="human")
        withdrawn = relations.feedback(self.profile, edge["id"], "withdrawn")["edge"]
        self.assertEqual(withdrawn["status"], "verified")
        self.assertIsNone(withdrawn["approval"])

    def test_a_human_rejection_blocks_discovery_until_explicit_revisited_proposal(self):
        edge = self._propose()
        relations.reject(self.profile, edge["id"], reason="these ids are not related")
        again = relations.import_edges(self.profile, [{
            "table": "orders", "column": "customer_id", "refTable": "customers", "refColumn": "id",
            "sql": "select 1 from orders join customers on customers.id = orders.customer_id",
        }], source="audit_mined")
        self.assertEqual(again["skipped"], 1)
        self.assertEqual(relations.find(self.profile, edge["id"])[1]["status"], "rejected")
        reopened = self._propose(note="new data model proves this join")
        self.assertEqual(reopened["status"], "candidate")
        self.assertIsNone(reopened["verification"])
        self.assertEqual(reopened["stats"]["rejectCount"], 0)

    def test_new_sql_evidence_reopens_a_stale_mined_edge_but_not_an_approval(self):
        edge = self._propose()
        relations.feedback(self.profile, edge["id"], "missing")
        row = {
            "table": "orders", "column": "customer_id", "refTable": "customers", "refColumn": "id",
            "sql": "select * from orders join customers on id = customer_id",
        }
        result = relations.import_edges(self.profile, [row], source="audit_mined")
        reopened = relations.find(self.profile, edge["id"])[1]
        self.assertEqual(reopened["status"], "candidate")
        self.assertIsNone(reopened["verification"])
        self.assertGreaterEqual(result["updated"], 1)
        relations.import_edges(self.profile, [{
            "table": "orders", "column": "customer_id", "refTable": "customers", "refColumn": "id",
        }], source="audit_mined")
        self.assertEqual(relations.find(self.profile, edge["id"])[1]["status"], "candidate")

    def test_legacy_rows_are_migrated_without_auto_approval(self):
        raw = {
            "schemaVersion": 1,
            "edges": [
                {"id": "e1", "from": {"table": "a", "column": "b_id"}, "to": {"table": "b", "column": "id"},
                 "source": "manual", "status": "pending"},
                {"id": "e2", "from": {"table": "c", "column": "b_id"}, "to": {"table": "b", "column": "id"},
                 "source": "fk", "status": "pending"},
                {"id": "e3", "from": {"table": "d", "column": "b_id"}, "to": {"table": "b", "column": "id"},
                 "source": "manual", "status": "confirmed"},
                {"id": "e4", "from": {"table": "e", "column": "b_id"}, "to": {"table": "b", "column": "id"},
                 "source": "manual", "status": "trusted"},
            ],
        }
        path = relations.path_of(self.profile)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(raw), encoding="utf-8")
        edges = {edge["id"]: edge for edge in relations.load(self.profile)["edges"]}
        self.assertEqual(edges["e1"]["status"], "candidate")
        self.assertEqual(edges["e2"]["status"], "declared")
        self.assertEqual(edges["e3"]["status"], "verified")
        self.assertEqual(edges["e4"]["status"], "verified")
        self.assertEqual(edges["e3"]["stats"]["legacyStatus"], "confirmed")
        self.assertEqual(edges["e4"]["stats"]["legacyStatus"], "trusted")
        self.assertIsNone(edges["e3"]["approval"])
        self.assertEqual(relations.list_edges(self.profile, status="pending")["total"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
