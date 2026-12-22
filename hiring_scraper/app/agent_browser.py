from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import time

LOG = logging.getLogger(__name__)

BACKENDS = ('agent-browser', 'playwright', 'auto')
DEFAULT_BACKEND = 'auto'
DEFAULT_MAX_OUTPUT = 18_000
MIN_MAX_OUTPUT = 2_000
MAX_MAX_OUTPUT = 80_000
DEFAULT_IDLE_TIMEOUT_MS = 30 * 60 * 1000
DEFAULT_COMMAND_TIMEOUT = 25.0

_AB_REF_RE = re.compile(r'^@?(e\d+)$')
_SNAPSHOT_REF_RE = re.compile(r'\[(?:[^\]]*,\s*)?ref=(e\d+)\b[^\]]*\]')
_ISO_DATE_RE = re.compile(r'^(\d{4})-(\d{2})-(\d{2})$')
_DMY_DOT_RE = re.compile(r'^(\d{1,2})\.(\d{1,2})\.(\d{4})$')
_YMD_SLASH_RE = re.compile(r'^(\d{4})/(\d{1,2})/(\d{1,2})$')
_SLASH_DATE_RE = re.compile(r'^(\d{1,2})/(\d{1,2})/(\d{4})$')
_COVERED_ERROR_RE = re.compile(
    r'covered by|intercepts pointer events|element click intercepted|not clickable at point',
    re.I,
)
_STALE_REF_ERROR_RE = re.compile(
    r'unknown ref|ref .* not found|stale|detached|no element found|not found in snapshot|no node with given id',
    re.I,
)
_NOT_FILE_INPUT_RE = re.compile(r'not_file_input|not an <input type=file>|not a file input', re.I)


class AgentBrowserError(Exception):
    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        self.message = message
        self.code = code or ''

    @property
    def is_covered(self) -> bool:
        return bool(_COVERED_ERROR_RE.search(self.message))

    @property
    def is_stale_ref(self) -> bool:
        return bool(_STALE_REF_ERROR_RE.search(self.message) or self.code in {'ref_not_found', 'element_not_found'})

    @property
    def is_not_file_input(self) -> bool:
        return self.code == 'not_file_input' or bool(_NOT_FILE_INPUT_RE.search(self.message))


class AgentBrowserUnavailable(AgentBrowserError):
    pass


def is_ab_ref(ref: str | None) -> bool:
    return bool(isinstance(ref, str) and _AB_REF_RE.fullmatch(ref.strip()))


def bare_ab_ref(ref: str) -> str:
    match = _AB_REF_RE.fullmatch(str(ref or '').strip())
    if not match:
        raise ValueError(f'Not an agent-browser ref: {ref!r}')
    return match.group(1)


def normalize_ab_ref(ref: str) -> str:
    return '@' + bare_ab_ref(ref)


def max_output_chars() -> int:
    raw = os.environ.get('RADIUS_AGENT_BROWSER_MAX_OUTPUT') or os.environ.get('AGENT_BROWSER_MAX_OUTPUT') or ''
    if raw.strip():
        try:
            return min(MAX_MAX_OUTPUT, max(MIN_MAX_OUTPUT, int(raw.strip())))
        except ValueError:
            pass
    return DEFAULT_MAX_OUTPUT


def _is_executable_file(path: str | Path | None) -> str | None:
    if not path:
        return None
    candidate = Path(path)
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def resolve_binary() -> str | None:
    configured = (os.environ.get('RADIUS_AGENT_BROWSER_BIN') or '').strip()
    if configured:
        direct = _is_executable_file(configured)
        if direct:
            return direct
        found = shutil.which(configured)
        if found:
            return found
        return None
    bundled = _is_executable_file('/opt/radius-agent-browser/bin/agent-browser')
    if bundled:
        return bundled
    return shutil.which('agent-browser')


