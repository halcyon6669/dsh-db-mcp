# Multi-Source Aggregate Query Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run one hand-written SQL statement against the database sources you tick — one source or many — and see every source's own result plus one merged, sorted table; reads are unrestricted, and a statement that changes data is allowed when it is a single source, or across many only after you confirm there is no transaction to roll back.

**Architecture:** A new Python module `server/aggregate.py` resolves a set of datasources (an explicit id list, or one panel group name), opens one connection per source, runs the same statement on each in parallel threads, and returns a per-source result plus an optional merged+sorted result. `server/main.py` exposes it as one MCP tool; `src/host.js` adds one panel route `POST /sql`; the client gets a twelfth tab that drives that route. `execute_sql` keeps its single-source contract and is not touched.

**Tech Stack:** Python 3.13 (`concurrent.futures`, `functools.cmp_to_key`), the existing `server/engines.py` / `server/store.py` / `server/writes.py` layers, the MCP SDK's FastMCP, Node ESM for the Host (`src/host.js`, `src/tools.js`), and the hand-rolled React-subset client (`client.parts/*.js` built into `client.js`).

**Spec:** this plan. The design was agreed in conversation; there is no separate design document.

## Global Constraints

- **This plan reverses a documented stance.** `README.md:180`, `README.md:269`, `README.zh.md:125`, `README.zh.md:133`, `README.zh.md:148`, `docs/safety.md`, and the code comments at `client.parts/app.js:3739` and `client.parts/app.js:8472` all say the panel accepts no SQL. From now on the panel accepts SQL **on exactly one page, behind one route**, and those sentences must be rewritten in the same change (Task 9) — not quietly left contradicting the code.
- **The other routes stay SQL-free.** `POST /trace`, `POST /relations/scan` and `POST /scenes/save` must keep refusing a `sql` field; `dev/p5.test.mjs:1103-1143` guards this and those checks are not to be relaxed. The SQL page gets its own route; it does not widen any existing one.
- **Reads are always allowed.** Any statement `engines.read_only_statement()` calls a read runs on every named source with no extra permission.
- **A single source behaves exactly like `execute_sql`.** Write and DDL gates are that source's own: the global write switch (`engines.allow_write()`), the source's `readOnly` flag, and its `allowDdl` switch. No new gate, no extra confirmation.
- **Many sources plus a changing statement is refused by default.** With two or more sources and a statement that is not a read, the call is refused with `user_error` unless `confirm_no_transaction: true` is passed. The message must say what the risk is: there is no cross-database transaction, so some shards commit while others fail. With the flag, each source still passes its own gates, and each result is reported separately.
- **A partially applied fan-out is reported as such.** When a write runs across several sources and some fail, the response keeps every source's own outcome and sets `partial: true` at the top level and on each per-source card's summary. Nothing is retried, nothing is rolled back — there is nothing to roll back.
- Exactly one statement per call. `engines.statements_of()` already yields the parts; a call carrying two is refused with the existing wording, and no splitting path is added around it.
- Sources are named, never guessed: an empty `datasources: []`, a missing `group` and an unknown id are all `user_error`s. There is no "all sources" mode.
- `MAX_FANOUT = 16` sources per call.
- `max_rows` keeps the meaning it has in `execute_sql`: it is **per source**, clamped by `_clamp_rows(max_rows, "maxRows")` against `HARD_MAX_ROWS` (default 2000, `DB_MCP_MAX_ROWS_HARD`). The merged table is capped at `HARD_MAX_ROWS` total.
- Ordering syntax is one string per key: `"column"` ascending, `"-column"` descending. Column matching is case-insensitive against the merged column list. An unknown key is a `user_error` that lists the columns available. `NULL` sorts last in both directions.
- A merge happens only between **read** results whose column lists agree exactly (same names, case-insensitively, same order). Otherwise per-source results are still returned and `mergeSkipped` says why.
- A source that fails does not fail the call: it appears in `sources[]` with `ok: false` and its error, `failed[]` lists it, and the top-level `ok` stays `true`. Only when **every** source fails is `ok` `false`.
- A conversation limited by `session_scope` must name its sources as an explicit `datasources` array. Naming a `group` under a scope is refused.
- No new fields are written to `datasources.json`; groups are only read.
- Do not run `git add -A`. Stage explicit paths only.
- Python test interpreter: `C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe`. In PowerShell, check `$LASTEXITCODE` from a redirect file, not through a pipeline.
- The panel bundle is generated: edit `client.parts/*.js`, then run `node dev/build-client.mjs`. `client.js` is never edited by hand.
- Write Chinese with the `edit` tool, never `Set-Content`; `dev/docs.check.mjs` fails on a GBK-mangled character.

## Review Focus

Each of these is a way the feature can look like it works and be wrong. Every one has a test named in a task below.

