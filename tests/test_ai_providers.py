import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from hiring_scraper.app import codex_runtime, matching_budget, remote_matching
from hiring_scraper.matching_v3 import score as matching_score, weights as W


def _write_claude_fixture(folder: Path) -> Path:
    executable = folder / 'fake-claude'
    executable.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

config_dir = Path(os.environ['CLAUDE_CONFIG_DIR'])
config_dir.mkdir(parents=True, exist_ok=True)
root = Path(os.environ['HOME']).parent
args = sys.argv[1:]
settings = json.loads((root / 'fixture.json').read_text()) if (root / 'fixture.json').exists() else {}
creds = config_dir / '.credentials.json'

if args[:2] == ['auth', 'status']:
    data = json.loads(creds.read_text()) if creds.exists() else {}
    if data.get('auth_mode') == 'claude.ai':
        print(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', 'apiProvider': 'firstParty'}))
        sys.exit(0)
    if data.get('auth_mode') == 'apiKey':
        print(json.dumps({'loggedIn': True, 'authMethod': 'apiKey', 'apiProvider': 'firstParty'}))
        sys.exit(0)
    print(json.dumps({'loggedIn': False, 'authMethod': 'none', 'apiProvider': 'firstParty'}))
    sys.exit(1)

if args[:2] == ['auth', 'login']:
    print('Opening browser to sign in...', flush=True)
    print('If the browser did not open, visit:', flush=True)
    print('https://claude.ai/oauth/authorize?state=test-state-123', flush=True)
    print('Paste code here if prompted > ', end='', flush=True)
    code = sys.stdin.readline().strip()
    if code == 'valid-claude-code':
        creds.write_text(json.dumps({'auth_mode': 'claude.ai', 'token': 'secret-claude-token'}))
        sys.exit(0)
    print('Invalid authorization code', file=sys.stderr, flush=True)
    sys.exit(1)

if args[:2] == ['auth', 'logout']:
    creds.unlink(missing_ok=True)
    sys.exit(0)

if '-p' in args:
    prompt = sys.stdin.read()
    mcp_cfg = None
    if '--mcp-config' in args:
        mcp_cfg = json.loads(Path(args[args.index('--mcp-config') + 1]).read_text())
    (root / 'seen.json').write_text(json.dumps({
        'args': args, 'env': dict(os.environ), 'prompt': prompt, 'cwd': os.getcwd(), 'mcp': mcp_cfg,
    }))
    if settings.get('fail'):
        print(settings.get('stderr', 'HTTP 429 rate limit secret-claude-token'), file=sys.stderr)
        sys.exit(settings.get('exit_code', 1))
    if '--output-format' in args and args[args.index('--output-format') + 1] == 'stream-json':
        print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Filled form with Claude'}]}}), flush=True)
        print(json.dumps({'type': 'result', 'is_error': False, 'result': 'done'}), flush=True)
        sys.exit(0)
    if settings.get('result_envelope'):
        print(json.dumps(settings['result_envelope']))
        sys.exit(0)
    print(json.dumps({'type': 'result', 'is_error': False, 'structured_output': settings.get('result', {'answer': 'claude-ok'})}))
    sys.exit(0)

sys.exit(2)
''')
    executable.chmod(0o700)
    return executable


def _write_antigravity_fixture(folder: Path) -> Path:
    executable = folder / 'fake-agy'
    executable.write_text('''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

home = Path(os.environ['HOME'])
gemini_dir = home / '.gemini'
gemini_dir.mkdir(parents=True, exist_ok=True)
root = home.parent
args = sys.argv[1:]
settings = json.loads((root / 'fixture.json').read_text()) if (root / 'fixture.json').exists() else {}
creds = gemini_dir / 'token.json'

if args[:2] == ['login', '--status']:
    if creds.exists():
        print('Signed in')
        sys.exit(0)
    print('Error: not signed in', file=sys.stderr)
    sys.exit(1)

if args[:2] == ['login', '--no-browser']:
    print('Open this URL in a browser to sign in with Google:', flush=True)
    print('  https://accounts.google.com/o/oauth2/auth?client_id=test&state=agy-123', flush=True)
    print('Paste the authorization code (or full callback URL) and press Enter:', flush=True)
    code = sys.stdin.readline().strip()
    if code in ('valid-agy-code', 'https://antigravity.google/oauth-callback?code=valid-agy-code'):
        creds.write_text(json.dumps({'signed_in': True, 'access_token': 'secret-agy-token'}))
        sys.exit(0)
    print('Error: invalid code', file=sys.stderr, flush=True)
    sys.exit(1)

if args[:1] == ['logout']:
    creds.unlink(missing_ok=True)
    sys.exit(0)

if args[:2] == ['usage', '--json']:
    if settings.get('usage_payload') is not None:
        print(json.dumps(settings['usage_payload']))
        sys.exit(0)
    print('unsupported', file=sys.stderr)
    sys.exit(1)

if '--input-format' in args:
    raw_stdin = sys.stdin.read()
    lines = [json.loads(line) for line in raw_stdin.splitlines() if line.strip()]
    settings_file = json.loads(Path(args[args.index('--settings') + 1]).read_text()) if '--settings' in args else None
    schema_file = json.loads(Path(args[args.index('--json-schema') + 1]).read_text()) if '--json-schema' in args else None
    mcp_path = Path(os.getcwd()) / '.agents' / 'mcp_config.json'
    mcp_cfg = json.loads(mcp_path.read_text()) if mcp_path.exists() else None
    (root / 'seen.json').write_text(json.dumps({
        'args': args, 'env': dict(os.environ), 'messages': lines, 'cwd': os.getcwd(),
        'settings': settings_file, 'schema': schema_file, 'mcp': mcp_cfg,
    }))
    if settings.get('auth_prompt'):
        print('Authentication required. Please visit the URL to log in:', file=sys.stderr, flush=True)
        time.sleep(10)
        sys.exit(1)
    if settings.get('fail'):
        print(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': settings.get('error', 'model not recognized secret-agy-token')}}), flush=True)
        sys.exit(0)
    if mcp_cfg is not None:
        print(json.dumps({'event': 'step_update', 'step_update': {'text_delta': 'Working...'}}), flush=True)
        print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Filled form with Antigravity'}}), flush=True)
        sys.exit(0)
    payload = settings.get('result', {'answer': 'agy-ok'})
    print(json.dumps({'event': 'init', 'init': {'cwd': os.getcwd()}}), flush=True)
    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': payload, 'response': json.dumps(payload)}}), flush=True)
    sys.exit(0)

sys.exit(2)
''')
    executable.chmod(0o700)
    return executable


class MultiProviderRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix='radius-providers-test-')
        self.root = Path(self.folder.name)
        self.claude_bin = _write_claude_fixture(self.root)
        self.agy_bin = _write_antigravity_fixture(self.root)
        self.env = patch.dict(os.environ, {
            'RADIUS_CODEX_STATE_DIR': str(self.root),
            'RADIUS_CLAUDE_BIN': str(self.claude_bin),
            'RADIUS_ANTIGRAVITY_BIN': str(self.agy_bin),
            'ANTHROPIC_API_KEY': 'must-not-be-used',
            'CLAUDE_CODE_OAUTH_TOKEN': 'must-not-be-used',
            'GEMINI_API_KEY': 'must-not-be-used',
            'GOOGLE_API_KEY': 'must-not-be-used',
            'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/tmp/must-not-inherit',
            'T3CODE_HOST': 'must-not-be-inherited',
        })
        self.env.start()
        codex_runtime._invalidate_connected_cache()

    def tearDown(self):
        codex_runtime._invalidate_connected_cache()
        self.env.stop()
        self.folder.cleanup()

    def _connect_claude(self, mode='claude.ai'):
        creds = self.root / 'providers/claude/home/.claude/.credentials.json'
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text(json.dumps({'auth_mode': mode}))

    def _connect_antigravity(self):
        creds = self.root / 'providers/antigravity/home/.gemini/token.json'
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text(json.dumps({'signed_in': True}))

    def test_provider_selection_and_per_provider_models_stay_isolated(self):
        self.assertEqual(codex_runtime.selected_provider(), 'codex')
        codex_runtime.set_model('gpt-6.1-sol', provider='codex')
        codex_runtime.set_provider('claude')
        self.assertEqual(codex_runtime.selected_provider(), 'claude')
        self.assertIsNone(codex_runtime.selected_model())
        codex_runtime.set_model('opus')
        codex_runtime.set_provider('antigravity')
        codex_runtime.set_model('gemini-4-neon')
        self.assertEqual(codex_runtime.selected_model('codex'), 'gpt-6.1-sol')
        self.assertEqual(codex_runtime.selected_model('claude'), 'opus')
        self.assertEqual(codex_runtime.selected_model('antigravity'), 'gemini-4-neon')
        with self.assertRaises(HTTPException) as raised:
            codex_runtime.set_provider('unknown')
        self.assertEqual(raised.exception.status_code, 422)

    def test_claude_code_paste_login_rejects_bad_codes_and_api_key_auth(self):
        self._connect_claude('apiKey')
        self.assertFalse(codex_runtime.status('claude')['enabled'])
        (self.root / 'providers/claude/home/.claude/.credentials.json').unlink()
        codex_runtime._invalidate_connected_cache()

        codex_runtime.start_login('claude')
        deadline = time.monotonic() + 3
        state = {}
        while time.monotonic() < deadline:
            state = codex_runtime.status('claude')
            if state.get('verification_url'):
                break
            time.sleep(0.03)
        self.assertEqual(state['login_state'], 'pending')
        self.assertEqual(state['login_flow'], 'code_paste')
        self.assertTrue(state['verification_url'].startswith('https://claude.ai/oauth/authorize'))

        with self.assertRaises(HTTPException) as bad:
            codex_runtime.submit_login_code('line1\nline2', provider='claude')
        self.assertEqual(bad.exception.status_code, 422)

        completed = codex_runtime.submit_login_code('valid-claude-code', provider='claude')
        self.assertTrue(completed['enabled'])
        self.assertNotIn('secret-claude-token', json.dumps(completed))

        disconnected = codex_runtime.logout('claude')
        self.assertFalse(disconnected['enabled'])

    def test_claude_generate_and_tool_agent_isolate_env_and_tools(self):
        self._connect_claude()
        codex_runtime.set_provider('claude')
        codex_runtime.set_model('sonnet')
        schema = {'type': 'object', 'properties': {'answer': {'type': 'string'}}, 'required': ['answer']}
        result = codex_runtime.generate('Private CV text', schema, reasoning_effort='medium')
        self.assertEqual(result, {'answer': 'claude-ok'})
        seen = json.loads((self.root / 'providers/claude/seen.json').read_text())
        self.assertEqual(seen['prompt'], 'Private CV text')
        self.assertNotIn('Private CV text', json.dumps(seen['args']))
        self.assertEqual(seen['args'][seen['args'].index('--tools') + 1], '')
        self.assertIn('--strict-mcp-config', seen['args'])
        self.assertIn('--no-session-persistence', seen['args'])
        self.assertIn('--disable-slash-commands', seen['args'])
        self.assertEqual(seen['args'][seen['args'].index('--model') + 1], 'sonnet')
        self.assertEqual(seen['args'][seen['args'].index('--effort') + 1], 'medium')
        for secret in ('ANTHROPIC_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN', 'T3CODE_HOST'):
            self.assertNotIn(secret, seen['env'])

        events = []
        codex_runtime.run_tool_agent(
            'Fill the form', mcp_command=['python3', '-m', 'radius_mcp'], on_event=events.append, provider='claude',
        )
        seen_agent = json.loads((self.root / 'providers/claude/seen.json').read_text())
        self.assertEqual(seen_agent['mcp']['mcpServers']['radius']['command'], 'python3')
        self.assertEqual(seen_agent['args'][seen_agent['args'].index('--allowedTools') + 1], 'mcp__radius__*')
        self.assertEqual(events, [{'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Filled form with Claude'}}])

    def test_claude_error_sanitization_and_unmetered_usage(self):
        self._connect_claude()
        usage = codex_runtime.subscription_usage('claude')
        self.assertTrue(usage['allowed'])
        self.assertEqual(usage['reason'], 'unmetered')
        self.assertEqual(matching_budget.classify(usage), matching_budget.Budget('normal'))

        (self.root / 'providers/claude/fixture.json').write_text(json.dumps({'fail': True}))
        with self.assertRaises(HTTPException) as raised:
            codex_runtime.generate('Private CV', {'type': 'object'}, provider='claude')
        self.assertEqual(raised.exception.status_code, 502)
        self.assertIn('rate limit', raised.exception.detail.lower())
        self.assertNotIn('secret-claude-token', raised.exception.detail)

    def test_antigravity_login_generate_tool_agent_and_usage(self):
        codex_runtime.start_login('antigravity')
        deadline = time.monotonic() + 3
        state = {}
        while time.monotonic() < deadline:
            state = codex_runtime.status('antigravity')
            if state.get('verification_url'):
                break
            time.sleep(0.03)
        self.assertEqual(state['login_state'], 'pending')
        self.assertTrue(state['verification_url'].startswith('https://accounts.google.com/o/oauth2/auth'))

        completed = codex_runtime.submit_login_code(
            'https://antigravity.google/oauth-callback?code=valid-agy-code', provider='antigravity',
        )
        self.assertTrue(completed['enabled'])
        self.assertNotIn('secret-agy-token', json.dumps(completed))

        codex_runtime.set_provider('antigravity')
        codex_runtime.set_model('gemini-4-neon')
        schema = {'type': 'object', 'properties': {'answer': {'type': 'string'}}, 'required': ['answer']}
        result = codex_runtime.generate('Private CV text', schema, reasoning_effort='high')
        self.assertEqual(result, {'answer': 'agy-ok'})
        seen = json.loads((self.root / 'providers/antigravity/seen.json').read_text())
        self.assertEqual(seen['messages'], [{'event': 'user', 'message': {'content': 'Private CV text'}}])
        self.assertNotIn('Private CV text', json.dumps(seen['args']))
        self.assertEqual(seen['schema'], schema)
        self.assertEqual(seen['settings']['toolPermission'], 'strict')
        self.assertIn('command(*)', seen['settings']['permissions']['deny'])
        self.assertIn('mcp(*)', seen['settings']['permissions']['deny'])
        for secret in ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'DBUS_SESSION_BUS_ADDRESS', 'T3CODE_HOST'):
            self.assertNotIn(secret, seen['env'])

        events = []
        codex_runtime.run_tool_agent(
            'Fill the form', mcp_command=['python3', '-m', 'radius_mcp'], on_event=events.append, provider='antigravity',
        )
        seen_agent = json.loads((self.root / 'providers/antigravity/seen.json').read_text())
        self.assertEqual(seen_agent['mcp']['mcpServers']['radius']['command'], 'python3')
        self.assertEqual(seen_agent['settings']['permissions']['allow'], ['mcp(radius/*)'])
        self.assertIn('command(*)', seen_agent['settings']['permissions']['deny'])
        self.assertEqual(events, [{'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Filled form with Antigravity'}}])

        unmetered = codex_runtime.subscription_usage('antigravity')
        self.assertTrue(unmetered['allowed'])
        self.assertEqual(unmetered['reason'], 'unmetered')

        (self.root / 'providers/antigravity/fixture.json').write_text(json.dumps({
            'usage_payload': {'quotas': [{'remaining_percent': 60, 'resets_at': int(time.time()) + 3600}]},
        }))
        metered = codex_runtime.subscription_usage('antigravity')
        self.assertTrue(metered['available'])
        self.assertTrue(metered['allowed'])
        self.assertEqual(metered['used_percent'], 40.0)

        (self.root / 'providers/antigravity/fixture.json').write_text(json.dumps({'auth_prompt': True}))
        with self.assertRaises(HTTPException) as auth_err:
            codex_runtime.generate('Private CV', schema, provider='antigravity', timeout=5)
        self.assertEqual(auth_err.exception.status_code, 502)
        self.assertIn('authentication failed or expired', auth_err.exception.detail.lower())

        disconnected = codex_runtime.logout('antigravity')
        self.assertFalse(disconnected['enabled'])

    def test_remote_matching_routes_claude_and_antigravity_and_calibrates_scores(self):
        self._connect_claude()
        self._connect_antigravity()

        for mode_name, expected_provider, expected_model in (
            ('claude', 'claude', 'haiku'),
            ('antigravity', 'antigravity', 'gemini-4-hydrogen'),
        ):
            with self.subTest(mode=mode_name):
                remote_matching.set_mode(mode_name)
                self.assertTrue(remote_matching.use_luna())
                self.assertEqual(remote_matching.status(), {'mode': mode_name, 'ready': True, 'reason': ''})
                captured = []

                def fake_generate(prompt, schema, **kwargs):
                    captured.append(kwargs)
                    return {'analysis': 'OCC Engineering\nIND Software\nDUTIES\nREQUIREMENTS\nEND'}

                with patch.object(remote_matching.codex_runtime, 'generate', side_effect=fake_generate):
                    remote_matching.analyse_lines(['Job title: Engineer'])
                self.assertEqual(captured[-1]['provider'], expected_provider)
                self.assertEqual(captured[-1]['model'], expected_model)

                evidence = remote_matching.evidence_from_reply(
                    {'items': [], 'role': {'index': 0, 'support': 0.8}, 'domain': {'line': 0, 'support': 0.7}},
                    {'occupation': 'Engineering', 'industry': 'Software', 'duties': [], 'requirements': []},
                    'Engineer',
                    {'units': [{'source': 'cv.experiences[0]', 'text': 'Built systems'}], 'roles': ['Engineer']},
                )
                self.assertEqual(evidence['provider'], mode_name)

        job = {'title': 'Engineer', 'description': 'Build systems', 'location': 'Berlin'}
        profile = {'skills': ['Python'], 'roles': ['Engineer']}
        analysis = {
            'occupation': 'Engineering', 'industry': 'Software',
            'duties': [{'text': 'Build systems'}], 'requirements': [],
        }
        evidence_claude = {
            'provider': 'claude', 'items': [{'ref': 'd0', 'support': 0.7, 'quote': 'Built systems', 'source': 'cv.experiences[0]'}],
            'role': {'support': 0.8, 'role': 'Engineer'},
            'domain': {'support': 0.7, 'quote': 'Built systems', 'source': 'cv.experiences[0]', 'field': 'Engineering; Software'},
        }
        evidence_luna = {**evidence_claude, 'provider': 'luna'}
        self.assertEqual(
            matching_score.match_job_v3(job, profile, analysis=analysis, evidence=evidence_claude)['score'],
            matching_score.match_job_v3(job, profile, analysis=analysis, evidence=evidence_luna)['score'],
        )
        self.assertNotEqual(W.LUNA_CALIBRATION_KNOTS, W.CALIBRATION_KNOTS)

    def test_application_generation_router_endpoints_for_all_providers(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from hiring_scraper.app import application_generation

        app = FastAPI()
        app.include_router(application_generation.router)
        with TestClient(app) as client:
            res = client.put('/api/v1/application-preparation/provider', json={'provider': 'claude'})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()['active_provider'], 'claude')
            self.assertEqual(res.json()['provider_id'], 'claude')

            res = client.post('/api/v1/application-preparation/login', json={'provider': 'claude'})
            self.assertEqual(res.status_code, 200)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                poll = client.get('/api/v1/application-preparation?provider=claude').json()
                if poll.get('verification_url'):
                    break
                time.sleep(0.03)
            self.assertEqual(poll['login_state'], 'pending')

            res = client.post('/api/v1/application-preparation/login/code', json={'provider': 'claude', 'code': 'valid-claude-code'})
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.json()['enabled'])

            res = client.put('/api/v1/application-preparation/model', json={'provider': 'claude', 'model': 'opus'})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()['model'], 'opus')

            res = client.get('/api/v1/application-preparation/usage')
            self.assertEqual(res.status_code, 200)
            usage = res.json()
            self.assertTrue(usage['connected'])
            self.assertEqual(usage['provider_id'], 'claude')
            self.assertTrue(usage['allowed'])
            self.assertFalse(usage['metered'])

            res = client.put('/api/v1/matching-model', json={'mode': 'claude'})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json(), {'mode': 'claude', 'ready': True, 'reason': ''})

            res = client.put('/api/v1/matching-model', json={'mode': 'antigravity'})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json()['mode'], 'antigravity')
            self.assertFalse(res.json()['ready'])


if __name__ == '__main__':
    unittest.main()
