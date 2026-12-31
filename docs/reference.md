# Reference

Wire-level details: HTTP routes, tool contracts, the files on disk, and the plugin
configuration. For usage see [guide.md](guide.md).

Everything below is served under `/plugins/db-mcp/api` on the DSH web origin. Reads
are `GET`; every mutation is `POST` (the same-origin check compares `Origin` with
`Host`). Responses are JSON with `cache-control: no-store`.

## HTTP routes

| Route | Purpose |
| ----- | ------- |
| `GET /health` | plugin version, Host facts, Python discovery, runtime paths, registry state, MCP status, settings. `GET /` answers the same body — the standalone page's own root |
| `GET /datasources` | registry, credentials projected away |
| `GET /schema?datasource=…&table=…[&schema=…]` | tables, or the columns of one table |
| `GET /groups` | declared groups plus every group label in use |
| `GET /dbeaver/scan` | DBeaver connections plus each workspace's ordered folders (`path`, `name`, `parent`, optional `description`); each connection carries its `folder` path or `null`; never includes passwords |
| `GET /mcp/status` | Python server phase, tool list, last error, stderr tail |
| `GET /http/status` | streamable-HTTP endpoint state: running, host, port, `url` (`http://host:port/dsh-db-mcp`), `sseUrl`, stderr tail |
| `POST /http/start` · `POST /http/stop` | start (optional `{ port }`) or stop the HTTP endpoint |
| `GET /clients` | the endpoint URL plus every supported outside client: config file, detected, configured, and the configured `transport` (`stdio` or `http`). `configured` means the entry points at *this* runtime — an entry that exists but names another directory comes back `configured: false, elsewhere: true` |
| `GET /tools` | every tool the Python server offers, with its `enabled` state and row-limit metadata, plus the current `limits`, `textPolicy`, `connection` limits and `connectionRules` (`[{ key, min, max, fallback }]`), so the panel can switch them |
| `POST /clients/configure` | write this server into one client's config (`{ client, transport? }`); `transport` is `stdio` (command/args/env, no endpoint needed) or `http` (shared endpoint, must be running). Omitting it keeps the old per-client default; writing one form replaces the other. `dryRun: true` returns the entry and writes nothing — not the client file, not the launcher, not `secret.key`, not the runtime directory. VS Code is written to the Copilot harness file (`$COPILOT_HOME/mcp-config.json`) with the portable entry shape (`type`, `tools`) |
| `GET /settings` · `POST /settings` | global write switch, audit switch, row limits, the long-text setting and the connection limits (`{ connection?: { connectTimeoutMs?, connectCooldownMs? } }`; a partial patch keeps the rest). A value the field cannot hold — a switch that is not `true`/`false`, a limit out of its range, a section that is not an object — is refused with `400 bad_setting` instead of being coerced or clamped; the unknown field names are listed in `error` and the stored value is left alone. The two connection limits are the exception: a value that is not a whole number inside its bounds falls back to that key's default, and the refusal names the field |
| `GET /scopes` · `POST /scopes` | per-conversation data-source limits (`{ session, datasources }`; an empty list lifts the limit). `GET` returns `{ sessions, archived }`, each row `{ session, ids, updatedAt, title }` — `title` is the conversation's folded title when the host can read it, else `null`; `archived` holds the limits parked by archiving |
| `POST /scopes/delete` · `POST /scopes/clear` | drop one conversation's limit (`{ session }`) or every limit at once; both return what they removed. Deleting also drops the parked copy, so unarchiving cannot resurrect it |
| `GET /audit?limit=N&offset=M&query=Q&outcome=ok\|failed&client=C` | one page of the tool-call audit log, newest first: `limit` (default 20, max 200), `offset` (lines to skip from the newest end of the matching set), `query` (case-insensitive substring over `tool`, `client`, `datasource`, `table`, `sql`, `error`, `code` and every `sources[]` entry — `%`, `_` and quotes are literal, and a blank query filters nothing), `outcome` (`ok` / `failed`; anything else means all), and `client` (exact recorded name). Answers `entries`, `total` (every parsable line, filters ignored), `matched` (lines passing every filter), `clients` (the sorted distinct callers among the lines matching `query` and `outcome`, at most 50 — the `client` filter is deliberately left out so the dropdown can still offer the other callers), `offset`, `limit`, `file` (the live path it read), `segments` (every file the answer actually read, oldest first: `{file, name, lines, bytes, mtime}`), `segmentsTruncated` (`true` when the 40-segment read cap cut the set short) and `rotated` (the name of the newest rotation, or `null` when nothing has rotated). Every retained segment is searched, oldest first, so `total`, `matched` and `query` cover the whole history rather than the live file alone |
| `GET /python/env` · `GET /python/status` | interpreter, venv path, installed driver versions |
| `POST /python/setup` | create the venv and install `server/requirements.txt` |
| `POST /reveal` | open the plugin's own folder in the file manager (`{ which }` is `docs` or `runtime`); any other name is refused with `400`, so it cannot be pointed at an arbitrary path |
| `POST /datasources/save` | create or update a source (`id` immutable); a second row for the same host + port + database + user is refused with `409`. Saving under an id that already exists **and** pointing it somewhere else is refused with `409 would_overwrite` unless the body carries `overwrite: true`; a rename, a new password or a flipped flag keeps the target and needs no flag. A source is complete once its structured fields say where to connect, so the panel's paste box is never a second required field |
| `POST /datasources/delete` | remove a source, its stored secret, and the files kept under its id (`catalog/`); the response lists what it removed under `forgotten` |
| `POST /datasources/test` | real login probe (accepts `id`, or an inline `kind` + `config` + `password`) |
| `POST /datasources/bulk` | `action: test \| readOnly \| group \| delete` over `ids`; `readOnly: false` also takes `allowDdl` |
| `POST /datasources/reorder` | rewrite the row order given `ids`; sources it does not name keep their place at the end. An id no source carries is refused with `400 unknown datasources: …` rather than silently skipped |
| `POST /datasources/export` · `POST /datasources/bundle/preview` · `POST /datasources/bundle/import` | the data-source file: `{ ids, plaintext?, passphrase? }` out, `{ bundle }` in. `plaintext: true` writes each saved password onto its own entry in the clear; without it the file carries the settings alone (a passphrase still seals them into a `vault` section for a caller that asks for one). `GET /datasources/export` is the same read with no body and no passwords |
| `POST /ui/start` | start the standalone page on its own port and return its address (`{ url, opened, reused }`); a second call reopens the same server rather than starting another. DSH only: standalone answers `404 dsh_only` |
| `POST /groups/save` · `POST /groups/delete` | create, rename (`from`) or delete a group |
| `POST /dbeaver/import` | copy selected DBeaver connections into the registry |
| `POST /dbeaver/rename` | change one scanned DBeaver connection's display name (`{ file, id, name }`, 1–64 characters after trimming) by writing its `data-sources.json`; only files under the configured DBeaver roots are accepted. Keeps the connection's DBeaver key, target, folder, credentials and formatting; importing it afterwards derives the registry identifier from the new name |
| `POST /mcp/start` · `POST /mcp/restart` | start or restart the Python MCP server |
| `GET /sql/catalog?datasources=a,b` | the table names the SQL page's completion draws from, taken out of the directory already on disk for those sources (`{ ok, sources }`): a source with nothing cached comes back as `missing` rather than as a list of zero tables, and one with more tables than the cap reports `truncated`. It reads `<dir>/catalog/<id>.json` and `<id>__<schema>.json` only — no connection is opened, so nothing is asked of a database while a reader types. An empty or over-16 `datasources` is `400` |
| `POST /sql` | run one written statement on the ticked sources (`{ sql, datasources?, group?, max_rows?, full_text?, merge?, order_by?, confirm_no_transaction? }`) — the route behind the SQL tab, and the only one the panel posts user-written SQL to; it forwards those eight keys and nothing else to `execute_sql_many`, whose answer is returned unwrapped; an empty `sql` is `400 sql is required` |
| `POST /mcp/call` | dev helper: call one MCP tool through the panel |
| `POST /reload` | dev helper: re-import `src/host.js` without restarting DSH. It is not in `src/host.js` — `index.js` registers it, and only a development install answers it |

