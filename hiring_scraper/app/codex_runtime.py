from contextlib import contextmanager
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from hiring_scraper.app.http_errors import http_exception, http_exception_types

from .codex_usage import evaluate, UsageUnavailable

LOG = logging.getLogger(__name__)

PROVIDERS = ('codex', 'claude', 'antigravity')
DEFAULT_PROVIDER = 'codex'
DEVICE_URL = 'https://auth.openai.com/codex/device'
LOGIN_SECONDS = 900
GENERATION_SECONDS = 600
USAGE_SECONDS = 8
USAGE_MAX_BYTES = 128 * 1024
_ansi = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_disabled = ('shell_tool', 'unified_exec', 'code_mode', 'code_mode_host', 'view_image',
             'multi_agent', 'multi_agent_v2', 'apps', 'plugins', 'hooks', 'skill_search',
             'browser_use', 'browser_use_external', 'computer_use', 'image_generation',
             'sleep_tool', 'daemon_auto_start', 'recommended_plugins', 'goals')

_PROVIDER_META = {
    'codex': {
        'id': 'codex',
        'label': 'ChatGPT',
        'provider': 'ChatGPT subscription',
        'binary_env': 'RADIUS_CODEX_BIN',
        'default_binary': 'codex',
        'model_env': 'APPLICATION_AI_MODEL',
        'usage_url': 'https://chatgpt.com/settings/usage',
        'login_flow': 'device_code',
        'metered': True,
        'auth_url_pattern': None,
    },
    'claude': {
        'id': 'claude',
        'label': 'Claude',
        'provider': 'Claude subscription',
        'binary_env': 'RADIUS_CLAUDE_BIN',
        'default_binary': 'claude',
        'model_env': 'RADIUS_CLAUDE_MODEL',
        'usage_url': 'https://claude.ai/settings/usage',
        'login_flow': 'code_paste',
        'metered': False,
        'auth_url_pattern': re.compile(r'https://(?:claude\.ai|platform\.claude\.com)/oauth/authorize\S*'),
    },
    'antigravity': {
        'id': 'antigravity',
        'label': 'Google Antigravity',
        'provider': 'Google Antigravity',
        'binary_env': 'RADIUS_ANTIGRAVITY_BIN',
        'default_binary': 'agy',
        'model_env': 'RADIUS_ANTIGRAVITY_MODEL',
        'usage_url': 'https://antigravity.google/docs/cli/commands/usage',
        'login_flow': 'code_paste',
        'metered': False,
        'auth_url_pattern': re.compile(r'https://accounts\.google\.com/o/oauth2/auth\S*'),
    },
}

_CLAUDE_EFFORTS = frozenset({'low', 'medium', 'high', 'xhigh', 'max'})
_ANTIGRAVITY_EFFORTS = frozenset({'none', 'low', 'medium', 'high', 'xhigh', 'max'})
_ANTIGRAVITY_DENY_ALL_TOOLS = (
    'command(*)', 'write_file(*)', 'read_file(*)', 'read_url(*)',
    'execute_url(*)', 'download_url(*)', 'mcp(*)',
)
_ANTIGRAVITY_DENY_NON_MCP_TOOLS = (
    'command(*)', 'write_file(*)', 'read_file(*)', 'read_url(*)',
    'execute_url(*)', 'download_url(*)',
)


def _root():
    return Path(os.environ.get('RADIUS_CODEX_STATE_DIR', str(Path.home() / '.local/state/radius/codex'))).absolute()


def _resolve_provider(provider=None):
    if provider is None:
        return selected_provider()
    normalized = str(provider).strip().lower()
    if normalized not in _PROVIDER_META:
        raise http_exception(422, 'Choose a supported AI provider: codex, claude, or antigravity.')
    return normalized


def _provider_root(provider='codex'):
    resolved = _resolve_provider(provider)
    root = _root()
    if resolved == 'codex':
        return root
    return root / 'providers' / resolved


def _prepare(root):
    if root.is_symlink() or (root / 'home').is_symlink():
        raise http_exception(503, 'Use a private directory for the Radius AI connection.')
    root.mkdir(mode=0o700, parents=True, exist_ok=True); root.chmod(0o700)
    home = root / 'home'
    home.mkdir(mode=0o700, exist_ok=True); home.chmod(0o700)
    return home


def _binary(provider='codex'):
    meta = _PROVIDER_META[_resolve_provider(provider)]
    binary = shutil.which(os.environ.get(meta['binary_env'], meta['default_binary']))
    if not binary:
        raise http_exception(
            503,
            f'The {meta["label"]} runtime is unavailable. Use the Radius release image or install its pinned runtime.',
        )
    return binary


def _environment(root, workspace=None, *, provider='codex'):
    home = _prepare(root)
    resolved = _resolve_provider(provider)
    result = {'PATH': '/usr/local/bin:' + os.defpath, 'LANG': 'C.UTF-8', 'NO_COLOR': '1'}
    if resolved == 'codex':
        result.update({'HOME': str(workspace or home), 'CODEX_HOME': str(home)})
        extra = ('SSL_CERT_FILE', 'SSL_CERT_DIR', 'CODEX_CA_CERTIFICATE')
    elif resolved == 'claude':
        config_dir = home / '.claude'
        config_dir.mkdir(mode=0o700, exist_ok=True); config_dir.chmod(0o700)
        result.update({
            'HOME': str(home),
            'CLAUDE_CONFIG_DIR': str(config_dir),
            'DISABLE_AUTOUPDATER': '1',
            'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
            'BROWSER': 'false',
        })
        extra = ('SSL_CERT_FILE', 'SSL_CERT_DIR')
    else:
        for sub in ('.config', '.local/share', '.cache', '.gemini'):
            subdir = home / sub
            subdir.mkdir(mode=0o700, parents=True, exist_ok=True); subdir.chmod(0o700)
        result.update({
            'HOME': str(home),
            'XDG_CONFIG_HOME': str(home / '.config'),
            'XDG_DATA_HOME': str(home / '.local/share'),
            'XDG_CACHE_HOME': str(home / '.cache'),
            'BROWSER': 'false',
        })
        extra = ('SSL_CERT_FILE', 'SSL_CERT_DIR')
    for key in extra:
        if os.environ.get(key):
            result[key] = os.environ[key]
    return result


def _command(subcommand):
    return [_binary('codex'), subcommand, '-c', 'forced_login_method="chatgpt"', '-c', 'cli_auth_credentials_store="file"',
            '-c', 'model_provider="openai"']


