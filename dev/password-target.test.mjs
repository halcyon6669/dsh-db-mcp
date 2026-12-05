/**
 * A stored password belongs to one connection.
 *
 * Two defects are covered here, both reproduced before they were fixed:
 *
 *   1. /datasources/test with an `id` always used the stored secret, so an
 *      Edit form that had been pointed at another host still logged in with the
 *      old password — and a freshly typed password was ignored outright.
 *   2. /datasources/save left the stored secret in place when the connection
 *      target changed, so the next Test or query sent the old host's password
 *      to the new one.
 *
 * The assertions are deliberately two-sided: what lands in secrets.json on
 * disk, and which password actually reaches the connection probe.
 *
 *   node dev/password-target.test.mjs
 */
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { createHost } from '../src/host.js'

import { listenForFetch } from './port.mjs'

const root = await mkdtemp(join(tmpdir(), 'dbmcp-password-target-'))

const results = []
function check(name, condition, detail) {
  results.push({ name, ok: Boolean(condition) })
  console.log(`${condition ? 'ok  ' : 'FAIL'} ${name}${detail ? ` — ${detail}` : ''}`)
}

/**
 * A host on its own runtime directory, served on a throwaway port.
 *
 * `probeRemote` stands in for the real connection probe. It is a createHost
 * option and nothing else: no request body, no settings.json field and no CLI
 * flag reaches it, so a client cannot replace its own probe with one that lies.
 */
async function mount(options = {}) {
  const dir = await mkdtemp(join(root, 'rt-'))
  await writeFile(join(dir, 'settings.json'), JSON.stringify({ allowWrite: false }), 'utf8')
  const host = createHost({
    dir,
    config: { probeTimeoutMs: 2000 },
    ...(options.probeRemote ? { probeRemote: options.probeRemote } : {}),
  })
  const server = createServer((request, response) => host.handle(request, response))
  await listenForFetch(server)
  const base = `http://127.0.0.1:${server.address().port}`
  const call = async (method, path, body) => {
    const response = await fetch(`${base}/plugins/db-mcp/api${path}`, {
      method,
      headers: {
        accept: 'application/json',
        ...(body ? { 'content-type': 'application/json', origin: base } : {}),
      },
      body: body ? JSON.stringify(body) : undefined,
    })
    const text = await response.text()
    let json = null
    try {
      json = JSON.parse(text)
    } catch {
      json = { raw: text.slice(0, 200) }
    }
    return { status: response.status, body: json }
  }
  const close = async () => {
    await new Promise((resolve) => server.close(resolve))
    await host.dispose()
  }
  return { dir, host, call, close }
}

/** The envelope on disk for one id, or null when nothing is stored. */
async function storedEnvelope(dir, id) {
  try {
    const raw = JSON.parse(await readFile(join(dir, 'secrets.json'), 'utf8'))
    const entry = raw.secrets && raw.secrets[id]
    return entry && entry.password ? String(entry.password) : null
  } catch {
    return null
  }
}

/* ------------------------------------------------- the decision, on its own */

{
  const { probeCredential } = createHost({ dir: join(root, 'pure'), config: {} }).__test
  const stored = { password: 'old-secret-pw' }

  const typed = probeCredential({ stored, supplied: 'new-secret-pw' })
  check('a typed password wins over the stored one', typed.secret.password === 'new-secret-pw', `source=${typed.source}`)
  check('a typed password is reported as typed', typed.source === 'typed')

  const kept = probeCredential({ stored, supplied: '' })
  check('an unchanged target keeps using the stored password', kept.secret === stored, `source=${kept.source}`)
  check('an unchanged target is reported as stored', kept.source === 'stored')

  const moved = probeCredential({ stored: null, supplied: '', moved: true })
  check('a moved target without a typed password has no password', moved.secret === null, `source=${moved.source}`)

  const movedButTyped = probeCredential({ stored: null, supplied: 'new-secret-pw', moved: true })
  check('a moved target uses the password typed for it', movedButTyped.secret.password === 'new-secret-pw')

  const inline = probeCredential({ stored: null, supplied: 'only-one' })
  check('an unsaved source uses the password typed into the form', inline.secret.password === 'only-one')
}

/* --------------------------------------------------- which password goes out */

