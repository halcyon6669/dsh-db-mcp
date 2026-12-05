/**
 * Write access belongs to one connection, just like the password does.
 *
 * The defect this covers: edit a writable source, point it at another host or
 * another database or another account, save — and `readOnly: false` plus
 * `allowDdl: true` followed the change to a connection nobody had looked at.
 * The password was dropped (that fix is in dev/password-target.test.mjs) but the
 * permissions were not, so the first thing the new, unverified target could do
 * was drop a table.
 *
 * Every case goes through POST /datasources/save, because the rule has to hold
 * for every caller of it — the panel, the standalone page and the CLI all save
 * through this one route. Both modes are exercised: the DSH panel passes no
 * standalone flag, the standalone page is created with `standalone: true`.
 *
 *   node dev/target-change-permissions.test.mjs
 */
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { createHost } from '../src/host.js'

import { listenForFetch } from './port.mjs'

const root = await mkdtemp(join(tmpdir(), 'dbmcp-target-perms-'))

const results = []
function check(name, condition, detail) {
  results.push({ name, ok: Boolean(condition) })
  console.log(`${condition ? 'ok  ' : 'FAIL'} ${name}${detail ? ` — ${detail}` : ''}`)
}

/**
 * A host on its own runtime directory, served on a throwaway port.
 *
 * `standalone` is the only difference between the two modes: it is what
 * `dsh-db-mcp ui` passes, and it changes which routes exist, not how saving
 * works. `probeRemote` keeps any accidental probe off the network.
 */
