"""The local AI subscription list shared by both switchers and their consumers."""

import json
import os
from pathlib import Path
import tempfile


SETTINGS_FILE = Path(__file__).resolve().parents[3] / 'private/ai-subscriptions.json'
ACCOUNTS = frozenset(('claude.company', 'claude.personal', 'codex.company', 'codex.personal'))
HIGH_TIERS = {
    'codex': {'pro', 'prolite', 'promax', 'self_serve_business_prolite'},
    'claude': {'max', 'ultra', 'default_claude_max_5x', 'default_claude_max_20x'},
}


def subscribed():
    try:
        settings = json.loads(SETTINGS_FILE.read_text())
    except FileNotFoundError:
        # Existing installations without an allowlist keep their registered accounts.
        return ACCOUNTS
    except (OSError, ValueError):
        return frozenset()
    names = settings.get('subscribed') if isinstance(settings, dict) else None
    if not isinstance(names, list):
        return frozenset()
    enabled = set()
    for entry in names:
        if not isinstance(entry, str):
            return frozenset()
        name, _, mode = entry.partition(':')
        if name not in ACCOUNTS or entry not in (name, name + ':auto'):
            return frozenset()
        if not mode or read_plan(name) in HIGH_TIERS[name.split('.')[0]]:
            enabled.add(name)
    return frozenset(enabled)


def read_plan(name):
    try:
        plan = json.loads((SETTINGS_FILE.parent / 'ai-plans' / (name + '.json')).read_text())
    except (OSError, ValueError):
        return None
    return plan if isinstance(plan, str) else None


def record_plan(name, plan):
    if name not in ACCOUNTS:
        raise ValueError(f'Unknown AI account: {name}')
    if plan == read_plan(name):
        return
    directory = SETTINGS_FILE.parent / 'ai-plans'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(mode='w', dir=directory, delete=False)
    try:
        with stream:
            json.dump(plan, stream)
        os.replace(stream.name, directory / (name + '.json'))
    finally:
        Path(stream.name).unlink(missing_ok=True)


def claude_accounts(config):
    enabled = subscribed()
    return {email: name for email, name in claude_roles(config).items() if name in enabled}


def claude_roles(config):
    # The Claude switcher's personal login is primary. Weekly priority and manual pins vary independently.
    roles = {'primary': 'claude.personal', 'fallback': 'claude.company'}
    return {config[role]: name for role, name in roles.items() if config.get(role)}