def resolve_chromium_executable() -> str | None:
    configured = (os.environ.get('AGENT_BROWSER_EXECUTABLE_PATH') or '').strip()
    if configured:
        found = _is_executable_file(configured)
        if found:
            return found

    bundled_link = _is_executable_file('/opt/radius-chromium/chrome-headless-shell')
    if bundled_link:
        return bundled_link

    search_roots: list[Path] = []
    for raw_root in (
        os.environ.get('PLAYWRIGHT_BROWSERS_PATH'),
        '/ms-playwright',
        '/opt/playwright',
        str(Path.home() / '.cache/ms-playwright'),
    ):
        if raw_root and Path(raw_root).is_dir():
            root = Path(raw_root)
            if root not in search_roots:
                search_roots.append(root)

    # Prefer Playwright's headless shell (matches Dockerfile --only-shell), then full chromium.
    patterns = (
        'chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell',
        'chromium_headless_shell-*/chrome-linux/headless_shell',
        'chromium-*/chrome-*/chrome',
    )
    for pattern in patterns:
        for root in search_roots:
            matches = sorted(root.glob(pattern), reverse=True)
            for match in matches:
                found = _is_executable_file(match)
                if found:
                    return found
    return None


def selected_backend(*, strict: bool = False) -> str:
    raw = (os.environ.get('RADIUS_APPLY_BROWSER_BACKEND') or DEFAULT_BACKEND).strip().lower().replace('_', '-')
    if raw not in BACKENDS:
        if strict:
            raise ValueError(f'Unsupported RADIUS_APPLY_BROWSER_BACKEND {raw!r}; expected one of {BACKENDS}.')
        LOG.warning('Unknown RADIUS_APPLY_BROWSER_BACKEND %r; falling back to %r', raw, DEFAULT_BACKEND)
        raw = DEFAULT_BACKEND
    if raw == 'playwright':
        return 'playwright'
    binary = resolve_binary()
    if raw == 'agent-browser':
        if not binary:
            raise AgentBrowserUnavailable(
                'RADIUS_APPLY_BROWSER_BACKEND=agent-browser is configured, but the agent-browser binary was not found. '
                'Set RADIUS_AGENT_BROWSER_BIN or install the pinned runtime/agent-browser binary.'
            )
        return 'agent-browser'
    return 'agent-browser' if binary else 'playwright'


def parse_iso_date(value: str) -> str | None:
    text = str(value or '').strip()
    if not text:
        return None
    for pattern, order in (
        (_ISO_DATE_RE, 'ymd'),
        (_YMD_SLASH_RE, 'ymd'),
        (_DMY_DOT_RE, 'dmy'),
        (_SLASH_DATE_RE, 'slash'),
    ):
        match = pattern.fullmatch(text)
        if not match:
            continue
        a, b, c = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if order == 'ymd':
            year, month, day = a, b, c
        elif order == 'dmy':
            day, month, year = a, b, c
        else:
            # Slash date: disambiguate DD/MM/YYYY vs MM/DD/YYYY.
            year = c
            if a > 12 and b <= 12:
                day, month = a, b
            else:
                month, day = a, b
        if 1900 <= year <= 2199 and 1 <= month <= 12 and 1 <= day <= 31:
            return f'{year:04d}-{month:02d}-{day:02d}'
    return None


@dataclass(frozen=True)
class SnapshotRefInfo:
    ref: str
    role: str
    name: str
    line: str
    context: str = ''
    iframe_ref: str | None = None
    date_label: str | None = None
    in_overlay: bool = False


@dataclass
class ParsedSnapshot:
    text: str
    truncated: bool
    refs: dict[str, SnapshotRefInfo] = field(default_factory=dict)
    overlay_open: bool = False