@contextmanager
def _lock(root, *, shared=False, provider='codex'):
    _prepare(root)
    label = _PROVIDER_META[_resolve_provider(provider)]['label']
    descriptor = os.open(root / 'runtime.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise http_exception(409, f'The {label} connection is busy signing in or preparing documents. Try again shortly.') from None
        yield descriptor
    finally:
        os.close(descriptor)


_DEFAULT_INFERENCE_CONCURRENCY = 25


def inference_concurrency():
    for name in ('RADIUS_APPLICATION_AI_CONCURRENCY', 'RADIUS_CODEX_CONCURRENCY', 'RADIUS_MATCH_AI_CONCURRENCY'):
        raw = os.getenv(name)
        if raw is None or not raw.strip():
            continue
        try:
            return max(1, int(raw))
        except ValueError:
            return _DEFAULT_INFERENCE_CONCURRENCY
    return _DEFAULT_INFERENCE_CONCURRENCY


@contextmanager
def _generation_lease(root, *, provider='codex'):
    label = _PROVIDER_META[_resolve_provider(provider)]['label']
    with _lock(root, shared=True, provider=provider) as account:
        for slot in range(inference_concurrency()):
            descriptor = os.open(root / f'inference-{slot}.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield (account, descriptor)
                return
            finally:
                os.close(descriptor)
        raise http_exception(409, f'All {label} inference slots are busy. Try again shortly.')


def _write(root, data):
    descriptor, name = tempfile.mkstemp(prefix='login-', dir=root)
    try:
        with os.fdopen(descriptor, 'w') as output:
            json.dump(data, output)
        os.replace(name, root / 'login.json')
    finally:
        Path(name).unlink(missing_ok=True)


def _read(root):
    try:
        path = root / 'login.json'
        if path.stat().st_size > 16000:
            return {}
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


_CONNECTED_CACHE_TTL = 60.0
_CONNECTED_CACHE_LOCK = threading.Lock()
_CONNECTED_CACHE: dict[tuple[str, str], tuple[str, float, bool]] = {}

_ACTIVE_LOGINS_LOCK = threading.Lock()
_ACTIVE_LOGINS: dict[tuple[str, str], subprocess.Popen] = {}


def _auth_fingerprint(auth_path: Path) -> str | None:
    try:
        stat = auth_path.stat()
        if not auth_path.is_file():
            return None
        if stat.st_size <= 256 * 1024:
            return hashlib.sha256(auth_path.read_bytes()).hexdigest()
        return f'{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_size}'
    except OSError:
        return None


def _tree_fingerprint(paths: list[Path]) -> str:
    hasher = hashlib.sha256()
    found = False
    for path in paths:
        if path.is_file():
            fp = _auth_fingerprint(path)
            if fp is not None:
                found = True
                hasher.update(f'{path}:{fp}\n'.encode('utf-8'))
        elif path.is_dir():
            for child in sorted(path.rglob('*')):
                if child.is_symlink() or not child.is_file():
                    continue
                if child.name.endswith(('.log', '.lock', '.tmp', '.wal', '.shm')):
                    continue
                try:
                    st = child.stat()
                except OSError:
                    continue
                found = True
                hasher.update(f'{child}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}\n'.encode('utf-8'))
    return hasher.hexdigest() if found else 'empty'


def _invalidate_connected_cache(root=None):
    with _CONNECTED_CACHE_LOCK:
        if root is None:
            _CONNECTED_CACHE.clear()
        else:
            root_key = str(root)
            for key in [k for k in _CONNECTED_CACHE if k[0] == root_key]:
                _CONNECTED_CACHE.pop(key, None)


def _connected(root, *, provider='codex'):
    resolved = _resolve_provider(provider)
    meta = _PROVIDER_META[resolved]
    binary = shutil.which(os.environ.get(meta['binary_env'], meta['default_binary'])) or ''
    if not binary:
        return False
    if resolved == 'codex':
        auth_path = root / 'home/auth.json'
        fingerprint = _auth_fingerprint(auth_path)
        if fingerprint is None:
            _invalidate_connected_cache(root)
            return False
    elif resolved == 'claude':
        home = root / 'home'
        if not home.is_dir():
            _invalidate_connected_cache(root)
            return False
        fingerprint = _tree_fingerprint([home / '.claude/.credentials.json', home / '.claude.json', home / '.claude/credentials.json'])
    else:
        home = root / 'home'
        if not home.is_dir():
            _invalidate_connected_cache(root)
            return False
        fingerprint = _tree_fingerprint([home / '.gemini', home / '.config', home / '.local/share'])

    cache_key = (str(root), binary)
    now = time.monotonic()
    with _CONNECTED_CACHE_LOCK:
        cached = _CONNECTED_CACHE.get(cache_key)
        if cached is not None and cached[0] == fingerprint and now - cached[1] < _CONNECTED_CACHE_TTL:
            return cached[2]

    try:
        if resolved == 'codex':
            result = subprocess.run(_command('login') + ['status'], env=_environment(root, provider='codex'),
                                    cwd=root, capture_output=True, text=True, timeout=8)
            connected = result.returncode == 0 and 'logged in using chatgpt' in (result.stdout + result.stderr).lower()
        elif resolved == 'claude':
            result = subprocess.run([binary, 'auth', 'status', '--json'], env=_environment(root, provider='claude'),
                                    cwd=root, capture_output=True, text=True, timeout=8)
            connected = False
            if result.returncode == 0:
                payload = json.loads(result.stdout or '{}')
                if isinstance(payload, dict) and payload.get('loggedIn') is True:
                    method = str(payload.get('authMethod') or '').strip().lower()
                    connected = method not in ('', 'none', 'apikey', 'api_key')
        else:
            result = subprocess.run([binary, 'login', '--status'], env=_environment(root, provider='antigravity'),
                                    cwd=root, capture_output=True, text=True, timeout=8)
            connected = result.returncode == 0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        connected = False

    with _CONNECTED_CACHE_LOCK:
        _CONNECTED_CACHE[cache_key] = (fingerprint, time.monotonic(), connected)
    return connected


def selected_provider():
    root = _root()
    try:
        fd = os.open(root / 'provider.json', os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as source:
            data = json.load(source)
        value = data.get('provider') if isinstance(data, dict) else None
        if isinstance(value, str) and value in _PROVIDER_META:
            return value
    except (OSError, ValueError, TypeError):
        pass
    env_provider = os.environ.get('RADIUS_AI_PROVIDER', '').strip().lower()
    return env_provider if env_provider in _PROVIDER_META else DEFAULT_PROVIDER


def set_provider(provider):
    resolved = _resolve_provider(provider)
    root = _root()
    _prepare(root)
    descriptor, name = tempfile.mkstemp(prefix='provider-', dir=root)
    try:
        with os.fdopen(descriptor, 'w') as output:
            json.dump({'provider': resolved}, output)
        os.replace(name, root / 'provider.json')
    finally:
        Path(name).unlink(missing_ok=True)
    return resolved


def selected_model(provider=None):
    resolved = _resolve_provider(provider)
    root = _provider_root(resolved)
    try:
        fd = os.open(root / 'model.json', os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as source:
            data = json.load(source)
        value = data.get('model') if isinstance(data, dict) else None
        if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}', value):
            return value
    except (OSError, ValueError, TypeError):
        pass
    meta = _PROVIDER_META[resolved]
    return os.environ.get(meta['model_env'], '').strip() or None


def set_model(model, provider=None):
    resolved = _resolve_provider(provider)
    if model is not None and (not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}', model)):
        raise http_exception(422, 'Enter a valid model ID.')
    root = _provider_root(resolved)
    _prepare(root)
    descriptor, name = tempfile.mkstemp(prefix='model-', dir=root)
    try:
        with os.fdopen(descriptor, 'w') as output:
            json.dump({'model': model}, output)
        os.replace(name, root / 'model.json')
    finally:
        Path(name).unlink(missing_ok=True)


def _valid_verification_url(provider, url):
    if not isinstance(url, str) or not url or len(url) > 4096:
        return False
    if provider == 'codex':
        return url == DEVICE_URL
    pattern = _PROVIDER_META[provider]['auth_url_pattern']
    return bool(pattern and pattern.fullmatch(url))


def _provider_status(provider):
    resolved = _resolve_provider(provider)
    meta = _PROVIDER_META[resolved]
    root = _provider_root(resolved)
    available = bool(shutil.which(os.environ.get(meta['binary_env'], meta['default_binary'])))
    connected = available and _connected(root, provider=resolved)
    data = {
        'enabled': connected,
        'available': available,
        'provider': meta['provider'],
        'provider_id': resolved,
        'label': meta['label'],
        'model': selected_model(resolved),
        'login_state': 'connected' if connected else 'disconnected',
        'login_flow': meta['login_flow'],
        'usage_url': meta['usage_url'],
        'metered': meta['metered'],
    }
    if not connected:
        login = _read(root)
        if login.get('state') in {'starting', 'pending'}:
            has_live_handle = True
            if meta['login_flow'] == 'code_paste':
                with _ACTIVE_LOGINS_LOCK:
                    proc = _ACTIVE_LOGINS.get((str(root), resolved))
                    has_live_handle = proc is not None and proc.poll() is None
            if time.time() < login.get('expires_at', 0) and has_live_handle:
                data['login_state'] = login['state']
                if resolved == 'codex':
                    if login.get('verification_url') == DEVICE_URL and re.fullmatch(r'[A-Z0-9]{4,8}-[A-Z0-9]{4,8}', login.get('user_code', '')):
                        data.update(user_code=login['user_code'], verification_url=DEVICE_URL)
                elif _valid_verification_url(resolved, login.get('verification_url')):
                    data['verification_url'] = login['verification_url']
            else:
                data['login_state'] = 'expired'
        elif login.get('state') == 'expired':
            data['login_state'] = 'expired'
        elif login.get('state') == 'error':
            if resolved == 'codex':
                message = 'Sign-in did not complete. Enable device code login in ChatGPT security settings, then try again.'
            else:
                message = f'{meta["label"]} sign-in did not complete. Check the authorization code and try again.'
            data.update(login_state='error', login_error=message)
        if data['login_state'] == 'expired':
            try:
                with _lock(root, provider=resolved):
                    pass
            except http_exception_types() as error:
                if error.status_code != 409:
                    raise
                data['login_state'] = 'starting'
    return data


def status(provider=None):
    active = selected_provider()
    target = _resolve_provider(provider) if provider is not None else active
    providers = {name: _provider_status(name) for name in PROVIDERS}
    return {
        **providers[target],
        'active_provider': active,
        'providers': providers,
    }


def _stop(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def start_login(provider=None):
    resolved = _resolve_provider(provider)
    meta = _PROVIDER_META[resolved]
    binary = _binary(resolved)
    current = _provider_status(resolved)
    if current['enabled'] or current['login_state'] in {'starting', 'pending'}:
        return status(resolved)
    root = _provider_root(resolved)
    lease = _lock(root, provider=resolved)
    descriptor = lease.__enter__()
    try:
        expires = time.time() + LOGIN_SECONDS
        _write(root, {'state': 'starting', 'expires_at': expires})
        if resolved == 'codex':
            cmd = _command('login') + ['--device-auth']
            stdin_mode = subprocess.DEVNULL
        elif resolved == 'claude':
            cmd = [binary, 'auth', 'login', '--claudeai']
            stdin_mode = subprocess.PIPE
        else:
            cmd = [binary, 'login', '--no-browser']
            stdin_mode = subprocess.PIPE
        process = subprocess.Popen(cmd, env=_environment(root, provider=resolved), cwd=root,
                                   stdin=stdin_mode, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, start_new_session=True, pass_fds=(descriptor,))
    except Exception:
        _write(root, {'state': 'error'})
        lease.__exit__(None, None, None)
        raise http_exception(503, f'Could not start {meta["label"]} sign-in. Check the runtime.') from None

    login_key = (str(root), resolved)
    if meta['login_flow'] == 'code_paste':
        with _ACTIVE_LOGINS_LOCK:
            _ACTIVE_LOGINS[login_key] = process

    def monitor():
        captured = ''

        def read_instructions():
            nonlocal captured
            for line in iter(lambda: process.stdout.readline(4097), ''):
                captured = (captured + _ansi.sub('', line))[-8000:]
                if resolved == 'codex':
                    code = re.search(r'\b[A-Z0-9]{4,8}-[A-Z0-9]{4,8}\b', captured)
                    if DEVICE_URL in captured and code:
                        _write(root, {'state': 'pending', 'expires_at': expires,
                                      'verification_url': DEVICE_URL, 'user_code': code[0]})
                else:
                    match = meta['auth_url_pattern'].search(captured)
                    if match:
                        url = match.group(0).rstrip('.,);"\'')
                        if _valid_verification_url(resolved, url):
                            _write(root, {'state': 'pending', 'expires_at': expires, 'verification_url': url})

        reader = threading.Thread(target=read_instructions, daemon=True)
        reader.start()
        try:
            process.wait(timeout=LOGIN_SECONDS)
            reader.join(timeout=2)
            _invalidate_connected_cache(root)
            _write(root, {'state': 'connected' if process.returncode == 0 and _connected(root, provider=resolved) else 'error'})
        except subprocess.TimeoutExpired:
            _stop(process)
            reader.join(timeout=2)
            _write(root, {'state': 'expired'})
        finally:
            if meta['login_flow'] == 'code_paste':
                with _ACTIVE_LOGINS_LOCK:
                    if _ACTIVE_LOGINS.get(login_key) is process:
                        _ACTIVE_LOGINS.pop(login_key, None)
            if process.stdin is not None:
                try:
                    process.stdin.close()
                except OSError:
                    pass
            process.stdout.close()
            lease.__exit__(None, None, None)

    threading.Thread(target=monitor, daemon=True).start()
    return status(resolved)


def submit_login_code(code, provider=None):
    resolved = _resolve_provider(provider)
    meta = _PROVIDER_META[resolved]
    if meta['login_flow'] != 'code_paste':
        raise http_exception(422, f'{meta["label"]} uses device code approval in your browser, not pasted codes.')
    if not isinstance(code, str):
        raise http_exception(422, 'Paste the authorization code from your browser.')
    cleaned = code.strip()
    if not cleaned or len(cleaned) > 2048 or any(ch in cleaned for ch in ('\r', '\n', '\x00')):
        raise http_exception(422, 'Paste a valid single-line authorization code or callback URL.')
    root = _provider_root(resolved)
    login_key = (str(root), resolved)
    with _ACTIVE_LOGINS_LOCK:
        process = _ACTIVE_LOGINS.get(login_key)
    if process is None or process.poll() is not None or process.stdin is None:
        raise http_exception(409, f'No active {meta["label"]} sign-in is waiting for a code. Start sign-in again.')
    try:
        process.stdin.write(cleaned + '\n')
        process.stdin.flush()
        process.stdin.close()
    except OSError:
        raise http_exception(409, f'The {meta["label"]} sign-in session ended. Start sign-in again.') from None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and process.poll() is None:
        time.sleep(0.05)
    settle = time.monotonic() + 1.0
    while time.monotonic() < settle:
        current = _read(root).get('state')
        if current in {'connected', 'error', 'expired'}:
            break
        time.sleep(0.05)
    return status(resolved)


def logout(provider=None):
    resolved = _resolve_provider(provider)
    meta = _PROVIDER_META[resolved]
    root = _provider_root(resolved)
    with _lock(root, provider=resolved):
        try:
            if resolved == 'codex':
                cmd = _command('logout')
            elif resolved == 'claude':
                cmd = [_binary('claude'), 'auth', 'logout']
            else:
                cmd = [_binary('antigravity'), 'logout']
            result = subprocess.run(cmd, env=_environment(root, provider=resolved), cwd=root,
                                    capture_output=True, timeout=15)
            if result.returncode:
                raise OSError()
        except (OSError, subprocess.TimeoutExpired):
            raise http_exception(503, f'Could not disconnect {meta["label"]}. Try again from this Radius instance.') from None
        _invalidate_connected_cache(root)
        _write(root, {'state': 'disconnected'})
    return status(resolved)


def _unmetered_usage(provider, *, connected, limit_percent=100):
    base = evaluate(None, limit_percent=limit_percent)
    if not connected:
        return {**base, 'reason': 'disconnected', 'provider': provider, 'metered': False}
    return {**base, 'available': False, 'allowed': True, 'reason': 'unmetered', 'provider': provider, 'metered': False}


def _parse_antigravity_usage(payload, *, limit_percent=100):
    if not isinstance(payload, dict):
        return None
    buckets = payload.get('quotas') or payload.get('limits') or payload.get('rateLimits')
    if not isinstance(buckets, list) or not buckets:
        return None
    used_values = []
    resets = []
    for item in buckets:
        if not isinstance(item, dict):
            continue
        used = item.get('used_percent')
        if used is None and isinstance(item.get('remaining_percent'), (int, float)):
            used = 100.0 - float(item['remaining_percent'])
        if used is None and isinstance(item.get('remainingFraction'), (int, float)):
            used = (1.0 - float(item['remainingFraction'])) * 100.0
        if isinstance(used, (int, float)) and not isinstance(used, bool) and 0 <= used <= 100:
            used_values.append(float(used))
            reset = item.get('resets_at') or item.get('reset_at') or item.get('resetsAt')
            if isinstance(reset, (int, float)) and not isinstance(reset, bool) and reset > time.time():
                resets.append(int(reset))
    if not used_values:
        return None
    worst = max(used_values)
    allowed = worst < limit_percent
    base = evaluate(None, limit_percent=limit_percent)
    return {
        **base,
        'available': True,
        'allowed': allowed,
        'reason': 'ready' if allowed else 'usage_limit_reached',
        'used_percent': round(worst, 1),
        'resets_at': max(resets) if resets else None,
        'provider': 'antigravity',
        'metered': True,
    }


def subscription_usage(provider=None, *, limit_percent=100):
    resolved = _resolve_provider(provider)
    root = _provider_root(resolved)
    if resolved == 'codex':
        try:
            with _lock(root, shared=True, provider='codex'):
                return _subscription_usage(root, limit_percent=limit_percent)
        except http_exception_types():
            return evaluate(None, limit_percent=limit_percent)
    try:
        with _lock(root, shared=True, provider=resolved):
            connected = _connected(root, provider=resolved)
            if not connected:
                return _unmetered_usage(resolved, connected=False, limit_percent=limit_percent)
            if resolved == 'claude':
                return _unmetered_usage('claude', connected=True, limit_percent=limit_percent)
            try:
                binary = _binary('antigravity')
                result = subprocess.run([binary, 'usage', '--json'],
                                        env=_environment(root, provider='antigravity'),
                                        cwd=root, capture_output=True, text=True, timeout=USAGE_SECONDS)
                if result.returncode == 0 and len(result.stdout.encode('utf-8')) <= USAGE_MAX_BYTES:
                    parsed = _parse_antigravity_usage(json.loads(result.stdout), limit_percent=limit_percent)
                    if parsed is not None:
                        return parsed
            except (OSError, ValueError, *http_exception_types(), subprocess.TimeoutExpired):
                pass
            return _unmetered_usage('antigravity', connected=True, limit_percent=limit_percent)
    except http_exception_types():
        return evaluate(None, limit_percent=limit_percent)


def _subscription_usage(root, *, limit_percent=100):
    unavailable = evaluate(None, limit_percent=limit_percent)
    if not (root / 'home/auth.json').is_file():
        return {**unavailable, 'reason': 'disconnected'}
    process = None
    try:
        command = _command('app-server') + ['--listen', 'stdio://']
        for feature in _disabled:
            command += ['-c', f'features.{feature}=false']
        process = subprocess.Popen(command, env=_environment(root), cwd=root,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   start_new_session=True)
        deadline = time.monotonic() + USAGE_SECONDS
        pending = bytearray()
        consumed = 0
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)

            def send(message):
                process.stdin.write(json.dumps(message).encode() + b'\n')
                process.stdin.flush()

            def request(identifier, method, params=None):
                nonlocal consumed
                message = {'id': identifier, 'method': method}
                if params is not None:
                    message['params'] = params
                send(message)
                while True:
                    while b'\n' in pending:
                        line, _, remaining = pending.partition(b'\n')
                        pending[:] = remaining
                        response = json.loads(line)
                        if not isinstance(response, dict):
                            raise UsageUnavailable()
                        if response.get('id') == identifier:
                            if 'error' in response or 'result' not in response:
                                raise UsageUnavailable()
                            return response['result']
                    remaining_time = deadline - time.monotonic()
                    if remaining_time <= 0 or not selector.select(remaining_time):
                        raise UsageUnavailable()
                    chunk = os.read(process.stdout.fileno(), 8192)
                    consumed += len(chunk)
                    if not chunk or consumed > USAGE_MAX_BYTES:
                        raise UsageUnavailable()
                    pending.extend(chunk)

            request(1, 'initialize', {'clientInfo': {'name': 'radius', 'title': 'Radius', 'version': '0.2.0'}})
            send({'method': 'initialized'})
            account = request(2, 'account/read', {'refreshToken': False})
            if (not isinstance(account, dict) or not isinstance(account.get('account'), dict) or
                    account['account'].get('type') != 'chatgpt'):
                return {**unavailable, 'reason': 'disconnected'}
            return evaluate(request(3, 'account/rateLimits/read'), limit_percent=limit_percent)
    except (OSError, ValueError, RecursionError, *http_exception_types()):
        return unavailable
    finally:
        if process is not None:
            _stop(process)
            process.stdin.close()
            process.stdout.close()


def _generation_failure(stderr, returncode, *, label='ChatGPT'):
    diagnostic = _ansi.sub('', stderr).lower()
    if re.search(r'context (?:length|window).*exceed|too many tokens', diagnostic):
        return 'The application exceeds the model context limit. Reduce the CV or job description and try again.'
    if re.search(r'\b429\b|rate.limit|usage limit|too many requests|quota.*exceeded', diagnostic):
        return f'{label} rate limit reached. Check subscription usage and try again after the limit resets.'
    if re.search(r'\b401\b|unauthorized|authentication failed|authentication required|not logged in|not signed in|token.*expired', diagnostic):
        return f'{label} authentication failed or expired. Sign in again in Radius settings.'
    if re.search(r'\b403\b|forbidden', diagnostic):
        return f'{label} denied access to this request. Check that your subscription can use the selected model.'
    if 'model' in diagnostic and re.search(r'not supported|not available|not found|does not exist|no access|not recognized|invalid model', diagnostic):
        return f'The selected {label} model is unavailable for this account. Choose another model in Radius settings.'
    if re.search(r'connection refused|connection reset|dns|failed to connect|error sending request|network error', diagnostic):
        return f'Could not connect to {label}. Check the server network connection and try again.'
    status_match = re.search(r'(?:http(?:/\d(?:\.\d)?)?(?: status(?: code)?)?|status(?: code)?)\s*[:=]?\s*([45]\d\d)\b', diagnostic)
    if status_match:
        code = status_match.group(1)
        if code.startswith('5'):
            return f'{label} returned HTTP {code} (server error). Try again later.'
        return f'{label} returned HTTP {code}. Try again.'
    if re.search(r'service unavailable|bad gateway', diagnostic):
        return f'{label} reported that the service is unavailable. Try again later.'
    return f'{label} runtime exited with code {returncode}; its error could not be classified. Try again.'


def _sanitize_provider_message(message, prompt):
    if prompt:
        message = message.replace(prompt, '[application context]')
        if any(message[i:i + 16] in prompt for i in range(max(0, len(message[:500]) - 15))):
            message = '[provider message omitted because it contains application context]'
    message = message[:500]
    message = re.sub(r'https?://\S+', '[URL]', message, flags=re.I)
    message = re.sub(r'(?i)(bearer\s+|(?:api[_ -]?key|token|authorization)\s*[:=]\s*)[^\s,;]+', r'\1[redacted]', message)
    return ' '.join(message.split())


def _provider_error_detail(diagnostic, prompt):
    decoder = json.JSONDecoder()
    for match in re.finditer(r'\{\s*"error"\s*:', diagnostic):
        try:
            value, _ = decoder.raw_decode(diagnostic[match.start():])
        except (ValueError, RecursionError):
            continue
        error = value.get('error') if isinstance(value, dict) else None
        if isinstance(error, str) and error.strip():
            return _sanitize_provider_message(error, prompt)
        if not isinstance(error, dict) or not isinstance(error.get('message'), str):
            continue
        message = _sanitize_provider_message(error['message'], prompt)
        code = error.get('code')
        if isinstance(code, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', code):
            message = f'{message} (code: {code})'
        return message
    return ''


def _parse_json_object(value):
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        raise ValueError('Expected JSON object')
    text = value.strip()
    if len(text.encode('utf-8')) > 1024 * 1024:
        raise ValueError('Response too large')
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*', '', text)
        text = re.sub(r'\s*```$', '', text).strip()
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError('Expected JSON object')
    return parsed


def _wait_process_with_stdin(process, payload, *, timeout, cancelled, label, auth_prompt_check=None):
    deadline = time.monotonic() + min(timeout, GENERATION_SECONDS)
    first = True
    while True:
        if cancelled and cancelled():
            _stop(process)
            raise http_exception(409, 'Preparation cancelled.')
        if auth_prompt_check and auth_prompt_check():
            _stop(process)
            raise http_exception(502, f'{label} authentication failed or expired. Sign in again in Radius settings.')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _stop(process)
            raise http_exception(504, f'{label} preparation timed out. Your current documents are unchanged.')
        step_timeout = min(remaining, 0.5) if (cancelled or auth_prompt_check) else remaining
        try:
            process.communicate(payload if first else None, timeout=step_timeout)
            return
        except subprocess.TimeoutExpired:
            first = False


def _tail_text(path: Path, limit: int = 65536) -> str:
    with path.open('rb') as stream:
        stream.seek(0, os.SEEK_END)
        stream.seek(max(0, stream.tell() - limit))
        return stream.read().decode('utf-8', errors='replace')


def _raise_generation_failure(diagnostic, returncode, prompt, root, *, label):
    detail = _generation_failure(diagnostic, returncode, label=label)
    if 'authentication failed or expired' in detail.lower():
        _invalidate_connected_cache(root)
    LOG.warning('%s preparation failed: %s', label, detail)
    provider_error = _provider_error_detail(diagnostic, prompt)
    if provider_error:
        detail += ' Provider error: ' + provider_error
    raise http_exception(502, detail)


def generate(prompt, schema, *, timeout=GENERATION_SECONDS, cancelled=None, model=None,
             reasoning_effort=None, usage_limit_percent=None, provider=None):
    resolved = _resolve_provider(provider)
    meta = _PROVIDER_META[resolved]
    label = meta['label']
    root = _provider_root(resolved)
    binary = _binary(resolved)
    with _generation_lease(root, provider=resolved) as descriptors:
        if not _connected(root, provider=resolved):
            raise http_exception(401, f'Continue with {label} to use your subscription before preparing documents.')
        if usage_limit_percent is not None and resolved == 'codex':
            usage = _subscription_usage(root)
            if (not usage['available'] or not usage['allowed'] or
                    usage['used_percent'] is None or usage['used_percent'] >= usage_limit_percent):
                raise http_exception(429, f'{label} scoring paused: ' + usage['reason'] + '.')
        if model is None:
            model = selected_model(resolved)
        if resolved == 'codex':
            return _generate_codex(root, prompt, schema, descriptors, timeout=timeout, cancelled=cancelled,
                                   model=model, reasoning_effort=reasoning_effort)
        if resolved == 'claude':
            return _generate_claude(root, binary, prompt, schema, descriptors, timeout=timeout, cancelled=cancelled,
                                    model=model, reasoning_effort=reasoning_effort)
        return _generate_antigravity(root, binary, prompt, schema, descriptors, timeout=timeout, cancelled=cancelled,
                                     model=model, reasoning_effort=reasoning_effort)


def _generate_codex(root, prompt, schema, descriptors, *, timeout, cancelled, model, reasoning_effort):
    with tempfile.TemporaryDirectory(prefix='radius-application-') as folder:
        workspace = Path(folder)
        schema_path, output_path = workspace / 'schema.json', workspace / 'application.json'
        schema_path.write_text(json.dumps(schema)); schema_path.chmod(0o600)
        command = _command('exec') + ['--ignore-user-config', '--ignore-rules', '--skip-git-repo-check',
            '--ephemeral', '--sandbox', 'read-only', '--color', 'never',
            '--output-schema', str(schema_path), '--output-last-message', str(output_path),
            '-c', 'approval_policy="never"', '-c', 'web_search="disabled"',
            '-c', 'project_doc_max_bytes=0', '-c', 'features.skip_host_skill_discovery=true',
            '-c', 'log_dir=' + json.dumps(str(workspace / 'logs'))]
        for feature in _disabled:
            command += ['-c', f'features.{feature}=false']
        if model:
            command += ['--model', model]
        if reasoning_effort is not None:
            command += ['-c', 'model_reasoning_effort=' + json.dumps(reasoning_effort)]
        command += ['-']
        try:
            diagnostic_file = workspace / 'stderr'
            stdout_file = workspace / 'stdout'
            with diagnostic_file.open('wb') as diagnostics, stdout_file.open('wb') as stdout:
                process = subprocess.Popen(command, env=_environment(root, workspace, provider='codex'), cwd=workspace,
                                           stdin=subprocess.PIPE, stdout=stdout, stderr=diagnostics,
                                           text=True, start_new_session=True, pass_fds=descriptors)
            _wait_process_with_stdin(process, prompt, timeout=timeout, cancelled=cancelled, label='ChatGPT')
            if process.returncode:
                diagnostic = _tail_text(diagnostic_file) + '\n' + _tail_text(stdout_file)
                _raise_generation_failure(diagnostic, process.returncode, prompt, root, label='ChatGPT')
            if not output_path.exists():
                LOG.warning('ChatGPT preparation failed: runtime produced no output file')
                raise http_exception(502, 'ChatGPT runtime produced no output file. Try again.')
            if output_path.stat().st_size > 1024 * 1024:
                raise ValueError()
            return _parse_json_object(output_path.read_text())
        except (OSError, ValueError):
            raise http_exception(502, 'ChatGPT returned an incomplete application. Your current documents are unchanged.') from None


def _generate_claude(root, binary, prompt, schema, descriptors, *, timeout, cancelled, model, reasoning_effort):
    with tempfile.TemporaryDirectory(prefix='radius-claude-application-') as folder:
        workspace = Path(folder)
        command = [
            binary, '-p', '--output-format', 'json',
            '--json-schema', json.dumps(schema, separators=(',', ':')),
            '--tools', '', '--strict-mcp-config',
            '--no-session-persistence', '--disable-slash-commands',
            '--setting-sources', '',
        ]
        if model:
            command += ['--model', model]
        if reasoning_effort in _CLAUDE_EFFORTS:
            command += ['--effort', reasoning_effort]
        try:
            diagnostic_file = workspace / 'stderr'
            stdout_file = workspace / 'stdout'
            with diagnostic_file.open('wb') as diagnostics, stdout_file.open('wb') as stdout:
                process = subprocess.Popen(command, env=_environment(root, workspace, provider='claude'), cwd=workspace,
                                           stdin=subprocess.PIPE, stdout=stdout, stderr=diagnostics,
                                           text=True, start_new_session=True, pass_fds=descriptors)
            _wait_process_with_stdin(process, prompt, timeout=timeout, cancelled=cancelled, label='Claude')
            if process.returncode:
                diagnostic = _tail_text(diagnostic_file) + '\n' + _tail_text(stdout_file)
                _raise_generation_failure(diagnostic, process.returncode, prompt, root, label='Claude')
            if stdout_file.stat().st_size > 2 * 1024 * 1024:
                raise ValueError()
            raw = stdout_file.read_text(encoding='utf-8', errors='replace').strip()
            if not raw:
                raise http_exception(502, 'Claude runtime produced no output. Try again.')
            envelope = json.loads(raw)
            if not isinstance(envelope, dict):
                raise ValueError()
            if envelope.get('is_error'):
                err_text = str(envelope.get('result') or envelope.get('error') or '')
                _raise_generation_failure(err_text + '\n' + _tail_text(diagnostic_file), 1, prompt, root, label='Claude')
            if isinstance(envelope.get('structured_output'), dict):
                return envelope['structured_output']
            if 'result' in envelope:
                return _parse_json_object(envelope['result'])
            return envelope
        except http_exception_types():
            raise
        except (OSError, ValueError):
            raise http_exception(502, 'Claude returned an incomplete application. Your current documents are unchanged.') from None


def _generate_antigravity(root, binary, prompt, schema, descriptors, *, timeout, cancelled, model, reasoning_effort):
    with tempfile.TemporaryDirectory(prefix='radius-antigravity-application-') as folder:
        workspace = Path(folder)
        schema_path = workspace / 'schema.json'
        settings_path = workspace / 'settings.json'
        schema_path.write_text(json.dumps(schema)); schema_path.chmod(0o600)
        settings_path.write_text(json.dumps({
            'toolPermission': 'strict',
            'permissions': {'deny': list(_ANTIGRAVITY_DENY_ALL_TOOLS)},
        })); settings_path.chmod(0o600)
        effective_timeout = max(1, int(min(timeout, GENERATION_SECONDS)))
        command = [
            binary, '--input-format', 'stream-json', '--output-format', 'stream-json',
            '--json-schema', str(schema_path), '--settings', str(settings_path),
            '--disable-slash-commands', '--print-timeout', f'{effective_timeout}s',
        ]
        if model:
            command += ['--model', model]
        if reasoning_effort in _ANTIGRAVITY_EFFORTS:
            command += ['--effort', reasoning_effort]
        payload = json.dumps({'event': 'user', 'message': {'content': prompt}}) + '\n'
        try:
            diagnostic_file = workspace / 'stderr'
            stdout_file = workspace / 'stdout'
            with diagnostic_file.open('wb') as diagnostics, stdout_file.open('wb') as stdout:
                process = subprocess.Popen(command, env=_environment(root, workspace, provider='antigravity'), cwd=workspace,
                                           stdin=subprocess.PIPE, stdout=stdout, stderr=diagnostics,
                                           text=True, start_new_session=True, pass_fds=descriptors)

            def auth_prompted():
                try:
                    return 'authentication required' in _tail_text(diagnostic_file, 4096).lower()
                except OSError:
                    return False

            try:
                _wait_process_with_stdin(process, payload, timeout=timeout, cancelled=cancelled,
                                         label='Google Antigravity', auth_prompt_check=auth_prompted)
            except http_exception_types() as exc:
                if exc.status_code == 502 and 'authentication failed or expired' in str(exc.detail).lower():
                    _invalidate_connected_cache(root)
                raise

            if process.returncode:
                diagnostic = _tail_text(diagnostic_file) + '\n' + _tail_text(stdout_file)
                _raise_generation_failure(diagnostic, process.returncode, prompt, root, label='Google Antigravity')
            if stdout_file.stat().st_size > 4 * 1024 * 1024:
                raise ValueError()
            result_payload = None
            for line in stdout_file.read_text(encoding='utf-8', errors='replace').splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('event') == 'result' and isinstance(event.get('result'), dict):
                    result_payload = event['result']
                elif isinstance(event, dict) and 'status' in event and ('structured_output' in event or 'response' in event):
                    result_payload = event
            if result_payload is None:
                raise http_exception(502, 'Google Antigravity runtime produced no result. Try again.')
            if result_payload.get('status') not in (None, 'SUCCESS'):
                err_msg = str(result_payload.get('error') or '')
                diag = _tail_text(diagnostic_file) + '\n' + json.dumps({'error': err_msg})
                _raise_generation_failure(diag, 1, prompt, root, label='Google Antigravity')
            if isinstance(result_payload.get('structured_output'), dict):
                return result_payload['structured_output']
            if 'response' in result_payload:
                return _parse_json_object(result_payload['response'])
            raise ValueError()
        except http_exception_types():
            raise
        except (OSError, ValueError):
            raise http_exception(502, 'Google Antigravity returned an incomplete application. Your current documents are unchanged.') from None


TOOL_AGENT_MAX_EVENT_BYTES = 1024 * 1024


def run_tool_agent(prompt, *, mcp_command, on_event, timeout=900, cancelled=None, started=None,
                   model=None, reasoning_effort='low', provider=None):
    resolved = _resolve_provider(provider)
    meta = _PROVIDER_META[resolved]
    label = meta['label']
    root = _provider_root(resolved)
    binary = _binary(resolved)
    with _generation_lease(root, provider=resolved) as descriptors:
        if not _connected(root, provider=resolved):
            raise http_exception(401, f'Continue with {label} in Radius settings first.')
        model = model or selected_model(resolved)
        if resolved == 'codex':
            return _run_tool_agent_codex(root, prompt, descriptors, mcp_command=mcp_command, on_event=on_event,
                                         timeout=timeout, cancelled=cancelled, started=started,
                                         model=model, reasoning_effort=reasoning_effort)
        if resolved == 'claude':
            return _run_tool_agent_claude(root, binary, prompt, descriptors, mcp_command=mcp_command, on_event=on_event,
                                          timeout=timeout, cancelled=cancelled, started=started,
                                          model=model, reasoning_effort=reasoning_effort)
        return _run_tool_agent_antigravity(root, binary, prompt, descriptors, mcp_command=mcp_command, on_event=on_event,
                                           timeout=timeout, cancelled=cancelled, started=started,
                                           model=model, reasoning_effort=reasoning_effort)


def _stream_ndjson_agent(process, diagnostic_file, *, timeout, cancelled, label, handle_event):
    deadline = time.monotonic() + timeout
    pending = bytearray()
    failed_turn = ''
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            if cancelled and cancelled():
                _stop(process)
                raise http_exception(409, 'Stopped.')
            if time.monotonic() > deadline:
                _stop(process)
                raise http_exception(504, f'{label} ran out of time.')
            if not selector.select(0.5):
                if process.poll() is not None:
                    break
                continue
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                break
            pending.extend(chunk)
            while b'\n' in pending:
                line, _, rest = pending.partition(b'\n')
                pending[:] = rest
                if len(line) > TOOL_AGENT_MAX_EVENT_BYTES:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                failure = handle_event(event)
                if failure:
                    failed_turn = failure[:4000]
    process.stdout.close()
    process.wait(timeout=10)
    if process.returncode < 0:
        raise http_exception(409, 'Stopped.')
    if process.returncode or failed_turn:
        stderr = diagnostic_file.read_bytes()[-65536:].decode('utf-8', errors='replace')
        detail = _generation_failure(stderr + '\n' + failed_turn, process.returncode, label=label)
        LOG.warning('Apply agent failed: %s', detail)
        raise http_exception(502, detail)


def _run_tool_agent_codex(root, prompt, descriptors, *, mcp_command, on_event, timeout, cancelled, started,
                          model, reasoning_effort):
    with tempfile.TemporaryDirectory(prefix='radius-apply-agent-') as folder:
        workspace = Path(folder)
        command = _command('exec') + ['--ignore-user-config', '--ignore-rules', '--skip-git-repo-check',
            '--ephemeral', '--sandbox', 'read-only', '--color', 'never', '--json',
            '-c', 'approval_policy="never"', '-c', 'web_search="disabled"',
            '-c', 'project_doc_max_bytes=0', '-c', 'features.skip_host_skill_discovery=true',
            '-c', 'log_dir=' + json.dumps(str(workspace / 'logs')),
            '-c', 'mcp_servers.radius.command=' + json.dumps(mcp_command[0]),
            '-c', 'mcp_servers.radius.args=' + json.dumps(mcp_command[1:]),
            '-c', 'mcp_servers.radius.default_tools_approval_mode="approve"',
            '-c', 'mcp_servers.radius.tool_timeout_sec=90']
        for feature in _disabled:
            if feature != 'code_mode_host':
                command += ['-c', f'features.{feature}=false']
        if model:
            command += ['--model', model]
        if reasoning_effort:
            command += ['-c', 'model_reasoning_effort=' + json.dumps(reasoning_effort)]
        command += ['-']
        diagnostic_file = workspace / 'stderr'
        with diagnostic_file.open('wb') as diagnostics:
            process = subprocess.Popen(command, env=_environment(root, workspace, provider='codex'), cwd=workspace,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
                                       start_new_session=True, pass_fds=descriptors)
        if started:
            started(process)
        process.stdin.write(prompt.encode())
        process.stdin.close()

        def handle(event):
            failure = json.dumps(event) if event.get('type') in {'turn.failed', 'error'} else ''
            try:
                on_event(event)
            except Exception:
                LOG.exception('Apply agent event handler failed')
            return failure

        _stream_ndjson_agent(process, diagnostic_file, timeout=timeout, cancelled=cancelled, label='Codex', handle_event=handle)


def _run_tool_agent_claude(root, binary, prompt, descriptors, *, mcp_command, on_event, timeout, cancelled, started,
                           model, reasoning_effort):
    with tempfile.TemporaryDirectory(prefix='radius-claude-apply-agent-') as folder:
        workspace = Path(folder)
        mcp_path = workspace / 'mcp.json'
        mcp_path.write_text(json.dumps({
            'mcpServers': {
                'radius': {'command': mcp_command[0], 'args': mcp_command[1:]},
            },
        })); mcp_path.chmod(0o600)
        command = [
            binary, '-p', '--output-format', 'stream-json', '--verbose',
            '--tools', '', '--mcp-config', str(mcp_path), '--strict-mcp-config',
            '--allowedTools', 'mcp__radius__*',
            '--no-session-persistence', '--disable-slash-commands',
            '--setting-sources', '',
        ]
        if model:
            command += ['--model', model]
        if reasoning_effort in _CLAUDE_EFFORTS:
            command += ['--effort', reasoning_effort]
        diagnostic_file = workspace / 'stderr'
        with diagnostic_file.open('wb') as diagnostics:
            process = subprocess.Popen(command, env=_environment(root, workspace, provider='claude'), cwd=workspace,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
                                       start_new_session=True, pass_fds=descriptors)
        if started:
            started(process)
        process.stdin.write(prompt.encode())
        process.stdin.close()

        def handle(event):
            failure = ''
            kind = event.get('type')
            if kind == 'assistant':
                message = event.get('message') or {}
                parts = []
                for block in message.get('content') or ():
                    if isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str):
                        parts.append(block['text'])
                text = '\n'.join(part.strip() for part in parts if part.strip())
                if text:
                    try:
                        on_event({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': text}})
                    except Exception:
                        LOG.exception('Apply agent event handler failed')
            elif kind == 'result' and event.get('is_error'):
                failure = json.dumps(event)
            elif kind == 'error':
                failure = json.dumps(event)
            return failure

        _stream_ndjson_agent(process, diagnostic_file, timeout=timeout, cancelled=cancelled, label='Claude', handle_event=handle)


def _run_tool_agent_antigravity(root, binary, prompt, descriptors, *, mcp_command, on_event, timeout, cancelled, started,
                                model, reasoning_effort):
    with tempfile.TemporaryDirectory(prefix='radius-antigravity-apply-agent-') as folder:
        workspace = Path(folder)
        agents_dir = workspace / '.agents'
        agents_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        mcp_path = agents_dir / 'mcp_config.json'
        mcp_path.write_text(json.dumps({
            'mcpServers': {
                'radius': {'command': mcp_command[0], 'args': mcp_command[1:], 'timeoutSeconds': 90},
            },
        })); mcp_path.chmod(0o600)
        settings_path = workspace / 'settings.json'
        settings_path.write_text(json.dumps({
            'toolPermission': 'strict',
            'permissions': {
                'allow': ['mcp(radius/*)'],
                'deny': list(_ANTIGRAVITY_DENY_NON_MCP_TOOLS),
            },
        })); settings_path.chmod(0o600)
        command = [
            binary, '--input-format', 'stream-json', '--output-format', 'stream-json',
            '--settings', str(settings_path), '--disable-slash-commands',
            '--print-timeout', f'{max(1, int(timeout))}s',
        ]
        if model:
            command += ['--model', model]
        if reasoning_effort in _ANTIGRAVITY_EFFORTS:
            command += ['--effort', reasoning_effort]
        diagnostic_file = workspace / 'stderr'
        with diagnostic_file.open('wb') as diagnostics:
            process = subprocess.Popen(command, env=_environment(root, workspace, provider='antigravity'), cwd=workspace,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
                                       start_new_session=True, pass_fds=descriptors)
        if started:
            started(process)
        payload = json.dumps({'event': 'user', 'message': {'content': prompt}}) + '\n'
        process.stdin.write(payload.encode())
        process.stdin.close()

        def handle(event):
            failure = ''
            kind = event.get('event')
            if kind == 'result':
                result = event.get('result') if isinstance(event.get('result'), dict) else {}
                text = str(result.get('response') or '').strip()
                if text:
                    try:
                        on_event({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': text}})
                    except Exception:
                        LOG.exception('Apply agent event handler failed')
                if result.get('status') not in (None, 'SUCCESS'):
                    failure = json.dumps(result)
            elif kind == 'step_update':
                update = event.get('step_update') if isinstance(event.get('step_update'), dict) else {}
                if update.get('error'):
                    try:
                        on_event({'type': 'item.completed', 'item': {'type': 'mcp_tool_call', 'error': {'message': str(update['error'])}}})
                    except Exception:
                        LOG.exception('Apply agent event handler failed')
            return failure

        _stream_ndjson_agent(process, diagnostic_file, timeout=timeout, cancelled=cancelled,
                             label='Google Antigravity', handle_event=handle)
