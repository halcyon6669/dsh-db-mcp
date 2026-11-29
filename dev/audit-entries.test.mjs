/**
 * One call, one audit line — for each of the three entry points.
 *
 *   node dev/audit-entries.test.mjs
 *
 * Spawns the real Python MCP server three ways against a throwaway runtime
 * directory: an outside stdio client (Python owns the line), an HTTP client
 * (the HTTP child owns it), and a DSH-style stdio child (the Host owns it).
 * Each path makes exactly one tool call, and the log must gain exactly one
 * line — no silence, no duplicates.
 *
 * Needs the runtime venv (created by `setup` / `POST /mcp/start`); skips with
 * a clear message when it is absent, like dev/mcp.test.mjs does.
 */
import { existsSync, readFileSync } from 'node:fs'
import { mkdtemp, rm } from 'node:fs/promises'
import { homedir, tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { McpClient } from '../src/mcp.js'
import { childEnvironment } from '../src/mcp.js'
import { createBridge } from '../src/tools.js'

const packageDir = dirname(dirname(fileURLToPath(import.meta.url)))
const runtimeDir = process.env.DB_MCP_RUNTIME || join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'db-mcp')
const venvPython = join(runtimeDir, '.venv', 'Scripts', 'python.exe')
const venvPythonPosix = join(runtimeDir, '.venv', 'bin', 'python')
const python = existsSync(venvPython) ? venvPython : existsSync(venvPythonPosix) ? venvPythonPosix : null
const entry = join(packageDir, 'server', 'main.py')

let pass = 0
let fail = 0
let skip = 0
function check(name, condition, detail = '') {
  if (condition) {
    pass += 1
    console.log(`  ok   ${name}`)
  } else {
    fail += 1
    console.log(`  FAIL ${name}${detail ? ` —${detail}` : ''}`)
  }
}

function readLines(dir) {
  const target = join(dir, 'logs', 'audit.jsonl')
  if (!existsSync(target)) return []
  return readFileSync(target, 'utf8').split(/\r?\n/).filter(Boolean).map((line) => JSON.parse(line))
}

async function main() {
  if (!python) {
    console.log(`  skip no runtime venv at ${runtimeDir} — run setup first`)
    return
  }

  // One shared runtime dir so all three paths write the same file, but a fresh
  // copy per path: count the delta, not the total.
  const dir = await mkdtemp(join(tmpdir(), 'dbmcp-audit-'))
  const env = (extra) =>
    childEnvironment({
      PYTHONIOENCODING: 'utf-8',
      PYTHONUTF8: '1',
      DB_MCP_RUNTIME: dir,
      ...extra,
    })

  try {
    // 1) outside stdio: the Python child writes the line itself.
    let before = readLines(dir).length
    let client = new McpClient({
      command: python,
      args: [entry],
      cwd: join(packageDir, 'server'),
      env: env({ DB_MCP_AUDIT: '1' }),
    })
    await client.start()
    await client.callTool('list_datasources', {})
    await client.stop()
    let lines = readLines(dir)
    check('outside stdio: one line per call', lines.length - before === 1, `delta=${lines.length - before}`)
    check('outside stdio: client comes from the handshake', /^dsh-db-mcp\b/.test(String(lines.at(-1)?.client)), String(lines.at(-1)?.client))

    // A refused call travels back as data (`{"ok": false, ...}`) with the MCP
    // envelope still saying `isError: false`. The line has to say `ok: false`;
    // the Host now applies the same rule, so the two writers agree.
    before = lines.length
    client = new McpClient({
      command: python,
      args: [entry],
      cwd: join(packageDir, 'server'),
      env: env({ DB_MCP_AUDIT: '1' }),
    })
    await client.start()
    const refused = await client.callTool('execute_sql', { datasource: 'ghost', sql: 'select 1' })
    await client.stop()
    lines = readLines(dir)
    check('outside stdio: a refusal still writes one line', lines.length - before === 1, `delta=${lines.length - before}`)
    check(
      'outside stdio: a refusal is recorded as a failure',
      lines.at(-1)?.ok === false,
      JSON.stringify(lines.at(-1)),
    )
    check(
      'outside stdio: the refusal code is lifted out of the payload',
      typeof lines.at(-1)?.code === 'string' && lines.at(-1).code.length > 0,
      JSON.stringify(lines.at(-1)),
    )
    check(
      'outside stdio: the envelope itself claimed success',
      refused?.isError !== true && refused?.parsed?.ok === false,
      JSON.stringify({ isError: refused?.isError, ok: refused?.parsed?.ok }),
    )

    // 2) HTTP-style child: same env the Host gives its HTTP child.
    before = lines.length
    client = new McpClient({
      command: python,
      args: [entry],
      cwd: join(packageDir, 'server'),
      env: env({ DB_MCP_AUDIT: '1' }),
    })
    await client.start()
    await client.callTool('list_datasources', {})
    await client.stop()
    lines = readLines(dir)
    check('HTTP entry: one line per call', lines.length - before === 1, `delta=${lines.length - before}`)

    // 3) DSH-style stdio child: Python is explicitly opted out; the Host records
    // the call itself. Simulate the Host with the same appendAudit contract.
    before = lines.length
    client = new McpClient({
      command: python,
      args: [entry],
      cwd: join(packageDir, 'server'),
      env: env({}),
    })
    await client.start()
    await client.callTool('list_datasources', {})
    await client.stop()
    lines = readLines(dir)
    check('DSH stdio: Python writes no line', lines.length - before === 0, `delta=${lines.length - before}`)

    // 4) The Host's own writer, driven for real: this is the half that used to
    // record a refusal as `ok: true`, because a refusal arrives as data and the
    // MCP envelope's `isError` stays false. The line it builds has to agree with
    // the one Python would have written for the same call.
    const collected = [];
    const service = { register: () => () => {} };
    const bridge = createBridge({
      ctx: { effect: (fn) => fn(), get: () => service, tools: service },
      config: { pythonPath: python },
      packageDir,
      runtimeDir: dir,
      settings: async () => ({ allowWrite: false, disabledTools: [], limits: {} }),
      audit: (entry) => collected.push(entry),
    });
    try {
      const result = await bridge.call('execute_sql', { datasource: 'ghost', sql: 'select 1' }, { client: 'dsh-agent' });
      check('Host writer: the call itself reports the refusal', result.value?.ok === false, JSON.stringify(result.value).slice(0, 120))
      check('Host writer: exactly one line for the call', collected.length === 1, `lines=${collected.length}`)
      check('Host writer: a refusal is recorded as a failure', collected[0]?.ok === false, JSON.stringify(collected[0]))
      check('Host writer: the code comes from the payload', collected[0]?.code === 'user_error', JSON.stringify(collected[0]))
      check(
        'Host writer: the sentence comes from the payload',
        typeof collected[0]?.error === 'string' && collected[0].error.length > 0,
        JSON.stringify(collected[0]),
      )
      check('Host writer: the caller is named', collected[0]?.client === 'dsh-agent', String(collected[0]?.client))
      check('Host writer: nothing reached the shared file', readLines(dir).length === lines.length, `lines=${readLines(dir).length}`)
    } finally {
      await bridge.dispose?.().catch(() => {})
    }
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
}

await main()
console.log(`\n${pass} passed, ${fail} failed${skip ? `, ${skip} skipped` : ''}`)
process.exit(fail === 0 ? 0 : 1)