1. **A write that half-applied.** Three shards, one read-only: two commit, one does not. The response must name which failed, must not claim success, and must not pretend anything was rolled back. (Task 2, `test_a_read_only_shard_refuses_its_part_of_a_write`)
2. **A write fanning out silently.** Passing no `confirm_no_transaction` while naming five sources and running `update` must be refused *before* a connection opens — a checked box in a browser is not a gate the server trusts. (Task 2, `test_a_fan_out_write_is_refused_without_consent`)
3. **A single source that got stricter by accident.** The one-source path must still run `update` and DDL on a writable source with no new prompt; if the refactor quietly demands consent there too, every existing user of the panel breaks. (Task 2, `test_a_single_source_write_needs_no_consent`)
4. **Two shards that drifted.** A renamed column makes a positional merge silently misalign columns. Mismatch must degrade to per-source results with a stated reason, never a zip. (Task 3, `test_drifted_columns_are_not_zipped`)
5. **The panel becoming a console by degrees.** A `sql` field smuggled into `/trace` or `/relations/scan` must still be ignored, while `/sql` is the one route that takes it. (Task 6, the `/sql` cases beside the untouched no-SQL checks)

## File Structure

| File | Change | Responsibility |
| --- | --- | --- |
| `server/aggregate.py` | create | resolve sources, gate the statement, fan out, merge and order |
| `server/main.py` | modify | register `execute_sql_many` next to `execute_sql` |
| `src/tools.js` | modify | tool group, result rendering, session-scope check for an id array |
| `src/host.js` | modify | `POST /sql` route for the panel |
| `client.parts/header.js` | modify | the twelfth tab |
| `client.parts/dict.js` | modify | `tab.sql` and the page's strings, en + zh |
| `client.parts/app.js` | modify | the page: statement box, source picker, consent box, per-source cards, merged table |
| `client.js` | regenerate | `node dev/build-client.mjs` |
| `dev/aggregate.test.py` | create | the fan-out itself, on four SQLite files |
| `dev/engines.test.mjs` | modify | run the new Python suite |
| `dev/scope.test.mjs` | create | `applyScope` against an id array |
| `package.json` | modify | chain `dev/scope.test.mjs` into `test` |
| `dev/main.test.py` | modify | the tool surface |
| `dev/mcp.test.mjs` | modify | 21 tools → 22 |
| `dev/tool-groups.test.mjs` | modify | the published name list |
| `dev/render.test.mjs` | modify | 11 tabs → 12, the tab order, the page, the consent box |
| `dev/p5.test.mjs` | modify | `/sql` answers, and the old routes still take no SQL |
| `README.md`, `README.zh.md` | modify | tool table, and the "no SQL console" sentences |
| `docs/reference.md` | modify | tool table, the route, and fan-out semantics |
| `docs/safety.md`, `docs/safety.zh.md` | modify | the SQL page joins the safety story |
| `docs/guide.md`, `docs/guide.zh.md` | modify | one section: "One statement, several shards" |
| `CHANGELOG.md` | modify | under `## [Unreleased]` |

---

### Task 1: Source resolution

**Files:**
- Create: `server/aggregate.py`
- Test: `dev/aggregate.test.py`

**Interfaces:**
- Consumes: `store.all_sources() -> list[dict]`, `store.resolve(name) -> tuple[dict, dict]`, `engines.DbError(code, message, hint=None)`.
- Produces:
  - `MAX_FANOUT: int = 16`
  - `def resolve_sources(datasources: list[str] | None = None, group: str | None = None) -> list[dict]` — profiles in a stable order, duplicates collapsed, at most `MAX_FANOUT`.

**Behaviour that the tests pin:**
- `datasources=["a","b"]` → those two profiles in that order; a repeated id collapses to one.
- A name resolves by the same rules as everywhere else (id first, then case-folded `name`), by calling `store.resolve()` per name — an unknown id raises `unknown datasource: <name>` with the known ids in the hint, exactly as a single-source call would.
- `group="gauss"` → every profile whose `group` field case-folds to `gauss`, in registry order. Membership comes from the profile field; the registry's top-level `groups` array is used only to tell "empty group" from "unknown group".
- Empty group: `DbError("user_error", "group gauss has no sources", "add a source to that group in the Data sources panel")`.
- Unknown group: `DbError("user_error", "unknown group: gauss", "known groups: a, b")`.
- Neither argument: `DbError("user_error", "a multi-source run must name its sources", 'pass datasources: ["id", ...] or group: "name"')`.
- Both arguments: the explicit list wins, no error (the panel sends one or the other).
- More than `MAX_FANOUT`: `DbError("user_error", "at most 16 sources per call, 24 were named")`.
- `datasources=[]` counts as unnamed.

- [ ] **Step 1: Write the failing tests**

Create `dev/aggregate.test.py`, matching the other Python suites:

