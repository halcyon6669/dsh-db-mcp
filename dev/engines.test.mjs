/**
 * Runs the Python suites in `dev/*.test.py` with the plugin's own interpreter,
 * so the Python side is covered by the same `npm test` entry as the Host half.
 *
 *   node dev/engines.test.mjs
 *
 * Only the standard library is needed for `engines.test.py`: it imports
 * `server/engines.py` against a stub DB-API connection and never opens a real
 * database. `writes.test.py` is the same, and `secretbox.test.py` additionally
 * needs `cryptography`, skipping itself when that is missing. The interpreter is
 * resolved once in dev/python.mjs (configured path, plugin venv, PATH) and its
 * absence fails the run rather than skipping it under DB_MCP_TEST_STRICT=1.
 */
import { existsSync } from 'node:fs'
import { spawnSync } from 'node:child_process'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { pythonCandidates } from '../src/tools.js'
import { requireTestPython, runtimeDirectory } from './python.mjs'

const packageDir = dirname(dirname(fileURLToPath(import.meta.url)))
const runtimeDir = runtimeDirectory()
// Strict mode turns "no interpreter" into a failure here too, so the CI matrix
// cannot pass because Python was never installed.
requireTestPython('engines')
const testFiles = [
  join(packageDir, 'dev', 'engines.test.py'),
  join(packageDir, 'dev', 'aggregate.test.py'),
  join(packageDir, 'dev', 'writes.test.py'),
  join(packageDir, 'dev', 'relations.test.py'),
  join(packageDir, 'dev', 'trace.test.py'),
  join(packageDir, 'dev', 'mining.test.py'),
  join(packageDir, 'dev', 'sources.test.py'),
  join(packageDir, 'dev', 'mybatis.test.py'),
  join(packageDir, 'dev', 'scenes.test.py'),
  join(packageDir, 'dev', 'secretbox.test.py'),
  join(packageDir, 'dev', 'audit.test.py'),
  join(packageDir, 'dev', 'main.test.py'),
  join(packageDir, 'dev', 'bundle.test.py'),
  join(packageDir, 'dev', 'bundle_cli.test.py'),
  join(packageDir, 'dev', 'store.test.py'),
  join(packageDir, 'dev', 'catalog.test.py'),
  join(packageDir, 'dev', 'upgrade.test.py'),
  // Last, and deliberately so: it is the suite that proves every other one
  // refuses a real runtime directory, so a broken guard shows up as its own
  // failure rather than as a mystery in whichever suite ran first.
  join(packageDir, 'dev', 'runtimedir.test.py'),
]

const tried = []
for (const candidate of pythonCandidates({}, runtimeDir)) {
  // A bare `python` is probed by running it; an absolute path is cheap to check.
  if ((candidate.includes('\\') || candidate.includes('/')) && !existsSync(candidate)) {
    tried.push(`${candidate} (missing)`)
    continue
  }
  // The first suite decides whether this interpreter works at all; a missing
  // interpreter has to fall through to the next candidate rather than fail.
  let status = 0
  for (const [index, testFile] of testFiles.entries()) {
    // stdio: 'inherit' — the suites' output goes straight to the terminal, and it
    // keeps this working where piping a child's output is not permitted.
    const run = spawnSync(candidate, [testFile], { cwd: packageDir, stdio: 'inherit' })
    if (run.error?.code === 'ENOENT' || (index === 0 && run.error)) {
      tried.push(`${candidate} (${run.error ? run.error.message : 'not found'})`)
      status = null
      break
    }
    if (run.error) {
      console.error(`could not run ${testFile}: ${run.error.message}`)
      status = 1
      break
    }
    console.log(`${testFile.split(/[\\/]/).pop()} — ${candidate}`)
    if (run.status !== 0) {
      status = run.status ?? 1
      break
    }
  }
  if (status === null) continue
  process.exit(status)
}

console.error(`no usable Python interpreter:\n  ${tried.join('\n  ')}`)
process.exit(1)
