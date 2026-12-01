/**
 * `setup` must say what it is doing while it is doing it.
 *
 * It installs the Python requirements, which spends a minute or more on the
 * network. The original implementation ran the command with `execFile` and read
 * the output only after the child exited, so:
 *
 *   1. a run in progress printed nothing at all: a console that sits still is
 *      indistinguishable from a console that has hung, and the only symptom the
 *      reader got was "timed out" ten minutes later;
 *   2. the failure report carried the tail of pip's chatter, which is usually
 *      "Successfully built ...", while the line naming the actual problem sits
 *      somewhere above it.
 *
 * These assertions cover the three promises that fix depends on: lines arrive
 * while the child runs, a child that exceeds its budget is stopped rather than
 * waited on, and a failed run hands back the line that names the problem.
 *
 *   node dev/setup-stream.test.mjs
 */
import { createHost } from '../src/host.js'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

const results = []
function check(name, condition, detail) {
  results.push({ name, ok: Boolean(condition) })
  console.log(`${condition ? 'ok  ' : 'FAIL'} ${name}${detail ? ` - ${detail}` : ''}`)
}

const dir = await mkdtemp(join(tmpdir(), 'dbmcp-setup-stream-'))
/* No settings.json is written: createHost creates an empty runtime dir on
   demand, and this suite never starts the Python server (it only calls the
   helpers below), so a missing settings file costs nothing. */
const host = createHost({ dir, config: { probeTimeoutMs: 500 } })
const { runStreaming, pipReason } = host.__test

try {
  /* --- 1. output arrives while the child is still running ------------- */

  {
    /* Three lines, one per 120ms, then exit 0. If the output were buffered
       until the child exited, `seen` would be empty at the moment the second
       line is printed; the assertion below is taken from inside the child's
       own run, not after it. */
    const script = [
      'const sleep = (ms) => new Promise((r) => setTimeout(r, ms));',
      '(async () => {',
      '  for (const line of ["first", "second", "third"]) { console.log(line); await sleep(120); }',
      '})();',
    ].join('\n')
    const seen = []
    let seenBeforeEnd = null
    const started = Date.now()
    const result = await runStreaming(
      process.execPath,
      ['-e', script],
      10000,
      (line) => {
        seen.push(line)
        if (line === 'first') seenBeforeEnd = seen.length
      },
    )
    check('streaming: every line is reported', seen.length === 3, `got ${JSON.stringify(seen)}`)
    check('streaming: the first line is reported before the command ends', seenBeforeEnd === 1)
    check('streaming: the run succeeds', result.ok === true)
    check('streaming: it did not time out', result.timedOut === false)
    check('streaming: the output is kept for the report', result.stdout.includes('third'))
    check(
      'streaming: the lines arrive spread out, not in one burst at the end',
      Date.now() - started >= 300,
      `${Date.now() - started}ms`,
    )
  }

  /* --- 2. a child that exceeds its budget is stopped ----------------- */

  {
    /* Sleeps far longer than the budget. With execFile this call took the whole
       sleep; the point of the deadline is that it returns at the deadline with
       a message that says so. */
    const started = Date.now()
    const result = await runStreaming(
      process.execPath,
      ['-e', 'setTimeout(() => {}, 60000)'],
      600,
      null,
    )
    const elapsed = Date.now() - started
    check('deadline: a runaway command is stopped', result.ok === false)
    check('deadline: it is reported as a timeout, not as a crash', result.timedOut === true)
    check('deadline: it returns at the deadline', elapsed < 5000, `${elapsed}ms`)
    check(
      'deadline: the message says how long it waited',
      /did not finish within 1s/.test(String(result.error)),
      String(result.error),
    )
  }

  /* --- 3. a failure names the problem, not the tail ------------------ */

  {
    const result = await runStreaming(
      process.execPath,
      ['-e', 'console.error("ERROR: No matching distribution found for mcp"); process.exit(1)'],
      10000,
      null,
    )
    check('failure: the exit code becomes a failure', result.ok === false)
    check('failure: it is not reported as a timeout', result.timedOut === false)
    check(
      'failure: the message names the exit code',
      /exited with code 1/.test(String(result.error)),
      String(result.error),
    )
    check(
      'failure: the line naming the problem is kept',
      result.stdout.includes('No matching distribution'),
    )
  }

  /* --- 4. the line handed to the reader is the one that matters ------ */

  {
    const noisy = [
      'Collecting mcp<2,>=1.9',
      'Downloading mcp-1.30.0-py3-none-any.whl',
      'Building wheel for pywin32 ... done',
      'ERROR: Could not find a version that satisfies the requirement mcp<2,>=1.9',
      'Successfully built pywin32',
      'Installing collected packages: pywin32',
    ].join('\n')
    const reason = pipReason(noisy, 'fallback')
    check(
      'reason: the error line wins over the tail',
      /Could not find a version/.test(reason),
      reason,
    )
    check('reason: it is not the last line', !/Installing collected/.test(reason))
    check('reason: an unrelated tail falls back', pipReason('all good', 'it broke') === 'it broke')
    check(
      'reason: a timeout is recognised as a problem',
      /timed out/.test(pipReason('  it timed out  ', 'fallback')),
    )
    check(
      'reason: a connection failure is recognised as a problem',
      /Connection/.test(pipReason('ERROR: Connection refused', 'fallback')),
    )
  }

  /* --- 5. the page can read the log without starting an install ------ */

  {
    const status = host.cli.setupStatus()
    check('status: nothing is running before an install', status.running === false)
    check('status: no lines before an install', Array.isArray(status.lines) && status.lines.length === 0)
    check('status: no start time before an install', status.startedAt === null)
    /* The route hands the same object to the page, so a page that polls it
       before anything ran gets an empty list rather than an error. */
    const payload = await (async () => {
      const response = await new Promise((resolve) => {
        host.handle(
          {
            method: 'GET',
            url: '/plugins/db-mcp/api/python/env',
            headers: { host: '127.0.0.1' },
            on() {},
          },
          {
            writeHead() {},
            end(body) {
              resolve(JSON.parse(String(body)));
            },
          },
        )
      })
      return response
    })()
    check('status: the route carries the log fields', Array.isArray(payload.lines), JSON.stringify(Object.keys(payload)))
    check('status: the route says it is not running', payload.running === false)
  }
} finally {
  await rm(dir, { recursive: true, force: true })
}

const failed = results.filter((item) => !item.ok)
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`)
if (failed.length > 0) {
  for (const item of failed) console.log(`  failed: ${item.name}`)
  process.exit(1)
}
