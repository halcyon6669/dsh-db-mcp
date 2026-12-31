/**
 * The structure reply carries every schema, even the ones it had to cut.
 *
 * A reply holds at most 500 tables. `schemas` used to be derived from the table
 * list that survived the cut, so a schema whose tables all fell past it left no
 * trace: the tree showed only what was left and agreed with the cut, and a user
 * browsing a 3 000-table catalogue simply never saw most of it. The Python side
 * now reports the schemas of the whole catalogue; this file covers the Host
 * handing that through, and the older build that only sends tables.
 *
 * The decision is a pure function on purpose: a `/schema` route test would need
 * a live database, and the interesting part is what the Host keeps, not what it
 * asks.
 *
 *   node dev/schema-listing.test.mjs
 */
import { createHost } from '../src/host.js'

const results = []
function check(name, condition, detail) {
  results.push({ name, ok: Boolean(condition) })
  console.log(`${condition ? 'ok  ' : 'FAIL'} ${name}${detail ? ` — ${detail}` : ''}`)
}

const { schemaListing, toolFailureBody } = createHost({ dir: process.env.DB_MCP_RUNTIME || undefined, config: {} }).__test

/* ------------------------------------------- schemas outlive the table list */

{
  const reply = {
    tables: [{ schema: 'public', name: 'orders' }],
    schemas: ['archive', 'public', 'sales'],
    truncated: true,
    total: 1204,
  }
  const listed = schemaListing(reply)
  check(
    'a schema with no surviving table is still reported',
    listed.schemas.includes('archive') && listed.schemas.includes('sales'),
    JSON.stringify(listed.schemas),
  )
  check('the tables that did survive are kept as they came', listed.tables === reply.tables)
  check('the cut is reported', listed.truncated === true)
  check('the total is passed through', listed.total === 1204, String(listed.total))
}

/* --------------------------------------------- an older build sends no list */

{
  const listed = schemaListing({ tables: [{ schema: 'shop', name: 'orders' }, { schema: 'shop', name: 'items' }] })
  check(
    'without a schema list the schemas come off the tables, once each',
    listed.schemas.join(',') === 'shop',
    JSON.stringify(listed.schemas),
  )
  check('an older build cannot report a cut', listed.truncated === false)
  check('and the total is what it can see', listed.total === 2, String(listed.total))
}

/* ---------------------------------------------------------- awkward replies */

{
  check('a reply with no tables at all is not a crash', schemaListing({}).tables.length === 0)
  check('and it names no schema', schemaListing({}).schemas.length === 0)
  check('an empty schema list is not mistaken for "none"', schemaListing({ tables: [], schemas: [] }).schemas.length === 0)
  check(
    'a schema listed twice is reported once',
    schemaListing({ schemas: ['public', 'public'], tables: [] }).schemas.join(',') === 'public',
  )
  check(
    'a table without a schema does not invent one',
    schemaListing({ tables: [{ name: 'x' }] }).schemas.length === 0,
    JSON.stringify(schemaListing({ tables: [{ name: 'x' }] }).schemas),
  )
  check('a missing truncated flag reads as not cut', schemaListing({ tables: [] }).truncated === false)
  check('a negative total is not trusted', schemaListing({ tables: [], total: 'many' }).total === 0)
}

/* ------------------------------------------- nothing is hidden any more */

// An earlier build hid the engine's own schemas and described the hiding with
// `hiddenSchemas`/`allTotal`. Hiding is gone — the reply is the catalogue — so
// those fields must not come back as undefined-and-therefore-falsy cruft. A
// build that still sends them is ignored, not half-believed.

{
  const reply = {
    tables: [{ schema: 'pg_catalog', name: 'pg_class' }, { schema: 'public', name: 'orders' }],
    schemas: ['pg_catalog', 'public'],
    truncated: false,
    total: 2,
    system: false,
    hiddenSchemas: ['pg_toast'],
    hiddenTables: 312,
    allSchemas: ['pg_catalog', 'pg_toast', 'public'],
    allTotal: 313,
  }
  const listed = schemaListing(reply)
  check('the catalogue is reported as it came', listed.total === 2, String(listed.total))
  check('pg_catalog is an ordinary schema now', listed.schemas.includes('pg_catalog'))
  check('no hidden-schema field survives', listed.hiddenSchemas === undefined)
  check('no second total survives either', listed.allTotal === undefined)
  check('and no switch state is echoed', listed.system === undefined)
  check('the listing keeps exactly its four fields', Object.keys(listed).sort().join(',') === 'schemas,tables,total,truncated')
}

/* ------------------------------------- a refusal that carries the answer */

{
  const answered = toolFailureBody('describe_table', {
    isError: true,
    text: 'this call did not name a schema',
    value: {
      ok: false,
      error: { code: 'needs_schema', message: 'this call did not name a schema' },
      schemas: ['archive', 'sales'],
    },
  })
  check('the choices travel with the refusal', JSON.stringify(answered.schemas) === '["archive","sales"]', JSON.stringify(answered.schemas))
  check('and the failure is still a failure', answered.ok === false && answered.error.code === 'needs_schema')
  check('the tool is named, not guessed', answered.tool === 'describe_table')
}

{
  const plain = toolFailureBody('describe_table', { isError: true, text: 'the table does not exist', value: { ok: false, error: { code: 'not_found' } } })
  check('a refusal with nothing to carry adds nothing', plain.schemas === undefined && plain.ok === false)
  check('the plain text answer is kept', plain.message === 'the table does not exist', plain.message)
}

{
  const bare = toolFailureBody('describe_table', { isError: true })
  check('an error with no structured value is still a body', bare.ok === false && bare.error === null)
  check('and it says something a reader can act on', bare.message === 'the tool reported an error', bare.message)
}

/* --------------------------------------------------- the panel's own decision */

// What the tree draws is checked in `dev/render.test.mjs` against the bundled
// module, because `client.parts/app.js` is not a module — it is read as text and
// evaluated inside a `new Function` wrapper. This file stops at the Host.

const failed = results.filter((item) => !item.ok)
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`)
if (failed.length > 0) {
  for (const item of failed) console.log(`  failed: ${item.name}`)
  process.exit(1)
}
