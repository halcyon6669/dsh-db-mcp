/**
 * Tests for the prototype web server that stands in for DSH.
 *
 * Two rules, both about not touching what somebody actually uses:
 *
 *   1. no runtime directory means "stop", not "use ~/.dsh/db-mcp". A page that
 *      silently opens the real registry is one careless command away from an
 *      edit nobody meant to make, so the failure has to be loud and early.
 *   2. the import scan reads the directory it was given. The real DBeaver
 *      workspace holds live credentials; a demo must be able to run against a
 *      fabricated one, and this proves the flag is wired all the way through to
 *      the route that answers the panel.
 *
 * Both are exercised against the real server — the process, not the module's
 * source — because the exit status and stderr are part of the contract.
 */
import { spawn } from 'node:child_process'
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const serverFile = join(here, '..', 'ui', 'server.mjs')

let passed = 0
let failed = 0
const failures = []

function check(name, condition, detail) {
  if (condition) {
    passed += 1
    console.log(`  ok   ${name}`)
  } else {
    failed += 1
    failures.push(name + (detail ? ` — ${detail}` : ''))
    console.log(`  FAIL ${name}${detail ? ` — ${detail}` : ''}`)
  }
}

function sandbox() {
  const dir = mkdtempSync(join(tmpdir(), 'dbmcp-ui-'))
  return { dir, remove: () => rmSync(dir, { recursive: true, force: true }) }
}

/** Run the server until it exits or says where it listens. */
function run(args, env = {}) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [serverFile, ...args], {
      cwd: join(here, '..'),
      env: { ...process.env, ...env },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    let stdout = ''
    let stderr = ''
    let settled = false
    const finish = (code, signal) => {
      if (settled) return
      settled = true
      resolve({ code, signal, stdout, stderr })
    }
    child.stdout.on('data', (chunk) => {
      stdout += String(chunk)
      const match = /prototype ui: (http:\/\/\S+)/.exec(stdout)
      if (match) {
        child.kill()
        finish(0, 'listening')
        child.__url = match[1]
      }
    })
    child.stderr.on('data', (chunk) => {
      stderr += String(chunk)
    })
    child.on('exit', (code, signal) => finish(code, signal))
    setTimeout(() => {
      child.kill()
      finish(null, 'timeout')
    }, 20000)
    child.url = () => child.__url
  })
}

/** Start it and keep it running long enough to talk to. */
function start(args, env = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [serverFile, ...args], {
      cwd: join(here, '..'),
      env: { ...process.env, ...env },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    let stdout = ''
    let stderr = ''
    const timer = setTimeout(() => {
      child.kill()
      reject(new Error(`the server did not start: ${stderr || stdout}`))
    }, 30000)
    child.stdout.on('data', (chunk) => {
      stdout += String(chunk)
      const match = /prototype ui: (http:\/\/\S+)/.exec(stdout)
      if (match) {
        clearTimeout(timer)
        resolve({ child, url: match[1], stderr: () => stderr })
      }
    })
    child.stderr.on('data', (chunk) => {
      stderr += String(chunk)
    })
    child.on('exit', (code) => {
      clearTimeout(timer)
      reject(new Error(`the server exited ${code}: ${stderr}`))
    })
  })
}

function fakeDbeaver(dir) {
  /* A workspace laid out like the real one, with a connection nobody owns. */
  const general = join(dir, 'workspace6', 'General', '.dbeaver')
  mkdirSync(general, { recursive: true })
  writeFileSync(
    join(general, 'data-sources.json'),
    JSON.stringify({
      folders: {},
      connections: {
        'sqlite-1': {
          id: 'sqlite-1',
          name: 'sandbox',
          provider: 'sqlite',
          driver: 'sqlite_jdbc',
          configuration: { url: `jdbc:sqlite:${join(dir, 'sandbox.db')}` },
        },
      },
    }),
    'utf8',
  )
  return dir
}

