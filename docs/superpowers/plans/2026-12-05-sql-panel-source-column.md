# SQL Panel: Provenance, Blocks, Header Sort and Column Filters — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the SQL page show which source every merged row came from, draw each source answer as a bounded block that admits its own truncation, give the page its own row cap, and let the reader sort and filter the merged table by clicking headers and typing in per-column boxes — all in the browser, with no extra query.

**Architecture:** The server starts carrying provenance: `merge_rows()` keeps a parallel `rowSources` array beside `rows` (never inside them) plus `stackedTotal` for the pre-cap count, so the row shape that `src/tools.js` renders is untouched. The panel then gains a real sort/filter layer over `DataTable` — one presentational component that already draws both tables — with the sort key and filter texts held in `MainPanel` (the only place state is testable, because `dev/render.test.mjs` stubs `useState` with a no-op setter). The "Sort the merged rows" text box and its two dictionary keys go away; `execute_sql_many`'s own `order_by` stays for the agent.

**Tech Stack:** Python 3 (unittest, sqlite3 fixtures), plain ES modules (`client.parts/*.js` concatenated into `client.js` by `dev/build-client.mjs`), no framework beyond the panel's own `h()` helper and `React.useState`.

**Spec:** `docs/superpowers/specs/2026-12-05-sql-panel-source-column-design.md`

## Global Constraints

- `merged.columns` and `merged.rows` keep their exact shape. Provenance travels as `merged.rowSources`, a parallel array of source ids with `len(rowSources) == len(rows)`. Nothing may be appended to a row, and no column may be synthesized into `merged.columns`.
- `merged` also gains `stackedTotal: int` — the row count **before** `merge_limit` is applied. `merged.rowCount` stays the count actually returned.
- `merge_limit` keeps its value: `server/main.py` passes `HARD_MAX_ROWS` (default 2000, env `DB_MCP_MAX_ROWS_HARD`). `dev/main.test.py:363` asserts `calls[0]["merge_limit"] == main.HARD_MAX_ROWS` and must keep passing.
- A shard's own truncation (`sources[i].truncated`) and the merged table's cap (`merged.truncated`) are separate facts and get separate wording. A merged table cut at `max_rows` is **not** `merged.truncated`; it is `merged.partial`.
- The page's row cap becomes its own number: default **2000**, range **1–2000**, sent explicitly as `max_rows` on every request. `settings.limits.maxRows` is no longer read by this page.
- The panel no longer sends `order_by`. Delete the "Sort the merged rows" input, the `sqlOrderByText` state, the `onOrderBy` prop, and the `sql.orderBy` / `sql.orderHint` dictionary keys — an unused key fails `dev/i18n.test.mjs` ("no dead keys").
- Sorting and filtering happen in the browser over the rows already on screen. They never issue a request, and they must survive nothing: a new result clears both.
- Sort cycle per header is exactly three clicks: ascending → descending → original stacked order. Compare numbers before strings, fall back to `String()` comparison for mixed types, and put `NULL` last **in both directions** — the same rules as `server/aggregate.py:_order_key`.
- Filtering is case-insensitive substring match on the cell text, the same text the cell prints (`tableCell`, which prints `NULL`). Filter first, then sort.
- The provenance column is drawn only when **two or more distinct** source ids contributed merged rows. It is a real column: header `sql.source`, clickable like the others, with its own filter box.
- Tints come from five existing aliases only: `--dsw-alias-brand-primary`, `--dsw-alias-state-{success,warn,error,idle}-primary`. Five classes `dbmcp-src-1` … `dbmcp-src-5`, assigned by the source's index in `result.sources` modulo 5. No new hex colours, no second light/dark pair.
- `data-dbmcp-sql-table` draw order stays: cards → half-applied line → merged block → skipped-merge line. `sql.halfApplied` keeps its position test (`dev/render.test.mjs:3280-3284`).
- `client.js` is generated. Never edit it by hand: run `node dev/build-client.mjs`, then `node dev/build-client.mjs --check`.
- Chinese copy is written with the `edit` tool, not by PowerShell redirection (PowerShell 5.1 rewrites UTF-8 as UTF-16LE and the file breaks).
- Commits use explicit paths (`git add <file> …`), never `git add -A`.
- Tests must be green at the end of every task: `node dev/build-client.mjs --check && node dev/render.test.mjs && node dev/i18n.test.mjs` for panel work, `python dev/aggregate.test.py` for server work, and `npm test` at the branch tip.
- Do not touch `dev/p5.test.mjs`'s SQL-free guarantees on `/trace`, `/relations/scan`, `/scenes/save`.

## Review Focus

1. **A row cap typed as nothing sensible.** Clearing the box, typing `0`, `-5`, `999999`, `abc`, or `12.7` must leave the page able to run: the value clamped into 1–2000 (or the previous value kept), never `NaN`, never `0`, and the request must still carry a number. Pinned by Task 3's `sqlRowCap` test.
2. **A sort over mixed, null-heavy values from two different shards.** `numeric` on one shard and text on another, all-`NULL` columns, `NULL` against a real value, and booleans must not throw, and `NULL` must land last whether the column is ascending or descending. Pinned by Task 4's `sqlCompare` tests.
3. **A filter that matches nothing, and a filter left behind by a new result.** Filtering to zero rows must draw the header, say `showing 0 / N`, and not fall over; a second run must not inherit the first run's filters or sort. Pinned by Task 4's `sqlVisible` tests and its `setSqlResult` clearing test.
4. **A real column whose name collides with the provenance key.** A statement selecting `source`, `c:id`, or anything filter-key shaped must still sort and filter by its own values, and must not be mistaken for the provenance column. Pinned by Task 5's key-namespacing test.
5. **One source contributing rows while several are ticked.** Two sources ticked, one failed or returned nothing: no provenance column is drawn, the table still sorts and filters, and the tint map has no entry to look up. Pinned by Task 5's "one contributing source draws no column" test.

---

## File Structure

| File | Responsibility |
|---|---|
| `server/aggregate.py` | `merge_rows()` gains provenance (`rowSources`) and `stackedTotal`; the only server change. |
| `client.parts/app.js` | `SqlSourceAnswer` (block + truncation), `DataTable` (sort, filter, provenance column), `SqlPanel` (row-cap box, no order box), `MainPanel` (row cap / sort / filter state), `renderSql`, `__test` exports. |
| `client.parts/style.js` | `.dbmcp-sql-source` block rule, the five tint classes, the sortable header and filter-box rules. |
| `client.parts/dict.js` | Seven new keys (`sql.truncated`, `sql.maxRows`, `sql.maxRowsHint`, `sql.filter`, `sql.filtered`, `sql.totalRows`, `sql.source`), two deleted keys (`sql.orderBy`, `sql.orderHint`), both locales. |
| `client.js` | Generated by `node dev/build-client.mjs` — never hand-edited, always committed with the parts it was built from. |
| `dev/aggregate.test.py` | Provenance and `stackedTotal` tests. |
| `dev/render.test.mjs` | Panel tests for blocks, truncation, row cap, sort, filter, provenance column, key collision. |
| `docs/guide.md`, `docs/guide.zh.md` | Say how to sort (click a header), filter (a box per column), set the row cap, and read the provenance column. |
| `docs/reference.md` | `merged` gains `rowSources` / `stackedTotal`; the panel no longer sends `order_by`. |
| `CHANGELOG.md` | One `### Changed` entry under `## [Unreleased]`. |

