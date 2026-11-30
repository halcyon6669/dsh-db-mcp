#!/usr/bin/env node
/**
 * dsh-db-mcp — configure and run the data sources without DSH.
 *
 * Every operation delegates to the same host implementation the panel uses
 * (see `host.cli` in src/host.js), so there is one copy of the storage format,
 * the encrypted secrets, the probes and the client-config writers. This file
 * only adds a terminal front end: argument parsing, hidden password entry, the
 * confirmation gate for permission changes, and the MCP stdio handoff.
 *
 * Nothing here listens on a port, and the `mcp` subcommand keeps stdout clean
 * for the protocol — diagnostics always go to stderr.
 */
import {
  createHost,
  credentialTarget,
  isNpxCache,
  writeInstallPointer,
} from "./host.js";
import { existsSync, realpathSync } from "node:fs";
import { spawn } from "node:child_process";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createInterface } from "node:readline";

const PACKAGE_ROOT = fileURLToPath(new URL("..", import.meta.url));
const KINDS = ["sqlite", "postgres", "gauss", "mysql", "oracle"];

/* --------------------------------------------------------------- terminal */

const stderr = (line = "") => process.stderr.write(`${line}\n`);
const stdout = (line = "") => process.stdout.write(`${line}\n`);

/** A prompt on the terminal, echoed. Returns "" when stdin is not a terminal. */
function promptLine(question, fallback = "") {
  return new Promise((resolve) => {
    if (!process.stdin.isTTY) return resolve(fallback);
    const rl = createInterface({
      input: process.stdin,
      output: process.stderr,
    });
    rl.question(question, (answer) => {
      rl.close();
      const value = String(answer).trim();
      resolve(value === "" ? fallback : value);
    });
  });
}

/** Read the whole of stdin, returning its first line (used for piped passwords). */
function readStdinLine() {
  return new Promise((resolve, reject) => {
    let data = "";
    const stdin = process.stdin;
    stdin.setEncoding("utf8");
    stdin.on("data", (chunk) => {
      data += chunk;
    });
    stdin.on("end", () => resolve(data.split(/\r?\n/)[0] ?? ""));
    stdin.on("error", reject);
    stdin.resume();
  });
}

/**
 * Ask for a secret without echoing it. The value never touches argv, so it
 * cannot show up in a shell history or in `ps`.
 */
function promptHidden(question) {
  return new Promise((resolve) => {
    const stdin = process.stdin;
    if (!stdin.isTTY) return resolve("");
    process.stderr.write(question);
    let value = "";
    stdin.setRawMode(true);
    stdin.resume();
    stdin.setEncoding("utf8");
    const finish = (result) => {
      stdin.removeListener("data", onData);
      stdin.setRawMode(false);
      stdin.pause();
      process.stderr.write("\n");
      resolve(result);
    };
    const onData = (chunk) => {
      for (const char of chunk) {
        const code = char.charCodeAt(0);
        if (code === 3) {
          // Ctrl-C: behave like a normal interrupt, never echo what was typed.
          finish("");
          process.exit(130);
        }
        if (char === "\r" || char === "\n" || char === "\u0004") {
          return finish(value);
        }
        if (code === 127 || code === 8) {
          value = value.slice(0, -1);
          continue;
        }
        value += char;
      }
    };
    stdin.on("data", onData);
  });
}

/** Read a password from stdin (piped) or from a hidden prompt (terminal). */
async function readPassword(flags, question = "Password (leave empty for none): ") {
  if (flags["password-stdin"]) {
    const value = await readStdinLine();
    return value;
  }
  return promptHidden(question);
}

/**
 * The typed confirmation must match exactly, after trimming surrounding
 * whitespace. Exported for tests: this is the one rule that decides whether a
 * permission change goes through, so it should not live only in a callback.
 */
export function matchesConfirmWord(answer, word) {
  return String(answer).trim() === String(word);
}

/**
 * The gate on every permission-widening change. It needs a terminal, prints
 * exactly what is about to change, and requires the target typed back. There is
 * deliberately no flag that skips it: this raises the bar for the common
 * accident, and the docs say plainly that it is not a security boundary — a
 * program running as the same user can still edit settings.json directly.
 */
async function confirmDangerous({ action, detail, word }) {
  if (!process.stdin.isTTY) {
    stderr(`refusing to ${action}: this needs an interactive terminal.`);
    stderr(
      "It changes what the database will accept, so it is never done unattended.",
    );
    process.exitCode = 2;
    return false;
  }
  stderr("");
  stderr(`About to ${action}.`);
  for (const line of detail) stderr(`  ${line}`);
  stderr("");
  const answer = await promptLine(
    `Type ${word} to confirm, or press Enter to cancel: `,
  );
  if (!matchesConfirmWord(answer, word)) {
    stderr("cancelled — nothing changed.");
    return false;
  }
  return true;
}

