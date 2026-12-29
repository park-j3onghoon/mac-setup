"""Quota snapshots paired with local token-counter increments; no inference calls."""

from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
from functools import lru_cache
import json
import hashlib
import math
import os
import stat
from pathlib import Path
import time

from switchcore.policy import LONGEST_POLL_SECONDS
from transcript_usage import project
from api import ApiError
from macos import KeychainError
from storage import SwitcherError, read_json


TOKEN_FIELDS = ('input_tokens', 'cache_creation_input_tokens',
                'cache_read_input_tokens', 'output_tokens')
MAX_LINE_BYTES = 1 << 20
USAGE_MARKERS = (b'"usage"', b'"assistant"')  # every assistant usage record holds both
MARKER_OVERLAP = max(map(len, USAGE_MARKERS)) - 1
MAX_MEASUREMENT_INTERVAL = LONGEST_POLL_SECONDS + 15
SAMPLE_BYTES = 8 << 20
SAMPLE_SECONDS = .25
LIVE_COLD_SECONDS = 120  # a quiet transcript of a session in ~/.claude/sessions
IDLE_COLD_SECONDS = 1800  # any other old transcript, and a full directory rescan
LATEST_ROW_BYTES = 1 << 16  # a row holds counters and readings only, a few KB
SUMMED_GROUP_FIELDS = ('intervals', 'saturated_intervals', 'active_token_intervals', 'positive_active_intervals',
                       'opus55_only_intervals', 'positive_opus55_intervals')


def transcript_session(path):
    """The session a transcript belongs to: <session>.jsonl, or <session>/subagents/<agent>.jsonl."""
    return path.parent.parent.name if path.parent.name == 'subagents' else path.stem


