/**
 * `manual` only means something to the process the panel started.
 *
 *   node dev/manual-probe.test.mjs
 *
 * The retry window exists so a burst of automatic attempts does not each wait
 * out the same connect deadline; a person pressing Test in the panel should
 * always get a real attempt. The flag that asks for that travels on the wire,
 * which means an agent or any outside client can send it too — so the server
 * decides from *how it was started* (DB_MCP_HOST_STDIO plus stdio transport),
 * and the host strips the flag from the agent's path before the call leaves.
 *
 * This suite drives four entry points against a real server and a real socket
 * that accepts and then says nothing:
 *
 *   panel          host stdio child, marker set      manual is honoured
 *   DSH agent      same child through `execute`      stripped in the host
 *   outside stdio  no marker                         manual is ignored
 *   HTTP           marker set, transport http        manual is ignored
 *
 * "Honoured" and "ignored" are told apart by what comes back. The window lives
 * in the process's memory, so each case runs its calls inside one process: the
 * first automatic call really attempts (and arms the window), the next one is
 * answered from it in milliseconds — unless the caller may skip it.
 *
 * Needs a Python with the server's dependencies; absence skips locally and
 * fails in CI (see dev/python.mjs).
 */
import { createServer } from 'node:net'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { spawn } from 'node:child_process'

import { McpClient, childEnvironment } from '../src/mcp.js'
import { createBridge } from '../src/tools.js'
import { requireTestPython } from './python.mjs'

const packageDir = dirname(dirname(fileURLToPath(import.meta.url)))
const python = requireTestPython('manual-probe')
const entry = join(packageDir, 'server', 'main.py')

// Whole seconds are what the drivers and the deadline take, so a sub-second
// value would round and make the timings unreadable.
const TIMEOUT_MS = 2000
const COOLDOWN_MS = 60_000
const ATTEMPT_MS = 1000 // anything slower than this was a real attempt

let pass = 0
let fail = 0
function check(name, condition, detail = '') {
  if (condition) {
    pass += 1
    console.log(`  ok   ${name}`)
  } else {
    fail += 1
    console.log(`  FAIL ${name}${detail ? ` — ${detail}` : ''}`)
  }
}

function safeJson(text) {
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

/** A socket that accepts a connection and then says nothing, ever. */
function silentListener() {
  const sockets = new Set()
  const server = createServer((socket) => {
    sockets.add(socket)
    socket.on('error', () => {})
    socket.on('close', () => sockets.delete(socket))
  })
  return new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      resolve({
        port: server.address().port,
        close: () =>
          new Promise((done) => {
            for (const socket of sockets) socket.destroy()
            server.close(() => done())
          }),
      })
    })
  })
}

async function runtimeWith(port) {
  const dir = await mkdtemp(join(tmpdir(), 'dbmcp-manual-'))
  await writeFile(
    join(dir, 'datasources.json'),
    JSON.stringify({
      schemaVersion: 1,
      datasources: [
        {
          id: 'cold',
          name: 'Cold',
          kind: 'mysql',
          config: { host: '127.0.0.1', port, database: 'probe', user: 'probe' },
          readOnly: true,
          isDefault: true,
        },
      ],
    }),
    'utf8',
  )
  await writeFile(
    join(dir, 'settings.json'),
    JSON.stringify({ allowWrite: false, catalog: { connectTimeoutMs: TIMEOUT_MS, connectCooldownMs: COOLDOWN_MS } }),
    'utf8',
  )
  return dir
}

