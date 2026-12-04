/**
 * At-rest encryption for the stored database passwords.
 *
 * `secrets.json` used to hold plaintext. It now holds one AES-256-GCM envelope
 * per source, and the key lives beside it in `secret.key` (mode 0600).
 *
 * What this buys and what it does not: a copy of `secrets.json` alone — a backup,
 * a sync folder, a pasted file in a bug report — no longer carries the passwords.
 * Someone who can read both files in the runtime directory can still decrypt
 * them, and so can anything running as this user. That is the honest boundary of
 * a local key file, and it is why the docs say so instead of implying more.
 *
 * The same envelope is read by the Python child (`server/secretbox.py`), so the
 * format is a plain string both sides can parse without a shared library:
 *
 *     v1.<iv b64url>.<tag b64url>.<ciphertext b64url>
 *
 * The data-source id is authenticated as additional data, so a ciphertext moved
 * from one source to another fails to decrypt instead of silently working.
 */
import { createCipheriv, createDecipheriv, randomBytes, scryptSync } from 'node:crypto'
import { chmod, mkdir, readFile, writeFile } from 'node:fs/promises'
import { join } from 'node:path'

const PREFIX = 'v1'
const ALGORITHM = 'aes-256-gcm'
const KEY_BYTES = 32
const IV_BYTES = 12
const TAG_BYTES = 16

const b64url = (buffer) => Buffer.from(buffer).toString('base64url')
const fromB64url = (text) => Buffer.from(String(text), 'base64url')

/** A stored password, or an envelope that has to be decrypted first. */
export function isEnvelope(value) {
  return typeof value === 'string' && value.startsWith(`${PREFIX}.`)
}

/**
 * The key for one runtime directory, created on first use.
 *
 * The write is `wx`, so two Host generations racing on a fresh directory cannot
 * end up with two keys and half the secrets encrypted under each.
 */
export async function loadKey(dir) {
  const file = join(dir, 'secret.key')
  try {
    const text = (await readFile(file, 'utf8')).trim()
    const key = fromB64url(text)
    if (key.length !== KEY_BYTES) throw new Error(`${file} does not hold a 32-byte key`)
    return key
  } catch (error) {
    if (!error || error.code !== 'ENOENT') throw error
  }
  const key = randomBytes(KEY_BYTES)
  await mkdir(dir, { recursive: true })
  try {
    await writeFile(file, `${b64url(key)}\n`, { encoding: 'utf8', mode: 0o600, flag: 'wx' })
  } catch (error) {
    // Somebody else created it between the read and the write: use theirs.
    if (!error || error.code !== 'EEXIST') throw error
    const text = (await readFile(file, 'utf8')).trim()
    return fromB64url(text)
  }
  try {
    await chmod(file, 0o600)
  } catch {
    /* best effort where POSIX modes are unavailable */
  }
  return key
}

export function encrypt(key, plaintext, aad) {
  const iv = randomBytes(IV_BYTES)
  const cipher = createCipheriv(ALGORITHM, key, iv)
  cipher.setAAD(Buffer.from(String(aad ?? ''), 'utf8'))
  const data = Buffer.concat([cipher.update(String(plaintext), 'utf8'), cipher.final()])
  const tag = cipher.getAuthTag()
  return [PREFIX, b64url(iv), b64url(tag), b64url(data)].join('.')
}

export function decrypt(key, envelope, aad) {
  if (!isEnvelope(envelope)) return String(envelope)
  const parts = envelope.split('.')
  if (parts.length !== 4) throw new Error('malformed secret envelope')
  const iv = fromB64url(parts[1])
  const tag = fromB64url(parts[2])
  const data = fromB64url(parts[3])
  if (iv.length !== IV_BYTES || tag.length !== TAG_BYTES) throw new Error('malformed secret envelope')
  const decipher = createDecipheriv(ALGORITHM, key, iv)
  decipher.setAAD(Buffer.from(String(aad ?? ''), 'utf8'))
  decipher.setAuthTag(tag)
  return Buffer.concat([decipher.update(data), decipher.final()]).toString('utf8')
}

/* ---------------------------------------------------------- passphrases

   A transfer bundle leaves this machine, so `secret.key` cannot go with it: a
   file that carries both the lock and the key is not locked at all. The bundle
   carries a salt and one envelope instead, and the key is derived from a
   passphrase the two people agreed on out of band.

   scrypt rather than a plain hash, because a passphrase is human and guessing
   it has to be expensive. N=2^15 is ~30 MB and a fraction of a second: slow for
   a guessing loop, unnoticeable for one export. The parameters travel with the
   section so a file written by a later version still opens, and they are capped
   on the way in so a hostile file cannot ask for gigabytes of memory. */

const KDF = 'scrypt'
const SALT_BYTES = 16
const KDF_N = 2 ** 15
const KDF_R = 8
const KDF_P = 1
const KDF_MAX_N = 2 ** 20
const KDF_MAX_R = 32
const KDF_MAX_P = 16

function scryptOptions(n, r, p) {
  return { N: n, r, p, maxmem: 128 * n * r * 2 }
}

/** The key one passphrase and one salt share between two machines. */
export function keyFromPassphrase(passphrase, salt, params) {
  const n = Number(params && params.N) || KDF_N
  const r = Number(params && params.r) || KDF_R
  const p = Number(params && params.p) || KDF_P
  return scryptSync(String(passphrase), Buffer.from(salt), KEY_BYTES, scryptOptions(n, r, p))
}

/** Encrypt one string under a passphrase, returning the section that holds it. */
export function sealWithPassphrase(passphrase, plaintext, aad) {
  const salt = randomBytes(SALT_BYTES)
  const key = keyFromPassphrase(passphrase, salt, { N: KDF_N, r: KDF_R, p: KDF_P })
  return {
    kdf: KDF,
    N: KDF_N,
    r: KDF_R,
    p: KDF_P,
    salt: b64url(salt),
    body: encrypt(key, plaintext, aad),
  }
}

/**
 * Read a section written by `sealWithPassphrase`.
 *
 * Throws when the passphrase is wrong or the section was edited: GCM
 * authenticates, so "wrong passphrase" and "tampered" are the same failure and
 * the caller reports one message rather than pretending to tell them apart.
 */
export function openWithPassphrase(passphrase, section, aad) {
  if (!section || typeof section !== 'object') throw new Error('the file has no sealed section')
  if (trimmed(section.kdf) !== KDF) throw new Error(`unsupported key derivation: ${section.kdf}`)
  const n = Number(section.N) || KDF_N
  const r = Number(section.r) || KDF_R
  const p = Number(section.p) || KDF_P
  if (n > KDF_MAX_N || r > KDF_MAX_R || p > KDF_MAX_P)
    throw new Error('the sealed section asks for an unreasonable key derivation cost')
  const salt = fromB64url(section.salt)
  if (salt.length !== SALT_BYTES) throw new Error('malformed salt in the sealed section')
  const key = keyFromPassphrase(passphrase, salt, { N: n, r, p })
  return decrypt(key, section.body, aad)
}

function trimmed(value) {
  return typeof value === 'string' ? value.trim() : ''
}