class TokenTail:
    """Keep only counters and IDs in memory; never retain message content."""

    def __init__(self, projects, started_at=None):
        self.projects = Path(projects)
        self.registry = self.projects.parent / 'sessions'
        self.registry_identity = None
        self.registry_check_at = 0
        self.live = set()
        self.started_at = time.time() if started_at is None else started_at
        self.last_scan = None
        self.files = {}
        self.seen = {}
        self.oldest_event = None
        self.directories = {}
        self.next_discovery = 0
        self.retry_files = set()
        self.pending_paths = []
        self.pass_started = None
        self.cold = {}
        self.unfinished = {}

    def discover(self, now):
        """Reuse unchanged directory listings, still stat files to detect resumed old sessions."""
        paths, visited, stack = [], set(), [self.projects]
        errors = 0
        while stack:
            directory = stack.pop()
            cached = self.directories.get(directory)
            if cached is not None and now < self.next_discovery and not self.watched(directory):
                visited.add(directory)
                stack.extend(cached[1])
                paths.extend(cached[2])
                continue
            try:
                info = directory.stat()
                identity = (info.st_dev, info.st_ino, info.st_mtime_ns)
                if cached is None or cached[0] != identity or now >= self.next_discovery:
                    children, files = [], []
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            if entry.is_dir(follow_symlinks=False):
                                children.append(Path(entry.path))
                            elif entry.name.endswith('.jsonl'):
                                files.append(Path(entry.path))
                    cached = (identity, children, files)
                    self.directories[directory] = cached
                visited.add(directory)
                stack.extend(cached[1])
                paths.extend(cached[2])
            except FileNotFoundError:
                continue
            except OSError:
                errors += 1
        self.directories = {path: value for path, value in self.directories.items() if path in visited}
        if now >= self.next_discovery:
            self.next_discovery = now + IDLE_COLD_SECONDS
        return paths, errors

    def watched(self, directory):
        """Whether a sample looks at this folder: the projects folder, every project folder (new
        transcripts appear there) and the folders of live sessions."""
        parts = directory.relative_to(self.projects).parts
        return len(parts) < 2 or parts[1] in self.live

    def watch_sessions(self, now):
        """Re-read the live sessions when ~/.claude/sessions changed, and look at once at the quiet
        transcripts of sessions that went live: a resumed conversation appends to its old file."""
        try:
            identity = self.registry.stat().st_mtime_ns
        except OSError:
            identity = None
        if identity == self.registry_identity and now < self.registry_check_at:
            return
        self.registry_identity = identity
        self.registry_check_at = now + LIVE_COLD_SECONDS
        live = set()
        for path in self.registry.glob('*.json') if identity is not None else ():
            try:
                session = read_json(path).get('sessionId')
                if isinstance(session, str):
                    live.add(session)
            except (OSError, ValueError, SwitcherError):
                continue
        started, self.live = live - self.live, live
        for path, (_, checkpoint) in self.cold.items():
            if transcript_session(path) in started:
                self.cold[path] = (now, checkpoint)

    def reset(self, now):
        self.__init__(self.projects, now)

    def sample(self, now, *, prefixes=None):
        baseline = self.last_scan is None
        cutoff = max(self.started_at - 900, now - 7200)
        counts = defaultdict(lambda: dict.fromkeys(TOKEN_FIELDS + ('requests',), 0))
        self.watch_sessions(now)
        paths, errors = self.discover(now)
        if not errors:
            present = set(paths)
            self.files = {path: value for path, value in self.files.items() if path in present}
            self.retry_files.intersection_update(present)
            self.cold = {path: value for path, value in self.cold.items() if path in present}
            self.unfinished = {path: value for path, value in self.unfinished.items() if path in present}
        scan_started = time.monotonic()
        remaining = SAMPLE_BYTES
        if not self.pending_paths:
            self.pass_started = now
        else:
            existing = set(paths)
            self.retry_files.update(existing - self.files.keys() - self.cold.keys())
            paths = [path for path in self.pending_paths if path in existing]
        self.pending_paths = []
        deferred = False
        for position, path in enumerate(paths):
            if position and (remaining <= 0 or time.monotonic() - scan_started >= SAMPLE_SECONDS):
                self.pending_paths.extend(paths[position:])
                self.retry_files.update(paths[position:])
                deferred = True
                break
            cold = self.cold.get(path)
            if cold and now < cold[0]:
                continue
            try:
                info = path.stat()
                if not stat.S_ISREG(info.st_mode):
                    continue
                identity = (info.st_dev, info.st_ino)
                if prefixes is not None and identity not in prefixes:
                    continue
                if info.st_mtime < cutoff:
                    self.unfinished.pop(path, None)
                    old = self.files.pop(path, None)
                    self.retry_files.discard(path)
                    if old and old[0] == identity and old[1] <= info.st_size:
                        checkpoint = old
                    elif cold and cold[1][0] == identity and cold[1][1] == info.st_size:
                        checkpoint = cold[1]
                    else:
                        with path.open('rb') as stream:
                            stream.seek(max(0, info.st_size - 64))
                            end = stream.read(64)
                            checkpoint = (identity, info.st_size, bool(end and not end.endswith(b'\n')),
                                          hashlib.sha256(end).digest())
                    newly_discovered = not baseline and cold is None
                    quiet = LIVE_COLD_SECONDS if transcript_session(path) in self.live else IDLE_COLD_SECONDS
                    self.cold[path] = (now if old or newly_discovered else now + quiet, checkpoint)
                    continue
                file_stamp = (identity, info.st_size, info.st_mtime_ns)
                if prefixes is None and self.unfinished.get(path) == file_stamp:
                    continue
                self.unfinished.pop(path, None)
                if (not cold and path not in self.retry_files
                        and info.st_mtime < (self.started_at - 900 if baseline else self.last_scan - 2)):
                    continue
                checkpoint = self.files.get(path) or (cold and cold[1]) or (None, 0, False, b'')
                old_identity, offset, discarding, anchor = checkpoint
                if old_identity != identity or info.st_size < offset:
                    offset, discarding = 0, False
                with path.open('rb') as stream:
                    limit = None
                    if prefixes is not None:
                        limit, expected_anchor = prefixes[identity]
                        stream.seek(max(0, limit - 64))
                        if (limit > info.st_size or
                                hashlib.sha256(stream.read(min(limit, 64))).hexdigest() != expected_anchor):
                            errors += 1
                            continue
                    verified_offset = None
                    if offset and anchor:
                        stream.seek(max(0, offset - 64))
                        if hashlib.sha256(stream.read(min(offset, 64))).digest() != anchor:
                            offset, discarding = 0, False
                        else:
                            verified_offset = offset
                    stream.seek(offset)
                    batch_start = offset
                    delayed_path = False
                    errors += int(discarding)
                    line = b''
                    while limit is None or stream.tell() < limit:
                        consumed = stream.tell() - batch_start
                        if consumed and (consumed >= remaining or time.monotonic() - scan_started >= SAMPLE_SECONDS):
                            delayed_path = stream.tell() < (info.st_size if limit is None else limit)
                            break
                        size = MAX_LINE_BYTES + 1 if limit is None else min(MAX_LINE_BYTES + 1, limit - stream.tell())
                        start = stream.tell()
                        line = stream.readline(size)
                        if not line:
                            break
                        projected = None
                        if len(line) > MAX_LINE_BYTES and not discarding and line.lstrip().startswith(b'{'):
                            found = {marker for marker in USAGE_MARKERS if marker in line}
                            while not line.endswith(b'\n') and (limit is None or stream.tell() < limit):
                                carried = line[-MARKER_OVERLAP:]
                                line = stream.readline(32768 if limit is None else min(32768, limit - stream.tell()))
                                if not line:
                                    break
                                found.update(marker for marker in USAGE_MARKERS if marker in carried + line)
                            if not line.endswith(b'\n'):
                                if limit is None:
                                    self.unfinished[path] = file_stamp
                                break
                            end = stream.tell()
                            if len(found) < len(USAGE_MARKERS):
                                offset = end
                                continue
                            stream.seek(start)
                            try:
                                projected = project(stream, end - start, TOKEN_FIELDS)
                            except (ValueError, TypeError):
                                errors += 1
                                offset = end
                                stream.seek(end)
                                continue
                            stream.seek(end)
                        elif discarding or len(line) > MAX_LINE_BYTES:
                            errors += int(not discarding)
                            discarding = not line.endswith(b'\n')
                            offset = stream.tell()
                            continue
                        if not line.endswith(b'\n'):
                            if limit is None:
                                self.unfinished[path] = file_stamp
                            break
                        offset = stream.tell()
                        if projected is None and (b'"usage"' not in line or b'"assistant"' not in line):
                            continue
                        try:
                            row = projected if projected is not None else json.loads(line)
                            msg = row.get('message', {})
                            if row.get('type') != 'assistant' or not isinstance(msg, dict):
                                continue
                            model, key, usage = msg.get('model'), msg.get('id'), msg.get('usage')
                            if (not isinstance(model, str) or not model.startswith('claude-')
                                    or not isinstance(key, str) or not isinstance(usage, dict)):
                                continue
                            stamp = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00')).timestamp()
                            if stamp < cutoff:
                                continue
                            if cold and self.last_scan is not None and stamp < self.last_scan - 2:
                                errors += 1
                            horizon = now + (time.monotonic() - scan_started) + 5
                            if stamp > horizon + 120:
                                errors += 1
                                continue
                            if stamp > horizon:
                                offset = start
                                self.retry_files.add(path)
                                break
                            values = tuple(0 if usage.get(k) is None else usage[k] for k in TOKEN_FIELDS)
                            if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in values):
                                errors += 1
                                continue
                        except (ValueError, KeyError, TypeError, AttributeError):
                            errors += 1
                            continue
                        prior = self.seen.get((model, key))
                        before = prior[1] if prior else (0,) * len(TOKEN_FIELDS)
                        after = tuple(max(a, b) for a, b in zip(before, values))
                        self.seen[(model, key)] = (max(stamp, prior[0] if prior else stamp), after)
                        if self.oldest_event is None or stamp < self.oldest_event:
                            self.oldest_event = stamp
                        for field, a, b in zip(TOKEN_FIELDS, before, after):
                            counts[model][field] += b - a
                        counts[model]['requests'] += int(prior is None)
                    remaining -= max(0, stream.tell() - batch_start)
                    if offset != verified_offset:
                        stream.seek(max(0, offset - 64))
                        anchor = hashlib.sha256(stream.read(min(offset, 64))).digest()
                self.files[path] = (identity, offset, discarding, anchor)
                self.cold.pop(path, None)
                if delayed_path:
                    self.pending_paths.append(path)
                    self.retry_files.add(path)
                    deferred = True
                elif not line or not line.endswith(b'\n'):
                    self.retry_files.discard(path)
            except OSError:
                self.retry_files.add(path)
                errors += 1
        if self.oldest_event is not None and self.oldest_event < cutoff:
            self.seen = {key: value for key, value in self.seen.items() if value[0] >= cutoff}
            self.oldest_event = min((value[0] for value in self.seen.values()), default=None)
        if not deferred:
            self.last_scan = self.pass_started
        return {'baseline': baseline, 'by_model': {} if baseline else dict(counts),
                'read_errors': errors, 'scan_deferred': deferred,
                'basis': 'newly_observed_cumulative_counter_increments'}


