"""The multi-source fan-out: naming sources, gating the statement, merging rows.

    python dev/aggregate.test.py

Two real SQLite files stand in for the shards, so nothing here needs a server.
"""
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


if __name__ == "__main__":
    sys.exit(unittest.main(verbosity=2))
