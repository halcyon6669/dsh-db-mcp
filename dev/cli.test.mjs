// Offline tests for the no-DSH command line: argument parsing, the
// confirmation rule, password handling, and the whole add → list → test →
// remove path driven through the real CLI against a throwaway runtime.
//
// Nothing here needs a network, a database server, or a DSH installation. The
// parts that need a Python (the SQLite fixture, `test`) use whichever the
// runner provides; their absence is a skip locally and a failure in CI.

import { spawnSync } from 'node:child_process'
import { chmodSync, copyFileSync, cpSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { requireTestPython } from './python.mjs'

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.join(here, '..')
const cliFile = path.join(root, 'src', 'cli.js')
const { parseArgs, matchesConfirmWord } = await import(
  new URL('../src/cli.js', import.meta.url).href
)
const { launcherScript } = await import(new URL('../src/host.js', import.meta.url).href)

let passed = 0
const failures = []
const skipped = []

function check(name, condition, extra) {
  if (condition) {
    passed += 1
    return
  }
  failures.push(`${name}${extra ? ` — ${extra}` : ''}`)
}

function equal(name, actual, expected) {
  check(name, actual === expected, `expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`)
}

/** Run the CLI against `dir`, returning { status, out, err }. */
function run(dir, args, { input = '', env = {} } = {}) {
  const result = spawnSync(process.execPath, [cliFile, ...args], {
    cwd: root,
    encoding: 'utf8',
    input,
    env: { ...process.env, DB_MCP_RUNTIME: dir, ...env },
  })
  return {
    status: result.status,
    out: result.stdout || '',
    err: result.stderr || '',
  }
}

const work = mkdtempSync(path.join(tmpdir(), 'dbmcp-cli-test-'))

/* ------------------------------------------------------------ arg parsing */

{
  const { positional, flags } = parseArgs(['add', '--kind', 'sqlite', '--file', 'a b.db', '--json'])
  equal('parse: positionals', positional.join(','), 'add')
  equal('parse: value flag', flags.kind, 'sqlite')
  equal('parse: value with space', flags.file, 'a b.db')
  equal('parse: boolean flag', flags.json, true)
}

{
  const { flags } = parseArgs(['--id=shop', 'test'])
  equal('parse: --flag=value form', flags.id, 'shop')
}

{
  const { flags } = parseArgs(['allow-write', 'on'])
  equal('parse: bare word is positional, not a flag', Object.keys(flags).length, 0)
}

{
  const { flags } = parseArgs(['--runtime'])
  equal('parse: a value flag with no value is boolean', flags.runtime, true)
}

/* --------------------------------------------------------- confirmations */

check('confirm: exact match', matchesConfirmWord('allow-write', 'allow-write'))
check('confirm: surrounding space is tolerated', matchesConfirmWord('  shop  ', 'shop'))
check('confirm: empty answer does not confirm', !matchesConfirmWord('', 'shop'))
check('confirm: a different word does not confirm', !matchesConfirmWord('shop ', 'shops'))
check('confirm: case matters', !matchesConfirmWord('SHOP', 'shop'))

/* --------------------------------------------------------------- the CLI */

// A fresh runtime with one real SQLite database. `sqlite3` ships with CPython,
// so any interpreter will do — the venv is merely the one that is certainly
// present on a developer machine.
const sqliteFile = path.join(work, 'shop.db')
const sqlitePython = requireTestPython('cli')
if (!sqlitePython) {
  skipped.push('add / list / test / remove: no Python to create a SQLite fixture with')
} else {
  const made = spawnSync(sqlitePython, [
    '-c',
    'import sqlite3,sys\nc=sqlite3.connect(sys.argv[1])\nc.execute("create table customers(id integer primary key, name text)")\nc.execute("insert into customers(name) values (\'ada\')")\nc.commit()\nc.close()\n',
    sqliteFile,
  ], { encoding: 'utf8' })
  check('fixture: sqlite database created', made.status === 0, made.stderr?.slice(0, 200))
}

{
  const result = run(work, ['list'])
  equal('list: empty runtime exits 0', result.status, 0)
  check('list: empty runtime explains itself', /No data sources yet/.test(result.err))
}

{
  // --kind is required when there is no terminal to ask at, and the error is a
  // usage error (2), not a crash.
  const result = run(work, ['add', '--file', 'x.db'])
  equal('add: missing kind without a terminal is a usage error', result.status, 2)
  check('add: missing kind names the choices', /--kind is required/.test(result.err))
}

{
  const result = run(work, ['test', 'nope'])
  check('test: unknown id fails', result.status !== 0)
  check('test: unknown id names it', /unknown datasource: nope/.test(result.err))
}

{
  const result = run(work, ['read-only', 'nope', 'off'])
  check('read-only: unknown id fails', result.status !== 0)
}

{
  // Turning write access on from a non-terminal must be refused with a clear
  // message and an exit code, and must not touch settings.
  const result = run(work, ['allow-write', 'on'])
  equal('allow-write: refused without a terminal', result.status, 2)
  check('allow-write: says why', /needs an interactive terminal/.test(result.err))
  const settingsFile = path.join(work, 'settings.json')
  const settings = existsSync(settingsFile) ? JSON.parse(readFileSync(settingsFile, 'utf8')) : null
  check('allow-write: settings untouched when refused', !settings || settings.allowWrite !== true)
}

{
  const result = run(work, ['allow-write'])
  equal('allow-write: bare word reports the switch', result.status, 0)
  check('allow-write: reports off by default', /write switch: off/.test(result.out))
}

/* ------------------------------------------- surplus positional arguments */

// A word in the wrong place used to be ignored outright — `list extra-junk`
// exited 0 and `test a b` complained only about `a` — so a mistyped command
// looked like it had worked. Each command now knows how many words it reads.
// The value is never echoed: it may be a password.
{
  const secret = 'POSITIONAL-LEAK-CANARY'
  const cases = [
    ['list', 0],
    ['setup', 0],
    ['audit', 0],
    ['help', 0],
    ['mcp', 0],
    ['edit', 1],
    ['remove', 1],
    ['test', 1],
    ['allow-write', 1],
    ['read-only', 2],
    ['allow-ddl', 2],
    ['client-config', 1],
  ]
  for (const [command, allowed] of cases) {
    const args = [command, ...Array.from({ length: allowed }, (_, i) => `word${i}`), secret]
    const result = run(work, args)
    equal(`${command}: a surplus word is a usage error`, result.status, 2)
    const said = result.out + result.err
    check(`${command}: says how many it takes`, /positional argument/.test(said), said)
    check(`${command}: does not run the command`, /nothing was run/.test(said), said)
    check(`${command}: never echoes the surplus value`, !said.includes(secret), said)
  }
}

{
  // The rejection happens before any work: a surplus word on `add` must not
  // create a data source, and on `remove` must not delete one.
  const before = existsSync(path.join(work, 'datasources.json'))
    ? readFileSync(path.join(work, 'datasources.json'), 'utf8')
    : null
  const added = run(work, ['add', '--kind', 'sqlite', '--file', 'nope.db', 'surplus'])
  equal('add: surplus word is refused before anything is written', added.status, 2)
  const after = existsSync(path.join(work, 'datasources.json'))
    ? readFileSync(path.join(work, 'datasources.json'), 'utf8')
    : null
  check('add: registry untouched by the refused run', before === after)
}

{
  // The exact counts each command does accept still work.
  const listed = run(work, ['list'])
  equal('list: still accepts no arguments', listed.status, 0)
  const reported = run(work, ['allow-write'])
  equal('allow-write: still accepts no argument', reported.status, 0)
  const configs = run(work, ['client-config'])
  equal('client-config: still prints the list with no argument', configs.status, 0)
  const unknown = run(work, ['read-only', 'nope', 'off'])
  equal('read-only: two words still reach the command', unknown.status, 1)
  check('read-only: reached the datasource lookup', /unknown datasource: nope/.test(unknown.err))
}

{
  // Unknown options are a usage error, and the error names only the flag —
  // never the value that followed it (it could be a password).
  const result = run(work, ['add', '--password', 'top-secret-value'])
  equal('parse: --password is rejected', result.status, 2)
  check('parse: the unknown flag is named', /unknown flag: --password/.test(result.err), result.err)
  check('parse: the value is never echoed', !/top-secret-value/.test(result.err + result.out), result.err)
}

{
  const result = run(work, ['list', '--bogus=hidden-value'])
  equal('parse: --flag=value with an unknown name is rejected', result.status, 2)
  check('parse: the =value is never echoed', !/hidden-value/.test(result.err + result.out), result.err)
}

{
  const result = run(work, ['audit'])
  equal('audit: empty log exits 0', result.status, 0)
  check('audit: empty log names the file', /audit\.jsonl/.test(result.err))
}

{
  // With rows present the path moves to stdout, and `readAudit` does not carry
  // it — it answers with entries and a total. The command used to print
  // `file: undefined` here.
  mkdirSync(path.join(work, 'logs'), { recursive: true })
  writeFileSync(
    path.join(work, 'logs', 'audit.jsonl'),
    `${JSON.stringify({
      at: '2026-11-29T00:00:00.000Z',
      tool: 'mcp__db__execute_sql',
      datasource: 'shop',
      ok: true,
      ms: 4,
      rows: 1,
      client: 'dsh-db-mcp 0.3.0',
    })}\n`,
    'utf8',
  )
  const result = run(work, ['audit'])
  equal('audit: populated log exits 0', result.status, 0)
  check('audit: names the file it read', /file: .*audit\.jsonl/.test(result.out), result.out.slice(0, 120))
  check('audit: never prints an undefined path', !/undefined/.test(result.out), result.out.slice(0, 120))
  check('audit: shows the tool without its prefix', /execute_sql/.test(result.out) && !/mcp__db__/.test(result.out))
  check('audit: shows the datasource and the client', /shop/.test(result.out) && /dsh-db-mcp 0\.3\.0/.test(result.out))
}

/* ------------------------------------------------- add / list / remove path */

if (existsSync(sqliteFile)) {
  {
    // The password arrives on stdin, never on the command line.
    const result = run(
      work,
      ['add', '--kind', 'sqlite', '--file', sqliteFile, '--id', 'shop', '--name', 'Shop', '--password-stdin'],
      { input: 'correct horse battery staple\n' },
    )
    equal('add: exits 0', result.status, 0)
    check('add: names the new id', /added shop/.test(result.out))
    check('add: warns that writes are still off', /readOnly/.test(result.err))
  }

  {
    // `add` with an id that already exists must not overwrite the row. It is a
    // usage error and points at `edit` instead.
    const result = run(
      work,
      ['add', '--kind', 'sqlite', '--file', path.join(work, 'another.db'), '--id', 'shop', '--name', 'Overwrite'],
      { input: '\n' },
    )
    equal('add: an existing id is a usage error', result.status, 2)
    check('add: the id error names edit', /already exists; use .*edit shop/.test(result.err), result.err)
    check('add: the id error does not report an added row', !/added shop/.test(result.out), result.out)
    const after = run(work, ['list', '--json'])
    let parsed = null
    try { parsed = JSON.parse(after.out) } catch {}
    const row = parsed && (parsed.datasources || []).find((item) => item.id === 'shop')
    check('add: the existing row was not overwritten', row && row.name === 'Shop', row && row.name)
  }

  {
    const result = run(work, ['list'])
    equal('list: one source', result.status, 0)
    check('list: shows the id', /\bshop\b/.test(result.out))
    check('list: shows sqlite', /sqlite/.test(result.out))
    check('list: writes are off', /\bno\b/.test(result.out))
    check('list: a secret is stored', /stored/.test(result.out))
  }

  {
    const result = run(work, ['list', '--json'])
    equal('list --json: exits 0', result.status, 0)
    let parsed = null
    try {
      parsed = JSON.parse(result.out)
    } catch {
      parsed = null
    }
    check('list --json: parses', parsed !== null, result.out.slice(0, 120))
    if (parsed) {
      equal('list --json: one source', parsed.datasources.length, 1)
      equal('list --json: readOnly defaults on', parsed.datasources[0].readOnly, true)
      equal('list --json: allowDdl defaults off', parsed.datasources[0].allowDdl, false)
      equal('list --json: the secret is present but not printed', parsed.datasources[0].hasSecret, true)
      check(
        'list --json: the password itself never appears',
        !result.out.includes('correct horse battery staple'),
        'the password leaked into list output',
      )
    }
  }

  {
    // The stored password must never be readable from the registry on disk.
    const registry = readFileSync(path.join(work, 'datasources.json'), 'utf8')
    check(
      'storage: the password is not in datasources.json',
      !registry.includes('correct horse battery staple'),
    )
    const secrets = readFileSync(path.join(work, 'secrets.json'), 'utf8')
    const sealed = JSON.parse(secrets).secrets?.shop
    const envelope = sealed && (sealed.password || sealed['#password'])
    check('storage: the secret is sealed', typeof envelope === 'string' && envelope.startsWith('v1.'))
    check(
      'storage: the plaintext is not in secrets.json',
      !secrets.includes('correct horse battery staple'),
    )
  }

  if (sqlitePython) {
    const result = run(work, ['test', 'shop'])
    equal('test: exits 0', result.status, 0)
    check('test: reports ok', /\bok\b/.test(result.out))
    check('test: names the target', /shop\.db/.test(result.out))
  }

  {
    // A repeated connection is refused, and the message points at the existing
    // source so the user is not left guessing.
    const result = run(
      work,
      ['add', '--kind', 'sqlite', '--file', sqliteFile, '--id', 'shop2'],
      { input: '\n' },
    )
    check('add: a duplicate connection is refused', result.status !== 0)
    check('add: the duplicate names the existing id', /\bShop\b/.test(result.err), result.err)
  }

  {
    // A write-enabled source is moved onto a different database file. The
    // permissions belonged to the old connection and must not carry over.
    const first = path.join(work, 'shop.db')
    const moved = path.join(work, 'shop-two.db')
    if (existsSync(sqlitePython || '')) {
      // The fixture interpreter built the original DB; reuse it for the second.
      spawnSync(sqlitePython, [
        '-c',
        'import sqlite3,sys\nc=sqlite3.connect(sys.argv[1])\nc.execute("create table t(id integer primary key)")\nc.commit()\nc.close()\n',
        moved,
      ], { encoding: 'utf8' })
    }
    // Open writes directly in the registry: the CLI gate needs a TTY, which the
    // test harness deliberately does not provide.
    const registryFile = path.join(work, 'datasources.json')
    const registry = JSON.parse(readFileSync(registryFile, 'utf8'))
    const row = (registry.datasources || []).find((item) => item.id === 'shop')
    if (row) {
      row.readOnly = false
      row.allowDdl = true
      writeFileSync(registryFile, JSON.stringify(registry, null, 2), 'utf8')
    }
    const before = run(work, ['list', '--json'])
    let beforeRow = null
    try { beforeRow = JSON.parse(before.out).datasources.find((item) => item.id === 'shop') } catch {}
    check('edit: fixture source is writable before the move', beforeRow && beforeRow.readOnly === false && beforeRow.allowDdl === true)

    const result = run(work, ['edit', 'shop', '--file', moved])
    equal('edit: moving the target exits 0', result.status, 0)
    check('edit: reports the permission reset', /write access reset \(readOnly=true, allowDdl=false\)/.test(result.out), result.out)
    // The advice must name both steps that writes need. Naming only the global
    // switch left the source read-only, so following it changed nothing.
    check('edit: the way back names read-only shop off', /read-only shop off/.test(result.out), result.out)
    check('edit: the way back names the global switch', /allow-write on/.test(result.out), result.out)
    const writeLines = result.out.split('\n').filter((line) => /allow-write on/.test(line))
    check('edit: the global switch is not offered as the whole answer', writeLines.every((line) => !/allow-ddl/.test(line)), writeLines.join(' | '))
    check('edit: DDL is described as optional', /optional/.test(result.out) && /only if you need/.test(result.out), result.out)
    const after = run(work, ['list', '--json'])
    let afterRow = null
    try { afterRow = JSON.parse(after.out).datasources.find((item) => item.id === 'shop') } catch {}
    check('edit: readOnly restored on disk', afterRow && afterRow.readOnly === true)
    check('edit: allowDdl cleared on disk', afterRow && afterRow.allowDdl === false)

    // Restore the original file path for the tests that follow.
    run(work, ['edit', 'shop', '--file', sqliteFile])
  }

  {
    const result = run(work, ['remove', 'shop'])
    equal('remove: exits 0', result.status, 0)
    check('remove: names what went', /removed shop/.test(result.out))
    const after = run(work, ['list'])
    check('remove: the source is gone', !/\bshop\b/.test(after.out))
  }
}

/* ---------------------------------------------------------- client config */

{
  const result = run(work, ['client-config'])
  equal('client-config: listing exits 0', result.status, 0)
  check('client-config: lists cursor', /cursor/.test(result.err))
  check('client-config: lists codex', /codex/.test(result.err))
}

{
  const result = run(work, ['client-config', 'nope'])
  equal('client-config: unknown client is a usage error', result.status, 2)
  check('client-config: names the known clients', /known/.test(result.err) || /Known/.test(result.err))
}

{
  // --print is a preview: it must not touch the real editor config on this
  // machine, and it must not write anything into the runtime directory either.
  // The runtime here is a fresh one that has never been used — a preview used to
  // leave a launcher and a secret.key behind in a directory the user had only
  // asked to look at.
  const preview = mkdtempSync(path.join(tmpdir(), 'dbmcp-print-only-'))
  const result = run(preview, ['client-config', 'cursor', '--print'])
  equal('client-config --print: exits 0', result.status, 0)
  let parsed = null
  try {
    parsed = JSON.parse(result.out.slice(result.out.indexOf('\n')))
  } catch {
    parsed = null
  }
  check('client-config --print: emits JSON', parsed !== null, result.out.slice(0, 160))
  if (parsed) {
    const entry = parsed.mcpServers && parsed.mcpServers['dsh-db-mcp']
    check('client-config --print: entry exists', Boolean(entry))
    if (entry) {
      equal('client-config --print: runs node', entry.command, 'node')
      check(
        'client-config --print: points at the launcher',
        Array.isArray(entry.args) && entry.args[0].endsWith('dsh-db-mcp-launcher.mjs'),
      )
      equal('client-config --print: passes the mcp subcommand', entry.args[1], 'mcp')
      equal(
        'client-config --print: pins the runtime dir',
        entry.env && entry.env.DB_MCP_RUNTIME,
        preview,
      )
      check(
        'client-config --print: no version in the path',
        !/dsh-db-mcp-agent-\d|node_modules[\\/]dsh-db-mcp[\\/]1\.\d/.test(entry.args[0]),
      )
    }
  }
  check(
    'client-config --print: writes no launcher file',
    !existsSync(path.join(preview, 'dsh-db-mcp-launcher.mjs')),
  )
  check('client-config --print: creates no secret key', !existsSync(path.join(preview, 'secret.key')))
  check(
    'client-config --print: writes nothing at all',
    readdirSync(preview).length === 0,
    `found ${JSON.stringify(readdirSync(preview))}`,
  )
  rmSync(preview, { recursive: true, force: true })
}

{
  // The launcher is generated code; its shape is asserted here, and the path
  // decisions it makes are exercised for real in the block below.
  const source = launcherScript()
  check('launcher: refuses an npx cache path', /_npx/.test(source))
  check('launcher: says where to install when nothing resolves', /npm install -g dsh-db-mcp/.test(source))
  check('launcher: writes nothing to stdout before the handoff', !/process\.stdout\.write/.test(source))
  check('launcher: asks npm for the global root through a shell', /execSync\("npm root -g"/.test(source))
  check('launcher: never spawns npm.cmd directly', !/execFileSync|npm\.cmd/.test(source))
  const syntaxFile = path.join(work, 'generated-launcher-check.mjs')
  writeFileSync(syntaxFile, source, 'utf8')
  const syntax = spawnSync(process.execPath, ['--check', syntaxFile], { encoding: 'utf8' })
  check('launcher: parses as a module', syntax.status === 0, syntax.stderr?.slice(0, 300))
}

/* ------------------------------------------------ resolving where it runs */

{
  // The launcher is generated code whose whole job is a path decision under
  // conditions this machine cannot otherwise reach (a second node version, a
  // custom prefix, an uninstalled copy). So each case is built as a small
  // directory tree and the launcher is actually RUN against it — the previous
  // version of this block only grepped the generated text, which let a fallback
  // that throws on Windows pass for years.
  const sandbox = path.join(work, 'launcher-lab')
  mkdirSync(sandbox, { recursive: true })
  const nodeSource = process.execPath

  /** A package copy that announces itself instead of doing any work. */
  function fakePackage(label) {
    const dir = path.join(sandbox, `copy-${label}`)
    mkdirSync(path.join(dir, 'src'), { recursive: true })
    writeFileSync(
      path.join(dir, 'src', 'cli.js'),
      `console.log(${JSON.stringify(`RAN ${label}`)})\n`,
    )
    return dir
  }

  /**
   * Where npm puts global packages under a prefix. The two platforms disagree:
   * Windows installs into `<prefix>/node_modules`, POSIX into
   * `<prefix>/lib/node_modules`, with node itself in `<prefix>/bin`. A fixture
   * that plants `node_modules` next to the binary is therefore a Windows
   * installation only, and a launcher test built on it proves nothing on macOS
   * or Linux.
   */
  function globalModulesDir(prefix) {
    return process.platform === 'win32'
      ? path.join(prefix, 'node_modules')
      : path.join(prefix, 'lib', 'node_modules')
  }

  /** A node installation laid out the way the platform actually installs it. */
  function fakeNode(name, packageLabel) {
    const prefix = path.join(sandbox, `nm-${name}`)
    const bin = process.platform === 'win32' ? prefix : path.join(prefix, 'bin')
    mkdirSync(bin, { recursive: true })
    // Copying node is cheap (~30ms) and gives the launcher a genuine
    // process.execPath under a directory of its choosing.
    const exe = path.join(bin, process.platform === 'win32' ? 'node.exe' : 'node')
    copyFileSync(nodeSource, exe)
    let pkg = null
    if (packageLabel) {
      pkg = path.join(globalModulesDir(prefix), 'dsh-db-mcp')
      mkdirSync(path.join(pkg, 'src'), { recursive: true })
      writeFileSync(
        path.join(pkg, 'src', 'cli.js'),
        `console.log(${JSON.stringify(`RAN ${packageLabel}`)})\n`,
      )
    }
    return { exe, pkg }
  }

  /** A runtime with an install pointer, and nothing else. */
  function fakeRuntime(name, pointer) {
    const dir = path.join(sandbox, `rt-${name}`)
    mkdirSync(dir, { recursive: true })
    writeFileSync(path.join(dir, 'dsh-db-mcp-launcher.mjs'), launcherScript())
    if (pointer) {
      writeFileSync(path.join(dir, 'install.json'), JSON.stringify(pointer, null, 2))
    }
    return dir
  }

  /** Run a launcher the way a client would: node <launcher> [args]. */
  function runLauncher(exe, runtime, env = {}, args = ['mcp']) {
    // npm_config_prefix keeps `npm root -g` inside the sandbox, so the package
    // installed on the real machine can never make a negative case pass.
    const result = spawnSync(exe, [path.join(runtime, 'dsh-db-mcp-launcher.mjs'), ...args], {
      cwd: sandbox,
      encoding: 'utf8',
      env: {
        ...process.env,
        DB_MCP_RUNTIME: runtime,
        DB_MCP_PACKAGE_DIR: '',
        npm_config_prefix: path.join(sandbox, 'prefix-none'),
        ...env,
      },
    })
    return {
      status: result.status,
      out: (result.stdout || '').trim(),
      err: (result.stderr || '').trim(),
    }
  }

  const oldTree = fakeNode('old', 'old-tree')
  const newTree = fakeNode('new', 'new-tree')
  const bareTree = fakeNode('bare', null)

  // Two directories of the SAME major version, each with its own copy.
  {
    const runtime = fakeRuntime('same-major-old', {
      mode: 'global',
      packageRoot: oldTree.pkg,
      node: process.version,
    })
    const ran = runLauncher(oldTree.exe, runtime)
    check(
      'launcher: a global install runs the copy belonging to the node that starts it',
      ran.out === 'RAN old-tree',
      `out=${JSON.stringify(ran.out)} err=${ran.err.slice(0, 200)}`,
    )
    // Same version string, different directory: the pointer must not decide.
    writeFileSync(
      path.join(runtime, 'install.json'),
      JSON.stringify({ mode: 'global', packageRoot: oldTree.pkg, node: process.version }),
    )
    const other = runLauncher(newTree.exe, runtime)
    check(
      'launcher: a second directory of the same major is resolved by the running node',
      other.out === 'RAN new-tree',
      `out=${JSON.stringify(other.out)} err=${other.err.slice(0, 200)}`,
    )
  }

  // The recorded tree exists but belongs to a node that is no longer current:
  // that must NOT be used, and the failure must say which node is current.
  {
    const runtime = fakeRuntime('stale-global', {
      mode: 'global',
      packageRoot: oldTree.pkg,
      node: 'v18.0.0',
    })
    const ran = runLauncher(bareTree.exe, runtime)
    check('launcher: refuses to fall back to another node version', ran.status !== 0)
    check(
      'launcher: does not run the stale copy',
      !ran.out.includes('RAN old-tree'),
      `out=${JSON.stringify(ran.out)}`,
    )
    check(
      'launcher: names the current node version and executable when nothing resolves',
      ran.err.includes(process.version) && ran.err.includes(bareTree.exe),
      ran.err.slice(0, 300),
    )
    check('launcher: names the install command', /npm install -g dsh-db-mcp/.test(ran.err))
  }

  // A custom npm prefix: the package lives under `npm root -g`, not next to
  // node itself, and the launcher has to ask npm rather than guess.
  {
    const prefix = path.join(sandbox, 'prefix-custom')
    const pkg = path.join(globalModulesDir(prefix), 'dsh-db-mcp')
    mkdirSync(path.join(pkg, 'src'), { recursive: true })
    writeFileSync(path.join(pkg, 'src', 'cli.js'), 'console.log("RAN prefix-custom")\n')
    const runtime = fakeRuntime('prefix', { mode: 'global', packageRoot: pkg })
    const ran = runLauncher(bareTree.exe, runtime, { npm_config_prefix: prefix })
    check(
      'launcher: honours a custom npm prefix',
      ran.out === 'RAN prefix-custom',
      `out=${JSON.stringify(ran.out)} err=${ran.err.slice(0, 200)}`,
    )
  }

  // Project and source installs record a directory nothing else can rediscover,
  // so those keep using it even when a global copy exists.
  {
    const project = fakePackage('project-dep')
    const runtime = fakeRuntime('project', { mode: 'project', packageRoot: project })
    const ran = runLauncher(newTree.exe, runtime)
    check(
      'launcher: a project install uses the recorded directory',
      ran.out === 'RAN project-dep',
      `out=${JSON.stringify(ran.out)} err=${ran.err.slice(0, 200)}`,
    )
  }

  {
    const source = fakePackage('source-checkout')
    const runtime = fakeRuntime('source', { mode: 'source', packageRoot: source })
    const ran = runLauncher(newTree.exe, runtime)
    check(
      'launcher: a source checkout uses the recorded directory',
      ran.out === 'RAN source-checkout',
      `out=${JSON.stringify(ran.out)} err=${ran.err.slice(0, 200)}`,
    )
  }

  {
    const runtime = fakeRuntime('project-gone', {
      mode: 'project',
      packageRoot: path.join(sandbox, 'copy-uninstalled'),
    })
    const ran = runLauncher(newTree.exe, runtime)
    check('launcher: a recorded directory that is gone is an error', ran.status !== 0)
    check(
      'launcher: the error explains the install mode',
      /project install/.test(ran.err) && /client-config/.test(ran.err),
      ran.err.slice(0, 300),
    )
    check(
      'launcher: it does not silently use a global copy instead',
      !ran.out.includes('RAN new-tree'),
      `out=${JSON.stringify(ran.out)}`,
    )
  }

  // DB_MCP_PACKAGE_DIR stays first, and says so when it is wrong.
  {
    const override = fakePackage('override')
    const runtime = fakeRuntime('override', { mode: 'global', packageRoot: oldTree.pkg })
    const ran = runLauncher(newTree.exe, runtime, { DB_MCP_PACKAGE_DIR: override })
    check(
      'launcher: DB_MCP_PACKAGE_DIR wins',
      ran.out === 'RAN override',
      `out=${JSON.stringify(ran.out)}`,
    )
    const bad = runLauncher(newTree.exe, runtime, {
      DB_MCP_PACKAGE_DIR: path.join(sandbox, 'copy-missing'),
    })
    check('launcher: an unusable DB_MCP_PACKAGE_DIR is an error', bad.status !== 0)
    check(
      'launcher: the error names the variable',
      /DB_MCP_PACKAGE_DIR/.test(bad.err),
      bad.err.slice(0, 200),
    )
  }

  // An npx cache path is refused wherever it is recorded.
  {
    const runtime = fakeRuntime('npx', {
      mode: 'global',
      packageRoot: path.join(sandbox, '_npx', 'abc123', 'node_modules', 'dsh-db-mcp'),
    })
    const ran = runLauncher(newTree.exe, runtime)
    check('launcher: refuses an npx cache path', ran.status !== 0)
    check('launcher: the npx error says why', /npx cache/.test(ran.err), ran.err.slice(0, 200))
  }

  // The cases above use stand-in packages so the decision is visible in one
  // line. This one puts the REAL cli.js behind the launcher: a handoff that
  // resolves the right directory and then reaches a program that decides it was
  // imported and does nothing is a failure no path assertion would catch — and
  // that is exactly what a junction-preserving path comparison caused.
  {
    const prefix = path.join(sandbox, 'prefix-real')
    const pkg = path.join(globalModulesDir(prefix), 'dsh-db-mcp')
    mkdirSync(pkg, { recursive: true })
    cpSync(path.join(root, 'src'), path.join(pkg, 'src'), { recursive: true })
    cpSync(path.join(root, 'package.json'), path.join(pkg, 'package.json'))
    const runtime = fakeRuntime('real', { mode: 'global', packageRoot: pkg })
    const ran = runLauncher(bareTree.exe, runtime, {
      npm_config_prefix: prefix,
      DB_MCP_RUNTIME: runtime,
    }, ['bogus-command'])
    check(
      'launcher: the real cli.js runs behind the handoff',
      /dsh-db-mcp — use the data sources without DSH/.test(`${ran.out}${ran.err}`),
      `out=${ran.out.slice(0, 120)} err=${ran.err.slice(0, 200)}`,
    )
    check(
      'launcher: an unknown command still exits non-zero',
      ran.status !== 0,
      `status=${ran.status}`,
    )
  }
}

/* ----------------------------------------------------- mcp stdio handoff */

{
  // A runtime with no venv: `mcp` must fail loudly on stderr and leave stdout
  // completely empty — a client that gets anything but protocol frames is
  // broken. This needs no Python at all, so it always runs.
  const result = run(work, ['mcp'])
  check('mcp: a runtime without a venv fails', result.status !== 0)
  equal('mcp: stdout stays empty', result.out, '')
  check('mcp: the error names setup', /setup/.test(result.err))
}

{
  // `mcp` starts a client session, so it must not rewrite the install pointer:
  // a client that spawns the launcher many times would otherwise race itself on
  // that file. Only the two commands a person runs deliberately may update it.
  const dir = path.join(work, 'mcp-no-write')
  mkdirSync(dir, { recursive: true })
  const pointerFile = path.join(dir, 'install.json')
  const seeded = JSON.stringify(
    { mode: 'source', packageRoot: '/nowhere/dsh-db-mcp', version: '0.0.0', updatedAt: 'fixed' },
    null,
    2,
  )
  writeFileSync(pointerFile, seeded)
  run(dir, ['mcp'])
  equal('mcp: leaves install.json untouched', readFileSync(pointerFile, 'utf8'), seeded)
}

{
  // `setup` is often the first command a new install runs, so it records the
  // pointer too; otherwise a user who sets up first and configures later would
  // have a launcher with nothing to resolve. Installing the dependencies is the
  // expensive part, so only the wiring is asserted here — the CI job that runs
  // `dsh-db-mcp setup` and then starts the launcher is the behavioural proof.
  const source = readFileSync(cliFile, 'utf8')
  const setup = source.slice(source.indexOf('async function commandSetup'))
  const end = setup.indexOf('async function commandList')
  const body = end === -1 ? setup : setup.slice(0, end)
  /* The pointer writer is shared with the standalone page and lives in
     src/host.js, so the call now names the runtime directory and the version. */
  check(
    'setup: records the install pointer',
    /writeInstallPointer\(host\.cli\.dir, PACKAGE_ROOT, host\.version\)/.test(body),
    body.slice(-400),
  )
  check('setup: does not record an npx cache path', /isNpxCache\(PACKAGE_ROOT\)/.test(body))

  // The allow-ddl confirmation used to claim DDL skips the global write switch.
  // server/engines.py checks allow_write() before readOnly — the prompt must not
  // tell people the opposite, or they will enable DDL and be blocked anyway.
  check('allow-ddl: the prompt does not claim DDL skips the global switch', !/DDL does not need the global write switch/.test(source))
  check('allow-ddl: the prompt states the global switch is required', /DDL needs the global write switch on/.test(source))
}

/* ------------------------------------------------- writing real config files */

{
  // Exercise the actual writers (not just --print) against a fake home, so the
  // TOML block replacement and the JSON merge are covered without touching this
  // machine's editor configs.
  const home = mkdtempSync(path.join(tmpdir(), 'dbmcp-home-'))
  const runtime = path.join(home, 'runtime')
  mkdirSync(runtime, { recursive: true })
  const env = {
    USERPROFILE: home,
    HOME: home,
    APPDATA: path.join(home, 'AppData', 'Roaming'),
  }
  const runHome = (args) => {
    const result = spawnSync(process.execPath, [cliFile, ...args], {
      cwd: root,
      encoding: 'utf8',
      env: { ...process.env, ...env, DB_MCP_RUNTIME: runtime },
    })
    return { status: result.status, out: result.stdout || '', err: result.stderr || '' }
  }

  const codexFile = path.join(home, '.codex', 'config.toml')
  mkdirSync(path.dirname(codexFile), { recursive: true })
  writeFileSync(
    codexFile,
    [
      '# hand-written config',
      'model = "o3"',
      '',
      '[mcp_servers.other]',
      'command = "python"',
      'args = ["other.py"]',
      'env = { TOKEN = "keep-me" }',
      '',
      '# trailing note',
      '',
    ].join('\n'),
    'utf8',
  )

  const codex = runHome(['client-config', 'codex'])
  equal('client-config codex: exits 0', codex.status, 0)
  const toml = readFileSync(codexFile, 'utf8')
  check('client-config codex: adds our table', /\[mcp_servers\.dsh-db-mcp\]/.test(toml))
  check('client-config codex: keeps the other server', /\[mcp_servers\.other\]/.test(toml))
  check('client-config codex: keeps the other secret', /keep-me/.test(toml))
  check('client-config codex: keeps comments', /# hand-written config/.test(toml) && /# trailing note/.test(toml))
  check('client-config codex: keeps unrelated settings', /model = "o3"/.test(toml))
  check('client-config codex: points at the launcher', /dsh-db-mcp-launcher\.mjs/.test(toml))

  runHome(['client-config', 'codex'])
  const twice = readFileSync(codexFile, 'utf8')
  equal(
    'client-config codex: running twice does not duplicate the table',
    (twice.match(/\[mcp_servers\.dsh-db-mcp\]/g) || []).length,
    1,
  )

  const cursor = runHome(['client-config', 'cursor'])
  equal('client-config cursor: exits 0', cursor.status, 0)
  const cursorFile = path.join(home, '.cursor', 'mcp.json')
  check('client-config cursor: writes the file', existsSync(cursorFile))
  if (existsSync(cursorFile)) {
    let parsed = null
    try {
      parsed = JSON.parse(readFileSync(cursorFile, 'utf8'))
    } catch {
      parsed = null
    }
    check('client-config cursor: valid JSON', parsed !== null)
    check(
      'client-config cursor: entry under mcpServers',
      Boolean(parsed && parsed.mcpServers && parsed.mcpServers['dsh-db-mcp']),
    )
  }

  const pointerFile = path.join(runtime, 'install.json')
  check('client-config: writes the install pointer', existsSync(pointerFile))
  if (existsSync(pointerFile)) {
    const pointer = JSON.parse(readFileSync(pointerFile, 'utf8'))
    check('client-config: the pointer names a package root', typeof pointer.packageRoot === 'string')
    check(
      'client-config: the pointer has no npx cache path',
      !/[\\/]_npx[\\/]/.test(pointer.packageRoot),
    )
    check('client-config: the pointer records the version', typeof pointer.version === 'string')
    // The pointer is only ever consulted for project and source installs; a
    // global one is resolved from the running node. Recording the mode is what
    // lets the launcher tell them apart after a node upgrade.
    check(
      'client-config: the pointer records the install mode',
      pointer.mode === 'source',
      `mode=${JSON.stringify(pointer.mode)}`,
    )
  }

  rmSync(home, { recursive: true, force: true })
}

/* ------------------------------------------------------------ dbeaver import */

{
  const result = run(work, ['import', 'mysql'])
  equal('import: only dbeaver is accepted', result.status, 2)
  check('import: says so', /only `import dbeaver`/.test(result.err))
}

{
  const result = run(work, ['import', 'dbeaver', '--ids', 'no-such-id'])
  check('import --ids: an unknown id is refused', result.status !== 0)
  check('import --ids: names the id', /no-such-id/.test(result.err))
}

{
  // A scan against a made-up DBeaver home. `--ids` takes the generated id, but
  // a person reads the name off the list, so both have to work — and the id has
  // to be visible on the list in the first place.
  const home = mkdtempSync(path.join(tmpdir(), 'dbmcp-cli-dbeaver-'))
  const workspace = path.join(home, 'DBeaverData', 'workspace6', 'General', '.dbeaver')
  mkdirSync(workspace, { recursive: true })
  const first = path.join(home, 'one.db')
  const second = path.join(home, 'two.db')
  writeFileSync(
    path.join(workspace, 'data-sources.json'),
    JSON.stringify({
      folders: {},
      connections: {
        'sqlite-a': {
          provider: 'sqlite',
          driver: 'sqlite_jdbc',
          name: 'First Sample',
          configuration: { database: first, url: `jdbc:sqlite:${first}`, configurationType: 'MANUAL' },
        },
        'sqlite-b': {
          provider: 'sqlite',
          driver: 'sqlite_jdbc',
          name: 'Second Sample',
          configuration: { database: second, url: `jdbc:sqlite:${second}`, configurationType: 'MANUAL' },
        },
      },
    }),
  )
  const env = { APPDATA: home, USERPROFILE: home, HOME: home }

  const listed = run(work, ['import', 'dbeaver'], { env })
  check('import: the list names each connection', /First Sample/.test(listed.out), listed.out.slice(0, 200))
  check('import: the list shows the id `--ids` wants', /id: sqlite-a/.test(listed.out), listed.out.slice(0, 240))

  const byName = run(work, ['import', 'dbeaver', '--ids', 'Second Sample'], { env })
  equal('import --ids: a name selects the connection', byName.status, 0)
  check('import --ids: reports what it imported', /second-sample/.test(byName.out), byName.out.slice(0, 240))
  rmSync(home, { recursive: true, force: true })
}

{
  // Imported rows are ordinary data sources afterwards.
  const listed = run(work, ['list'])
  check('import: the imported source is listed', /second-sample/.test(listed.out), listed.out.slice(0, 240))
}

rmSync(work, { recursive: true, force: true })

/* ---------------------------------------------------------------- report */

console.log(`\n${passed}/${passed + failures.length} checks passed`)
for (const name of failures) console.log(`FAIL ${name}`)
for (const name of skipped) console.log(`SKIP ${name}`)
if (failures.length) process.exit(1)