---

### Task 1: Every merged row knows its source

**Files:**
- Modify: `server/aggregate.py:377-422` (`merge_rows`)
- Test: `dev/aggregate.test.py` (append after `:365`, inside `class FanOut`)

**Interfaces:**
- Consumes: nothing new — `merge_rows(sources, order_by=None, limit=2000)` already receives `sources[i]["datasource"]["id"]` and `sources[i]["rows"]`.
- Produces: `merge_rows()` returns a dict that now also holds `rowSources: list[str]` (parallel to `rows`, `len` equal after the cap) and `stackedTotal: int` (count before the cap). `run()` needs no change: it returns whatever `merge_rows` gave it.

- [ ] **Step 1: Write the failing tests**

Append to `class FanOut` in `dev/aggregate.test.py` (before its final `if __name__` block):

```python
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
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\aggregate.test.py`
Expected: FAIL — `KeyError: 'rowSources'`, and `KeyError: 'stackedTotal'`.

- [ ] **Step 3: Implement provenance in `merge_rows`**

In `server/aggregate.py`, replace the row-building block (`:405-411`) and the returned dict (`:413-422`) with this shape — the ids are collected at the same moment the rows are copied, and the sort permutes both arrays by index so they can never drift apart:

```python
    rows: list[list] = []
    row_sources: list[str] = []
    for item in answered:
        source_id = str(item["datasource"]["id"])
        for row in item["rows"]:
            rows.append(list(row))
            row_sources.append(source_id)
    if compare is not None:
        # Sort by position, not by row: `rows` and `row_sources` are two views of
        # one list, and sorting them separately is how they would come apart.
        order = sorted(range(len(rows)), key=functools.cmp_to_key(lambda one, other: compare(rows[one], rows[other])))
        rows = [rows[at] for at in order]
        row_sources = [row_sources[at] for at in order]

    stacked_total = len(rows)
    truncated = stacked_total > limit
    if truncated:
        rows = rows[:limit]
        row_sources = row_sources[:limit]
```

and return

```python
    return {
        "columns": list(answered[0]["columns"]),
        "rows": rows,
        "rowSources": row_sources,
        "rowCount": len(rows),
        "stackedTotal": stacked_total,
        "truncated": truncated,
        "partial": truncated
        or any(item.get("truncated") for item in answered)
        or any(not item.get("ok") for item in sources),
        "order": [str(item).strip() for item in (order_by or []) if str(item).strip()],
    }, None
```

Extend the docstring with one line: provenance is a parallel array because `rows` is what every other consumer renders, and a row must not grow a column of its own.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `C:\Users\administor-\.dsh\db-mcp\.venv\Scripts\python.exe dev\aggregate.test.py`
Expected: PASS, `Ran 37 tests … OK` (33 existing + 4 new).

Then run the whole Python suite chain to prove nothing else reads `merged` positionally:

Run: `node dev/engines.test.mjs`
Expected: exit 0.

- [ ] **Step 5: Commit**

```bash
git add server/aggregate.py dev/aggregate.test.py
git commit -m "feat(aggregate): every merged row says which source it came from"
```

---

### Task 2: A source answer is a block, and a cut list admits it

**Files:**
- Modify: `client.parts/style.js:2588` (insert after the `.dbmcp-sql-tablewrap` rule)
- Modify: `client.parts/app.js:539-570` (`SqlSourceAnswer`)
- Modify: `client.parts/dict.js` — en `:620` area, zh `:1475` area
- Regenerate: `client.js` via `node dev/build-client.mjs`
- Test: `dev/render.test.mjs` (inside the `SqlPanel` block, after `:3184`)

**Interfaces:**
- Consumes: `entry.truncated` (already in every successful source card — `server/aggregate.py:_one`), `tableCell`, `fmt`, `failureText`.
- Produces: the DOM contract `.dbmcp-sql-source` (block) / `.dbmcp-sql-source.is-error` (failed block), and the dictionary key `sql.truncated` = `'(truncated)'` (en) / `'（已截断）'` (zh).

- [ ] **Step 1: Write the failing tests**

In `dev/render.test.mjs`, inside the `else` branch that begins at `:3024`, after the `fanTree` checks (`:3184`):

```js
  /* Two sources answered the same question and their answers sit on the page
     one after another. Without a boundary the second card's id reads as a
     continuation of the first card's numbers. */
  const sourceRule = (source.match(/\.dbmcp-sql-source \{([^}]*)\}/) || [])[1] || ''
  check('sql page: a source answer is drawn as a block', sourceRule !== '', 'no .dbmcp-sql-source rule')
  check('sql page: the block has a visible edge', /border: 1px solid/.test(sourceRule), sourceRule)
  check('sql page: the block has padding of its own', /padding: /.test(sourceRule), sourceRule)
  const errorRule = (source.match(/\.dbmcp-sql-source\.is-error \{([^}]*)\}/) || [])[1] || ''
  check(
    'sql page: a failed block is edged in the error colour',
    /border-color: var\(--dsw-alias-state-error-primary\)/.test(errorRule),
    errorRule,
  )
  check(
    'sql page: two blocks do not touch',
    /\.dbmcp-sql-source \+ \.dbmcp-sql-source \{([^}]*)\}/.test(source) &&
      /margin-top: /.test((source.match(/\.dbmcp-sql-source \+ \.dbmcp-sql-source \{([^}]*)\}/) || [])[1] || ''),
    'no stacking rule',
  )

  /* A cut list read as a total is the bug the reader reported: `count(*)` said
     304 and the card said 200. The card now says which number is a cut. */
  const cutOut = {
    ok: true,
    sql: 'select id from customer',
    changed: false,
    partial: true,
    sources: [
      { datasource: { id: 'shard-a', name: 'A', kind: 'gauss' }, ok: true, columns: ['id'], rows: [[1]], rowCount: 1, truncated: true, elapsedMs: 4 },
      { datasource: { id: 'shard-b', name: 'B', kind: 'gauss' }, ok: true, columns: ['id'], rows: [[1], [2]], rowCount: 2, truncated: false, elapsedMs: 5 },
    ],
    failed: [],
    merged: null,
    mergeSkipped: 'a statement that changes data returns no rows to merge',
    elapsedMs: 9,
  }
  const cutTree = render('sql page cut source', () => SqlPanel({ t, sources: shards, ticked: ['shard-a', 'shard-b'], result: cutOut }))
  if (cutTree) {
    const cutLines = texts(cutTree)
    check('sql page: a cut source says it was cut', cutLines.includes('sql.truncated'), cutLines.join('|'))
    const blocks = collect(cutTree, (node) => /^dbmcp-sql-source( |$)/.test(String(node.props.className || '')))
    const marked = blocks.filter((node) => texts(node).includes('sql.truncated'))
    check(
      'sql page: only the cut card is marked, not the whole page',
      marked.length === 1 && texts(marked[0]).includes('shard-a'),
      `${marked.length} — ${marked.map((node) => texts(node).join('/')).join(' | ')}`,
    )
  }
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `node dev/render.test.mjs`
Expected: FAIL on the four rule checks (`no .dbmcp-sql-source rule`) and on `a cut source says it was cut`.

- [ ] **Step 3: Add the block rule, the wording and the key**

In `client.parts/style.js`, immediately after the `.dbmcp-sql-tablewrap` rule (`:2588`), add:

```css
      /* One source, one answer, one block. The cards used to sit flush against
         each other with no edge of their own, so the second source's id read as
         a continuation of the first source's row count. A reader comparing two
         shards needs to see where one ends. */
      .dbmcp-sql-source {
        border: 1px solid var(--dsw-alias-border-l1);
        border-radius: 8px;
        padding: 8px 10px;
        background: var(--dsw-alias-bg-layer-1);
      }
      .dbmcp-sql-source + .dbmcp-sql-source {
        margin-top: 6px;
      }
      .dbmcp-sql-source.is-error {
        border-color: var(--dsw-alias-state-error-primary);
      }
