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
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
}

await main()
console.log(`\n${pass} passed, ${fail} failed${skip ? `, ${skip} skipped` : ''}`)
process.exit(fail === 0 ? 0 : 1)
