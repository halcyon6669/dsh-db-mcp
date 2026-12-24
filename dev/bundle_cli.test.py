"""Regression tests for `server/bundle_cli.py`, the stdin/stdout bridge the
panel Host uses to reach the pure bundle functions without adding MCP tools.

The CLI speaks one JSON object in, one JSON object out. It must never let a
StoreError escape as a traceback (the Host parses stdout), must resolve the
datasource by name, and must keep preview read-only while apply writes.
Run through `dev/engines.test.mjs` (`npm test`).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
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

# This suite is the one that reads the ambient runtime directory (for the
# virtual environment), so the refusal above has to happen before `VENV` is
# resolved rather than after a test has written something.
CLI = PACKAGE / "server" / "bundle_cli.py"
VENV = Path(os.environ.get("DB_MCP_RUNTIME") or Path.home() / ".dsh" / "db-mcp") / ".venv"


def _python() -> str:
    for candidate in (
        VENV / "Scripts" / "python.exe",
        VENV / "bin" / "python",
    ):
        if candidate.exists():
            return str(candidate)
    return sys.executable


def _invoke(command: dict, runtime: Path) -> dict:
    env = dict(os.environ)
    env["DB_MCP_RUNTIME"] = str(runtime)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [_python(), str(CLI)],
        input=json.dumps(command, ensure_ascii=False),
        text=True,
        capture_output=True,
        env=env,
        cwd=str(PACKAGE / "server"),
        timeout=30,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return {"ok": False, "error": {"code": "no_output", "message": proc.stderr[-400:]}}
    return json.loads(lines[-1])


class BundleCli(unittest.TestCase):
    def setUp(self):
        self.saved = dict(os.environ)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        # A registry with one default source, so store.resolve("trace-demo")
        # works inside the child process.
        registry = {
            "schemaVersion": 1,
            "datasources": [{"id": "trace-demo", "name": "trace-demo", "kind": "sqlite", "isDefault": True, "config": {}}],
            "groups": [],
        }
        (self.dir / "datasources.json").write_text(json.dumps(registry), encoding="utf-8")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def test_export_reads_the_current_graph(self):
        result = _invoke({"op": "export", "datasource": "trace-demo"}, self.dir)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["bundle"]["edges"], [])
        self.assertEqual(result["bundle"]["scenes"], [])

    def test_preview_is_read_only_and_reports_imports(self):
        edge = {
            "from": {"table": "t_order", "column": "id"},
            "to": {"table": "t_line", "column": "order_id"},
        }
        bundle = {"schemaVersion": 1, "kind": "db-mcp-bundle", "edges": [edge], "scenes": []}
        result = _invoke({"op": "preview", "datasource": "trace-demo", "payload": bundle}, self.dir)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["plan"]["imported"], 1)
        self.assertFalse((self.dir / "relations" / "trace-demo.json").exists())

    def test_a_store_error_is_json_not_a_traceback(self):
        result = _invoke({"op": "preview", "datasource": "trace-demo", "payload": {"schemaVersion": 999}}, self.dir)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result["error"]["code"], "user_error")
        self.assertIn("schemaVersion", result["error"]["message"])

    def test_unknown_op_is_a_clean_error(self):
        result = _invoke({"op": "nope", "datasource": "trace-demo"}, self.dir)
        self.assertFalse(result.get("ok"))
        self.assertIn("op", result["error"]["message"])

    def test_preview_and_import_ignore_sender_trust_fields(self):
        edge = {
            "from": {"table": "t_order", "column": "id"},
            "to": {"table": "t_line", "column": "order_id"},
            "status": "approved",
            "source": "fk",
            "approval": {"by": "human"},
            "verification": {"valid": True},
            "stats": {"confirmCount": 99},
        }
        bundle = {"schemaVersion": 1, "kind": "db-mcp-bundle", "edges": [edge], "scenes": []}
        result = _invoke({"op": "preview", "datasource": "trace-demo", "payload": bundle}, self.dir)
        self.assertTrue(result.get("ok"), result)
        plan = result["plan"]
        self.assertEqual(plan["imported"], 1)
        for removed in ("respectStatus", "downgraded", "catalogHint", "catalogStale", "catalogChecked"):
            self.assertNotIn(removed, plan)
        self.assertNotIn("relationsDoc", plan)
        applied = _invoke({"op": "import", "datasource": "trace-demo", "payload": bundle}, self.dir)
        self.assertTrue(applied.get("ok"), applied)
        saved = json.loads((self.dir / "relations" / "trace-demo.json").read_text(encoding="utf-8"))
        imported = saved["edges"][0]
        self.assertEqual(imported["status"], "candidate")
        self.assertEqual(imported["source"], "imported")
        self.assertIsNone(imported["approval"])
        self.assertIsNone(imported["verification"])
        self.assertEqual(imported["stats"]["confirmCount"], 0)

    def test_a_stale_revision_is_reported(self):
        bundle = {"schemaVersion": 1, "kind": "db-mcp-bundle", "edges": [], "scenes": []}
        first = _invoke({"op": "preview", "datasource": "trace-demo", "payload": bundle}, self.dir)
        revision = first["plan"]["revision"]
        stale = _invoke(
            {"op": "preview", "datasource": "trace-demo", "payload": bundle, "expectedRevision": revision + "x"},
            self.dir,
        )
        self.assertTrue(stale.get("ok"), stale)
        self.assertTrue(stale["plan"]["stalePreview"])


class RefreshCatalogCli(unittest.TestCase):
    """The refresh op reads metadata from a real database and stamps the cache."""

    def setUp(self):
        import sqlite3

        self.saved = dict(os.environ)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "shop.db"
        seed = sqlite3.connect(str(self.db))
        try:
            seed.executescript(
                "create table t_order (id integer primary key, code text);"
                "create table t_trans (id integer primary key, order_id integer);"
            )
            seed.commit()
        finally:
            seed.close()
        registry = {
            "schemaVersion": 1,
            "datasources": [{
                "id": "shop", "name": "shop", "kind": "sqlite", "isDefault": True,
                "config": {"file": str(self.db)},
            }],
            "groups": [],
        }
        (self.dir / "datasources.json").write_text(json.dumps(registry), encoding="utf-8")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def _payload(self):
        """A bundle naming both tables — refresh reads the tables a bundle names."""
        return {
            "schemaVersion": 1,
            "kind": "db-mcp-bundle",
            "edges": [{
                "from": {"table": "t_trans", "column": "order_id"},
                "to": {"table": "t_order", "column": "id"},
                "status": "trusted",
            }],
            "scenes": [],
        }

    def test_refresh_reads_the_tables_the_bundle_names_and_stamps_them(self):
        result = _invoke(
            {"op": "refresh_catalog", "datasource": "shop", "payload": self._payload()},
            self.dir,
        )
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(result.get("savedAt"))
        self.assertEqual(sorted(result.get("checked") or []), ["t_order", "t_trans"])
        self.assertEqual(result.get("missing"), [])
        self.assertEqual(result.get("notChecked"), [])
        self.assertEqual(result.get("tableCount"), 2)
        cache = self.dir / "catalog" / "shop.json"
        self.assertTrue(cache.exists(), "refresh writes a timestamped cache")
        doc = json.loads(cache.read_text(encoding="utf-8"))
        self.assertEqual(doc["savedAt"], result["savedAt"])
        for name in ("t_order", "t_trans"):
            self.assertIn(name, doc["tables"])
            # Each table carries the moment it was read, not just the file stamp.
            self.assertTrue(doc["tables"][name].get("readAt"))

    def test_refresh_does_not_cache_a_table_the_bundle_never_names(self):
        import sqlite3

        seed = sqlite3.connect(str(self.db))
        try:
            seed.execute("create table t_unrelated (id integer primary key)")
            seed.commit()
        finally:
            seed.close()
        result = _invoke(
            {"op": "refresh_catalog", "datasource": "shop", "payload": self._payload()},
            self.dir,
        )
        self.assertTrue(result.get("ok"), result)
        doc = json.loads((self.dir / "catalog" / "shop.json").read_text(encoding="utf-8"))
        self.assertNotIn("t_unrelated", doc["tables"])

    def test_preview_and_import_do_not_use_catalog_trust(self):
        refreshed = _invoke(
            {"op": "refresh_catalog", "datasource": "shop", "payload": self._payload()},
            self.dir,
        )
        self.assertTrue(refreshed.get("ok"), refreshed)
        result = _invoke({"op": "preview", "datasource": "shop", "payload": self._payload()}, self.dir)
        self.assertTrue(result.get("ok"), result)
        plan = result["plan"]
        self.assertEqual(plan["imported"], 1)
        self.assertNotIn("downgraded", plan)
        self.assertNotIn("catalogStale", plan)
        applied = _invoke({"op": "import", "datasource": "shop", "payload": self._payload()}, self.dir)
        self.assertTrue(applied.get("ok"), applied)
        saved = json.loads((self.dir / "relations" / "shop.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["edges"][0]["status"], "candidate")

    def test_the_cli_reports_it_did_not_time_out_and_gives_reasons(self):
        # The watchdog is now always in the path, so even a quick refresh states
        # plainly that it finished, and every notChecked table carries a reason.
        result = _invoke(
            {"op": "refresh_catalog", "datasource": "shop", "payload": self._payload()},
            self.dir,
        )
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(result.get("timedOut"))
        self.assertIsInstance(result.get("notCheckedReasons"), dict)
        self.assertIn("connectTimeoutMs", result.get("limits") or {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