/* ------------------------------------------------------------ arg parsing */

const FLAGS_WITH_VALUE = new Set([
  "runtime",
  "kind",
  "id",
  "name",
  "host",
  "port",
  "user",
  "database",
  "file",
  "group",
  "tags",
  "limit",
  "client",
  "transport",
  "service-name",
  "sid",
  "ids",
  "dbeaver",
]);

/** Switches that take no value. Anything else is a usage error. */
const FLAGS_SWITCH = new Set([
  "help",
  "http",
  "json",
  "print",
  "password-stdin",
  "ids",
]);

/** Minimal parser: positional words, `--flag value`, and `--flag` booleans. */
function parseArgs(argv) {
  const positional = [];
  const flags = {};
  for (let index = 0; index < argv.length; index += 1) {
    const token = argv[index];
    if (!token.startsWith("--")) {
      positional.push(token);
      continue;
    }
    const body = token.slice(2);
    const equals = body.indexOf("=");
    const name = equals >= 0 ? body.slice(0, equals) : body;
    if (!FLAGS_WITH_VALUE.has(name) && !FLAGS_SWITCH.has(name)) {
      /* Only the name goes into the error: a mistyped `--password SECRET`
         must never echo the value it was given. */
      fail(`unknown flag: --${name}`, 2);
    }
    if (equals >= 0) {
      if (FLAGS_SWITCH.has(name))
        fail(`--${name} does not take a value`, 2);
      flags[name] = body.slice(equals + 1);
      continue;
    }
    if (FLAGS_WITH_VALUE.has(name)) {
      const next = argv[index + 1];
      if (next !== undefined && !next.startsWith("--")) {
        flags[name] = next;
        index += 1;
        continue;
      }
    }
    flags[name] = true;
  }
  return { positional, flags };
}

/* ------------------------------------------------------------------ host */

function runtimeDir(flags) {
  if (flags.runtime) return String(flags.runtime);
  if (process.env.DB_MCP_RUNTIME) return process.env.DB_MCP_RUNTIME;
  return join(process.env.DSH_HOME || join(homedir(), ".dsh"), "db-mcp");
}

/** A host instance pinned to this run's runtime directory, with no DSH context. */
function openHost(flags) {
  const dir = runtimeDir(flags);
  return createHost({ dir, packageDir: PACKAGE_ROOT, config: {} });
}

function fail(message, code = 1) {
  stderr(`dsh-db-mcp: ${message}`);
  process.exit(code);
}

/** Turn a {status, body} host result into either a value or a thrown error. */
function unwrap(result, what) {
  if (!result) return null;
  const { status, body } = result;
  if (status >= 200 && status < 300 && body && body.ok !== false) return body;
  const reason =
    (body && (body.error || body.message)) || `HTTP ${status} from ${what}`;
  const error = new Error(String(reason));
  error.result = body;
  throw error;
}

/* --------------------------------------------------------------- commands */

async function commandSetup(flags) {
  const host = openHost(flags);
  stderr(`runtime: ${host.cli.dir}`);
  stderr("Detecting Python and installing the server dependencies…");
  const result = await host.cli.setupPython();
  const body = result.body || {};
  for (const step of body.steps || []) {
    stderr(`${step.ok ? "ok  " : "FAIL"} ${step.step}`);
    if (!step.ok && step.output) stderr(String(step.output).trim());
  }
  if (!body.ok) {
    const hint = (body.steps || []).some((step) => step.step === "create venv")
      ? "Python 3.10+ is required; install it and run setup again."
      : "pip could not install the requirements; check the network and the log above.";
    fail(hint);
  }
  const env = body.python || {};
  stderr("");
  stderr(`venv:   ${env.venvPython}`);
  if (env.packages) stderr(`packages: ${env.packages}`);
  // setup may be the first command a new install runs, and it knows where this
  // copy lives — record it so client-config does not have to be reached first.
  if (!isNpxCache(PACKAGE_ROOT)) {
    writeInstallPointer(host.cli.dir, PACKAGE_ROOT, host.version);
  }
  stdout("setup complete");
}

