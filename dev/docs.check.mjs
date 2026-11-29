/**
 * Structural check for the Markdown docs: balanced code fences, tables whose rows
 * agree on their column count, relative links that point at real files, and no
 * text that was re-decoded through the wrong code page.
 *
 *   node dev/docs.check.mjs
 */
import { existsSync, readFileSync, readdirSync } from 'node:fs'
import { dirname, join, relative, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const files = ['README.md', 'README.zh.md', 'CHANGELOG.md', ...readdirSync(join(root, 'docs')).filter((name) => name.endsWith('.md')).map((name) => `docs/${name}`)]

const problems = []
const checked = []
const links = []

/**
 * Text that was re-decoded through the wrong code page.
 *
 * `docs/development.md` once carried five em dashes and an ellipsis that had been
 * read as cp936 (GBK) and written back as UTF-8: the three bytes of an em dash
 * (`E2 80 94`) became `U+9225` plus a replacement, and an ellipsis became
 * `U+9225` plus a private-use code point. Nothing this repository writes has a
 * reason to contain `U+9225` or any `U+E000`-`U+F8FF` private-use character, so
 * both are treated as damage. `U+951F` is the other half of the same accident: it
 * is what `EF BF BD` becomes when a replacement character is read as GBK, i.e.
 * what a second pass over already-broken text produces. A bare `U+FFFD` is
 * checked too.
 *
 * This is a backstop, not a proof: it catches the shapes this accident actually
 * produced, and it does not enumerate every residue a GBK round trip can leave
 * behind. Other Chinese-looking debris (`锛`, `銆`, `鈥` inside a longer run, the
 * paired quotes `鈥淲`/`鈥濃`) is not listed, and neither is damage that happens to
 * look like ordinary text. A green run means "none of the known markers", not
 * "the file is certainly intact" — which is why the rule that matters is the one
 * in `docs/development.md`: write these files as explicit UTF-8, with an editor,
 * and there is nothing to detect afterwards.
 *
 * Code-fenced blocks are exempt: a fence may legitimately show one of these
 * characters while documenting this very rule. The failure message says so, so a
 * reader is not left wondering why their fenced example did not trip it.
 *
 * The characters are written as escapes here so that this file does not itself
 * contain the text it rejects.
 */
const GARBLE = [
  { char: '\u9225', name: 'U+9225', why: 'an em dash or ellipsis re-decoded as GBK' },
  { char: '\u951f', name: 'U+951F', why: 'EF BF BD re-decoded as GBK — damage on top of damage' },
  { char: '\uFFFD', name: 'U+FFFD', why: 'a replacement character — text was lost before it was written' },
]
const PRIVATE_USE = /[\uE000-\uF8FF]/

/** Which line is damaged, if any. Fences are handled by the caller. */
function garbleIn(line) {
  const found = []
  for (const { char, name, why } of GARBLE) {
    if (line.includes(char)) found.push({ name, why })
  }
  const stray = line.match(PRIVATE_USE)
  if (stray) {
    found.push({
      name: `U+${stray[0].codePointAt(0).toString(16).toUpperCase()}`,
      why: 'a private-use character, the tail of a re-decoded em dash or ellipsis',
    })
  }
  return found
}

/**
 * A detector that quietly stopped matching would be worse than none: the docs
 * would read as clean while the damage stayed. So it is checked first, against
 * strings taken from the incident and against the text they replaced.
 */
function selfTest() {
  const cases = [
    ['the four spots with an em dash', 'pages \u9225?the file layout', 1],
    ['the spot with an ellipsis', 'minimumReleaseAgeExclude \u9225\ue6c6 when', 2],
    ['the private-use tail alone', 'a \ue6c6 b', 1],
    ['damage on top of damage', 'text \u951f\u951f here', 1],
    ['a replacement character', 'a \ufffd b', 1],
    ['the text these replaced', 'pages — the file layout … done', 0],
    ['ordinary Chinese and punctuation', '订单到收款 — 「引用」 123', 0],
    ['plain ascii', 'nothing to see', 0],
  ]
  const wrong = []
  for (const [label, line, expected] of cases) {
    const found = garbleIn(line).length
    if (found !== expected) wrong.push(`${label}: found ${found}, expected ${expected}`)
  }
  if (wrong.length) {
    problems.push(`the garble detector is broken — ${wrong.join('; ')}`)
  } else {
    console.log(`ok   garble detector — ${cases.length} case(s) classified as expected`)
  }
}

selfTest()

/** Fenced blocks are skipped for tables and links; they only need to balance. */
function cellCount(row) {
  // Escaped pipes (\|) and pipes inside inline code are content, not separators.
  let count = 0
  let code = false
  for (const [index] of [...row].entries()) {
    const char = row[index]
    if (char === '`') code = !code
    if (char === '\\') continue
    if (char !== '|' || code) continue
    if (index > 0 && row[index - 1] === '\\') continue
    count += 1
  }
  return count
}

function inspect(file) {
  const text = readFileSync(join(root, file), 'utf8')
  if (text.charCodeAt(0) === 0xfeff) problems.push(`${file}: starts with a byte-order mark`)
  const lines = text.split('\n')
  let fence = null
  let table = null
  lines.forEach((line, index) => {
    const where = `${file}:${index + 1}`
    const trimmed = line.trim()
    if (trimmed.startsWith('```')) {
      if (fence === null) {
        fence = trimmed
      } else if (trimmed === fence || trimmed === '```') {
        fence = null
      } else {
        problems.push(`${where}: closing fence ${trimmed} does not match ${fence}`)
        fence = null
      }
      table = null
      return
    }
    if (fence !== null) return
    for (const { name, why } of garbleIn(line)) {
      problems.push(`${where}: ${name} — ${why} (code-fenced examples are not checked; this line is outside one)`)
    }
    if (trimmed.startsWith('|') && trimmed.endsWith('|')) {
      const cells = cellCount(trimmed) - 1
      if (table === null) {
        table = cells
      } else if (cells !== table) {
        problems.push(`${where}: table row has ${cells} cells, header has ${table}`)
      }
      return
    }
    if (table !== null && trimmed !== '') table = null
    for (const match of line.matchAll(/\[[^\]]*\]\(([^)\s]+)\)/g)) {
      const target = match[1]
      if (/^[a-z]+:/i.test(target) || target.startsWith('#')) continue
      links.push({ file, where, target })
    }
  })
  if (fence !== null) problems.push(`${file}: unclosed code fence ${fence}`)
  checked.push({ file, lines: lines.length, links: links.filter((entry) => entry.file === file).length })
}