```

In `client.parts/app.js`, in `SqlSourceAnswer` (`:551-553`), append the cut note to the readout line rather than inventing a second readout:

```js
      const cut = entry.ok === true && entry.truncated === true ? ' ' + props.t('sql.truncated') : ''
      const detail = changed
        ? String(entry.affectedRows)
        : fmt(props.t('audit.rows'), { n: entry.rowCount || 0 }) + cut
```

In `client.parts/dict.js`, add the key beside the others of that page:
- en, after `'sql.failed'` (`:620`): `'sql.truncated': '(truncated)',`
- zh, after `'sql.failed'` (`:1475`): `'sql.truncated': '（已截断）',`

Regenerate the bundle: `node dev/build-client.mjs`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `node dev/build-client.mjs --check` → expect `client.js is up to date (N bytes)` and exit 0.
Run: `node dev/render.test.mjs` → expect PASS, `all checks passed`.
Run: `node dev/i18n.test.mjs` → expect PASS, `16/16`.

- [ ] **Step 5: Commit**

```bash
git add client.parts/app.js client.parts/dict.js client.parts/style.js client.js dev/render.test.mjs
git commit -m "feat(panel): a source answer is a block, and a cut list says it was cut"
```

---

### Task 3: The row cap belongs to this page

**Files:**
- Modify: `client.parts/app.js:3408-3421` (state), `:5339-5347` (delete the derivation), `:5364-5405` (the request), `:10240-10262` (`renderSql`), `:10826` area (`__test` exports)
- Modify: `client.parts/dict.js` (both locales)
- Regenerate: `client.js`
- Test: `dev/render.test.mjs`

**Interfaces:**
- Consumes: `PANEL_KEY` memory (`remember(key, setter)`), `SqlPanel`'s existing prop style.
- Produces: state `sqlRows: string` (the text in the box, persisted as `sqlRows`, starting at `'2000'`); prop `rows: string` and `onRows(text)` on `SqlPanel`; `function sqlRowCap(value) -> number` exported through `mod.__test`; dictionary key `sql.maxRows`.

- [ ] **Step 1: Write the failing tests**

In `dev/render.test.mjs`, after the cut tests added by Task 2:

```js
  /* The page used to borrow the Tools page's 200 — a number chosen for what the
     agent may read back, applied here as if it were the size of the database.
     It is the page's own number now, and it says so in a box. */
  const capInputs = collect(plain, (node) => node.type === 'input' && node.props.type === 'number')
  check('sql page: the row cap is a number box', capInputs.length === 1, `got ${capInputs.length}`)
  check(
    'sql page: the row cap box is bounded like the server is',
    String((capInputs[0] || { props: {} }).props.min) === '1' && String((capInputs[0] || { props: {} }).props.max) === '2000',
    `${(capInputs[0] || { props: {} }).props.min}..${(capInputs[0] || { props: {} }).props.max}`,
  )
  check(
    'sql page: the row cap defaults to the hard limit',
    Number((capInputs[0] || { props: {} }).props.value) === 2000,
    String((capInputs[0] || { props: {} }).props.value),
  )
  const { sqlRowCap } = mod.__test
  if (typeof sqlRowCap !== 'function') {
    check('sql page: the row cap is a testable derivation', false, 'sqlRowCap missing')
  } else {
    const cases = [
      ['', 2000],
      ['0', 1],
      ['-5', 1],
      ['12.7', 12],
      ['abc', 2000],
      ['999999', 2000],
      ['50', 50],
    ]
    const wrong = cases.filter(([typed, want]) => sqlRowCap(typed) !== want)
    check('sql page: a typed row cap lands inside 1..2000', wrong.length === 0, JSON.stringify(wrong))
  }
  check(
    'sql page: the request sends the clamped cap, not the raw text',
    (() => {
      const body = source.slice(source.indexOf('const runSql = async'), source.indexOf('const renderSql = '))
      return /max_rows: sqlRowCap\(sqlRows\)/.test(body) && !/sqlMaxRows/.test(source)
    })(),
    source.slice(source.indexOf('const runSql = async')).slice(0, 200),
  )
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `node dev/render.test.mjs`
Expected: FAIL — `got 0` number boxes, `sqlRowCap missing`, and the request still reads `max_rows: sqlMaxRows`.

- [ ] **Step 3: Replace the borrowed cap with the page's own**

In `client.parts/app.js`, add the clamp helper next to `sqlTargetsFor` (`:646`):

```js
    /**
     * A row count the reader typed, made safe for the wire.
     *
     * The box is bounded in the markup, but a number input still hands back
     * `''` for an empty box and whatever a paste put there, and `NaN` in the
     * request would be sent as `null` and mean "no cap" to the server. The
     * ceiling is the server's hard limit spelled out as a constant here: it is
     * not exposed to any client, and an install that lowered it will clamp
     * again on its side — the per-source row counts then show the difference.
     */
    function sqlRowCap(value) {
      const text = String(value === null || value === undefined ? '' : value).trim()
      if (text === '') return 2000
      const typed = Number(text)
      if (!Number.isFinite(typed)) return 2000
      return Math.min(2000, Math.max(1, Math.floor(typed)))
    }
```

Replace the `sqlMaxRows` derivation (`:5339-5347`) with state, and thread it:

- `MainPanel` (`:3413`): replace `const [sqlOrderByText, setSqlOrderByText] = ...` with
  `const [sqlRows, setSqlRows] = React.useState(() => String(savedPanel.sqlRows || '2000'))`
- `runSql` (`:5364-5385`): drop the `sqlOrderBy` derivation and the `order_by` field; send `max_rows: sqlRowCap(sqlRows)`.
- `SqlPanel`: add `const rowsText = String(props.rows === undefined || props.rows === null ? '2000' : props.rows)` and `const onRows = props.onRows || ignoreSql`, and draw the box directly under the statement box:

```js
        h(
          'label',
          { className: 'dbmcp-cell' },
          h('span', { className: 'dbmcp-label' }, t('sql.maxRows')),
          h('input', {
            className: 'dbmcp-input',
            type: 'number',
            min: 1,
            max: 2000,
            step: 1,
            value: rowsText,
            disabled: busy,
            onChange: (event) => onRows(event.target.value),
          }),
          h('span', { className: 'dbmcp-hint' }, t('sql.maxRowsHint')),
        ),
```

