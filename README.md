# dsh-db-mcp

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![npm](https://img.shields.io/npm/v/dsh-db-mcp.svg)](https://www.npmjs.com/package/dsh-db-mcp)
[![npm downloads per month](https://img.shields.io/npm/dm/dsh-db-mcp.svg?label=downloads%2Fmonth)](https://www.npmjs.com/package/dsh-db-mcp)
[![npm downloads in total](https://img.shields.io/npm/dt/dsh-db-mcp.svg?label=downloads%20total)](https://www.npmjs.com/package/dsh-db-mcp)

English | [中文](README.zh.md)

A [DSH](https://github.com/deepseek-ai/deepseek-harness) plugin that hands your
databases to the agent. Register a connection once, then just ask — the agent
queries it through MCP tools and answers in the conversation.

**The fastest path is the one you already walked:** import the connections DBeaver
already knows, saved passwords included, and skip typing anything.

## Four things you do not have to do

- **Do not retype connections.** The importer reads your DBeaver workspace
  (`data-sources.json`) and decrypts `credentials-config.json` with DBeaver's own
  key, so host, port, database, user **and the saved password** arrive together.
  Tick the boxes, click import, done. Existing endpoints are marked, so the same
  connection is never added twice.
- **Do not configure DSH.** The bundle inserts one Loader row. The plugin starts its
  own Python MCP server and registers the tools itself — no `dsh-mcp-client` row, no
  JSON to edit, no environment variable to export.
- **Do not prepare a Python environment.** No venv to create, no `pip install` to
  run by hand: the panel finds an interpreter, builds `.venv` and installs the driver
  packages from **Runtime → Install / repair dependencies**.
- **Do not start over when you come back.** The panel reopens on the tab you left, with
  the search box and a half-typed new source still filled — positions and drafts live in
  the browser, never passwords, and the rows of a result stay in memory instead of being
  written down.

## How it works, on one page

Left: what you do in the panel. Right: what happens in the conversation once a
source exists.

![The path from a DBeaver connection to an answer in chat](https://raw.githubusercontent.com/halcyon6669/dsh-db-mcp/main/asset/usage-guide.en.png)

## Screenshots

**The source list.** One health strip across the top reports the MCP service, the total
number of connections, how many are healthy, and offers a filter that jumps straight to
the ones that are not. Below it, a row per source: engine badge, the read-only /
writable switch (`DDL` appears once writes are on), the target, the banner the last
probe came back with, and the **identifier every tool call needs**, one click to copy. A
failed probe stays inline with its full error and a copy button. The tab strip above runs
from **New source** and **Import from DBeaver** through clients, runtime diagnostics,
tools and the audit log to SQL and share. The card at the
bottom says which sessions are limited to which sources. (The panel follows the UI
language; this capture is the Chinese one.)

![Data source list](https://raw.githubusercontent.com/halcyon6669/dsh-db-mcp/main/asset/source-list.png)

## One set of sources, every DSH you run

The registry lives in `~/.dsh/db-mcp/` (`datasources.json` + `secrets.json`, mode
`0600`), not inside a profile. So:

- **Install it in the desktop app, the web UI, or both** — they read the same file,
  so a source imported once shows up everywhere.
- **Run several DSH windows at the same time.** Each instance starts its own Python
  service; the first takes the HTTP port and the next ones step to the following
  free port automatically, so nothing refuses to start.
- **Upgrade or reinstall without redoing the setup.** Sources, groups, settings and
  the audit log survive; only the plugin code is replaced.

## The same server, for your other agents

The panel publishes the identical MCP server over streamable HTTP. The **Connect**
tab shows the address (`http://127.0.0.1:8765/dsh-db-mcp`) and writes the entry for
you with one click:

| Client | Written as |
| ------ | ---------- |
| VS Code / VS Code Insiders | HTTP entry in `mcp.json` |
| Cursor | HTTP entry in `~/.cursor/mcp.json` |
| Claude Code | HTTP entry in `~/.claude.json` |
| Claude Desktop | stdio entry in `claude_desktop_config.json` |
| Codex CLI | `[mcp_servers.dsh-db-mcp]` in `~/.codex/config.toml` |

Point JetBrains AI or anything else that speaks MCP at the same URL and it works
too. Data sources, the read-only flag, the DDL switch and the audit log are shared;
the tool list and the conversation-level limit stay inside DSH. [The safety
page](docs/safety.md#which-rules-follow-you-out-of-dsh) has the line-by-line
table; [clients.md](docs/clients.md) walks through the endpoint.

## Without DSH

A machine that has no DSH at all — only Cursor, Claude Code, Codex CLI — can use the
same sources through the bundled command line:

```sh
npm install -g dsh-db-mcp
dsh-db-mcp setup                       # finds Python, builds the venv, installs the drivers, leaves a desktop launcher
dsh-db-mcp ui                          # the panel, in a browser, on a loopback port
dsh-db-mcp client-config cursor        # writes ~/.cursor/mcp.json, keeps its other entries
```

Open the link `ui` prints, add or import a source there, press **Test** on it, then come
back for `client-config`. Sources are managed in the page — adding, importing, editing,
deleting, testing and every permission change — because that way the rules live in one
place; the commands that used to shadow those steps are gone, and the terminal answers
them like any other unknown word. What is left is `setup`, `ui`, `mcp`, `client-config` and
`help`, all driving the same `~/.dsh/db-mcp` files the panel does, so a machine can use
either or both and nothing needs converting. Passwords are typed into the page, never
onto a command line, and every widening of permission there asks for a word to be typed
back. `ui` is that same panel served from the package with no DSH behind it: it prints a
start link that lasts ten minutes, and the parts of the page that only make sense with a
DSH agent are absent from it and refused by the server.
[cli.md](docs/cli.md) is the full page, including where the launcher looks for the
package after an upgrade or an uninstall.

## Requirements

| | Needs |
| --- | --- |
| DSH | `>= 0.2.0-rc.2` (declared in `engines.dsh`) |
| Node.js | the runtime DSH itself ships (24.x). The plugin only uses `node:sqlite` — available from **22.5** — for the in-process SQLite probe; if it is missing, the Python driver covers SQLite and the panel says so |
| Python | **3.10 or newer** for the bundled server (`mcp`, `psycopg`, `oracledb` and `pydantic` all require 3.10+; tested on 3.13). The panel creates the venv; you only need an interpreter on `PATH` or set `pythonPath` in the plugin config |
| Database drivers | installed by the panel into that venv: `mcp`, `psycopg[binary]`, `py-opengauss`, `PyMySQL`, `oracledb`, `cryptography`. SQLite needs nothing extra |
| OS | Windows, macOS or Linux. Venv paths (`.venv/Scripts/python.exe` vs `.venv/bin/python`) and the DBeaver workspace location are detected per platform |

## Run

```sh
dsh plugin --profile desktop add dsh-db-mcp   # desktop app
dsh plugin --profile web add dsh-db-mcp       # web UI
```

`--profile` picks the profile to install into (`desktop` and `web` ship with DSH;
any other name is created on first use). Remove with
`dsh plugin --profile desktop remove dsh-db-mcp`.

Upgrading has its own traps — pnpm's metadata cache, its release cooldown, and
Windows holding the old files open. See [Updating from the app](docs/guide.md#updating-from-the-app);
if the app asks you to disable other configurations first, restart DSH and update
again (that releases the running app's hold on the bundle).

Then:

1. Sidebar → **Data sources**.
2. **Import from DBeaver** → tick the connections → **Import selected**.
3. Ask the agent something like *"which tables does my Chinook database have?"*

A connection whose password was never saved shows **no password**; open the source
once and type it — it goes to `secrets.json` and never comes back to the page.

Prefer to start from scratch? **New data source** takes one connection string
(`postgresql://user:pw@host:5432/db`, a JDBC URL, an Oracle TNS descriptor or a
`.db` path) and fills the form from it. A **Test** button next to **Save** logs in
for real before you commit the source.

## What the agent gets

| Tool | Purpose |
| ---- | ------- |
| `mcp__db__list_datasources` | registered sources: id, kind, target, read-only |
| `mcp__db__list_tables` | tables and views of a source, across every schema the account can read |
| `mcp__db__describe_table` | columns, types, nullability, primary key, plus indexes, comments and a size estimate |
| `mcp__db__sample_rows` | a few rows of a table |
| `mcp__db__execute_sql` | execute one statement — a query, or a write when that is allowed |
| `mcp__db__execute_sql_many` | the same statement on several sources at once: one answer per source, plus a merged table |
| `mcp__db__explain_query` | query plan |
| `mcp__db__get_ddl` | `CREATE TABLE` statement |
| `mcp__db__test_connection` | real login, `select 1`, server/user/schema |
| `mcp__db__session_scope` | limit this conversation to some sources, or lift the limit |

`datasource` is required as soon as more than one source is configured: there is no
default source any more, so a call that names none is refused and the agent asks you
which one to use. With exactly one source it can be omitted.
Queries mostly run **in the conversation**: the agent reads the catalog and your rows
there and answers there, and the panel is for managing connections. The one
page that runs a statement you wrote is the **SQL** tab, and it stays a page rather
than becoming a console: you tick the sources it may touch, the statement goes to one
route, and that route hands it to `execute_sql_many` — the same tool the agent calls.
So the write switches, the row caps and the audit log apply unchanged, and a statement
that changes data on more than one source is refused until you confirm you know those
sources share no transaction — because there is none: if one shard commits and another
refuses, the committed half stays, and the answer says `partial`.
The **Tools** tab can hide the ones you never use — fewer distractions,
smaller tool list in the model's context. The same tab picks how long text cells
are rendered into the model: `Auto` keeps a head/tail fragment of cells longer than
200 characters, `Full` returns them untouched. Rows are never discarded, only the
text the model sees is bounded.

## Safety

- **Read-only by default**, with three independent gates: a global write switch in the
  source list's header row, a per-source flag, and a separate DDL switch. All
  must be open before a statement may write.
- **A writable source may write to every schema its login can see.** The boundary is
  the database itself: a login that can write one schema can write any schema it was
  granted. Reads stay unrestricted. The guard runs in the Python server, so the panel,
  the agent and the HTTP endpoint all obey it.
- **DDL is opt-in.** `create`, `alter`, `drop`, `truncate`, `rename`, `grant` and
  `revoke` are refused unless the source's DDL switch is on; `insert`, `update` and
  `delete` are unaffected.
- **Passwords stay local, encrypted at rest — until you export them.** `secrets.json`
  holds an AES-256-GCM envelope per source, the key lives beside it in `secret.key`
  (mode `0600`), and the Python child receives a short environment allowlist rather
  than the whole DSH environment. No route returns a password *unless you ask for it*:
  **Export the list** on the *Share* page writes a datasource bundle whose entries
  carry their saved passwords in the clear, so that file has to be handled like a
  password. Nothing else asks — the flag is per request, never a default, and
  exporting is a button rather than a tool, so the agent cannot reach it.
- **Every tool call is audited** to `logs/audit.jsonl` — tool, source, duration, row
  count, SQL — a multi-source call names its `sources` list and reports the merged row
  count (or the sum, when every source reported one). Result rows are never logged.
- **One page runs your statement, and it obeys every gate above.** The **SQL** tab is
  the exception to "the panel builds the statements for you": you paste one statement,
  tick the sources it may run on, and the single route behind the page hands it to
  `execute_sql_many` — the tool the agent uses, with the same switches, row caps and
  audit. Nothing here is a second, looser SQL path. The structure browser only forwards
  `list_tables` and `describe_table`.

## Documentation

| Document | Contents |
| -------- | -------- |
| [CHANGELOG.md](CHANGELOG.md) | Every release and what it changed — one dated section per version, plus what is on `main` but not yet published |
| [docs/guide.md](docs/guide.md) | Panel walkthrough: install, connection strings, importing, groups, the structure browser, the nine tabs and sharing the data-source list |
| [docs/safety.md](docs/safety.md) | The three gates, the DDL switch, what still applies to an outside client, and what an exported list carries |
| [docs/clients.md](docs/clients.md) | The HTTP endpoint, wiring other clients, the tools list |
| [docs/cli.md](docs/cli.md) | The `dsh-db-mcp` command line — `setup`, `ui`, `mcp`, `client-config` — and the page `ui` opens, which is where sources are managed |
| [docs/runtime.md](docs/runtime.md) | Runtime directory, Python dependencies, Docker test databases, troubleshooting |
| [docs/reference.md](docs/reference.md) | HTTP routes, tool contracts, registry and settings files, plugin config |
| [docs/development.md](docs/development.md) | Repository layout, hot reload, test suites, release flow |
| [docs/design-notes.md](docs/design-notes.md) | The design notes (Chinese): current-state spec for the architecture, the data model, the three gates and the plugin config — and why each decision was made |
| [docs/architecture.drawio](docs/architecture.drawio) | Three-page map: file layout, call graph, runtime picture |

## License

Apache License 2.0 — see [LICENSE](LICENSE).
