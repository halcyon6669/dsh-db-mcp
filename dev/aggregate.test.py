"""The multi-source fan-out: naming sources, gating the statement, merging rows.

    python dev/aggregate.test.py

Two real SQLite files stand in for the shards, so nothing here needs a server.
"""
import os
import shutil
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

import aggregate  # noqa: E402
import engines  # noqa: E402
import store  # noqa: E402


class SourceResolution(unittest.TestCase):
    def setUp(self):
        self.saved = store.load_registry
        store.load_registry = lambda: {"groups": ["gauss", "empty"], "datasources": [
            {"id": "shard-a", "name": "Shard A", "kind": "gauss", "group": "gauss", "config": {}},
            {"id": "shard-b", "name": "Shard B", "kind": "gauss", "group": "gauss", "config": {}},
            {"id": "other", "name": "Other", "kind": "gauss", "group": "", "config": {}},
        ]}

    def tearDown(self):
        store.load_registry = self.saved

    def test_an_explicit_list_keeps_its_order(self):
        got = aggregate.resolve_sources(datasources=["shard-b", "shard-a"])
        self.assertEqual([item["id"] for item in got], ["shard-b", "shard-a"])

    def test_a_repeated_id_collapses(self):
        got = aggregate.resolve_sources(datasources=["shard-a", "shard-a"])
        self.assertEqual([item["id"] for item in got], ["shard-a"])

    def test_a_name_resolves_like_any_other_call(self):
        got = aggregate.resolve_sources(datasources=["shard a"])
        self.assertEqual([item["id"] for item in got], ["shard-a"])

    def test_an_unknown_id_says_which_ids_exist(self):
        with self.assertRaises(engines.DbError) as caught:
            aggregate.resolve_sources(datasources=["nope"])
        self.assertEqual(caught.exception.code, "user_error")
        self.assertIn("unknown datasource: nope", caught.exception.message)
        self.assertIn("shard-a", caught.exception.hint)

    def test_a_group_expands_in_registry_order(self):
        got = aggregate.resolve_sources(group="gauss")
        self.assertEqual([item["id"] for item in got], ["shard-a", "shard-b"])

    def test_the_list_wins_over_a_group(self):
        # `gauss` holds two sources, so this only passes if the list won.
        got = aggregate.resolve_sources(datasources=["shard-a"], group="gauss")
        self.assertEqual([item["id"] for item in got], ["shard-a"])

    def test_an_empty_group_is_an_error(self):
        with self.assertRaises(engines.DbError) as caught:
            aggregate.resolve_sources(group="empty")
        self.assertIn("has no sources", caught.exception.message)

    def test_an_unknown_group_says_which_groups_exist(self):
        with self.assertRaises(engines.DbError) as caught:
            aggregate.resolve_sources(group="nope")
        self.assertIn("unknown group: nope", caught.exception.message)
        self.assertIn("gauss", caught.exception.hint)

    def test_naming_nothing_is_an_error(self):
        with self.assertRaises(engines.DbError) as caught:
            aggregate.resolve_sources()
        self.assertIn("must name its sources", caught.exception.message)

    def test_an_empty_list_counts_as_named_nothing(self):
        with self.assertRaises(engines.DbError):
            aggregate.resolve_sources(datasources=[])

    def test_the_fan_out_is_capped(self):
        many = [f"s{index}" for index in range(aggregate.MAX_FANOUT + 1)]
        store.load_registry = lambda: {"datasources": [
            {"id": name, "name": name, "kind": "gauss", "config": {}} for name in many
        ]}
        with self.assertRaises(engines.DbError) as caught:
            aggregate.resolve_sources(datasources=many)
        self.assertIn("at most", caught.exception.message)


