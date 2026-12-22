from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ANTIGRAVITY_MANIFEST_BASE = 'https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests'
ANTIGRAVITY_PLATFORMS = {'linux-x64': 'linux_amd64.json', 'linux-arm64': 'linux_arm64.json'}


def _fetch_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.loads(response.read().decode('utf-8'))


def _npm_latest(package: str) -> str:
    result = subprocess.run(['npm', 'view', package, 'version'], check=True, capture_output=True, text=True, timeout=30)
    return result.stdout.strip()


def _locked_playwright_version(lockfile: Path) -> str:
    text = lockfile.read_text(encoding='utf-8')
    match = re.search(r'name\s*=\s*"playwright"\s*\nversion\s*=\s*"([^"]+)"', text)
    if not match:
        raise RuntimeError('Could not find locked playwright version in uv.lock')
    return match.group(1)


def _check_npm_runtime(directory: Path, package: str, *, apply: bool) -> str | None:
    package_json_path = directory / 'package.json'
    data = json.loads(package_json_path.read_text(encoding='utf-8'))
    current = data['dependencies'][package]
    latest = _npm_latest(package)
    if latest == current:
        return None
    if apply:
        data['dependencies'][package] = latest
        package_json_path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
        subprocess.run(['npm', '--prefix', str(directory), 'install', '--package-lock-only', '--ignore-scripts'],
                       check=True, cwd=ROOT, timeout=120)
    return f'{package}: {current} -> {latest}'


def _check_antigravity(*, apply: bool) -> str | None:
    manifest_path = ROOT / 'runtime/antigravity/manifest.json'
    current_manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    current_version = current_manifest.get('version', '')
    platforms = {}
    versions = set()
    for key, filename in ANTIGRAVITY_PLATFORMS.items():
        remote = _fetch_json(f'{ANTIGRAVITY_MANIFEST_BASE}/{filename}')
        versions.add(remote['version'])
        platforms[key] = {'url': remote['url'], 'sha512': remote['sha512']}
    if len(versions) != 1:
        raise RuntimeError(f'Antigravity platform manifests disagree on version: {sorted(versions)}')
    latest = next(iter(versions))
    if latest == current_version and platforms == current_manifest.get('platforms'):
        return None
    if apply:
        manifest_path.write_text(json.dumps({'version': latest, 'platforms': platforms}, indent=2) + '\n', encoding='utf-8')
    return f'antigravity-cli: {current_version} -> {latest}'


def _check_playwright(*, apply: bool) -> str | None:
    req_path = ROOT / 'runtime/playwright/requirements.txt'
    lock_path = ROOT / 'uv.lock'
    current = _locked_playwright_version(lock_path)
    if apply:
        subprocess.run(['uv', 'lock', '--upgrade-package', 'playwright'], check=True, cwd=ROOT, timeout=120)
        latest = _locked_playwright_version(lock_path)
        req_path.write_text(f'playwright=={latest}\n', encoding='utf-8')
        return None if latest == current else f'playwright: {current} -> {latest}'
    pypi = _fetch_json('https://pypi.org/pypi/playwright/json')
    latest = pypi['info']['version']
    return None if latest == current else f'playwright: {current} -> {latest}'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Check or upgrade pinned heavy runtime dependencies.')
    parser.add_argument('--apply', action='store_true', help='Write upgraded versions and lockfiles to disk.')
    args = parser.parse_args(argv)
    changes = [
        _check_npm_runtime(ROOT / 'runtime/codex', '@openai/codex', apply=args.apply),
        _check_npm_runtime(ROOT / 'runtime/claude', '@anthropic-ai/claude-code', apply=args.apply),
        _check_npm_runtime(ROOT / 'runtime/agent-browser', 'agent-browser', apply=args.apply),
        _check_antigravity(apply=args.apply),
        _check_playwright(apply=args.apply),
    ]
    updates = [item for item in changes if item]
    if not updates:
        print('All heavy runtime dependencies are up to date.')
        return 0
    verb = 'Upgraded' if args.apply else 'Available upgrades'
    print(f'{verb}:')
    for item in updates:
        print(f'- {item}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
