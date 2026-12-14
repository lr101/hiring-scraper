"""Protect shared application capacity while the background matcher drains its queue."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from hiring_scraper.app import codex_runtime, remote_matching

LOG = logging.getLogger(__name__)
CHECK_SECONDS = 60
HEARTBEAT_SECONDS = 30
STALE_AFTER = timedelta(minutes=10)


@dataclass(frozen=True)
class Budget:
    mode: str = 'normal'
    reason: str = ''
    reset_at: int | None = None


def classify(usage: dict) -> Budget:
    if usage.get('reason') == 'unmetered' and usage.get('allowed'):
        return Budget()
    if not usage.get('available') or usage.get('used_percent') is None:
        return Budget('paused', 'usage_unavailable')
    hard = remote_matching.usage_limit_percent() or 97
    try:
        soft = max(1, min(hard, int(os.getenv('RADIUS_LUNA_PRIORITY_PERCENT', '85'))))
    except ValueError:
        soft = min(hard, 85)
    windows = [(usage['used_percent'], usage.get('resets_at')),
               (usage.get('long_used_percent') or 0, usage.get('long_resets_at'))]
    if not usage.get('allowed') and all(used < hard for used, _ in windows):
        return Budget('paused', 'quota')
    for threshold, mode in ((hard, 'paused'), (soft, 'priority')):
        exceeded = [reset for used, reset in windows if used >= threshold]
        if exceeded:
            return Budget(mode, 'quota', max((t for t in exceeded if t), default=None))
    return Budget()


class Monitor:
    def __init__(self):
        self.budget = Budget()
        self.next_check = 0.0

    def check(self, luna: bool, now: float) -> Budget:
        if not luna:
            self.next_check = 0.0
            self.budget = Budget()
        elif now >= self.next_check:
            try:
                provider = remote_matching.active_runtime_provider()
                usage = (codex_runtime.subscription_usage() if provider in (None, 'codex')
                         else codex_runtime.subscription_usage(provider=provider))
                self.budget = classify(usage)
            except Exception:
                LOG.warning('Could not read matching quota. Retrying in %ds', CHECK_SECONDS)
                self.budget = Budget('paused', 'usage_unavailable')
            self.next_check = now + CHECK_SECONDS
        return self.budget


def publish(budget: Budget, backoff: list[str], now: datetime) -> None:
    path = codex_runtime._root() / 'matching-worker.json'
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps({**asdict(budget), 'backoff': backoff, 'at': now.isoformat()}))
        os.replace(temporary, path)
    except OSError:
        LOG.warning('Could not publish matching worker heartbeat')


def health(now: datetime) -> dict | None:
    path = codex_runtime._root() / 'matching-worker.json'
    try:
        with path.open('rb') as stream:
            value = json.loads(stream.read(2048))
        if (value['mode'] not in ('normal', 'priority', 'paused')
                or value['reason'] not in ('', 'quota', 'usage_unavailable')
                or not isinstance(value['backoff'], list)
                or any(stage not in ('profile units', 'job analysis', 'evidence') for stage in value['backoff'])
                or not isinstance(value['reset_at'], (type(None), int))):
            return None
        status = {key: value[key] for key in ('at', 'mode', 'reason', 'reset_at', 'backoff')}
        return {**status, 'stale': now - datetime.fromisoformat(status['at']) > STALE_AFTER}
    except (OSError, KeyError, TypeError, ValueError):
        return None
