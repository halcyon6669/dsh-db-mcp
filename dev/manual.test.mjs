/**
 * The two manual probes decide pass/fail from their own recorded answers, and
 * those decisions are the whole value of running them by hand. A probe whose
 * verdict rule quietly rotted would keep printing "PASS" in a release check,
 * which is worse than having no probe — so the rules are run here, in the
 * portable set, on every push.
 *
 *   node dev/manual.test.mjs
 *
 * Both self-checks are offline by construction: `--self-check` returns before a
 * connection is opened, before a socket is bound, and before `engines` or
 * `bundle_cli` are imported. Nothing here needs a database or the network.
 * An interpreter is still needed (the probes are Python), resolved once in
 * dev/python.mjs, where DB_MCP_TEST_STRICT=1 turns a missing one into a failure
 * rather than a skip.
 */
import { spawnSync } from 'node:child_process'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { requireTestPython } from './python.mjs'

const packageDir = dirname(dirname(fileURLToPath(import.meta.url)))
const python = requireTestPython('manual')

let passed = 0
const failures = []

function check(name, condition, detail = '') {
  if (condition) {
    passed += 1
    console.log(`  ok   ${name}`)
  } else {
    failures.push(name)
    console.log(`  FAIL ${name}${detail ? ` — ${detail}` : ''}`)
  }
}

/**
 * One probe's self-check. `expectOk` is how many cases the probe says it ran:
 * asserting the count as well as the exit code catches a self-check that
 * silently stopped covering one of its cases.
 */
function runSelfCheck(label, script, expectOk) {
  const file = join(packageDir, 'dev', 'manual', script)
  const run = spawnSync(python, [file, '--self-check'], { cwd: packageDir, encoding: 'utf8' })
  const stdout = run.stdout ?? ''
  const stderr = run.stderr ?? ''
  const detail = (stderr || stdout).trim().split('\n').slice(-3).join(' / ').slice(0, 300)

  check(`${label}: --self-check exits 0`, run.status === 0, detail)
  const summary = stdout.match(new RegExp(`self-check: (\\d+)/(\\d+) verdicts as expected`))
  check(`${label}: every case matched`, Boolean(summary) && summary[1] === summary[2], detail)
  check(
    `${label}: all ${expectOk} case(s) ran`,
    Boolean(summary) && summary[2] === String(expectOk),
    summary ? summary[0] : 'no summary line',
  )
  check(`${label}: no case failed`, !/^\s*FAIL /m.test(stdout), detail)
}

if (!python) {
  // The resolver already printed why. Outside CI an absent interpreter is a
  // skip for this suite as it is for the others; in CI DB_MCP_TEST_STRICT=1
  // made it a failure before we got here.
  console.log('manual: skipped — no interpreter to run the probes with')
} else {
  runSelfCheck('catalog-smoke', 'catalog-smoke.py', 4)
  runSelfCheck('catalog-blackhole', 'catalog-blackhole.py', 3)

  const total = passed + failures.length
  console.log(`\n${passed}/${total} checks passed`)
  for (const name of failures) console.log(`FAIL ${name}`)
  if (failures.length) process.exit(1)
}
