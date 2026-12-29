#!/usr/bin/env python3
"""A two-account Claude Code switcher, with no third-party Python packages."""

import argparse
import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from threading import Event
import time

from compatibility import CompatibilityStepFailed, IncompatibleLayout
from macos import (ActiveLoginReadTimeout, Keychain, KeychainError, SavedCredentialDenied, SavedCredentialError,
                   TransientKeychainError, UnusableLoginError, Vault, security_agent_running, system_awake)
from storage import (LiveClaude, LockBusy, RetryLater, State, SwitcherError, UnreadableStateFile, email_key,
                     fingerprint, folder_changes, read_json, signal_handlers)
from switchcore.subscriptions import CLAUDE_ROLES, claude_roles
from switchcore.version import SWITCHER_VERSION


AUDITED_VERSION = '2.1.323'
LABEL = 'local.claude-account-switcher'
HALT_POLL_SECONDS = 300
DEFAULT_STATE = Path(__file__).resolve().parents[2] / 'private/claude/account-switcher'
ENROLL_SECONDS = 300
OPERATION_WAIT_SECONDS = 30
EX_TEMPFAIL = 75  # sysexits.h: a temporary failure; retrying later may succeed
LOG_BYTES = 1024 * 1024
RATE_LIMIT_JITTER = .1
HEALTH_REFRESH_SECONDS = 3600
CHECK_SECONDS = 10  # how soon a wake from sleep, the end of a dark wake or a stop is noticed
SLEEP_GAP_SECONDS = 5


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument('--state-dir', type=Path, default=DEFAULT_STATE)
    commands = root.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init', help='create non-secret local settings')
    init.add_argument('--primary')
    init.add_argument('--fallback')
    init.add_argument('--threshold', type=float, default=90)
    init.add_argument('--refresh-executable', action='store_true',
                      help='find the Claude Code executable again and keep the rest of the settings')
    for name in ('status', 'doctor', 'authorize', 'service-install', 'service-uninstall',
                 'measure-once', 'measure-status', 'monitor-status', 'resume', 'restore-enrollment'):
        commands.add_parser(name)
    security = commands.add_parser(
        'migrate-vault-security', help='copy the saved logins to /usr/bin/security items any Python can read')
    step = security.add_mutually_exclusive_group()
    step.add_argument('--revert', action='store_true', help='copy them back and read the old items again')
    step.add_argument('--delete-old', action='store_true',
                      help='delete the old items the service no longer reads')
    migration = commands.add_parser('migrate-vault')
    migration.add_argument('--from-state-dir', type=Path, required=True)
    monitor = commands.add_parser('monitor-start')
    monitor.add_argument('--days', type=int, default=14)
    for name in ('capture', 'enroll'):
        command = commands.add_parser(name)
        command.add_argument('role', choices=tuple(CLAUDE_ROLES))
    for name in ('once', 'run'):
        command = commands.add_parser(name)
        command.add_argument('--apply', action='store_true', help='permit live credential changes')
    return root


def check_environment():
    from refresh import ALTERNATE_PROFILE_ENV
    present = [name for name in ALTERNATE_PROFILE_ENV if os.environ.get(name)]
    if present:
        raise SwitcherError('Default subscription profile required; unset: ' + ', '.join(present))


def initialize(args, state):
    # cmux can put a temporary command shim first on PATH; launchd must outlive it.
    native = Path.home() / '.local/bin/claude'
    executable = str(native) if native.is_file() else shutil.which('claude')
    if not executable:
        raise SwitcherError('Claude Code executable was not found')
    if args.refresh_executable:
        with state.lock(blocking=True):
            config = state.load('config')
            if not config:
                raise SwitcherError('Run init with --primary and --fallback first')
            state.save('config', dict(config, claude_executable=str(Path(executable).absolute())))
        print('Updated the Claude Code executable. Restart the background service to use it.')
        return
    if not args.primary or not args.fallback:
        raise SwitcherError('init needs --primary and --fallback')
    config = {'schema': 1, 'primary': email_key(args.primary), 'fallback': email_key(args.fallback),
              'threshold': args.threshold, 'poll_seconds': 60, 'settle_seconds': 45,
              'supported_version': AUDITED_VERSION,
              'claude_executable': str(Path(executable).absolute()),
              'config_home': str(Path.home() / '.claude'),
              'config_path': str(Path.home() / '.claude.json')}
    from service import validate_config
    validate_config(config)
    with state.lock(blocking=True):
        if (state.root / 'config.json').exists():
            raise SwitcherError('Configuration already exists; init never overwrites it')
        state.save('config', config)
    print('Initialized local settings. No credential was changed.')


def saved_namespace(data):
    value = data.get('namespace')
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{16}', value):
        raise SwitcherError('Invalid saved vault namespace')
    return value


def vault_namespace(state, previous_root=None):
    with state.lock('namespace', blocking=True):
        saved = state.load('vault_namespace')
        if saved:
            namespace = saved_namespace(saved)
            if previous_root is None:
                return namespace
        source = (previous_root or state.root).expanduser().resolve()
        candidate = hashlib.sha256(str(source).encode()).hexdigest()[:16]
        if previous_root is not None and (source / 'vault_namespace.json').exists():
            candidate = saved_namespace(read_json(source / 'vault_namespace.json'))
        if previous_root is not None:
            keychain = Keychain(False)
            config = state.load('config')
            names = set(state.load('roster')) | {'__transaction__'}
            names.update(claude_roles(config))
            def populated(namespace, store):
                vault = Vault(keychain, namespace, security_store=store.get('store') == 'security')
                return any(vault.read(name) is not None for name in names)
            # The old folder's saved logins are where its vault_store.json says: after migrate-vault-security,
            # its old items are copies from before the move, and only its security items are current.
            store = read_json(source / 'vault_store.json') if (source / 'vault_store.json').exists() else {}
            if saved and namespace != candidate and populated(namespace, state.load('vault_store')):
                raise SwitcherError('Destination vault already contains enrolled credentials')
            if not populated(candidate, store):
                raise SwitcherError('No enrolled credentials found for the old state directory')
            state.save('vault_store', store)
        state.save('vault_namespace', {'namespace': candidate})
        return candidate


def security_store(state):
    """Whether migrate-vault-security moved the saved logins to /usr/bin/security items."""
    return state.load('vault_store').get('store') == 'security'