### Which key names the row

Almost every route takes a body, and the key that says *which* row is acted on is
not the same word everywhere. This table is the whole list; a caller that guesses
`target` for a client gets `404`.

| Route | Key that names the row | Also |
| --- | --- | --- |
| `POST /datasources/save` · `/datasources/delete` | `id` | `save` also takes `overwrite: true` |
| `POST /datasources/test` | `id`, or `kind` + `config` + `password` for a draft | |
| `POST /datasources/bulk` · `/datasources/reorder` · `/dbeaver/import` | `ids` (array) | |
| `POST /groups/save` · `/groups/delete` | `name` | `save` takes `from` to rename |
| `POST /scopes` · `/scopes/delete` | `session` | |
| `POST /reveal` | `which` (`docs` or `runtime`) | |
| `POST /clients/configure` | `client` | plus `transport`, `dryRun` |
| `POST /mcp/call` | `tool` | plus `arguments` |

One name breaks the pattern on purpose: the session key is `session` rather than
`session_id` because a conversation id is the host's word, not a row id of ours.
The client and settings routes also use camel-case keys (`dryRun`, `takeOver`,
`allowWrite`), matching the names the host stores.

The reads are consistent: wherever a datasource is needed it is the query parameter
`?datasource=` — `GET /schema` — and a missing one is `400`, never a guess at the
default source.

### Standalone mode (`dsh-db-mcp ui`)

The same routes are served by `ui/server.mjs` when `dsh-db-mcp ui` runs the page
without DSH, on `127.0.0.1` and its own port. Three things differ, all of them on
purpose:

- **A session token is required on every route, reads included.** The page obtains it
  by trading the fragment ticket over `POST /ui/session` (`{ ticket }` →
  `{ ok, token }`), and sends it back in `x-db-mcp-token`. A request without it is
  `401` with `code: "bad_token"`; an expired or forged ticket is `403 bad_ticket`.
  The ticket is good for ten minutes from the moment the server starts and can be
  traded any number of times in that window — it is the clock that ends a start link,
  not a use count. Unlike the plugin's check, a request here must carry an `Origin`
  equal to the page's own origin for anything that is not `GET`/`HEAD` — a missing
  `Origin` is `403 bad_origin`, not a pass.
- **`Host` must match exactly.** Anything other than `127.0.0.1:<port>` is `421`.
- **The routes that exist only because DSH has agents answer `404` with
  `code: "dsh_only"`:** `GET`/`POST` on `/scopes`, `/scopes/delete`, `/scopes/clear`,
  `/http/start`, `/http/stop`, `/http/status` and `/ui/start`. `POST /clients/configure`
  refuses `transport: "http"` with `400 dsh_only` and treats the transport as `stdio`.
  `GET /health` reports `standalone: true` so one build of the page can draw both.

Everything else — sources, groups, the importer, the schema, the audit, the SQL page,
sharing the data-source list — is the same code answering the same shapes.

### The MCP HTTP endpoint

`POST /http/start` takes `{ port }` only. The host is fixed at `127.0.0.1` in
`startHttp` (`src/tools.js`), so the endpoint is unreachable from another machine and
cannot be widened through the panel or through `settings.json`.

It has no authentication. Every route above sits behind the same-origin check, but
the MCP endpoint does not: any process on this machine that can open a TCP socket to
the port can speak JSON-RPC to it and call every tool the Python server publishes,
`execute_sql` included. Treat loopback as the boundary.

What still applies is everything the Python server enforces on arrival: the read-only
flag, `allowDdl`, the row caps (`DB_MCP_MAX_ROWS`, `DB_MCP_MAX_ROWS_HARD`) and the
global write switch, which that process re-reads out of `settings.json` on every call.
What does **not** apply is the disabled-tool list: `disabledTools` is filtered in the
Host when it registers `mcp__db__*` with DSH, so it narrows the agent's tool list only
and an outside client still sees every tool. Stopping the endpoint (`POST /http/stop`)
or setting `httpEnabled: false` closes it without affecting the stdio path DSH itself
uses.

### Status codes

| Code | Meaning |
| ---- | ------- |
| 200 | success; bodies carry `ok: true` |
| 400 | validation error (`id must match …`, `oracle requires config.serviceName or config.sid`, `group name is required`, …) |
| 403 | `Origin` present and different from `Host` |
| 404 | unknown route, unknown datasource (`unknown datasources: …`), unknown group |
| 405 | method not GET/HEAD/POST |
| 409 | a source already uses this host + port + database + user; the body carries `existingId`. The same status with `code: "would_overwrite"` means the id is taken by a source pointing somewhere else — one `existingId`, two different problems, told apart by that code |
| 500 | unexpected failure, including a Host module that failed to load |
| 503 | not "try again in a moment": the Python server is not ready yet — including the window right after `/mcp/restart`, where the old child has stopped and the new one is still booting. The body carries `code: "restarting"`. A failure the server cannot recover from by waiting is still `500` |

## Tools

Names are prefixed at publication time: `mcp__db__list_datasources` and so on.
`datasource` is optional only while exactly one source is configured. There is no
default source: with several, a call that names none is refused with
`this call did not name a datasource, and N are configured`, and the hint lists the
ids, so the agent asks rather than guessing. An `isDefault` flag left in an older
registry is ignored.

`schema` works the same way one level down: a source can point at a whole server, where
the same table name exists in two schemas (`archive.customer` beside
`sales.customer`). The three tools that read one table — `describe_table`, `get_ddl`,
`sample_rows` — resolve it in this order: a named `schema` wins, then the source's
pinned schema, then the catalog when exactly one schema holds the name. More than one
and the call is refused with `customer is in 2 schemas, and this call did not name one:
archive (312 tables), sales (6 tables)` and a hint telling the agent to ask. The
refusal says how many tables each candidate holds, at the cost of one extra round trip,
because a bare list of names is a poor question: on the sample openGauss source the
seven candidates are `db4ai` (1), `dbe_perf` (177), `dbe_pldeveloper` (2), `gaussdb`
(520), `ops` (3), `public` (5) and `sales` (6), and the caller's own work sits in the
smallest of them. The count is a fact read off the catalog; the plugin does not label a
schema as "the engine's own", because on that very source `ops` holds the real
`ledger`, `shipment` and `tracking_event` tables. A catalog that cannot count falls
back to bare names. A source whose login sees a single schema still answers itself,
and `list_tables` still lists every schema it can read.