for (const file of files) inspect(file)

/**
 * The README tool tables must list exactly the tools an agent can call. Two counts
 * are in play and are deliberately different:
 *   - 21 = Python MCP tools from server/main.py (`mcp__db__*` via @mcp.tool()).
 *   - 22 = those 21 plus the Host-native `session_scope` registered in src/tools.js.
 * The README tables use the 22 figure (an agent can call all of them); the bundle
 * sharing CLI adds no MCP tool, so neither count changes when bundles are shared.
 * Deriving both sides keeps the tables from drifting when a tool is added or removed.
 */
{
  const server = readFileSync(join(root, 'server/main.py'), 'utf8')
  const mcpTools = [...server.matchAll(/@mcp\.tool\(\)\s*\n\s*@_audited\s*\n\s*def\s+([a-z_]+)\s*\(/g)].map((match) => match[1])
  const native = [...readFileSync(join(root, 'src/tools.js'), 'utf8').matchAll(/name:\s*`\$\{TOOL_PREFIX\}([a-z_]+)`/g)].map((match) => match[1])
  const registered = new Set([...mcpTools, ...native].map((name) => `mcp__db__${name}`))
  if (mcpTools.length === 0) problems.push('server/main.py: no @mcp.tool() tools found — the README check cannot work')
  for (const file of ['README.md', 'README.zh.md']) {
    const body = readFileSync(join(root, file), 'utf8')
    const listed = new Set([...body.matchAll(/^\|\s*`mcp__db__([a-z_]+)`\s*\|/gm)].map((match) => `mcp__db__${match[1]}`))
    const missing = [...registered].filter((name) => !listed.has(name))
    const extra = [...listed].filter((name) => !registered.has(name))
    if (missing.length) problems.push(`${file}: tool table is missing ${missing.join(', ')}`)
    if (extra.length) problems.push(`${file}: tool table lists unregistered ${extra.join(', ')}`)
    if (listed.size !== registered.size) problems.push(`${file}: tool table has ${listed.size} row(s), expected ${registered.size}`)
  }
}

for (const { file, where, target } of links) {
  const [path, anchor] = target.split('#')
  if (path === '') continue
  const resolved = resolve(root, dirname(file), decodeURI(path))
  if (!existsSync(resolved)) {
    problems.push(`${where}: link target ${target} does not exist`)
    continue
  }
  if (anchor && resolved.endsWith('.md')) {
    const body = readFileSync(resolved, 'utf8')
    const slug = anchor.toLowerCase()
    const headings = body.split('\n').filter((line) => line.startsWith('#')).map((line) =>
      line.replace(/^#+\s*/, '').trim().toLowerCase().replace(/[^\p{L}\p{N}\s-]/gu, '').replace(/\s+/g, '-'),
    )
    if (!headings.includes(slug)) problems.push(`${where}: no heading #{anchor} in ${path}`)
  }
}

for (const entry of checked) console.log(`ok   ${entry.file} — ${entry.lines} lines, ${entry.links} link(s)`)
if (problems.length > 0) {
  console.log('')
  for (const problem of problems) console.log(`FAIL ${problem}`)
  console.log(`\n${problems.length} problem(s) in ${checked.length} file(s)`)
  process.exitCode = 1
} else {
  console.log(`\ndocs.check: ${checked.length}/${checked.length} files clean`)
}