```python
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
```

- [ ] **Step 2: Run it and watch it fail**

Run: `& C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\aggregate.test.py`
Expected: `ModuleNotFoundError: No module named 'aggregate'`.

- [ ] **Step 3: Implement `server/aggregate.py`**

Module docstring first: why the fan-out exists, why one statement per call, and why a multi-source write needs consent (no cross-database transaction). Then `MAX_FANOUT` and `resolve_sources()`, calling `store.resolve()` per name and `store.all_sources()` for the group scan.

- [ ] **Step 4: Run the tests again**

Run: `& C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\aggregate.test.py`
Expected: `OK`, ten tests.

- [ ] **Step 5: Commit**

```
git add server/aggregate.py dev/aggregate.test.py
git commit -m "feat(aggregate): name the sources a fan-out runs against"
```

---

### Task 2: Gate the statement, then fan out

**Files:**
- Modify: `server/aggregate.py`
- Test: `dev/aggregate.test.py` (new class `FanOut`)

**Interfaces:**
- Consumes: `resolve_sources()`, `store.password_of(profile, secrets)`, `engines.connect(profile, password, timeout_ms=None) -> tuple[connection, close]`, `engines.statements_of(sql, kind)`, `engines.read_only_statement(sql, kind) -> bool`, `engines.allow_write() -> bool`, `engines.execute_sql(profile, connection, sql, max_rows, full_text) -> dict`, `writes.check(sql, profile)`.
- Produces:

```python
def run(sql: str, datasources=None, group=None, max_rows=200, full_text=False,
        merge=True, order_by=None, confirm_no_transaction=False) -> dict
```

returning

```
{"ok": True, "sql": "<statement>", "sources": [<source result>...], "failed": ["id"...],
 "changed": False, "partial": False, "merged": {...} | None, "mergeSkipped": "reason" | None,
 "elapsedMs": 12}
```

where a `<source result>` is either

```
{"datasource": {"id","name","kind","readOnly","target"}, "ok": True,
 "columns": [...], "rows": [...], "rowCount": 4, "truncated": False, "elapsedMs": 9}
```

or, for a changing statement on that source, the same shape with `columns: []`, `rowCount: 0` and `affectedRows: 2`; or `{"datasource": {...}, "ok": False, "error": {"code","message","hint"?}}`.

A helper `def _source_card(profile) -> dict` builds the `{id,name,kind,readOnly,target}` shape `server/main.py:_source` produces — copy those five fields, do not import `main`.

**Behaviour that the tests pin:**

- **One statement.** `parts = engines.statements_of(sql, profiles[0]["kind"])`; empty → the existing `"the statement is empty"`; more than one → `"this call carries N statements; only one runs per call"`. Same wording as `engines.ensure_readable()`, so a caller sees no difference.
- **The gate runs before any connection opens.** For each profile, `engines.read_only_statement(statement, profile["kind"])` decides. A read passes for every profile and opens no gate.
- **One source, a changing statement:** reproduce `engines.ensure_readable()`'s decisions in order — `allow_write()` off → `"writes are disabled for the whole plugin; \`<kw>\` statements are refused"`; `profile["readOnly"]` → `"datasource <id> is read-only; \`<kw>\` statements are refused"`; then `writes.check()` for DDL. No consent is asked.
- **Two or more sources, a changing statement, no `confirm_no_transaction`:** `DbError("user_error", "a multi-source run has no cross-database transaction; `<kw>` would land on some shards and not others", 'each shard commits on its own — pass confirm_no_transaction: true if you accept that, or run the statement against one datasource')`. Raised before a connection opens.
- **Two or more sources with consent:** each source still passes its own gates, so a read-only shard in the set is refused, and the refusal is that shard's error in `sources[]` — not a failure of the call.
- Execution is parallel: one `concurrent.futures.ThreadPoolExecutor(max_workers=min(len(sources), 8))`, one task per source, each opening its own connection and closing it in a `finally`.
- A source raising anything is caught per task into its `ok: false` entry; the others are unaffected. Top-level `ok` stays `true` while at least one source succeeded.
- Every source failing → `{"ok": False, "error": {code, message, hint}}`, `message` = `"no source answered: <id>: <message>; <id>: <message>"`.
- `changed` is `true` when the statement is not a read; `partial` is `true` when `changed` and any source failed.
- `sources[]` keeps the order `resolve_sources()` returned.
- `merge` and `order_by` are accepted here and delegated in Task 3; `merge=False` → `"merged": None`.

- [ ] **Step 1: Write the failing tests**

Add to `dev/aggregate.test.py`. Four SQLite files in `setUp` — two read-only shards and two writable ones, so a fan-out write can be exercised without touching a shard that is meant to refuse:

```python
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

    def tearDown(self):
        store.load_registry, store.password_of = self.saved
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

- [ ] **Step 2: Run and watch them fail**

Run: `& C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\aggregate.test.py`
Expected: `AttributeError: module 'aggregate' has no attribute 'run'`.

- [ ] **Step 3: Implement `run()`**

Copy `server/main.py:_open` (lines 240-244) into a private `_open(profile, secrets)`: the profile is already resolved here, so it only needs `store.password_of(profile, secrets)` and `engines.connect(profile, password)`. Keep `engines.execute_sql()` as the per-source executor — it re-applies each source's own gates, which is exactly the per-source behaviour wanted here.

- [ ] **Step 4: Run the tests again**

Run: `& C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\aggregate.test.py`
Expected: `OK`, twenty tests (ten from Task 1, ten from this task).

- [ ] **Step 5: Commit**

```
git add server/aggregate.py dev/aggregate.test.py
git commit -m "feat(aggregate): run one statement across several sources, with the write gate"
```

---

### Task 3: Merge and order

**Files:**
- Modify: `server/aggregate.py`
- Test: `dev/aggregate.test.py` (new class `MergeOrdering`)

**Interfaces:**
- Consumes: the `sources[]` list `run()` built, and whether the statement changed data.
- Produces: `def merge(sources: list[dict], order_by: list[str] | None, limit: int) -> tuple[dict | None, str | None]` — `(merged, mergeSkippedReason)` where

```
{"columns": ["id","amount"], "rows": [[...], ...], "rowCount": 8, "truncated": False,
 "partial": True, "order": ["-amount"]}
```

**Behaviour that the tests pin:**
- Only sources with `ok: true` take part. With none, `merged` is `None`, reason `"no source answered"`.
- A changing statement has no rows to merge: `merged` is `None`, reason `"a statement that changes data returns no rows to merge"`. That holds even when the statement is a single source.
- Columns must match case-insensitively, position by position. Any difference → `merged = None`, reason `"shard-b returned id, total while shard-a returned id, amount"`, per-source results untouched.
- The merged `columns` are the first successful source's columns, verbatim.
- Rows concatenate in source order (no dedupe — two shards legitimately hold different rows).
- `order_by` applies through `functools.cmp_to_key`: for each key, find its column index case-insensitively; an unknown one raises `DbError("user_error", "order_by names an unknown column: total", "columns are: id, amount")`. Compare null-last, then value, honouring the `-` prefix; values of different types fall back to comparing `str()`.
- The merged list is cut at `limit` with `truncated: true` when it was longer.
- `partial` is `true` when any successful source was `truncated`, or when any source failed.
- `order` echoes the applied keys.

- [ ] **Step 1: Write the failing tests**

```python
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

    def test_drifted_columns_are_not_zipped(self):
        connection = sqlite3.connect(Path(self.dir) / "b.db")
        connection.execute("drop table ledger")
        connection.execute("create table ledger (id integer, total real)")
        connection.execute("insert into ledger values (1, 5.0)")
        connection.commit()
        connection.close()
        out = aggregate.run("select id, total from ledger", datasources=["shard-a", "shard-b"])
        self.assertIsNone(out["merged"])
        self.assertIn("returned", out["mergeSkipped"])
        self.assertEqual(len(out["sources"]), 2)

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
```

- [ ] **Step 2: Run and watch them fail**

Run: `& C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\aggregate.test.py`
Expected: `KeyError: 'merged'` on the first new test.

- [ ] **Step 3: Implement `merge()` and wire it into `run()`**

`run()` gains one keyword: `merge_limit: int = 2000`, the cap on the merged table, so the module never reads settings itself — `server/main.py` passes `HARD_MAX_ROWS` in Task 4. Every Task 2 call site keeps working because the keyword is defaulted.

- [ ] **Step 4: Run the tests again**

Run: `& C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\aggregate.test.py`
Expected: `OK`, twenty-seven tests.

- [ ] **Step 5: Commit**

```
git add server/aggregate.py dev/aggregate.test.py
git commit -m "feat(aggregate): merge and order the rows of a fan-out"
```

---

### Task 4: The MCP tool

**Files:**
- Modify: `server/main.py` (after `execute_sql`, line 1363)
- Modify: `dev/engines.test.mjs` (`testFiles`)
- Test: `dev/main.test.py` (new tests in `ToolSurface`)

**Interfaces:**
- Consumes: `aggregate.run(...)`, `_clamp_rows(max_rows, "maxRows")`, `HARD_MAX_ROWS`, `_error(error)`, `@_audited`.
- Produces:

```python
@mcp.tool()
@_audited
def execute_sql_many(sql: str, datasources: Optional[list[str]] = None, group: Optional[str] = None,
                     max_rows: Optional[int] = None, full_text: Optional[bool] = None,
                     merge: Optional[bool] = None, order_by: Optional[list[str]] = None,
                     confirm_no_transaction: Optional[bool] = None) -> dict:
```

**Behaviour:**
- The docstring is written for a model that has never seen this tool: it runs the same statement on several named sources; reads are fine anywhere; a statement that changes data is allowed on one source under that source's own switches, and across several **only** with `confirm_no_transaction: true` because there is no cross-database transaction; `max_rows` is per source; `merge`/`order_by` produce one combined sorted table; `list_datasources` shows each source's `group`.
- Body mirrors `execute_sql`: `limit = _clamp_rows(max_rows)`; `try: out = aggregate.run(..., ) except ...: return _error(error)`; pass `HARD_MAX_ROWS` as the merge cap.
- Because the tool takes no single `datasource`, the audit line records `datasource: null`; that is accepted and documented in Task 9 — do **not** invent an audit field.
- `dev/engines.test.mjs`: add `'aggregate'` to `testFiles` after `'engines'`.

- [ ] **Step 1: Write the failing test**

In `dev/main.test.py`, inside `ToolSurface`:

```python
    def test_the_fan_out_tool_is_registered(self):
        self.assertIn("execute_sql_many", registered_tools())

    def test_the_fan_out_tool_says_how_a_write_is_gated(self):
        text = tool_description("execute_sql_many").lower()
        self.assertIn("confirm_no_transaction", text)
        self.assertIn("transaction", text)
```

Add whichever helpers those lines need (`registered_tools()` / `tool_description()`): read `server/main.py`'s `@mcp.tool()` block the way `dev/docs.check.mjs:174-188` does, or reuse the module-level `db_mcp_main` the file already loads through `importlib`.

- [ ] **Step 2: Run and watch it fail**

Run: `& C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\main.test.py`
Expected: `AssertionError` — `execute_sql_many` not registered.

- [ ] **Step 3: Add the tool to `server/main.py`**

Place it immediately after `execute_sql` so the query tools stay together.

- [ ] **Step 4: Run the suites**

Run: `& C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\main.test.py`
Run: `& C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\aggregate.test.py`
Run: `node dev/engines.test.mjs`
Expected: all three pass; `engines.test.mjs` now reports 18 suites.

- [ ] **Step 5: Commit**

```
git add server/main.py dev/main.test.py dev/engines.test.mjs
git commit -m "feat(mcp): expose execute_sql_many"
```

---

### Task 5: Host tool layer

**Files:**
- Modify: `src/tools.js` (`TOOL_GROUPS` line 30, `renderResult` line 250, the per-tool description suffix around line 930, `applyScope` line 715)
- Test: `dev/render.test.mjs`, `dev/scope.test.mjs` (create), `package.json`

**Interfaces:**
- Consumes: the tool name `execute_sql_many`, the response shape from Tasks 2 and 3.
- Produces:
  - `TOOL_GROUPS` entry `query: ['sample_rows', 'execute_sql', 'execute_sql_many', 'explain_query']`
  - a `renderResult` branch for `Array.isArray(value.sources)`, placed **before** the `columns && rows` branch, printing: the statement, one block per source (`<id> — <rowCount> row(s), <ms>ms` or `<id> — <affectedRows> row(s) affected, <ms>ms`, or `<id> — failed: <code>: <message>`), then the merged table headed `merged rows: N` with `sorted by: <order>`, and `merged order is partial` when `merged.partial`. When `mergeSkipped` is set, print that line instead of a merged table.
  - `applyScope`: an accepted `call.datasources` array, validated element by element.
- The published description: `src/tools.js:927` appends `source is chosen with the \`datasource\` argument` to **every** tool, which is false for this one. Add a per-tool suffix the way `src/tools.js:930-933` already does for `trace_by_key` — a `tool.name === 'execute_sql_many'` branch that replaces that sentence with `sources are named with the \`datasources\` array, or one panel group with \`group\``. Without it the agent is told to pass an argument this tool does not read.

**Behaviour that the tests pin:**
- With `allowed = ['shard-a','shard-b']`:
  - `{datasources: ['shard-a','shard-b']}` → passes unchanged.
  - `{datasources: ['shard-a','shard-c']}` → `{error}` whose message contains `shard-c is out of scope`.
  - `{}` → the whole allowed list is injected as `datasources`.
  - `{group: 'gauss'}` → `{error}` with `name the sources explicitly with the \`datasources\` argument`.
- Every other tool keeps its current behaviour byte for byte; the existing single-`datasource` cases must still pass.
- `renderResult` on the fan-out shape returns a multi-line string containing each source id, and `merged rows:` when `merged` is present; with `merge: false` it never prints `merged rows:`.

- [ ] **Step 1: Write the failing tests**

In `dev/render.test.mjs`, next to the other `renderResult` cases (line 1383 onward):