Row limits come from the server: `DB_MCP_MAX_ROWS` (default 200) per call, capped at
`DB_MCP_MAX_ROWS_HARD` (default 2000).

Every statement also has a deadline: `statementTimeoutMs` in `settings.json` (default 30000,
`0` disables it), which `DB_MCP_STATEMENT_TIMEOUT_MS` can pin for a whole deployment. The panel
edits it in seconds. It is set per engine — `statement_timeout` on PostgreSQL and
openGauss, `max_execution_time` on MySQL, `call_timeout` on Oracle, and a SQLite
progress handler. A statement that hits it comes back as
`{ ok: false, error: { code: "timeout", … } }`, and the hint says how to raise or
disable the limit. The same number also sets the budget the Host gives the tool call —
the limit plus fifteen seconds, or no budget at all when the limit is `0` — so the
engine's own timeout is what a caller sees rather than a cut-off call.

The four mechanisms are **not** equally strong, and the difference is worth knowing
before you rely on the number:

| Engine | Mechanism | What it actually bounds |
| ------ | --------- | ----------------------- |
| PostgreSQL / openGauss | `statement_timeout` | server-side execution, interrupted reliably |
| MySQL | `max_execution_time` | an optimizer limit on `SELECT` only — a statement that is merely *waiting* runs to completion (`select sleep(60)` returns a row; the same shape against a real table is stopped) |
| Oracle | `call_timeout` | the client's round trip; hitting it also drops the connection |
| SQLite | progress handler | the local VM loop |

So on MySQL the limit is **not** a wall-clock guarantee: it is not a clock, and it
does not cover waiting or non-`SELECT` statements.

openGauss deserves its own warning. `SHOW statement_timeout` answers the value that
was pushed — the session really carries it — but on a 5.0.0 build measured while
this was written, no statement was ever interrupted by it: `select pg_sleep(32)`
with the limit at 1.5 s ran the full 32 s, and a 900M-row `generate_series` count
ran to completion. The session variable alone is therefore not evidence that a long
statement will stop. The Host-side budget above is what bounds the call there, which
is why a limit of `0` — no budget — is worth understanding before using it on a
engine that does not enforce its own deadline: with no budget the call simply waits.

Connecting has a deadline of its own (`connectTimeoutMs`, 10 s by default, whole
seconds at the driver). It cannot be delegated to the driver on every engine, so the
connect runs on a thread the plugin stops waiting for. An attempt that outlives that
wait is counted rather than forgotten: each one closes the connection if its driver
eventually returns, and the counts appear on the diagnostics page as running /
cumulative.