{
  const host = createHost({ dir: join(root, 'probe'), config: {} })
  const { testProfile, probeCredential } = host.__test
  const profile = {
    id: 'demo',
    kind: 'postgres',
    readOnly: true,
    config: { host: '127.0.0.1', port: 5432, database: 'dbmcp_test', user: 'bob' },
  }
  const attempt = { ok: true, message: 'connected', latencyMs: 1 }

  const seen = []
  const remote = async (_profile, password) => {
    seen.push(password)
    return attempt
  }

  await testProfile(profile, probeCredential({ stored: { password: 'old-secret-pw' }, supplied: 'new-secret-pw' }).secret, {
    probeTimeoutMs: 2000,
    remote,
  })
  check('the probe receives the typed password when both exist', seen.at(-1) === 'new-secret-pw', `got=${seen.at(-1)}`)

  await testProfile(profile, probeCredential({ stored: { password: 'old-secret-pw' }, supplied: '' }).secret, {
    probeTimeoutMs: 2000,
    remote,
  })
  check('the probe receives the stored password on an unchanged target', seen.at(-1) === 'old-secret-pw', `got=${seen.at(-1)}`)

  // `probePassword` turns "no secret" into undefined, which is what the driver
  // is handed: an absent password, not an empty one.
  await testProfile(profile, probeCredential({ stored: null, supplied: '', moved: true }).secret, {
    probeTimeoutMs: 2000,
    remote,
  })
  check('the probe receives no password at all on a moved target', seen.at(-1) === undefined, `got=${JSON.stringify(seen.at(-1))}`)
  await host.dispose()
}

/* ---------------------------------------------------- what lands on disk */

{
  const { dir, call, close } = await mount()
  const target = { host: '127.0.0.1', port: 15433, database: 'dbmcp_test' }

  const saved = await call('POST', '/datasources/save', {
    id: 'demo',
    name: 'Demo',
    kind: 'postgres',
    config: { ...target, user: 'alice' },
    readOnly: true,
    password: 'old-secret-pw',
  })
  check('saving a new source stores its password', saved.status === 200 && saved.body.secret.saved === true)
  const first = await storedEnvelope(dir, 'demo')
  check('the stored envelope is written to secrets.json', typeof first === 'string' && first.startsWith('v1.'), `${String(first).slice(0, 10)}…`)

  const sameTarget = await call('POST', '/datasources/save', {
    id: 'demo',
    name: 'Demo renamed',
    kind: 'postgres',
    config: { ...target, user: 'alice' },
  })
  check('renaming without touching the target keeps the password', (await storedEnvelope(dir, 'demo')) === first)
  check('an unchanged target is not reported as moved', !sameTarget.body.secret.moved)

  // The defect: a different user is a different connection, and the old password
  // was kept and then sent to the new one.
  const moved = await call('POST', '/datasources/save', {
    id: 'demo',
    kind: 'postgres',
    config: { ...target, user: 'bob' },
    overwrite: true,
  })
  check('changing the user clears the stored password', (await storedEnvelope(dir, 'demo')) === null)
  check('the save reports that the target moved', moved.body.secret.moved === true)
  check('the save says a password is needed again', moved.body.secret.needsPassword === true)
  check('the cleared secret is reported as cleared', moved.body.secret.cleared === true)
  check('the source itself survives the edit', moved.body.datasource.config.user === 'bob')

  // A moved target that comes with a new password keeps that new one.
  await call('POST', '/datasources/save', {
    id: 'demo',
    kind: 'postgres',
    config: { ...target, host: '10.0.0.9', user: 'bob' },
    password: 'new-secret-pw',
    overwrite: true,
  })
  const replaced = await storedEnvelope(dir, 'demo')
  check('a moved target saves the password that came with it', typeof replaced === 'string' && replaced.startsWith('v1.') && replaced !== first)
  check('the password saved for the new target is the new one', (await call('GET', '/datasources')).body.datasources[0].hasSecret === true)

  // And the test route must not fall back to the stored secret for a draft that
  // points somewhere else. With no bridge up the answer is the TCP fallback,
  // which carries `target`: it has to describe the draft, not the saved row.
  const draftOther = await call('POST', '/datasources/test', {
    id: 'demo',
    kind: 'postgres',
    config: { host: '192.0.2.1', port: 5432, database: 'dbmcp_test', user: 'carol' },
  })
  check(
    'testing a draft that moved does not describe the saved row',
    draftOther.status === 200 && String(draftOther.body.target || '').includes('192.0.2.1'),
    `target=${draftOther.body.target}`,
  )

  await close()
}

/* ------------------- the password the Test route actually sends over HTTP */

