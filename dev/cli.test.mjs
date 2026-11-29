// Offline tests for the no-DSH command line: argument parsing, the
// confirmation rule, password handling, and the whole add → list → test →
// remove path driven through the real CLI against a throwaway runtime.
//
// Nothing here needs a network, a database server, or a DSH installation. The
// pieces that do need a real venv (setup, mcp) are exercised only when one is
// present, and are reported as skipped otherwise.

import { spawnSync } from 'node:child_process'
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.join(here, '..')
const cliFile = path.join(root, 'src', 'cli.js')
const { parseArgs, matchesConfirmWord } = await import(
  new URL('../src/cli.js', import.meta.url).href
)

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

// A fresh runtime with one real SQLite database.
const sqliteFile = path.join(work, 'shop.db')
const sqlitePython = resolveVenvPython()
if (!sqlitePython) {
  skipped.push('add / list / test / remove: no virtual environment to create a SQLite fixture with')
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
  // --print must not touch the real editor config on this machine.
  const result = run(work, ['client-config', 'cursor', '--print'])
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
        work,
      )
      check(
        'client-config --print: no version in the path',
        !/dsh-db-mcp-agent-\d|node_modules[\\/]dsh-db-mcp[\\/]1\.\d/.test(entry.args[0]),
      )
    }
  }
}

{
  // A launcher written by the CLI must be a well-formed node script.
  const launcher = path.join(work, 'dsh-db-mcp-launcher.mjs')
  check('launcher: written by client-config --print', existsSync(launcher))
  if (existsSync(launcher)) {
    const source = readFileSync(launcher, 'utf8')
    check('launcher: falls back to the npm global root', source.includes('["root", "-g"]') && source.includes('npm.cmd'))
    check('launcher: refuses an npx cache path', /npx/.test(source))
    check('launcher: says where to install when nothing resolves', /npm install -g dsh-db-mcp/.test(source))
    check('launcher: writes nothing to stdout before the handoff', !/process\.stdout\.write/.test(source))
    const syntax = spawnSync(process.execPath, ['--check', launcher], { encoding: 'utf8' })
    check('launcher: parses as a module', syntax.status === 0, syntax.stderr?.slice(0, 300))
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

function resolveVenvPython() {
  const base = process.env.DSH_HOME || path.join(process.env.USERPROFILE || process.env.HOME || '', '.dsh')
  const candidate = process.platform === 'win32'
    ? path.join(base, 'db-mcp', '.venv', 'Scripts', 'python.exe')
    : path.join(base, 'db-mcp', '.venv', 'bin', 'python')
  return existsSync(candidate) ? candidate : null
}

console.log(`\n${passed}/${passed + failures.length} checks passed`)
for (const name of failures) console.log(`FAIL ${name}`)
for (const name of skipped) console.log(`SKIP ${name}`)
if (failures.length) process.exit(1)
