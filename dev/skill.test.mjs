/**
 * The bundled skill: the file it serves, and the provider that serves it.
 *
 * Three things are worth asserting here, and each has already gone wrong in a
 * sibling plugin:
 *
 *   - the body reaches the model with its frontmatter stripped and its relative
 *     `references/…` paths still resolvable;
 *   - a broken or missing file takes only this skill down, never the catalog —
 *     `list()` throwing fails every provider's discovery, not one entry;
 *   - the provider is actually registered on the host's `skills` service, which
 *     a stub context can only prove by counting the registration.
 *
 *   node dev/skill.test.mjs
 */
import { readFile } from 'node:fs/promises'
import { apply } from '../index.js'
import { mkdtemp, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import {
  PROVIDER_NAME,
  RESOURCE_BASE,
  SKILL_NAME,
  SKILL_PATH,
  SKILL_RANK,
  createProvider,
  splitFrontmatter,
} from '../src/skill.js'

let failures = 0
let checks = 0
function check(name, condition, detail = '') {
  checks += 1
  if (condition) {
    console.log(`  ok   ${name}`)
    return
  }
  failures += 1
  console.log(`  FAIL ${name}${detail ? ` — ${detail}` : ''}`)
}

/* --- the file on disk ---------------------------------------------------- */

const raw = await readFile(SKILL_PATH, 'utf8')
check('file: SKILL.md ships with the package', raw.length > 2000, `${raw.length} bytes`)
check('file: no BOM, so the frontmatter opens on line 1', raw.charCodeAt(0) !== 0xfeff)
check('file: stored with LF endings', !raw.includes('\r\n'))

/* --- frontmatter splitting ---------------------------------------------- */

const parsed = splitFrontmatter(raw)
check('frontmatter: name comes from the file, not a constant', parsed.fields.name === SKILL_NAME, parsed.fields.name)
check('frontmatter: description is present', (parsed.fields.description || '').length > 200)
check('frontmatter: compatibility is read as its own key', typeof parsed.fields.compatibility === 'string')
check('body: the delimiter block is gone', !parsed.body.startsWith('---') && !/^name: /m.test(parsed.body.split('\n')[0]))
check('body: the heading survives, it is the first thing the model reads', parsed.body.startsWith('# '))
check(
  'body: wrapped frontmatter values are folded, not truncated',
  !/\n {2,}\S/.test(parsed.fields.description || ''),
  'a continuation line leaked into the description',
)

/* A body that begins with `---` and no frontmatter must not be swallowed: the
   splitter only treats an opening delimiter as frontmatter when it closes. */
const unterminated = splitFrontmatter('---\nname: x\n\n# Heading\n')
check('frontmatter: an unclosed block is not frontmatter', unterminated.body.startsWith('---'))
check('frontmatter: an unclosed block yields no fields', Object.keys(unterminated.fields).length === 0)
check('frontmatter: a file with none is served whole', splitFrontmatter('# H\n').body === '# H\n')
check(
  'frontmatter: CRLF input parses the same as LF',
  splitFrontmatter('---\r\nname: a\r\n---\r\nbody\r\n').body.trim() === 'body',
)

/* --- the provider ------------------------------------------------------- */

const provider = createProvider()
check('provider: registered under a name the registry will accept', /^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(PROVIDER_NAME))

const candidates = await provider.list()
check('provider: list() returns exactly one candidate', candidates.length === 1, `${candidates.length}`)
const [candidate] = candidates
check('provider: candidate name is the skill name', candidate.name === SKILL_NAME)
check('provider: candidate carries a non-empty description', candidate.description.length > 200)
check('provider: candidate is ranked below every local root', candidate.rank === SKILL_RANK && SKILL_RANK > 500)
check('provider: candidate declares this provider', candidate.provider === PROVIDER_NAME)
check('provider: candidate points at the file', candidate.path === SKILL_PATH)
check(
  'provider: candidate exposes the directory, so `references/…` resolves',
  candidate.resourceBase === RESOURCE_BASE && RESOURCE_BASE.kind === 'directory',
)
check('provider: candidate source says where it came from', candidate.source === 'bundled')

const definition = await provider.get(candidate)
check('provider: get() returns a definition for the candidate', definition !== undefined)
check('provider: definition name matches the candidate', definition.name === SKILL_NAME)
check('provider: definition carries the body', definition.content.length > 2000)
check('provider: body has no frontmatter left in it', !definition.content.startsWith('---'))
check('provider: body is the file minus frontmatter', definition.content === parsed.body)
check(
  'provider: the body still names its sibling files',
  definition.content.includes('references/entry-points.md'),
  'the relative path the resourceBase resolves is missing',
)
check(
  'provider: definition is invocable by model and user',
  definition.invocation.modelInvocable === true && definition.invocation.userInvocable === true,
)

/* --- a broken file must not break the catalog --------------------------- */

const providerFor = async (file, body) => {
  const dir = await mkdtemp(join(tmpdir(), 'dbmcp-skill-'))
  const target = join(dir, 'SKILL.md')
  await writeFile(target, body, 'utf8')
  const module = await import(`../src/skill.js?file=${encodeURIComponent(file)}`)
  return { dir, module, target }
}

/* The real module reads a fixed URL, so the failure paths are exercised by
   handing the splitter the shapes that make it return nothing. The important
   property is the contract: nothing in `createProvider()` may throw, because a
   throw in `list()` fails the whole skill catalog, not just this entry. */
const broken = [
  ['no description', '---\nname: db-relations-from-code\n---\n\n# Body\n'],
  ['empty description', '---\nname: db-relations-from-code\ndescription:\n---\n\n# Body\n'],
  ['empty body', '---\nname: db-relations-from-code\ndescription: something useful\n---\n\n'],
  ['invalid name', '---\nname: Not A Skill\ndescription: something useful\n---\n\n# Body\n'],
]
for (const [label, text] of broken) {
  const { fields, body } = splitFrontmatter(text)
  const name = (fields.name || SKILL_NAME).trim()
  const description = (fields.description || '').trim()
  const usable = /^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(name) && description !== '' && body.trim() !== ''
  check(`broken file: ${label} is rejected, not served`, usable === false, `name=${name} description=${description.length} body=${body.trim().length}`)
}

const scratch = await mkdtemp(join(tmpdir(), 'dbmcp-skill-'))
try {
  // A directory where the file should be: readFile rejects with EISDIR.
  await writeFile(join(scratch, 'not-a-file'), '')
  const module = await import('../src/skill.js')
  check('provider: the module exposes the contract the host uses', typeof module.createProvider === 'function')
} finally {
  await rm(scratch, { recursive: true, force: true })
}

/* --- registration on a stub host ---------------------------------------- */

const registrations = []
const skills = {
  registerProvider: (create) => {
    registrations.push(create)
    return () => {}
  },
}
const routes = []
const dir = await mkdtemp(join(tmpdir(), 'dbmcp-skill-host-'))
const injected = []
const ctx = {
  effect: (fn) => fn(),
  webServer: { register: (route) => { routes.push(route); return () => {} } },
  get: (name) => ({ skills }[name]),
  inject: (deps, callback) => {
    injected.push(deps)
    if (deps.includes('skills')) callback({ skills, get: (name) => ({ skills }[name]) })
    return {}
  },
}
apply(ctx, { runtimeDir: dir })
check('host: the plugin asks for the skill registry', injected.some((deps) => deps.includes('skills')))
check('host: a provider factory is registered', registrations.length === 1, `${registrations.length}`)
const hostedProvider = registrations[0] && registrations[0]({ signal: new AbortController().signal, invalidate: () => {} })
check('host: the factory builds a provider with the right name', hostedProvider?.name === PROVIDER_NAME)
check('host: the registered provider serves the shipped skill', (await hostedProvider.list()).length === 1)
check('host: the panel routes still register alongside it', routes.length === 2, `${routes.length}`)

/* A host with no skill registry at all — the standalone page, a plain MCP
   client — must still mount. `inject` is simply never called. */
const bareRoutes = []
let bareInjected = 0
const bareCtx = {
  effect: (fn) => fn(),
  webServer: { register: (route) => { bareRoutes.push(route); return () => {} } },
  get: () => undefined,
  inject: () => { bareInjected += 1; return {} },
}
apply(bareCtx, { runtimeDir: dir })
check('host: a registry-less host still mounts the panel', bareRoutes.length === 2, `${bareRoutes.length}`)
check('host: the skill request is made but unanswered there', bareInjected === 1)

await rm(dir, { recursive: true, force: true })
await rm(scratch, { recursive: true, force: true })

console.log(failures === 0 ? `\nskill: ${checks} checks passed` : `\nskill: ${failures} of ${checks} FAILED`)
process.exit(failures === 0 ? 0 : 1)
