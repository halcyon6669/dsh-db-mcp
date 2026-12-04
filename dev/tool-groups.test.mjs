/**
 * Every tool the Python server offers lands in exactly one group.
 *
 * The tools card used to be one flat list of twenty-two rows. Grouping it added
 * a way for a tool to go missing: a tool the server grows that nobody added to
 * `TOOL_GROUPS` would simply not be on the page, and "the switch is not there"
 * looks the same as "the switch does nothing". So the last group is the leftover
 * bucket, and the first check here is that the bucket is empty for the real
 * catalog — while the sharper checks pin the behaviour that keeps it honest when
 * it is not.
 *
 *   node dev/tool-groups.test.mjs
 */
import { groupTools, TOOL_GROUPS } from '../src/tools.js'

const results = []
function check(name, condition, detail) {
  results.push({ name, ok: Boolean(condition) })
  console.log(`${condition ? 'ok  ' : 'FAIL'} ${name}${detail ? ` — ${detail}` : ''}`)
}

const tool = (name, enabled = true) => ({ name, full: `mcp__db__${name}`, enabled })

/* --------------------------------------------- the real twenty-two, by name */

// The names the bridge publishes today. Copying them here rather than importing
// them keeps this file runnable without a Python child, and a rename shows up as
// a failure instead of silently landing in `other`.
const PUBLISHED = [
  'test_connection',
  'list_datasources',
  'list_tables',
  'describe_table',
  'list_edges',
  'propose_relation',
  'discover_relations',
  'mine_relations',
  'scan_code_relations',
  'feedback_relation',
  'set_relation_condition',
  'delete_edge',
  'trace_by_key',
  'list_scenes',
  'save_scene',
  'preview_aliases',
  'delete_scene',
  'sample_rows',
  'execute_sql',
  'execute_sql_many',
  'explain_query',
  'get_ddl',
]

{
  const groups = groupTools(PUBLISHED.map((name) => tool(name)))
  const covered = groups.flatMap((group) => group.tools)
  check(
    'every published tool is in a group',
    covered.length === PUBLISHED.length && PUBLISHED.every((name) => covered.includes(name)),
    `${covered.length} of ${PUBLISHED.length}`,
  )
  check(
    'no tool is listed twice',
    new Set(covered).size === covered.length,
    `${covered.length} entries, ${new Set(covered).size} distinct`,
  )
  check(
    'nothing falls into the leftover bucket',
    !groups.some((group) => group.id === 'other'),
    groups.map((group) => `${group.id}:${group.total}`).join(' '),
  )
  check(
    'the declared order is the order shown',
    groups.map((group) => group.id).join(',') === TOOL_GROUPS.map((group) => group.id).join(','),
    groups.map((group) => group.id).join(','),
  )
}

/* ------------------------------------------------------- counts the page shows */

{
  const groups = groupTools([
    tool('test_connection', true),
    tool('list_datasources', false),
    tool('list_tables', true),
  ])
  const connection = groups.find((group) => group.id === 'connection')
  check('a group counts only the tools that are on', connection.count === 1, String(connection.count))
  check('a group still knows how many it holds', connection.total === 2, String(connection.total))
  check('a group with nothing published is dropped', !groups.some((group) => group.id === 'query'))
}

/* ---------------------------------------------------- what the bucket is for */

{
  // A server newer than this panel. The unknown tool must still be reachable.
  const groups = groupTools([tool('test_connection'), tool('vacuum_analyse')])
  const other = groups.find((group) => group.id === 'other')
  check('an ungrouped tool is kept, not dropped', Boolean(other) && other.tools.includes('vacuum_analyse'))
  check('the leftover bucket comes last', groups[groups.length - 1].id === 'other', groups.map((group) => group.id).join(','))
}

{
  // A group that names a tool this server does not have: the row is simply not
  // there, and the other tools in the group still show.
  const groups = groupTools([tool('propose_relation')])
  const graph = groups.find((group) => group.id === 'graph')
  check('a group survives its missing members', Boolean(graph) && graph.total === 1, JSON.stringify(graph))
}

{
  // Nothing enabled anywhere: every group reports zero, none is dropped.
  const groups = groupTools(TOOL_GROUPS.flatMap((group) => group.tools.map((name) => tool(name, false))))
  check('a fully disabled catalog still lists every group', groups.length === TOOL_GROUPS.length, String(groups.length))
  check('and every group reports zero on', groups.every((group) => group.count === 0))
}

{
  const groups = groupTools([])
  check('an empty catalog groups to nothing', groups.length === 0, JSON.stringify(groups))
}

/* ------------------------------------------------------- the declaration itself */

{
  const names = TOOL_GROUPS.flatMap((group) => group.tools)
  check(
    'a tool is declared once',
    new Set(names).size === names.length,
    names.filter((name, index) => names.indexOf(name) !== index).join(', ') || 'none repeated',
  )
  check(
    'every declared tool is one the server publishes',
    names.every((name) => PUBLISHED.includes(name)),
    names.filter((name) => !PUBLISHED.includes(name)).join(', ') || 'all known',
  )
  check(
    'every published tool is declared',
    PUBLISHED.every((name) => names.includes(name)),
    PUBLISHED.filter((name) => !names.includes(name)).join(', ') || 'all declared',
  )
  check(
    'group ids are unique',
    new Set(TOOL_GROUPS.map((group) => group.id)).size === TOOL_GROUPS.length,
  )
}

const failed = results.filter((result) => !result.ok)
console.log(`\ntool-groups.test: ${results.length - failed.length}/${results.length} passed`)
process.exit(failed.length === 0 ? 0 : 1)