async function commandList(flags) {
  const host = openHost(flags);
  const listing = await host.cli.listDatasources();
  if (listing.error) fail(listing.error);
  const rows = listing.datasources || [];
  if (flags.json) {
    stdout(
      JSON.stringify(
        {
          runtime: host.cli.dir,
          datasources: rows.map((row) => ({
            id: row.id,
            name: row.name,
            kind: row.kind,
            target: row.target,
            readOnly: row.readOnly,
            allowDdl: row.allowDdl,
            isDefault: row.isDefault,
            group: row.group,
            hasSecret: row.hasSecret,
            secretBroken: row.secretBroken,
            problems: row.problems,
          })),
        },
        null,
        2,
      ),
    );
    return;
  }
  if (rows.length === 0) {
    stderr(`No data sources yet (runtime: ${host.cli.dir}).`);
    stderr("Add one with: dsh-db-mcp add");
    return;
  }
  const head = ["id", "name", "kind", "target", "write", "ddl", "secret"];
  const table = rows.map((row) => [
    row.id,
    row.name,
    row.kind,
    row.target,
    row.readOnly ? "no" : "yes",
    row.allowDdl ? "yes" : "no",
    row.secretBroken ? "broken" : row.hasSecret ? "stored" : "none",
  ]);
  const widths = head.map((title, column) =>
    Math.max(title.length, ...table.map((line) => String(line[column]).length)),
  );
  const render = (line) =>
    line.map((cell, column) => String(cell).padEnd(widths[column])).join("  ");
  stdout(render(head));
  stdout(widths.map((width) => "-".repeat(width)).join("  "));
  for (const [index, line] of table.entries()) {
    const suffix = rows[index].isDefault ? " *" : "";
    stdout(`${render(line)}${suffix}`);
  }
  if (rows.some((row) => row.problems && row.problems.length)) {
    stderr("");
    for (const row of rows) {
      for (const problem of row.problems || []) {
        stderr(`${row.id}: ${problem}`);
      }
    }
  }
}

/** Collect a datasource definition from flags, prompting only for what is missing. */
async function collectDatasource(flags, existing = null) {
  const interactive = process.stdin.isTTY && !flags.json;
  const current = existing || {};
  const config = current.config || {};

  let kind = String(flags.kind || current.kind || "").trim();
  if (!KINDS.includes(kind)) {
    if (!interactive)
      fail(`--kind is required and must be one of: ${KINDS.join(", ")}`, 2);
    stderr(`Kinds: ${KINDS.join(", ")}`);
    kind = await promptLine(`Kind [${current.kind || "sqlite"}]: `, current.kind || "sqlite");
    if (!KINDS.includes(kind)) fail(`unsupported kind: ${kind}`, 2);
  }

  const name = String(flags.name || current.name || "").trim();
  const id = String(flags.id || current.id || "").trim();

  const payload = {
    kind,
    ...(id ? { id } : {}),
    ...(name ? { name } : {}),
    config: {},
  };

  if (kind === "sqlite") {
    let file = String(flags.file || config.file || "").trim();
    if (!file) {
      if (!interactive) fail("--file is required for sqlite", 2);
      file = await promptLine("Database file: ");
    }
    if (!file) fail("a sqlite database file is required", 2);
    payload.config.file = file;
  } else {
    let host = String(flags.host || config.host || "").trim();
    let port = String(flags.port || config.port || "").trim();
    let user = String(flags.user || config.user || "").trim();
    let database = String(flags.database || config.database || "").trim();
    let serviceName = String(
      flags["service-name"] || config.serviceName || "",
    ).trim();
    let sid = String(flags.sid || config.sid || "").trim();

    if (!host) {
      if (!interactive) fail("--host is required", 2);
      host = await promptLine("Host [localhost]: ", "localhost");
    }
    if (kind === "oracle") {
      if (!serviceName && !sid) {
        if (!interactive)
          fail("--service-name or --sid is required for oracle", 2);
        serviceName = await promptLine("Service name (or leave empty for SID): ");
        if (!serviceName) sid = await promptLine("SID: ");
      }
    } else if (!database) {
      if (!interactive) fail("--database is required", 2);
      database = await promptLine("Database: ");
    }
    if (!user) {
      if (!interactive) fail("--user is required", 2);
      user = await promptLine("User: ");
    }

    payload.config = { host, user };
    if (port) payload.config.port = Number(port);
    if (database) payload.config.database = database;
    if (serviceName) payload.config.serviceName = serviceName;
    if (sid) payload.config.sid = sid;
  }

  const password = await readPassword(flags, "Password (not echoed): ");
  if (password) payload.password = password;

  if (flags.group) payload.group = String(flags.group);
  if (flags.tags) {
    payload.tags = String(flags.tags)
      .split(",")
      .map((tag) => tag.trim())
      .filter(Boolean);
  }
  return payload;
}