class ConfigLogin:
    """~/.claude.json's oauthAccount as first read. The file is about 300 KB, so a later comparison
    parses it again only after its inode, size or modification time changed."""

    def __init__(self, path):
        self.path = path
        self.identity = self.stat()
        self.account = read_json(path).get('oauthAccount', {})

    def stat(self):
        info = os.stat(self.path)
        return info.st_ino, info.st_size, info.st_mtime_ns

    def changed(self):
        identity = self.stat()
        if identity == self.identity:
            return False
        if read_json(self.path).get('oauthAccount', {}) != self.account:
            return True
        self.identity = identity
        return False


def observe(app):
    """Metadata-only fallback while the account writer's compatibility guard is closed."""
    started = time.time()
    readings, errors, retry = {}, {}, {}
    try:
        threshold = app.state.load('service_settings').get('threshold')
    except (SwitcherError, ValueError, OSError):
        threshold = None
    with app.writer_operation():
        accounts = app.subscribed_accounts
        if not accounts:
            return {'observed_at': started, 'active': None, 'switched': False, 'usage': {}, 'errors': {},
                    'identity_changed': False, 'retry_after_seconds': 0, 'source': 'measurement_only',
                    'switch_threshold': threshold}
        login = ConfigLogin(app.live.config)
        account = login.account
        email = app.account_key(account.get('emailAddress'))
        if email not in app.accounts:
            raise SwitcherError('Current login is outside the measurement roster')
        try:
            blob = app.vault.read_active_for_measurement() if email in accounts else None
        except KeychainError:
            blob = None
        if login.changed():
            raise SwitcherError('Login changed during measurement; retry later')
        active = ({'account': account, 'oauth': blob['claudeAiOauth']}
                  if isinstance(blob, dict) and isinstance(blob.get('claudeAiOauth'), dict) else None)
        settle_until = app.state.load('runtime').get('settle_until', 0)
        # While halted, nothing reads a saved login: in /usr/bin/security items that read can show a prompt.
        halted = bool(app.state.halt())
        for candidate in accounts:
            try:
                if halted and not (candidate == email and active):
                    errors[candidate] = 'writer_halted'
                    continue
                bundle = active if candidate == email and active else app.vault.read(candidate)
                if bundle is None:
                    errors[candidate] = 'not_enrolled'
                    continue
                if app.account_key(bundle.get('account', {}).get('emailAddress')) != candidate:
                    errors[candidate] = 'authentication_needs_attention'
                    continue
                expiry = bundle['oauth'].get('expiresAt')
                if isinstance(expiry, (int, float)) and expiry <= (time.time() + 120) * 1000:
                    if candidate == email:
                        errors[candidate] = 'active_token_needs_native_refresh'
                        continue
                    if time.time() < settle_until:
                        errors[candidate] = 'inactive_token_needs_refresh'
                        continue
                    if login.changed():
                        raise SwitcherError('Login changed during measurement; retry later')
                    bundle = app.refresh_inactive(candidate, bundle, time.time(), measurement=True)
                app.verify_identity(bundle)
                if candidate == email and active and not halted and app.vault.read(email) != active:
                    current = app.vault.read_active_for_measurement()
                    if current and current.get('claudeAiOauth') == active['oauth'] and not login.changed():
                        app.backup_active(email, active)
                reading = app.read_usage(candidate, bundle['oauth'], time.time)
                readings[candidate] = asdict(reading)
            except ApiError as exc:
                errors[candidate] = f'http_{exc.status}' if exc.status else 'metadata_unavailable'
                retry[candidate] = exc.retry_after
            except (SwitcherError, KeychainError):
                errors[candidate] = 'authentication_needs_attention'
        changed = login.changed()
    return {'observed_at': started, 'active': email, 'switched': False,
            'usage': readings, 'errors': errors, 'identity_changed': changed,
            'retry_after_seconds': min(retry.values()) if len(retry) == len(accounts) else 0,
            'source': 'measurement_only', 'switch_threshold': threshold}