async function mount(options = {}) {
  const dir = await mkdtemp(join(root, 'rt-'))
  await writeFile(join(dir, 'settings.json'), JSON.stringify({ allowWrite: false }), 'utf8')
  const host = createHost({
    dir,
    config: { probeTimeoutMs: 2000 },
    ...(options.standalone ? { standalone: true } : {}),
    probeRemote: async () => ({ ok: true, message: 'connected', latencyMs: 1 }),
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

/** The row as it was written to datasources.json, not as the response claims. */
async function storedRow(dir, id) {
  try {
    const raw = JSON.parse(await readFile(join(dir, 'datasources.json'), 'utf8'))
    const row = (raw.datasources || []).find((item) => item && item.id === id)
    return row ? { readOnly: row.readOnly, allowDdl: row.allowDdl } : null
  } catch {
    return null
  }
}

/** A source that was explicitly made writable and allowed to run DDL. */
const writable = { readOnly: false, allowDdl: true }
const pgTarget = { host: '127.0.0.1', port: 15433, database: 'dbmcp_test', user: 'alice' }

for (const mode of [
  { label: 'panel', standalone: false },
  { label: 'standalone page', standalone: true },
]) {
  const { dir, call, close } = await mount({ standalone: mode.standalone })

  /* Start from a source that is open for writes and DDL. */
  const created = await call('POST', '/datasources/save', {
    id: 'shop',
    name: 'Shop',
    kind: 'postgres',
    config: pgTarget,
    ...writable,
    password: 'old-secret-pw',
  })
  check(`[${mode.label}] the fixture is saved writable`, created.status === 200 && created.body?.datasource?.readOnly === false)
  check(`[${mode.label}] the fixture allows DDL`, created.body?.datasource?.allowDdl === true)

  /* 1. A new host, with the form still sending the old flags. */
  const moved = await call('POST', '/datasources/save', {
    id: 'shop',
    name: 'Shop',
    kind: 'postgres',
    config: { ...pgTarget, host: '10.0.0.9' },
    ...writable,
    password: 'new-secret-pw',
    overwrite: true,
  })
  check(`[${mode.label}] moving the source drops write access`, moved.status === 200 && moved.body?.datasource?.readOnly === true, `readOnly=${moved.body?.datasource?.readOnly}`)
  check(`[${mode.label}] moving the source drops DDL`, moved.body?.datasource?.allowDdl === false, `allowDdl=${moved.body?.datasource?.allowDdl}`)
  check(
    `[${mode.label}] the request's own readOnly:false is ignored on a moved target`,
    moved.body?.datasource?.readOnly === true,
  )
  check(`[${mode.label}] the save says the permissions were reset`, Boolean(moved.body?.permissions && moved.body?.permissions.reset === true))
  check(`[${mode.label}] the save says what was taken away`, moved.body?.permissions?.droppedWrite === true && moved.body?.permissions?.droppedDdl === true, JSON.stringify(moved.body?.permissions))
  const afterMove = await storedRow(dir, 'shop')
  check(`[${mode.label}] datasources.json holds the withdrawn flags`, afterMove && afterMove.readOnly === true && afterMove.allowDdl === false, JSON.stringify(afterMove))

  /* 2. Renaming is not moving: the flags stay exactly as the user set them. */
  const renamed = await call('POST', '/datasources/save', {
    id: 'shop',
    name: 'Shop renamed',
    kind: 'postgres',
    config: { ...pgTarget, host: '10.0.0.9' },
    ...writable,
    password: 'new-secret-pw',
  })
  check(`[${mode.label}] a rename does not report a permission reset`, !renamed.body?.permissions, JSON.stringify(renamed.body?.permissions))
  check(`[${mode.label}] a rename keeps the requested write access`, renamed.body?.datasource?.readOnly === false)
  check(`[${mode.label}] a rename keeps the requested DDL`, renamed.body?.datasource?.allowDdl === true)

  /* 3. A new password alone is not a move either. */
  const newPassword = await call('POST', '/datasources/save', {
    id: 'shop',
    name: 'Shop renamed',
    kind: 'postgres',
    config: { ...pgTarget, host: '10.0.0.9' },
    ...writable,
    password: 'another-secret-pw',
  })
  check(`[${mode.label}] changing only the password is not a target change`, !newPassword.body?.permissions, JSON.stringify(newPassword.body?.permissions))
  check(`[${mode.label}] the password-only save keeps write access`, newPassword.body?.datasource?.readOnly === false)

  /* 4. Another user is another connection. This is the case people forget. */
  const otherUser = await call('POST', '/datasources/save', {
    id: 'shop',
    name: 'Shop renamed',
    kind: 'postgres',
    config: { ...pgTarget, host: '10.0.0.9', user: 'mallory' },
    ...writable,
    password: 'another-secret-pw',
    overwrite: true,
  })
  check(`[${mode.label}] changing the user counts as moving the target`, otherUser.body?.datasource?.readOnly === true && otherUser.body?.datasource?.allowDdl === false, `readOnly=${otherUser.body?.datasource?.readOnly} allowDdl=${otherUser.body?.datasource?.allowDdl}`)
  check(`[${mode.label}] the user change reports the reset`, Boolean(otherUser.body?.permissions && otherUser.body?.permissions.reset === true))

  /* 5. Another database is a different target too. */
  const otherDb = await call('POST', '/datasources/save', {
    id: 'shop',
    name: 'Shop renamed',
    kind: 'postgres',
    config: { ...pgTarget, host: '10.0.0.9', user: 'mallory', database: 'other_db' },
    ...writable,
    password: 'another-secret-pw',
    overwrite: true,
  })
  check(`[${mode.label}] changing the database resets the permissions`, otherDb.body?.datasource?.readOnly === true && Boolean(otherDb.body?.permissions))

  /* 6. The reset is a reset, not a lock: re-granting works right after. */
  const regranted = await call('POST', '/datasources/bulk', { action: 'readOnly', ids: ['shop'], readOnly: false })
  check(`[${mode.label}] write access can be granted again after the reset`, regranted.status === 200)
  const afterRegrant = await storedRow(dir, 'shop')
  check(`[${mode.label}] the re-granted flag reaches the disk`, afterRegrant && afterRegrant.readOnly === false, JSON.stringify(afterRegrant))
  const secondMove = await call('POST', '/datasources/save', {
    id: 'shop',
    name: 'Shop renamed',
    kind: 'postgres',
    config: { ...pgTarget, host: '10.0.0.10', user: 'mallory', database: 'other_db' },
    readOnly: false,
    allowDdl: false,
    password: 'another-secret-pw',
    overwrite: true,
  })
  check(`[${mode.label}] re-granting does not survive the next target change`, secondMove.body?.datasource?.readOnly === true && secondMove.body?.permissions?.droppedWrite === true, JSON.stringify(secondMove.body?.permissions))

  /* 7. A brand-new source is not a move: there is nothing to withdraw. */
  const fresh = await call('POST', '/datasources/save', {
    id: 'fresh',
    name: 'Fresh',
    kind: 'postgres',
    config: { host: '192.0.2.11', port: 5432, database: 'dbmcp_other', user: 'dave' },
    ...writable,
    password: 'fresh-pw',
  })
  check(`[${mode.label}] a new source keeps the flags the form sent`, fresh.body?.datasource?.readOnly === false && fresh.body?.datasource?.allowDdl === true)
  check(`[${mode.label}] a new source reports no reset`, !fresh.body?.permissions, JSON.stringify(fresh.body?.permissions))

  await close()
  await rm(dir, { recursive: true, force: true })
}

/* SQLite moves by file, and its user/database fields are meaningless. */
{
  const { dir, call, close } = await mount()
  const first = join(dir, 'one.db')
  const second = join(dir, 'two.db')
  await call('POST', '/datasources/save', {
    id: 'file',
    name: 'File',
    kind: 'sqlite',
    config: { file: first },
    ...writable,
  })
  const same = await call('POST', '/datasources/save', {
    id: 'file',
    name: 'File',
    kind: 'sqlite',
    config: { file: first },
    ...writable,
  })
  check('sqlite: saving the same file keeps the permissions', !same.body?.permissions && same.body?.datasource?.readOnly === false)
  const moved = await call('POST', '/datasources/save', {
    id: 'file',
    name: 'File',
    kind: 'sqlite',
    config: { file: second },
    ...writable,
    overwrite: true,
  })
  check('sqlite: another file is another target', moved.body?.datasource?.readOnly === true && Boolean(moved.body?.permissions))
  await close()
}

await rm(root, { recursive: true, force: true })

const failed = results.filter((item) => !item.ok)
console.log(`\n${results.length - failed.length} passed, ${failed.length} failed`)
if (failed.length > 0) {
  for (const item of failed) console.log(`  failed: ${item.name}`)
  process.exit(1)
}