async function commandAdd(flags) {
  const host = openHost(flags);
  const payload = await collectDatasource(flags);
  /* `add` is for new sources. The host save would happily overwrite an existing
     row with the same id, which is exactly what `edit` is for — and is easy to
     do by accident when copying a command. Refuse it explicitly instead. */
  const wantedId = String(payload.id || "").trim();
  if (wantedId) {
    const listing = await host.cli.listDatasources();
    if ((listing.datasources || []).some((row) => row.id === wantedId)) {
      fail(
        `${wantedId} already exists; use "dsh-db-mcp edit ${wantedId}" to change it.`,
        2,
      );
    }
  }
  const body = unwrap(await host.cli.addDatasource(payload), "datasource save");
  const saved = body.datasource || body;
  stdout(`added ${saved.id} (${saved.kind}: ${saved.target || ""})`.trim());
  if (flags.json) stdout(JSON.stringify(body, null, 2));
  stderr("Write access is off for this source (readOnly). Turn it on with:");
  stderr(`  dsh-db-mcp read-only ${saved.id} off`);
}

async function commandEdit(flags, positional) {
  const host = openHost(flags);
  const id = String(flags.id || positional[0] || "").trim();
  if (!id) fail("edit needs a datasource id", 2);
  const listing = await host.cli.listDatasources();
  const existing = (listing.datasources || []).find((row) => row.id === id);
  if (!existing) fail(`unknown datasource: ${id}`);
  const payload = await collectDatasource(flags, existing);
  payload.id = id;

  /* Moving a source to a different connection means the permissions granted on
     the old one must not quietly carry over: writes and DDL were authorised for
     that old host/database, not for the new one. Treat it like a fresh source —
     read-only, no DDL — and say so on stdout so a script sees the change too. */
  const targetChanged =
    credentialTarget(existing.kind, existing.config) !==
    credentialTarget(payload.kind, payload.config);
  if (targetChanged) {
    payload.readOnly = true;
    payload.allowDdl = false;
  }

  const body = unwrap(await host.cli.addDatasource(payload), "datasource save");
  const saved = body.datasource || body;
  stdout(`updated ${saved.id}`);
  if (targetChanged) {
    stdout(
      "  connection target changed; write access reset (readOnly=true, allowDdl=false)",
    );
    // A source is read-only until readOnly itself is turned off, so the global
    // switch alone would leave every write refused. Name both steps, and keep
    // DDL apart from them: it is a second decision, not part of "enable writes".
    stdout("  after checking the new connection, allow writes with:");
    stdout("    dsh-db-mcp allow-write on");
    stdout(`    dsh-db-mcp read-only ${saved.id} off`);
    stdout(
      `  schema changes are a separate, optional step: dsh-db-mcp allow-ddl ${saved.id} on (only if you need them)`,
    );
  }
  // The connection target moved, so the stored password no longer belongs to it.
  // Say so: the next `test` will otherwise fail for a reason that looks unrelated.
  if (body.secret && body.secret.needsPassword === true) {
    stderr("The connection changed, so the stored password was cleared. Set it again with:");
    stderr(`  printf '%s\\n' "$DB_PASSWORD" | dsh-db-mcp edit ${saved.id} --password-stdin`);
  }
  if (flags.json) stdout(JSON.stringify(body, null, 2));
}

async function commandRemove(flags, positional) {
  const host = openHost(flags);
  const id = String(flags.id || positional[0] || "").trim();
  if (!id) fail("remove needs a datasource id", 2);
  unwrap(await host.cli.removeDatasource({ id }), "datasource delete");
  stdout(`removed ${id}`);
}

async function commandTest(flags, positional) {
  const host = openHost(flags);
  const id = String(flags.id || positional[0] || "").trim();
  if (!id) fail("test needs a datasource id", 2);
  const body = unwrap(await host.cli.testDatasource({ id }), "connection test");
  const probe = body.probe || {};
  if (flags.json) {
    stdout(JSON.stringify(body, null, 2));
    return;
  }
  stdout(
    `${probe.ok ? "ok" : "FAILED"}  ${body.target || id}  ${probe.latencyMs ?? 0}ms`,
  );
  stdout(`${probe.message || ""}`);
  if (!probe.ok) process.exitCode = 1;
}