def quota_deltas(previous, current):
    """Reject stale readings and changed reset windows, including fractional reset jitter."""
    result = []
    for email, reading in current['usage'].items():
        before = previous.get('usage', {}).get(email)
        if not before or reading.get('stale') or before.get('stale'):
            continue
        seconds = reading['checked_at'] - before['checked_at']
        if seconds <= 0:
            continue
        old = {w['name']: w for w in before['windows']}
        for window in reading['windows']:
            prior = old.get(window['name'])
            if prior is None:
                continue
            a, b = prior.get('percent'), window.get('percent')
            x, y = prior.get('resets_at'), window.get('resets_at')
            if any(v is None or not isinstance(v, (float, int)) or not math.isfinite(v) for v in (a, b)):
                continue
            same_reset = (
                isinstance(x, (float, int)) and isinstance(y, (float, int))
                and abs(x - y) <= 2 and before['checked_at'] < min(x, y)
                and reading['checked_at'] < min(x, y))
            valid = same_reset and b >= a
            result.append({'account': email, 'window': window['name'],
                           'start_percent': a, 'end_percent': b, 'delta_pp': b - a,
                           'seconds': seconds, 'valid': valid,
                           'reason': ('same_window' if valid else 'unknown_reset'
                                      if x is None or y is None else 'reset_or_counter_decrease'),
                           'saturated': a >= 100 or b >= 100})
    return result