Both limits are read from the `connection` section of `settings.json`. The defaults
and bounds live in one place, `server/connection-limits.json`: `connectTimeoutMs`
1000–120000 ms, `connectCooldownMs` 0–300000 ms. `GET /tools` reports them with the
rules the panel edits them by, and `POST /settings { connection: { … } }` persists
them. A value that is not a whole number inside its bounds falls back to the key's
default, and a `settings.json` with no `connection` section still honours the older
`catalog` section if one is left over. See [the files chapter](#files).

The cap and the retry pause are both **per datasource**:

- At most 8 attempts to one datasource may be unfinished at once. A further attempt to
  *that* source fails immediately with `对 <source> 有 N 个连接尝试仍未结束` and a hint to
  wait or restart the MCP server. Every other source is unaffected — a source that
  drops connections must not use up the budget of one that works.
- A timeout opens a **retry pause** on that source (`connectCooldownMs`, 15 s by
  default; 0 turns it off). Inside the window a new attempt returns the same failure
  at once — `the connection did not answer within 10s · N 秒后可重试` — and starts no
  thread. The window lapses by itself, and a successful connect clears it.
- The pause only gates **automatic** attempts: an agent tool call that has to reach the
  database. A person pressing Test in the panel is asking a question now, so
  `test_connection` with `manual: true` clears the window for that source first and
  really connects; if that attempt times out too, the window is armed again. The panel
  always sends the flag, an agent never needs to — and could not make it count if it
  did: the server honours it only in the stdio child the Host started
  (`DB_MCP_HOST_STDIO=1`), so the HTTP endpoint and any client-spawned entry ignore it,
  and the Host strips it from the agent's path before the call leaves. The published
  schema does not offer it either.

Reads additionally run on a server-side cursor
(psycopg named cursor, PyMySQL `SSCursor`) so a wide result set is not pulled into
memory before `max_rows` trims it; writes keep the ordinary cursor.

| Tool | Parameters | Returns |
| ---- | ---------- | ------- |
| `list_datasources` | — | `[{ id, name, kind, target, readOnly, group }]` — `group` is `""` for a source no group names |
| `list_tables` | `datasource?`, `schema?`, `limit?` | `{ datasource, tables: [{ schema, name, type }], schemas: [string], truncated, total }` — every schema the account can read is listed, the engine's own (`pg_catalog`, `dbe_perf`, `mysql`, …) included, so narrow with `schema` when browsing; `limit` defaults to 500 (capped by `DB_MCP_MAX_TABLES`) |
| `describe_table` | `table`, `datasource?`, `schema?` | `{ columns: [{ name, type, nullable, default, primaryKey, comment? }], primaryKey, indexes, comment, rowEstimate }` — no foreign-key or relation facts |
| `sample_rows` | `table`, `datasource?`, `limit=20`, `schema?` | `{ columns, rows, rowCount, truncated }`; `limit` defaults to the panel's `limits.sampleRows` |
| `execute_sql` | `sql`, `datasource?`, `max_rows?`, `full_text?` | `{ columns, rows, rowCount, truncated, elapsedMs }`, or `{ affectedRows }` for a write |
| `execute_sql_many` | `sql`, `datasources?`, `group?`, `max_rows?`, `full_text?`, `merge?`, `order_by?`, `confirm_no_transaction?` | `{ ok, sql, sources: [{ datasource: { id, name, kind, readOnly, target }, ok, columns, rows, rowCount, truncated, elapsedMs, affectedRows? } \| { datasource, ok: false, error: { code, message, hint? } }], failed, changed, partial, merged, mergeSkipped, elapsedMs }` — one statement on each named source, in parallel; every source answers for itself and one failure does not fail the call; `merged` is `{ columns, rows, rowSources, rowCount, stackedTotal, truncated, partial, order }` or `null`; see below |
| `explain_query` | `sql`, `datasource?` | `{ sql, plan }` (engine-specific text) |
| `get_ddl` | `table`, `datasource?`, `schema?` | `{ ddl, source: 'sqlite_master' \| 'columns' }` |
| `test_connection` | `datasource?` or `kind`+`config`+`password?`, `read_only?`, `manual?` | `{ ok, latencyMs, message, detail: { stage, server, database, user, schema } }` |
| `session_scope` | `datasources?`, `all?` | the limit saved for this conversation; `all: true` or an empty list lifts it |

`session_scope` is not an MCP tool: the Host registers it next to the nine bridged
ones (`test_connection`, `list_datasources`, `list_tables`, `describe_table`, `get_ddl`,
`sample_rows`, `execute_sql`, `execute_sql_many`, `explain_query`), so the model sees
ten tools and a conversation can narrow itself. While a
limit is saved for the calling conversation, `list_datasources` only returns the allowed
rows, a call that names another source fails with `user_error`, and a call that omits
`datasource` either picks the single allowed row or asks for one. `test_connection`
cannot be used with an inline `kind` + `config` while a limit is active, because that
would sidestep the check. Conversations without an entry — and entries with an empty
list — keep access to everything.

### Multi-source runs

`execute_sql_many` is `execute_sql` for a fan-out: one statement, one connection per
named source, all at once. The sources are named with `datasources` (ids from
`list_datasources`) or with `group` (that tool returns each source's `group`, `""` for
a source no group names), and a `datasources` list wins when both are sent. There is
no "all sources" mode: a call that names nothing is refused with `a multi-source run
must name its sources`, because the convenient default is the one that writes to a
database nobody meant to touch. A group no source carries is refused with the labels
that do exist, a declared but empty group is refused too, and repeated ids collapse to
one. The cap is 16 sources per call (`MAX_FANOUT`); past that it is a batch job
wearing a query's clothes. A call opens one connection per named source in a single
wave — `MAX_PARALLEL` is `MAX_FANOUT` — so a 16-source call is 16 sockets at once
rather than two rounds of eight. Splitting it into waves would add a second round to a
wide fan-out for no gain, and could push a legitimate call past the statement deadline,
which would make a slow statement arrive looking like a broken tool.

The statement is admitted once, before any connection opens, so a refusal costs no
sockets: one statement per call, exactly as `execute_sql`, with the same wording for
the refusal. A statement that only reads then runs with no further ceremony,
whatever the sources are. A statement that changes data is the interesting case. On
**one** named source it goes through that source's own gates in `execute_sql`'s
order — the global write switch, that source's `readOnly` flag, and `allowDdl` for
DDL — so a fan-out that names one source behaves exactly like the source's own tool.
Across **several** it is refused unless `confirm_no_transaction: true`: there is no
cross-database transaction, so one shard can commit what another refuses, and no
rollback reaches the half that landed. The flag is the caller's assertion rather
than a check — the server's own rule is only that a changing statement on more than
one source does not run without it, and it is ignored when it is not needed.

Then each source answers for itself, and a source that fails does not fail the call:
it comes back as `{ datasource, ok: false, error }` inside `sources[]` and its id is
listed in `failed[]`, while the shards that answered keep their rows. `ok` is false
only when nothing answered at all — then `mergeSkipped` is `no source answered` and
`error.message` joins every shard's message. A successful source card is
`{ datasource, ok, columns, rows, rowCount, truncated, elapsedMs }`, plus
`affectedRows` for a write. `changed` says whether the statement wrote, and the
top-level `partial` is true only for a half-applied write: `changed` and at least one
source failed.

`max_rows` caps each source's list, not the total — an unnamed call falls back to the
panel's `maxRows` setting and every value is bounded by the hard limit
(`DB_MCP_MAX_ROWS_HARD`, 2000) the way `execute_sql` is. That fallback is shared, not
this tool's own: it is the same `limits.maxRows` that `execute_sql` reads and that the
Tools page writes from its Context optimisation card's *Query rows* box. So the panel's
SQL page does not rely on it — it sends its own *rows per source* number on every call,
taken from the box under the statement (1 to 2000, default 2000). That is the page's own
cap, and having one is the point: a fan-out can be made cheap without changing the row
count the agent's other queries use. The merged table has its own cap of that same hard
limit, applied after stacking, and reports it as `merged.truncated`.

With `merge` on — the default, and `merge: false` leaves `merged` and `mergeSkipped`
both null because nothing was skipped, the caller said not to — `merged` is one table
from every source that answered: `{ columns, rows, rowSources, rowCount, stackedTotal,
truncated, partial, order }`. `columns` and `rows` keep the shape a single source's
answer has, and a row is never widened with a source field; `rowSources` is a parallel
list of source ids, one per row, in the same order — after any sort and after the cap —
so the same index names the source in both. `rowCount` is how many rows the table holds
and `stackedTotal` how many were stacked before the merged cap was applied, so the two
are equal unless `truncated` is true. Rows are stacked in source order and **never
deduplicated**: two shards of one schema legitimately hold different rows, and a merge
that dropped them would answer a different question. Only sources whose column lists
agree are stacked, compared by position and case-insensitively (`Amount` and `amount`
are one schema with different handwriting, a second column that means something else is
drift); drift yields no table and a `mergeSkipped` naming both sides. A statement that
changes data returns counts rather than rows, so `mergeSkipped` says `a statement that
changes data returns no rows to merge` instead of leaving the silence to be inferred.

`order_by` sorts the merged table and only the merged table: a list of column names,
`"col"` ascending and `"-col"` descending, matched case-insensitively, with NULLs
last in both directions. A name the merged table does not hold is a `user_error`
listing the ones it does. `merged.order` echoes the keys actually applied, and
`merged.partial` is the table's own flag, deliberately wider than the top-level one:
it means *this is not the whole answer* — some source failed, one source's list was cut
at `max_rows`, or the merged table itself hit its own cap. The SQL page never sends
`order_by`: it sorts and filters in the browser over the rows it already holds, by
clicking a column header or typing one word into the search box above the table (it
looks in every cell of every row), so neither costs a second query. The parameter stays
on the tool for callers that want the server to do it.

One thing this is not: **a distributed query.** Each statement runs independently on
its shard, so a `limit` written inside the SQL applies per shard, not to the merged
result, and `count(*)` comes back as one count per shard which the caller has to add
up. The merge is a concatenation done after the fact, not a coordinator's plan; when
the question needs one total, aggregate outside the fan-out or ask the shards and sum
them yourself.

Failures come back as `{ ok: false, error: { code, message, hint? } }` with

| Code | Meaning |
| ---- | ------- |
| `user_error` | the request is wrong: unknown datasource, refused write, bad table name, a DDL statement on a source that has not opted in |
| `db_error` | the engine refused or failed: authentication, syntax |
| `timeout` | the statement ran past `DB_MCP_STATEMENT_TIMEOUT_MS` and was stopped |
| `infra_error` | the plugin could not get that far: interpreter missing, venv broken |

`message` stays English on purpose: the same string is read by the agent, which has
no locale, and a translated sentence there would be worse than an accurate one. The
panel is the part that has a language — it translates `code` itself and keeps the
English `message` in parentheses, so the person pasting a report still has the exact
string the driver produced. A code the installed page has never heard of falls back to
`message` rather than showing the code, which is what keeps an old page working against
a newer server.

## Files

All under `$DSH_HOME/db-mcp` (override with the `runtimeDir` option), mode `0600`,
written atomically via a temporary file plus rename. On POSIX the files and the
temporary files are set to `0600`; on Windows they rely on the user directory's
default access control, which is why the runtime directory should stay under the
user's own profile. `secret.key` is created once and never rewritten by the Host.

`datasources.json`

```json
{
  "schemaVersion": 2,
  "updatedAt": "2026-11-07T09:00:00.000Z",
  "groups": ["docker"],
  "datasources": [
    {
      "id": "pg-demo",
      "name": "PostgreSQL demo",
      "kind": "postgres",
      "group": "docker",
      "config": { "host": "127.0.0.1", "port": 5432, "database": "demo", "user": "demo", "schema": "public" },
      "readOnly": false,
      "allowDdl": false,
      "tags": [],
      "createdAt": "…",
      "updatedAt": "…",
      "lastProbe": { "ok": true, "message": "PostgreSQL 15.19 · demo@demo · select version() ok", "latencyMs": 140, "at": "…" }
    }
  ]
}
```

A writable source may write to every schema its login can see — there is no
per-schema allow list. The remaining per-source choice is `allowDdl` (below).

A registry from the earlier builds carries `schemas: { mode, names }` or a
`writableSchemas` list. The Host drops both keys once, on mount: neither is read
any more, so nothing is carried over.

`secrets.json` holds `{ "schemaVersion": 1, "secrets": { "<id>": { "password": "v1.…" } } }`
and is read only by the Host and its Python child. It is never sent to the page, with
one exception: a datasource bundle exported with `plaintext: true` — the *Share* tab's
**Export the list** — writes each saved password onto its entry in the clear, so that
file is a password and has to be handled as one. See [safety.md](safety.md#exporting-the-list).

Each password is an AES-256-GCM envelope:

```
v1.<iv base64url>.<tag base64url>.<ciphertext base64url>
```

The key lives next to it in `secret.key` (32 random bytes, base64url, mode `0600`),
created on first use and never rotated by the plugin. The data source `id` is the
additional authenticated data, so an envelope moved to another source fails to
decrypt instead of quietly returning the wrong password. A plaintext value left by
an older build still opens, and the next write replaces it with an envelope.

What this protects: a copy of `secrets.json` on its own — a backup, a sync folder,
a file pasted into an issue — no longer carries any password. What it does not:
anything that can read both files as your user can still decrypt them. Delete
`secret.key` to make every stored password unreadable at once; the panel then asks
for them again instead of reporting a bogus authentication failure.

A stored password belongs to one connection, not to one row id. Pointing a source at
another engine, host, port, database or user makes the stored password inapplicable,
so `POST /datasources/save` deletes it and answers with `secret: { cleared: true,
moved: true, needsPassword: true }`; the panel then says it has cleared the password
and asks for it again. A password typed into the same save is the one that gets
stored, and `POST /datasources/test` uses a typed password in preference to the
stored one — including for a draft whose `id` still names the saved row but whose
target no longer matches it. Renaming a source or flipping `readOnly`/`allowDdl` is
not a target change and keeps the secret. DBeaver import and share-bundle import do
not rewrite a connection, so neither can carry a password across one.

The two permissions follow the same rule, and the same save answers for them:
`readOnly` and `allowDdl` were decisions about one connection, so a target change —
**including a different user** — forces both back to `readOnly: true` and
`allowDdl: false` in the registry regardless of what the request asked for. The body
then carries `permissions: { reset: true, readOnly: true, allowDdl: false,
droppedWrite, droppedDdl }`, where the two `dropped*` flags say whether anything was
actually taken away, so a caller can distinguish "nothing to withdraw" from
"withdrawn". A brand-new source is not a move, and a rename or a password-only save
is not one either.

`settings.json` holds `{ "allowWrite": false, "auditLog": true, "auditRetentionSegments": 0, "httpEnabled": true, "httpPort": 8765, "disabledTools": [], "textPolicy": "auto", "statementTimeoutMs": 30000, "connection": { "connectTimeoutMs": 10000, "connectCooldownMs": 15000 }, "updatedAt": "…" }`.
Those are the fields this release writes, not the only ones the file may hold: saving one of
them preserves any other key it finds — a knob a newer version added, or something typed in by
hand — and the same is true inside `limits`, `connection` and `catalog`. A missing or corrupt file has
nothing to preserve, so it is rewritten from these defaults. A file saved with a UTF-8
byte-order mark — what PowerShell 5.1 and several editors write without asking — is read as
its text, because a BOM that made every setting silently unreadable would be worse than none.
`limits` holds `{ "sampleRows": 20, "maxRows": 200 }`: the row counts handed to `sample_rows`
and `execute_sql` when the model does not name one — each tool reads its own number, so the
sample box controls samples and the query box controls queries. A value out of range is refused with
`400 bad_setting` rather than clamped, so a limit that is stored is a limit that will be used.
The Host injects them into the agent's calls, and the Python server re-reads the same
two numbers out of this file as its own default, so an outside client that names no limit gets
the panel's number too.
`connection` holds `{ "connectTimeoutMs": 10000, "connectCooldownMs": 15000 }`: how long a
driver waits for a server that accepts and never answers, and how long a failed source is
left alone before it is tried again (`0` turns the pause off). The defaults and bounds live in
one place, `server/connection-limits.json` — `connectTimeoutMs` 1000–120000 and
`connectCooldownMs` 0–300000. `GET /tools` reports the current values as `connection` with
the rules as `connectionRules` (`[{ key, min, max, fallback }]`), and
`POST /settings { connection: { … } }` persists them; a partial patch keeps the other key.
A value that is not a whole number inside its bounds falls back to that key's default, and
the refusal names the field. A `settings.json` with no `connection` section still honours an
older `catalog` section if one is left over. The panel edits the two numbers on the Tools
page, in the *Context optimisation* card beside the row limits, the long-text setting, the
statement deadline and the audit retention. See [the tools chapter](#tools) for what the two
limits do.
`textPolicy` is `auto` (default) or `full`: how a cell longer than 200 characters is
rendered into the model context. `auto` keeps the first and last 50 characters around a
`…(N chars)…` marker, `full` returns the value untouched, and blob cells are compressed to a
size tag either way. The marker is English like every other string the Python server emits:
it has no locale service to ask, and a reader that is a model does not need one. The policy
is applied when the result is rendered, so the rows themselves are never truncated.
`POST /settings` refuses a value that is neither; a hand-edited file with an unknown value is
read as `auto`. The Python server re-reads it out of this file on every
call, so changing it applies to the next statement without a restart.
`statementTimeoutMs` is the deadline for one statement, in milliseconds: `30000` by default and
`0` for no limit. It is the same number `DB_MCP_STATEMENT_TIMEOUT_MS` sets, exposed where a user
of the panel can actually reach it — the variable belongs to the environment of the Python child,
which a panel user cannot change and which an outside client's process may never have. The file is
read on every call, so a change applies to the next statement. An exported
`DB_MCP_STATEMENT_TIMEOUT_MS` still wins, because that is how an operator pins the limit for a
whole deployment, exactly as `DB_MCP_TEXT_POLICY` wins over `textPolicy`. `POST /settings` refuses
a value outside 0–86400000 with `400 bad_setting`, and a number sent as a float is refused rather
than truncated, so `5.9` cannot quietly become five. The number also sets the budget the
**Host** gives the tool call itself: that budget is the limit plus fifteen seconds, so the engine
can report its own timeout before DSH cuts the call off — and a limit of `0` means no budget at
all, which is the only way a statement can run as long as the database allows. See
[the tools chapter](#tools) for what each engine actually bounds.
`disabledTools` lists tool names without the `mcp__db__` prefix (for example `["get_ddl"]`):
those are left out of the agent's registry, while the Python server keeps serving them over
stdio and HTTP.
Saving a new list publishes it by restarting the tool bridge, and the save returns before
that restart finishes — the registry is stale for the few seconds it takes (roughly 4s on
this machine, of which ~700ms is the Python server coming back up). A tool disabled in that
window is still callable, and one just re-enabled stays hidden. This is deliberate: the
write is fire-and-forget (`void bridge.restart().catch(() => {})` next to the settings save)
because the alternative is every settings save blocking on a multi-second restart, and the
panel would look hung. The visible consequence is that "Restart MCP" is still the honest way
to be sure a tool list took effect now.
`allowWrite` counts only when it is exactly `true`; `httpEnabled` defaults to `true`, and
`httpPort` must fall between 1024 and 65535 (the server moves to the next free port when
Windows refuses the requested one, and the panel shows the port actually in use).
A boolean field sent as something other than `true`/`false` is not read as `false`: the
value already stored is kept and the request is refused with `400 bad_setting`, so a typo
cannot silently turn the write switch off.

`auditRetentionSegments` is how many rotated segments are kept, counted rather than
timed: `0` (the default) keeps every one of them, and `1`–`200` keeps only the newest
that many, deleting the oldest past that — at the next rotation, and immediately when
this setting is saved. A value outside that range is refused with `400 bad_setting`.
The live `audit.jsonl` is never deleted: it is the record being written, not history.

`sessions.json` holds the conversation limits:

```json
{
  "schemaVersion": 1,
  "sessions": { "session-617a10ed-…": { "ids": ["pg-demo", "oracle-demo"], "updatedAt": "…" } }
}
```

A conversation missing from that map, or listed with an empty `ids`, may use every
data source.

Two files belong to the command line and are ignored by the plugin:

`install.json` records where `dsh-db-mcp` found the package when `setup` or
`client-config` last ran, and which of the three install shapes it was:

```json
{
  "packageRoot": "C:\\Users\\you\\AppData\\Roaming\\npm\\node_modules\\dsh-db-mcp",
  "mode": "global",
  "version": "1.0.0",
  "platform": "win32",
  "architecture": "x64",
  "node": "v22.19.0",
  "updatedAt": "…"
}
```

`packageRoot` is a directory by design: no version number and no `npx` hash, so an
in-place upgrade keeps it valid. `mode` is `global`, `project` or `source`, and it
decides whether that path is the answer — a global install is resolved against the
*running* node instead, because `nvm use` moves it (see
[cli.md](cli.md#where-the-launcher-looks)). `mcp` never rewrites this file. The rest is
provenance for the person reading it.

`dsh-db-mcp-launcher.mjs` is the script a client entry starts. It is generated from
`launcherScript()` in `src/host.js`, resolves the package on every start (see
[cli.md](cli.md#where-the-launcher-looks)) and hands over to `src/cli.js mcp`. It can be
regenerated at any time by running `client-config` again, and it holds no secret.

### Health files

A cache write that fails never fails the metadata read that triggered it, so the
failure is recorded rather than swallowed: `catalog-health.json` in the
runtime directory holds a cumulative failure count plus the time and a scrubbed
reason of the latest one (connection strings and `password=` values are
redacted, and the text is cut short). `health()` returns it as `catalog` and
the Runtime diagnostics page shows it; a later successful write clears the
latest failure but keeps the count.

Scrubbing covers the shapes a driver actually quotes, not just URLs: an
`user:password@` URL, `password=` / `token=` / `secret=` values, the Oracle
descriptor form `(HOST=…)(PORT=…)(SERVICE_NAME=…)` and the `user=` / `dsn=`
pairs, a bare `host:port[/service]`, and the same address written as an IPv4
literal. A clock time such as `12:30` is deliberately left alone, so the message
still reads like the error it came from.

This is best-effort, not a guarantee. It is a set of patterns matched against
text nobody controls, so a driver that invents a new way to spell an address
gets past it — and two shapes are knowingly not handled: an IP address with no
port (`10.20.30.40` on its own) and a free-form host name with no port. Treat
`catalog-health.json` as a file that may contain a host name, the same way the
audit log is treated as sensitive.

`connect-health.json` sits next to it and holds nothing but counters and the ids of
attempts still running — how many connect attempts have been abandoned since the
server started, and for each unfinished one its id, start time, deadline, the pid
that recorded it and the datasource it was trying to reach. The datasource is an id
from your own registry, not a host name, and there is no user and no password in
the file, so unlike the catalog trail it is safe to show. `health()` returns it as
`connects`, and the diagnostics page reads it as *Stalled connects*.

Several processes can write it — the stdio server, the HTTP endpoint and any
outside client that starts its own — so every mutation takes a lock file beside it
and replaces the document atomically; a reader therefore never sees a
half-written one, and two writers never lose each other's update. An entry is
dropped when the process that recorded it is gone, or when it is longer than five
minutes old. Both signals are needed: without the first, an attempt that outlived
an MCP restart would never clear itself and the page would warn forever; without
the second, a pid the system has since reused would keep a dead entry alive.

### The panel pages

Nine tabs: **Data sources** (the list), **Add**, **Import**, **Clients**, **Runtime**,
**Tools**, **Audit**, **SQL** and **Share**. Only the **SQL** tab takes a statement of
your own — [Multi-source runs](#multi-source-runs) is its contract. The **Tools** tab
edits the per-result settings and the two connection numbers, and lists the tools the
server publishes with a switch each. The relation graph and trace pages are gone, with
their tools and routes; **Share** is about the data-source list only.

### Sharing the data-source list between machines

The Share page moves the registry itself: the file's `kind` is
`dsh-db-mcp/datasources`, and its fingerprint covers endpoints and accounts
rather than edge endpoints. The whole thing lives in `src/host.js` and calls
nothing.

- `datasourceBundleFingerprint(sources)` is the SHA-1, first 12 hex characters, of
  each source's `sourceIdentity` (kind + endpoint + account) sorted and joined. It
  is a hint about whether two files describe the same list, never an identity.
- `buildDatasourceBundle(profiles, secrets, opened, passphrase, plaintext)` writes
  one entry per source through `publicProfile`, so a profile is never dumped
  wholesale. `plaintext` puts each saved password on its own entry; otherwise a
  passphrase seals them into a `vault` section whose AAD is the kind plus the
  fingerprint, so editing the source list of a sealed file breaks the vault
  instead of moving a password to another endpoint. The two are mutually
  exclusive: a plaintext export carries no vault, because a file that is both
  encrypted and readable says nothing about what it protects.
- `parseDatasourceBundle(payload, passphrase)` accepts the raw JSON and the older
  `{ ok, bundle }` wrapper, refuses a file whose `kind` names something else, an
  empty `sources` list, more than `MAX_SOURCES`, and any entry `normalizeInput`
  rejects. It reads a plaintext `password` off an entry exactly where it reads a
  vault's contents, so preview and import see one shape either way. A `vault`
  with no passphrase answers `passphrase_required`; one that does not open
  answers `passphrase_rejected`. The plan's `fingerprintMatches` compares the
  file's own fingerprint with the one recomputed from its sources.
- `planDatasourceBundle(sources, registry)` decides add / update / unchanged by
  **identity, not id**: the received id belongs to the sender's registry, so a
  match keeps the local id and compares `name`, `readOnly`, `allowDdl`, `group`,
  `tags` and the public config. `readOnly` and `allowDdl` are compared against
  what a missing field already means, so an old registry does not report a change
  nobody made. A source the registry does not hold gets its id from the file when
  it matches `ID_PATTERN`, otherwise from a slug of its name, with `-2`, `-3`…
  appended while it collides.
- `importDatasourceBundleUnlocked(payload)` refuses a bundle whose fingerprint
  moved since the preview (`409`), applies the plan under the registry lock, and
  writes a password the file carried through `writeSecrets`, so it lands sealed.
  A password this machine already holds is kept unless the endpoint moved — the
  old one belonged to the old endpoint. A source that previews as *unchanged* is
  still offered its password, because "unchanged" is about settings: a machine
  that copied `datasources.json` but lost `secrets.json` previews everything as
  unchanged and the file is the only thing that still knows. An update keeps the
  local `createdAt` and `lastProbe`, which an export does not carry.

### The panel remembers where it was

The panel is mounted fresh every time it is opened, so it keeps its position in
the browser rather than in React state: one `localStorage` key,
`dsh-db-mcp:panel`, holds a single JSON object with the active tab, the search
text, the filter chip, the folded groups, and a
half-typed *new data source* form. Reopening the page therefore lands on the tab
it was left on with the boxes still filled, and a draft that was never saved
comes back as it was typed.

Two rules keep that memory safe. A value is only a suggestion — a tab that no
longer exists falls back to the list — and nothing secret is ever written: a
draft is stored with its `password` blanked, and a pasted connection string is
stored only when it carries no password. Storage access is wrapped, so private
mode or a frame that refuses `localStorage` simply loses the memory instead of
breaking the page. Saving the new source clears its remembered draft.

`logs/audit.jsonl` — one JSON object per tool call; at 512 KiB the live file is renamed
to the next free `audit.<k>.jsonl`, so `audit.1.jsonl` is the first rotation ever and each
later one takes a higher number:

```json
{"at":"2026-11-08T06:20:28.000Z","tool":"mcp__db__execute_sql","datasource":"pg-demo","ok":true,"ms":41,"rows":3,"sql":"select id, name from customers order by id","client":"dsh-agent"}
```

A multi-source call (`mcp__db__execute_sql_many`) writes the same line with `sources`
— the list of ids it named — in place of the single `datasource`, and `rows` carries
the merged count (the sum, when every source reported one).

The Audit page reads **every retained segment**, oldest first: `total`,
`matched` and the search all cover the whole history, not just `audit.jsonl`. The set is
bounded rather than unbounded — a read stops at 40 segments (about 97 days at the measured
967 calls a day), and the card says so through `segmentsTruncated` instead of quietly
showing less. `auditRetentionSegments` decides how many segments are kept on disk.

The writer is the Python process that ran the call. `DB_MCP_AUDIT=1` in the child's
environment marks it as the one owning the file: the Host sets it for its HTTP child, and
the stdio entry the panel prints carries it too, so a client that spawns that entry itself
writes its own lines rather than leaving none. The Host's own stdio child is started
without the variable and has its calls recorded by the Host, so a call never produces two
lines. `auditLog: false` in `settings.json` stops the Python writer too — it re-reads the
file on every call, so no restart is needed.

`ok` is `false` when the call raised *and* when it returned `{"ok": false, "error": {...}}`
as data — a refused write comes back the second way, with the MCP envelope's own `isError`
still `false`, so a reader that only looked at the envelope would file a refusal as a
success. Both writers lift `code` and `error` out of that payload, and out of a raised
error too when it carries a `code`, so a line says why a call did not run and not merely
that it did. The value is whatever the failure named: for example `not_running`,
`timeout` and `mcp_error` when the MCP server itself could not answer, `db_error` and
`needs_schema` from the server, and `user_error` for a call a conversation limit refused
(below). It is not a closed set — a line carries the code it was given, and anything that
is not a non-blank string is dropped rather than written. A call refused by a conversation
limit is recorded the same way: `code` is `user_error` and `error` is the sentence the
model read, which is the only trace that the refusal happened at all.

The statement is recorded as it was written, literals included, cut to 2000 characters.
That is deliberate: a line has to be enough to reconstruct the call, and the values in a
predicate are often the part someone goes looking for afterwards. **Treat the audit file
as a sensitive file:** whatever a caller typed reaches it. Result rows, bound values and
passwords are never written.

`client` says who made the call. The Host stamps `dsh-agent` for the stdio child it
drives on the agent's behalf, and `panel` for the calls the panel's own probe route
makes. A call that arrives over HTTP or through a client-spawned stdio process is stamped
by that Python child from the `clientInfo` the MCP client sent when it connected —
`"Cursor 0.44.0"`, `"probe-client 9.9.9"` — so a shared endpoint can be told apart from
the agent. A client that sends no name is recorded as `unnamed client`; a line written
outside any request (a direct call from a script) simply has no `client` key.

### Data source fields

| Kind | `config` keys |
| ---- | ------------- |
| `sqlite` | `file` (absolute path), `readOnlyOpen?`, `busyTimeoutMs?` |
| `postgres` | `host`, `port` (5432), `database`, `user`, `schema?`, `sslMode?` |
| `gauss` | same as `postgres`, plus `hosts: [{ host, port }]` for an openGauss cluster; `host` may also be `h1:1,h2:2` |
| `mysql` | `host`, `port` (3306), `database`, `user`, `charset?`, `sslMode?` |
| `oracle` | `host`, `port` (1521), `serviceName` **or** `sid`, `user`, `schema?` |

`id` must match `^[a-z0-9][a-z0-9-]{0,31}$` and never changes; `name` ≤ 64
characters; `group` ≤ 48.

### `sslMode`

Unset keeps the driver's own default (psycopg `prefer`, PyMySQL negotiates TLS
whenever the server offers it), so a source saved before the field existed behaves
as it did. The two engines spell the levels differently; the plugin accepts either
spelling on either engine and maps it:

| Value | PostgreSQL (`psycopg`) | MySQL (`PyMySQL`) |
| ----- | ---------------------- | ----------------- |
| `disable` | no TLS | no TLS — the driver is told `ssl_disabled` |
| `allow` / `preferred` | try plaintext first | no TLS — PyMySQL has no opportunistic mode |
| `prefer` | try TLS first (default) | driver default — TLS when the server offers it |
| `require` / `required` | TLS, no certificate check | TLS, no certificate check |
| `verify-ca` / `verify_ca` | TLS, chain checked | TLS, chain checked |
| `verify-full` / `verify_identity` | TLS, chain and hostname checked | TLS, chain and hostname checked |

MySQL needed a correction here: PyMySQL 2.x already negotiates TLS on its own, so
`disable` cannot be expressed by *omitting* the argument — it has to pass
`ssl_disabled=True`, which is what the plugin does now. Before that fix a source
marked `disable` was still encrypted whenever the server supported it.

An unrecognised value is ignored rather than failing the connection, so a typo
cannot turn a working source into a broken one — it just leaves the default in
place. openGauss always skips certificate verification (see
[safety.md](safety.md#tls)), because the driver's TLS hook is shimmed.

The verifying levels need a certificate the client trusts, and there is no config
key for one: libpq looks for `root.crt` in `%APPDATA%\postgresql` (Windows) or
`~/.postgresql` (elsewhere), and PyMySQL uses the system trust store. Without that
file `verify-ca` and `verify-full` fail with *root certificate file … does not
exist or is not readable* rather than quietly connecting unverified — which is the
right failure, but it means a self-signed server cannot be verified through this
plugin yet. `verify-full` additionally compares the certificate's name against the
`host` you configured, so `127.0.0.1` fails against a certificate issued for the
container name; `verify-ca` is the level to use when the address is an IP.

The DBeaver importer carries `sslMode` across, and refuses a connection that needs
an SSH tunnel or a proxy: DBeaver stores the *tunnel's* local end in the connection
fields, so importing one would produce a source pointing at `localhost`. Those
entries show up in the import list with the reason instead of a checkbox.

### The DDL switch

Reads are never restricted by schema, and neither are writes on a source that is
not read-only — a writable source may write to every schema its login can see. The
only per-source choice left is whether it may change the shape of the database.

```json
"readOnly": false,
"allowDdl": false
```

| Field | Meaning |
| ----- | ------- |
| `allowDdl` | `true` lets this source run `create`, `alter`, `drop`, `truncate`, `rename`, `grant` and `revoke`; absent or `false` refuses them |

`allowDdl` is stored on the source and defaults to off, so a registry written before
the field existed does not start accepting `drop table` on the next load. A save
that omits the field keeps the stored value rather than revoking it, so a caller
that does not know about the switch cannot silently turn it off.

The guard runs in the Python child (`server/writes.py` and `engines.ensure_readable`),
so the agent, the HTTP endpoint and the panel all hit it:

- One statement per call. `select 1; drop table t` is refused as a batch before
  anything reaches the engine — the old guard looked only at the first keyword, so
  it let that through. Semicolons inside quotes do not count, and a trailing
  semicolon is still one statement.
- Every statement is classified on its own. A leading `--` or `/* */` comment does
  not hide what follows.
- Reads (`select`, `values`, `table`, `show`, `describe`, `explain`, …) always pass.
  `explain` plans rather than runs, so it passes even over a write; `explain
  analyze` runs the statement, so the inner statement decides.
- `insert`, `update` and `delete` pass on a writable source. A CTE counts as a
  write when its body changes rows: `with gone as (delete … returning *) select …
  from gone` is committed, not rolled back as a read.
- `set` and `pragma` are no longer blanket reads. Only a short per-engine list is
  allowed on a read-only source (`set search_path`, `set names`, the reporting
  `pragma table_info`/`index_list`/…); anything else is treated as a change.
- A statement that changes the shape of the database is refused unless the source
  has `allowDdl: true`; `truncate` counts as DDL — it keeps the table but empties
  it.

This is a guard, not a grant. It keeps the agent from changing a schema it was not
given permission to change; the real boundary stays in the database. A login that
can write `hr.employees` can still do it over any other client, so a source that
needs less should also get a narrower `GRANT`.

The panel shows the same switch on the row, beside the writable one, and in the
edit form's *More settings*.

## Plugin configuration

The bundle row in the profile accepts these options (all optional):

| Key | Default | Meaning |
| --- | ------- | ------- |
| `pythonPath` | auto | interpreter to use ahead of the venv and `PATH` |
| `runtimeDir` | `$DSH_HOME/db-mcp` | where the registry, secrets, settings and logs live |
| `probeTimeoutMs` | `10000` | per-probe timeout for *Test* |
| `mcpServerName` | `db` | prefix after `mcp__` when publishing tools |
| `debug` | `false` | log Host activity to the DSH console |

The Python side reads `DB_MCP_RUNTIME`, `DB_MCP_AUDIT`, `DB_MCP_MAX_ROWS`,
`DB_MCP_MAX_ROWS_HARD` and `DB_MCP_STATEMENT_TIMEOUT_MS`. For the write switch,
`settings.json` is the authority and the Python child re-reads it on every call, so
the panel's switch needs no restart: `DB_MCP_ALLOW_WRITE=0` forces read-only, and
`DB_MCP_ALLOW_WRITE=1` is only a fallback when the file is missing or has no `allowWrite`
field; a corrupt file is treated as no permission. `DB_MCP_TEXT_POLICY` still overrides
the file. The Host sets `DB_MCP_RUNTIME` for both children, `DB_MCP_AUDIT=1` for
the HTTP child and for the stdio entry the panel prints (the only owners of a log for
calls that never come back through the Host), and leaves it unset for its own stdio
child. `DB_MCP_STATEMENT_TIMEOUT_MS` is read by the Python child itself, so setting it
in the environment before DSH starts is enough — it does not have to be a bundle option. It is
also the one place where a variable **overrides** the panel: `statementTimeoutMs` in
`settings.json` is the normal way to set the limit, and the variable wins over it so an
operator can pin a deployment. Leaving it unset lets the file decide.

## Runtime requirements

- DSH `>=0.2.0-rc.2`, declared as `engines.dsh` in `package.json` so the market can
  show the host requirement and refuse an incompatible install.
- Node 22.5+ on the Host for the in-process SQLite probe (`node:sqlite`). DSH ships
  24.x; if the module is missing the probe falls back to the Python driver and the
  panel reports it instead of failing.
- A Python 3.10+ interpreter for the MCP server, with the packages from
  `server/requirements.txt`. 3.10 is the floor set by `mcp`, `psycopg`, `oracledb`
  and `pydantic`; the panel's one-click install builds the venv for you.
  `mcp` must stay on 1.x — 2.x renamed `FastMCP`. `cryptography` opens the stored
  password envelopes; without it every source reports `infra_error` instead of
  connecting.
- Windows, macOS or Linux. The venv layout (`Scripts/python.exe` vs `bin/python`)
  and the DBeaver workspace path are resolved per platform.