async function commandImportDbeaver(flags) {
  const host = openHost(flags);
  stderr("Scanning DBeaver connections…");
  const scan = await host.cli.scanDbeaver();
  const available = [];
  for (const source of scan.sources || []) {
    for (const connection of source.connections || []) {
      if (connection.importable) available.push(connection);
    }
  }
  if (available.length === 0) {
    // `--ids` names something that has to exist somewhere. Saying "nothing was
    // found" and exiting 0 would let a script believe its selection was
    // imported, so an explicit selection still fails here.
    if (flags.ids) {
      const named = String(flags.ids)
        .split(",")
        .map((part) => part.trim())
        .filter(Boolean)
        .join(", ");
      fail(
        `unknown connection id(s): ${named} — no importable DBeaver connection was found`,
        2,
      );
    }
    stderr("No importable DBeaver connections were found.");
    if ((scan.problems || []).length) {
      for (const problem of scan.problems) stderr(`  ${problem}`);
    }
    return;
  }
  for (const [index, item] of available.entries()) {
    const mark = item.alreadyImported ? " (already imported)" : "";
    // The id is what `--ids` wants; the name is what a person recognises.
    stdout(
      `${index + 1}. ${item.name} — ${item.kind}: ${item.target || ""}${mark}`,
    );
    stdout(`   id: ${item.id}`);
  }
  if (flags.ids) {
    const wanted = String(flags.ids)
      .split(",")
      .map((part) => part.trim())
      .filter(Boolean)
      // A name is easier to read off the list above than a generated id, so
      // either one selects the connection; the id wins if both could match.
      .map((part) => {
        const byId = available.find((item) => item.id === part);
        if (byId) return byId.id;
        const byName = available.find((item) => item.name === part);
        return byName ? byName.id : part;
      });
    const unknown = wanted.filter(
      (id) => !available.some((item) => item.id === id),
    );
    if (unknown.length)
      fail(`unknown connection id(s): ${unknown.join(", ")}`, 2);
    return importSelection(host, wanted);
  }
  if (!process.stdin.isTTY) {
    fail(
      "import needs an interactive terminal to choose connections; pass --ids to script it",
      2,
    );
  }
  const answer = await promptLine(
    "Import which? (numbers or ranges, comma separated, or 'all'): ",
    "all",
  );
  const wanted =
    answer === "all"
      ? available.map((item) => item.id)
      : answer
          .split(",")
          .map((part) => part.trim())
          .filter(Boolean)
          .flatMap((part) => {
            const range = /^(\d+)\s*-\s*(\d+)$/.exec(part);
            if (range) {
              const from = Number(range[1]);
              const to = Number(range[2]);
              const out = [];
              for (let n = from; n <= to; n += 1) out.push(n);
              return out;
            }
            return [Number(part)];
          })
          .map((n) => available[n - 1] && available[n - 1].id)
          .filter(Boolean);
  if (wanted.length === 0) {
    stderr("nothing selected");
    return;
  }
  return importSelection(host, wanted);
}

/** Import the chosen connection ids and report what happened to each. */
async function importSelection(host, wanted) {
  const body = unwrap(
    await host.cli.importDatasources({ ids: wanted }),
    "dbeaver import",
  );
  stdout(
    `imported ${(body.imported || []).length}, skipped ${(body.skipped || []).length}, failed ${(body.failed || []).length}`,
  );
  for (const item of body.imported || []) stdout(`  + ${item.id}`);
  for (const item of body.skipped || [])
    stdout(`  = ${item.id} (already present as ${item.existingId})`);
  for (const item of body.failed || []) stderr(`  ! ${item.id}: ${item.error}`);
}

async function commandAllowWrite(flags, positional) {
  const host = openHost(flags);
  const wanted = String(positional[0] || "").trim().toLowerCase();
  const settings = await host.cli.readSettings();
  if (wanted !== "on" && wanted !== "off") {
    stdout(`write switch: ${settings.allowWrite ? "on" : "off"}`);
    stderr("Change it with: dsh-db-mcp allow-write on|off");
    return;
  }
  const on = wanted === "on";
  if (on) {
    const confirmed = await confirmDangerous({
      action: "turn the global write switch ON",
      detail: [
        "Every data source that is not individually read-only will accept",
        "INSERT/UPDATE/DELETE from your MCP client, and from DSH.",
        "This is the switch the DSH panel reads; outside clients pick it up",
        "on their next call, with no restart.",
      ],
      word: "allow-write",
    });
    if (!confirmed) return;
  }
  const saved = await host.cli.writeSettings({ allowWrite: on });
  if (!saved) fail("settings.json could not be written");
  stdout(`write switch: ${saved.allowWrite ? "on" : "off"}`);
}

async function commandPermission(flags, positional, field) {
  const host = openHost(flags);
  const id = String(flags.id || positional[0] || "").trim();
  const wanted = String(positional[1] || "").trim().toLowerCase();
  if (!id) fail(`${field} needs a datasource id`, 2);
  const listing = await host.cli.listDatasources();
  const existing = (listing.datasources || []).find((row) => row.id === id);
  if (!existing) fail(`unknown datasource: ${id}`);

  const isReadOnly = field === "read-only";
  const current = isReadOnly ? existing.readOnly : existing.allowDdl;
  if (wanted !== "on" && wanted !== "off") {
    stdout(`${field} ${id}: ${current ? "on" : "off"}`);
    return;
  }
  // For readOnly, "on" is the safe direction; for allowDdl, "off" is.
  const safeDirection = isReadOnly ? wanted === "on" : wanted === "off";
  const opens = !safeDirection;

  if (opens) {
    const confirmed = await confirmDangerous({
      action: isReadOnly
        ? `let ${id} accept writes`
        : `let ${id} run DDL (create/alter/drop/…)`,
      detail: isReadOnly
        ? [
            `${id} currently refuses every write.`,
            "Row writes also need the global switch on:",
            "  dsh-db-mcp allow-write on",
          ]
        : [
            `${id} currently refuses schema changes.`,
            "DDL needs the global write switch on, and the source must not",
            "be read-only. Both are checked before any statement runs.",
          ],
      word: id,
    });
    if (!confirmed) return;
  }

  const patch = { id, [isReadOnly ? "readOnly" : "allowDdl"]: wanted === "on" };
  unwrap(await host.cli.addDatasource(patch), "datasource save");
  stdout(`${field} ${id}: ${wanted}`);
}