def latest_sample(state):
    """The last complete row of the newest measurement file; a crash can leave its final line torn."""
    days = sorted(path for path in (state.root / 'measurements').glob('????-??-??.jsonl')
                  if not path.is_symlink() and path.is_file())
    for day in reversed(days):
        try:
            datetime.strptime(day.stem, '%Y-%m-%d')
        except ValueError:
            continue
        try:
            with day.open('rb') as stream:
                offset = stream.seek(0, os.SEEK_END)
                end = None
                while offset:
                    size = min(offset, LATEST_ROW_BYTES)
                    offset -= size
                    stream.seek(offset)
                    block = stream.read(size)
                    cursor = len(block)
                    while (boundary := block.rfind(b'\n', 0, cursor)) >= 0:
                        if end is not None:
                            row = read_sample(stream, offset + boundary + 1, end)
                            if row:
                                return row
                        end, cursor = offset + boundary, boundary
                if end is not None:
                    row = read_sample(stream, 0, end)
                    if row:
                        return row
        except OSError:
            continue
    return {}


def read_sample(stream, start, end):
    if end - start > LATEST_ROW_BYTES:
        return None
    stream.seek(start)
    try:
        row = json.loads(stream.read(end - start))
    except (ValueError, RecursionError):
        return None
    if not valid_sample(row):
        return None
    for reading in row.get('usage', {}).values():
        windows = reading.get('windows')
        if (type(reading.get('checked_at')) not in (float, int) or not isinstance(windows, list)
                or not all(isinstance(w, dict) and isinstance(w.get('name'), str) for w in windows)):
            return None
    return row