/*
 * The two blocks above test the decision and `testProfile` in isolation. This
 * one goes through POST /datasources/test, so it covers the wiring between them:
 * the panel's Test button, an id and a draft that may or may not still point at
 * the saved source.
 *
 * It has to be an endpoint test because the bug being guarded lives in one line
 * of route code — whether the profile keeps the stored id at all. Every
 * assertion below is about what the probe was handed, which is the only thing
 * that decides which database the password reaches.
 */
{
  const handed = []
  const attempt = { ok: true, message: 'connected', latencyMs: 1 }
  const { dir, call, close } = await mount({
    probeRemote: async (profile, password) => {
      handed.push({ id: profile.id ?? null, password, target: `${profile.config.host}:${profile.config.port}` })
      return attempt
    },
  })

  const saved = { host: '127.0.0.1', port: 15433, database: 'dbmcp_test', user: 'alice' }
  const created = await call('POST', '/datasources/save', {
    id: 'route',
    name: 'Route',
    kind: 'postgres',
    config: saved,
    readOnly: true,
    password: 'old-secret-pw',
  })
  check('the route fixture saved its password', created.status === 200 && created.body.secret.saved === true)

  // 1. Same target, nothing typed: the saved password is the right one.
  handed.length = 0
  const unchanged = await call('POST', '/datasources/test', { id: 'route', kind: 'postgres', config: saved })
  check('an unchanged draft is tested as the saved source', unchanged.status === 200 && unchanged.body.ok === true)
  check('an unchanged draft reaches the probe', handed.length === 1, `calls=${handed.length}`)
  check(
    'the probe is handed the stored password on an unchanged target',
    handed[0] && handed[0].password === 'old-secret-pw',
    `got=${JSON.stringify(handed[0] && handed[0].password)}`,
  )
  check('the unchanged probe still names the saved source', (handed[0] && handed[0].id) === 'route', `id=${handed[0] && handed[0].id}`)

  // 2. Moved target, nothing typed: no password may travel. This is the case the
  //    stored id used to smuggle past the guard.
  handed.length = 0
  const movedDraft = { host: '192.0.2.7', port: 5432, database: 'dbmcp_test', user: 'carol' }
  const movedNoPassword = await call('POST', '/datasources/test', { id: 'route', kind: 'postgres', config: movedDraft })
  check('a moved draft is still accepted', movedNoPassword.status === 200 && movedNoPassword.body.ok === true)
  check('a moved draft reaches the probe', handed.length === 1, `calls=${handed.length}`)
  check(
    'a moved target with no typed password sends no password at all',
    handed[0] && handed[0].password === undefined,
    `got=${JSON.stringify(handed[0] && handed[0].password)}`,
  )
  check('a moved draft does not travel as the saved id', (handed[0] && handed[0].id) === null, `id=${handed[0] && handed[0].id}`)
  check('the probe was pointed at the drafted host', (handed[0] && handed[0].target) === '192.0.2.7:5432', `target=${handed[0] && handed[0].target}`)

  // 3. Moved target with a freshly typed password: that one, and only it.
  handed.length = 0
  await call('POST', '/datasources/test', { id: 'route', kind: 'postgres', config: movedDraft, password: 'typed-for-new-host' })
  check(
    'a moved target uses the password typed for it',
    handed[0] && handed[0].password === 'typed-for-new-host',
    `got=${JSON.stringify(handed[0] && handed[0].password)}`,
  )

  // 4. Same target with a typed password: the person may be correcting it.
  handed.length = 0
  await call('POST', '/datasources/test', { id: 'route', kind: 'postgres', config: saved, password: 'corrected-pw' })
  check(
    'a typed password wins even on an unchanged target',
    handed[0] && handed[0].password === 'corrected-pw',
    `got=${JSON.stringify(handed[0] && handed[0].password)}`,
  )

  // 5. A draft that never had an id cannot borrow one.
  handed.length = 0
  await call('POST', '/datasources/test', {
    kind: 'postgres',
    config: { host: '198.51.100.4', port: 5432, database: 'other', user: 'dave' },
  })
  check(
    'a brand-new draft is tested with no password',
    handed.length === 1 && handed[0].password === undefined,
    `got=${JSON.stringify(handed[0] && handed[0].password)}`,
  )

  await close()
  await rm(dir, { recursive: true, force: true })
}

/* --------------------------------- the DSH-panel payload shape still works */

{
  const { dir, call, close } = await mount()
  // The panel sends the whole draft back on every save; an edit that only
  // renames must keep everything, including the password.
  await call('POST', '/datasources/save', {
    id: 'panel',
    name: 'Panel',
    kind: 'postgres',
    config: { host: '127.0.0.1', port: 15433, database: 'dbmcp_test', user: 'alice' },
    readOnly: true,
    password: 'old-secret-pw',
  })
  const before = await storedEnvelope(dir, 'panel')
  const rename = await call('POST', '/datasources/save', {
    id: 'panel',
    name: 'Panel renamed',
    kind: 'postgres',
    config: { host: '127.0.0.1', port: 15433, database: 'dbmcp_test', user: 'alice' },
    readOnly: false,
    password: undefined,
  })
  check('a panel save with an unchanged target keeps the envelope', (await storedEnvelope(dir, 'panel')) === before)
  check('a panel save still applies the permission flags', rename.body.datasource.readOnly === false)
  await close()
}

await rm(root, { recursive: true, force: true })

const failed = results.filter((item) => !item.ok)
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`)
if (failed.length > 0) {
  for (const item of failed) console.log(`  failed: ${item.name}`)
  process.exit(1)
}