def parse_snapshot_tree(
    snapshot_text: str,
    raw_refs: dict[str, dict] | None = None,
    *,
    max_chars: int | None = None,
) -> ParsedSnapshot:
    lines = (snapshot_text or '').splitlines()
    raw_refs = raw_refs if isinstance(raw_refs, dict) else {}
    parsed: dict[str, SnapshotRefInfo] = {}
    stack: list[tuple[int, str, str | None, str | None]] = []
    # stack entries: (indent, line_text, iframe_ref, date_label)
    recent_text: list[tuple[int, str]] = []
    overlay_open = False

    for raw_line in lines:
        if not raw_line.strip():
            continue
        indent = len(raw_line) - len(raw_line.lstrip(' '))
        stripped = raw_line.strip()
        if stripped.startswith('- '):
            stripped = stripped[2:].strip()

        while stack and stack[-1][0] >= indent:
            stack.pop()
        while recent_text and recent_text[-1][0] > indent:
            recent_text.pop()

        lower = stripped.lower()
        if lower.startswith(('listbox', 'dialog', 'alertdialog', 'menu ', 'menu[')) or stripped in {'listbox', 'dialog', 'menu'}:
            overlay_open = True

        ref_match = _SNAPSHOT_REF_RE.search(stripped)
        ref_id = ref_match.group(1) if ref_match else None

        iframe_ref = stack[-1][2] if stack else None
        date_label = stack[-1][3] if stack else None
        if stripped.startswith('Iframe') and ref_id:
            iframe_ref = ref_id
        elif stripped.startswith('Date'):
            label_match = re.match(r'^Date\s+"([^"]*)"', stripped)
            date_label = (label_match.group(1) if label_match else '').strip() or 'Date'

        # Capture surrounding context (headings, labels, static text, groups, radiogroups).
        context_snippet = ''
        if not ref_id or stripped.startswith(('heading ', 'StaticText ', 'LabelText', 'group ', 'radiogroup ', 'Date ')):
            text_match = re.search(r'"([^"]+)"', stripped)
            if text_match:
                candidate = ' '.join(text_match.group(1).split()).strip()
                if candidate and len(candidate) >= 2:
                    recent_text.append((indent, candidate[:160]))
                    del recent_text[:-8]

        if ref_id:
            meta = raw_refs.get(ref_id) if isinstance(raw_refs.get(ref_id), dict) else {}
            role = str(meta.get('role') or '').strip()
            if not role:
                role_match = re.match(r'^([A-Za-z][A-Za-z0-9_-]*)', stripped)
                role = role_match.group(1) if role_match else ''
            name = str(meta.get('name') or '').strip()
            if not name:
                name_match = re.search(r'"([^"]*)"', stripped)
                name = name_match.group(1).strip() if name_match else ''

            ancestor_texts: list[str] = []
            for _ind, anc_line, _ir, _dl in stack[-4:]:
                m = re.search(r'"([^"]+)"', anc_line)
                if m:
                    t = ' '.join(m.group(1).split()).strip()
                    if t and t != name and t not in ancestor_texts:
                        ancestor_texts.append(t)
            for _ind, txt in reversed(recent_text[-4:]):
                if txt and txt != name and txt not in ancestor_texts:
                    ancestor_texts.append(txt)
                    if len(ancestor_texts) >= 3:
                        break
            context_snippet = ' | '.join(ancestor_texts)[:240]

            in_overlay = overlay_open or role in {'option', 'menuitem', 'menuitemradio', 'menuitemcheckbox'}
            if role in {'option', 'menuitem'}:
                # Native <select> MenuListPopup options are not a modal overlay.
                if not any(anc[1].startswith('MenuListPopup') for anc in stack):
                    overlay_open = True
                else:
                    in_overlay = False

            parsed[ref_id] = SnapshotRefInfo(
                ref=ref_id,
                role=role,
                name=name,
                line=stripped[:240],
                context=context_snippet,
                iframe_ref=iframe_ref if not stripped.startswith('Iframe') else None,
                date_label=date_label,
                in_overlay=in_overlay,
            )

        stack.append((indent, stripped, iframe_ref, date_label))

    # Ensure every ref in raw_refs has an entry even if snapshot text was truncated by CLI.
    for ref_id, meta in raw_refs.items():
        if ref_id not in parsed and isinstance(meta, dict):
            parsed[ref_id] = SnapshotRefInfo(
                ref=ref_id,
                role=str(meta.get('role') or ''),
                name=str(meta.get('name') or ''),
                line='',
            )

    limit = max_chars if max_chars is not None else max_output_chars()
    truncated = len(snapshot_text) > limit
    bounded_text = snapshot_text[:limit] + ('\n... [snapshot truncated]' if truncated else '') if truncated else snapshot_text
    return ParsedSnapshot(
        text=bounded_text,
        truncated=truncated,
        refs=parsed,
        overlay_open=overlay_open,
    )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _child_pids(parent_pid: int) -> list[int]:
    children: list[int] = []
    proc_root = Path('/proc')
    if not proc_root.is_dir():
        return children
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == parent_pid:
            continue
        try:
            stat_text = (entry / 'stat').read_text(encoding='utf-8', errors='replace')
            rparen = stat_text.rfind(')')
            if rparen < 0:
                continue
            fields = stat_text[rparen + 2:].split()
            if len(fields) >= 2 and int(fields[1]) == parent_pid:
                children.append(pid)
        except (OSError, ValueError):
            continue
    return children