class Measurement:
    def __init__(self, state, projects):
        self.state = state
        self.tokens = TokenTail(projects)
        self.previous = latest_sample(state)
        self.pending = None
        self.appended = None
        self.pruned_day = None
        self.plan_start = self.previous.get('plan_start')

    def enabled(self, now=None):
        now = time.time() if now is None else now
        plan = self.state.load('monitoring')
        start = plan.get('starts_at')
        enabled = plan.get('status') == 'active' and now < plan['ends_at']
        changed = (self.plan_start != start and
                   (self.tokens.last_scan is not None or self.plan_start is not None
                    or (start is not None and self.previous.get('captured_at', now) < start)))
        if changed or (not enabled and (self.tokens.pass_started is not None or self.appended)):
            self.recover_append()
            self.tokens.reset(now)
            self.previous = {}
            self.pending = None
        self.plan_start = start
        return enabled

    def recover_append(self):
        if self.appended is not None:
            path, identity, start, raw, saved = self.appended
            try:
                stream = path.open('r+b')
            except FileNotFoundError:
                self.appended = None
                return
            with stream:
                info = os.fstat(stream.fileno())
                if (info.st_dev, info.st_ino) != identity or info.st_size < start:
                    self.appended = None
                    return
                stream.seek(start)
                tail = stream.read(len(raw))
                if tail == raw:
                    os.fsync(stream.fileno())
                    self.pending = None
                    self.previous = saved
                elif raw.startswith(tail):
                    stream.truncate(start)
                else:
                    raise SwitcherError('Measurement append changed during recovery')
            self.appended = None

    def resume_manual_interval(self, now):
        """Rebuild in-memory request counters from verified file prefixes of the last manual poll."""
        if not self.enabled(now) or not self.previous:
            return
        previous = self.previous['captured_at']
        if not 0 < now - previous <= MAX_MEASUREMENT_INTERVAL:
            return
        try:
            saved = self.state.load('manual_measurement')
            if saved.get('captured_at') != previous:
                return
            prefixes = {(dev, ino): (offset, anchor) for dev, ino, offset, anchor in saved['files']
                        if isinstance(offset, int) and offset >= 0 and isinstance(anchor, str)}
            if len(prefixes) != len(saved['files']):
                return
            started = float(saved.get('started_at', previous))
            if not math.isfinite(started) or started > previous:
                return
        except (OSError, SwitcherError, KeyError, TypeError, ValueError, OverflowError):
            return
        self.tokens.reset(started)
        baseline = self.tokens.sample(previous, prefixes=prefixes)
        if baseline['read_errors'] or baseline.get('scan_deferred') or len(self.tokens.files) != len(prefixes):
            self.tokens.reset(now)

    def save_manual_interval(self, row):
        if row is not None:
            files = [[*identity, offset, anchor.hex()]
                     for identity, offset, _, anchor in self.tokens.files.values()]
            self.state.save('manual_measurement', {'captured_at': row['captured_at'],
                                                  'started_at': self.tokens.started_at, 'files': files})

    def record(self, report, now=None):
        now = time.time() if now is None else now
        self.prune(now)
        if not self.enabled(now):
            return None
        self.recover_append()
        # Whitelist data rather than serializing an arbitrary caller's payload.
        usage = {}
        for email, reading in report.get('usage', {}).items():
            if email in report.get('errors', {}) or reading.get('stale'):
                continue
            usage[email] = {'checked_at': reading['checked_at'], 'windows': [
                {k: w.get(k) for k in ('name', 'percent', 'resets_at', 'blocked')}
                for w in reading['windows']]}
        tokens = self.tokens.sample(now)
        overlap = report.get('measurement_overlap')
        gap = bool(report.get('measurement_gap') or overlap is not None and overlap.is_set())
        changed = bool(gap or report.get('switched') or report.get('identity_changed'))
        if self.pending:
            carried, prior_active, prior_changed = self.pending
            changed |= prior_changed or prior_active != report.get('active')
            for model, fields in carried['by_model'].items():
                values = tokens['by_model'].setdefault(model, {})
                for key, value in fields.items():
                    values[key] = values.get(key, 0) + value
            tokens['read_errors'] += carried['read_errors']
            tokens['baseline'] |= carried['baseline']
        self.pending = (tokens, report.get('active'), changed)
        if tokens.get('scan_deferred'):
            return None
        if tokens['baseline']:
            tokens['by_model'] = {}
        previous = self.previous
        stable = bool(previous and previous.get('active') == report.get('active')
                      and not changed and not previous.get('switched') and not previous.get('measurement_gap')
                      and not report.get('identity_changed') and not previous.get('identity_changed')
                      and not tokens['baseline'] and not tokens['read_errors']
                      and not previous.get('tokens', {}).get('read_errors')
                      and 0 < now - previous['captured_at'] <= MAX_MEASUREMENT_INTERVAL)
        row = {'schema': 1, 'captured_at': now, 'plan_start': self.plan_start,
               'poll_started_at': report['observed_at'], 'switch_threshold': report.get('switch_threshold'),
               'source': report.get('source', 'switcher_poll'),
               'active': report.get('active'), 'switched': bool(report.get('switched')),
               'identity_changed': bool(report.get('identity_changed')), 'measurement_gap': gap,
               'usage': usage, 'errors': report.get('errors', {}), 'tokens': tokens,
               'token_interval_seconds': now - previous['captured_at'] if previous else None,
               'token_account_estimate': report.get('active') if stable else None,
               'quota_deltas': []}
        row['quota_deltas'] = quota_deltas(previous, row) if previous else []
        directory = self.state.root / 'measurements'
        if directory.is_symlink():
            raise SwitcherError('Measurement directory must not be a symlink')
        directory.mkdir(mode=0o700, exist_ok=True)
        day = datetime.fromtimestamp(now, timezone.utc).strftime('%Y-%m-%d')
        path = directory / f'{day}.jsonl'
        raw = (json.dumps(row, allow_nan=False, separators=(',', ':')) + '\n').encode()
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'a+b') as stream:
            discard_torn_tail(stream)
            os.fchmod(stream.fileno(), 0o600)
            info = os.fstat(fd)
            self.appended = (path, (info.st_dev, info.st_ino), info.st_size, raw, row)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        self.appended = None
        self.pending = None
        self.previous = row
        return row

    def prune(self, now):
        day = int(now // 86400)
        if day == self.pruned_day:
            return
        directory = self.state.root / 'measurements'
        if directory.is_symlink():
            raise SwitcherError('Measurement directory must not be a symlink')
        days = {}
        for path in directory.glob('*.jsonl'):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                days[path] = datetime.strptime(path.stem, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                continue
        # Count the 30 days back from the newest record, so a clock jumping ahead removes nothing at once.
        cutoff = min(now, max(days.values(), default=now) + 86400) - 30 * 86400
        plan = self.state.load('monitoring')
        if plan.get('status') == 'active':
            cutoff = min(cutoff, plan['starts_at'])
        for path, written in days.items():
            if written + 86400 <= cutoff and not path.is_symlink():
                path.unlink(missing_ok=True)
        self.pruned_day = day


def discard_torn_tail(stream):
    end = stream.seek(0, os.SEEK_END)
    if not end:
        return
    stream.seek(end - 1)
    if stream.read(1) == b'\n':
        return
    while end:
        start = max(0, end - 32768)
        stream.seek(start)
        boundary = stream.read(end - start).rfind(b'\n')
        if boundary >= 0:
            stream.truncate(start + boundary + 1)
            return
        end = start
    stream.truncate(0)


def valid_sample(row):
    def number(value):
        return type(value) in (int, float) and -1e308 < value < 1e308
    if not isinstance(row, dict) or not number(row.get('captured_at')):
        return False
    tokens, usage, deltas = row.get('tokens', {}), row.get('usage', {}), row.get('quota_deltas', [])
    if not isinstance(tokens, dict) or not isinstance(usage, dict) or not isinstance(deltas, list):
        return False
    models = tokens.get('by_model', {})
    if not isinstance(models, dict) or not number(tokens.get('read_errors', 0)):
        return False
    if not all(isinstance(counts, dict) and all(number(counts.get(f, 0)) for f in TOKEN_FIELDS)
               for counts in models.values()):
        return False
    if row.get('token_interval_seconds') is not None and not number(row['token_interval_seconds']):
        return False
    if not all(isinstance(reading, dict) and number(reading.get('checked_at', row['captured_at']))
               for reading in usage.values()):
        return False
    return all(isinstance(d, dict) and isinstance(d.get('valid'), bool) and
               (not d['valid'] or ('by_model' in tokens and 'token_account_estimate' in row
                and isinstance(d.get('account'), str) and isinstance(d.get('window'), str)
                and isinstance(d.get('saturated'), bool)
                and all(number(d.get(f)) for f in ('seconds', 'start_percent', 'end_percent', 'delta_pp'))))
               for d in deltas)


def summarize(state, since=None, until=None, *, include_latest=True):
    """Observed maxima only; rounded quota snapshots do not prove a future safety bound."""
    total = new_tally()
    first_day = datetime.fromtimestamp(since, timezone.utc).date().isoformat() if since is not None else None
    last_day = datetime.fromtimestamp(until, timezone.utc).date().isoformat() if until is not None else None
    for path in sorted((state.root / 'measurements').glob('*.jsonl')):
        try:
            file_day = datetime.strptime(path.stem, '%Y-%m-%d').date().isoformat()
        except ValueError:
            file_day = None
        if file_day and ((first_day and file_day < first_day) or (last_day and file_day > last_day)):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        try:
            add_tally(total, day_tally(path, since, until))
        except FileNotFoundError:
            continue
    return {'samples': total['count'], 'switch_thresholds': sorted(total['thresholds']),
            'first_at': total['first'], 'last_at': total['last'],
            'paired_account_window_intervals': total['paired'], 'windows': list(total['groups'].values()),
            'quality': {'failed_samples': total['failed'], 'empty_usage_samples': total['empty'],
                        'malformed_rows': total['malformed'], 'token_read_errors': total['token_read_errors'],
                        'gaps_over_180_seconds': total['long_gaps']},
            **({'latest': latest_sample(state)} if include_latest else {}),
            'error': state.load('measurement_error'),
            'note': 'Observed quota deltas over the actual polling intervals; not an exact rolling 60s maximum. '
                    'Token counts are local log-counter increments, account attribution is approximate.'}


def day_tally(path, since, until):
    """The tally of one measurement file. A day wholly inside the period does not depend on it, so it is
    parsed once per process: every daily review covers the plan from its start."""
    try:
        start = datetime.strptime(path.stem, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return tally_rows(path, since, until)
    # A delta reaches back up to MAX_MEASUREMENT_INTERVAL before its row.
    if ((since is not None and start - 2 * MAX_MEASUREMENT_INTERVAL < since)
            or (until is not None and start + 86400 > until)):
        return tally_rows(path, since, until)
    info = path.stat()
    return cached_day_tally(path, info.st_ino, info.st_size, info.st_mtime_ns)


@lru_cache(maxsize=32)
def cached_day_tally(path, inode, size, modified):
    return tally_rows(path, None, None)


def new_tally():
    return {'groups': {}, 'thresholds': set(), 'count': 0, 'paired': 0, 'first': None, 'last': None,
            'failed': 0, 'empty': 0, 'token_read_errors': 0, 'long_gaps': 0, 'malformed': 0}


def tally_rows(path, since, until):
    tally = new_tally()
    groups = tally['groups']
    with path.open('rb') as stream:
        for line in stream:
            if not line.endswith(b'\n'):
                tally['malformed'] += 1
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                tally['malformed'] += 1
                continue
            if not valid_sample(row):
                tally['malformed'] += 1
                continue
            at = row['captured_at']
            if (since is not None and at < since) or (until is not None and at >= until):
                continue
            if type(row.get('switch_threshold')) in (int, float) and 0 < row['switch_threshold'] <= 100:
                tally['thresholds'].add(row['switch_threshold'])
            tally['count'] += 1
            tally['failed'] += bool(row.get('errors'))
            tally['empty'] += not bool(row.get('usage'))
            tally['token_read_errors'] += row.get('tokens', {}).get('read_errors', 0)
            tally['long_gaps'] += (row.get('token_interval_seconds') or 0) > 180
            tally['first'] = at if tally['first'] is None else min(tally['first'], at)
            tally['last'] = max(tally['last'] or 0, at)
            active_models = None
            for d in row.get('quota_deltas', []):
                if not d['valid'] or not 30 <= d['seconds'] <= MAX_MEASUREMENT_INTERVAL:
                    continue
                checked_at = row.get('usage', {}).get(d['account'], {}).get('checked_at', at)
                if since is not None and checked_at - d['seconds'] < since:
                    continue
                key = (d['account'], d['window'])
                group = groups.setdefault(key, {'account': key[0], 'window': key[1],
                                                'intervals': 0, 'saturated_intervals': 0,
                                                'active_token_intervals': 0,
                                                'positive_active_intervals': 0,
                                                'opus55_only_intervals': 0,
                                                'positive_opus55_intervals': 0,
                                                'max_delta_pp': None, 'max_interval': None})
                group['intervals'] += 1
                group['saturated_intervals'] += int(d['saturated'])
                if group['max_delta_pp'] is None or d['delta_pp'] > group['max_delta_pp']:
                    group['max_delta_pp'] = d['delta_pp']
                    group['max_interval'] = {'captured_at': row['captured_at'],
                                             'seconds': d['seconds'],
                                             'start_percent': d['start_percent'],
                                             'end_percent': d['end_percent'],
                                             'tokens': row['tokens']['by_model']
                                             if row['token_account_estimate'] == d['account'] else None}
                if row['token_account_estimate'] != d['account']:
                    continue
                if active_models is None:
                    active_models = [name for name, values in row['tokens']['by_model'].items()
                                     if sum(values.get(f, 0) for f in TOKEN_FIELDS) > 0]
                    opus_only = all(name.startswith('claude-opus-5-5') for name in active_models)
                if active_models:
                    tally['paired'] += 1
                    group['active_token_intervals'] += 1
                    group['positive_active_intervals'] += int(d['delta_pp'] > 0 and not d['saturated'])
                    group['opus55_only_intervals'] += int(opus_only)
                    group['positive_opus55_intervals'] += int(opus_only and d['delta_pp'] > 0
                                                              and not d['saturated'])
    return tally


def add_tally(total, part):
    """Add a later file's tally; on equal maxima the earlier row stays, as in one pass over the files."""
    for key, group in part['groups'].items():
        mine = total['groups'].get(key)
        if mine is None:
            total['groups'][key] = deepcopy(group)
            continue
        for field in SUMMED_GROUP_FIELDS:
            mine[field] += group[field]
        if group['max_delta_pp'] is not None and (mine['max_delta_pp'] is None
                                                  or group['max_delta_pp'] > mine['max_delta_pp']):
            mine['max_delta_pp'], mine['max_interval'] = group['max_delta_pp'], deepcopy(group['max_interval'])
    total['thresholds'] |= part['thresholds']
    for field in ('count', 'paired', 'failed', 'empty', 'token_read_errors', 'long_gaps', 'malformed'):
        total[field] += part[field]
    total['first'] = min((t for t in (total['first'], part['first']) if t is not None), default=None)
    total['last'] = max((t for t in (total['last'], part['last']) if t is not None), default=None)
