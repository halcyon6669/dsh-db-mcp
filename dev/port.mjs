/**
 * Ports a test server may listen on, for the one case where `fetch` is the client.
 *
 * `server.listen(0, '127.0.0.1', …)` asks the OS for a port, and on Windows the
 * answer comes out of the dynamic range — 1024 to 15000 on a default machine.
 * Node's `fetch` implements the WHATWG URL spec, which refuses a fixed list of
 * ports *before it opens a socket*: `TypeError: fetch failed`, `cause: bad port`.
 * Seventeen of those numbers sit inside Windows' dynamic range (1719, 1720,
 * 1723, 2049, 3659, 5060, 5061, 6000, 6566, 6665–6669, 6679, 6697, 10080), so a
 * suite that listens once and then fetches it fails a few per thousand runs on
 * a message that names no code. It has already happened once here, in a suite
 * that had nothing to do with ports.
 *
 * The rule is *only* about `fetch`. `node:http`'s `request()` has no such list —
 * it reaches a server on 10080 happily — so a suite that talks over a raw
 * request does not need this and is left alone.
 */

/** The WHATWG "bad port" list as Node 22 enforces it, measured, not quoted.
 *
 *  `0` is in the spec text but is a sentinel ("any port") rather than a port, so
 *  it is left out. `991`, `992` and `994` are in the text but Node accepts all
 *  three — the neighbouring `989`, `990`, `993` and `995` really are refused, so
 *  this is a set of points, not a range.
 *
 *  Everything left is a number Node refuses, with no regard for whether a given
 *  OS would hand it out. `135`, `4045` and `4190` are only unbindable on Windows;
 *  on a runner that binds them they are refused exactly like the rest, and the
 *  first draft dropped them because "cannot be bound here" was mistaken for
 *  "cannot be reached" — which is what CI caught.
 *
 *  `dev/infra.test.mjs` re-measures this list against the running Node in both
 *  directions, so a drift fails there instead of in somebody's `npm test`.
 */
export const REFUSED_PORTS = Object.freeze([
  1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79,
  87, 95, 101, 102, 103, 104, 109, 110, 111, 113, 115, 117, 119, 123, 135, 137,
  139, 143, 161, 179, 389, 427, 465, 512, 513, 514, 515, 526, 530, 531, 532,
  540, 548, 554, 556, 563, 587, 601, 636, 989, 990, 993, 995, 1719, 1720, 1723,
  2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669,
  6679, 6697, 10080,
])

const REFUSED = new Set(REFUSED_PORTS)

/** True when `fetch` would refuse this port outright, whatever is listening. */
export function refusedByFetch(port) {
  return REFUSED.has(Number(port))
}

/**
 * Listen on the first OS-assigned port `fetch` will actually accept.
 *
 * Resolves once `server` is listening, like the `listen` callback it replaces; the
 * caller reads the port from `server.address().port`. A refused port is closed and
 * another one asked for — the loop cannot spin, because the two sets are disjoint
 * and the OS hands out a fresh number each time. Ten rounds is far past plausible.
 *
 * `pick` exists so the retry can be tested: it is what asks for a port, and the
 * only thing a test needs to replace. Left alone it asks for "any port". That the
 * loop is not covered by a suite is how it could lose its `refusedByFetch` check
 * without anything noticing.
 */
export function listenForFetch(server, host = '127.0.0.1', rounds = 10, pick = () => 0) {
  return new Promise((resolve, reject) => {
    let settled = false
    const settle = (error, value) => {
      if (settled) return
      settled = true
      if (error) reject(error)
      else resolve(value)
    }
    /* One error listener per attempt, removed when the attempt succeeds. `once`
       for the whole loop would both stack listeners and leave one behind to
       reject a promise that already resolved. */
    const attempt = (left) => {
      /* Do not pass `listen` a callback. Node keeps that callback registered
         until a `listening` event, even when this attempt fails with EACCES;
         a later attempt that succeeds would then wake the dead callback too.
         With both listeners managed here, a failed attempt leaves nothing
         behind. */
      const onListening = () => {
        server.removeListener('error', onError)
        if (settled) return
        const address = server.address()
        if (!address) {
          settle(new Error('server reported listening without an address'))
          return
        }
        const { port } = address
        if (!refusedByFetch(port)) {
          settle(null, { port })
          return
        }
        if (left <= 1) {
          server.close(() =>
            settle(new Error(`every port the OS offered was refused by fetch: ${port}`)),
          )
          return
        }
        server.close(() => attempt(left - 1))
      }
      const onError = (error) => {
        server.removeListener('listening', onListening)
        /* A port this machine will not hand over — something already holds it, or
           it is privileged — is another reason to ask for the next one, not a
           reason to fail. The loop exists to find a port that works *here*: a
           fixed port in a test is only a starting point, and Clash, a local
           server or an OS that keeps a range to itself will hold one now and then.
           Nothing is closed on this path: a `listen` that failed never listened. */
        if (settled) return
        if (left <= 1) {
          settle(error)
          return
        }
        attempt(left - 1)
      }
      server.once('error', onError)
      server.once('listening', onListening)
      server.listen(pick(), host)
    }
    attempt(rounds)
  })
}
