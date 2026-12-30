"""Data-driven relation candidates: strict keys, aggregate evidence, plans, trust.

Every test uses a throwaway runtime directory and SQLite file. No real
datasource, audit log or relation graph is touched.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

PACKAGE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtimedir as _runtimedir  # noqa: E402

_runtimedir.require_test_runtime(__file__)
sys.path.insert(0, str(PACKAGE / "server"))

import engines  # noqa: E402
import profiling  # noqa: E402
import relations  # noqa: E402
import store  # noqa: E402


def source(db_file: str) -> dict:
    return {
        "id": "profiled-demo", "name": "Profiled demo", "kind": "sqlite",
        "config": {"file": db_file}, "readOnly": True,
    }


class ProfilingTests(unittest.TestCase):
    def setUp(self):
        self.saved = os.environ.get("DB_MCP_RUNTIME")
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_MCP_RUNTIME"] = self.tmp.name
        profiling.clear_pending()
        self.db_file = str(Path(self.tmp.name) / "profile-demo.sqlite")
        conn = sqlite3.connect(self.db_file)
        conn.executescript(
            "CREATE TABLE customers(id INTEGER PRIMARY KEY, email TEXT UNIQUE, note TEXT);"
            "CREATE TABLE clean_orders(id INTEGER PRIMARY KEY, customer_id INTEGER, memo TEXT);"
            "CREATE TABLE orphan_orders(id INTEGER PRIMARY KEY, customer_id INTEGER);"
            "CREATE TABLE empty_orders(id INTEGER PRIMARY KEY, customer_id INTEGER);"
            "CREATE TABLE low_orders(id INTEGER PRIMARY KEY, customer_id INTEGER);"
        )
        conn.executemany(
            "INSERT INTO customers VALUES (?,?,?)",
            [(i, f"alice{i}@example.test", f"SECRET-CUSTOMER-{i}") for i in range(1, 101)],
        )
        conn.executemany(
            "INSERT INTO clean_orders VALUES (?,?,?)",
            [(i, (i % 30) + 1, f"SECRET-MEMO-{i}") for i in range(1, 61)],
        )
        conn.executemany(
            "INSERT INTO orphan_orders VALUES (?,?)",
            [(i, ((i % 30) + 1) if i <= 50 else 999) for i in range(1, 61)],
        )
        conn.executemany("INSERT INTO low_orders VALUES (?,?)", [(i, (i % 3) + 1) for i in range(1, 60)])
        conn.commit()
        conn.close()
        self.profile = source(self.db_file)
        self.connection, self.close = engines.connect(self.profile, None)

    def tearDown(self):
        self.close()
        profiling.clear_pending()
        if self.saved is None:
            os.environ.pop("DB_MCP_RUNTIME", None)
        else:
            os.environ["DB_MCP_RUNTIME"] = self.saved
        shutil.rmtree(self.tmp.name, ignore_errors=True)

    def _shallow(self, tables=None, limit=None):
        return profiling.profile_relations(
            self.profile, self.connection,
            tables=tables or ["customers", "clean_orders", "orphan_orders", "empty_orders", "low_orders"],
            limit=limit,
        )

    @staticmethod
    def _candidate(result, child, parent):
        return next((item for item in result["candidates"] if item["from"] == {"table": child[0], "column": child[1]} and item["to"] == {"table": parent[0], "column": parent[1]}), None)

    def test_shallow_grades_and_strict_contract(self):
        result = self._shallow()
        self.assertEqual(result["depth"], "shallow")
        self.assertEqual(result["method"], "server_profile")
        clean = self._candidate(result, ("clean_orders", "customer_id"), ("customers", "id"))
        self.assertIsNotNone(clean)
        self.assertEqual(clean["grade"], "B")
        self.assertTrue(clean["needsConfirmation"])
        self.assertEqual(clean["status"], "candidate")
        self.assertEqual(clean["source"], "profiled")
        self.assertEqual(clean["from"], {"table": "clean_orders", "column": "customer_id"})
        self.assertEqual(clean["to"], {"table": "customers", "column": "id"})
        self.assertEqual(clean["profile"]["sampling"]["observedRows"], 60)
        self.assertFalse(clean["profile"]["coverage"]["complete"])
        self.assertEqual(clean["profile"]["observed"]["unmatchedDistinct"], 0)

        orphan = self._candidate(result, ("orphan_orders", "customer_id"), ("customers", "id"))
        self.assertEqual(orphan["grade"], "D")
        self.assertFalse(orphan["needsConfirmation"])
        self.assertGreater(orphan["profile"]["observed"]["unmatchedDistinct"], 0)

        empty = self._candidate(result, ("empty_orders", "customer_id"), ("customers", "id"))
        self.assertEqual(empty["grade"], "C")
        self.assertEqual(empty["profile"]["coverage"]["reason"], "empty_sample")

        low = self._candidate(result, ("low_orders", "customer_id"), ("customers", "id"))
        self.assertEqual(low["grade"], "D")
        self.assertIn("commonDomain", low["profile"]["flags"])

        for item in result["candidates"]:
            self.assertEqual(item["status"], "candidate")
            self.assertEqual(item["source"], "profiled")
            self.assertNotIn("SECRET-", json.dumps(item))
            self.assertNotIn("alice", json.dumps(item))

    def test_text_columns_never_pair_with_numeric_keys(self):
        result = self._shallow()
        for item in result["candidates"]:
            if item["to"] == {"table": "customers", "column": "id"}:
                self.assertNotIn(item["from"]["column"], {"email", "note", "memo"})
        graph = relations.load(self.profile)
        self.assertFalse(any(edge["from"]["column"] in ("memo", "note", "email") for edge in graph["edges"]))

    def test_evidence_on_disk_is_aggregate_only(self):
        result = self._shallow()
        self.assertTrue(result["candidates"])
        graph_file = relations.path_of(self.profile)
        raw = graph_file.read_text(encoding="utf-8")
        for secret in ("SECRET-CUSTOMER", "SECRET-MEMO", "alice1@example.test", "orders WHERE", "customer_id = ?"):
            self.assertNotIn(secret, raw)
        saved = json.loads(raw)
        clean = next(edge for edge in saved["edges"] if edge["from"]["table"] == "clean_orders" and edge["from"]["column"] == "customer_id" and edge["to"]["table"] == "customers")
        self.assertEqual(clean["profile"]["grade"], "B")
        self.assertEqual(clean["profile"]["sampling"]["observedRows"], 60)
        self.assertEqual(list((Path(self.tmp.name) / "audit").glob("*")) if (Path(self.tmp.name) / "audit").exists() else [], [])

    def test_confirm_runs_only_the_named_plan_and_cannot_be_reused(self):
        shallow = self._shallow()
        plan = next(item for item in shallow["needsConfirm"] if item["pair"]["from"]["table"] == "clean_orders")
        self.assertTrue(plan["probeId"].startswith("probe_"))
        self.assertEqual(plan["reason"], "sample_only")

        result = profiling.profile_relations(self.profile, self.connection, confirm=[plan["probeId"]])
        self.assertEqual(result["depth"], "full")
        self.assertEqual(result["testedPairs"], 1)
        self.assertEqual(result["needsConfirm"], [])
        done = result["candidates"][0]
        self.assertEqual(done["from"], {"table": "clean_orders", "column": "customer_id"})
        self.assertEqual(done["grade"], "A")
        self.assertTrue(done["profile"]["coverage"]["complete"])
        self.assertEqual(done["profile"]["observed"]["orphanRows"], 0)
        self.assertEqual(done["status"], "candidate")
        self.assertEqual(done["source"], "profiled")

        with self.assertRaises(store.StoreError) as caught:
            profiling.profile_relations(self.profile, self.connection, confirm=[plan["probeId"]])
        self.assertEqual(caught.exception.code, "user_error")

    def test_full_probe_finds_orphans_even_when_sample_looked_clean(self):
        profiling._PENDING.clear()
        # The sample misses the orphan hidden after the head cap.
        conn = sqlite3.connect(self.db_file)
        conn.execute("DROP TABLE low_orders")
        conn.execute("DROP TABLE empty_orders")
        conn.execute("DROP TABLE orphan_orders")
        conn.execute("DROP TABLE clean_orders")
        conn.execute("CREATE TABLE late_orphans(id INTEGER PRIMARY KEY, customer_id INTEGER)")
        conn.executemany("INSERT INTO late_orphans VALUES (?,?)", [(i, (i % 15) + 1 if i <= 30 else (i % 30) + 1) for i in range(1, 501)])
        conn.execute("INSERT INTO late_orphans VALUES (1000, 999999)")
        conn.commit()
        conn.close()
        (Path(self.tmp.name) / "settings.json").write_text(json.dumps({"profiling": {"rowCap": 30, "minSample": 20}}), encoding="utf-8")
        shallow = profiling.profile_relations(self.profile, self.connection, tables=["customers", "late_orphans"])
        late = self._candidate(shallow, ("late_orphans", "customer_id"), ("customers", "id"))
        self.assertEqual(late["grade"], "B")
        late_plan = next(item for item in shallow["needsConfirm"] if item["pair"]["from"]["table"] == "late_orphans")
        late_full = profiling.profile_relations(self.profile, self.connection, confirm=[late_plan["probeId"]])
        self.assertEqual(late_full["candidates"][0]["grade"], "D")
        self.assertTrue(late_full["candidates"][0]["profile"]["coverage"]["complete"])
        self.assertEqual(late_full["candidates"][0]["profile"]["observed"]["orphanRows"], 1)

    def test_expired_or_changed_catalog_plan_is_rejected(self):
        shallow = self._shallow(tables=["customers", "clean_orders"])
        plan = next(item for item in shallow["needsConfirm"] if item["pair"]["from"]["table"] == "clean_orders")
        profiling._PENDING[plan["probeId"]]["expiresAt"] = time.time() - 1
        with self.assertRaises(store.StoreError) as expired:
            profiling.profile_relations(self.profile, self.connection, confirm=[plan["probeId"]])
        self.assertEqual(expired.exception.code, "user_error")

        profiling.clear_pending()
        fresh = self._shallow(tables=["customers", "clean_orders"])
        plan = next(item for item in fresh["needsConfirm"] if item["pair"]["from"]["table"] == "clean_orders")
        conn = sqlite3.connect(self.db_file)
        conn.execute("ALTER TABLE clean_orders ADD COLUMN extra TEXT")
        conn.commit()
        conn.close()
        with self.assertRaises(store.StoreError) as changed:
            profiling.profile_relations(self.profile, self.connection, confirm=[plan["probeId"]])
        self.assertEqual(changed.exception.code, "user_error")
        self.assertIn("catalog changed", changed.exception.message)

    def test_failed_batch_does_not_consume_any_plan(self):
        shallow = self._shallow(tables=["customers", "clean_orders", "orphan_orders"])
        plans = [item["probeId"] for item in shallow["needsConfirm"] if item["pair"]["from"]["table"] in ("clean_orders", "orphan_orders")]
        self.assertGreaterEqual(len(plans), 1)
        if len(plans) >= 2:
            profiling._PENDING[plans[1]]["expiresAt"] = time.time() - 1
            with self.assertRaises(store.StoreError):
                profiling.profile_relations(self.profile, self.connection, confirm=plans)
            self.assertIn(plans[0], profiling._PENDING)
        else:
            self.skipTest("only one eligible plan in this scope")

    def test_plan_is_bound_to_its_datasource_and_foreign_ids_fail(self):
        shallow = self._shallow(tables=["customers", "clean_orders"])
        plan = shallow["needsConfirm"][0]["probeId"]
        other = dict(self.profile, id="another-source")
        with self.assertRaises(store.StoreError) as wrong:
            profiling.profile_relations(other, self.connection, confirm=[plan])
        self.assertIn("another datasource", wrong.exception.message)
        with self.assertRaises(store.StoreError):
            profiling.profile_relations(self.profile, self.connection, confirm=["probe_invented"])

    def test_limit_and_scope_are_bounded(self):
        result = self._shallow(tables=["customers", "clean_orders"], limit=1)
        self.assertEqual(result["testedPairs"], 1)
        self.assertGreater(result["untestedPairs"], 0)
        with self.assertRaises(store.StoreError):
            self._shallow(tables=["not_a_table"])
        with self.assertRaises(store.StoreError):
            self._shallow(tables=[f"t{i}" for i in range(101)])

    def test_rejected_edge_stays_rejected_and_other_trust_is_untouched(self):
        shallow = self._shallow(tables=["customers", "clean_orders"])
        edge = next(item for item in shallow["candidates"] if item["from"]["table"] == "clean_orders")
        relations.reject(self.profile, edge["edgeId"], reason="profiling is only a hint", reviewer="human")
        again = self._shallow(tables=["customers", "clean_orders"])
        rejected = next(item for item in again["candidates"] if item["edgeId"] == edge["edgeId"])
        self.assertEqual(rejected["status"], "rejected")
        self.assertFalse(rejected["needsConfirmation"])
        self.assertFalse([need for need in again["needsConfirm"] if need["edgeId"] == edge["edgeId"]])
        # record_profile reports the skip and leaves the rejected edge unchanged.
        stored = next(item for item in relations.load(self.profile)["edges"] if item["id"] == edge["edgeId"])
        self.assertEqual(stored["status"], "rejected")
        self.assertNotEqual(stored.get("profile", {}).get("profiledAt"), rejected["profile"]["profiledAt"] if stored.get("profile") else None)

        # Approved edges keep their trust when only observations change.
        shallow2 = self._shallow(tables=["customers", "clean_orders"])
        target = next(
            item for item in shallow2["candidates"]
            if item["from"]["table"] == "clean_orders" and item["edgeId"] != edge["edgeId"] and item["status"] == "candidate"
        )
        relations.record_verification(
            self.profile, target["edgeId"],
            {"valid": True, "reasons": [], "provenance": ["live catalog"]},
        )
        relations.approve(self.profile, target["edgeId"], reviewer="human")
        changed = self._shallow(tables=["customers", "clean_orders"])
        still = next(item for item in changed["candidates"] if item["edgeId"] == target["edgeId"])
        self.assertEqual(still["status"], "approved")

    def test_read_only_persist_false_writes_no_graph(self):
        result = profiling.profile_relations(
            self.profile, self.connection, tables=["customers", "clean_orders"], persist=False,
        )
        self.assertTrue(result["candidates"])
        self.assertEqual(result["candidates"][0]["status"], "not_saved")
        self.assertFalse(relations.path_of(self.profile).exists())
        plan = next(item for item in result["needsConfirm"] if item["pair"]["from"]["table"] == "clean_orders")
        self.assertTrue(plan["probeId"].startswith("probe_"))

    def test_unsupported_engine_is_a_user_error(self):
        bogus = dict(self.profile, kind="oracle")
        with self.assertRaises(store.StoreError) as caught:
            profiling.profile_relations(bogus, self.connection)
        self.assertEqual(caught.exception.code, "user_error")

    def test_gauss_error_echoing_connect_timeout_is_not_a_timeout(self):
        profiler = profiling._Profiler({"kind": "gauss"}, None, {"budgetMs": 1000})
        error = RuntimeError(
            "ParameterError: could not pack parameter $1::INTEGER for transfer\n"
            "CODE: --PIO\nLOCATION: CLIENT\nDETAIL: Decimal('1.50')\n"
            "CONNECTOR: [IP4] pq://gaussdb:***@127.0.0.1:15432/postgres?[connect_timeout]=10"
        )
        self.assertEqual(profiler._classify(error), "query_error")
        self.assertEqual(profiler._classify(TimeoutError("statement timed out")), "timeout")

    def test_gaussdb_shallow_confirm_and_pagination(self):
        """GaussDB uses postgres-style SQL through the py_opengauss cursor.

        The fake raw connection speaks py_opengauss' `prepare(sql)(*params)`
        surface over an attached in-memory SQLite schema named `public`.
        Metadata is stubbed because openGauss catalogs are not SQLite's. The
        actual `_GaussConnection`/`_GaussCursor` wrapper remains in the path,
        so placeholder rewriting and `fetchmany` are exercised end to end.
        """
        raw_db = sqlite3.connect(":memory:")
        raw_db.execute("ATTACH DATABASE ':memory:' AS public")
        raw_db.execute('CREATE TABLE "public"."customers" (id INTEGER PRIMARY KEY, email TEXT)')
        raw_db.execute('CREATE TABLE "public"."orders" (id INTEGER PRIMARY KEY, customer_id INTEGER, amount NUMERIC)')
        raw_db.executemany(
            'INSERT INTO "public"."customers" VALUES (?, ?)',
            [(i, f"gauss{i}@example.test") for i in range(1, 41)],
        )
        raw_db.executemany(
            'INSERT INTO "public"."orders" VALUES (?, ?, ?)',
            [(i, (i % 30) + 1, f"{i}.50") for i in range(1, 41)],
        )
        raw_db.commit()
        self.addCleanup(raw_db.close)

        metadata = {
            "customers": {
                "schema": "public", "table": "customers",
                "columns": [{"name": "id", "type": "integer"}, {"name": "email", "type": "text"}],
                "primaryKey": ["id"], "indexes": [],
            },
            "orders": {
                "schema": "public", "table": "orders",
                "columns": [
                    {"name": "id", "type": "integer"},
                    {"name": "customer_id", "type": "integer"},
                    {"name": "amount", "type": "numeric"},
                ],
                "primaryKey": ["id"], "indexes": [],
            },
        }

        class _FakeGaussRaw:
            def __init__(self):
                self.prepared = []
                self.direct = []

            def prepare(self, sql):
                self.prepared.append(sql)

                def statement(*params):
                    if sql.lstrip().upper().startswith("SET "):
                        statement.column_names = []
                        return ("SET", None)
                    # py_opengauss infers the bind type from the column. A
                    # Decimal sent to an INTEGER predicate fails on the client.
                    if 'FROM "public"."customers"' in sql and " IN (" in sql and any(
                        not isinstance(param, int) or isinstance(param, bool) for param in params
                    ):
                        raise RuntimeError(
                            "ParameterError: could not pack parameter $1::INTEGER for transfer\n"
                            "CODE: --PIO\nLOCATION: CLIENT\nDETAIL: Decimal('1.50')\n"
                            "CONNECTOR: [IP4] pq://gaussdb:***@127.0.0.1:15432/postgres?[connect_timeout]=10"
                        )
                    translated = sql
                    for index in range(len(params), 0, -1):
                        translated = translated.replace(f"${index}", "?")
                    cursor = raw_db.execute(translated, params)
                    statement.column_names = [column[0] for column in cursor.description or []]
                    rows = cursor.fetchall()
                    if "amount" in statement.column_names:
                        amount = statement.column_names.index("amount")
                        rows = [
                            tuple(Decimal(str(value)) if index == amount and value is not None else value
                                  for index, value in enumerate(row))
                            for row in rows
                        ]
                    return rows

                statement.column_names = []
                return statement

            def execute(self, sql):
                self.direct.append(sql)

            def close(self):
                pass

        raw = _FakeGaussRaw()
        gauss = {
            "id": "gauss-profile-demo", "name": "Gauss demo", "kind": "gauss",
            "config": {"host": "127.0.0.1", "port": 15432, "database": "demo", "schema": "public"},
            "readOnly": True,
        }
        connection = engines._GaussConnection(raw)

        def list_tables(_profile, _connection, _schema, limit=500):
            return {
                "tables": [
                    {"name": info["table"], "schema": info["schema"], "type": "TABLE"}
                    for info in metadata.values()
                ],
                "truncated": False,
            }

        def describe_table(_profile, _connection, table, schema, **_kwargs):
            info = metadata[table]
            return {
                "schema": schema or info["schema"], "table": table, "columns": info["columns"],
                "primaryKey": info["primaryKey"], "indexes": info["indexes"], "rowEstimate": 40,
            }

        with mock.patch.object(engines, "list_tables", side_effect=list_tables), \
                mock.patch.object(engines, "describe_table", side_effect=describe_table):
            shallow = profiling.profile_relations(
                gauss, connection, tables=["customers", "orders"], limit=5, persist=False,
            )
            candidate = next(
                item for item in shallow["candidates"] if item["from"]["column"] == "customer_id"
            )
            self.assertEqual(candidate["from"], {"schema": "public", "table": "orders", "column": "customer_id"})
            self.assertEqual(candidate["to"], {"schema": "public", "table": "customers", "column": "id"})
            self.assertEqual(candidate["grade"], "B")
            self.assertEqual(candidate["profile"]["sampling"]["observedRows"], 40)
            self.assertEqual(candidate["profile"]["observed"]["matchedDistinct"], 30)
            self.assertEqual(candidate["profile"]["observed"]["unmatchedDistinct"], 0)
            # Strict identity does not equate Decimal with int. Do not ask
            # GaussDB to bind a type it cannot compare; the distinct values are
            # still recorded as probed and unmatched.
            numeric = next(
                item for item in shallow["candidates"] if item["from"]["column"] == "amount"
            )
            self.assertEqual(numeric["grade"], "D")
            self.assertEqual(numeric["profile"]["coverage"]["reason"], "sample_only")
            self.assertEqual(numeric["profile"]["observed"]["matchedDistinct"], 0)
            self.assertEqual(numeric["profile"]["observed"]["unmatchedDistinct"], 40)
            self.assertTrue(any("SELECT" in sql and 'FROM "public"."orders"' in sql for sql in raw.prepared))
            self.assertTrue(any("$1" in sql and 'FROM "public"."customers"' in sql for sql in raw.prepared))
            self.assertFalse(any("typeof(" in sql.lower() for sql in raw.prepared))
            plan = next(
                item for item in shallow["needsConfirm"] if item["pair"]["from"]["column"] == "customer_id"
            )
            full = profiling.profile_relations(gauss, connection, confirm=[plan["probeId"]], persist=False)

        self.assertEqual(full["depth"], "full")
        confirmed = next(item for item in full["candidates"] if item["from"]["column"] == "customer_id")
        self.assertEqual(confirmed["grade"], "A")
        self.assertEqual(confirmed["profile"]["observed"]["orphanRows"], 0)
        self.assertTrue(confirmed["profile"]["coverage"]["complete"])
        self.assertTrue(any("NOT EXISTS" in sql and "COUNT(*)" in sql for sql in raw.prepared))
        self.assertFalse(any("typeof(" in sql.lower() for sql in raw.prepared))
        self.assertIn("ROLLBACK", raw.direct)

    def test_ranked_pairs_keep_each_tables_own_schema(self):
        infos = [
            {
                "schema": "public", "table": "customers",
                "columns": [{"name": "id", "type": "integer"}],
                "primaryKey": ["id"], "indexes": [],
            },
            {
                "schema": "sales", "table": "orders",
                "columns": [{"name": "customer_id", "type": "integer"}],
                "primaryKey": ["id"], "indexes": [],
            },
        ]
        pairs = profiling._rank_pairs(infos)
        pair = next(p for p in pairs if p.parent.table == "customers" and p.child.table == "orders")
        self.assertEqual(pair.parent.schema, "public")
        self.assertEqual(pair.child.schema, "sales")
        self.assertEqual(pair.child.endpoint_dict(), {"schema": "sales", "table": "orders", "column": "customer_id"})

    def test_profile_relations_asks_schema_before_table_limit_then_profiles_that_schema(self):
        """A truncated listing must still name every schema before asking tables.

        `list_tables.schemas` is built from the complete catalogue; `tables` is
        cut at the listing limit. Reading owners from the cut list loses a schema
        that lies past the limit and turns the schema question into the wrong
        "pass tables=[...]" hint. Once a schema is chosen the listing is scoped
        to that schema and ordinary profiling proceeds.
        """
        raw_db = sqlite3.connect(":memory:")
        raw_db.execute("ATTACH DATABASE ':memory:' AS sales")
        raw_db.execute('CREATE TABLE "sales"."customers" (id INTEGER PRIMARY KEY, email TEXT)')
        raw_db.execute('CREATE TABLE "sales"."orders" (id INTEGER PRIMARY KEY, customer_id INTEGER)')
        raw_db.executemany(
            'INSERT INTO "sales"."customers" VALUES (?, ?)',
            [(i, f"sales{i}@example.test") for i in range(1, 41)],
        )
        raw_db.executemany(
            'INSERT INTO "sales"."orders" VALUES (?, ?)',
            [(i, (i % 30) + 1) for i in range(1, 41)],
        )
        raw_db.commit()
        self.addCleanup(raw_db.close)

        class _FakeGaussRaw:
            def __init__(self):
                self.prepared = []

            def prepare(self, sql):
                self.prepared.append(sql)

                def statement(*params):
                    if sql.lstrip().upper().startswith("SET "):
                        statement.column_names = []
                        return ("SET", None)
                    translated = sql
                    for index in range(len(params), 0, -1):
                        translated = translated.replace(f"${index}", "?")
                    cursor = raw_db.execute(translated, params)
                    statement.column_names = [column[0] for column in cursor.description or []]
                    return cursor.fetchall()

                statement.column_names = []
                return statement

            def execute(self, sql):
                pass

            def close(self):
                pass

        metadata = {
            "customers": {
                "schema": "sales", "table": "customers",
                "columns": [{"name": "id", "type": "integer"}, {"name": "email", "type": "text"}],
                "primaryKey": ["id"], "indexes": [],
            },
            "orders": {
                "schema": "sales", "table": "orders",
                "columns": [{"name": "id", "type": "integer"}, {"name": "customer_id", "type": "integer"}],
                "primaryKey": ["id"], "indexes": [],
            },
        }
        gauss = {
            "id": "gauss-profile-schema", "name": "Gauss schema demo", "kind": "gauss",
            "config": {"host": "127.0.0.1", "port": 15432, "database": "demo"},
            "readOnly": True,
        }
        connection = engines._GaussConnection(_FakeGaussRaw())
        listing_schemas = []
        described_schemas = []

        def list_tables(_profile, _connection, schema, limit=500):
            listing_schemas.append(schema)
            if schema is None:
                return {
                    "tables": [{"name": "archived_orders", "schema": "archive", "type": "TABLE"}],
                    "schemas": ["archive", "sales"], "truncated": True, "total": 501,
                }
            self.assertEqual(schema, "sales")
            return {
                "tables": [
                    {"name": info["table"], "schema": info["schema"], "type": "TABLE"}
                    for info in metadata.values()
                ],
                "schemas": ["sales"], "truncated": False, "total": len(metadata),
            }

        def describe_table(_profile, _connection, table, schema, **_kwargs):
            described_schemas.append(schema)
            info = metadata[table]
            return {
                "schema": schema or info["schema"], "table": table, "columns": info["columns"],
                "primaryKey": info["primaryKey"], "indexes": info["indexes"], "rowEstimate": 40,
            }

        with mock.patch.object(engines, "list_tables", side_effect=list_tables), \
                mock.patch.object(engines, "describe_table", side_effect=describe_table):
            with self.assertRaises(engines.DbError) as caught:
                profiling.profile_relations(gauss, connection, limit=5, persist=False)
            error = caught.exception
            self.assertEqual(error.code, "needs_schema")
            self.assertEqual(error.schemas, ["archive", "sales"])
            self.assertNotIn("tables=", error.hint or "")
            self.assertEqual(described_schemas, [])

            shallow = profiling.profile_relations(
                gauss, connection, schema="sales", limit=5, persist=False,
            )

        self.assertEqual(listing_schemas, [None, "sales"])
        self.assertTrue(described_schemas)
        self.assertEqual(set(described_schemas), {"sales"})
        candidate = next(
            item for item in shallow["candidates"] if item["from"]["column"] == "customer_id"
        )
        self.assertEqual(candidate["from"], {"schema": "sales", "table": "orders", "column": "customer_id"})
        self.assertEqual(candidate["to"], {"schema": "sales", "table": "customers", "column": "id"})
        self.assertEqual(candidate["grade"], "B")
        self.assertEqual(candidate["profile"]["observed"]["matchedDistinct"], 30)

    def test_single_schema_table_limit_keeps_the_tables_hint(self):
        profiler = profiling._Profiler({"kind": "gauss"}, self.connection, {"budgetMs": 1000})
        listing = {
            "tables": [{"name": "t0", "schema": "archive", "type": "TABLE"}],
            "schemas": ["archive"], "truncated": True, "total": 501,
        }
        with mock.patch.object(engines, "list_tables", return_value=listing), \
                mock.patch.object(engines, "set_statement_timeout", return_value=None):
            with self.assertRaises(store.StoreError) as caught:
                profiling._scope_tables({"kind": "gauss"}, self.connection, None, None, profiler)
        error = caught.exception
        self.assertEqual(error.code, "user_error")
        self.assertEqual(error.message, "the schema has more tables than the profiling limit")
        self.assertEqual(error.hint, "pass tables=[...] to choose a bounded scope")


if __name__ == "__main__":
    unittest.main()