def _terminate_pid_tree(pid: int) -> None:
    if pid <= 0 or not _pid_alive(pid):
        return
    targets = _child_pids(pid) + [pid]
    for target in targets:
        try:
            os.kill(target, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and any(_pid_alive(t) for t in targets):
        time.sleep(0.05)
    for target in targets:
        if _pid_alive(target):
            try:
                os.kill(target, signal.SIGKILL)
            except OSError:
                pass


class AgentBrowserClient:
    """Managed per-session agent-browser daemon client over CDP."""

    def __init__(
        self,
        *,
        session_folder: Path,
        session_id: str,
        locale: str = 'de-DE',
        viewport: dict[str, int] | None = None,
        sandbox: bool = True,
        binary: str | None = None,
        chromium_path: str | None = None,
        max_output: int | None = None,
    ):
        self.binary = binary or resolve_binary()
        if not self.binary:
            raise AgentBrowserUnavailable('agent-browser binary not found.')
        self.chromium_path = chromium_path or resolve_chromium_executable()
        if not self.chromium_path:
            raise AgentBrowserUnavailable(
                'Chromium executable not found for agent-browser. '
                'Set AGENT_BROWSER_EXECUTABLE_PATH or install Playwright Chromium.'
            )
        self.session_folder = Path(session_folder)
        self.home_dir = self.session_folder / 'ab-home'
        self.home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.home_dir.chmod(0o700)
        self.socket_dir = self.session_folder / 's'
        self.socket_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.socket_dir.chmod(0o700)
        safe_id = re.sub(r'[^A-Za-z0-9_-]', '', session_id)[:8] or 's'
        self.namespace = f'r_{safe_id}'
        self.session_name = f's_{safe_id}'
        self.locale = locale or 'de-DE'
        self.viewport = dict(viewport or {'width': 1280, 'height': 860})
        self.sandbox = bool(sandbox)
        self.max_output = max_output if max_output is not None else max_output_chars()
        self.daemon_pid: int | None = None
        self.cdp_url: str | None = None
        self._closed = False
        self._active_procs: set[asyncio.subprocess.Process] = set()

    def _env(self) -> dict[str, str]:
        env: dict[str, str] = {
            'PATH': os.environ.get('PATH', '/usr/local/bin:' + os.defpath),
            'LANG': 'C.UTF-8',
            'NO_COLOR': '1',
            'HOME': str(self.home_dir),
            'XDG_CONFIG_HOME': str(self.home_dir / '.config'),
            'XDG_CACHE_HOME': str(self.home_dir / '.cache'),
            'AGENT_BROWSER_EXECUTABLE_PATH': self.chromium_path,
            'AGENT_BROWSER_SOCKET_DIR': str(self.socket_dir),
            'AGENT_BROWSER_SESSION': self.session_name,
            'AGENT_BROWSER_NO_VERSION_CHECK': '1',
            'AGENT_BROWSER_IDLE_TIMEOUT_MS': str(DEFAULT_IDLE_TIMEOUT_MS),
            'AGENT_BROWSER_MAX_OUTPUT': str(self.max_output),
            'AGENT_BROWSER_DEFAULT_TIMEOUT': '15000',
            'AGENT_BROWSER_NO_WEBMCP': '1',
        }
        for key in ('SSL_CERT_FILE', 'SSL_CERT_DIR', 'PLAYWRIGHT_BROWSERS_PATH', 'TZ'):
            if os.environ.get(key):
                env[key] = os.environ[key]
        return env

    def _launch_args(self) -> str:
        args = [
            '--disable-dev-shm-usage',
            '--no-first-run',
            '--disable-extensions',
            f'--lang={self.locale}',
        ]
        if not self.sandbox:
            args.append('--no-sandbox')
        return ','.join(args)

    async def run(
        self,
        *args: str,
        stdin_text: str | None = None,
        timeout: float = DEFAULT_COMMAND_TIMEOUT,
        allow_error: bool = False,
    ) -> dict:
        cmd = [self.binary, '--json', *args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=self._env(),
            stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._active_procs.add(proc)
        try:
            stdin_bytes = stdin_text.encode('utf-8') if stdin_text is not None else None
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
            raise AgentBrowserError(f'agent-browser command timed out after {timeout:.0f}s', code='timeout') from None
        finally:
            self._active_procs.discard(proc)

        raw_out = stdout_bytes.decode('utf-8', errors='replace').strip()
        raw_err = stderr_bytes.decode('utf-8', errors='replace').strip()
        payload = None
        if raw_out:
            try:
                payload = json.loads(raw_out)
            except ValueError:
                # Some errors print a trailing JSON object on the last line.
                for line in reversed(raw_out.splitlines()):
                    line = line.strip()
                    if line.startswith('{') or line.startswith('['):
                        try:
                            payload = json.loads(line)
                            break
                        except ValueError:
                            continue
        if isinstance(payload, list):
            return {'success': True, 'data': payload, 'error': None}
        if not isinstance(payload, dict):
            msg = raw_err or raw_out or f'agent-browser exited with code {proc.returncode}'
            if allow_error:
                return {'success': False, 'data': None, 'error': msg[:400], 'code': 'cli_error'}
            raise AgentBrowserError(msg[:400], code='cli_error')
        if not payload.get('success'):
            err_msg = str(payload.get('error') or raw_err or f'agent-browser exited with code {proc.returncode}')
            code = str(payload.get('code') or '')
            if allow_error:
                return payload
            raise AgentBrowserError(err_msg[:500], code=code)
        return payload

    async def batch(
        self,
        commands: list[list[str]],
        *,
        omit_command: bool = False,
        bail: bool = False,
        timeout: float = DEFAULT_COMMAND_TIMEOUT,
    ) -> list[dict]:
        args = ['batch']
        if omit_command:
            args.append('--omit-command')
        if bail:
            args.append('--bail')
        reply = await self.run(*args, stdin_text=json.dumps(commands, ensure_ascii=False), timeout=timeout)
        data = reply.get('data')
        return data if isinstance(data, list) else []

    async def start(self) -> str:
        # Start Chromium on about:blank BEFORE attaching Playwright SSRF/POST route guards.
        await self.run('--args', self._launch_args(), 'open', 'about:blank', timeout=30.0)
        info = await self.run('session', 'info', allow_error=True, timeout=10.0)
        if info.get('success') and isinstance(info.get('data'), dict):
            pid = info['data'].get('pid') or (info['data'].get('runtime') or {}).get('backgroundPid')
            if isinstance(pid, int) and pid > 0:
                self.daemon_pid = pid
        cdp_reply = await self.run('get', 'cdp-url', timeout=10.0)
        cdp_url = str((cdp_reply.get('data') or {}).get('cdpUrl') or '').strip()
        if not cdp_url:
            raise AgentBrowserError('agent-browser did not return a CDP URL.')
        self.cdp_url = cdp_url
        await self.run(
            'set', 'viewport', str(int(self.viewport['width'])), str(int(self.viewport['height'])),
            timeout=10.0,
        )
        return cdp_url

    async def snapshot_compact(self, *, selector: str | None = None, max_chars: int | None = None) -> ParsedSnapshot:
        args = ['snapshot', '-c']
        if selector:
            args += ['-s', selector]
        reply = await self.run(*args, timeout=15.0)
        data = reply.get('data') if isinstance(reply.get('data'), dict) else {}
        return parse_snapshot_tree(
            str(data.get('snapshot') or ''),
            data.get('refs') if isinstance(data.get('refs'), dict) else {},
            max_chars=max_chars if max_chars is not None else self.max_output,
        )

    async def sync_tab(self, target_id: str | None) -> bool:
        if not target_id:
            return False
        reply = await self.run('tab', 'list', allow_error=True, timeout=8.0)
        tabs = (reply.get('data') or {}).get('tabs') if reply.get('success') else None
        if not isinstance(tabs, list):
            return False
        for tab in tabs:
            if not isinstance(tab, dict):
                continue
            if tab.get('targetId') == target_id:
                if tab.get('active'):
                    return True
                tab_id = str(tab.get('tabId') or '').strip()
                if tab_id:
                    res = await self.run('tab', tab_id, allow_error=True, timeout=8.0)
                    return bool(res.get('success'))
        return False

    async def inspect_ref(self, ref: str) -> dict:
        target = normalize_ab_ref(ref)
        commands = [
            ['get', 'attr', target, 'type'],
            ['get', 'attr', target, 'name'],
            ['get', 'attr', target, 'id'],
            ['get', 'attr', target, 'class'],
            ['get', 'attr', target, 'role'],
            ['get', 'attr', target, 'aria-label'],
            ['get', 'attr', target, 'aria-checked'],
            ['get', 'attr', target, 'aria-pressed'],
            ['get', 'attr', target, 'aria-selected'],
            ['get', 'attr', target, 'aria-autocomplete'],
            ['get', 'attr', target, 'placeholder'],
            ['get', 'attr', target, 'title'],
            ['get', 'attr', target, 'data-state'],
            ['get', 'text', target],
            ['get', 'value', target],
            ['is', 'checked', target],
            ['get', 'box', target],
        ]
        results = await self.batch(commands, omit_command=True, timeout=12.0)
        if not results:
            raise AgentBrowserError(f'Unknown ref {ref!r}. Call observe again to get current refs.', code='ref_not_found')
        if all(not item.get('success') for item in results):
            first_err = str(results[0].get('error') or f'Unknown ref {ref!r}')
            raise AgentBrowserError(first_err, code='ref_not_found')

        def _val(idx: int, key: str = 'value'):
            if idx >= len(results) or not results[idx].get('success'):
                return None
            res = results[idx].get('result')
            return res.get(key) if isinstance(res, dict) else None

        box_raw = results[16].get('result') if len(results) > 16 and results[16].get('success') else None
        box = None
        if isinstance(box_raw, dict) and all(k in box_raw for k in ('x', 'y', 'width', 'height')):
            box = {k: float(box_raw[k]) for k in ('x', 'y', 'width', 'height')}

        return {
            'type': str(_val(0) or '').lower(),
            'name': str(_val(1) or ''),
            'id': str(_val(2) or ''),
            'class': str(_val(3) or ''),
            'role': str(_val(4) or ''),
            'aria_label': str(_val(5) or ''),
            'aria_checked': str(_val(6) or ''),
            'aria_pressed': str(_val(7) or ''),
            'aria_selected': str(_val(8) or ''),
            'aria_autocomplete': str(_val(9) or ''),
            'placeholder': str(_val(10) or ''),
            'title': str(_val(11) or ''),
            'data_state': str(_val(12) or ''),
            'text': str(_val(13, 'text') or ''),
            'value': str(_val(14) or ''),
            'checked': _val(15, 'checked'),
            'box': box,
        }

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for proc in list(self._active_procs):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await self.run('close', allow_error=True, timeout=6.0)
        except Exception:
            LOG.debug('agent-browser close command failed', exc_info=True)
        if self.daemon_pid is not None:
            await asyncio.to_thread(_terminate_pid_tree, self.daemon_pid)
            self.daemon_pid = None

    def force_cleanup_sync(self) -> None:
        if self._closed and self.daemon_pid is None:
            return
        self._closed = True
        try:
            subprocess.run(
                [self.binary, '--json', 'close'],
                env=self._env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except Exception:
            pass
        if self.daemon_pid is not None:
            _terminate_pid_tree(self.daemon_pid)
            self.daemon_pid = None
