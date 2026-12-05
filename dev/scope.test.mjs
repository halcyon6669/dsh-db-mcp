/**
 * A conversation can be pinned to a subset of the panel's sources. The rule is
 * enforced on the Host, before a call leaves for the server, so it also covers
 * the multi-source tool: a fan-out must not be able to name a shard the
 * conversation was not granted.
 *
 * These cases pin the wording as well as the decision. A model that asked for an
 * out-of-scope source learns which identifier it got wrong, and the sentence it
 * reads is the same one the single-`datasource` path has always produced.
 */
import { applyScope } from '../src/tools.js'

const results = []
function check(name, condition, detail) {
  results.push({ name, ok: Boolean(condition), detail })
  console.log(`${condition ? 'ok  ' : 'FAIL'} ${name}`)
  if (!condition && detail) console.log(`     ${detail}`)
}

/* `applyScope` returns either `{args}` or `{error}`, and `{error}` is the tool
   result the agent receives — so the code and message sit one level deeper.
   Unwrapping here keeps every assertion about the wording, not the nesting. */
const refusal = (result) => (result && result.error && result.error.error) || null
const shown = (result) => JSON.stringify(result)

const ALLOWED = ['shard-a', 'shard-b']

// --- the single-source path, unchanged -------------------------------------

const single = applyScope(ALLOWED, 'execute_sql', { sql: 'select 1', datasource: 'shard-a' })
check('scope: an allowed source passes untouched', single.error === undefined && single.args.datasource === 'shard-a', shown(single))

const singleOut = applyScope(ALLOWED, 'execute_sql', { sql: 'select 1', datasource: 'shard-c' })
check('scope: a refused source names the id that was wrong', String(refusal(singleOut)?.message).includes('shard-c is out of scope'), shown(singleOut))
check(
  'scope: a refusal lists what the conversation may use',
  String(refusal(singleOut)?.message).includes('this conversation may only use: shard-a, shard-b'),
  shown(singleOut),
)
check('scope: a refusal is a user error, not a server fault', refusal(singleOut)?.code === 'user_error', shown(singleOut))

// A pinned conversation with exactly one source gets it injected, so a model
// that omitted the argument does not have to be corrected first.
const filled = applyScope(['shard-a'], 'execute_sql', { sql: 'select 1' })
check('scope: a single allowed source is injected when none was named', filled.error === undefined && filled.args?.datasource === 'shard-a', shown(filled))

// An inline connection bypasses the identifiers entirely, so it cannot be scoped.
const inline = applyScope(ALLOWED, 'test_connection', { kind: 'postgres', config: {} })
check('scope: an inline connection is refused on a scoped conversation', refusal(inline)?.code === 'user_error', shown(inline))
check(
  'scope: the inline refusal says to name an identifier instead',
  String(refusal(inline)?.message).includes('instead of an inline connection'),
  shown(inline),
)

const unnamed = applyScope(ALLOWED, 'execute_sql', { sql: 'select 1' })
check('scope: a scoped conversation with no named source is refused', refusal(unnamed)?.code === 'user_error', shown(unnamed))
check(
  'scope: that refusal asks for the `datasource` argument',
  String(refusal(unnamed)?.message).includes('name one of them with the `datasource` argument'),
  shown(unnamed),
)

// Scoping says nothing about which sources exist, so the one tool that reports
// them still answers.
const listing = applyScope(ALLOWED, 'list_datasources', {})
check('scope: list_datasources is never rewritten', listing.error === undefined && listing.args !== undefined, shown(listing))

check('scope: an unscoped conversation is left alone', applyScope(null, 'execute_sql', { datasource: 'anything' }).args.datasource === 'anything')

// --- the fan-out path ------------------------------------------------------

const fanOut = applyScope(ALLOWED, 'execute_sql_many', { sql: 'select 1', datasources: ['shard-a', 'shard-b'] })
check(
  'scope: a datasources array inside the allowed list passes unchanged',
  fanOut.error === undefined && fanOut.args.datasources.join(',') === 'shard-a,shard-b',
  shown(fanOut),
)
check('scope: an approved fan-out keeps its statement', fanOut.error === undefined && fanOut.args.sql === 'select 1', shown(fanOut))