**Why the state is text and not a number:** a controlled `value={sqlRowCap(text)}` rewrites the box on every keystroke, so clearing it to type a new number snaps back to `2000` and the reader can never type `8`. The box holds what was typed, `sqlRowCap` runs once per send, and the clamp is what reaches the wire. That is also why the "defaults to 2000" check reads the rendered `value` — the state starts as the string `'2000'`.

- `renderSql` (`:10244-10261`): pass `rows: sqlRows` and `onRows: remember('sqlRows', setSqlRows)`; drop `orderBy`/`onOrderBy`.
- Delete the whole `orderBy` cell (`:783-796`) and the `orderBy`/`onOrderBy` reads (`:676`, `:682`).
- `__test` (`:10826`): export `sqlRowCap`.

In `client.parts/dict.js`, delete `'sql.orderBy'` and `'sql.orderHint'` from both locales (en `:612-613`, zh `:1467-1468`) and add:
- en: `'sql.maxRows': 'Rows per source',` and `'sql.maxRowsHint': 'Each source is cut at this many rows; it is not a cap on the merged table.',`
- zh: `'sql.maxRows': '每源行数',` and `'sql.maxRowsHint': '每个源最多取这么多行；这不是合并表的行数上限。',`

Regenerate: `node dev/build-client.mjs`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `node dev/build-client.mjs --check` → exit 0.
Run: `node dev/i18n.test.mjs` → PASS (the two dead keys are gone, the four new keys are used).
Run: `node dev/render.test.mjs` → expect one remaining failure only if a later task's test is present; otherwise PASS.

- [ ] **Step 5: Commit**

```bash
git add client.parts/app.js client.parts/dict.js client.js dev/render.test.mjs
git commit -m "feat(panel): the SQL page sets its own row cap, and stops sending a sort"
```

---

### Task 4: Click a header to sort, type in a box to filter

**Files:**
- Modify: `client.parts/app.js` — `tableCell`/`DataTable` (`:586-626`), `SqlPanel` merged block (`:850-864`), `MainPanel` state (`:3408-3421`), `renderSql` (`:10240-10262`), `__test`
- Modify: `client.parts/style.js` (after the Task 2 block rules)
- Modify: `client.parts/dict.js` (both locales)
- Regenerate: `client.js`
- Test: `dev/render.test.mjs`

**Interfaces:**
- Consumes: `merged.columns`, `merged.rows`, `merged.truncated`, `merged.stackedTotal` (Task 1), `t`, `fmt`.
- Produces:
  - `function sqlCompare(one, other, descending) -> number` — the ordering, exported.
  - `function sqlVisible(columns, rows, sourceIds, filters, sort) -> { order: number[], shown: number }` — exported. Keys are `` `c:${name}` `` for a real column and `'source'` for the provenance column; `sort` is `{ key: string, descending: boolean }`, `filters` is `{ [key]: string }`.
  - `DataTable` props become `{ className, columns, rows, sourceIds, sourceLabel, sourceTints, sort, filters, onSort, onFilter }`, all optional except the first three.
  - Dictionary keys `sql.filter` (`'Filter {column}'` / `'筛选{column}'`), `sql.filtered` (`'showing {shown} / {total} row(s)'` / `'显示 {shown} / {total} 行'`), `sql.totalRows` (`'{n} row(s) in total'` / `'共 {n} 行'`).

- [ ] **Step 1: Write the failing tests**

In `dev/render.test.mjs`:

