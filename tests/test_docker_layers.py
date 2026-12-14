import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DockerLayerAndRuntimeManifestTests(unittest.TestCase):
    def test_heavy_dependencies_build_in_isolated_stages_before_application_code(self):
        dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
        for stage in (
            'AS codex-build',
            'AS claude-build',
            'AS antigravity-build',
            'AS semantic-model-build',
            'AS chromium-runtime',
            'AS runtime-base',
            'AS frontend-build',
            'AS app',
        ):
            self.assertIn(stage, dockerfile, f'Missing dedicated Docker stage: {stage}')

        playwright_pos = dockerfile.index('playwright install --with-deps --only-shell chromium')
        model_copy_pos = dockerfile.index('COPY --from=semantic-model-build')
        codex_copy_pos = dockerfile.index('COPY --from=codex-build')
        claude_copy_pos = dockerfile.index('COPY --from=claude-build')
        agy_copy_pos = dockerfile.index('COPY --from=antigravity-build')
        uv_lock_pos = dockerfile.index('COPY pyproject.toml uv.lock')
        app_code_pos = dockerfile.index('COPY hiring_scraper ./hiring_scraper')

        for label, position in (
            ('playwright install', playwright_pos),
            ('semantic model copy', model_copy_pos),
            ('codex copy', codex_copy_pos),
            ('claude copy', claude_copy_pos),
            ('antigravity copy', agy_copy_pos),
        ):
            self.assertLess(position, uv_lock_pos, f'{label} must run before uv.lock to avoid unnecessary rebuilds')
            self.assertLess(position, app_code_pos, f'{label} must run before application code copy')

    def test_pinned_playwright_requirement_matches_uv_lock(self):
        req = (ROOT / 'runtime/playwright/requirements.txt').read_text(encoding='utf-8').strip()
        lock = (ROOT / 'uv.lock').read_text(encoding='utf-8')
        match = re.search(r'name\s*=\s*"playwright"\s*\nversion\s*=\s*"([^"]+)"', lock)
        self.assertIsNotNone(match, 'playwright must be locked in uv.lock')
        self.assertEqual(req, f'playwright=={match.group(1)}')

    def test_claude_and_antigravity_and_semantic_model_manifests_are_pinned_and_consistent(self):
        claude_pkg = json.loads((ROOT / 'runtime/claude/package.json').read_text(encoding='utf-8'))
        claude_lock = json.loads((ROOT / 'runtime/claude/package-lock.json').read_text(encoding='utf-8'))
        expected = claude_pkg['dependencies']['@anthropic-ai/claude-code']
        self.assertEqual(claude_lock['packages']['node_modules/@anthropic-ai/claude-code']['version'], expected)
        self.assertIn('node_modules/@anthropic-ai/claude-code-linux-x64', claude_lock['packages'])
        self.assertIn('node_modules/@anthropic-ai/claude-code-linux-arm64', claude_lock['packages'])

        agy_manifest = json.loads((ROOT / 'runtime/antigravity/manifest.json').read_text(encoding='utf-8'))
        self.assertTrue(agy_manifest['version'])
        for arch in ('linux-x64', 'linux-arm64'):
            entry = agy_manifest['platforms'][arch]
            self.assertTrue(entry['url'].startswith('https://'))
            self.assertRegex(entry['sha512'], r'^[0-9a-f]{128}$')

        model_manifest = json.loads((ROOT / 'runtime/semantic-model/manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(model_manifest['repo_id'], 'intfloat/multilingual-e5-small')
        self.assertRegex(model_manifest['revision'], r'^[0-9a-f]{40}$')
        for filename, digest in model_manifest['files'].items():
            self.assertTrue(filename)
            self.assertRegex(digest, r'^[0-9a-f]{64}$')


if __name__ == '__main__':
    unittest.main()