const fanOutOut = applyScope(ALLOWED, 'execute_sql_many', { sql: 'select 1', datasources: ['shard-a', 'shard-c'] })
check('scope: an out-of-scope id in a datasources array is refused', refusal(fanOutOut)?.code === 'user_error', shown(fanOutOut))
check(
  'scope: the fan-out refusal names the id that was out of scope',
  String(refusal(fanOutOut)?.message).includes('shard-c is out of scope'),
  shown(fanOutOut),
)
check(
  'scope: the fan-out refusal names the offending id before the allowed ones',
  String(refusal(fanOutOut)?.message).indexOf('shard-c is out of scope') > 0 &&
    !String(refusal(fanOutOut)?.message).includes('shard-a is out of scope'),
  shown(fanOutOut),
)
check(
  'scope: the fan-out refusal lists what the conversation may use',
  String(refusal(fanOutOut)?.message).includes('this conversation may only use: shard-a, shard-b'),
  shown(fanOutOut),
)

/* Naming nothing is not "the conversation's default set". A fan-out that runs on
   sources nobody named is the widest run this tool has, and a scope exists to
   narrow — so the refusal is the answer, the same one the single-source path
   gives and the same sentence a group gets. */
const namelessFanOut = applyScope(ALLOWED, 'execute_sql_many', { sql: 'select 1' })
check(
  'scope: a fan-out that names no sources is refused',
  refusal(namelessFanOut)?.code === 'user_error',
  shown(namelessFanOut),
)
check(
  'scope: the nameless refusal asks for datasources',
  String(refusal(namelessFanOut)?.message).includes('name the sources explicitly with the `datasources` argument'),
  shown(namelessFanOut),
)

// A dropped identifier is worse than a refused one: `[123, '']` used to filter
// down to an empty list and then take the widening branch, so a call nobody
// could read ran on every allowed source.
const numberFanOut = applyScope(ALLOWED, 'execute_sql_many', { sql: 'select 1', datasources: [123] })
check('scope: a non-string id in a datasources array is refused', refusal(numberFanOut)?.code === 'user_error', shown(numberFanOut))
check(
  'scope: the non-string refusal says the argument takes identifiers',
  String(refusal(numberFanOut)?.message).includes('the `datasources` argument takes source identifiers'),
  shown(numberFanOut),
)
const blankFanOut = applyScope(ALLOWED, 'execute_sql_many', { sql: 'select 1', datasources: [''] })
check('scope: an empty-string id in a datasources array is refused', refusal(blankFanOut)?.code === 'user_error', shown(blankFanOut))

/* The identifiers go out trimmed — the scope check decided on the trimmed value,
   so sending the untrimmed one would be a different call than the one approved. */
const spacedFanOut = applyScope(ALLOWED, 'execute_sql_many', { sql: 'select 1', datasources: [' shard-a'] })
check('scope: an approved fan-out is sent trimmed', spacedFanOut.args?.datasources?.[0] === 'shard-a', shown(spacedFanOut))

// A group is a panel-side concept the conversation was never granted, so it
// cannot be resolved against the allowed list — the model must say which.
const grouped = applyScope(ALLOWED, 'execute_sql_many', { sql: 'select 1', group: 'gauss' })
check('scope: a group on a scoped conversation is refused', refusal(grouped)?.code === 'user_error', shown(grouped))
check(
  'scope: the group refusal asks for datasources instead',
  String(refusal(grouped)?.message).includes('name the sources explicitly with the `datasources` argument'),
  shown(grouped),
)

// A group alongside a granted array is the array that decides — the server reads
// it that way too — so the group is dropped rather than sent on to resolve
// against sources nobody approved.
const both = applyScope(ALLOWED, 'execute_sql_many', { sql: 'select 1', datasources: ['shard-a'], group: 'gauss' })
check(
  'scope: an approved array wins over a group',
  both.error === undefined && both.args.datasources.join(',') === 'shard-a' && both.args.group === undefined,
  shown(both),
)

const failed = results.filter((r) => !r.ok)
console.log(`\nscope.test: ${results.length - failed.length}/${results.length} passed`)
if (failed.length > 0) process.exit(1)
