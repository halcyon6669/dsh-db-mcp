/**
 * The bundled `db-relations-from-code` skill provider.
 *
 * The skill body lives in this package, at `skills/db-relations-from-code/`, and
 * this module is the one thing that puts it in front of an agent. Two reasons it
 * is a provider rather than a directory the filesystem provider already scans:
 *
 *   - `npm install` puts the package in `node_modules`, and no skill root points
 *     there. A body that only a checkout can see would reach the author and
 *     nobody else.
 *   - One copy, not two. A second copy under `.dsh/skills` or `.agents/skills`
 *     would be the one that wins (rank 100/500 against this one's 600), so
 *     editing the shipped file would appear to do nothing and "which copy is
 *     live" would be a question every time.
 *
 * The file keeps its YAML frontmatter, so it is still a valid standalone skill
 * for anyone who copies it into a skill root; the frontmatter is stripped here
 * because `name` and `description` already reach the model through the catalog,
 * and repeating a 982-character description inside the body is noise. The file
 * therefore stays the single source for all three fields.
 *
 * @module dsh-db-mcp/skill
 */

import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'

/** Name this provider registers under in `ctx.skills`. */
export const PROVIDER_NAME = 'db-mcp'

/** The skill's kebab-case name, and the directory that holds it. */
export const SKILL_NAME = 'db-relations-from-code'

/**
 * Precedence for a duplicate name inside one registry layer: lower wins.
 *
 * 600 is the rank a packaged provider takes, which is above every local root
 * (`project-dsh` 100 through `user-agents` 500). Deliberate — someone who keeps
 * an edited copy in `.agents/skills` keeps the copy they edited, and this one is
 * the fallback rather than the winner.
 */
export const SKILL_RANK = 600

const SKILL_DIR = new URL('../skills/db-relations-from-code/', import.meta.url)
const SKILL_FILE = new URL('SKILL.md', SKILL_DIR)

/** Base the loaded body's relative paths (`references/entry-points.md`) resolve against. */
export const RESOURCE_BASE = Object.freeze({
  kind: 'directory',
  path: fileURLToPath(SKILL_DIR),
})

/** Absolute path of the instruction file, for consumers that want to open it. */
export const SKILL_PATH = fileURLToPath(SKILL_FILE)

const INVOCATION = Object.freeze({ modelInvocable: true, userInvocable: true })

/** The public skill-name grammar, so a mistyped frontmatter name cannot reach the registry. */
const NAME_PATTERN = /^[a-z0-9]+(?:-[a-z0-9]+)*$/

/**
 * Split a skill file into its frontmatter fields and the body the model reads.
 *
 * Only the flat `key: value` subset is handled — that is all this file uses, and
 * a YAML parser is a runtime dependency this plugin does not otherwise have. A
 * folded value (continuation lines indented under the key) is joined with single
 * spaces so a description wrapped for readability still arrives whole.
 *
 * @param {string} text - the file's contents, with or without a BOM, CRLF or LF.
 * @returns {{ fields: Record<string, string>, body: string }} parsed fields and the remaining body.
 */
export function splitFrontmatter(text) {
  const normal = text.replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n')
  const lines = normal.split('\n')
  if (lines[0].trim() !== '---') return { fields: {}, body: normal }

  let close = -1
  for (let index = 1; index < lines.length; index += 1) {
    if (lines[index].trim() === '---') {
      close = index
      break
    }
  }
  // An opening delimiter with no closing one is not frontmatter; serving the file
  // whole is the safer read, because a body that begins with a stray `---` would
  // otherwise be swallowed.
  if (close < 0) return { fields: {}, body: normal }

  const fields = {}
  let key = null
  for (const line of lines.slice(1, close)) {
    const match = /^([A-Za-z][\w-]*):[ \t]*(.*)$/.exec(line)
    if (match) {
      key = match[1]
      fields[key] = match[2].trim()
      continue
    }
    if (key !== null && /^[ \t]+\S/.test(line)) {
      fields[key] = `${fields[key]} ${line.trim()}`.trim()
    }
  }
  return { fields, body: lines.slice(close + 1).join('\n').replace(/^\n+/, '') }
}

/**
 * Read the skill file and return what the catalog and the body need.
 *
 * Every failure — a missing file, an unreadable one, no description, a name the
 * registry would reject — returns `null` instead of throwing. A throw inside
 * `list()` fails the *whole* skill catalog, so one broken body would take every
 * other skill down with it; returning nothing costs only this skill.
 *
 * @returns {Promise<{ name: string, description: string, body: string } | null>} the parsed skill, or null.
 */
async function readSkill() {
  let text
  try {
    text = await readFile(SKILL_FILE, 'utf8')
  } catch {
    return null
  }
  const { fields, body } = splitFrontmatter(text)
  const name = (fields.name || SKILL_NAME).trim()
  const description = (fields.description || '').trim()
  if (!NAME_PATTERN.test(name) || description === '' || body.trim() === '') return null
  return { name, description, body }
}

/**
 * Build the provider `ctx.skills.registerProvider()` expects.
 *
 * `list()` reads the file so the catalog can never describe a different skill
 * than the one `get()` serves. `get()` reads it again rather than caching: the
 * registry caches no definitions, the file is 23 KB, and a body edited on disk
 * then takes effect on the next invocation instead of on the next restart. What
 * does go stale is a *description* edit, which the catalog only picks up at the
 * next `skills/change` or restart — the body, which is what the model acts on,
 * is always current.
 *
 * @returns {import('@deepseek-ai/dsh-skill').SkillProvider} the provider instance.
 */
export function createProvider() {
  const describe = (skill) => ({
    name: skill.name,
    description: skill.description,
    invocation: INVOCATION,
    source: 'bundled',
    provider: PROVIDER_NAME,
    resourceBase: RESOURCE_BASE,
    path: SKILL_PATH,
  })

  return {
    name: PROVIDER_NAME,
    async list() {
      const skill = await readSkill()
      if (skill === null) return []
      return [{ ...describe(skill), rank: SKILL_RANK, locator: SKILL_FILE.href }]
    },
    async get() {
      const skill = await readSkill()
      if (skill === null) return undefined
      return { ...describe(skill), content: skill.body }
    },
  }
}