async function commandAudit(flags) {
  const host = openHost(flags);
  const limit = Math.min(200, Math.max(1, Number(flags.limit) || 20));
  const listing = await host.cli.readAudit(limit);
  if (flags.json) {
    stdout(JSON.stringify(listing, null, 2));
    return;
  }
  const rows = listing.entries || [];
  // `readAudit` answers with the entries and the total, not the path it read;
  // the host's facade knows where the file is.
  const file = listing.file || host.cli.auditFile;
  if (rows.length === 0) {
    stderr(`No audit entries yet (${file}).`);
    return;
  }
  stdout(`file: ${file} (${listing.total} total, showing ${rows.length})`);
  for (const row of rows) {
    const when = row.at || "";
    const tool = String(row.tool || "").replace(/^mcp__db__/, "");
    const ok = row.ok === false ? "FAIL" : "ok";
    stdout(
      `${when}  ${ok.padEnd(4)}  ${tool.padEnd(22)}  ${row.datasource || "-"}  ${row.client || "-"}`,
    );
    if (row.sql) stdout(`    ${row.sql}`);
    if (row.error) stdout(`    ${row.error}`);
  }
}

/**
 * Hand stdio to the Python server. Nothing but protocol frames may reach
 * stdout, so every diagnostic here goes to stderr and the host is opened only
 * to read the interpreter the same way the panel does.
 */
async function commandMcp(flags) {
  const host = openHost(flags);
  const dir = host.cli.dir;
  const winVenv = join(dir, ".venv", "Scripts", "python.exe");
  const posixVenv = join(dir, ".venv", "bin", "python");
  let interpreter = existsSync(winVenv)
    ? winVenv
    : existsSync(posixVenv)
      ? posixVenv
      : null;
  if (!interpreter) {
    const env = await host.cli.pythonEnv();
    interpreter = env.venvPython;
  }
  if (!interpreter) {
    stderr(
      `dsh-db-mcp: no Python environment at ${join(dir, ".venv")}; run "dsh-db-mcp setup" first.`,
    );
    process.exit(1);
  }
  const entry = join(PACKAGE_ROOT, "server", "main.py");
  if (!existsSync(entry)) {
    stderr(`dsh-db-mcp: server/main.py is missing from ${PACKAGE_ROOT}`);
    process.exit(1);
  }
  /* DB_MCP_AUDIT is set here rather than relied on from the client config: an
     entry written by an older version, or typed by hand, has no such variable,
     and then the calls would not be recorded at all. This process owns the
     write, so exactly one line appears per call. */
  const child = spawn(interpreter, [entry, "--stdio"], {
    stdio: "inherit",
    env: {
      ...process.env,
      DB_MCP_RUNTIME: dir,
      DB_MCP_AUDIT: "1",
      PYTHONIOENCODING: "utf-8",
      PYTHONUTF8: "1",
    },
  });
  const forward = (signal) => {
    if (!child.killed) child.kill(signal);
  };
  for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) {
    process.on(signal, () => forward(signal));
  }
  child.on("error", (error) => {
    stderr(`dsh-db-mcp: could not start the server: ${error.message}`);
    process.exit(1);
  });
  child.on("exit", (code, signal) => {
    if (signal) process.kill(process.pid, signal);
    else process.exit(code ?? 0);
  });
}

/**
 * Open the local management page.
 *
 * The server itself is ui/server.mjs, run as its own process rather than
 * imported: it owns a listening socket, a browser window and a signal handler,
 * and a Ctrl+C should end the page and the Python child it started, not this
 * command's shell. `stdio: inherit` is what keeps the printed start link, and the
 * "another instance is already running" refusal, on the terminal the user is
 * looking at.
 *
 * Only the address is printed. The token is inside its fragment and goes
 * nowhere else: not into the audit log, not into an error message.
 */
