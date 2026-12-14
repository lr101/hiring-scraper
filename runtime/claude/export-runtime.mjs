import { createRequire } from 'node:module'
import { chmodSync, copyFileSync, mkdirSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'

if (process.platform !== 'linux' || !['x64', 'arm64'].includes(process.arch)) {
  throw new Error('The Radius release supports Linux x64/arm64.')
}
const require = createRequire(import.meta.url)
const claudeRequire = createRequire(require.resolve('@anthropic-ai/claude-code/package.json'))
const nativeDir = dirname(claudeRequire.resolve(`@anthropic-ai/claude-code-linux-${process.arch}/package.json`))
const destination = resolve(process.argv[2] ?? '/claude-runtime')
const target = join(destination, 'bin', 'claude')
mkdirSync(dirname(target), { recursive: true })
copyFileSync(join(nativeDir, 'claude'), target)
chmodSync(target, 0o755)
