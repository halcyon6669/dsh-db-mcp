English | [中文](cli.zh.md)

# Command line, without DSH

The panel is one front end to this package; `dsh-db-mcp` is the other. It talks to
the same `$DSH_HOME/db-mcp` directory, reads and writes the same
`datasources.json`, `secrets.json` and `settings.json`, and encrypts passwords the
same way — so a machine can use either, or both, and nothing needs converting.

This page is for a machine that has **no DSH at all**: Cursor, Claude Code, Codex
CLI and friends. For what an outside client may and may not do, see
[safety.md](safety.md#which-rules-follow-you-out-of-dsh).

## Install

```sh
npm install -g dsh-db-mcp
dsh-db-mcp setup
```

`setup` finds a Python 3.10+ interpreter, creates `$DSH_HOME/db-mcp/.venv` if it is
missing and installs `server/requirements.txt` into it. It prints the interpreter it
picked and the version of each driver; run it again after an upgrade to repair the
venv. If it fails it says whether the venv or the `pip` step was the problem.

A project-local install works too, as long as the launcher can find the package
(see [Where the launcher looks](#where-the-launcher-looks)).

## The commands

| Command | What it does |
| --- | --- |
| `setup` | detect Python, create the venv, install the dependencies |
| `add` | add a data source; prompts for what you leave out |
| `list` | list the sources, with their write and DDL state |
| `edit <id>` | change a source; prompts for each field, Enter keeps the current value |
| `remove <id>` | delete a source and its stored password |
| `import dbeaver` | list the DBeaver connections and import the ones you pick |
| `test <id>` | open the connection and report what answered |
| `allow-write on\|off` | the global write switch |
| `read-only <id> on\|off` | the per-source write lock |
| `allow-ddl <id> on\|off` | schema changes on one source |
| `audit` | the most recent calls, newest first |
| `mcp` | run the MCP server on stdio |
| `ui` | open the management page in a browser |
| `client-config <client>` | write one client's configuration |
| `help` | the same list, on the terminal |

On Windows the executable is `dsh-db-mcp` under the npm prefix; in a shell that
cannot see the global bin directory, `npx dsh-db-mcp --help` also works for a
one-off look, but see the warning about npx below.

Everything is stored under `--runtime <dir>` when you pass it, otherwise
`$DSH_HOME/db-mcp`, otherwise `~/.dsh/db-mcp`. That is the same directory the plugin
uses, so the file names and permissions in
[runtime.md](runtime.md#runtime-layout) apply unchanged.

Each command takes exactly the words the table shows. One too many is a usage error:
it exits with code 2 before the runtime is opened, so nothing is created, changed or
deleted, and the message tells you how many words the command takes. The surplus word
itself is never printed back, because a word in the wrong place may be a password.

## Adding a source

`add` asks only for what the flags do not already say, so both of these work:

```sh
# answer the questions
dsh-db-mcp add

# one line, no prompts
dsh-db-mcp add --kind postgres --host 127.0.0.1 --port 5432 \
  --database demo --user demo --name "Demo" --id demo
```

The kinds are `sqlite`, `postgres`, `gauss`, `mysql` and `oracle`. `oracle` wants
`--service-name` or `--sid`. SQLite wants `--file`.

**A password is never a command-line argument.** It comes from a hidden prompt, or
from standard input:

```sh
printf '%s\n' "$DB_PASSWORD" | dsh-db-mcp add --kind postgres ... --password-stdin
```

Both paths keep it out of `ps`, out of shell history and out of the terminal echo. It
is sealed into `secrets.json` with the same AES-256-GCM envelope and `0600`
permissions the panel uses; `list` reports `stored` rather than ever printing it, and
nothing on this page needs the plaintext back. The same rule covers a connection
string: if you paste one that contains a password, the password is pulled out of it
and stored in the envelope, and the registry keeps only host, port, database and
user.

A connection already registered — same kind, hosts, port, database and user — is
refused with the id that already holds it, so importing twice does not produce a
duplicate.

A stored password belongs to the connection it was typed for. `edit` asks for the
target first, and when you change the engine, host, port, database or user it drops
the stored password and tells you to enter it again; pressing Enter in that situation
saves the new target without a password rather than sending the old one to a new
server. A password you type during the same `edit` is the one that gets stored.

A target change also resets the permissions, because they were granted for the old
connection: the source becomes `readOnly=true` with `allowDdl=false`, and the command
prints that reset. The username counts as part of the target — another account is
another login — so changing only `--user` resets them too. The panel and the
standalone page do the same thing inside `POST /datasources/save`, so the flags never
follow a source to a connection nobody has checked. Getting writes back takes **two**
steps on the new connection — `allow-write on` and `read-only <id> off` — since the
global switch alone still leaves a read-only source refusing every write.
`allow-ddl <id> on` is separate and optional: turn it on only if you actually need
schema changes. The command prints exactly that.

## Testing

`test <id>` runs the real login through the same Python drivers the tools use, not
just a TCP poke:

```
$ dsh-db-mcp test demo
ok  demo  postgres 127.0.0.1:5432/demo  41ms
connected as demo, 6 table(s) visible
```

A failure prints what refused it and exits non-zero, which makes it usable in a
pipeline (`dsh-db-mcp test demo && ...`).

## Permissions

Three gates, the same three the panel shows:

- **the global switch** (`settings.json` → `allowWrite`, off by default),
- **the per-source lock** (`readOnly`, on by default),
- **schema changes** (`allowDdl`, off by default).

Turning any of them *on* — `allow-write on`, `read-only <id> off`, `allow-ddl <id>
on` — needs an interactive terminal and the confirmation word typed back. There is
deliberately no `--yes`: an unattended process that could flip the switch would make
the switch pointless. In a non-terminal the command refuses with exit code `2` and
changes nothing, and the safe direction (`allow-write off`, `read-only <id> on`,
`allow-ddl <id> off`) never asks.

`dsh-db-mcp allow-write` with no word reports the state, and so do `read-only <id>`
and `allow-ddl <id>`.

The switch is re-read from `settings.json` on every call by whichever Python process
runs the statement, so turning it off is enforced on the **next** call — including in
a client that was started long before, with no restart:

```sh
dsh-db-mcp allow-write off   # an INSERT after this is refused
```

Read [safety.md](safety.md#which-rules-follow-you-out-of-dsh) for what this does and
does not protect against. In one line: the typed confirmation raises the bar for the
common accident; it is not a boundary against a program running as the same user,
which can edit `settings.json` itself.

Flipping the switch rewrites `settings.json`, and it touches only the field it owns:
the row limits, the text policy, the trace thresholds, the catalog refresh numbers and
any key this release does not know about all stay as they were. `allow-write on` is not
a reset to defaults.

## Connecting a client

```sh
dsh-db-mcp client-config              # list the clients this platform has a file for
dsh-db-mcp client-config cursor       # write it
dsh-db-mcp client-config codex --print   # show it, write nothing
```

`--print` is a true preview: it writes no client file, no launcher and no key, and it
does not even create the runtime directory. Everything it would write is on stdout.

| Client | File |
| --- | --- |
| `vscode` | `%USERPROFILE%\.copilot\mcp-config.json` (or `$COPILOT_HOME`) |
| `cursor` | `~/.cursor/mcp.json` |
| `jetbrains-air` | `~/.jetbrains/mcp/mcp.json` |
| `claude-code` | `~/.claude.json` |
| `claude-desktop` | `%APPDATA%\Claude\claude_desktop_config.json` |
| `codex` | `~/.codex/config.toml` |

The writers are the same ones the panel's **Connect** tab uses, so an existing file
keeps its other entries, its comments and its formatting; only the `dsh-db-mcp` entry
is replaced. Writing twice does not duplicate anything. The standalone page goes
through that same call, so a button there and this command produce the same entry —
including the `install.json` below, which is written before the entry that needs it.

`--http` writes the shared endpoint (`http://127.0.0.1:8765/dsh-db-mcp`) instead of a
stdio entry. That endpoint only exists while DSH runs it, so on a machine without DSH
the stdio form is the useful one.

### What the written entry starts

```json
{
  "command": "node",
  "args": ["<runtime>/dsh-db-mcp-launcher.mjs", "mcp"],
  "env": { "DB_MCP_RUNTIME": "<runtime>" }
}
```

Not a Python path, and not `src/cli.js` under a versioned directory: both would be
frozen at the version that wrote them. (A bare stdio entry without the launcher is
still available to the DSH panel and its `command` is a string — the interpreter path a
probe reported — never the probe's own result record.) The launcher is a small script in the runtime
directory that resolves the installed package **at every start** and then hands over to
`dsh-db-mcp mcp`. It needs `node` on the client's `PATH` — the same Node that ran
`npm install -g`.

### Where the launcher looks

How a package is found depends on how it was installed, and `install.json` records
which of the three it is:

| Recorded mode | What it means | How the launcher resolves it |
| --- | --- | --- |
| `source` | a checkout you edit, or a `file:` install | the recorded directory, always |
| `project` | a dependency in some project's `node_modules` | the recorded directory, always |
| `global` | `npm install -g` | **the running Node's** global directory, every start |

The first two are directories nothing else can rediscover, so the recorded path is the
answer and stays the answer.

A global install is different, because it belongs to whichever Node is current:
`nvm use` moves it, and a path recorded last month names the Node that was current last
month. So for that mode the recorded path is thrown away and the question is asked
again at every start:

1. `DB_MCP_PACKAGE_DIR`, if you set it — a wrong value is an error, not a fallback;
2. `npm root -g` of the Node that is running the launcher, which also honours a custom
   `npm_config_prefix`;
3. `<dir of node.exe>/node_modules`, for a machine with no `npm` on `PATH`;
4. otherwise it stops.

It never falls back to a copy belonging to a different Node. If the current Node has no
package, that is the answer, and the message says so — naming the Node version and its
executable, listing the directories it looked in, and giving the two commands that fix
it:

```
dsh-db-mcp: cannot find dsh-db-mcp for node v24.12.0
(/usr/local/nvm/versions/node/v24.12.0/bin/node).
Looked in:
  /usr/local/nvm/versions/node/v24.12.0/lib/node_modules/dsh-db-mcp
a copy installed for another node version does not count. Install it for this one and
run client-config again:
  npm install -g dsh-db-mcp
  dsh-db-mcp client-config
```

That is the whole point of resolving rather than recording: after an `nvm use` you
either have the package for that Node — and it runs — or you get told, instead of
silently running an older copy that happens to still be on disk.

`npm` is asked through a shell. Spawning `npm.cmd` directly throws `EINVAL` on Windows
since Node's CVE-2024-27980 mitigation, so the old fallback was dead code there.

`setup` and `client-config` rewrite `install.json`; `mcp` never does, because a client
that starts the launcher many times would otherwise race itself on that file.
**An npx cache path is refused** on purpose: `~/.npm/_npx/<hash>` is keyed by a hash and
gets collected, so a config pointing into it breaks after an upgrade or a clean.
`client-config` refuses to write such a path, and the launcher refuses to use one.

That is what makes an upgrade invisible: `npm install -g dsh-db-mcp@latest` replaces
the package in place, the next client start resolves the new copy, and nothing has to
be re-configured. Uninstalling leaves the entry pointing at nothing, which fails
loudly with the message above instead of silently running an old copy; the entry is not
edited for you, because rewriting a config you did not ask it to touch is worse.

## The management page

```sh
dsh-db-mcp ui
dsh-db-mcp ui --port 7788     # a fixed port instead of a random one
```

`ui` serves the same panel the DSH plugin draws, from this package, on a loopback
port — for the case this whole document is about: a machine with an MCP client and no
DSH. It installs nothing on first run; if the Python environment is missing, the
**Runtime** tab has the same `setup` button the plugin has.

It needs a terminal, and it says three things there:

```
dsh-db-mcp ui: http://127.0.0.1:7788/#t=eyJ…
runtime: C:\Users\you\.dsh\db-mcp
```

Open that link. **It is good for one page load.** The token after `#` never reaches
the server in a URL — a fragment is not sent — so the page trades it for a session
token over `POST /ui/session`, wipes it from the address bar, and keeps the session
token in `localStorage` and in an `x-db-mcp-token` header on every request. Reloading
the same tab works; opening the link in a second tab, or pasting it tomorrow, does
not: restart `ui` and open the new link.

Everything the server answers is checked against that token, GETs included, and the
`Host` header must be exactly `127.0.0.1:<port>`. Requests that change anything also
need an `Origin` header of the same origin — a form post from another site carries one,
so the check is a real one and not a formality.

### What the page cannot do here

The page is the plugin's, but a few of its controls exist only because DSH has agents.
Without DSH they are gone from the page *and* refused by the server, so hiding a button
is not the only thing standing in the way:

| Not available | Why |
| --- | --- |
| the tool switches (**Tools** tab) | they trim what the DSH agent sees; nothing else reads them. Row limits, the long-text policy and the cost budget stay |
| the session **scope** card | it keys off a DSH conversation id |
| starting the shared HTTP endpoint | the plugin starts that for its own agent; standalone there is no long-lived process to host it |
| writing an **http** client entry | same reason — only the launcher-based stdio entry is written |
| setting `disabledTools`, `httpEnabled` or `httpPort` | those are read by DSH, and the runtime directory is shared with it |

Asking for any of them directly gets `404` with `code: "dsh_only"` (or `400` for the
http client entry and for those three settings fields), which is what a page that still
had the button would have got. The settings refusal happens before anything is written,
so a DSH install sharing the directory finds its file untouched.

### Testing a source

The **Test** button means "try now": it attempts the connection even when the same
source just timed out, where an automatic attempt would be answered from the retry
window with ``… · N 秒后可重试``. That is the same rule the plugin's panel follows —
the pause after a failed connect exists to stop a retrying agent from stacking
attempts, not to stop a person — and in this mode it travels the same way, as the
`manual` flag the host puts on the call.

### Typed words

Five actions widen what the server may do, and in this page each of them asks for a
word to be typed first: turning **global writes** on (`allow-write`), clearing one
source's **read-only** flag (its id), allowing **DDL** on it (its id), doing either of
those from the create/edit form (the same id), and the bulk **Writable** button, which
clears read-only on a whole selection at once (`writable`). The same words are what
`allow-write on`, `read-only <id> off` and `allow-ddl <id> on` ask for, so the two front
ends agree on what is being asked.

The doors are listed as data in the page source (`POWER_DOORS`), and a prompt whose kind
is not on that list refuses to appear at all, so a new way to hand a database over cannot
be added without being listed — and tested. Narrowing — read-only back on, DDL off,
deleting a source — never asks, because the safe direction needs no accident guard.
Importing from DBeaver does not ask either: every imported source arrives read-only.

This raises the bar against a stray click. It is **not** a security boundary: the page
and the server run as the same user, and anything that user can run can post the same
request. It is there so a database cannot be opened for writes with one careless click.

### Leaving

Ctrl+C, closing the window and 30 minutes of no requests all end the page. The Python
child goes with it — the process is stopped before `ui` returns, and a `SIGKILL` on the
node process leaves nothing behind either, because the server exits when its stdin
closes. One record per runtime directory (`ui.json`) refuses a second `ui`; a record
left by a dead process does not block the next start.

## The audit log

Every MCP tool call writes one line to `$DSH_HOME/db-mcp/logs/audit.jsonl`, whichever
transport ran it. `dsh-db-mcp audit` shows the tail:

```
$ dsh-db-mcp audit --limit 5
file: C:\Users\you\.dsh\db-mcp\logs\audit.jsonl (128 total, showing 5)
2026-11-29T04:51:45.513Z  ok    list_datasources        -      cursor 1.2.0
2026-11-29T04:51:40.002Z  ok    execute_sql             demo   cursor 1.2.0
    select id, name from customers limit 5
```

String literals in a statement are replaced by `?`, and result rows and bound values
are never written — the file answers *who ran what*, not *what it returned*.

The `mcp` subcommand sets `DB_MCP_AUDIT=1` in the child itself, so the log works even
if the client's configuration was written by an older version or typed by hand. A
hand-written `python server/main.py` entry without that variable records nothing;
re-run `client-config` to replace it.

## Running the server directly

`dsh-db-mcp mcp` is what the client entry calls, and it is worth knowing what it does:
it resolves the venv, execs `server/main.py --stdio` with stdout untouched, and keeps
stderr for diagnostics. **stdout carries protocol frames and nothing else** — no
banner, no version line. If the venv is missing it says so on stderr and exits
non-zero, rather than emitting anything that would break the handshake.

You can also run `python server/main.py` yourself; it takes `--stdio` (default),
`--http`, `--sse`, `--host`, `--port` and `--path`, as described in
[clients.md](clients.md).

## Windows, macOS and Linux

The same install and the same commands work on all three. What differs:

- the venv interpreter is `.venv/Scripts/python.exe` on Windows and `.venv/bin/python`
  elsewhere — `setup`, `test` and `mcp` find the right one themselves;
- the client file paths are the ones in the table above;
- on Windows, `node` must be on the `PATH` of the process that starts the client, since
  the entry runs the launcher with `node` rather than an absolute path.

## Not in the command line

Deliberately left to the panel `ui` opens: the relation graph and scenes, the trace
tools, the per-conversation limit (which keys off a DSH conversation id, so it means
nothing outside DSH), the tool switches (they trim what the DSH agent sees), and the
HTTP endpoint — neither the CLI nor the standalone page opens a listening port other
than the page's own, and that one only on loopback.
