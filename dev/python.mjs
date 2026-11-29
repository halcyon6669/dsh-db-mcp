/**
 * One place decides which Python the suites run against.
 *
 * The suites used to answer this three different ways: `engines.test.mjs` walked
 * `pythonCandidates()` and failed when none worked, `mcp.test.mjs` fell back to a
 * bare `python`, and `audit-entries.test.mjs`/`cli.test.mjs` looked only at the
 * runtime venv and reported a *skip* when it was absent. That last shape is fine
 * on a laptop (no venv, no Python suites to run) and actively wrong in CI, where
 * it turns "the interpreter never got installed" into a green run.
 *
 * So: resolve once, and let the caller say whether absence is a skip or a
 * failure. `DB_MCP_TEST_STRICT=1` — which the workflows set — makes it a failure.
 *
 *   <runtime>/.venv is preferred because it is the interpreter the product
 *   itself uses; the runner's own `python` is the fallback for CI jobs that
 *   installed the dependencies system-wide.
 */
import { spawnSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

/** The runtime directory the product would use, overridable like the product does. */
export function runtimeDirectory() {
  return process.env.DB_MCP_RUNTIME || join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'db-mcp')
}

/** The two venv layouts, Windows first because the check is cheap and non-destructive. */
export function venvPythonCandidates(runtimeDir = runtimeDirectory()) {
  return [join(runtimeDir, '.venv', 'Scripts', 'python.exe'), join(runtimeDir, '.venv', 'bin', 'python')]
}

/** True when the interpreter actually starts — a Windows Store stub does not. */
function runs(python) {
  const probe = spawnSync(python, ['-c', 'import sys; print(sys.version_info[0])'], { encoding: 'utf8' })
  return probe.status === 0
}

/**
 * The interpreter, or null. An absolute path only has to exist; a bare name has
 * to be run, because `python` can be a stub that exits without starting.
 */
export function resolveTestPython() {
  const explicit = process.env.DB_MCP_TEST_PYTHON
  if (explicit && existsSync(explicit)) return { python: explicit, source: 'DB_MCP_TEST_PYTHON' }

  for (const candidate of venvPythonCandidates()) {
    if (existsSync(candidate)) return { python: candidate, source: 'runtime venv' }
  }

  for (const name of ['python', 'python3']) {
    if (runs(name)) return { python: name, source: 'PATH' }
  }

  return null
}

/**
 * Resolve, or stop the suite. In strict mode a missing interpreter is a failure;
 * otherwise it is a skip with enough detail to say what to install.
 */
export function requireTestPython(label) {
  const found = resolveTestPython()
  if (found) return found.python

  const looked = [
    process.env.DB_MCP_TEST_PYTHON || '(DB_MCP_TEST_PYTHON unset)',
    ...venvPythonCandidates(),
    'python on PATH',
    'python3 on PATH',
  ]
  if (process.env.DB_MCP_TEST_STRICT === '1') {
    console.error(`  FAIL ${label}: no usable Python interpreter — looked at:`)
    for (const entry of looked) console.error(`         ${entry}`)
    console.error('         DB_MCP_TEST_STRICT=1, so a missing interpreter is a failure rather than a skip')
    process.exit(1)
  }

  console.log(`  skip ${label}: no usable Python interpreter — run "dsh-db-mcp setup" first`)
  return null
}
