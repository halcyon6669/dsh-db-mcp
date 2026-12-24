/**
 * Integration test for the Python MCP server, driven through the same client the
 * plugin uses. Requires a Python with the server's dependencies: the runtime
 * venv created by `POST /api/mcp/start`, or whatever the runner provides.
 *
 *   node dev/mcp.test.mjs
 */
import { existsSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { McpClient } from '../src/mcp.js'
import { renderResult } from '../src/tools.js'
import { requireTestPython, runtimeDirectory } from './python.mjs'

const packageDir = dirname(dirname(fileURLToPath(import.meta.url)))
const runtimeDir = runtimeDirectory()
const python = requireTestPython('mcp')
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

/** The demo Oracle container is not always running; a closed port is a skip, not a failure. */
async function reachable(host, port) {
  const { Socket } = await import('node:net')
  return await new Promise((resolve) => {
    const socket = new Socket()
    const done = (value) => {
      socket.destroy()
      resolve(value)
    }
    socket.setTimeout(1500)
    socket.once('connect', () => done(true))
    socket.once('timeout', () => done(false))
    socket.once('error', () => done(false))
    socket.connect(port, host)
  })
}

const client = new McpClient({
  command: python,
  args: [entry],
  cwd: join(packageDir, 'server'),
  env: { PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1', DB_MCP_RUNTIME: runtimeDir },
})

try {
  await client.start()
  check('initialize handshake', client.serverInfo !== null, JSON.stringify(client.serverInfo))
  const names = client.tools.map((tool) => tool.name).sort()
  check(
    'twenty-three tools listed',
    names.length === 23 && names.includes('test_connection') && names.includes('get_ddl') && names.includes('verify_relation') && names.includes('profile_relations'),
    names.join(', '),
  )
  check(
    'tool names',
    [
      'describe_table',
      'explain_query',
      'list_datasources',
      'list_tables',
      'list_edges',
      'propose_relation',
      'verify_relation',
      'profile_relations',
      'discover_relations',
      'mine_relations',
      'trace_by_key',
      'feedback_relation',
      'list_scenes',
      'save_scene',
      'delete_scene',
      'preview_aliases',
      'set_relation_condition',
      'delete_edge',
      'execute_sql',
      'execute_sql_many',
      'sample_rows',
    ].every((name) => names.includes(name)),
    names.join(', '),
  )
  check('list_relations is gone', !names.includes('list_relations'), names.join(', '))

  // A business question should start at the saved scenes. The guidance is
  // attached to the published tool description in src/tools.js (the DSH agent
  // catalog), not to the raw Python server's tools this client sees.
  const toolsSource = readFileSync(join(packageDir, 'src', 'tools.js'), 'utf8')
  check(
    'trace_by_key says to look at scenes first',
    /list_scenes/.test(toolsSource) &&
      /pass its name as `scene`/.test(toolsSource) &&
      /trace_by_key/.test(toolsSource.slice(toolsSource.indexOf('const scenes ='))),
  )

  // The scene save route must hand the business keys through as an object. It
  // once checked `Array.isArray(aliases)`, which silently dropped every key on
  // its way from the panel to the store.
  const hostSource = readFileSync(join(packageDir, 'src', 'host.js'), 'utf8')
  check(
    'the scene save route forwards business keys as an object',
    /aliases:\s*[\s\S]{0,240}typeof payload\.aliases === "object"[\s\S]{0,80}!Array\.isArray\(payload\.aliases\)/.test(
      hostSource,
    ) && /input_alias: typeof payload\.input_alias === "string"/.test(hostSource),
  )

  // Sharing is a Host-only feature: no MCP tool is added, so the Host reaches
  // the pure bundle functions through a thin stdin/stdout CLI. Check the routes
  // and the CLI wiring at source level (no extra MCP tool may appear).
  check(
    'no bundle MCP tool was added',
    !names.some((name) => /bundle/i.test(name)),
    names.join(', '),
  )
  check(
    'the bundle routes are wired through the Python CLI',
    [
      '/bundle/export',
      '/bundle/preview',
      '/bundle/import',
      '/bundle/undo',
      'bundle_cli.py',
      'sameOrigin(request)',
    ].every((token) => hostSource.includes(token)) &&
      /"op":\s*"export"|op:\s*"export"/.test(hostSource),
  )
  check(
    'a preview happens before an import writes anything',
    // The spec allows either a dryRun flag on /bundle/import OR a separate
    // /bundle/preview route; the panel uses the preview route.
    (/dryRun/.test(hostSource) && /\/bundle\/import/.test(hostSource)) ||
      (/\/bundle\/preview/.test(hostSource) && /op:\s*isPreview\s*\?\s*["']preview["']/.test(hostSource)),
  )
  check(
    'the bundle routes forward the preview revision and no sender trust toggle',
    !/respectStatus/.test(hostSource) &&
      /expectedRevision: payload\.expectedRevision/.test(hostSource) &&
      /callBundleCli\(\{[\s\S]{0,240}op: isPreview \? "preview" : "import",[\s\S]{0,240}expectedRevision: payload\.expectedRevision/.test(hostSource),
  )

  const sources = await client.callTool('list_datasources', {})
  check('list_datasources ok', sources.parsed?.ok === true, sources.text?.slice(0, 300))
  const sqlite = sources.parsed?.datasources?.find((source) => source.kind === 'sqlite')
  if (!sqlite) {
    skip += 1
    console.log('  skip a sqlite source is registered — no sqlite source in this runtime (register one to exercise the query checks)')
  }

  if (sqlite) {
    const tables = await client.callTool('list_tables', { datasource: sqlite.id })
    check('list_tables ok', tables.parsed?.ok === true, tables.text?.slice(0, 300))
    const first = tables.parsed?.tables?.[0]
    check('tables returned', Boolean(first), JSON.stringify(tables.parsed?.tables?.slice(0, 5)))
    check('render produces a table listing', typeof renderResult(tables.parsed) === 'string' && renderResult(tables.parsed).length > 0)

    if (first) {
      const described = await client.callTool('describe_table', { datasource: sqlite.id, table: first.name })
      check('describe_table ok', described.parsed?.ok === true, described.text?.slice(0, 300))
      check('columns found', (described.parsed?.columns ?? []).length > 0)

      const sample = await client.callTool('sample_rows', { datasource: sqlite.id, table: first.name, limit: 3 })
      check('sample_rows ok', sample.parsed?.ok === true, sample.text?.slice(0, 300))
    }

    const query = await client.callTool('execute_sql', { datasource: sqlite.id, sql: 'select count(*) as n from sqlite_master', max_rows: 5 })
    check('execute_sql ok', query.parsed?.ok === true, query.text?.slice(0, 300))
    check('query returned a count', Array.isArray(query.parsed?.rows) && query.parsed.rows.length === 1, JSON.stringify(query.parsed?.rows))

    const blocked = await client.callTool('execute_sql', { datasource: sqlite.id, sql: 'delete from sqlite_master', max_rows: 5 })
    check('write refused on read-only source', blocked.parsed?.ok === false && blocked.parsed?.error?.code === 'user_error', blocked.text?.slice(0, 300))

    const unknown = await client.callTool('list_tables', { datasource: 'no-such-source' })
    check('unknown datasource reported', unknown.parsed?.ok === false && unknown.parsed?.error?.code === 'user_error', unknown.text?.slice(0, 300))

    const probe = await client.callTool('test_connection', { datasource: sqlite.id })
    check('test_connection logs in to SQLite', probe.parsed?.ok === true && /SQLite/i.test(String(probe.parsed?.message)), probe.text?.slice(0, 300))
  }

  const oracle = sources.parsed?.datasources?.find((source) => source.kind === 'oracle')
  if (oracle) {
    const match = /^([^:]+):(\d+)/.exec(String(oracle.target || ''))
    const host = match ? match[1] : '127.0.0.1'
    const port = match ? Number(match[2]) : 1521
    if (await reachable(host, port)) {
      const probe = await client.callTool('test_connection', { datasource: oracle.id })
      check(
        'test_connection logs in to Oracle',
        probe.parsed?.ok === true && /Oracle/i.test(String(probe.parsed?.message)),
        probe.text?.slice(0, 300),
      )
      if (probe.parsed?.ok) {
        const rows = await client.callTool('execute_sql', { datasource: oracle.id, sql: 'select 1 as n from dual', max_rows: 3 })
        check('Oracle query returns a row', rows.parsed?.ok === true && rows.parsed?.rows?.length === 1, rows.text?.slice(0, 300))
      }
    } else {
      skip += 1
      console.log(`  skip test_connection logs in to Oracle —${host}:${port} is not listening (start the demo container)`)
    }

    const inline = await client.callTool('test_connection', {
      kind: 'oracle',
      config: { host: '127.0.0.1', port: 1, serviceName: 'NOPE', user: 'nobody' },
      password: 'wrong',
    })
    check(
      'test_connection reports a real login failure',
      inline.parsed?.ok === false && inline.parsed?.error?.code === 'db_error',
      inline.text?.slice(0, 300),
    )
  }
} catch (error) {
  fail += 1
  console.log(`  FAIL server start —${error?.stack || error}`)
} finally {
  await client.stop()
}

console.log(`\n${pass} passed, ${fail} failed${skip ? `, ${skip} skipped` : ''}`)
process.exit(fail === 0 ? 0 : 1)
