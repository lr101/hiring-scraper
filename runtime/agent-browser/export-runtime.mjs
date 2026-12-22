import { createRequire } from 'node:module'
import { chmodSync, copyFileSync, mkdirSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'

if (process.platform !== 'linux' || !['x64', 'arm64'].includes(process.arch)) {
  throw new Error('The Radius release supports Linux x64/arm64.')
}
const require = createRequire(import.meta.url)
const pkgRequire = createRequire(require.resolve('agent-browser/package.json'))
const nativeDir = dirname(pkgRequire.resolve(`@agent-browser/cli-linux-${process.arch}-gnu/package.json`))
const destination = resolve(process.argv[2] ?? '/agent-browser-runtime')
const target = join(destination, 'bin', 'agent-browser')
mkdirSync(dirname(target), { recursive: true })
copyFileSync(join(nativeDir, 'bin', 'agent-browser'), target)
chmodSync(target, 0o755)