```js
  /* Sorting and filtering are the browser's job: the rows are already here, and
     asking the server again for a different order of the same 300 rows would be
     a query for a view. The two helpers are pure, so the rules can be pinned
     without a database. */
  const { sqlCompare, sqlVisible } = mod.__test
  if (typeof sqlCompare !== 'function' || typeof sqlVisible !== 'function') {
    check('sql page: the sort and filter rules are testable', false, 'sqlCompare/sqlVisible missing')
  } else {
    const nums = [3, 1, null, 2]
    const ascNums = [0, 1, 2, 3].sort((a, b) => sqlCompare(nums[a], nums[b], false)).map((at) => nums[at])
    const descNums = [0, 1, 2, 3].sort((a, b) => sqlCompare(nums[a], nums[b], true)).map((at) => nums[at])
    /* NULL is not the smallest value, it is the absence of one: it stays last
       either way, which is the rule the server's `_order_key` already uses. */
    check('sql page: a numeric column sorts ascending with NULL last', JSON.stringify(ascNums) === '[1,2,3,null]', JSON.stringify(ascNums))
    check('sql page: a numeric column sorts descending with NULL last', JSON.stringify(descNums) === '[3,2,1,null]', JSON.stringify(descNums))
    check('sql page: text sorts as text', sqlCompare('ann', 'bob', false) < 0)
    /* One shard spells a column numeric, another spells it text. A total order
       is the only answer that does not throw halfway through a sort. */
    let mixedOkay = true
    try {
      ;[1, 'a', null, true].sort((one, other) => sqlCompare(one, other, false))
    } catch (error) {
      mixedOkay = false
    }
    check('sql page: mixed types do not throw the sort', mixedOkay)

    const columns = ['id', 'qty']
    const rows = [
      [1, 40],
      [2, 10],
      [3, 10],
      [4, null],
    ]
    const none = sqlVisible(columns, rows, null, {}, { key: '', descending: false })
    check('sql page: no sort and no filter keeps the stacked order', JSON.stringify(none.order) === '[0,1,2,3]' && none.shown === 4, JSON.stringify(none))
    const byQty = sqlVisible(columns, rows, null, {}, { key: 'c:qty', descending: false })
    /* 10, 10, 40, NULL — the two 10s keep the order they were stacked in, so the
       sort is stable and a tie never looks like a lost row. */
    check('sql page: a header sort reorders without a query', JSON.stringify(byQty.order) === '[1,2,0,3]' && byQty.shown === 4, JSON.stringify(byQty))
    const filtered = sqlVisible(columns, rows, null, { 'c:qty': '4' }, { key: '', descending: false })
    /* `40` matches `4` as a substring, and `NULL` does not: the filter reads the
       same text the cell prints. */
    check('sql page: a filter matches the printed cell text', JSON.stringify(filtered.order) === '[0]' && filtered.shown === 1, JSON.stringify(filtered))
    const emptied = sqlVisible(columns, rows, null, { 'c:qty': 'zzz' }, { key: '', descending: false })
    check('sql page: a filter that matches nothing shows nothing', emptied.order.length === 0 && emptied.shown === 0, JSON.stringify(emptied))
    const bothAtOnce = sqlVisible(columns, rows, null, { 'c:qty': '1' }, { key: 'c:qty', descending: false })
    /* Two rows hold `10`; the filter leaves them and the sort orders them. */
    check('sql page: filter applies before sort', JSON.stringify(bothAtOnce.order) === '[1,2]' && bothAtOnce.shown === 2, JSON.stringify(bothAtOnce))
    const bySource = sqlVisible(columns, [[1, 5], [2, 6], [3, 7]], ['b', 'a', 'b'], {}, { key: 'source', descending: false })
    check('sql page: the provenance column sorts by source id', JSON.stringify(bySource.order) === '[1,0,2]', JSON.stringify(bySource))
  }

  const sortTree = render('sql page sorted', () =>
    SqlPanel({
      t,
      sources: shards,
      ticked: ['shard-a', 'shard-b'],
      result: {
        ok: true,
        sql: 'select id, qty from customer',
        changed: false,
        partial: false,
        sources: [
          { datasource: { id: 'shard-a', name: 'A', kind: 'gauss' }, ok: true, columns: ['id', 'qty'], rows: [[1, 40], [2, 10]], rowCount: 2, truncated: false, elapsedMs: 4 },
          { datasource: { id: 'shard-b', name: 'B', kind: 'gauss' }, ok: true, columns: ['id', 'qty'], rows: [[1, 5]], rowCount: 1, truncated: false, elapsedMs: 5 },
        ],
        failed: [],
        /* No `rowSources` here on purpose: this task's table is the two real
           columns, and the provenance column arrives in Task 5 — whose test is
           the one that counts three headers. */
        merged: { columns: ['id', 'qty'], rows: [[1, 40], [2, 10], [1, 5]], rowCount: 3, stackedTotal: 3, truncated: false, partial: false, order: [] },
        mergeSkipped: null,
        elapsedMs: 9,
      },
      sort: { key: 'c:qty', descending: false },
    }),
  )
  if (sortTree) {
    const heads = collect(sortTree, (node) => node.type === 'th')
    const markedHead = heads.filter((node) => node.props['aria-sort'] === 'ascending')
    check('sql page: the sorted header says so to a screen reader', markedHead.length === 1, `${markedHead.length} of ${heads.length}`)
    check('sql page: every header can be clicked', heads.length === 2 && heads.every((node) => typeof node.props.onClick === 'function'), `${heads.length}`)
    const boxes = collect(sortTree, (node) => node.type === 'input' && String(node.props.className || '').includes('dbmcp-sql-filter'))
    check('sql page: every column has a filter box', boxes.length === 2, `got ${boxes.length}`)
    const firstCell = collect(sortTree, (node) => node.type === 'td')[0]
    check('sql page: the table is drawn in the sorted order', String(firstCell.children.join('')) === '1', String(firstCell.children.join('')))
  }
  check(
    'sql page: a filtered table says how much of it is showing',
    (() => {
      const tree = SqlPanel({
        t: (key) => ({ 'sql.filtered': '{shown} / {total} row(s)' })[key] || key,
        sources: shards,
        result: {
          ok: true, changed: false, partial: false,
          sources: [
            { datasource: { id: 'shard-a', name: 'A' }, ok: true, columns: ['id'], rows: [[1], [2]], rowCount: 2, truncated: false, elapsedMs: 1 },
          ],
          failed: [],
          merged: { columns: ['id'], rowSources: ['shard-a', 'shard-a'], rows: [[1], [2]], rowCount: 2, stackedTotal: 2, truncated: false, partial: false, order: [] },
          mergeSkipped: null, elapsedMs: 1,
        },
        filters: { 'c:id': '2' },
      })
      return texts(tree).some((line) => line.includes('1 / 2'))
    })(),
    'no shown/total line',
  )

  /* A sort or a filter belongs to the answer it was typed against: the next run
     brings new rows and new columns. */
  check(
    'sql page: a new answer clears the sort and the filters',
    (() => {
      const setter = source.slice(source.indexOf('const setSqlResult'), source.indexOf('const [sqlBusy'))
      return /setSqlSort\(/.test(setter) && /setSqlFilters\(/.test(setter)
    })(),
    'setSqlResult does not reset the view state',
  )
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `node dev/render.test.mjs`
Expected: FAIL — `sqlCompare/sqlVisible missing`, no `aria-sort`, no filter boxes, no `showing` line.

- [ ] **Step 3: Implement the two pure helpers, then the table and the state**

In `client.parts/app.js`, beside `tableCell` (`:588`):

```js
    /**
     * One comparison for the merged table's header sort.
     *
     * The server sorts with the same three rules (`_order_key`): a NULL is not
     * the smallest value but the absence of one and sorts last either way;
     * numbers compare as numbers; and a pair of different types compares as
     * text so a shard that spelled a column differently cannot make the sort
     * throw halfway through.
     */
    function sqlCompare(one, other, descending) {
      const empty = (value) => value === null || value === undefined
      if (empty(one) || empty(other)) return empty(one) === empty(other) ? 0 : empty(one) ? 1 : -1
      if (one === other) return 0
      let difference
      if (typeof one === 'number' && typeof other === 'number') difference = one < other ? -1 : 1
      else difference = String(one) < String(other) ? -1 : 1
      return descending ? -difference : difference
    }
```

then, below it:

```js
    /**
     * Which rows to draw, in which order, and how many of the whole they are.
     *
     * `columns` are the real column names; the provenance column's key is
     * `'source'` and a real column's key is `c:<name>`, so a statement that
     * selects a column literally named `source` still filters by its own values.
     * Filtering reads the cell as printed — `tableCell`, which says `NULL` — so
     * what the reader typed matches what the reader sees.
     */
    function sqlVisible(columns, rows, sourceIds, filters, sort) {
      const names = Array.isArray(columns) ? columns : []
      const body = Array.isArray(rows) ? rows : []
      const ids = Array.isArray(sourceIds) ? sourceIds : null
      const picks = filters && typeof filters === 'object' ? filters : {}
      const active = Object.keys(picks).filter((key) => String(picks[key] || '').trim() !== '')
      const indexOfColumn = (key) => names.findIndex((name) => `c:${name}` === key)
      const textAt = (at, key) => {
        if (key === 'source') return ids && at < ids.length ? String(ids[at]) : ''
        const column = indexOfColumn(key)
        return column < 0 ? '' : tableCell(body[at] && body[at][column])
      }
      const valueAt = (at, key) => {
        if (key === 'source') return ids ? ids[at] : null
        const column = indexOfColumn(key)
        return column < 0 ? null : body[at] && body[at][column]
      }
      const kept = body
        .map((row, at) => at)
        .filter((at) =>
          active.every((key) => textAt(at, key).toLowerCase().includes(String(picks[key]).trim().toLowerCase())),
        )
      const order = sort && sort.key
        ? kept.slice().sort((one, other) => sqlCompare(valueAt(one, sort.key), valueAt(other, sort.key), sort.descending === true) || one - other)
        : kept
      return { order, shown: order.length }
    }
