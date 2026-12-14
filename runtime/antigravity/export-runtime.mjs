import { createHash } from 'node:crypto'
import { execFileSync } from 'node:child_process'
import { chmodSync, copyFileSync, createReadStream, createWriteStream, mkdtempSync, mkdirSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import { fileURLToPath } from 'node:url'

if (process.platform !== 'linux' || !['x64', 'arm64'].includes(process.arch)) {
  throw new Error('The Radius release supports Linux x64/arm64.')
}
const root = dirname(fileURLToPath(import.meta.url))
const manifest = JSON.parse(readFileSync(join(root, 'manifest.json'), 'utf8'))
const platformKey = `linux-${process.arch}`
const entry = manifest.platforms?.[platformKey]
if (!entry?.url || !entry?.sha512) {
  throw new Error(`Missing Antigravity manifest entry for ${platformKey}.`)
}
const destination = resolve(process.argv[2] ?? '/antigravity-runtime')
const target = join(destination, 'bin', 'agy')
const staging = mkdtempSync(join(tmpdir(), 'radius-antigravity-'))
try {
  const archive = join(staging, 'agy.tar.gz')
  const response = await fetch(entry.url)
  if (!response.ok || !response.body) {
    throw new Error(`Failed to download Antigravity CLI (${response.status}).`)
  }
  await pipeline(Readable.fromWeb(response.body), createWriteStream(archive))
  const hash = createHash('sha512')
  await pipeline(createReadStream(archive), hash)
  const digest = hash.digest('hex')
  if (digest !== entry.sha512) {
    throw new Error(`Antigravity archive SHA-512 mismatch: expected ${entry.sha512}, got ${digest}.`)
  }
  execFileSync('tar', ['-xzf', archive, '-C', staging, 'antigravity'])
  mkdirSync(dirname(target), { recursive: true })
  copyFileSync(join(staging, 'antigravity'), target)
  chmodSync(target, 0o755)
} finally {
  rmSync(staging, { recursive: true, force: true })
}
