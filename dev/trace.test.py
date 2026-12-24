"""Regression tests for `server/tracing.py`, the walker behind `trace_by_key`.

The cases that matter are the ones where a trace would otherwise look complete
but not be: a join nobody confirmed, a chain that stops halfway, a value with
more matches than the row cap, a table that appears twice in one walk. Each test
builds a real SQLite file, because the walker reads through `engines` and a stub
connection would not exercise the bound-parameter path at all.

Run it through `dev/engines.test.mjs` (`npm run test:engines`), which picks the
right interpreter.
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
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
    spec.loader.exec_module(module)
    return module


engines = _load("engines")
relations = _load("relations")
scenes = _load("scenes")
tracing = _load("tracing")


SCHEMA = """
create table t_order (id integer primary key, code text);
create table t_trans (id integer primary key, order_id integer references t_order(id), state text);
create table t_line (id integer primary key, trans_id integer references t_trans(id), sku text);
create table t_orphan (id integer primary key, note text);
create table t_node (id integer primary key, parent_id integer references t_node(id), name text);
create table t_left (id integer primary key, order_id integer);
create table t_right (id integer primary key, order_id integer);
create table t_shared (id integer primary key, name text, left_id integer, right_id integer);
create index t_order_code on t_order(code);
"""

SEED = """
insert into t_order (id, code) values (1, 'A001'), (2, 'A002');
insert into t_trans (id, order_id, state) values (10, 1, 'POSTED'), (11, 1, 'DRAFT'), (12, 2, 'POSTED');
insert into t_line (id, trans_id, sku) values (100, 10, 'SKU-1'), (101, 10, 'SKU-2'), (102, 11, 'SKU-3');
insert into t_orphan (id, note) values (1, 'nobody points here');
insert into t_node (id, parent_id, name) values (1, null, 'root'), (2, 1, 'child'), (3, 2, 'grandchild'), (4, 3, 'great');
insert into t_left (id, order_id) values (900, 1);
insert into t_right (id, order_id) values (910, 1);
insert into t_shared (id, name, left_id, right_id) values (500, 'via left', 900, null), (501, 'via right', null, 910);
"""


class _Walk(unittest.TestCase):
    """The fixture every walk test needs: a real SQLite file and a connection.

    Kept as a plain base so a subclass can add its own cases without inheriting
    (and re-running) every case of the main suite.
    """

    def setUp(self):
        self.saved = os.environ.get("DB_MCP_RUNTIME")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name
        self.path = Path(self.tmp.name) / "shop.db"
        seed = sqlite3.connect(str(self.path))
        try:
            seed.executescript(SCHEMA)
            seed.executescript(SEED)
            seed.commit()
        finally:
            seed.close()
        self.profile = {
            "id": "shop",
            "name": "shop",
            "kind": "sqlite",
            "config": {"file": str(self.path)},
            "readOnly": True,
        }
        self.connection, self.close = engines.connect(self.profile, None)

    def tearDown(self):
        self.close()
        if self.saved is None:
            os.environ.pop("DB_MCP_RUNTIME", None)
        else:
            os.environ["DB_MCP_RUNTIME"] = self.saved
        self.tmp.cleanup()

    # -- helpers -----------------------------------------------------------

    def _edge(self, from_table, from_column, to_table, to_column, status="approved"):
        """Record one edge and force its status, skipping the feedback stage."""
        status = {"confirmed": "approved", "trusted": "approved", "pending": "candidate"}.get(status, status)
        relations.propose(self.profile, from_table, from_column, to_table, to_column)
        doc = relations.load(self.profile)
        for edge in doc["edges"]:
            if (
                edge["from"]["table"] == from_table
                and edge["from"]["column"] == from_column
                and edge["to"]["table"] == to_table
                and edge["to"]["column"] == to_column
            ):
                edge["status"] = status
        relations.save(self.profile, doc)

    def _chain(self, status="approved"):
        self._edge("t_trans", "order_id", "t_order", "id", status)
        self._edge("t_line", "trans_id", "t_trans", "id", status)

    def _trace(self, value, **kwargs):
        return tracing.trace(self.profile, self.connection, value, **kwargs)


class TraceOnARealDatabase(_Walk):
    # -- the happy path ----------------------------------------------------

    def test_down_walks_into_the_rows_that_reference_it(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        self.assertTrue(result["entry"]["picked"])
        self.assertEqual(result["entry"]["table"], "t_order")
        tables = [step["table"] for step in result["steps"]]
        self.assertEqual(tables, ["t_order", "t_trans", "t_line"])
        self.assertEqual(result["summary"]["depthReached"], 2)
        self.assertTrue(all(step["status"] == "hit" for step in result["steps"]))

    def test_the_value_never_appears_in_the_sql_text(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id")
        for step in result["steps"]:
            self.assertNotIn("'1'", step["sql"])
            self.assertIn("?", step["sql"])
        self.assertEqual(result["steps"][0]["condition"]["binds"], [1])

    def test_a_quote_in_the_value_cannot_change_the_statement(self):
        self._chain()
        result = self._trace("1' or '1'='1", entry_table="t_order", entry_column="id")
        self.assertFalse(result["entry"]["picked"])
        self.assertEqual(result["steps"], [])
        self.assertIn("no_entry", [warning["code"] for warning in result["warnings"]])

    def test_up_walks_to_the_referenced_row(self):
        self._chain()
        result = self._trace("10", entry_table="t_trans", entry_column="id", direction="up")
        self.assertEqual([step["table"] for step in result["steps"]], ["t_trans", "t_order"])
        self.assertEqual(result["steps"][0]["rows"], 1)

    def test_both_finds_the_parent_and_the_children(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="both")
        tables = [step["table"] for step in result["steps"]]
        self.assertEqual(tables[0], "t_order")
        self.assertIn("t_trans", tables)
        self.assertIn("t_line", tables)

    # -- the edges that must not be followed ------------------------------

    def test_a_pending_edge_is_reported_but_not_walked(self):
        self._chain(status="pending")
        result = self._trace("1", entry_table="t_order", entry_column="id")
        self.assertEqual([step["table"] for step in result["steps"]], ["t_order"])
        self.assertEqual(len(result["pending"]), 1)
        self.assertEqual(result["pending"][0]["wouldReach"]["table"], "t_trans")
        self.assertIn("edges_pending", [warning["code"] for warning in result["warnings"]])

    def test_a_walk_with_nothing_confirmed_names_the_decision_not_discovery(self):
        # Regression: with every edge pending, the warning used to tell the caller
        # to "run discover_relations" — a step they had just finished. The advice
        # must name the real next move, and its own code so it is not confused with
        # a graph that holds no edges at all.
        self._chain(status="pending")
        result = self._trace("1", entry_table="t_order", entry_column="id")
        codes = [warning["code"] for warning in result["warnings"]]
        self.assertIn("edges_pending", codes)
        self.assertNotIn("no_edges", codes)
        message = next(w["message"] for w in result["warnings"] if w["code"] == "edges_pending")
        self.assertIn("verify_relation", message)
        self.assertIn("approve", message)
        self.assertNotIn("discover_relations", message)

    def test_a_graph_with_no_edges_still_points_at_discovery(self):
        result = self._trace("1", entry_table="t_order", entry_column="id")
        codes = [warning["code"] for warning in result["warnings"]]
        self.assertNotIn("edges_pending", codes)
        message = next(w["message"] for w in result["warnings"] if w["code"] == "no_edges")
        self.assertIn("discover_relations", message)

    def test_a_rejected_edge_is_not_followed(self):
        self._edge("t_trans", "order_id", "t_order", "id", status="rejected")
        result = self._trace("1", entry_table="t_order", entry_column="id")
        self.assertEqual([step["table"] for step in result["steps"]], ["t_order"])
        self.assertEqual(result["pending"], [])

    def test_the_pending_warning_and_the_pending_list_describe_the_same_edges(self):
        # Regression: the early no-entry path reported a count in its warning but
        # returned `pending: []`, so the panel said "N edges are waiting" directly
        # above an empty list. The warning counts every pending edge in the graph;
        # the list names the ones touching a table this attempt actually probed, so
        # the message says which of the two it is counting.
        self._chain(status="pending")
        result = self._trace("999", entry_table="t_order", entry_column="id")
        codes = [warning["code"] for warning in result["warnings"]]
        self.assertIn("no_entry", codes)
        self.assertIn("edges_pending", codes)
        message = next(w["message"] for w in result["warnings"] if w["code"] == "edges_pending")
        stated = int(message.split()[0])
        self.assertEqual(stated, 2, message)  # _chain() writes two pending edges
        self.assertIn("in this graph", message)
        self.assertGreaterEqual(stated, len(result["pending"]))
        self.assertEqual(
            [hint["edge"]["status"] for hint in result["pending"]],
            ["candidate"] * len(result["pending"]),
        )

    def test_a_trusted_edge_is_walked(self):
        self._chain(status="trusted")
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        self.assertEqual([step["table"] for step in result["steps"]], ["t_order", "t_trans", "t_line"])

    # -- chains that break ------------------------------------------------

    def test_a_broken_chain_says_where_it_stopped(self):
        self._chain()
        result = self._trace("2", entry_table="t_order", entry_column="id", direction="down")
        statuses = [(step["table"], step["status"]) for step in result["steps"]]
        self.assertEqual(statuses[0], ("t_order", "hit"))
        self.assertEqual(statuses[1], ("t_trans", "hit"))
        # Order 2 has one transaction, which has no lines: the third hop is empty.
        self.assertEqual(statuses[2], ("t_line", "empty"))
        self.assertEqual(result["steps"][2]["rows"], 0)
        self.assertEqual(result["stoppedAt"][0]["table"], "t_line")
        self.assertIn("0 rows", result["steps"][2]["note"])

    def test_a_value_nobody_holds_stops_at_the_entry(self):
        self._chain()
        result = self._trace("999", entry_table="t_order", entry_column="id")
        self.assertFalse(result["entry"]["picked"])
        self.assertIn("no_entry", [warning["code"] for warning in result["warnings"]])
        # The advice must not tell a caller who already named the column to name
        # it; it names what was searched and what to do instead.
        message = [item["message"] for item in result["warnings"] if item["code"] == "no_entry"][0]
        self.assertIn("t_order.id", message)
        self.assertNotIn("name the entry table", message)

    # -- limits -----------------------------------------------------------

    def test_a_crowded_table_is_truncated_and_says_so(self):
        self._chain()
        result = self._trace(
            "1",
            entry_table="t_order",
            entry_column="id",
            direction="down",
            max_rows_per_table=1,
        )
        trans = [step for step in result["steps"] if step["table"] == "t_trans"][0]
        self.assertTrue(trans["truncated"])
        self.assertEqual(trans["rows"], 1)
        self.assertIn("1 rows", trans["note"])

    def test_the_depth_cap_is_reported(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", max_depth=1)
        self.assertEqual([step["table"] for step in result["steps"]], ["t_order", "t_trans"])
        self.assertIn("depth_limit", [warning["code"] for warning in result["warnings"]])

    def test_the_depth_cap_is_one_line_naming_what_it_hid(self):
        """A cap is worth one line, and only for a table the walk never read.

        A graph with a cycle puts every step at the cap, so a warning per capped
        step would be several lines each naming a table already on screen.
        """
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", max_depth=1)
        warnings = [warning for warning in result["warnings"] if warning["code"] == "depth_limit"]
        self.assertEqual(len(warnings), 1)
        message = warnings[0]["message"]
        self.assertIn("t_line", message)
        self.assertNotIn("t_trans", message)
        self.assertIn("raise max_depth", message)

    def test_a_depth_cap_that_hid_nothing_says_nothing(self):
        """Deep enough to read everything: no cap warning at all."""
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", max_depth=5)
        self.assertNotIn("depth_limit", [warning["code"] for warning in result["warnings"]])

    def test_the_depth_cap_is_clamped(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", max_depth=99)
        self.assertLessEqual(result["summary"]["depthReached"], tracing.MAX_DEPTH_LIMIT)

    def test_an_unknown_direction_is_a_user_error(self):
        with self.assertRaises(Exception) as caught:
            self._trace("1", direction="sideways")
        self.assertEqual(getattr(caught.exception, "code", None), "user_error")

    def test_an_empty_value_is_a_user_error(self):
        with self.assertRaises(Exception) as caught:
            self._trace("   ")
        self.assertEqual(getattr(caught.exception, "code", None), "user_error")

    def test_a_named_column_that_does_not_exist_is_a_user_error(self):
        self._chain()
        with self.assertRaises(Exception) as caught:
            self._trace("1", entry_table="t_order", entry_column="nope")
        self.assertEqual(getattr(caught.exception, "code", None), "user_error")

    # -- probing without being told where to start ------------------------

    def test_it_finds_the_entry_without_being_told(self):
        self._chain()
        result = self._trace("1", direction="down")
        self.assertTrue(result["entry"]["picked"])
        # "1" lives in t_order.id, t_trans.id and t_trans.order_id, so which
        # table wins is a heuristic (the busiest one); what must hold is that
        # the picked column really is the first step and holds the value.
        self.assertTrue(result["steps"])
        first = result["steps"][0]
        self.assertEqual(first["table"], result["entry"]["table"])
        self.assertEqual(first["condition"]["column"], result["entry"]["column"])
        self.assertEqual(first["condition"]["binds"], [1])
        self.assertGreaterEqual(first["rows"], 1)
        # `candidates` lists what the probe actually tried before it hit, so the
        # picked column is always the last entry and the reasons are readable.
        tried = result["entry"]["candidates"]
        self.assertTrue(tried)
        self.assertEqual((tried[-1]["table"], tried[-1]["column"]), (result["entry"]["table"], result["entry"]["column"]))
        self.assertTrue(all(candidate["reason"] for candidate in tried))

    def test_the_entry_candidates_explain_themselves(self):
        self._chain()
        result = self._trace("1", direction="down")
        reasons = [candidate["reason"] for candidate in result["entry"]["candidates"]]
        self.assertTrue(reasons)
        self.assertTrue(all(isinstance(reason, str) and reason for reason in reasons))

    # -- cycles -----------------------------------------------------------

    def test_a_cycle_does_not_repeat_a_table_forever(self):
        self._chain()
        # A second edge back to the start: without the (table, column, value)
        # guard the walk would keep bouncing between the two tables.
        self._edge("t_order", "id", "t_trans", "id", status="confirmed")
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="both", max_depth=6)
        visited = [
            (step["table"], step["condition"]["column"], tuple(str(item) for item in step["condition"]["binds"]))
            for step in result["steps"]
        ]
        self.assertEqual(len(visited), len(set(visited)), visited)
        self.assertLessEqual(len(result["steps"]), tracing.MAX_STEPS)
        # The same (table, column) may legitimately come back with a different
        # value; the guard is per value, not per column.
        self.assertGreater(len({(table, column) for table, column, _ in visited}), 1)

    # -- self references ---------------------------------------------------

    def test_a_self_reference_walks_both_ways(self):
        # `t_node.parent_id -> t_node.id` touches one table on both sides. The
        # walker must see both halves, or a hierarchy can only be climbed or only
        # descended, never both.
        self._edge("t_node", "parent_id", "t_node", "id", status="confirmed")
        down = self._trace("1", entry_table="t_node", entry_column="id", direction="down", max_depth=4)
        self.assertEqual(down["summary"]["tablesHit"], 1, down["summary"])
        self.assertIn("parent_id", [step["condition"]["column"] for step in down["steps"]])
        self.assertGreaterEqual(down["steps"][-1]["depth"], 1)
        reached = [str(item) for step in down["steps"] for item in step["condition"]["binds"]]
        self.assertIn("2", reached, "the child must be reachable from the parent")

        up = self._trace("4", entry_table="t_node", entry_column="id", direction="up", max_depth=4)
        self.assertIn("id", [step["condition"]["column"] for step in up["steps"]])
        self.assertEqual(up["steps"][-1]["depth"], 3, "four rows means three hops to the root")

    def test_a_self_reference_does_not_walk_the_same_value_twice(self):
        self._edge("t_node", "parent_id", "t_node", "id", status="confirmed")
        result = self._trace("1", entry_table="t_node", entry_column="id", direction="both", max_depth=6)
        seen = [
            (step["table"], step["condition"]["column"], tuple(str(item) for item in step["condition"]["binds"]))
            for step in result["steps"]
        ]
        self.assertEqual(len(seen), len(set(seen)), seen)

    # -- conditions -------------------------------------------------------

    def test_a_condition_narrows_the_side_that_holds_the_value(self):
        relations.propose(
            self.profile,
            "t_trans",
            "order_id",
            "t_order",
            "id",
            condition="state = 'POSTED'",
        )
        doc = relations.load(self.profile)
        doc["edges"][0]["status"] = "approved"
        relations.save(self.profile, doc)
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        trans = [step for step in result["steps"] if step["table"] == "t_trans"][0]
        self.assertEqual(trans["condition"]["extra"], "state = 'POSTED'")
        self.assertEqual(trans["rows"], 1, "the DRAFT transaction must be filtered out")

    def test_a_condition_on_a_missing_column_falls_back_instead_of_failing(self):
        # A condition is a guess about a column that may not exist on this table.
        # The typo must cost the narrowing, not the whole trace.
        self._chain()
        doc = relations.load(self.profile)
        next(
            edge for edge in doc["edges"]
            if edge["from"]["table"] == "t_line" and edge["to"]["table"] == "t_trans"
        )["condition"] = "no_such_column = 1"
        relations.save(self.profile, doc)
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        self.assertNotIn("error", result, result.get("warnings"))
        line = [step for step in result["steps"] if step["table"] == "t_line"][0]
        self.assertEqual(line["status"], "hit")
        self.assertGreater(line["rows"], 0)
        self.assertIsNone(
            line["condition"]["extra"], "the step must report the statement that ran"
        )
        self.assertNotIn("no_such_column", line["sql"])
        codes = [warning["code"] for warning in result["warnings"]]
        self.assertIn("condition_failed", codes)

    def test_the_condition_is_not_applied_to_the_referenced_side(self):
        relations.propose(
            self.profile,
            "t_trans",
            "order_id",
            "t_order",
            "id",
            condition="state = 'POSTED'",
        )
        doc = relations.load(self.profile)
        doc["edges"][0]["status"] = "approved"
        relations.save(self.profile, doc)
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        order = [step for step in result["steps"] if step["table"] == "t_order"][0]
        self.assertIsNone(order["condition"]["extra"])

    # -- sampling ---------------------------------------------------------

    def test_a_sample_stays_small_and_prefers_the_keys(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        for step in result["steps"]:
            self.assertLessEqual(len(step["sample"]["rows"]), tracing.SAMPLE_ROWS)
            self.assertLessEqual(len(step["sample"]["columns"]), tracing.SAMPLE_COLUMNS)
            self.assertEqual(step["sample"]["columns"][0], "id", "the primary key leads the sample")

    def test_an_empty_step_carries_no_sample(self):
        self._chain()
        result = self._trace("2", entry_table="t_order", entry_column="id", direction="down")
        empty = [step for step in result["steps"] if step["status"] == "empty"][0]
        self.assertEqual(empty["sample"], {"columns": [], "rows": []})

    # -- the cost of a step ------------------------------------------------

    def _costly(self, indexed=False, rows=5_000_000):
        """Put a cost fact on the trans→order edge: an unindexed big target."""
        doc = relations.load(self.profile)
        edge = next(item for item in doc["edges"] if item["to"]["table"] == "t_order")
        edge["stats"]["indexed"] = indexed
        edge["stats"]["rowEstimate"] = rows
        relations.save(self.profile, doc)
        return edge["id"]

    def test_a_full_scan_is_not_run_without_permission(self):
        self._chain()
        edge_id = self._costly()
        result = self._trace("10", entry_table="t_trans", entry_column="id", direction="up")
        statuses = [(step["table"], step["status"]) for step in result["steps"]]
        self.assertEqual(statuses[0], ("t_trans", "hit"))
        self.assertEqual(statuses[1], ("t_order", "needs_confirm"), "the scan is asked about, not paid for")
        self.assertEqual(result["summary"]["needsConfirm"], 1)
        self.assertIn("needs_confirm", [warning["code"] for warning in result["warnings"]])
        self.assertEqual(result["stoppedAt"][0]["table"], "t_order")

    def test_the_stopped_step_carries_no_rows_and_no_statement(self):
        self._chain()
        self._costly()
        result = self._trace("10", entry_table="t_trans", entry_column="id", direction="up")
        stopped = [step for step in result["steps"] if step["status"] == "needs_confirm"][0]
        self.assertEqual(stopped["rows"], 0)
        self.assertEqual(stopped["sql"], "", "nothing ran, so there is no statement to report")
        self.assertEqual(stopped["sample"], {"columns": [], "rows": []})
        self.assertEqual(stopped["cost"]["rowEstimate"], 5_000_000)
        self.assertEqual(stopped["condition"]["binds"], [1], "the parent id the walk arrived with")

    def test_a_refused_scan_is_listed_as_a_target_to_confirm(self):
        # One trace collects every expensive hop it met, so the reader can decide
        # once. The list is what the panel turns into checkboxes: which join, what
        # it would cost, and why it is expensive.
        self._chain()
        edge_id = self._costly()
        result = self._trace("10", entry_table="t_trans", entry_column="id", direction="up")
        targets = result["confirmTargets"]
        self.assertEqual(len(targets), 1)
        target = targets[0]
        self.assertEqual(target["table"], "t_order")
        self.assertEqual(target["column"], "id")
        self.assertEqual(target["edge"], edge_id)
        self.assertEqual(target["rowEstimate"], 5_000_000)
        self.assertIn("no index", target["reason"])

    def test_no_confirmation_asked_means_an_empty_target_list(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        self.assertEqual(result["confirmTargets"], [])

    def test_approving_one_edge_runs_only_that_edge(self):
        # The list is a set of ids, not a switch: approving the hop the reader
        # ticked must not wave through a different expensive hop further on.
        self._chain()
        approved_id = self._costly()
        doc = relations.load(self.profile)
        for edge in doc["edges"]:
            edge["stats"]["indexed"] = False
            edge["stats"]["rowEstimate"] = 5_000_000
        relations.save(self.profile, doc)
        result = self._trace(
            "10",
            entry_table="t_trans",
            entry_column="id",
            direction="up",
            confirm_slow=[approved_id],
        )
        statuses = [(step["table"], step["status"]) for step in result["steps"]]
        self.assertEqual(statuses[1], ("t_order", "hit"), "the approved hop ran")
        approved = [step for step in result["steps"] if step["status"] == "hit" and step.get("confirmed")]
        self.assertTrue(approved, "the step says it was approved, not that it was free")

    def test_an_unapproved_edge_still_stops_the_walk(self):
        self._chain()
        self._costly()
        other = "e_not_this_one"
        result = self._trace(
            "10",
            entry_table="t_trans",
            entry_column="id",
            direction="up",
            confirm_slow=[other],
        )
        statuses = [(step["table"], step["status"]) for step in result["steps"]]
        self.assertEqual(statuses[1], ("t_order", "needs_confirm"), "an unknown id approves nothing")

    def test_an_approved_scan_that_times_out_is_marked_unfinished(self):
        # Approving a scan buys the attempt, not the answer: if the statement hits
        # its timeout the step must read as unfinished rather than as "0 rows".
        self._chain()
        edge_id = self._costly()
        real = tracing.engines.fetch_matching

        def explode(profile, connection, table, column, *args, **kwargs):
            # Only the expensive hop may fail: the entry probe runs through the same
            # call, and blowing that up would test "no entry" instead.
            if str(table).lower() == "t_order":
                raise tracing.engines.DbError("timeout", "canceling statement due to statement timeout")
            return real(profile, connection, table, column, *args, **kwargs)

        tracing.engines.fetch_matching = explode
        try:
            result = self._trace(
                "10",
                entry_table="t_trans",
                entry_column="id",
                direction="up",
                confirm_slow=[edge_id],
            )
        finally:
            tracing.engines.fetch_matching = real
        step = [item for item in result["steps"] if item["table"] == "t_order"][0]
        self.assertTrue(step.get("timedOut"), "a cut-short scan is not a zero-row answer")
        self.assertIn("statement timeout", str(step.get("note") or ""))

    def test_persistently_slow_samples_ask_even_with_a_small_table(self):
        # A small table that takes seconds every single time is worth asking about
        # just as much as a big one; the rule does not depend on the row estimate.
        self._chain()
        doc = relations.load(self.profile)
        edge = next(item for item in doc["edges"] if item["to"]["table"] == "t_order")
        edge["stats"]["indexed"] = True
        edge["stats"]["rowEstimate"] = 100
        edge["stats"]["timings"] = [1500, 1600, 1700]
        relations.save(self.profile, doc)
        result = self._trace("10", entry_table="t_trans", entry_column="id", direction="up")
        statuses = [(step["table"], step["status"]) for step in result["steps"]]
        self.assertEqual(statuses[1], ("t_order", "needs_confirm"), "indexed and small, but slow every time")
        self.assertIn("1000ms", result["confirmTargets"][0]["reason"])

    def test_confirm_slow_runs_the_scan(self):
        self._chain()
        self._costly()
        result = self._trace("10", entry_table="t_trans", entry_column="id", direction="up", confirm_slow=True)
        statuses = [(step["table"], step["status"]) for step in result["steps"]]
        self.assertEqual(statuses[1], ("t_order", "hit"))
        self.assertEqual(result["summary"]["needsConfirm"], 0)
        self.assertNotIn("needs_confirm", [warning["code"] for warning in result["warnings"]])

    def test_an_indexed_big_table_is_not_asked_about(self):
        self._chain()
        self._costly(indexed=True)
        result = self._trace("10", entry_table="t_trans", entry_column="id", direction="up")
        self.assertNotIn("needs_confirm", [step["status"] for step in result["steps"]])
        self.assertEqual(result["summary"]["needsConfirm"], 0)

    def test_a_small_unindexed_table_is_not_asked_about(self):
        self._chain()
        self._costly(indexed=False, rows=90)
        result = self._trace("10", entry_table="t_trans", entry_column="id", direction="up")
        self.assertNotIn("needs_confirm", [step["status"] for step in result["steps"]])

    def test_each_step_reports_how_long_it_took(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        for step in result["steps"]:
            self.assertIsInstance(step["ms"], int)
            self.assertGreaterEqual(step["ms"], 0)

    def test_a_trace_stores_its_timings_on_the_edge(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        walked = [step for step in result["steps"] if step.get("edge") and step["status"] in ("hit", "empty")]
        self.assertTrue(walked, "the walk has to travel an edge for a timing to land somewhere")
        listed = {edge["id"]: edge for edge in relations.list_edges(self.profile)["edges"]}
        for step in walked:
            stats = listed[step["edge"]["id"]]["stats"]
            self.assertTrue(stats["timings"], f"{step['table']} left no timing")
            self.assertEqual(stats["lastMs"], step["ms"])
            self.assertIsInstance(stats["avgMs"], float)


class ScenesNarrowTheWalk(_Walk):
    """A scene chooses which tables a walk may read; it must never hide the join."""

    def _scene(self, name, tables):
        return scenes.save_scene(self.profile, name, tables)["scene"]

    def test_a_scene_keeps_the_walk_inside(self):
        self._chain()
        scene = self._scene("orders only", ["t_order", "t_trans"])
        result = self._trace(
            "1",
            entry_table="t_order",
            entry_column="id",
            direction="down",
            scene=scene["id"],
        )
        self.assertEqual([step["table"] for step in result["steps"]], ["t_order", "t_trans"])
        self.assertEqual(result["scene"]["id"], scene["id"])
        self.assertEqual(result["summary"]["outside"], 1)
        self.assertEqual([item["table"] for item in result["outside"]], ["t_line"])

    def test_the_table_left_out_is_reported_not_silently_dropped(self):
        self._chain()
        scene = self._scene("orders only", ["t_order", "t_trans"])
        result = self._trace(
            "1", entry_table="t_order", entry_column="id", direction="down", scene=scene["name"]
        )
        outside = result["outside"][0]
        self.assertEqual(outside["table"], "t_line")
        self.assertEqual(outside["from"]["table"], "t_trans")
        self.assertIn("scene", outside["reason"])
        self.assertTrue(outside["edge"]["id"], "the join it would have taken is named")

    def test_the_same_walk_without_a_scene_reaches_everything(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        self.assertEqual([step["table"] for step in result["steps"]], ["t_order", "t_trans", "t_line"])
        self.assertEqual(result["outside"], [])
        self.assertIsNone(result["scene"])

    def test_an_unknown_scene_is_a_user_error(self):
        self._chain()
        with self.assertRaises(Exception) as caught:
            self._trace("1", entry_table="t_order", entry_column="id", scene="nope")
        self.assertEqual(getattr(caught.exception, "code", None), "user_error")

    def test_every_step_says_whether_it_was_inside_the_scene(self):
        self._chain()
        scene = self._scene("orders only", ["t_order", "t_trans"])
        result = self._trace(
            "1", entry_table="t_order", entry_column="id", direction="down", scene=scene["id"]
        )
        for step in result["steps"]:
            self.assertTrue(step["inside"], step["table"])

    def test_a_scene_with_stages_is_read_in_business_order(self):
        self._chain()
        scene = self._scene("cash", ["t_order", "t_trans", "t_line"])
        scenes.save_scene(
            self.profile, "cash", ["t_order", "t_trans", "t_line"],
            stages=[
                {"name": "Order", "table": "t_order", "locate": "edge"},
                {"name": "Transaction", "table": "t_trans", "locate": "edge"},
                {"name": "Line", "table": "t_line", "locate": "edge"},
            ],
        )
        result = self._trace(
            "1", entry_table="t_order", entry_column="id", direction="down", scene=scene["id"]
        )
        stages = result["stages"]
        self.assertEqual(stages["mode"], "scene")
        self.assertEqual([r["stage"] for r in stages["rows"]], ["Order", "Transaction", "Line"])
        self.assertTrue(all(not r["missed"] for r in stages["rows"]))
        self.assertEqual(stages["rows"][0]["found"], 1)
        self.assertEqual(stages["rows"][1]["found"], 2)

    def test_a_stage_the_walk_missed_is_a_grey_placeholder(self):
        scenes.save_scene(
            self.profile, "cash", ["t_order", "t_orphan"],
            stages=[
                {"name": "Order", "table": "t_order", "locate": "edge"},
                {"name": "Orphan", "table": "t_orphan", "locate": "edge"},
            ],
        )
        result = self._trace(
            "1", entry_table="t_order", entry_column="id", direction="down", scene="cash"
        )
        stages = result["stages"]
        self.assertEqual(len(stages["rows"]), 2)
        self.assertTrue(stages["rows"][0]["missed"] is False)
        self.assertTrue(stages["rows"][1]["missed"])
        self.assertEqual(stages["rows"][1]["found"], 0)
        self.assertIsNone(stages["rows"][1]["step"])

    def test_a_scene_without_stages_has_no_stage_view(self):
        self._chain()
        scene = self._scene("orders only", ["t_order", "t_trans"])
        result = self._trace(
            "1", entry_table="t_order", entry_column="id", direction="down", scene=scene["id"]
        )
        self.assertIsNone(result["stages"])

    def test_a_free_walk_has_no_stage_view(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        self.assertIsNone(result["stages"])


class PhaseCBusinessKeys(_Walk):
    """Phase C: a stage can be located by a business key or a loose match.

    The rules these cases guard are the ones that keep the new locators honest:
    an alias stage must work with no edge at all, a value the column's family
    cannot hold must be skipped with a warning instead of failing the walk, weak
    matches must never feed the BFS counters, and a table reachable both by edge
    and by alias must be read once.
    """

    def _scene(self, stages, aliases=None, input_alias=None, weak=None, tables=None):
        return scenes.save_scene(
            self.profile,
            "cash",
            tables or ["t_order", "t_trans", "t_shared"],
            stages=stages,
            aliases=aliases,
            input_alias=input_alias,
            weak_match=weak,
        )["scene"]

    # -- decision 1: an alias stage needs no edge -------------------------

    def test_an_alias_stage_is_located_without_any_edge(self):
        scene = self._scene(
            [
                {"name": "Order", "table": "t_order", "locate": "edge"},
                {"name": "Payment", "table": "t_trans", "locate": "alias"},
            ],
            aliases={"serial": [{"table": "t_trans", "column": "order_id"}]},
            input_alias="serial",
            tables=["t_order", "t_trans"],
        )
        result = self._trace(
            "1", entry_table="t_order", entry_column="id", direction="down", scene=scene["id"]
        )
        # No join between the two tables at all: the walk alone reads t_order.
        self.assertEqual([step["table"] for step in result["steps"]], ["t_order"])
        rows = {row["stage"]: row for row in result["stages"]["rows"]}
        self.assertEqual(rows["Payment"]["locate"], "alias")
        self.assertEqual(rows["Payment"]["found"], 2, "order_id = 1 holds two rows")
        self.assertFalse(rows["Payment"]["missed"])
        self.assertIn("serial", rows["Payment"]["matchRule"])

    # -- decision 4: inputAlias is required -------------------------------

    def test_a_stage_that_locates_by_alias_needs_an_input_alias(self):
        with self.assertRaises(Exception) as caught:
            self._scene(
                [{"name": "Payment", "table": "t_trans", "locate": "alias"}],
                aliases={"serial": [{"table": "t_trans", "column": "order_id"}]},
                tables=["t_order", "t_trans"],
            )
        self.assertEqual(getattr(caught.exception, "code", None), "user_error")
        self.assertIn("inputAlias", str(caught.exception))

    def test_the_input_alias_must_be_one_of_the_aliases(self):
        with self.assertRaises(Exception) as caught:
            self._scene(
                [{"name": "Payment", "table": "t_trans", "locate": "alias"}],
                aliases={"serial": [{"table": "t_trans", "column": "order_id"}]},
                input_alias="unknown",
                tables=["t_order", "t_trans"],
            )
        self.assertEqual(getattr(caught.exception, "code", None), "user_error")

    # -- decision 5: convert by column family, skip with a warning --------

    def test_a_binding_is_converted_to_the_target_column_family(self):
        self.assertEqual(tracing._convert_binding("1", "number"), 1)
        self.assertEqual(tracing._convert_binding("1.5", "number"), 1.5)
        self.assertEqual(tracing._convert_binding("A001", "char"), "A001")
        self.assertEqual(tracing._convert_binding("A001", "date"), "A001")
        self.assertIsNone(tracing._convert_binding("not a number", "number"))

    def test_a_value_the_column_cannot_hold_is_skipped_with_a_warning(self):
        scene = self._scene(
            [{"name": "Payment", "table": "t_trans", "locate": "alias"}],
            aliases={"serial": [{"table": "t_trans", "column": "order_id"}]},
            input_alias="serial",
            tables=["t_order", "t_trans"],
        )
        # t_order.code is text (so "A001" is a valid entry) while the alias
        # target t_trans.order_id is an integer: the key cannot be bound there.
        result = self._trace(
            "A001",
            entry_table="t_order",
            entry_column="code",
            direction="down",
            scene=scene["id"],
        )
        codes = [warning.get("code") for warning in result["warnings"]]
        self.assertIn("alias_bind_failed", codes)
        row = result["stages"]["rows"][0]
        self.assertEqual(row["found"], 0)
        self.assertTrue(row["missed"])

    # -- decision 2: weak rows never seed and never count ------------------

    def test_a_weak_match_is_reported_but_never_walked(self):
        scene = self._scene(
            [
                {"name": "Order", "table": "t_order", "locate": "edge"},
                {"name": "Shared", "table": "t_shared", "locate": "weak"},
            ],
            weak=[{"fromStage": "Order", "fromColumn": "id", "toColumn": "t_shared.left_id", "op": "eq"}],
            tables=["t_order", "t_shared"],
        )
        result = self._trace(
            "1", entry_table="t_order", entry_column="id", direction="down", scene=scene["id"]
        )
        step_tables = [step["table"] for step in result["steps"]]
        self.assertNotIn("t_shared", step_tables, "a weak match must not be a walk step")
        self.assertEqual(result["summary"]["steps"], len(result["steps"]))
        self.assertEqual(
            result["summary"]["tablesHit"],
            len({step["table"] for step in result["steps"]}),
            "weak tables must not join the hit count",
        )
        weak = result["stages"]["weak"]
        self.assertEqual(len(weak), 1)
        self.assertEqual(weak[0]["table"], "t_shared")
        self.assertTrue(weak[0]["weak"])

    # -- decision 6: the loose ops and their rule text ---------------------

    def test_same_day_and_within_minutes_filter_loosely(self):
        self.assertTrue(tracing._weak_compare("2026-01-01 10:00:00", ["2026-01-01"], "same_day", 60))
        self.assertFalse(tracing._weak_compare("2026-01-02 10:00:00", ["2026-01-01"], "same_day", 60))
        self.assertTrue(
            tracing._weak_compare("2026-01-01 10:20:00", ["2026-01-01 10:00:00"], "within_minutes", 30)
        )
        self.assertFalse(
            tracing._weak_compare("2026-01-01 10:45:00", ["2026-01-01 10:00:00"], "within_minutes", 30)
        )
        self.assertTrue(tracing._weak_compare("7", ["7"], "eq", 0))
        self.assertFalse(tracing._weak_compare(None, ["7"], "eq", 0))

    def test_the_weak_rule_says_what_it_matched_on(self):
        match = {"fromStage": "Order", "fromColumn": "created_at", "toColumn": "t_ship.created_at"}
        self.assertIn("Order.created_at", tracing._weak_rule(match, "same_day", 60))
        self.assertIn("same day", tracing._weak_rule(match, "same_day", 60))
        self.assertIn("within 30 minutes", tracing._weak_rule(match, "within_minutes", 30))
        self.assertIn("equal", tracing._weak_rule(match, "eq", 60))

    # -- decision 7: the IN cap is 50, and truncation is reported ----------

    def test_the_weak_in_list_is_capped_and_says_so(self):
        declared = [
            {"name": "Order", "table": "t_order", "locate": "edge"},
            {"name": "Shared", "table": "t_shared", "locate": "weak"},
        ]
        scene = {
            "stages": declared,
            "weakMatch": [
                {"fromStage": "Order", "fromColumn": "id", "toColumn": "t_shared.left_id", "op": "eq"}
            ],
        }
        source = {"sample": {"columns": ["id"], "rows": [[index] for index in range(60)]}}
        # tracing imports engines through sys.path, which is a different module
        # object from the one this test file loaded: patch the one it calls.
        original = tracing.engines.weak_candidates
        tracing.engines.weak_candidates = lambda *args, **kwargs: {
            "columns": ["left_id"], "rows": [[900]], "truncated": False, "sql": "select * from t_shared", "binds": []
        }
        try:
            warnings = []
            rows = tracing._weak_rows(
                self.profile, self.connection, scene, declared, {"Order": source}, warnings
            )
        finally:
            tracing.engines.weak_candidates = original
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]["inValues"]), scenes.IN_VALUE_CAP)
        self.assertTrue(rows[0]["inTruncated"], "60 source values do not fit the cap")

    # -- decision 8: a timeout is an incomplete stage, not an empty one ----

    def test_a_timed_out_weak_lookup_is_incomplete_not_zero(self):
        declared = [
            {"name": "Order", "table": "t_order", "locate": "edge"},
            {"name": "Shared", "table": "t_shared", "locate": "weak"},
        ]
        scene = {
            "stages": declared,
            "weakMatch": [
                {"fromStage": "Order", "fromColumn": "id", "toColumn": "t_shared.left_id", "op": "eq"}
            ],
        }
        source = {"sample": {"columns": ["id"], "rows": [[1]]}}
        # Same reason as above: tracing calls the sys.path engines module.
        original = tracing.engines.weak_candidates

        def boom(*args, **kwargs):
            raise tracing.engines.DbError("timeout", "canceling statement due to statement timeout")

        tracing.engines.weak_candidates = boom
        try:
            warnings = []
            rows = tracing._weak_rows(
                self.profile, self.connection, scene, declared, {"Order": source}, warnings
            )
        finally:
            tracing.engines.weak_candidates = original
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["incomplete"])
        self.assertFalse(rows[0]["missed"], "a timeout is not the same as no match")
        self.assertEqual(rows[0]["found"], 0)
        self.assertIn("weak_timeout", [warning.get("code") for warning in warnings])

    # -- item 12: stage reads full rows, not the capped sample -------------

    def _seed_wide(self):
        seed = sqlite3.connect(str(self.path))
        try:
            seed.execute("create table t_wide (id integer, c0 text, c1 text, c2 text, c3 text, c4 text, c5 text, amount text)")
            seed.execute(
                "insert into t_wide values (1, 'k', 'a', 'b', 'c', 'd', 'e', '42.50')"
            )
            seed.commit()
        finally:
            seed.close()

    def test_a_stage_reads_amount_beyond_the_sample_columns(self):
        """A declared amount column past the 6th column must still be read.

        The sample is capped at SAMPLE_COLUMNS cells for display; a stage's
        amount/status/time/display column can live further right. The stage row
        must take it from the full result row, not from the capped sample.
        """
        self._seed_wide()
        scene = self._scene(
            [
                {
                    "name": "Wide",
                    "table": "t_wide",
                    "locate": "alias",
                    "amountColumn": "amount",
                    "displayColumns": ["amount"],
                }
            ],
            aliases={"serial": [{"table": "t_wide", "column": "c0"}]},
            input_alias="serial",
            tables=["t_wide"],
        )
        result = self._trace("k", scene=scene["id"], direction="down")
        row = result["stages"]["rows"][0]
        self.assertEqual(row["amount"], "42.50", "amount is the 8th column, past the sample cap")
        self.assertEqual(row["display"].get("amount"), "42.50")
        self.assertNotIn("rows", str(row.get("detail", {})), "the full row must not be returned")

    def test_a_weak_source_column_beyond_the_sample_is_used(self):
        """A weak match whose source column sits past the sample is still read."""
        declared = [
            {"name": "Wide", "table": "t_wide", "locate": "edge"},
            {"name": "Shared", "table": "t_shared", "locate": "weak"},
        ]
        scene = {
            "stages": declared,
            "weakMatch": [
                {
                    "fromStage": "Wide",
                    "fromColumn": "amount",
                    "toColumn": "t_shared.name",
                    "op": "eq",
                }
            ],
        }
        # The sample omits `amount`; the full row has it.
        source = {
            "sample": {"columns": ["id", "c0"], "rows": [[1, "k"]]},
            "_full": {"columns": ["id", "c0", "amount"], "rows": [[1, "k", "42.50"]]},
        }
        warnings = []
        original = tracing.engines.weak_candidates
        tracing.engines.weak_candidates = lambda *a, **k: {
            "columns": ["name"], "rows": [["42.50"]], "truncated": False, "sql": "select ...", "binds": []
        }
        try:
            rows = tracing._weak_rows(
                self.profile, self.connection, scene, declared, {"Wide": source}, warnings
            )
        finally:
            tracing.engines.weak_candidates = original
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["found"], 1, "the source value past the sample should match")

    # -- item 11: weak matches filter in SQL, not the first 51 rows --------

    def _seed_many(self):
        seed = sqlite3.connect(str(self.path))
        try:
            seed.execute("create table t_many (id integer, code text, at text)")
            for i in range(100):
                seed.execute(
                    "insert into t_many values (?, ?, ?)",
                    (i, "A%03d" % i, "2026-11-25 10:%02d:00" % (i % 60)),
                )
            seed.commit()
        finally:
            seed.close()

    def test_a_late_weak_target_is_still_found(self):
        """A target row past the LIMIT must not be missed.

        The old code did a WHERE-less `select * LIMIT 51` then filtered in
        Python, so a match at row 80 was invisible. The condition now goes into
        the SQL with bound values; the row cap stays for safety.
        """
        self._seed_many()
        declared = [
            {"name": "Order", "table": "t_order", "locate": "edge"},
            {"name": "Many", "table": "t_many", "locate": "weak"},
        ]
        scene = {
            "stages": declared,
            "weakMatch": [
                {"fromStage": "Order", "fromColumn": "code", "toColumn": "t_many.code", "op": "eq"}
            ],
        }
        source = {"sample": {"columns": ["code"], "rows": [["A080"]]}}
        warnings = []
        rows = tracing._weak_rows(
            self.profile, self.connection, scene, declared, {"Order": source}, warnings
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["found"], 1, "the match at row 80 must be reached")
        self.assertNotIn("A080", rows[0]["sql"], "the value is bound, never printed into SQL")

    def test_a_weak_day_range_is_bound_into_sql(self):
        """same_day and within_minutes push a bound range into the statement."""
        self._seed_many()
        declared = [
            {"name": "Order", "table": "t_order", "locate": "edge"},
            {"name": "Many", "table": "t_many", "locate": "weak"},
        ]
        source = {"sample": {"columns": ["at"], "rows": [["2026-11-25 10:00:00"]]}}
        for op, minutes in (("same_day", None), ("within_minutes", 30)):
            with self.subTest(op=op):
                scene = {
                    "stages": declared,
                    "weakMatch": [
                        {
                            "fromStage": "Order",
                            "fromColumn": "at",
                            "toColumn": "t_many.at",
                            "op": op,
                            "minutes": minutes,
                        }
                    ],
                }
                warnings = []
                rows = tracing._weak_rows(
                    self.profile, self.connection, scene, declared, {"Order": source}, warnings
                )
                self.assertEqual(len(rows), 1)
                self.assertIn("where", rows[0]["sql"].lower())
                self.assertNotIn("2026-11-25", rows[0]["sql"], "the day is a bind, not SQL text")

    # -- item 10: an alias-only scene locates rows with no join at all -----

    def test_an_alias_only_scene_reports_hits_even_without_an_entry(self):
        """No edge means the probe has no table to search, but the input business
        key can still locate rows. The stage view must show those hits even
        though `steps` is empty and the entry probe picked nothing.
        """
        scene = self._scene(
            [{"name": "Payment", "table": "t_trans", "locate": "alias"}],
            aliases={"serial": [{"table": "t_trans", "column": "order_id"}]},
            input_alias="serial",
            tables=["t_trans"],
        )
        result = self._trace("1", scene=scene["id"], direction="down")
        self.assertEqual(result["steps"], [], "no join: the BFS has no edge to follow")
        self.assertFalse(result["entry"]["picked"])
        rows = {row["stage"]: row for row in result["stages"]["rows"]}
        self.assertIn("Payment", rows)
        self.assertEqual(rows["Payment"]["locate"], "alias")
        self.assertEqual(rows["Payment"]["found"], 2, "order_id = 1 holds two rows")
        self.assertFalse(rows["Payment"]["missed"])

    # -- item 8: raw driver exceptions must not fail the whole walk --------

    def test_a_raw_driver_error_on_one_alias_does_not_lose_the_other(self):
        """A real sqlite3.OperationalError (bad table) is a warning, not a crash.

        fetch_matching lets driver exceptions through unwrapped; a table that
        does not exist must not abort the trace or hide the stage that did work.
        """
        declared = [
            {"name": "Payment", "table": "t_trans", "locate": "alias"},
            {"name": "Gone", "table": "t_gone", "locate": "alias"},
        ]
        chosen = {
            "stages": declared,
            "aliases": {
                "serial": [
                    {"table": "t_trans", "column": "order_id"},
                    {"table": "t_gone", "column": "order_no"},
                ]
            },
            "inputAlias": "serial",
        }

        def describe(table, schema=None):
            return {"columns": [{"name": "order_id", "type": "integer"}]} if table == "t_trans" else {}

        warnings = []
        rows = tracing._alias_rows(
            self.profile, self.connection, chosen, "1", 20, describe, warnings
        )
        by_stage = {row["stage"]: row for row in rows}
        self.assertEqual(set(by_stage), {"Payment", "Gone"})
        self.assertEqual(by_stage["Payment"]["found"], 2, "the good alias still resolves")
        self.assertEqual(by_stage["Gone"]["found"], 0)
        self.assertTrue(by_stage["Gone"]["missed"])
        self.assertIn("alias_failed", [w.get("code") for w in warnings])

    def test_a_raw_sqlite_timeout_on_a_weak_lookup_is_incomplete(self):
        """An "interrupted" from SQLite's own progress handler is a timeout.

        That is a real sqlite3.OperationalError, not a mocked DbError; _is_timeout
        must recognise it and _weak_rows must flag the stage incomplete.
        """
        declared = [
            {"name": "Order", "table": "t_order", "locate": "edge"},
            {"name": "Shared", "table": "t_shared", "locate": "weak"},
        ]
        scene = {
            "stages": declared,
            "weakMatch": [
                {"fromStage": "Order", "fromColumn": "id", "toColumn": "t_shared.left_id", "op": "eq"}
            ],
        }
        source = {"sample": {"columns": ["id"], "rows": [[1]]}}
        original = tracing.engines.weak_candidates

        def interrupted(*args, **kwargs):
            raise sqlite3.OperationalError("interrupted")

        tracing.engines.weak_candidates = interrupted
        try:
            warnings = []
            rows = tracing._weak_rows(
                self.profile, self.connection, scene, declared, {"Order": source}, warnings
            )
        finally:
            tracing.engines.weak_candidates = original
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["incomplete"])
        self.assertFalse(rows[0]["missed"], "a timeout is not the same as no match")
        self.assertEqual(rows[0]["found"], 0)
        self.assertIn("weak_timeout", [w.get("code") for w in warnings])

    # -- decision 9: a declared locate wins over an edge -------------------

    def test_a_table_reachable_both_ways_is_read_once(self):
        self._edge("t_trans", "order_id", "t_order", "id")
        scene = self._scene(
            [
                {"name": "Order", "table": "t_order", "locate": "edge"},
                {"name": "Payment", "table": "t_trans", "locate": "alias"},
            ],
            aliases={"serial": [{"table": "t_trans", "column": "order_id"}]},
            input_alias="serial",
            tables=["t_order", "t_trans"],
        )
        result = self._trace(
            "1", entry_table="t_order", entry_column="id", direction="down", scene=scene["id"]
        )
        stage_rows = result["stages"]["rows"]
        self.assertEqual([row["stage"] for row in stage_rows], ["Order", "Payment"])
        self.assertEqual(len(stage_rows), 2, "the edge hit and the alias hit must not both be printed")
        self.assertEqual(result["stages"]["other"], [], "the claimed step is not re-listed as other")
        self.assertEqual(stage_rows[1]["locate"], "alias")


class QueryConfirmation(_Walk):
    """Item 14: alias and weak lookups obey the same full-scan gate as edges.

    A query with no relation edge behind it still needs a stable id and the same
    "ask before scanning a big, unindexed column" decision. SQLite has no row
    estimate, so the tests mock `column_cost` (never the cost rule itself) and let
    every query run against the real file with bound parameters.
    """

    def _costly_columns(self, rows=5_000_000):
        """Report every column as an expensive scan; the rule stays real."""
        original = tracing.engines.column_cost

        def costly(profile, connection, table, column, schema=None):
            return {"indexed": False, "rowEstimate": rows}

        tracing.engines.column_cost = costly
        self.addCleanup(setattr, tracing.engines, "column_cost", original)

    def _record_queries(self):
        """Wrap fetch_matching so we can see exactly which columns ran."""
        calls = []
        original = tracing.engines.fetch_matching

        def recording(profile, connection, table, column, *args, **kwargs):
            calls.append((table, column))
            return original(profile, connection, table, column, *args, **kwargs)

        tracing.engines.fetch_matching = recording
        self.addCleanup(setattr, tracing.engines, "fetch_matching", original)
        return calls

    def _seed_many(self):
        seed = sqlite3.connect(str(self.path))
        try:
            seed.execute("create table t_many (id integer, code text, at text)")
            for i in range(100):
                seed.execute(
                    "insert into t_many values (?, ?, ?)",
                    (i, "A%03d" % i, "2026-11-25 10:%02d:00" % (i % 60)),
                )
            seed.commit()
        finally:
            seed.close()

    def test_a_costly_alias_column_is_refused_then_runs_with_its_id(self):
        self._costly_columns()
        calls = self._record_queries()
        scene = scenes.save_scene(
            self.profile,
            "cash",
            ["t_trans"],
            stages=[{"name": "Payment", "table": "t_trans", "locate": "alias"}],
            aliases={"serial": [{"table": "t_trans", "column": "order_id"}]},
            input_alias="serial",
        )["scene"]
        first = self._trace("1", scene=scene["id"], direction="down")
        target = first["confirmTargets"][0]
        self.assertTrue(target["edge"].startswith("alias:"), "a query id is not a relation edge id")
        self.assertEqual(target["table"], "t_trans")
        self.assertEqual(target["column"], "order_id")
        self.assertEqual(calls, [], "a refused query executes no SQL")
        row = first["stages"]["rows"][0]
        self.assertTrue(row.get("pendingConfirm"))
        self.assertFalse(row["missed"], "a refused query is not 'no match'")
        self.assertFalse(row["incomplete"], "a refused query is not a timeout")
        self.assertEqual(row["found"], 0)
        self.assertEqual(first["summary"]["needsConfirm"], 1)

        calls.clear()
        second = self._trace("1", scene=scene["id"], direction="down", confirm_slow=[target["edge"]])
        self.assertEqual(second["confirmTargets"], [], "an approved query is no longer a target")
        self.assertEqual(calls, [("t_trans", "order_id")], "only the approved column ran")
        row = second["stages"]["rows"][0]
        self.assertEqual(row["found"], 2, "order_id = 1 holds two rows")
        self.assertFalse(row.get("pendingConfirm"))

    def test_two_weak_ops_have_different_ids(self):
        self._costly_columns()
        self._seed_many()
        declared = [
            {"name": "Order", "table": "t_order", "locate": "edge"},
            {"name": "Many", "table": "t_many", "locate": "weak"},
        ]
        scene = {
            "stages": declared,
            "weakMatch": [
                {"fromStage": "Order", "fromColumn": "code", "toColumn": "t_many.code", "op": "eq"},
                {"fromStage": "Order", "fromColumn": "code", "toColumn": "t_many.code", "op": "same_day"},
            ],
        }
        source = {"_full": {"columns": ["code"], "rows": [["A080"]]}}
        warnings = []
        targets = []
        tracing._weak_rows(
            self.profile, self.connection, scene, declared, {"Order": source}, warnings,
            confirm_targets=targets,
        )
        ids = [item["edge"] for item in targets]
        self.assertEqual(len(ids), 2)
        self.assertTrue(all(item.startswith("weak:") for item in ids))
        self.assertNotEqual(ids[0], ids[1], "changing only the op must change the id")

    def test_changing_the_alias_column_changes_its_id(self):
        self._costly_columns()
        calls = self._record_queries()
        base = dict(
            stages=[{"name": "Payment", "table": "t_trans", "locate": "alias"}],
            input_alias="serial",
        )
        first = scenes.save_scene(
            self.profile, "cash", ["t_trans"],
            aliases={"serial": [{"table": "t_trans", "column": "order_id"}]}, **base
        )["scene"]
        target = self._trace("1", scene=first["id"], direction="down")["confirmTargets"][0]
        self.assertEqual(calls, [])
        second = scenes.save_scene(
            self.profile, "cash", ["t_trans"],
            scene_id=first["id"],
            aliases={"serial": [{"table": "t_trans", "column": "state"}]}, **base
        )["scene"]
        result = self._trace("1", scene=second["id"], direction="down", confirm_slow=[target["edge"]])
        self.assertEqual(calls, [], "the old id must not approve the new column")
        new_targets = result["confirmTargets"]
        self.assertEqual(len(new_targets), 1)
        self.assertNotEqual(new_targets[0]["edge"], target["edge"])
        self.assertEqual(new_targets[0]["column"], "state")

    def test_a_multi_column_alias_approves_only_one_column(self):
        self._costly_columns()
        calls = self._record_queries()
        scene = scenes.save_scene(
            self.profile,
            "cash",
            ["t_trans", "t_shared"],
            stages=[{"name": "Payment", "table": "t_trans", "locate": "alias"}],
            aliases={"serial": [
                {"table": "t_trans", "column": "order_id"},
                {"table": "t_trans", "column": "state"},
            ]},
            input_alias="serial",
        )["scene"]
        first = self._trace("1", scene=scene["id"], direction="down")
        self.assertEqual(len(first["confirmTargets"]), 2, "each column is its own decision")
        by_column = {item["column"]: item["edge"] for item in first["confirmTargets"]}
        self.assertEqual(calls, [])
        calls.clear()
        second = self._trace(
            "1", scene=scene["id"], direction="down", confirm_slow=[by_column["order_id"]]
        )
        self.assertEqual(calls, [("t_trans", "order_id")], "the unapproved column stays unrun")
        row = second["stages"]["rows"][0]
        self.assertEqual(row["found"], 2, "rows read by the approved column are kept")
        self.assertTrue(row.get("pendingConfirm"))
        self.assertFalse(row["incomplete"])
        self.assertFalse(row["missed"])
        self.assertEqual(second["summary"]["needsConfirm"], 1)

    def test_an_alias_only_scene_with_no_join_returns_and_shows_confirm(self):
        """The early no-entry path must carry confirmTargets and a stage row."""
        self._costly_columns()
        scene = scenes.save_scene(
            self.profile,
            "cash",
            ["t_trans"],
            stages=[{"name": "Payment", "table": "t_trans", "locate": "alias"}],
            aliases={"serial": [{"table": "t_trans", "column": "order_id"}]},
            input_alias="serial",
        )["scene"]
        result = self._trace("1", scene=scene["id"], direction="down")
        self.assertEqual(result["steps"], [])
        self.assertFalse(result["entry"]["picked"])
        self.assertEqual(len(result["confirmTargets"]), 1)
        self.assertGreaterEqual(result["summary"]["needsConfirm"], 1)
        row = result["stages"]["rows"][0]
        self.assertTrue(row.get("pendingConfirm"))
        self.assertEqual(row["found"], 0)
        # An approved query on the early path runs and reports its rows.
        approved = self._trace(
            "1", scene=scene["id"], direction="down",
            confirm_slow=[result["confirmTargets"][0]["edge"]],
        )
        self.assertEqual(approved["stages"]["rows"][0]["found"], 2)

    def test_an_approved_alias_that_times_out_is_marked_unfinished(self):
        """A timeout after approval is incomplete, never a silent zero."""
        self._costly_columns()
        scene = scenes.save_scene(
            self.profile,
            "cash",
            ["t_trans"],
            stages=[{"name": "Payment", "table": "t_trans", "locate": "alias"}],
            aliases={"serial": [{"table": "t_trans", "column": "order_id"}]},
            input_alias="serial",
        )["scene"]
        target = self._trace("1", scene=scene["id"], direction="down")["confirmTargets"][0]
        original = tracing.engines.fetch_matching

        def interrupted(*args, **kwargs):
            raise sqlite3.OperationalError("interrupted")

        tracing.engines.fetch_matching = interrupted
        try:
            result = self._trace(
                "1", scene=scene["id"], direction="down", confirm_slow=[target["edge"]]
            )
        finally:
            tracing.engines.fetch_matching = original
        row = result["stages"]["rows"][0]
        self.assertTrue(row["incomplete"])
        self.assertFalse(row["missed"])
        self.assertIn("alias_timeout", [w.get("code") for w in result["warnings"]])


class TheTreeShape(_Walk):
    """`nodes` mirrors `steps`, indented; a table already read is not repeated."""

    def _edge(self, from_table, from_column, to_table, to_column, status="approved"):
        super()._edge(from_table, from_column, to_table, to_column, status)

    def _fan(self):
        """t_order -> t_left and t_order -> t_right both reach t_shared."""
        self._edge("t_left", "order_id", "t_order", "id")
        self._edge("t_right", "order_id", "t_order", "id")
        self._edge("t_shared", "left_id", "t_left", "id")
        self._edge("t_shared", "right_id", "t_right", "id")

    def test_the_tree_mirrors_the_steps(self):
        self._fan()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        flat = [
            (step["index"], step["table"], step["depth"], step["parent"]) for step in result["steps"]
        ]
        walked = []

        def walk(nodes):
            for node in nodes:
                walked.append((node["index"], node["table"], node["depth"], node["parent"]))
                walk(node["children"])

        walk(result["nodes"])
        # `steps` is the breadth-first order the walker took; the tree is the same
        # nodes read depth-first. Same set, and the parent links must agree — the
        # order differs on purpose, so compare sorted by index.
        self.assertEqual(sorted(walked), sorted(flat))

    def test_the_entry_is_the_only_root(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        self.assertEqual(len(result["nodes"]), 1)
        self.assertIsNone(result["nodes"][0]["parent"])
        self.assertIsNone(result["nodes"][0]["edge"])

    def test_a_child_hangs_off_the_step_that_reached_it(self):
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        root = result["nodes"][0]
        self.assertEqual(root["table"], "t_order")
        self.assertEqual([child["table"] for child in root["children"]], ["t_trans"])
        grandchild = root["children"][0]["children"][0]
        self.assertEqual(grandchild["table"], "t_line")
        self.assertEqual(grandchild["depth"], 2)

    def test_a_table_reached_twice_is_reported_once(self):
        """A table the walk already read is not reported again: its rows were
        fetched upstream, so a second box would only repeat them."""
        self._fan()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        shared = [step for step in result["steps"] if step["table"] == "t_shared"]
        self.assertEqual(len(shared), 1)
        self.assertNotIn("repeated", result["summary"])
        self.assertNotIn("repeated", shared[0])

    def test_a_table_already_read_is_not_walked_a_second_time(self):
        self._fan()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        rows = {
            (step["table"], tuple(str(item) for item in step["condition"]["binds"]))
            for step in result["steps"]
        }
        self.assertEqual(len(rows), len(set(rows)))
        tables = [step["table"] for step in result["steps"]]
        self.assertEqual(len(tables), len(set(tables)))

    def test_a_table_that_comes_back_after_a_detour_is_not_reported_again(self):
        """A -> B -> A is not a continuation: the second A holds no rows the
        reader does not already have.

        A cycle through other tables used to be excepted because A was an
        ancestor on the path, so a walk that left t_order, read t_trans and
        came back reported t_order a second time.
        """
        self._chain()
        # One more edge back into t_trans, so the walk can return to t_order.
        self._edge("t_order", "id", "t_trans", "id")
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="both", max_depth=6)
        tables = [step["table"] for step in result["steps"]]
        self.assertEqual(tables.count("t_order"), 1, tables)
        self.assertIn("t_trans", tables, "the walk must still go on along the cycle")

    def test_a_node_carries_what_the_panel_needs_to_read_it(self):
        """The panel shows the bound values and the sample rows off the node, so
        the node has to carry them — otherwise every step reads as a dash."""
        self._chain()
        result = self._trace("1", entry_table="t_order", entry_column="id", direction="down")
        root = result["nodes"][0]
        self.assertIn("condition", root)
        self.assertIn("binds", root["condition"])
        # t_order.id is an integer column, so the text the caller typed is bound
        # as the number it names (see `_bind_values`).
        self.assertEqual(root["condition"]["binds"], [1])
        self.assertIn("sql", root)
        self.assertIn("sample", root)
        child = root["children"][0]
        self.assertEqual(child["condition"]["binds"], [root["sample"]["rows"][0][0]])

    def test_the_summary_counts_the_tables_outside_the_scene(self):
        self._fan()
        scene = scenes.save_scene(self.profile, "no shared", ["t_order", "t_left", "t_right"])["scene"]
        result = self._trace(
            "1", entry_table="t_order", entry_column="id", direction="down", scene=scene["id"]
        )
        self.assertGreaterEqual(result["summary"]["outside"], 1)
        self.assertNotIn("repeated", result["summary"])


class TwoSchemasThatShareAName(unittest.TestCase):
    """A table name that exists in two schemas is two tables, not one.

    A warehouse keeps `archive.customer` beside the live `sales.customer`, and
    the graph declares `sales_order.customer_id -> customer.id` once per schema.
    Keying any of that on the bare name merges two different joins and reports a
    row found in one schema as if it had been found in the other — the walk then
    looks complete while it read the wrong copy.

    No database is needed here: identity is `_node_key`, and the one place a
    schema can silently be dropped is the probe handing its candidate to
    `fetch_matching`, which is what the last case pins down.
    """

    def setUp(self):
        # The relation graph is a file, so the two cases that write one need a
        # runtime directory of their own rather than the machine's.
        self.saved = os.environ.get("DB_MCP_RUNTIME")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("DB_MCP_RUNTIME", None)
        else:
            os.environ["DB_MCP_RUNTIME"] = self.saved
        self.tmp.cleanup()

    def test_two_schemas_are_two_tables(self):
        self.assertFalse(tracing._same_table(("sales", "customer"), ("archive", "customer")))
        self.assertTrue(tracing._same_table(("sales", "customer"), ("sales", "customer")))
        self.assertFalse(tracing._same_table(("sales", "customer"), ("sales", "orders")))
        # An unknown schema still matches: an edge written before the graph could
        # tell schemas apart names none, and must keep resolving.
        self.assertTrue(tracing._same_table(("", "customer"), ("sales", "customer")))
        self.assertTrue(tracing._same_table(("archive", "customer"), ("", "customer")))

    def test_a_scene_of_one_schema_does_not_claim_the_other(self):
        inside = {("sales", "customer")}
        self.assertTrue(tracing._in_scene("sales", "customer", inside))
        self.assertFalse(tracing._in_scene("archive", "customer", inside))
        self.assertTrue(tracing._in_scene("sales", "customer", None), "no scene means everything")
        self.assertTrue(
            tracing._in_scene("anything", "customer", {("", "customer")}),
            "a scene entry written without a schema still matches",
        )

    def test_a_pending_edge_is_not_offered_for_the_other_schema(self):
        pending = [
            {
                "id": "e_1",
                "source": "fk",
                "status": "candidate",
                "from": {"table": "sales_order", "column": "customer_id", "schema": "archive"},
                "to": {"table": "customer", "column": "id", "schema": "archive"},
            }
        ]
        self.assertEqual(
            tracing._pending_hints(pending, {("sales", "customer")}),
            [],
            "the archive edge does not hang off sales.customer",
        )
        hints = tracing._pending_hints(pending, {("archive", "customer")})
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0]["wouldReach"]["schema"], "archive")
        self.assertEqual(hints[0]["wouldReach"]["table"], "sales_order")

    def test_the_entry_tables_carry_the_schema_their_edge_names(self):
        edges = [
            {
                "from": {"table": "sales_order", "column": "customer_id", "schema": "archive"},
                "to": {"table": "customer", "column": "id", "schema": "archive"},
            }
        ]
        self.assertEqual(tracing._entry_tables(edges), [("customer", "archive"), ("sales_order", "archive")])
        self.assertEqual(tracing._known_columns(edges, "customer", "sales"), [])
        self.assertEqual(tracing._known_columns(edges, "customer", "archive"), ["id"])

    def _patched(self, table_candidates, rows=()):
        """Point `_probe` at a fake catalogue and record which schema it read."""
        calls = []
        originals = (
            tracing.engines.entry_candidates,
            tracing.engines.fetch_matching,
            tracing.engines.describe_table,
        )

        def entry_candidates(profile, connection, table, **kwargs):
            return [
                {
                    "table": table,
                    "schema": candidate["schema"],
                    "column": candidate["column"],
                    "reason": "named by the caller",
                    "indexed": True,
                    "type": "integer",
                }
                for candidate in table_candidates
            ]

        def fetch_matching(profile, connection, table, column, values, limit, **kwargs):
            calls.append((table, kwargs.get("schema")))
            found = list(rows)
            return {
                "columns": ["id"] if found else [],
                "rows": found,
                "truncated": False,
                "sql": "",
                "binds": list(values),
            }

        def describe_table(profile, connection, table, schema=None, *args, **kwargs):
            return {
                "table": table,
                "schema": schema,
                "columns": [
                    {"name": "id", "type": "integer", "nullable": False, "primaryKey": True},
                    {"name": "customer_id", "type": "integer", "nullable": True, "primaryKey": False},
                ],
                "primaryKey": ["id"],
                "indexes": [],
                "comment": None,
                "rowEstimate": 10,
            }

        tracing.engines.entry_candidates = entry_candidates
        tracing.engines.fetch_matching = fetch_matching
        tracing.engines.describe_table = describe_table
        self.addCleanup(setattr, tracing.engines, "entry_candidates", originals[0])
        self.addCleanup(setattr, tracing.engines, "fetch_matching", originals[1])
        self.addCleanup(setattr, tracing.engines, "describe_table", originals[2])
        return calls

    def test_the_probe_reads_the_schema_its_candidate_carries(self):
        # This is the bug the two-schema sample database exposed: the candidate
        # said `sales`, `fetch_matching` was called without it, the read fell back
        # to `search_path` (public), and openGauss answered
        # `relation "customer" does not exist` for a table the catalogue had just
        # described.
        calls = self._patched([{"schema": "sales", "column": "id"}])
        picked, tried, _warnings = tracing._probe(
            {"id": "x", "name": "x", "kind": "sqlite", "config": {}},
            None,
            [],
            "1",
            "customer",
            "id",
            entry_schema="sales",
        )
        self.assertEqual(calls, [("customer", "sales")], "the schema must reach the query")
        self.assertEqual(tried[0]["schema"], "sales")
        self.assertIsNone(picked, "no rows came back, so nothing was picked")

    def test_a_qualified_entry_table_is_split_before_it_is_probed(self):
        calls = self._patched([{"schema": "archive", "column": "id"}], rows=[[1]])
        result = tracing.trace(
            {"id": "x", "name": "x", "kind": "sqlite", "config": {}},
            None,
            "1",
            entry_table="archive.customer",
            entry_column="id",
            direction="down",
        )
        self.assertEqual(result["entry"]["table"], "customer")
        self.assertEqual(result["entry"]["schema"], "archive")
        self.assertTrue(result["entry"]["picked"])
        # The probe reads the entry, and the walk reads it again as step 0; what
        # matters is that no read of this name ever left the schema behind.
        self.assertTrue(calls, "the entry was read")
        self.assertEqual(
            [schema for _table, schema in calls],
            ["archive"] * len(calls),
            f"every read of customer must stay in archive, got {calls}",
        )

    def test_a_step_reports_the_schema_it_read(self):
        # The step's own `schema` is what the panel prints and what a later hop
        # inherits, so it has to be the schema the query carried — not whatever
        # the catalogue happened to say when the table was first described.
        calls = self._patched([{"schema": "sales", "column": "id"}], rows=[[1]])
        edges = [
            {
                "id": "e_1",
                "source": "fk",
                "status": "approved",
                "from": {"table": "sales_order", "column": "customer_id", "schema": "sales"},
                "to": {"table": "customer", "column": "id", "schema": "sales"},
            }
        ]
        self._graph([edges[0]])
        result = tracing.trace(
            {"id": "x", "name": "x", "kind": "sqlite", "config": {}},
            None,
            "1",
            entry_table="sales.customer",
            entry_column="id",
            direction="down",
        )
        self.assertTrue(result["steps"], "the walk read something")
        for step in result["steps"]:
            self.assertEqual(step["schema"], "sales", f"{step['table']} lost its schema")
        self.assertIn(("sales_order", "sales"), calls)

    def test_an_ambiguous_name_is_refused_with_the_choices_spelled_out(self):
        # Nothing in the graph or the call says which schema this hop means, and
        # the catalogue says the name is in two. Reading either one would report
        # rows from a table the caller never asked about, so the hop is refused —
        # and it says which schemas were on offer instead of a driver error.
        #
        # The entry itself carries no schema either: with a qualified entry the
        # walk would inherit `sales` from the step above and the name would not be
        # ambiguous at all.
        self._patched([{"schema": None, "column": "customer_id"}], rows=[[1]])
        edge = {
            "id": "e_2",
            "source": "fk",
            "status": "approved",
            "from": {"table": "sales_order", "column": "customer_id"},
            "to": {"table": "customer", "column": "id"},
        }
        self._graph([edge])
        original = tracing._schema_candidates
        tracing._schema_candidates = lambda *args, **kwargs: ["sales", "archive"]
        self.addCleanup(setattr, tracing, "_schema_candidates", original)
        result = tracing.trace(
            {"id": "x", "name": "x", "kind": "sqlite", "config": {}},
            None,
            "1",
            entry_table="sales_order",
            entry_column="customer_id",
            direction="up",
        )
        ambiguous = [warning for warning in result["warnings"] if warning["code"] == "schema_ambiguous"]
        self.assertEqual(len(ambiguous), 1, result["warnings"])
        self.assertIn("sales", ambiguous[0]["message"])
        self.assertIn("archive", ambiguous[0]["message"])
        refused = [step for step in result["steps"] if step["status"] == "error"]
        self.assertTrue(refused, "the hop is reported, not silently dropped")
        self.assertIn("2 schemas", refused[0]["failure"])
        # The entry step is the one that cannot be read: the graph names no schema
        # for it either, so the walk stops before it reads anything at all.
        self.assertEqual(refused[0]["table"], "sales_order")
        self.assertEqual(
            result["stoppedAt"][0]["reason"],
            "sales_order is in 2 schemas and this edge names none",
        )

    def test_an_ambiguous_entry_table_is_reported_as_ambiguous(self):
        # The bug the two-schema sample database exposed on the entry path: a
        # caller names `sales_order` and a column, the name lives in `sales` and
        # `archive`, and nothing was probed at all — because `entry_candidates`
        # describes with ask=False, which returns an empty list rather than
        # refusing. The trace then reported `no_entry: no row held '1001' in
        # sales_order.id`, sending the caller to check a value that was right
        # there. The refusal has to name the schemas instead.
        self._patched([])
        original = tracing.engines.table_schemas
        tracing.engines.table_schemas = lambda *args, **kwargs: ["archive", "sales"]
        self.addCleanup(setattr, tracing.engines, "table_schemas", original)
        picked, tried, warnings = tracing._probe(
            {"id": "x", "name": "x", "kind": "sqlite", "config": {}},
            None,
            [],
            "1001",
            "sales_order",
            "id",
        )
        self.assertIsNone(picked)
        self.assertEqual(tried, [], "nothing was probed, and it says so")
        ambiguous = [warning for warning in warnings if warning["code"] == "schema_ambiguous"]
        self.assertEqual(len(ambiguous), 1, warnings)
        self.assertIn("archive", ambiguous[0]["message"])
        self.assertIn("sales", ambiguous[0]["message"])
        # Whichever schema is offered as the example, the spelling has to be a
        # qualified one — a bare name is the thing that just failed.
        self.assertRegex(ambiguous[0]["message"], r"'(archive|sales)\.sales_order'")

    def test_an_ambiguous_entry_is_not_reported_as_a_missing_value(self):
        # Same case one level up: the walk must not also claim the value is
        # absent. Nothing was read, so `no_entry` — "no row held ..." — would be
        # a second, wrong answer to the same question.
        self._patched([])
        original = tracing.engines.table_schemas
        tracing.engines.table_schemas = lambda *args, **kwargs: ["archive", "sales"]
        self.addCleanup(setattr, tracing.engines, "table_schemas", original)
        result = tracing.trace(
            {"id": "x", "name": "x", "kind": "sqlite", "config": {}},
            None,
            "1001",
            entry_table="sales_order",
            entry_column="id",
            direction="down",
        )
        codes = [warning["code"] for warning in result["warnings"]]
        self.assertIn("schema_ambiguous", codes)
        self.assertNotIn("no_entry", codes, "nothing was probed, so no row was found missing")
        self.assertEqual(result["summary"]["tablesHit"], 0)
        self.assertEqual(result["steps"], [])

    def test_a_qualified_entry_is_probed_even_when_the_name_is_shared(self):
        # The other side of the same coin: naming the schema settles the
        # question, so the catalogue is never asked and no warning is produced.
        calls = self._patched([{"schema": "sales", "column": "id"}], rows=[[1]])
        result = tracing.trace(
            {"id": "x", "name": "x", "kind": "sqlite", "config": {}},
            None,
            "1",
            entry_table="sales.sales_order",
            entry_column="id",
            direction="down",
        )
        self.assertTrue(result["entry"]["picked"], result["entry"])
        self.assertNotIn(
            "schema_ambiguous", [warning["code"] for warning in result["warnings"]]
        )
        self.assertEqual(calls[0], ("sales_order", "sales"))

    def _graph(self, edges):
        """Write a relation graph without going through discovery."""
        doc = relations.load({"id": "x", "name": "x", "kind": "sqlite", "config": {}})
        doc["edges"] = list(edges)
        relations.save({"id": "x", "name": "x", "kind": "sqlite", "config": {}}, doc)


class TraceShape(unittest.TestCase):
    """The reply shape a panel and a model both read."""

    def setUp(self):
        self.saved = os.environ.get("DB_MCP_RUNTIME")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name
        self.profile = {
            "id": "empty",
            "name": "empty",
            "kind": "sqlite",
            "config": {"file": str(Path(self.tmp.name) / "nothing.db")},
            "readOnly": True,
        }

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("DB_MCP_RUNTIME", None)
        else:
            os.environ["DB_MCP_RUNTIME"] = self.saved
        self.tmp.cleanup()

    def test_an_empty_graph_returns_the_whole_shape(self):
        path = Path(self.tmp.name) / "nothing.db"
        seed = sqlite3.connect(str(path))
        try:
            seed.execute("create table t (id integer primary key)")
            seed.commit()
        finally:
            seed.close()
        connection, close = engines.connect(self.profile, None)
        try:
            result = tracing.trace(self.profile, connection, "1")
        finally:
            close()
        self.assertEqual(
            set(result),
            {
                "value",
                "direction",
                "elapsedMs",
                "scene",
                "entry",
                "summary",
                "nodes",
                "steps",
                "stages",
                "outside",
                "pending",
                "warnings",
                "stoppedAt",
                "confirmTargets",
            },
        )
        self.assertEqual(
            set(result["summary"]),
            {
                "tablesHit",
                "tablesVisited",
                "rowsRead",
                "steps",
                "depthReached",
                "needsConfirm",
                "outside",
            },
        )
        self.assertIn("no_edges", [warning["code"] for warning in result["warnings"]])

    def test_the_clamps_are_applied(self):
        self.assertEqual(tracing._clamp(99, 1, 6, 3), 6)
        self.assertEqual(tracing._clamp(0, 1, 6, 3), 1)
        self.assertEqual(tracing._clamp("x", 1, 6, 3), 3)
        self.assertEqual(tracing._clamp(None, 1, 200, 20), 20)


if __name__ == "__main__":
    sys.exit(unittest.main(verbosity=2))
