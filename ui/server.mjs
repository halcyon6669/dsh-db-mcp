/**
 * The prototype web server: one local page that renders the panel without DSH.
 *
 * Two jobs only:
 *   1. serve the static shell (html, css, js, the React bundles, client.js)
 *   2. forward /plugins/db-mcp/api/* to the same host.handle() the DSH plugin
 *      uses, so no route is reimplemented here.
 *
 * This file is a feasibility prototype. Authentication, instance locking, idle
 * exit and the DSH-only route filtering belong to the real `ui` subcommand.
 */
import { createServer } from 'node:http'
import { readFile } from 'node:fs/promises'
import { dirname, join, normalize, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import { createHost } from '../src/host.js'

const here = dirname(fileURLToPath(import.meta.url))
const packageRoot = dirname(here)

const API_PREFIX = '/plugins/db-mcp/api'

const TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.txt': 'text/plain; charset=utf-8',
}

/** Which URL paths are served from disk, and from where. Nothing else is. */
function staticTarget(pathname) {
  if (pathname === '/' || pathname === '/index.html') return join(here, 'shell.html')
  if (pathname === '/shell.css') return join(here, 'shell.css')
  if (pathname === '/shell.js') return join(here, 'shell.js')
  if (pathname === '/client.js') return join(packageRoot, 'client.js')
  if (pathname.startsWith('/assets/')) {
    const rest = normalize(pathname.slice('/assets/'.length))
    if (rest.startsWith('..') || rest.includes(`..${sep}`)) return null
    return join(here, 'assets', rest)
  }
  return null
}

async function serveStatic(request, response, target) {
  const extension = target.slice(target.lastIndexOf('.'))
  try {
    const body = await readFile(target)
    response.writeHead(200, {
      'content-type': TYPES[extension] || 'application/octet-stream',
      'content-length': body.length,
      /* No caching: a rebuilt client.js must show up on the next reload. */
      'cache-control': 'no-store',
    })
    response.end(request.method === 'HEAD' ? undefined : body)
  } catch (error) {
    response.writeHead(404, { 'content-type': 'text/plain; charset=utf-8' })
    response.end(`not found: ${request.url}`)
  }
}

/**
 * The one DSH service the bridge actually needs.
 *
 * `createBridge` publishes `mcp__db__*` tools through the host `tools` service
 * and throws `no_tools_service` when there is none — which would fail the whole
 * bridge even though the Python server is up and `call()` works. The panel's
 * own routes go through `call()`, not the registry, so a sink that accepts the
 * registrations and drops them is enough. Nothing else in the panel path reads
 * `ctx`.
 *
 * This is the prototype's answer to "can it render without DSH". Whether the
 * real `ui` subcommand keeps a stub, or whether the bridge learns a
 * `publish: false` mode, is a design decision for step 3 — a stub here means
 * zero production code changes, at the cost of one small adapter.
 */
function toolsSink() {
  const registered = []
  return {
    registered,
    ctx: {
      get(name) {
        if (name !== 'tools') return undefined
        return {
          register(spec) {
            registered.push(spec && spec.name)
            return () => {}
          },
        }
      },
      on() {
        return () => {}
      },
      effect(fn) {
        const dispose = fn()
        return () => {
          if (typeof dispose === 'function') dispose()
        }
      },
    },
  }
}

export async function start(options = {}) {
  const sink = toolsSink()
  const host = await createHost({
    dir: options.dir,
    packageDir: packageRoot,
    config: {},
    ctx: sink.ctx,
  })

  const server = createServer((request, response) => {
    const pathname = new URL(request.url, 'http://127.0.0.1').pathname
    if (pathname.startsWith(API_PREFIX)) {
      host.handle(request, response).catch((error) => {
        response.writeHead(500, { 'content-type': 'application/json; charset=utf-8' })
        response.end(JSON.stringify({ ok: false, error: String((error && error.message) || error) }))
      })
      return
    }
    const target = staticTarget(pathname)
    if (!target) {
      response.writeHead(404, { 'content-type': 'text/plain; charset=utf-8' })
      response.end(`not found: ${request.url}`)
      return
    }
    serveStatic(request, response, target)
  })

  await new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', resolve)
  })

  const address = server.address()
  return {
    server,
    host,
    sink,
    url: `http://127.0.0.1:${address.port}/`,
    async close() {
      await new Promise((resolve) => server.close(resolve))
      if (typeof host.dispose === 'function') await host.dispose()
    },
  }
}

const invoked = process.argv[1] && normalize(process.argv[1]) === normalize(fileURLToPath(import.meta.url))
if (invoked) {
  const runtime = process.env.DB_MCP_RUNTIME || undefined
  const app = await start({ dir: runtime })
  console.log(`dsh-db-mcp prototype ui: ${app.url}`)
  const stop = () => {
    app.close().then(() => process.exit(0))
  }
  process.on('SIGINT', stop)
  process.on('SIGTERM', stop)
}
