/**
 * Open an isolated, pre-seeded preview of the data-profiling screen.
 *
 *   node samples/profile-demo/serve.mjs
 *
 * Uses a temporary runtime under the OS temp directory. It never reads or writes
 * the real ~/.dsh/db-mcp runtime state. The Python environment is borrowed from
 * the installed plugin; run the plugin once first if ~/.dsh/db-mcp/.venv is absent.
 */
import { randomBytes } from 'node:crypto'
import { existsSync, mkdirSync, rmSync, symlinkSync } from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { start } from '../../ui/server.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const database = join(here, 'commerce-demo.sqlite')
if (!existsSync(database)) {
  throw new Error(`Missing ${database}. Run "node samples/profile-demo/build.mjs" first.`)
}

const installedVenv = join(homedir(), '.dsh', 'db-mcp', '.venv')
if (!existsSync(installedVenv)) {
  throw new Error(`Missing ${installedVenv}. Install dsh-db-mcp and open its panel once first.`)
}

const runtime = join(tmpdir(), 'dbmcp-profile-demo-serve', 'runtime')
rmSync(dirname(runtime), { recursive: true, force: true })
mkdirSync(runtime, { recursive: true })
symlinkSync(installedVenv, join(runtime, '.venv'), process.platform === 'win32' ? 'junction' : 'dir')

const port = Number(process.env.DEMO_PORT || 8799)
const ticket = randomBytes(24).toString('base64url')
const token = randomBytes(24).toString('base64url')
const app = await start({ dir: runtime, port, ticket, token })
const origin = new URL(app.url).origin
const api = (route) => new URL(`/plugins/db-mcp/api${route}`, app.url).toString()

async function call(route, body) {
  const response = await fetch(api(route), {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      'x-db-mcp-token': token,
      origin,
    },
    body: JSON.stringify(body),
  })
  const text = await response.text()
  if (!response.ok) throw new Error(`${route} failed (${response.status}): ${text}`)
  return text ? JSON.parse(text) : null
}

async function waitForReady(timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs
  let last = null
  while (Date.now() < deadline) {
    try {
      const response = await fetch(api('/mcp/status'), {
        headers: { 'x-db-mcp-token': token },
      })
      const status = await response.json()
      last = status
      if (status.phase === 'ready') return
      if (status.phase === 'failed') {
        throw new Error(`Database service failed to start: ${status.error || 'unknown error'}`)
      }
      // Saving a datasource right after the host boots can supersede its first
      // auto-start. In that case the host settles idle with nothing running;
      // asking explicitly (and retrying a transient 503) starts a fresh child.
      if (status.phase === 'idle' || status.phase === 'exited') {
        try {
          await call('/mcp/start', {})
        } catch (error) {
          if (!String(error.message || error).includes('(503)')) throw error
        }
      }
    } catch (error) {
      if (String(error.message || error).startsWith('Database service failed')) throw error
      last = error
    }
    await new Promise((resolve) => setTimeout(resolve, 150))
  }
  throw new Error(`Database service did not become ready in time: ${JSON.stringify(last)}`)
}

// Match the checked-in screenshots: start from twelve ranked pairs. Users who
// want to explore more pairs can change profiling.maxPairs in the runtime settings.
await call('/datasources/save', {
  id: 'profile-demo',
  name: 'commerce-demo · 无外键演示',
  kind: 'sqlite',
  config: { file: database },
})
await call('/settings', { profiling: { maxPairs: 12 } })
await waitForReady()
await call('/relations/profile', { datasource: 'profile-demo' })

process.stdout.write(`DEMO_URL=${app.startUrl}\n`)
process.stdout.write('Data already profiled. Press Ctrl+C to stop the preview.\n')

const shutdown = async () => {
  try { await app.close() } catch {}
  process.exit(0)
}
process.on('SIGTERM', shutdown)
process.on('SIGINT', shutdown)
setInterval(() => {}, 1 << 30)