```

`DataTable` becomes: build the key list (provenance first when `sourceIds` is present), the header row with `aria-sort` and an `onClick` that cycles, a filter row, the shown/total hint, the sorted body, and the tinted provenance cell when `sourceIds` is present:

```js
    function DataTable(props) {
      const columns = Array.isArray(props.columns) ? props.columns : []
      const rows = Array.isArray(props.rows) ? props.rows : []
      const sourceIds = Array.isArray(props.sourceIds) ? props.sourceIds : null
      const sort = props.sort && typeof props.sort === 'object' ? props.sort : { key: '', descending: false }
      const filters = props.filters && typeof props.filters === 'object' ? props.filters : {}
      /* `DataTable` has two callers and only one of them sorts: the per-source
         table below draws the same component with no `t`, no `onSort` and no
         `onFilter`, and it must keep drawing a plain table. Defaulting these to
         `ignoreSql` would hand that caller boxes it has no wording for. */
      const tr = typeof props.t === 'function' ? props.t : ignoreSql
      const onSort = typeof props.onSort === 'function' ? props.onSort : null
      const onFilter = typeof props.onFilter === 'function' ? props.onFilter : null
      const keys = (sourceIds ? ['source'] : []).concat(columns.map((name) => `c:${name}`))
      const label = (key) => (key === 'source' ? props.sourceLabel || '' : key.slice(2))
      const cycle = (key) => {
        if (sort.key !== key) return { key, descending: false }
        if (sort.descending !== true) return { key, descending: true }
        return { key: '', descending: false }
      }
      const view = sqlVisible(columns, rows, sourceIds, filters, sort)
```

Header cell — `h` is `React.createElement` (declared in `client.parts/header.js:18`), so extra children are extra arguments, never an array:

```js
      h(
        'th',
        {
          key: `h-${key}`,
          className: 'dbmcp-sql-sort',
          'aria-sort': sort.key === key ? (sort.descending ? 'descending' : 'ascending') : 'none',
          onClick: onSort ? () => onSort(cycle(key)) : undefined,
        },
        label(key),
        sort.key === key ? h('span', { key: 'arrow', className: 'dbmcp-sql-arrow' }, sort.descending ? '▼' : '▲') : null,
        onFilter
          ? h('input', {
              key: 'filter',
              className: 'dbmcp-sql-filter',
              type: 'text',
              spellCheck: false,
              'aria-label': fmt(tr('sql.filter'), { column: label(key) }),
              value: String(filters[key] || ''),
              onClick: (event) => event.stopPropagation(),
              onChange: (event) => onFilter(key, event.target.value),
            })
          : null,
      )
```

The box lives inside its own `<th>` so it scrolls with the table and cannot drift from the column it filters; the `stopPropagation` is what keeps a click in the box from also cycling the sort.

`DataTable` keeps its current outer shape (`client.parts/app.js:603-626`): the same `div.dbmcp-sql-tablewrap` > `table.{props.className}` > `thead`/`tbody`, with the header built from `keys`, the body built from `view.order` (`rows[at]` for each `at`), and one extra cell at the front of each body row when `sourceIds` is present. When a filter is active (`view.shown !== rows.length`), the `sql.filtered` hint is drawn above the table as `h('p', { className: 'dbmcp-hint' }, fmt(tr('sql.filtered'), { shown: view.shown, total: rows.length }))`.

Provenance cells are `span.dbmcp-src-tag dbmcp-src-<tint>`; the tint comes from `props.sourceTints[id]`.

In `SqlPanel`: read the four props with the same no-op default the rest of the page uses, and pass them plus `t` to the merged `DataTable` call (`:862`):

```js
      const sort = props.sort && typeof props.sort === 'object' ? props.sort : { key: '', descending: false }
      const filters = props.filters && typeof props.filters === 'object' ? props.filters : {}
      const onSort = props.onSort || ignoreSql
      const onFilter = props.onFilter || ignoreSql
```

`t` is what makes the filter boxes and the shown/total hint speak, and the defaults are what keep `SqlPanel({ t, sources: shards })` — the bare render the existing checks do — drawing a sortable, filterable table instead of throwing. Do **not** pass `sourceIds` here — Task 5 adds the provenance column and decides when it is drawn.

When `merged.truncated` is true, the count pill becomes two texts: `fmt(t('audit.rows'), { n: merged.rowCount })` as today, plus `h('span', { className: 'dbmcp-hint', key: 'total' }, fmt(t('sql.totalRows'), { n: merged.stackedTotal }))`. That is what makes `sql.totalRows` a used key rather than a dead one, and it is the sentence that tells a reader the table in front of them was cut.

In `MainPanel` (`:3413`): add

```js
      const [sqlSort, setSqlSort] = React.useState({ key: '', descending: false })
      const [sqlFilters, setSqlFilters] = React.useState({})
```

and make `setSqlResult` (`:3416-3419`) clear them:

```js
      const setSqlResult = (value) => {
        keepResult('sql', value)
        setSqlResultState(value)
        /* A sort key and a filter belong to the columns that were on screen
           when they were chosen; the next run brings different rows and
           possibly different columns, and a filter left behind would hide rows
           the reader never meant to hide. */
        setSqlSort({ key: '', descending: false })
        setSqlFilters({})
      }
```

In `renderSql`: pass `sort: sqlSort`, `filters: sqlFilters`, `onSort: setSqlSort`, `onFilter: (key, text) => setSqlFilters({ ...sqlFilters, [key]: text })`.

In `__test`: export `sqlCompare` and `sqlVisible`.

In `client.parts/style.js`, after the Task 2 block rules:

```css
      /* A header that sorts says so with the cursor and with the arrow, and the
         box under it narrows the rows already on screen. Neither is a query. */
      .dbmcp-sql-table th.dbmcp-sql-sort {
        cursor: pointer;
        user-select: none;
      }
      .dbmcp-sql-sort .dbmcp-sql-arrow {
        margin-left: 4px;
        font-size: 10px;
        color: var(--dsw-alias-brand-primary);
      }
      .dbmcp-sql-table th .dbmcp-sql-filter {
        width: 100%;
        box-sizing: border-box;
        margin-top: 3px;
        padding: 2px 6px;
        border: 1px solid var(--dsw-alias-border-l1);
        border-radius: 6px;
        background: var(--dsw-alias-bg-base);
        color: var(--dsw-alias-label-primary);
        font: inherit;
        font-size: 11px;
        font-weight: 400;
      }
```

In `client.parts/dict.js`, add the three keys to both locales:

- en: `'sql.filter': 'Filter {column}',`, `'sql.filtered': 'showing {shown} / {total} row(s)',`, `'sql.totalRows': '{n} row(s) in total',`
- zh: `'sql.filter': '筛选{column}',`, `'sql.filtered': '显示 {shown} / {total} 行',`, `'sql.totalRows': '共 {n} 行',`

`sql.source` belongs to Task 5 and is not added here; if you add it early, `dev/i18n.test.mjs` fails on a dead key because no `t('sql.source')` call exists until Task 5.

Regenerate: `node dev/build-client.mjs`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `node dev/build-client.mjs --check` → exit 0.
Run: `node dev/i18n.test.mjs` → PASS (every new key is used by a `t(...)` call in `app.js`).
Run: `node dev/render.test.mjs` → PASS.

- [ ] **Step 5: Commit**

```bash
git add client.parts/app.js client.parts/dict.js client.parts/style.js client.js dev/render.test.mjs
git commit -m "feat(panel): sort and filter the merged table in the browser"
```

---

### Task 5: The provenance column

**Files:**
- Modify: `client.parts/app.js` — `DataTable` provenance column, `SqlPanel` tints and drawing condition, `__test`
- Modify: `client.parts/style.js` (the five tints)
- Modify: `client.parts/dict.js` (both locales)
- Regenerate: `client.js`
- Test: `dev/render.test.mjs`

**Interfaces:**
- Consumes: `merged.rowSources` (Task 1), `sqlVisible`'s `'source'` key and `sourceIds` (Task 4), `result.sources[].datasource.id` for the tint order.
- Produces: `function sqlSourceTints(result) -> { [id]: number }` (1..5, exported), dictionary key `sql.source` (`'Source'` / `'来源'`).

- [ ] **Step 1: Write the failing tests**

```js
  /* The question the reader asked the page: which row came from which library.
     The provenance column is a real column — it sorts and filters — because
     putting one shard's rows together is its whole use. */
  const mergedTree = render('sql page provenance', () =>
    SqlPanel({
      t,
      sources: shards,
      ticked: ['shard-a', 'shard-b'],
      result: {
        ok: true, sql: 'select id, qty from customer', changed: false, partial: false,
        sources: [
          { datasource: { id: 'shard-a', name: 'A', kind: 'gauss' }, ok: true, columns: ['id', 'qty'], rows: [[1, 40], [2, 10]], rowCount: 2, truncated: false, elapsedMs: 4 },
          { datasource: { id: 'shard-b', name: 'B', kind: 'gauss' }, ok: true, columns: ['id', 'qty'], rows: [[1, 5]], rowCount: 1, truncated: false, elapsedMs: 5 },
        ],
        failed: [],
        merged: {
          columns: ['id', 'qty'],
          rowSources: ['shard-a', 'shard-a', 'shard-b'],
          rows: [[1, 40], [2, 10], [1, 5]],
          rowCount: 3, stackedTotal: 3, truncated: false, partial: false, order: [],
        },
        mergeSkipped: null, elapsedMs: 9,
      },
    }),
  )
  if (mergedTree) {
    const heads = collect(mergedTree, (node) => node.type === 'th')
    check('sql page: the provenance column has a header', heads.length === 3, `got ${heads.length}`)
    check('sql page: the provenance header is named', texts(mergedTree).includes('sql.source'))
    const tags = collect(mergedTree, (node) => /^dbmcp-src-tag /.test(String(node.props.className || '')))
    check('sql page: every merged row carries its source', tags.length === 3, `got ${tags.length}`)
    check(
      'sql page: the source is printed, not only coloured',
      tags.length === 3 && tags.every((node) => /shard-[ab]/.test(texts(node).join(''))),
      tags.map((node) => texts(node).join('')).join('|'),
    )
    const tints = new Set(tags.map((node) => (String(node.props.className).match(/dbmcp-src-([1-5])/) || [])[1]))
    check('sql page: two sources get two tints', tints.size === 2, [...tints].join(','))
    check('sql page: a tint uses an alias, never a literal colour', !/#[0-9a-f]{3,6}/i.test(source.slice(source.indexOf('.dbmcp-src-1'))))
  }

  /* Ticked two, answered one: a column of identical ids is noise, and the
     reader can already see the single card above the table. */
  const oneSourceMerged = SqlPanel({
    t,
    sources: shards,
    ticked: ['shard-a', 'shard-b'],
    result: {
      ok: true, sql: 'select id from customer', changed: false, partial: true,
      sources: [
        { datasource: { id: 'shard-a', name: 'A' }, ok: true, columns: ['id'], rows: [[1], [2]], rowCount: 2, truncated: false, elapsedMs: 1 },
        { datasource: { id: 'shard-b', name: 'B' }, ok: false, error: { code: 'db_error', message: 'connection refused' } },
      ],
      failed: ['shard-b'],
      merged: { columns: ['id'], rowSources: ['shard-a', 'shard-a'], rows: [[1], [2]], rowCount: 2, stackedTotal: 2, truncated: false, partial: true, order: [] },
      mergeSkipped: null, elapsedMs: 2,
    },
  })
  check(
    'sql page: one contributing source draws no provenance column',
    collect(oneSourceMerged, (node) => node.type === 'th').length === 1,
    String(collect(oneSourceMerged, (node) => node.type === 'th').length),
  )

  /* A result from before this change has no `rowSources`; the page must draw the
     table it did before rather than falling over on a missing array. */
  const oldMerged = SqlPanel({
    t,
    sources: shards,
    result: {
      ok: true, changed: false, partial: false, sources: [], failed: [],
      merged: { columns: ['id'], rows: [[1]], rowCount: 1, truncated: false, partial: false, order: [] },
      mergeSkipped: null, elapsedMs: 1,
    },
  })
  check('sql page: a merged table without provenance still draws', collect(oldMerged, (node) => node.props.className === 'dbmcp-sql-table').length === 1)

  /* A real column named `source` must not be mistaken for the provenance key. */
  const { sqlVisible: visible2 } = mod.__test
  const namedSource = visible2(
    ['id', 'source'],
    [[1, 'ashard'], [2, 'bshard']],
    null,
    { 'c:source': 'bshard' },
    { key: '', descending: false },
  )
  check(
    'sql page: a column literally named source filters by its own values',
    namedSource.shown === 1 && namedSource.order[0] === 1,
    JSON.stringify(namedSource),
  )
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `node dev/render.test.mjs`
Expected: FAIL — `got 2` headers, `sql.source` missing, 0 tags.

- [ ] **Step 3: Implement the column and its tints**

In `client.parts/app.js`, add beside `sqlVisible`:

```js
    /**
     * The tint each source's rows wear, one of five.
     *
     * The panel's colour vocabulary is five aliases and nothing else — a
     * literal hex would not follow the theme — so a sixth source repeats a
     * colour. That is not a loss: the cell prints the source's id, and the tint
     * only helps the eye jump between rows of one shard.
     */
    function sqlSourceTints(result) {
      const answers = result && Array.isArray(result.sources) ? result.sources : []
      const tints = {}
      answers.forEach((entry, at) => {
        const id = String(((entry && entry.datasource) || {}).id || '')
        if (id && !(id in tints)) tints[id] = (at % 5) + 1
      })
      return tints
    }
```

In `SqlPanel`, derive:

```js
      const rowSources = merged && Array.isArray(merged.rowSources) ? merged.rowSources : null
      const contributing = rowSources ? new Set(rowSources.map(String)).size : 0
      const sourceIds = rowSources && contributing > 1 ? rowSources : null
      const sourceTints = sqlSourceTints(result)
```

and pass `sourceIds`, `sourceLabel: t('sql.source')`, `sourceTints` to the merged `DataTable` call.

In `DataTable`, draw the provenance cell as `span.dbmcp-src-tag dbmcp-src-<n>` holding a `span.dbmcp-src-dot` and the id text, where the tint comes from `props.sourceTints[id]` and falls back to `1`.

In `client.parts/style.js`:

```css
      /* Five tints, five aliases: the panel has no sixth hue, and a literal hex
         would stop following the theme. The dot carries the colour and the id
         carries the identity, so a repeated tint costs nothing. */
      .dbmcp-src-1 { color: var(--dsw-alias-brand-primary); }
      .dbmcp-src-2 { color: var(--dsw-alias-state-success-primary); }
      .dbmcp-src-3 { color: var(--dsw-alias-state-warn-primary); }
      .dbmcp-src-4 { color: var(--dsw-alias-state-error-primary); }
      .dbmcp-src-5 { color: var(--dsw-alias-state-idle-primary); }
      .dbmcp-src-tag {
        display: inline-flex;
        align-items: center;
        white-space: nowrap;
      }
      .dbmcp-src-dot {
        display: inline-block;
        width: 7px;
        height: 7px;
        margin-right: 5px;
        border-radius: 50%;
        background: currentColor;
      }
```

In `client.parts/dict.js`: `'sql.source': 'Source',` (en) / `'sql.source': '来源',` (zh), beside `sql.merged`.

In `__test`: export `sqlSourceTints`.

Regenerate: `node dev/build-client.mjs`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `node dev/build-client.mjs --check` → exit 0.
Run: `node dev/i18n.test.mjs` → PASS.
Run: `node dev/render.test.mjs` → PASS.

- [ ] **Step 5: Commit**

```bash
git add client.parts/app.js client.parts/dict.js client.parts/style.js client.js dev/render.test.mjs
git commit -m "feat(panel): the merged table says which source every row came from"
```

---

### Task 6: Say it in the docs

**Files:**
- Modify: `docs/guide.md:363-386`, `docs/guide.zh.md:87`, `docs/guide.zh.md:209-211`
- Modify: `docs/reference.md:279-345` (the multi-source section: the merged-table shape and the concurrency sentence) and `:264` (the tool's return shape)
- Modify: `CHANGELOG.md` (`## [Unreleased]` → `### Changed`)

**Interfaces:**
- Consumes: the behaviour from Tasks 1–5.
- Produces: documentation only — `node dev/docs.check.mjs` and `node dev/changelog.mjs check` green.

- [ ] **Step 1: Run the docs checks to see the current state**

Run: `node dev/docs.check.mjs` → expect `16/16 files clean` (the plan itself is not shipped: `dev/infra.test.mjs`'s `notShipped` has `/^docs\/superpowers\//`).
Run: `node dev/changelog.mjs check` → expect `24 section(s) clean`.

These pass now; the task's failing check is a grep, run in Step 3.

- [ ] **Step 2: Update the four places**

`docs/guide.md`, the *Running one statement on several sources* section:
- Replace the sentence about *Sort the merged rows* with: the merged table's headers are buttons — click once for ascending, again for descending, a third time for the order the sources were stacked — and each column has a box under its header that narrows the rows already on screen, without asking the server again.
- Say the row count box beside the statement is *rows per source*, not a cap on the merged table.
- Add one sentence to the two-pass reading: the merged table's first column names the source each row came from, when more than one source answered, and a block that says `(truncated)` returned fewer rows than the source holds.

`docs/guide.zh.md`:
- `:87` table row: replace `…给合并结果排序` with `…点表头排序、按列过滤，合并表标出每行来自哪个源`.
- `:209` and `:211`: the "合并结果排序" input no longer exists; describe clicking the header (三下循环：升 → 降 → 摞起来的顺序) and the per-column filter box, and the per-source row cap.

`docs/reference.md`:
- `:316-336`'s is the merged-table paragraph. Its return shape becomes
  `{ columns, rows, rowSources, rowCount, stackedTotal, truncated, partial, order }`, with
  one sentence each for the two new keys: `rowSources` is parallel to `rows` and says
  which source contributed each row (so `rows` itself keeps the shape every other
  consumer renders), and `stackedTotal` is the count before the table's own cap — it
  equals `rowCount` unless `truncated` is true.
- `:330-336`'s `order_by` paragraph: keep it (the tool still sorts) but say the panel no
  longer sends it — the SQL page sorts and filters in the browser over rows it already
  holds. This is the same reversal the guide records.
- **`:290-291` is stale and must be fixed in this task:** it says "At most eight
  connections are open at a time (`MAX_PARALLEL`)". `server/aggregate.py:153` is now
  `MAX_PARALLEL = MAX_FANOUT`, so a fan-out opens one connection per named source, up to
  16. Rewrite it to say that, and say why: a fan-out is one wave, and a second wave would
  make a wide fan-out's latency grow in steps for no reason. Verify with
  `Select-String -Path server\aggregate.py -Pattern 'MAX_PARALLEL ='` before you write.

`CHANGELOG.md`, under `## [Unreleased]` → `### Changed`:

```markdown
- **The SQL page reads like a result grid.** The merged table names the source
  each row came from when more than one answered, its headers sort on click and
  each column filters in place — in the browser, without a second query. Each
  source's answer is a block with an edge, and a list cut at the row cap says
  `(truncated)` instead of reading as a total. The row count box is the page's
  own (`rows per source`, 1–2000, default 2000) rather than the number set for
  the agent on the Tools page.

- **A fan-out opens one connection per source, in one wave.** `MAX_PARALLEL` is
  now `MAX_FANOUT`, and `docs/reference.md` no longer claims eight.
```

- [ ] **Step 3: Verify the docs no longer promise the old input**

Run: `node dev/docs.check.mjs` → `16/16 files clean`.
Run: `node dev/changelog.mjs check` → `24 section(s) clean`.
Run: `node dev/render.test.mjs` → PASS (its `guide`-independent checks unaffected).
Grep for the removed affordance:

```
grep -rn "Sort the merged rows\|合并结果排序" docs/ README.md README.zh.md
```

Expected: no hits.

Then prove the stale concurrency claim is gone:

```
grep -rn "At most eight connections" docs/
```

Expected: no hits (the sentence is rewritten, not deleted: the section still explains that a fan-out is one wave).

- [ ] **Step 4: Run the whole suite**

Run: `node dev/build-client.mjs --check` → exit 0.
Run: `npm test` → exit 0, every suite green including `dev/aggregate.test.py` (37 tests) and `dev/main.test.py`.

- [ ] **Step 5: Commit**

```bash
git add CHANGELOG.md docs/guide.md docs/guide.zh.md docs/reference.md
git commit -m "docs: the SQL page sorts, filters and names its sources"
```

---

## Self-Review

**Spec coverage:** provenance (§1, Task 1 and 5), the split between a cut shard and a cut merge (§1b, Tasks 1, 2 and 4's `sql.totalRows`), bounded cards (§2, Task 2), truncation said out loud (§3, Task 2), the page's own row cap (§4, Task 3), browser sort (§5, Task 4), browser filter (§6, Task 4), the provenance column as a real column (§7, Tasks 4 and 5), five tints (§8, Task 5), state in `MainPanel` (§9, Tasks 3 and 4), shape-level acceptance (§10, all task tests), the 2000 constant (§11, Task 3's `sqlRowCap`). Every spec section points at a task.

**Step scan:** each step is one action with one checkable result. No step says "handle edge cases"; the edge cases are named tests (clamping, mixed types, empty filter result, key collision, single contributing source).

**Type consistency:** `rowSources` / `stackedTotal` are spelled the same in Task 1's server return, Task 4's fixtures and Task 5's reads. `sqlVisible(columns, rows, sourceIds, filters, sort)` keeps that argument order in every call and test. `sqlRowCap`, `sqlCompare`, `sqlSourceTints` are the names used by the tests and the `__test` exports. The DataTable props named in Task 4's Interfaces block are the ones Task 5 adds to.

**Review Focus:** item 1 → Task 3's `sqlRowCap` cases; item 2 → Task 4's `sqlCompare` cases; item 3 → Task 4's `emptied` case and the `setSqlResult` clearing check; item 4 → Task 5's `namedSource` case; item 5 → Task 5's `oneSourceMerged` case.

**One correction made after the first draft:** `DataTable` has a second caller (`SqlSourceAnswer`'s own per-source table) that passes no `t` and no sort props, so Task 4's version takes `t`, `onSort` and `onFilter` as *optional* and draws the plain table when they are absent. Without that the per-source tables throw on `tr(props.t('sql.filter'))` the moment `onFilter` is missing but `t` is, and every sql-page test that renders a card would fail for the wrong reason.

**Proportion:** six tasks for a page-level change, with test bodies but no implementation transcripts beyond the two algorithms a signature cannot pin (`sqlVisible`'s key mapping and the sort permutation in Task 1).