class FanOut(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="db-mcp-agg-")
        for name, rows in (("a", 3), ("b", 5), ("w1", 4), ("w2", 2)):
            connection = sqlite3.connect(Path(self.dir) / f"{name}.db")
            connection.execute("create table ledger (id integer, amount real)")
            connection.executemany("insert into ledger values (?, ?)",
                                   [(index, index * 10.0) for index in range(rows)])
            connection.commit()
            connection.close()
        self._registry = {"datasources": [
            {"id": "shard-a", "name": "A", "kind": "sqlite", "readOnly": True,
             "group": "gauss", "config": {"file": str(Path(self.dir) / "a.db")}},
            {"id": "shard-b", "name": "B", "kind": "sqlite", "readOnly": True,
             "group": "gauss", "config": {"file": str(Path(self.dir) / "b.db")}},
            {"id": "writable", "name": "W1", "kind": "sqlite", "readOnly": False,
             "allowDdl": True, "group": "", "config": {"file": str(Path(self.dir) / "w1.db")}},
            {"id": "writable2", "name": "W2", "kind": "sqlite", "readOnly": False,
             "allowDdl": True, "group": "", "config": {"file": str(Path(self.dir) / "w2.db")}},
        ]}
        self.saved = (store.load_registry, store.password_of)
        store.load_registry = lambda: self._registry
        store.password_of = lambda profile, secrets=None: None
        # The write cases must not depend on this machine's settings.json: the
        # global switch is answered from the runtime directory, so point it at the
        # throwaway directory and turn the switch on for the length of the case.
        self._environment = (os.environ.get("DB_MCP_RUNTIME"), os.environ.get("DB_MCP_ALLOW_WRITE"))
        os.environ["DB_MCP_RUNTIME"] = self.dir
        os.environ["DB_MCP_ALLOW_WRITE"] = "1"
        store._settings_cache = None

    def tearDown(self):
        store.load_registry, store.password_of = self.saved
        for name, previous in zip(("DB_MCP_RUNTIME", "DB_MCP_ALLOW_WRITE"), self._environment):
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous
        store._settings_cache = None
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_every_source_returns_its_own_rows(self):
        out = aggregate.run("select id, amount from ledger order by id",
                            datasources=["shard-a", "shard-b"])
        self.assertTrue(out["ok"])
        self.assertEqual([item["rowCount"] for item in out["sources"]], [3, 5])
        self.assertFalse(out["changed"])

    def test_a_missing_shard_is_reported_not_raised(self):
        self._registry["datasources"][1]["config"]["file"] = str(Path(self.dir) / "gone.db")
        out = aggregate.run("select id from ledger", datasources=["shard-a", "shard-b"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["failed"], ["shard-b"])
        self.assertEqual(out["sources"][1]["error"]["code"], "db_error")

    def test_every_shard_failing_fails_the_call(self):
        for item in self._registry["datasources"]:
            item["config"]["file"] = str(Path(self.dir) / "gone.db")
        out = aggregate.run("select id from ledger", datasources=["shard-a", "shard-b"])
        self.assertFalse(out["ok"])
        self.assertIn("no source answered", out["error"]["message"])
        # Both names, because a fan-out that named two sources and heard from
        # neither has two things to say and one line to say them in.
        self.assertIn("shard-a:", out["error"]["message"])
        self.assertIn("shard-b:", out["error"]["message"])

    def test_one_failing_source_answers_exactly_like_its_own_tool(self):
        # A fan-out that named one source *is* that source's own call. Prefixing
        # the failure with "no source answered: shard-a: " would make one broken
        # table read differently depending on which tool ran the same statement.
        out = aggregate.run("select id from no_such_table", datasources=["shard-a"])
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["message"],
                         "OperationalError: no such table: no_such_table")
        self.assertEqual(out["error"]["code"], "db_error")
        # The per-source card is still there: the panel renders it beside the error.
        self.assertEqual(len(out["sources"]), 1)
        self.assertEqual(out["failed"], ["shard-a"])
        self.assertEqual(out["mergeSkipped"], "no source answered")

    def test_one_failing_source_keeps_its_code_and_hint(self):
        # `code` and `hint` are what the caller branches on and what the panel
        # shows under the message; passing the body through must not flatten them.
        def refuse(profile, connection, statement, max_rows, full_text):
            raise engines.DbError("user_error", "this source said no", "ask another source")

        saved_connection = aggregate._open
        saved_execute = engines.execute_sql
        aggregate._open = lambda profile, secrets: (None, None)
        engines.execute_sql = refuse
        self.addCleanup(setattr, aggregate, "_open", saved_connection)
        self.addCleanup(setattr, engines, "execute_sql", saved_execute)
        out = aggregate.run("select id from ledger", datasources=["shard-a"])
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "user_error")
        self.assertEqual(out["error"]["message"], "this source said no")
        self.assertEqual(out["error"]["hint"], "ask another source")
        # A copy, not the card's own dict: the card is rendered from this same
        # answer, and one object shared by two fields is one edit away from the
        # error quietly rewriting a source that did not change.
        self.assertIsNot(out["error"], out["sources"][0]["error"])
        self.assertEqual(out["error"], out["sources"][0]["error"])

    def test_two_statements_are_refused(self):
        with self.assertRaises(engines.DbError) as caught:
            aggregate.run("select 1; select 2", datasources=["shard-a"])
        self.assertIn("statements", caught.exception.message)

    def test_max_rows_is_per_source(self):
        out = aggregate.run("select id from ledger", datasources=["shard-a", "shard-b"], max_rows=2)
        self.assertEqual([item["truncated"] for item in out["sources"]], [True, True])
        self.assertEqual([len(item["rows"]) for item in out["sources"]], [2, 2])

    def test_a_single_source_write_needs_no_consent(self):
        out = aggregate.run("update ledger set amount = amount + 1", datasources=["writable"])
        self.assertTrue(out["ok"])
        self.assertTrue(out["changed"])
        self.assertEqual(out["sources"][0]["affectedRows"], 4)
        self.assertFalse(out["partial"])

    def test_a_fan_out_write_is_refused_without_consent(self):
        with self.assertRaises(engines.DbError) as caught:
            aggregate.run("update ledger set amount = amount + 1",
                          datasources=["writable", "writable2"])
        self.assertIn("no cross-database transaction", caught.exception.message)

    def test_a_fan_out_write_runs_with_consent(self):
        out = aggregate.run("update ledger set amount = amount + 1",
                            datasources=["writable", "writable2"], confirm_no_transaction=True)
        self.assertTrue(out["ok"])
        self.assertEqual([item["affectedRows"] for item in out["sources"]], [4, 2])
        self.assertFalse(out["partial"])

    def test_a_read_only_shard_refuses_its_part_of_a_write(self):
        out = aggregate.run("update ledger set amount = 0",
                            datasources=["shard-a", "writable"],
                            confirm_no_transaction=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["failed"], ["shard-a"])
        self.assertIn("read-only", out["sources"][0]["error"]["message"])
        self.assertEqual(out["sources"][1]["affectedRows"], 4)
        self.assertTrue(out["partial"])

    def test_a_ddl_write_is_gated_per_source(self):
        self._registry["datasources"][2]["allowDdl"] = False
        with self.assertRaises(engines.DbError) as caught:
            aggregate.run("create table extra (id integer)", datasources=["writable"])
        self.assertIn("does not allow DDL", caught.exception.message)

    def test_rows_concatenate_in_source_order(self):
        out = aggregate.run("select id, amount from ledger order by id",
                            datasources=["shard-a", "shard-b"], merge=True)
        self.assertEqual(out["merged"]["rowCount"], 8)
        self.assertEqual([row[0] for row in out["merged"]["rows"]], [0, 1, 2, 0, 1, 2, 3, 4])

    def test_ordering_across_shards(self):
        out = aggregate.run("select id, amount from ledger", datasources=["shard-a", "shard-b"],
                            merge=True, order_by=["-amount", "id"])
        self.assertEqual([row[1] for row in out["merged"]["rows"]],
                         [40.0, 30.0, 20.0, 20.0, 10.0, 10.0, 0.0, 0.0])

    def test_an_unknown_order_column_is_refused(self):
        with self.assertRaises(engines.DbError) as caught:
            aggregate.run("select id from ledger", datasources=["shard-a"],
                          merge=True, order_by=["total"])
        self.assertIn("unknown column", caught.exception.message)

    def test_an_unknown_order_column_is_refused_even_when_the_columns_drift(self):
        # Drift is the answer to "why is there no table", never to "which column
        # did you mean": a typo in `order_by` has to be named whatever the shards
        # returned, or the caller reads `mergeSkipped` and never learns the sort
        # was refused.
        connection = sqlite3.connect(Path(self.dir) / "b.db")
        connection.execute("drop table ledger")
        connection.execute("create table ledger (id integer, total real)")
        connection.execute("insert into ledger values (1, 5.0)")
        connection.commit()
        connection.close()
        with self.assertRaises(engines.DbError) as caught:
            aggregate.run("select * from ledger", datasources=["shard-a", "shard-b"],
                          merge=True, order_by=["nope"])
        self.assertEqual(caught.exception.code, "user_error")
        self.assertIn("nope", caught.exception.message)

    def test_a_write_refuses_order_by_before_opening_a_connection(self):
        with self.assertRaises(engines.DbError) as caught:
            aggregate.run("update ledger set amount = 99",
                          datasources=["writable", "writable2"],
                          order_by=["id"], confirm_no_transaction=True)
        self.assertEqual(caught.exception.code, "user_error")
        self.assertIn("order_by", caught.exception.message)
        # Nothing opened: the rows are exactly as setUp left them.
        for name, rows in (("w1", 4), ("w2", 2)):
            connection = sqlite3.connect(Path(self.dir) / f"{name}.db")
            amounts = [row[0] for row in connection.execute("select amount from ledger")]
            connection.close()
            self.assertEqual(amounts, [index * 10.0 for index in range(rows)])

    def test_one_connection_per_source_rather_than_waves(self):
        # A wave would make a 16-source call outlive the deadline the caller set,
        # and the failure would look like a broken tool rather than a slow query.
        recorded = {}

        class InlinePool:
            def __init__(self, max_workers=None):
                recorded["max_workers"] = max_workers

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def submit(self, function, *arguments):
                future = type("Done", (), {})()
                future.result = lambda: function(*arguments)
                return future

        names = [f"shard-{index}" for index in range(10)]
        self._registry["datasources"] = [
            {"id": name, "name": name, "kind": "sqlite", "readOnly": True, "group": "",
             "config": {"file": str(Path(self.dir) / "a.db")}}
            for name in names
        ]
        # `aggregate` reaches the pool through `concurrent.futures`, so that is
        # the name to stand in for (restored by the patcher on the way out).
        real = aggregate.concurrent.futures.ThreadPoolExecutor
        aggregate.concurrent.futures.ThreadPoolExecutor = InlinePool
        self.addCleanup(setattr, aggregate.concurrent.futures, "ThreadPoolExecutor", real)
        out = aggregate.run("select id from ledger", datasources=names)
        self.assertTrue(out["ok"])
        self.assertEqual(recorded["max_workers"], 10)

    def test_drifted_columns_are_not_zipped(self):
        connection = sqlite3.connect(Path(self.dir) / "b.db")
        connection.execute("drop table ledger")
        connection.execute("create table ledger (id integer, total real)")
        connection.execute("insert into ledger values (1, 5.0)")
        connection.commit()
        connection.close()
        # `select *` rather than `select id, total`: the statement has to reach
        # both shards for the column lists to disagree, and shard-a has no
        # `total` to name. The drift is the answer here, not a missing column.
        out = aggregate.run("select * from ledger", datasources=["shard-a", "shard-b"])
        self.assertIsNone(out["merged"])
        self.assertIn("returned", out["mergeSkipped"])
        self.assertEqual(len(out["sources"]), 2)
        # Both shards answered: the refusal above is about the column lists
        # disagreeing, not about a shard that never produced rows.
        self.assertEqual([item["ok"] for item in out["sources"]], [True, True])

    def test_a_truncated_shard_makes_the_merge_partial(self):
        out = aggregate.run("select id from ledger", datasources=["shard-a", "shard-b"],
                            merge=True, max_rows=2)
        self.assertTrue(out["merged"]["partial"])

    def test_a_merge_is_optional(self):
        out = aggregate.run("select id from ledger", datasources=["shard-a", "shard-b"], merge=False)
        self.assertIsNone(out["merged"])

    def test_a_write_has_nothing_to_merge(self):
        out = aggregate.run("update ledger set amount = 0", datasources=["writable"])
        self.assertTrue(out["ok"])
        self.assertIsNone(out["merged"])
        self.assertIn("no rows to merge", out["mergeSkipped"])

    def test_every_row_knows_which_source_it_came_from(self):
        out = aggregate.run("select id, amount from ledger order by id",
                            datasources=["shard-a", "shard-b"])
        merged = out["merged"]
        self.assertEqual(len(merged["rowSources"]), merged["rowCount"])
        self.assertEqual(merged["rowSources"], ["shard-a"] * 3 + ["shard-b"] * 5)

    def test_a_sorted_merge_keeps_each_row_with_its_source(self):
        out = aggregate.run("select id, amount from ledger",
                            datasources=["shard-a", "shard-b"],
                            order_by=["-amount", "id"])
        merged = out["merged"]
        # The fixture: shard-a holds amounts 0/10/20 (ids 0/1/2), shard-b holds
        # 0/10/20/30/40 (ids 0/1/2/3/4). Descending by amount, then ascending by
        # id. The 20s and the 10s and the 0s each tie on both keys, and a tie keeps
        # the order they were stacked in — shard-a's row first.
        self.assertEqual(merged["rowSources"], ["shard-b", "shard-b", "shard-a",
                                                "shard-b", "shard-a", "shard-b",
                                                "shard-a", "shard-b"])
        self.assertEqual([row[1] for row in merged["rows"]],
                         [40.0, 30.0, 20.0, 20.0, 10.0, 10.0, 0.0, 0.0])

    def test_a_capped_merge_keeps_the_total_it_was_cut_from(self):
        out = aggregate.run("select id from ledger", datasources=["shard-a", "shard-b"],
                            merge_limit=3)
        merged = out["merged"]
        self.assertEqual(merged["rowCount"], 3)
        self.assertTrue(merged["truncated"])
        self.assertEqual(merged["stackedTotal"], 8)
        self.assertEqual(len(merged["rowSources"]), 3)

    def test_an_uncapped_merge_reports_the_same_total_twice(self):
        out = aggregate.run("select id from ledger", datasources=["shard-a", "shard-b"])
        merged = out["merged"]
        self.assertFalse(merged["truncated"])
        self.assertEqual(merged["stackedTotal"], merged["rowCount"])

    def test_ordering_and_a_cap_compose(self):
        # Ordering chooses which rows survive the cap, so the two are not
        # independent: the cap must cut the sorted order, not the stacked one.
        out = aggregate.run("select id, amount from ledger",
                            datasources=["shard-a", "shard-b"],
                            order_by=["-amount", "id"], merge_limit=3)
        merged = out["merged"]
        self.assertEqual([row[0] for row in merged["rows"]], [4, 3, 2])
        self.assertEqual([row[1] for row in merged["rows"]], [40.0, 30.0, 20.0])
        self.assertEqual(merged["rowSources"], ["shard-b", "shard-b", "shard-a"])
        self.assertEqual(merged["rowCount"], 3)
        self.assertEqual(merged["stackedTotal"], 8)
        self.assertTrue(merged["truncated"])

    def test_a_numeric_column_compares_as_a_number_not_as_text(self):
        # numeric(12,2) reaches the merged table as a JSON string, so the
        # comparator sees TEXT: sorting it as text puts "10" before "9".
        out = aggregate.run("select '9' as n union all select '10' union all select '2'",
                            datasources=["shard-a", "shard-b"], order_by=["n"])
        self.assertEqual([row[0] for row in out["merged"]["rows"]],
                         ["2", "2", "9", "9", "10", "10"])

    def test_two_spellings_of_one_number_compare_equal(self):
        # "2.0" and "2" are the same value, so neither may sort before the
        # other: they tie, and a tie keeps the order they were stacked in —
        # shard-a's two rows first, each spelling in the order the query wrote
        # it. As text "2" would come first and the result would be 2,2,2.0,2.0.
        out = aggregate.run("select '2.0' as n union all select '2'",
                            datasources=["shard-a", "shard-b"], order_by=["n"])
        self.assertEqual([row[0] for row in out["merged"]["rows"]],
                         ["2.0", "2", "2.0", "2"])

    def test_text_that_only_looks_numeric_stays_text(self):
        # Hex, an infinity, the empty string and an underscore separator are not
        # numbers. Reading them as numbers would order a version column as a
        # quantity, so the guard has to be visible: as text "0x10" sorts before
        # "0x9", while read as hex 16 against 9 it would come last.
        out = aggregate.run(
            "select '0x10' as n union all select '0x9' union all select 'inf'"
            " union all select '1_0' union all select ''",
            datasources=["shard-a"], order_by=["n"])
        self.assertEqual([row[0] for row in out["merged"]["rows"]],
                         ["", "0x10", "0x9", "1_0", "inf"])

    def test_an_infinity_and_a_nan_are_words_not_numbers(self):
        # Only a FINITE decimal counts as a number read from text. `inf` and
        # `nan` parse as `Decimal` but have no order among themselves, so a
        # comparator that trusted `Decimal` alone would raise here and take the
        # whole merge down; as text they order normally.
        out = aggregate.run("select 'nan' as n union all select 'inf'",
                            datasources=["shard-a"], order_by=["n"])
        self.assertEqual([row[0] for row in out["merged"]["rows"]], ["inf", "nan"])



if __name__ == "__main__":
    sys.exit(unittest.main(verbosity=2))