async function commandUi(flags) {
  const dir = runtimeDir(flags);
  const entry = join(PACKAGE_ROOT, "ui", "server.mjs");
  if (!existsSync(entry)) {
    stderr(`dsh-db-mcp: ui/server.mjs is missing from ${PACKAGE_ROOT}`);
    process.exit(1);
  }
  const args = [entry, "--dir", dir];
  if (typeof flags.port === "string" && flags.port) args.push("--port", flags.port);
  if (typeof flags.dbeaver === "string" && flags.dbeaver) args.push("--dbeaver", flags.dbeaver);
  const child = spawn(process.execPath, args, { stdio: "inherit" });
  const forward = (signal) => {
    if (!child.killed) child.kill(signal);
  };
  for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) {
    process.on(signal, () => forward(signal));
  }
  child.on("error", (error) => {
    stderr(`dsh-db-mcp: could not open the page: ${error.message}`);
    process.exit(1);
  });
  child.on("exit", (code, signal) => {
    if (signal) process.kill(process.pid, signal);
    else process.exit(code ?? 0);
  });
}

/**
 * Where this copy of the package lives, and how it got there.
 *
 * The mode decides how the launcher treats `packageRoot`. A project or source
 * checkout is a directory the user picked and nothing else can rediscover, so
 * the recorded path is authoritative. A global install belongs to whichever
 * node is current, and `nvm use` moves it — so the launcher ignores the
 * recorded path for that mode and asks the running node instead. Recording the
 * mode is what lets the launcher tell those two cases apart.
 */
/* `installMode`, `isNpxCache`, `globalModuleDirs`, `samePath` and
   `writeInstallPointer` live in src/host.js, because the standalone page writes
   client configs too and both front ends have to leave the same install.json
   behind. They are imported at the top of this file; there is no second copy. */
async function commandClientConfig(flags, positional) {
  const host = openHost(flags);
  const client = String(flags.client || positional[0] || "").trim();
  const targets = host.cli.clientTargets || [];
  if (!client) {
    stderr("Clients:");
    for (const target of targets) {
      stderr(`  ${target.id.padEnd(18)} ${target.label}  (${target.file})`);
    }
    stderr("");
    stderr("Usage: dsh-db-mcp client-config <client> [--print] [--http]");
    return;
  }
  const target = targets.find((item) => item.id === client);
  if (!target)
    fail(
      `unknown client: ${client}. Known: ${targets.map((item) => item.id).join(", ")}`,
      2,
    );

  /* An npx cache directory is keyed by a hash and gets collected, so a config
     pointing into it stops working after an upgrade or a cache clean. Refuse it
     instead of writing something that will break later. */
  if (isNpxCache(PACKAGE_ROOT)) {
    fail(
      [
        "this copy of dsh-db-mcp is running from the npx cache, which is not a stable location.",
        "Install it once and write the config from there:",
        "  npm install -g dsh-db-mcp",
        "  dsh-db-mcp client-config " + client,
      ].join("\n"),
      2,
    );
  }

  const transport = flags.http ? "http" : "stdio";
  const result = await host.cli.configureClient({
    client,
    transport,
    launcher: transport === "stdio",
    dryRun: flags.print === true,
  });
  if (result.status !== 200 || !result.body || result.body.ok === false) {
    const body = result.body || {};
    fail(String(body.error || `client ${client} could not be configured`));
  }
  const body = result.body;

  if (flags.print) {
    stdout(`# ${body.label} — ${body.file}`);
    stdout(
      JSON.stringify(
        target.shape === "toml"
          ? { mcp_servers: { "dsh-db-mcp": body.entry } }
          : { mcpServers: { "dsh-db-mcp": body.entry } },
        null,
        2,
      ),
    );
    return;
  }

  /* The host wrote this while it wrote the entry — both front ends go through
     the same call, so the page leaves the same pointer behind. Printing what it
     returned rather than writing a second time keeps them from disagreeing. */
  const pointer =
    body.installPointer || writeInstallPointer(host.cli.dir, PACKAGE_ROOT, host.version);
  stdout(`${body.label}: ${body.transport} entry written`);
  stdout(`  file: ${body.file}`);
  if (body.transport === "stdio") {
    stdout(`  launcher: ${host.cli.launcherFile}`);
  } else if (body.url) {
    stdout(`  url: ${body.url}`);
  }
  stdout(`  install pointer: ${pointer}`);
  stderr("");
  stderr(
    "The entry starts a node launcher that resolves the installed package on",
  );
  stderr(
    "every start, so an npm upgrade needs no re-run. It needs `node` on the",
  );
  stderr("PATH of the client process.");
}

/* ---------------------------------------------------------------- dispatch */