```js
  const fanOutText = renderResult({
    ok: true, sql: 'select id from ledger', changed: false, partial: false,
    sources: [
      { datasource: { id: 'shard-a' }, ok: true, columns: ['id'], rows: [[1], [2]], rowCount: 2, truncated: false, elapsedMs: 4 },
      { datasource: { id: 'shard-b' }, ok: true, columns: ['id'], rows: [[3]], rowCount: 1, truncated: false, elapsedMs: 6 },
    ],
    failed: [],
    merged: { columns: ['id'], rows: [[1], [2], [3]], rowCount: 3, truncated: false, partial: false, order: ['id'] },
    mergeSkipped: null, elapsedMs: 8,
  })
  check('renderResult: a fan-out shows every source and the merge',
    fanOutText.includes('shard-a') && fanOutText.includes('shard-b') && fanOutText.includes('merged rows: 3'),
    fanOutText.slice(0, 200))
```

`applyScope` is an internal function of `createBridge`, so test it through a bridge created with a stub `ctx` — or export it next to `renderScope` and add a `dev/scope.test.mjs` run from the `test` script in `package.json` immediately after `node dev/render.test.mjs` (there is no `test:render` script; the suite is chained inline). Prefer the export: an exported function is testable without a subprocess.

- [ ] **Step 2: Run and watch it fail**

Run: `node dev/render.test.mjs`
Expected: the new check fails (the rendered text falls back to `JSON.stringify`, which has no `merged rows:`).

- [ ] **Step 3: Implement**

Four edits in `src/tools.js`, no other file: `TOOL_GROUPS`, the `renderResult` branch, the per-tool description suffix, and `applyScope`.

- [ ] **Step 4: Run the tool-layer suites**

Run: `node dev/tool-groups.test.mjs`
Run: `node dev/mcp.test.mjs`
Run: `node dev/render.test.mjs`
Expected: `tool-groups` and `mcp` fail on counts (21 → 22, `PUBLISHED` missing the name) — fixed in Task 8. Everything else passes.

- [ ] **Step 5: Commit**

```
git add src/tools.js dev/render.test.mjs dev/scope.test.mjs package.json
git commit -m "feat(host): render and scope the fan-out tool"
```

---

### Task 6: The panel route

**Files:**
- Modify: `src/host.js` — a `POST /sql` branch in the POST chain, near the `/trace` route (line 6203)
- Test: `dev/p5.test.mjs` (`graphRoutes`, line 1033)

**Interfaces:**
- Consumes: `callTool(tool, args)`, `sendJson`, `payload = await readBody(request)`.
- Produces: `POST /plugins/db-mcp/api/sql` accepting `{sql, datasources?, group?, max_rows?, full_text?, merge?, order_by?, confirm_no_transaction?}` and answering with the tool's own body.

**Behaviour:**
- `sql` is required: empty → 400 with `sql is required` and the hint `type the statement you want to run on every selected source`.
- `datasources` normalises to an array of trimmed non-empty strings; `order_by` likewise; `max_rows` passes through when it is a number; `full_text`, `merge` and `confirm_no_transaction` only when they are booleans.
- Unknown payload keys are dropped (whitelist, like `/trace`).
- `confirm_no_transaction` reaches the tool verbatim — the panel's checkbox is a convenience, not the gate.
- Registered in `dev/p5.test.mjs`'s `graphRoutes` so a missing route is caught without a database.

- [ ] **Step 1: Write the failing tests**

Add `['POST', '/sql']` to `graphRoutes` (the existing entries are upper-case method names, `dev/p5.test.mjs:1033-1046`), and beside the `/trace` cases — same style as `dev/p5.test.mjs:1103-1143`, which asserts on the *error text* because the Python server is not running in that suite:

```js
  /* The one route that takes a written statement. It must exist without the
     Python server, and it must refuse a request with no statement before any
     tool call — the statement is the only thing this route cannot invent. */
  const sqlNoStatement = await post('/sql', { datasources: ['alpha'] })
  check(
    'the sql route refuses a request with no statement',
    sqlNoStatement.status === 400 && /sql is required/.test(String(sqlNoStatement.body?.error || '')),
    JSON.stringify(sqlNoStatement.body).slice(0, 160),
  )

  /* A string where a list belongs is normalised, never forwarded as-is. */
  const sqlLoose = await post('/sql', { sql: 'select 1', datasources: 'alpha', unknown: 1 })
  check(
    'the sql route normalises datasources and drops unknown keys',
    sqlLoose.status !== 404 && !/unknown|datasources is/.test(JSON.stringify(sqlLoose.body?.error || '')),
    JSON.stringify(sqlLoose.body).slice(0, 160),
  )
```

- [ ] **Step 2: Run and watch it fail**

Run: `node dev/p5.test.mjs`
Expected: `/sql` reports status 404.

- [ ] **Step 3: Implement the route**