def migrate_vault_security(state):
    """Copy every saved login to an item /usr/bin/security owns (Vault.SECURITY_SERVICE) and read only those
    from then on, once every registered account has one. The old items stay: --revert goes back and
    --delete-old removes them. macOS may ask once per old item here, with the operator present."""
    with state.lock('daemon'), state.lock():
        if security_store(state):
            print('Saved logins already use /usr/bin/security items.')
            return
        old, new, names = vault_stores(state)
        try:
            values = {name: old.read(name) for name in names}
        except SavedCredentialDenied as error:
            raise SwitcherError('macOS denied reading an old saved login, so nothing moved. Run '
                                'migrate-vault-security again and allow each prompt, or run it with the Python '
                                'that made the saved logins') from error
        require_every_registered_login(state, values, 'the service keeps the old items')
        mirror(values, new)
        state.save('vault_store', {'store': 'security', 'migrated_at': time.time()})
    print('Copied the saved logins to /usr/bin/security items; the service reads only those now. '
          'The old items stay: migrate-vault-security --revert goes back, --delete-old removes them.')


def revert_vault_security(state):
    """Put the /usr/bin/security items, which the service may have renewed since, back over the old items
    and read those again."""
    with state.lock('daemon'), state.lock():
        if not security_store(state):
            print('Saved logins already use the old items.')
            return
        old, new, names = vault_stores(state)
        values = {name: new.read(name) for name in names}
        require_every_registered_login(state, values, 'the service keeps the /usr/bin/security items')
        mirror(values, old)
        state.save('vault_store', {'store': 'framework', 'reverted_at': time.time()})
    print('The service reads the old saved logins again; the /usr/bin/security items stay unused.')


def delete_old_vault_items(state):
    """Delete the old items, which the service no longer reads after migrate-vault-security. --revert still
    works afterwards: it writes the current /usr/bin/security items back as old items. Run by a Python other
    than the one that made them, macOS may ask once per item here too."""
    with state.lock('daemon'), state.lock():
        if not security_store(state):
            raise SwitcherError('The old saved logins are still in use; run migrate-vault-security first')
        old, _, names = vault_stores(state)
        kept = []
        for name in names:
            try:
                old.delete(name)
            except SavedCredentialError:
                kept.append(name)
    print('Deleted the old saved logins.'
          + (f' Could not delete {len(kept)}; they are not read, and Keychain Access can delete them '
             f'({Vault.SERVICE}).' if kept else ''))


def require_every_registered_login(state, values, kept):
    """Refuse a move that would leave a registered account without its saved login."""
    missing = [email for email, entry in state.load('roster').items()
               if entry.get('registered') and values.get(email) is None]
    if missing:
        raise SwitcherError('No saved login found to move for ' + ', '.join(missing) + '; ' + kept)


def vault_stores(state):
    """The old and the /usr/bin/security vault of this state directory, and every name either may hold."""
    config = state.load('config')
    if not config:
        raise SwitcherError('Run init first')
    from service import JOURNAL_ITEMS
    keychain = Keychain(True)
    namespace = vault_namespace(state)
    names = list(dict.fromkeys((*claude_roles(config), *state.load('roster'), *JOURNAL_ITEMS)))
    return Vault(keychain, namespace), Vault(keychain, namespace, security_store=True), names


def mirror(values, vault):
    """Make the vault hold exactly these values: a name without one (a finished journal) is deleted."""
    for name, value in values.items():
        if value is None:
            vault.delete(name)
        else:
            vault.write(name, value)


def build(state, allow_interaction=False):
    # Imported here: status, resume and the other state commands need no HTTP or TLS modules.
    from api import Anthropic
    from service import Switcher
    config = state.load('config')
    namespace = vault_namespace(state)
    vault = Vault(Keychain(allow_interaction), namespace, security_store=security_store(state))
    live = LiveClaude(config['config_home'], config['config_path'], vault)
    return Switcher(config, state, live, vault, Anthropic())


def show_status(state):
    print(json.dumps({'config': state.load('config'), 'accounts': state.load('roster'),
                      'runtime': state.load('runtime'),
                      'last_observation': state.load('last_observation'),
                      'last_plugin_hook': state.load_record('last_plugin_hook'),
                      'halt': state.halt(),
                      'service_settings': state.load('service_settings'),
                      'monitoring': state.load('monitoring')}, indent=2))


def halts_keychain_work(exc, awake=system_awake, prompting=security_agent_running) -> bool | None:
    """A failed Keychain read can mean a prompt in every Claude session; never retry it on a timer.
    None suspends reads until the status of SecurityAgent is known.

    A dark wake shows no prompt: on 2026-11-14 14:37 the first compatibility check of a freshly
    updated Claude Code ran one second into a lid-closed wake, with no prompt (no SecurityAgent),
    and halted the service for a day. Failures there retry on the next poll instead, as do a
    missing or unparsable login item, which `security` reports without a prompt.

    Even awake, a compatibility check halts only when its login read failed as a prompt makes it fail and
    SecurityAgent runs: on 2026-12-03 09:42, right after a reboot, the first check of a freshly updated Claude
    Code failed with no SecurityAgent and stopped the switching for five hours. Its other failures retry on the
    next poll.
    """
    if isinstance(exc, (SavedCredentialError, TransientKeychainError, UnusableLoginError)):
        return False
    if isinstance(exc, IncompatibleLayout):
        return True
    if isinstance(exc, ActiveLoginReadTimeout) or (isinstance(exc, CompatibilityStepFailed) and exc.may_be_prompt):
        return awake() and prompting()
    return isinstance(exc, KeychainError) and awake()


def halt_on_writer_error(app, apply, exc):
    """The persistent halt, or an empty record when the next poll may try again."""
    decision = apply and halts_keychain_work(exc, awake=system_awake, prompting=security_agent_running)
    if decision is False:
        return {}
    halt = {'observed_at': time.time(), 'error_type': type(exc).__name__, 'reason': str(exc)}
    if decision is None:
        halt['prompt_check_pending'] = True
    with app.state.lock('halt', blocking=True):
        app.state.save('halt', halt)
    log_line(halted=str(exc))
    return halt