const HELP = `dsh-db-mcp — use the data sources without DSH

Usage: dsh-db-mcp <command> [options]

  setup                      detect Python, create the venv, install deps
  add                        add a data source (prompts, or pass flags)
  list                       list data sources
  edit <id>                  change a data source
  remove <id>                delete a data source
  import dbeaver             pick DBeaver connections and import them (--ids to script it)
  test <id>                  probe one data source
  allow-write on|off         the global write switch (on needs confirmation)
  read-only <id> on|off      per-source write lock
  allow-ddl <id> on|off      per-source schema changes
  audit                      show the most recent calls
  mcp                        run the MCP server on stdio
  ui                         open the management page in a browser
  client-config <client>     write (or --print) a client's config
  help                       this text

Common options:
  --runtime <dir>            runtime directory (default $DSH_HOME/db-mcp)
  --json                     machine-readable output where supported
  --port <n>                 ui only: a fixed port instead of a random one

Passwords are never taken from the command line: pipe one in with
--password-stdin, or type it at a hidden prompt.

Turning write access ON always asks you to type a confirmation word at a
terminal. There is no flag that skips it.
"ui" needs no flags: it prints a one-time start link that is good for one page
load, and stays in the foreground until Ctrl+C or 30 idle minutes.`;

/* How many positional words each command actually reads. A surplus one used to
   be ignored outright: `list extra-junk` exited 0 and `test a b` only complained
   about `a`, so a mistyped command looked like it worked. Anything beyond the
   limit is now a usage error. Only the count goes into the message — a word in
   the wrong place may be a password, and this program never echoes one. */
const MAX_POSITIONAL = {
  setup: 0,
  list: 0,
  add: 0,
  edit: 1,
  remove: 1,
  rm: 1,
  import: 1,
  test: 1,
  "allow-write": 1,
  "read-only": 2,
  "allow-ddl": 2,
  audit: 0,
  mcp: 0,
  "client-config": 1,
  help: 0,
};

async function main() {
  const { positional, flags } = parseArgs(process.argv.slice(2));
  const command = positional[0] || (flags.help ? "help" : "");
  const rest = positional.slice(1);

  const allowed = MAX_POSITIONAL[command];
  if (allowed !== undefined && rest.length > allowed) {
    const expected =
      allowed === 0
        ? "no positional arguments"
        : `at most ${allowed} positional argument${allowed === 1 ? "" : "s"}`;
    fail(
      `${command} takes ${expected} but ${rest.length} were given; nothing was run`,
      2,
    );
  }

  if (!command || command === "help" || command === "--help" || command === "-h") {
    stdout(HELP);
    return;
  }

  switch (command) {
    case "setup":
      return commandSetup(flags);
    case "list":
      return commandList(flags);
    case "add":
      return commandAdd(flags);
    case "edit":
      return commandEdit(flags, rest);
    case "remove":
    case "rm":
      return commandRemove(flags, rest);
    case "test":
      return commandTest(flags, rest);
    case "import":
      if (String(rest[0] || "").toLowerCase() !== "dbeaver")
        fail("only `import dbeaver` is supported", 2);
      return commandImportDbeaver(flags);
    case "allow-write":
      return commandAllowWrite(flags, rest);
    case "read-only":
      return commandPermission(flags, rest, "read-only");
    case "allow-ddl":
      return commandPermission(flags, rest, "allow-ddl");
    case "audit":
      return commandAudit(flags);
    case "mcp":
      return commandMcp(flags);
    case "ui":
      return commandUi(flags);
    case "client-config":
      return commandClientConfig(flags, rest);
    default:
      stderr(`dsh-db-mcp: unknown command: ${command}`);
      stderr("");
      stderr(HELP);
      process.exit(2);
  }
}

/* Only run when executed as a program. A test imports this file for the pure
   helpers (matchesConfirmWord), and importing must not dispatch a command.
   Both sides are resolved through the filesystem first: a global node_modules
   is often a junction (Windows: node\ -> nvm\<ver>) or a symlink (POSIX), and
   ESM reports the real path while argv keeps the one it was given. Comparing
   the two spellings literally makes the program decide it was imported and do
   nothing at all — which it did, silently, until a launcher test caught it. */
const invokedDirectly = (() => {
  const entry = process.argv[1];
  if (!entry) return false;
  const real = (value) => {
    try {
      return realpathSync(value);
    } catch {
      return value;
    }
  };
  const self = real(fileURLToPath(import.meta.url));
  const given = real(String(entry).replace(/^\\\\\?\\/, ""));
  return process.platform === "win32"
    ? self.toLowerCase() === given.toLowerCase()
    : self === given;
})();

if (invokedDirectly) {
  main().catch((error) => {
    stderr(`dsh-db-mcp: ${(error && error.message) || error}`);
    process.exit(1);
  });
}

export { main, parseArgs };