- [ ] **Step 4: Run again**

Run: `node dev/p5.test.mjs`
Expected: all checks pass, including the untouched `/trace`, `/relations/scan` and `/scenes/save` no-SQL checks.

- [ ] **Step 5: Commit**

```
git add src/host.js dev/p5.test.mjs
git commit -m "feat(panel): the one route that runs a hand-written statement"
```

---

### Task 7: The page

**Files:**
- Modify: `client.parts/header.js` (`TABS`, `tabLabel`)
- Modify: `client.parts/dict.js` (en + zh)
- Modify: `client.parts/app.js` (state, `runSql`, `renderSql` and the `SqlPanel` component it renders, the view dispatch at line 10046, the `__test` export at line 10293, and the two "no SQL box" comments at 3739 and 8472)
- Regenerate: `client.js`
- Test: `dev/render.test.mjs`

**Interfaces:**
- Consumes: `apiPost`, `Card` (line 480), `Row`, `Field`, `remember`, `readPanel`, `failureText`, `sources` from `data.datasources` (line 3187).
- Produces: tab id `sql`, placed between `trace` and `share`, and a `SqlPanel` component exported through `__test`.

**Behaviour:**
- `TABS` becomes 12 entries: `list, create, import, clients, runtime, tools, audit, graph, scenes, trace, sql, share`; `tabLabel` gains `if (id === 'sql') return t('tab.sql')`.
- One card. Top to bottom: a **source picker** — one checkbox per source with its id and group, plus a `pick all` / `pick none` pair — then a `<textarea className="dbmcp-input dbmcp-sql-text">` for the statement (no existing textarea in the render path; `TextInput` at line 670 is an `input` and cannot hold newlines), then the order-by text box, then **Run**.
- When the ticked count is greater than one, a consent checkbox appears reading `sql.confirmNoTx` with `sql.confirmNoTxHint` beneath it. It is drawn whenever more than one source is ticked, regardless of the statement — the server decides whether consent is actually needed, and a control that appears and disappears while typing would be worse than one that is simply there.
- Run posts to `/sql` with `{sql, datasources: ticked, max_rows, merge: true, order_by: split on commas, confirm_no_transaction: consent}`. Zero ticked → a local `sql.noSource` message and no request.
- Results: one small card per entry in `sources[]` (id, `rowCount` or `affectedRows`, `ms`, its own table, or its error in the panel's existing failure style), then the merged table with a pill carrying `rowCount` and another carrying `partial`, or the `mergeSkipped` sentence where the merged card would be.
- `remember` keeps the statement, the ticked ids, the order-by text and the consent flag, so the page comes back filled. Nothing here is a secret.
- Export `SqlPanel` in `__test` so `dev/render.test.mjs` can render it without a browser.
- New dictionary keys, both languages, all used: `tab.sql`, `sql.title`, `sql.hint`, `sql.statement`, `sql.placeholder`, `sql.sources`, `sql.pickAll`, `sql.pickNone`, `sql.run`, `sql.running`, `sql.confirmNoTx`, `sql.confirmNoTxHint`, `sql.orderBy`, `sql.orderHint`, `sql.merged`, `sql.partial`, `sql.skipped`, `sql.noSource`, `sql.failed`, `sql.empty`.
- Rewrite the comment at `client.parts/app.js:3739` (`The panel has no SQL box on purpose`) and at `client.parts/app.js:8472` so they say what is now true: every other page builds its statements server-side, and the one page that takes a written statement is `/sql`.

- [ ] **Step 1: Write the failing tests**

In `dev/render.test.mjs`, update the tab assertions in place — 11 becomes 12, and the order becomes `startsWith('list,create,import,clients,runtime,tools,audit,')` / `endsWith('graph,scenes,trace,sql,share')` — then add:

```js
  const sqlTree = render('sql page', () =>
    SqlPanel({
      t: (key) => key,
      sources: [
        { id: 'shard-a', name: 'A', group: 'gauss' },
        { id: 'shard-b', name: 'B', group: 'gauss' },
      ],
    }),
  )
  check('sql page: every source is offered', texts(sqlTree).includes('shard-a') && texts(sqlTree).includes('shard-b'))
  check('sql page: run button', texts(sqlTree).includes('sql.run'))
```

and, for the consent box, a second render with both sources pre-ticked, asserting `sql.confirmNoTx` is present only in that case and absent when one source is ticked.

`render()` understands `inputs`, `selects`, `details` and `labels` (`dev/render.test.mjs:83-115`) — it has no `texts` option, so text assertions are written with `texts(tree).includes(...)` as the other checks in that file do (`dev/render.test.mjs:152`, `:160`, `:235`).

- [ ] **Step 2: Run and watch it fail**

Run: `node dev/render.test.mjs`
Expected: `main panel: eleven tabs` fails (12 ≠ 11), and `SqlPanel is not a function`.

- [ ] **Step 3: Implement the page and the strings**

Then `node dev/build-client.mjs` to regenerate `client.js`.

- [ ] **Step 4: Run the client suites**

Run: `node dev/build-client.mjs --check`
Run: `node dev/render.test.mjs`
Run: `node dev/i18n.test.mjs`
Expected: all pass — `i18n` is what catches a key defined in `en` but not `zh`, or a key nobody uses.

- [ ] **Step 5: Commit**

```
git add client.parts/header.js client.parts/dict.js client.parts/app.js client.js dev/render.test.mjs
git commit -m "feat(panel): a page that runs your own statement on the sources you tick"
```

---

### Task 8: The counts

**Files:**
- Modify: `dev/mcp.test.mjs` (lines 61-91), `dev/tool-groups.test.mjs` (`PUBLISHED`, lines 29-51)

- [ ] **Step 1: Update the expectations**

`twenty-one tools listed` → `twenty-two tools listed` with `names.length === 22`; the name list gains `execute_sql_many`; `PUBLISHED` gains it in the query block.

- [ ] **Step 2: Run**

Run: `node dev/mcp.test.mjs`
Run: `node dev/tool-groups.test.mjs`
Expected: both pass; `mcp.test.mjs` connects to the real MCP server over stdio to do it.

- [ ] **Step 3: Commit**

```
git add dev/mcp.test.mjs dev/tool-groups.test.mjs
git commit -m "test: the fan-out tool is the twenty-second"
```

---

### Task 9: Documentation, including the reversal

**Files:**
- Modify: `README.md` (tool table lines 152-175; the two "no SQL console" passages at 180-181 and 269-272), `README.zh.md` (its tool table from line 102; lines 125, 133 and 148), `docs/reference.md` (tool table 229-252, plus a new section), `docs/safety.md` and `docs/safety.zh.md` (a section on the SQL page), `docs/guide.md` and `docs/guide.zh.md` (one section), `CHANGELOG.md` (under `## [Unreleased]`)

**Behaviour:**
- Both README tables gain exactly one row, or `dev/docs.check.mjs` fails on `missing`/`extra`/row count.
- The "the panel is not a SQL console" sentences become "the panel runs your statements on one page, and that page is guarded like everything else" — same promise, told honestly. The sentences that stay true are the ones about `/trace`, `/relations/scan` and `/scenes/save` building their statements server-side.
- `docs/reference.md` gets `### Multi-source runs` under `## Tools` covering: per-source `max_rows`, the merged cap, `partial`, `mergeSkipped`, the `order_by` syntax with NULL-last, the 16-source cap, the single-source write rule, the `confirm_no_transaction` gate and what it means (each shard commits on its own; a failure is reported, never undone), and the one honest limitation — **the fan-out is not a distributed query**: each statement runs independently, so a `limit` inside the SQL applies per shard and `count(*)` must be summed by the caller. The route gets a row in the HTTP route table.
- `docs/safety.md` gains the SQL page in its gate story: which switches still apply (global write switch, per-source `readOnly`, `allowDdl`), that the consent box is not a gate the server trusts, and that a fan-out write has no rollback.
- `docs/guide.md` gets a short walkthrough (tick the shards, paste the statement, run, read the cards and the merged table) and `docs/guide.zh.md` the same in Chinese.
- `CHANGELOG.md` adds an `### Added` bullet under `## [Unreleased]` naming the new tool, the new tab and the reversal, with the file list in parentheses in the style of the surrounding entries.

- [ ] **Step 1: Write the docs**
- [ ] **Step 2: Run the doc checks**

Run: `node dev/docs.check.mjs`
Run: `node dev/changelog.mjs check`
Expected: both pass.

- [ ] **Step 3: Commit**

```
git add README.md README.zh.md docs/reference.md docs/safety.md docs/safety.zh.md docs/guide.md docs/guide.zh.md CHANGELOG.md
git commit -m "docs: the panel runs your statement, and what that costs"
```

---

### Task 10: The whole suite

- [ ] **Step 1: Run everything**

Run: `npm test`
Expected: every suite green, including the 18 Python suites spawned by `dev/engines.test.mjs`.

- [ ] **Step 2: Try it against the real shards**

Start the panel, open the new tab, tick two GaussDB sources that share a schema, and run `select * from ledger order by id`. Confirm: both cards fill, the merged card sorts, and unticking one leaves the other working. Then, still with two ticked, run an `update` with the consent box clear — it must be refused with the no-transaction sentence, not a database error. Tick the box and run it again — this time it runs on both, and the cards report the affected rows. Then untick down to one source and run the same `update`: no consent, no prompt.

- [ ] **Step 3: Commit any fallout**

```
git add <explicit paths>
git commit -m "fix: what the suite and the real shards found"
```