def halt_reason(halt):
    prefix = 'SecurityAgent check pending' if halt.get('prompt_check_pending') else 'halted'
    return f"{prefix}: {halt.get('reason')}"


def check_pending_prompt(state, halt):
    """Never clear a new halt or undo a manual resume that arrived while pgrep ran."""
    prompting = security_agent_running()
    if prompting is None:
        return halt
    with state.lock('halt', blocking=True):
        current = state.halt()
        if current != halt:
            return current
        del current['prompt_check_pending']
        if not prompting:
            current = {}
        state.save('halt', current)
        return current


def log_line(**fields):
    print(json.dumps({'observed_at': time.time(), **fields}), flush=True)


def notify(title, message):
    """A macOS notification; failing to show one leaves only a log line."""
    try:
        subprocess.run(['/usr/bin/osascript', '-e', 'on run argv', '-e',
                        'display notification (item 2 of argv) with title (item 1 of argv)',
                        '-e', 'end run', title, message], capture_output=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        log_line(notification_error=type(exc).__name__)


def measurement_deadline(state):
    try:
        error = state.load('measurement_error')
        value = error.get('retry_at', 0)
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
            raise ValueError('Invalid measurement retry deadline')
        return error, value
    except (SwitcherError, OSError, ValueError, OverflowError) as exc:
        log_line(measurement_state_error=type(exc).__name__)
        return {}, 0


class PollLog:
    """What the service last reported, so service.log, switcher_health.json and runtime.json change with it."""

    def __init__(self, *, halted=False):
        self.outcome = self.health = None
        self.health_at = 0
        self.problem = True  # runtime.json may hold a blocked_reason; unknown when the service starts
        self.halted = halted


def tick_once(app, apply, log):
    """Return (report, delay, log). While halted, nothing reads Claude's login item."""
    log = log or PollLog()
    health = 'switcher_health' if apply else 'observer_health'
    halt = app.state.halt()
    if apply and halt.get('prompt_check_pending') is True and halt.get('error_type') in (
            ActiveLoginReadTimeout.__name__, CompatibilityStepFailed.__name__):
        halt = check_pending_prompt(app.state, halt)
    if halt:
        app.state.save(health, {
            'observed_at': time.time(), 'state': 'halted', 'reason': halt.get('reason'),
            'threshold': app.config['threshold']})
        log.health, log.halted = None, True
        report_problem(app, log, halt_reason(halt))
        return None, 60 if halt.get('prompt_check_pending') else HALT_POLL_SECONDS, log
    try:
        report = app.tick(apply=apply)
    except (SwitcherError, KeychainError, OSError, ValueError) as exc:
        # Every admitted exception has a credential-free message.
        outcome = (type(exc).__name__, str(exc))
        if outcome != log.outcome:
            log_line(error=type(exc).__name__, message=str(exc))
        log.outcome, log.health = outcome, None
        halt = halt_on_writer_error(app, apply, exc)
        log.halted = bool(halt)
        app.state.save(health, {
            'observed_at': time.time(), 'state': 'halted' if log.halted else 'blocked',
            'error_type': type(exc).__name__, 'reason': str(exc),
            'operation': getattr(exc, 'operation', None), 'threshold': app.config['threshold']})
        report_problem(app, log, halt_reason(halt) if halt else str(exc))
        if isinstance(exc, UnreadableStateFile):
            set_aside(app.state, exc)
        return None, max(60, getattr(exc, 'retry_after', 0)), log
    log.halted = False
    save_running_health(app, health, report, log)
    clear_problem(app, log)
    outcome = (report['active'], report['target'], report['reason'],
               report['switched'], tuple(sorted(report['errors'].items())),
               tuple(report.get('reauthentication_required', ())))
    if outcome != log.outcome:
        print(json.dumps({k: report[k] for k in (
            'observed_at', 'active', 'target', 'reason', 'switched', 'errors')}
                         | {'reauthentication_required': report.get('reauthentication_required', [])}), flush=True)
    log.outcome = outcome
    if report['reason'] == 'waiting_for_retry_after':
        return report, max(2, app.state.load('runtime')['retry_after'] - time.time()), log
    if report['reason'] == 'waiting_for_operation':
        return report, 5, log
    delay = app.next_delay(time.time()) if apply else app.next_delay(time.time(), report)
    if 'http_429' in report['errors'].values():
        delay += random.uniform(0, RATE_LIMIT_JITTER * delay)
    return report, delay, log


def set_aside(state, error):
    """Move a damaged state file to <name>.corrupt so the next poll starts it afresh. A read precedes
    every write of these files, so the service could never replace one itself. config.json holds the
    operator's settings and stays for the operator. halt.json and roster.json stay too: a damaged halt
    still halts until resume (State.halt), and the polls stay blocked with the roster's name rather than
    drop both enrollments."""
    if error.path.parent != state.root or error.path.name == 'config.json':
        raise error
    if error.path.name in ('halt.json', 'roster.json'):
        return
    os.replace(error.path, error.path.with_name(error.path.name + '.corrupt'))
    log_line(state_file_set_aside=error.path.name)


def save_running_health(app, name, report, log):
    """Only halted and blocked polls need a fresh observed_at (the dashboard compares it with its requests);
    a running record is written when it changes, and hourly for the monitoring review's period check."""
    # A response shape this code cannot read needs a code change, so it shows like a blocked service.
    changed = 'schema_changed' in report['errors'].values()
    record = {'state': 'blocked' if changed else 'running', 'reason': report['reason'],
              'threshold': app.config['threshold'],
              'error_stages': report.get('error_stages', {}),
              'reauthentication_required': report.get('reauthentication_required', []),
              'compatibility': getattr(app, 'compatibility', {})}
    now = time.time()
    if (record != log.health or now - log.health_at >= HEALTH_REFRESH_SECONDS
            or not (app.state.root / f'{name}.json').is_file()):
        app.state.save(name, {'observed_at': now, **record})
        log.health, log.health_at = record, now


def report_problem(app, log, reason):
    """While polls stop, the service keeps the dashboard online with the reason (runtime.json) and
    notifies once per new reason. Only the service does: a manual run is not what the dashboard shows."""
    if not getattr(app, 'writer_daemon', False):
        return
    now = time.time()
    try:
        with app.state.lock():
            runtime = app.state.load('runtime')
            new = runtime.get('blocked_reason') != reason
            runtime.update(observed_at=now, blocked_reason=reason,
                           blocked_since=now if new else runtime.get('blocked_since', now))
            app.state.save('runtime', runtime)
    except LockBusy:
        return
    log.problem = True
    if new:
        advice = ('원인을 고친 뒤 switcher.py resume을 실행하세요.' if reason.startswith('halted: ')
                  else '원인이 풀리면 다음 조회에서 저절로 이어 갑니다.')
        notify('Claude 계정 자동 전환 멈춤', f'{reason}. {advice}')


def clear_problem(app, log):
    if not (getattr(app, 'writer_daemon', False) and log.problem):
        return
    try:
        with app.state.lock():
            runtime = app.state.load('runtime')
            reason, since = runtime.pop('blocked_reason', None), runtime.pop('blocked_since', None)
            if reason is not None:
                app.state.save('runtime', runtime)
    except LockBusy:
        return
    log.problem = False
    if reason is not None:
        if type(since) in (int, float) and 0 <= since <= time.time():
            log_line(resolved=reason, lasted_seconds=round(time.time() - since))
        else:
            log_line(resolved=reason)


def measure_and_review(app, measurement, report, delay, *, overlap=None, skipped=False):
    """Return the next delay. Measurement uses no-UI reads and encrypted saved bundles."""
    from api import ApiError
    from measurement import observe
    from monitoring import review_if_due
    error, retry_at = measurement_deadline(app.state)
    remaining = max(app.state.load('runtime').get('retry_after', 0),
                    retry_at) - time.time()
    if report and report.get('reason') == 'waiting_for_retry_after':
        report = None
    if report and report.get('reason') == 'waiting_for_operation':
        return delay
    if report is None and remaining <= 0:
        try:
            report = observe(app) if measurement.enabled() else None
            retry = report.get('retry_after_seconds', 0) if report else 0
            if retry:
                error = {'observed_at': time.time(), 'stage': 'observe',
                         'retry_after_seconds': retry, 'retry_at': time.time() + retry}
                save_measurement_error(app.state, error)
                delay = max(delay, retry)
        except (SwitcherError, KeychainError, OSError, ValueError) as exc:
            if isinstance(exc, ApiError):
                delay = max(delay, exc.retry_after)
            save_measurement_error(app.state, {
                'observed_at': time.time(), 'type': type(exc).__name__,
                'http_status': getattr(exc, 'status', None),
                'stage': 'observe', 'retry_at': time.time() + getattr(exc, 'retry_after', 0),
                'retry_after_seconds': getattr(exc, 'retry_after', None)})
    if report is not None:
        try:
            if overlap is not None:
                report = dict(report, measurement_overlap=overlap, measurement_gap=skipped)
            if (measurement.record(report) is not None and error
                    and error.get('retry_at', 0) <= time.time()):
                save_measurement_error(app.state, {})
        except (SwitcherError, OSError, ValueError) as exc:
            # Measurement failures must not interrupt an account swap.
            log_line(measurement_error=type(exc).__name__)
            save_measurement_error(app.state, {'observed_at': time.time(), 'stage': 'record',
                                               'type': type(exc).__name__,
                                               'retry_at': error.get('retry_at', 0)})
    try:
        review_if_due(app.state, max_reports=1)
        measurement.prune(time.time())
    except (SwitcherError, OSError, ValueError) as exc:
        log_line(monitoring_error=type(exc).__name__)
    return delay


def prune_measurements(measurement):
    try:
        measurement.prune(time.time())
    except (SwitcherError, OSError, ValueError) as exc:
        log_line(monitoring_error=type(exc).__name__)


def save_measurement_error(state, details):
    try:
        state.save('measurement_error', details)
    except (SwitcherError, OSError, ValueError) as exc:
        log_line(measurement_state_error=type(exc).__name__)


def rotate_logs(state):
    error = None
    for name in ('service.log', 'service-error.log'):
        try:
            rotate_log(state.root / name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            error = exc
    if error:
        raise error


def rotate_log(path):
    # launchd retains open descriptors, so preserve the active inode when rotating.
    if path.stat().st_size <= LOG_BYTES:
        return
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'r+b') as log:
        size = os.fstat(fd).st_size
        if size <= LOG_BYTES:
            return
        log.seek(size - LOG_BYTES)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as archive:
            try:
                archive.write(log.read(LOG_BYTES))
                archive.flush()
                os.fsync(archive.fileno())
                os.replace(archive.name, path.with_suffix('.log.1'))
            finally:
                Path(archive.name).unlink(missing_ok=True)
        log.truncate(0)
        for descriptor in (1, 2):
            if os.path.samestat(os.fstat(fd), os.fstat(descriptor)):
                os.lseek(descriptor, 0, os.SEEK_END)


def writer_directory(app):
    return getattr(app.vault, 'writer_lock_directory', app.live.home)


def writer_status(app):
    directory = writer_directory(app)
    name = 'claude-account-writer'
    try:
        with app.state.lock(name, directory=directory):
            return 'waiting_for_writer'
    except LockBusy:
        try:
            owner = read_json(directory / (name + '.lock'))
        except (OSError, ValueError, SwitcherError):
            return 'waiting_for_writer'
        return ('writer_running' if owner.get('state_dir') == str(app.state.root.resolve())
                else 'different_writer')


def reading_requested(app, since):
    """Whether the dashboard or a limit stop asked for a usage reading after `since`."""
    try:
        value = app.state.load('usage_request').get('requested_at')
    except (SwitcherError, OSError, ValueError):
        return False
    return not isinstance(value, bool) and isinstance(value, (int, float)) and value > since


def requested_preference(app):
    """The dashboard's preference with the request the service rejected, so a changed rejection also starts
    the next poll."""
    try:
        return app.preference(), app.rejected_preference
    except SwitcherError:
        return None


def poll_requested_at(app, requested, since, halted):
    """When a dashboard request (a new preference.json, a usage_request.json after `since`) or a resume
    that emptied halt.json lets the next poll start; None without one."""
    if app.state.halt():
        return None  # A halted service keeps its backoff even when a request is pending.
    if halted:
        return time.time()
    if requested_preference(app) == requested and not reading_requested(app, since):
        return None
    return max(time.time(), app.state.load('runtime').get('retry_after', 0))


class Wakefulness:
    """Whether the Mac is fully awake. pmset is asked only after a sleep: a dark wake follows one."""

    def __init__(self, awake):
        self.awake = awake
        self.confirmed = False
        self.wall, self.monotonic = time.time(), time.monotonic()

    def woke_from_sleep(self):
        """Whether the Mac slept since the last look: the wall clock ran ahead of the monotonic one."""
        wall, monotonic = time.time(), time.monotonic()
        slept = (wall - self.wall) - (monotonic - self.monotonic) > SLEEP_GAP_SECONDS
        self.wall, self.monotonic = wall, monotonic
        self.confirmed = self.confirmed and not slept
        return slept

    def fully_awake(self):
        self.woke_from_sleep()
        self.confirmed = self.confirmed or self.awake()
        return self.confirmed


class StateChanges:
    """Wakes the service when a file in the state folder is replaced: preference.json and usage_request.json
    from the dashboard, halt.json from resume (kqueue NOTE_WRITE on the folder). Without kqueue every
    wait ends as a possible change."""

    def __init__(self, folder, *, allow_polling=False):
        self.allow_polling = allow_polling
        self.changes = folder_changes(folder) if hasattr(select, 'kqueue') else contextlib.nullcontext()

    def __enter__(self):
        try:
            self.changed = self.changes.__enter__()
        except OSError:
            if not self.allow_polling:
                raise
            self.changes = contextlib.nullcontext()
            self.changed = self.changes.__enter__()
        return self

    def __exit__(self, *exc):
        return self.changes.__exit__(*exc)

    def wait(self, timeout, stopping):
        if self.changed is None:
            stopping.wait(timeout)
            return True
        return bool(self.changed(timeout))


def wait_for_poll(app, stopping, changes, power, delay, requested, ticked_at, halted):
    """Return when the next poll may start: `delay` has passed on the monotonic or the wall clock, or the
    Mac woke from sleep, and the Mac is fully awake. The monotonic clock stops while the Mac sleeps, and
    a dark wake (lid closed) serves no session. A dashboard request or a resume starts it regardless."""
    wall_due, monotonic_due = time.time() + delay, time.monotonic() + delay
    due, asked_at = False, None
    while not stopping.is_set():
        due = due or power.woke_from_sleep() or time.time() >= wall_due or time.monotonic() >= monotonic_due
        if asked_at is not None and time.time() >= asked_at:
            return
        if due and power.fully_awake():
            return
        timeout = CHECK_SECONDS if due else min(CHECK_SECONDS, wall_due - time.time(),
                                                monotonic_due - time.monotonic())
        if asked_at is not None:
            timeout = min(timeout, asked_at - time.time())
        if changes.wait(max(0, timeout), stopping):
            asked_at = poll_requested_at(app, requested, ticked_at, halted)


def run(app, apply):
    stopping = Event()
    with signal_handlers((signum, lambda *_: stopping.set()) for signum in (signal.SIGTERM, signal.SIGINT)):
        run_service(app, apply, stopping)


def run_service(app, apply, stopping):
    from concurrent.futures import ThreadPoolExecutor
    from measurement import Measurement
    from service import config_warnings
    measurement = Measurement(app.state, Path(app.config['config_home']) / 'projects')
    mode_lock = (app.state.lock('claude-account-writer', directory=writer_directory(app))
                 if apply else app.state.lock('observer'))
    with mode_lock as locked, (app.state.lock('daemon') if apply else contextlib.nullcontext()), \
            ThreadPoolExecutor(max_workers=1, thread_name_prefix='usage-monitor') as monitor, \
            StateChanges(app.state.root, allow_polling=True) as changes:
        measuring = None
        overlap = None
        skipped = False
        app.writer_daemon = apply
        if apply:
            with os.fdopen(os.dup(locked), 'w') as stream:
                stream.seek(0)
                stream.truncate()
                json.dump({'state_dir': str(app.state.root.resolve()), 'pid': os.getpid()}, stream)
        next_lock_cleanup = 0
        warnings = config_warnings(app.config)
        log_line(switcher_version=SWITCHER_VERSION, config_warnings=warnings)
        app.state.save('service_settings' if apply else 'observer_settings', {
            'loaded_at': time.time(), 'switcher_version': SWITCHER_VERSION, 'threshold': app.config['threshold'],
            'mode': 'apply' if apply else 'observe',
            'poll_seconds': app.config['poll_seconds'],
            'supported_version': app.config['supported_version'], 'config_warnings': warnings})
        power = Wakefulness(system_awake)
        log, delay, requested, ticked_at = PollLog(), 0, requested_preference(app), time.time()
        while not stopping.is_set():
            try:
                wait_for_poll(app, stopping, changes, power, delay, requested, ticked_at, log.halted)
                if stopping.is_set():
                    break
                if apply:
                    try:
                        rotate_logs(app.state)
                    except OSError as exc:
                        log_line(log_rotation_error=type(exc).__name__)
                if time.monotonic() >= next_lock_cleanup:
                    app.state.prune_restart_locks()
                    next_lock_cleanup = time.monotonic() + 3600
                requested = requested_preference(app)
                ticked_at = time.time()
                if measuring is not None and not measuring.done():
                    overlap.set()
                    skipped = True
                report, delay, log = tick_once(app, apply, log)
                if apply and (measuring is None or measuring.done()):
                    if measuring is not None:
                        try:
                            measuring.result()
                        except (OSError, ValueError, SwitcherError) as error:
                            log_line(measurement_error=type(error).__name__)
                    measuring = None
                    # Only monitor-start's plan measures; afterwards the 30-day files still expire.
                    if app.state.load('monitoring').get('status') == 'active':
                        overlap = threading.Event()
                        measuring = monitor.submit(measure_and_review, app, measurement, report, delay,
                                                   overlap=overlap, skipped=skipped)
                        skipped = False
                    else:
                        prune_measurements(measurement)
            except UnreadableStateFile as error:
                set_aside(app.state, error)


def hook_state_dir():
    """The state folder the Stop hooks and the zsh launcher read (refresh_hook.state_dir)."""
    return Path(os.environ.get('ACCOUNT_SWITCHER_STATE_DIR') or DEFAULT_STATE).resolve()


def metadata_refusal(app, report):
    """Why service installation stops: each account's error, and when to retry if only rate limits remain."""
    limits = app.state.load('api_backoff')
    errors = {email: report['errors'].get(email, 'no_usage_reading') for email in app.subscribed_accounts
              if email in report['errors'] or email not in report['usage']}
    message = ('Subscribed account metadata checks must succeed before service installation: '
               + ', '.join(f'{email}={error}' for email, error in errors.items()))
    deadlines = [limits.get(email, {}).get(report['error_stages'].get(email, 'usage'), 0)
                 for email in errors if errors[email] == 'http_429']
    if deadlines and len(deadlines) == len(errors) and min(deadlines) > time.time():
        message += f"; retry service-install after {time.strftime('%H:%M:%S', time.localtime(max(deadlines)))}"
    return message


def install_service(app):
    import plistlib
    if app.state.root.resolve() != hook_state_dir():
        raise SwitcherError(f'The Stop hooks and the zsh launcher read {hook_state_dir()}; install the service '
                            'from that state directory or set ACCOUNT_SWITCHER_STATE_DIR for them first')
    roster = app.state.load('roster')
    if not all(roster.get(e, {}).get('registered') for e in app.subscribed_accounts):
        raise SwitcherError('Enroll the subscribed accounts before installing the background service')
    if app.subscribed_accounts:
        app.check_version()
    report = app.tick(apply=False)
    if set(report['errors'].values()) == {'inactive_token_needs_refresh'}:
        with app.writer_operation():
            app.ensure_writer_enabled()
            if writer_status(app) == 'different_writer':
                raise SwitcherError('Another configuration owns the active account writer')
            if app.state.load('runtime').get('settle_until', 0) > time.time():
                raise SwitcherError('Login is settling; retry service installation after the credential cache settles')
            for email in report['errors']:
                saved = app.vault.read(email)
                if saved is None:
                    raise SwitcherError('Inactive account registration changed during installation')
                app.refresh_inactive(email, saved, time.time())
        report = app.tick(apply=False)
    if report['errors'] or set(report['usage']) != set(app.subscribed_accounts):
        raise SwitcherError(metadata_refusal(app, report))
    directory = Path.home() / 'Library/LaunchAgents'
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f'{LABEL}.plist'
    data = {'Label': LABEL, 'ProgramArguments': [sys.executable, str(Path(__file__).resolve()),
            '--state-dir', str(app.state.root.resolve()), 'run', '--apply'],
            'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 60,
            'ProcessType': 'Background', 'WorkingDirectory': str(app.state.root.resolve()),
            'StandardOutPath': str(app.state.root.resolve() / 'service.log'),
            'StandardErrorPath': str(app.state.root.resolve() / 'service-error.log')}
    domain = f'gui/{os.getuid()}'
    with app.state.lock('.' + LABEL + '-install', blocking=True, directory=directory):
        if writer_status(app) == 'different_writer':
            raise SwitcherError('Another configuration owns the active account writer')
        if destination.is_symlink():
            raise SwitcherError('Service plist path is a symlink')
        repair = migrate = loaded = False
        if destination.exists():
            existing = destination.read_bytes()
            intended = plistlib.dumps(data)
            info = destination.stat()
            repair = (len(existing) < len(intended) and intended.startswith(existing)
                      and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600)
            if existing != intended and not repair:
                try:
                    previous = plistlib.loads(existing)
                    arguments = previous.get('ProgramArguments') or []
                    normalized = dict(previous, ProgramArguments=[sys.executable, *arguments[1:]])
                    migrate = (info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600
                               and bool(arguments) and normalized == data)
                except (ValueError, TypeError, AttributeError, plistlib.InvalidFileException):
                    migrate = False
                if not migrate:
                    raise SwitcherError('Existing service plist belongs to another configuration')
            if subprocess.run(['/bin/launchctl', 'print', f'{domain}/{LABEL}'],
                              capture_output=True, timeout=10).returncode == 0:
                if repair:
                    raise SwitcherError('Loaded service has an incomplete plist; check its registration')
                loaded = True
                if not migrate:
                    print(f'Background service already installed: {writer_status(app)}')
                    return
        if repair or migrate or not destination.exists():
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
                try:
                    plistlib.dump(data, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                    if repair or migrate:
                        os.replace(stream.name, destination)
                    else:
                        os.link(stream.name, destination)
                finally:
                    Path(stream.name).unlink(missing_ok=True)
        call = lambda *args: subprocess.run(['/bin/launchctl', *args], capture_output=True, timeout=10)
        try:
            if migrate and loaded and call('bootout', f'{domain}/{LABEL}').returncode:
                raise SwitcherError('Could not replace the existing service registration')
            result = call('bootstrap', domain, str(destination))
            if result.returncode and call('print', f'{domain}/{LABEL}').returncode:
                raise SwitcherError(f'launchctl bootstrap failed: status={result.returncode}')
        except (OSError, subprocess.SubprocessError, SwitcherError):
            if migrate:
                with tempfile.NamedTemporaryFile(dir=directory, delete=False) as backup:
                    try:
                        backup.write(existing)
                        backup.flush()
                        os.fsync(backup.fileno())
                        os.replace(backup.name, destination)
                    finally:
                        Path(backup.name).unlink(missing_ok=True)
                if loaded and call('print', f'{domain}/{LABEL}').returncode:
                    if call('bootstrap', domain, str(destination)).returncode:
                        raise SwitcherError('Original plist restored; service needs registration')
            raise
    print(f'Background service installed: {writer_status(app)}')


def uninstall_service(state):
    destination = Path.home() / f'Library/LaunchAgents/{LABEL}.plist'
    if not destination.parent.is_dir():
        raise SwitcherError('Owned service plist was not found')
    with state.lock('.' + LABEL + '-install', blocking=True, directory=destination.parent):
        _remove_service(state, destination)


def _remove_service(state, destination):
    import plistlib
    if not destination.exists() or destination.is_symlink():
        raise SwitcherError('Owned service plist was not found')
    with destination.open('rb') as stream:
        data = plistlib.load(stream)
    arguments = data.get('ProgramArguments') if isinstance(data, dict) else None
    if (not isinstance(arguments, list) or data.get('Label') != LABEL or len(arguments) != 6
            or arguments[1] != str(Path(__file__).resolve())
            or arguments[2:] != ['--state-dir', str(state.root.resolve()), 'run', '--apply']):
        raise SwitcherError('Service belongs to another switcher configuration')
    result = subprocess.run(['/bin/launchctl', 'bootout', f'gui/{os.getuid()}/{LABEL}'],
                            capture_output=True, timeout=10)
    if result.returncode not in (0, 3, 113):
        raise SwitcherError(f'launchctl bootout failed: status={result.returncode}')
    destination.unlink()
    print('Background service removed. Current Claude login and saved accounts are retained.')


def run_state_command(args, state):
    """Commands that need no account configuration. Return None for the rest."""
    if args.command == 'init':
        initialize(args, state)
    elif args.command == 'status':
        show_status(state)
    elif args.command == 'measure-status':
        from measurement import summarize
        print(json.dumps(summarize(state), indent=2))
    elif args.command == 'monitor-start':
        from monitoring import start
        print(json.dumps(start(state, args.days), indent=2))
    elif args.command == 'monitor-status':
        print(json.dumps(state.load('monitoring'), indent=2))
    elif args.command == 'service-uninstall':
        uninstall_service(state)
    elif args.command == 'migrate-vault':
        with state.lock('daemon'), state.lock():
            vault_namespace(state, args.from_state_dir)
    elif args.command == 'migrate-vault-security' and args.revert:
        revert_vault_security(state)
    elif args.command == 'migrate-vault-security' and args.delete_old:
        delete_old_vault_items(state)
    elif args.command == 'migrate-vault-security':
        migrate_vault_security(state)
    elif args.command == 'resume':
        # Clear a Keychain halt only after confirming `security find-generic-password` works.
        with state.lock('halt', blocking=True):
            try:
                cleared = state.load('halt') or None
            except UnreadableStateFile as error:
                cleared = str(error)
            state.save('halt', {})
        print(json.dumps({'cleared': cleared}, indent=2))
    else:
        return None
    return 0


def waiting_writer_operation(app):
    """The writer operation for a command run by hand. A service poll holds it through its HTTP
    requests (up to 5 s each), so the command waits for it rather than failing."""
    deadline = time.monotonic() + OPERATION_WAIT_SECONDS
    while True:
        operation = contextlib.ExitStack()
        try:
            operation.enter_context(app.writer_operation())
            return operation
        except LockBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.5)


def save_current_login(app):
    """Save the current login so that enrollment can restore it. None when it cannot be saved (an empty,
    expired or rejected token): the official login replaces it anyway, and that account's saved copy stays.
    A failure that may pass stops enrollment instead: the official login would drop the newest refresh
    token, which only the current login holds."""
    try:
        _, account = app.live.read()
        return app.capture_locked(account['emailAddress'])
    except (SwitcherError, KeychainError) as error:
        current = read_json(app.live.config).get('oauthAccount', {}).get('emailAddress')
        if current is not None and app.account_key(current) not in app.accounts:
            raise
        if may_pass(error):
            raise SwitcherError(f'Current login could not be saved yet ({error}); '
                                'retry enrollment later') from error
        print(f'Current login could not be saved ({error}); its saved copy stays. '
              'Continuing with the official login.', file=sys.stderr)
        return None


def may_pass(error):
    """Whether a failure says nothing about the login itself: a rate limit, no answer, a server error, a
    lock or a locked Keychain."""
    from api import ApiError, BackoffWait
    if isinstance(error, ApiError):
        return isinstance(error, BackoffWait) or not error.status or error.status == 429 or error.status >= 500
    return isinstance(error, (RetryLater, LockBusy, TransientKeychainError, ActiveLoginReadTimeout))


def configured_email(config, role):
    if not config.get(role):
        raise SwitcherError(f'config.json has no {role} account; add "{role}": "<email>" and restart the service')
    return config[role]


def enroll(app, role):
    from refresh import record_switch
    # Hold only the switcher's operation lock while the browser is open. Claude
    # must remain free to acquire its native credential locks to finish login.
    with waiting_writer_operation(app):
        app.prepare_write(app.journal())
        previous = save_current_login(app)
        expected = configured_email(app.config, role)
        # Without a saved login there is nothing to restore, so no recovery journal either.
        intent = {'enrollment': expected, 'previous': previous}
        if previous is not None:
            app.save_journal(intent)
        try:
            result = subprocess.run([app.config['claude_executable'], 'auth', 'login',
                                     '--email', expected], timeout=ENROLL_SECONDS)
        except subprocess.TimeoutExpired:
            if previous is not None:
                app.finish_enrollment_intent(intent)
            raise SwitcherError('Official Claude login timed out; retry enrollment') from None
        try:
            actual = (app.finish_enrollment_intent(intent) if previous is not None
                      else capture_new_login(app, expected))
        except KeychainError:
            if previous is None or previous['account']['emailAddress'] != expected:
                record_switch(app.state, time.time())
            raise SwitcherError(
                'Login completed. Run authorize once to enroll the newly saved Keychain login.') from None
        if result.returncode or actual != expected:
            raise SwitcherError(f'Login did not complete for {expected} or selected a different account')
    print(f'Enrolled {role} account. No logout was used.')


def capture_new_login(app, expected):
    """The account the official login left; saved when it is the expected one."""
    _, account = app.live.read_snapshot()
    actual = app.account_key(account['emailAddress'])
    if actual == expected:
        app.capture_locked(actual)
    return actual


def doctor(app):
    """Exit 0 when everything is verified, 1 when something is broken and EX_TEMPFAIL (75) when only
    the profile server could not answer now (429, network, a saved token that expired meanwhile)."""
    from service import refresh_generation
    accounts = app.subscribed_accounts
    active_email, live_verified = None, None
    unverified = {}
    if accounts:
        app.check_version()
        blob, account = app.live.read()
        active_email = app.account_key(account['emailAddress'])
        if active_email not in app.accounts:
            live_verified = False
        elif active_email in accounts:
            try:
                live_verified = owner_verified(app, {'oauth': blob['claudeAiOauth'], 'account': account},
                                              active_email, unverified)
            except (SwitcherError, KeychainError, ValueError):
                live_verified = False
    registered = {}
    for email in accounts:
        try:
            bundle = app.vault.read(email)
            if (not isinstance(bundle, dict) or not isinstance(bundle.get('oauth'), dict)
                    or not isinstance(bundle.get('account'), dict)):
                raise SwitcherError('Invalid saved credential')
            fingerprint(bundle['oauth'])
            if (app.account_key(bundle['account'].get('emailAddress')) != email
                    or not bundle['account'].get('accountUuid') or not refresh_generation(bundle)):
                raise SwitcherError('Incomplete saved credential')
            registered[email] = owner_verified(app, bundle, email, unverified)
        except (SwitcherError, KeychainError, ValueError):
            registered[email] = False
    arguments = installed_service_arguments()
    interpreters = {path: interpreter_status(path) for path in service_interpreters(app, arguments)}
    service_dir = None
    if '--state-dir' in arguments:
        values = arguments[arguments.index('--state-dir') + 1:]
        service_dir = values[0] if values else ''
    state_dir = {'service': service_dir, 'hooks': str(hook_state_dir())}
    print(json.dumps({'version': getattr(app, 'compatibility', {}).get('version'), 'keychain_no_ui': 'ok' if accounts else None,
                      'active': active_email, 'active_verified': live_verified, 'registered': registered,
                      'unverified': unverified, 'interpreters': interpreters, 'state_dir': state_dir}, indent=2))
    checks = list(registered.values())
    if active_email in accounts or live_verified is False:
        checks.append(live_verified)
    if (False in checks or set(interpreters.values()) - {'ok'}
            or state_dir['service'] not in (None, state_dir['hooks'])):
        return 1
    return EX_TEMPFAIL if None in checks else 0


def owner_verified(app, bundle, email, unverified):
    """True when the profile server confirms the token's owner; None, with the reason in `unverified`,
    when it cannot answer now. A broken or foreign token still raises."""
    from api import ApiError
    try:
        app.verify_identity(bundle)
    except ApiError as error:
        unverified[email] = f'http_{error.status}' if error.status else 'metadata_unavailable'
        if error.retry_after:
            unverified[email] += f', retry in {math.ceil(error.retry_after)} s'
        return None
    return True


def installed_service_arguments():
    import plistlib
    plist = Path.home() / f'Library/LaunchAgents/{LABEL}.plist'
    try:
        with plist.open('rb') as stream:
            data = plistlib.load(stream)
    except FileNotFoundError:
        return []
    arguments = data.get('ProgramArguments') if isinstance(data, dict) else None
    if not isinstance(arguments, list) or not all(isinstance(arg, str) for arg in arguments):
        raise SwitcherError('Installed service plist has invalid ProgramArguments')
    return arguments


def service_interpreters(app, arguments):
    """The Python that launchd starts the service with and the ones Claude runs refresh_hook.py with."""
    paths = arguments[:1]
    settings = Path(app.config['config_home']) / 'settings.json'
    if settings.is_file():
        for groups in read_json(settings).get('hooks', {}).values():
            for group in groups:
                paths += [shlex.split(hook['command'])[0] for hook in group.get('hooks', [])
                          if isinstance(hook, dict) and isinstance(hook.get('command'), str)
                          and 'refresh_hook.py' in hook['command']]
    return paths


def interpreter_status(command):
    """A Homebrew Python installed only as another formula's dependency leaves with `brew autoremove`."""
    path = shutil.which(command)
    if path is None:
        return 'missing'
    for folder in Path(path).resolve().parents:
        receipt = folder / 'INSTALL_RECEIPT.json'
        if receipt.is_file():
            if read_json(receipt).get('installed_on_request'):
                return 'ok'
            return f'removable by brew autoremove; run: brew tab --installed-on-request {folder.parent.name}'
    return 'ok'


def run_app_command(args, state, app):
    if args.command == 'authorize':
        # Only this explicit, manually invoked command may ask macOS for access.
        with waiting_writer_operation(app):
            _, account = app.live.read()
            app.capture_locked(account['emailAddress'])
        print('Current account enrolled. Run doctor to verify access without a prompt.')
    elif args.command == 'capture':
        with waiting_writer_operation(app):
            app.capture_locked(configured_email(app.config, args.role))
        print(f'Enrolled {args.role} account.')
    elif args.command == 'enroll':
        enroll(app, args.role)
    elif args.command == 'restore-enrollment':
        with waiting_writer_operation(app):
            intent = app.journal()
            if not intent or not {'enrollment', 'restore'}.intersection(intent):
                raise SwitcherError('No pending enrollment to restore')
            _, current = app.live.read()
            app.check_version(recovery_email=current.get('emailAddress'))
            if 'restore' in intent:
                app.recover_journal(intent)
            else:
                app.finish_enrollment_intent(intent, restore=True)
    elif args.command == 'doctor':
        return doctor(app)
    elif args.command == 'once':
        try:
            report = app.tick(apply=args.apply)
        except (SwitcherError, KeychainError, OSError, ValueError) as exc:
            halt_on_writer_error(app, args.apply, exc)
            raise
        print(json.dumps(report, indent=2))
    elif args.command == 'measure-once':
        from measurement import Measurement, observe
        with state.lock('daemon'):
            now = time.time()
            if max(measurement_deadline(state)[1], state.load('runtime').get('retry_after', 0)) > now:
                print('null')
                return 0
            measurement = Measurement(state, Path(app.config['config_home']) / 'projects')
            if not measurement.enabled(now):
                print('null')
                return 0
            measurement.resume_manual_interval(now)
            row = measurement.record(observe(app))
            measurement.save_manual_interval(row)
            print(json.dumps(row, indent=2))
    elif args.command == 'run':
        run(app, args.apply)
    elif args.command == 'service-install':
        install_service(app)
    return 0


def main(argv=None):
    args = parser().parse_args(argv)
    state = State(args.state_dir)
    if args.command == 'migrate-vault':
        check_environment()
    code = run_state_command(args, state)
    if code is not None:
        return code
    check_environment()
    if not state.load('config'):
        raise SwitcherError('Run init first')
    app = build(state, allow_interaction=args.command == 'authorize')
    return run_app_command(args, state, app)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (SwitcherError, KeychainError, UnreadableStateFile) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        # Unexpected payloads and OS errors must never print a credential-bearing repr.
        print('Operation failed. Check local configuration and permissions; details redacted.',
              file=sys.stderr)
        sys.exit(1)
