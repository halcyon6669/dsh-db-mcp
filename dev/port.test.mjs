/**
 * Regression guards for `dev/port.mjs`, the module that keeps a test server off
 * the ports `fetch` refuses.
 *
 * The module exists because of a real failure: `dev/shims.test.mjs` asked the OS
 * for an ephemeral port and then fetched it, and on Windows the OS sometimes
 * answered with 10080 — a port `fetch` rejects before it opens a socket. The
 * suite died on `bad port`, which names nothing. `dev/infra.test.mjs` holds the
 * port list to measurement; this file holds the retry loop to its behaviour,
 * because a list nobody consults is as good as no list.
 *
 * Run through `npm test`.
 */
import { createServer } from 'node:http'

import { listenForFetch, refusedByFetch, REFUSED_PORTS } from './port.mjs'

let pass = 0
let fail = 0
function check(name, condition, detail = '') {
  if (condition) {
    pass += 1
    console.log(`  ok   ${name}`)
  } else {
    fail += 1
    console.log(`  FAIL ${name}${detail ? ` — ${detail}` : ''}`)
  }
}

/* A listener that answers, so a resolved port is one thing and a live one is
   another. Nothing here fetches the result — `refusedByFetch` is the rule under
   test, and a fetch to a refused port could not run anyway. */
function quietServer() {
  return createServer((request, response) => {
    response.writeHead(200, { 'content-type': 'text/plain' })
    response.end('alive')
  })
}

const close = (server) => new Promise((resolve) => server.close(resolve))

/* The first case is the one that matters: the loop has to reject the ports the OS
   handed it and keep asking. `pick` is handed a sequence — two refused numbers,
   then a good one — so the assertion is about the loop, not about luck. */
{
  const server = quietServer()
  const offers = [10080, 5060, 0]
  let asked = 0
  const result = await listenForFetch(server, '127.0.0.1', 10, () => {
    const next = offers[Math.min(asked, offers.length - 1)]
    asked += 1
    return next
  })
  const port = server.address().port
  check(
    'listenForFetch: a refused port is dropped and the next one asked for',
    !refusedByFetch(port) && asked === 3,
    `port ${port}, asked ${asked}`,
  )
  check('listenForFetch: the answer carries the port it settled on', result.port === port, `${result.port} vs ${port}`)
  check('listenForFetch: it resolves to a listening server', server.listening === true)
  await close(server)
}

/* Exhaustion has to be an error, not a hang or a server left listening. */
{
  const server = quietServer()
  let rejected = null
  try {
    await listenForFetch(server, '127.0.0.1', 2, () => 10080)
  } catch (error) {
    rejected = error
  }
  check(
    'listenForFetch: running out of rounds rejects and names the port',
    Boolean(rejected) && /refused by fetch: 10080/.test(String(rejected.message)),
    String(rejected && rejected.message),
  )
  check('listenForFetch: nothing is left listening after it gives up', server.listening === false)
  await close(server)
}

/* The default path: with no `pick`, the OS chooses and the result is usable. */
{
  const server = quietServer()
  const { port } = await listenForFetch(server)
  check('listenForFetch: the default asks the OS and keeps a usable port', !refusedByFetch(port) && port > 0, `port ${port}`)
  await close(server)
}

/* The list itself, in its cheapest form; `dev/infra.test.mjs` re-measures it. */
check(
  'refusedByFetch: the seventeen ports inside the Windows dynamic range are on the list',
  [1719, 1720, 1723, 2049, 3659, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080].every(
    (port) => refusedByFetch(port),
  ),
)
/* The list is a property of Node, not of the machine measuring it. These three
   cannot be bound on Windows, and the first draft of the list left them out on
   that ground — "this OS will not hand it out" is not "fetch will accept it", and
   CI caught the difference the moment a runner that can bind them ran. */
check(
  'refusedByFetch: a port this OS cannot bind is still on the list if Node refuses it',
  [135, 4045, 4190].every((port) => refusedByFetch(port)),
)
check(
  'refusedByFetch: ports Node accepts are not on the list',
  [991, 992, 994, 3001, 8080, 15000].every((port) => !refusedByFetch(port)),
)
check(
  'refusedByFetch: a string is read as the number it names',
  refusedByFetch('10080') === true && refusedByFetch('3001') === false,
)
check('REFUSED_PORTS: the list is frozen', Object.isFrozen(REFUSED_PORTS))

console.log(`\n${pass}/${pass + fail} checks passed`)
if (fail > 0) process.exitCode = 1