function envFor(dir, extra) {
  return childEnvironment({ PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1', DB_MCP_RUNTIME: dir, ...extra })
}

/** Call `test_connection` on a started client and time it. */
async function timed(client, args) {
  const started = Date.now()
  const result = await client.callTool('test_connection', args, { timeoutMs: 30_000 })
  return { result, ms: Date.now() - started, text: String(result?.parsed?.error?.message || '') }
}

function isWindowAnswer(text) {
  return /秒后可重试|retry in about/.test(String(text || ''))
}

async function stdioClient(dir, extra) {
  const client = new McpClient({
    command: python,
    args: [entry],
    cwd: join(packageDir, 'server'),
    env: envFor(dir, extra),
  })
  await client.start()
  return client
}

/** Start the HTTP transport and wait for the line it prints when it is listening. */
async function httpChild(dir) {
  const port = 15000 + Math.floor(Math.random() * 2000)
  const child = spawn(python, [entry, '--http', '--port', String(port)], {
    cwd: join(packageDir, 'server'),
    env: envFor(dir, { DB_MCP_HOST_STDIO: '1', DB_MCP_AUDIT: '1' }),
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  const url = await new Promise((resolve, reject) => {
    let buffer = ''
    const settle = (fn, value) => {
      clearTimeout(timer)
      fn(value)
    }
    const timer = setTimeout(
      () => reject(new Error(`http child did not start: ${buffer.slice(-400)}`)),
      30_000,
    )
    const look = (chunk) => {
      buffer += String(chunk)
      const match = buffer.match(/Uvicorn running on (http:\/\/\S+)/)
      if (match) settle(resolve, `${match[1].replace(/\/+$/, '')}/dsh-db-mcp`)
    }
    // Uvicorn writes its banner to stderr, so both streams have to be watched.
    child.stdout.on('data', look)
    child.stderr.on('data', look)
    child.on('exit', () => settle(reject, new Error(`http child exited: ${buffer.slice(-400)}`)))
  })
  return { child, url, port }
}

async function httpCall(url, session, id, payload) {
  const headers = { 'content-type': 'application/json', accept: 'application/json, text/event-stream' }
  if (session) headers['mcp-session-id'] = session
  const response = await fetch(url, {
    method: 'POST',
    headers,
    body: JSON.stringify({ jsonrpc: '2.0', id, ...payload }),
  })
  const text = await response.text()
  const sessionId = response.headers.get('mcp-session-id') || session
  const frames = text
    .split(/\r?\n/)
    .filter((line) => line.startsWith('data:'))
    .map((line) => line.slice(5).trim())
    .filter(Boolean)
  const body = frames.length > 0 ? safeJson(frames.at(-1)) : safeJson(text)
  const answer = body?.result?.content?.[0]?.text || ''
  return { sessionId, body, text: String(answer) }
}

async function main() {
  if (!python) return
  const listener = await silentListener()
  const target = { datasource: 'cold' }

  try {
    // ---- outside stdio: the client spawned the server, so no marker --------
    {
      const dir = await runtimeWith(listener.port)
      try {
        const client = await stdioClient(dir, { DB_MCP_AUDIT: '1' })
        try {
          const first = await timed(client, target)
          check(
            'outside stdio: an automatic call really attempts',
            first.ms >= ATTEMPT_MS,
            `${first.ms}ms ${first.text}`,
          )
          const asked = await timed(client, { ...target, manual: true })
          check('outside stdio: manual does not skip the window', asked.ms < ATTEMPT_MS, `${asked.ms}ms ${asked.text}`)
          check('outside stdio: the answer is the window', isWindowAnswer(asked.text), asked.text)
        } finally {
          await client.stop()
        }
      } finally {
        await rm(dir, { recursive: true, force: true })
      }
    }

    // ---- panel: the host's own stdio child, marker set --------------------
    {
      const dir = await runtimeWith(listener.port)
      try {
        const client = await stdioClient(dir, { DB_MCP_HOST_STDIO: '1' })
        try {
          const first = await timed(client, target)
          check('panel: an automatic call really attempts', first.ms >= ATTEMPT_MS, `${first.ms}ms ${first.text}`)
          const automatic = await timed(client, target)
          check(
            'panel: the next automatic call is answered from the window',
            automatic.ms < ATTEMPT_MS,
            `${automatic.ms}ms ${automatic.text}`,
          )
          const pressed = await timed(client, { ...target, manual: true })
          check(
            'panel: the Test button skips the window and really attempts',
            pressed.ms >= ATTEMPT_MS && !isWindowAnswer(pressed.text),
            `${pressed.ms}ms ${pressed.text}`,
          )
        } finally {
          await client.stop()
        }
      } finally {
        await rm(dir, { recursive: true, force: true })
      }
    }

    // ---- agent: same child, but through the tool `execute` path ----------
    {
      const dir = await runtimeWith(listener.port)
      try {
        const specs = new Map()
        const service = {
          register: (spec) => {
            specs.set(spec.name, spec)
            return () => {}
          },
        }
        const bridge = createBridge({
          ctx: { effect: (fn) => fn(), get: () => service, tools: service },
          config: { pythonPath: python },
          packageDir,
          runtimeDir: dir,
          settings: async () => ({ allowWrite: false, disabledTools: [], limits: {} }),
        })
        try {
          await bridge.ensure()
          const spec = specs.get('mcp__db__test_connection')
          check('agent: test_connection is published', Boolean(spec), [...specs.keys()].join(','))
          check(
            'agent: the published schema hides `manual`',
            Boolean(spec) && !('manual' in (spec.parameters.properties || {})),
            JSON.stringify(Object.keys(spec?.parameters?.properties || {})),
          )
          const armed = await bridge.call('test_connection', target, { client: 'dsh-agent' })
          check('agent: an automatic call really attempts', Boolean(armed && armed.value), JSON.stringify(armed?.value).slice(0, 80))
          const started = Date.now()
          const answer = await spec.execute({ ...target, manual: true }, { agent: { id: 'session-a' } })
          const ms = Date.now() - started
          const text = String(answer?.error?.message || '')
          check('agent: manual sent by the model is stripped in the host', ms < ATTEMPT_MS, `${ms}ms ${text}`)
          check('agent: the answer is the window', isWindowAnswer(text), text)
        } finally {
          await bridge.dispose?.().catch(() => {})
        }
      } finally {
        await rm(dir, { recursive: true, force: true })
      }
    }

    // ---- HTTP: marker set, but a listening port is never "the panel" -----
    {
      const dir = await runtimeWith(listener.port)
      const { child, url } = await httpChild(dir)
      try {
        const hello = await httpCall(url, null, 1, {
          method: 'initialize',
          params: { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 'probe-http', version: '1.0' } },
        })
        const session = hello.sessionId
        check('HTTP: the endpoint accepted an initialize', Boolean(session), hello.body ? 'ok' : 'no session')
        const first = await httpCall(url, session, 2, {
          method: 'tools/call',
          params: { name: 'test_connection', arguments: target },
        })
        check('HTTP: an automatic call really attempts', first.text.length > 0, first.text.slice(0, 120))
        const started = Date.now()
        const skip = await httpCall(url, session, 3, {
          method: 'tools/call',
          params: { name: 'test_connection', arguments: { ...target, manual: true } },
        })
        const ms = Date.now() - started
        check('HTTP: manual sent to the port is ignored', ms < ATTEMPT_MS, `${ms}ms ${skip.text}`)
        check('HTTP: the answer is the window', isWindowAnswer(skip.text), skip.text.slice(0, 160))
      } finally {
        child.kill()
        await new Promise((done) => {
          child.once('exit', done)
          setTimeout(done, 5000)
        })
        await rm(dir, { recursive: true, force: true })
      }
    }
  } finally {
    await listener.close()
  }
}

await main()
console.log(`\n${pass} passed, ${fail} failed`)
process.exit(fail === 0 ? 0 : 1)