async function main() {
  console.log('ui/server.mjs')

  /* --- 1. no runtime directory: refuse, do not assume ------------------- */
  {
    /* CI exports DB_MCP_RUNTIME for the whole job, and the server treats that
       variable as an explicit choice — so the "nothing was named" case has to
       clear it here rather than inherit the runner's. */
    const unnamed = { DB_MCP_RUNTIME: '' }
    const plain = await run([], unnamed)
    check('no --dir exits non-zero', plain.code !== 0, `code=${plain.code} signal=${plain.signal}`)
    check(
      'no --dir names the flag and the variable',
      /--dir/.test(plain.stderr) && /DB_MCP_RUNTIME/.test(plain.stderr),
      plain.stderr.trim().split('\n')[0],
    )
    check(
      'no --dir says why there is no default',
      /no default/.test(plain.stderr),
      plain.stderr.trim().split('\n')[0],
    )
    check('no --dir starts nothing', !/prototype ui:/.test(plain.stdout), plain.stdout.trim())
    check('no --dir prints nothing on stdout', plain.stdout.trim() === '', JSON.stringify(plain.stdout))

    const empty = await run(['--dir', ''], unnamed)
    check('an empty --dir is refused too', empty.code !== 0, `code=${empty.code}`)
  }

  /* --- 1b. the variable counts as naming it ----------------------------- */
  {
    const box = sandbox()
    const runtime = join(box.dir, 'runtime')
    mkdirSync(runtime, { recursive: true })
    let app
    try {
      app = await start([], { DB_MCP_RUNTIME: runtime, DB_MCP_TEST_STRICT: '' })
      check('DB_MCP_RUNTIME alone is enough to start', Boolean(app.url), app.url)
      const health = await (await fetch(`${app.url}plugins/db-mcp/api/health`)).json()
      check(
        'the variable decides the directory',
        JSON.stringify(health).includes(runtime.replace(/\\/g, '\\\\')),
        JSON.stringify(health).slice(0, 160),
      )
    } finally {
      if (app) app.child.kill()
      box.remove()
    }
  }

  /* --- 2. a fabricated DBeaver directory is what the scan reads --------- */
  {
    const box = sandbox()
    const runtime = join(box.dir, 'runtime')
    const workspace = fakeDbeaver(join(box.dir, 'dbeaver'))
    mkdirSync(runtime, { recursive: true })
    let app
    try {
      app = await start(['--dir', runtime, '--dbeaver', workspace])
      const answer = await fetch(`${app.url}plugins/db-mcp/api/dbeaver/scan`)
      const body = await answer.json()
      check('the route answers', answer.status === 200, `status=${answer.status}`)
      /* The response nests the rows: each file holds its connections. */
      const connections = (body.sources || []).flatMap((source) => source.connections || [])
      const names = connections.map((connection) => connection.name)
      check('the fabricated connection is listed', names.includes('sandbox'), JSON.stringify(names))
      check('nothing from the real workspace leaks in', connections.length === 1, JSON.stringify(names))
      check(
        'the imported-looking row is marked importable',
        connections.every((connection) => connection.importable !== false),
        JSON.stringify(connections.map((connection) => connection.importable)),
      )
      const roots = body.roots || []
      check(
        'the scan reports the fabricated root',
        roots.some((root) => String(root).includes('dbeaver')),
        JSON.stringify(roots),
      )
      check(
        'the shell is served from the same process',
        (await fetch(app.url)).status === 200,
      )
    } finally {
      if (app) app.child.kill()
      box.remove()
    }
  }

  /* --- 3. the runtime directory is the one that was named --------------- */
  {
    const box = sandbox()
    const runtime = join(box.dir, 'runtime')
    mkdirSync(runtime, { recursive: true })
    let app
    try {
      app = await start(['--dir', runtime])
      const listing = await (await fetch(`${app.url}plugins/db-mcp/api/datasources`)).json()
      check('an empty runtime starts with no sources', (listing.datasources || []).length === 0)
      const health = await (await fetch(`${app.url}plugins/db-mcp/api/health`)).json()
      check(
        'health names the runtime directory it was given',
        String(health.runtimeDir || health.dir || '').includes(runtime) ||
          JSON.stringify(health).includes(runtime.replace(/\\/g, '\\\\')),
        JSON.stringify(health).slice(0, 160),
      )
      const deps = await (await fetch(`${app.url}plugins/db-mcp/api/python/env`)).json()
      check(
        'the Python view names the same directory',
        JSON.stringify(deps).includes(runtime.replace(/\\/g, '\\\\')),
        JSON.stringify(deps).slice(0, 160),
      )
    } finally {
      if (app) app.child.kill()
      box.remove()
    }
  }

  console.log(`\n${passed} passed, ${failed} failed`)
  if (failed) {
    for (const line of failures) console.log(`  - ${line}`)
    process.exit(1)
  }
}

main().catch((error) => {
  console.log(`  FAIL unexpected: ${(error && error.stack) || error}`)
  process.exit(1)
})
