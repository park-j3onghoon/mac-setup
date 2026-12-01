"""Persist only usage metadata, never credentials or conversation contents."""

from contextlib import closing
import json
import fcntl
import math
import os
from pathlib import Path
import select
import tempfile
import time

from policy import DEFAULT_POLICY, UsageUnavailable, account_usage, utilization
from switchcore.policy import LONGEST_POLL_SECONDS, poll_interval


RUNTIME = Path.home() / ".codex-auto"
STATE_FILE = RUNTIME / "account-switcher.json"
DRAIN_REPORT = RUNTIME / "runtime-draining.json"
_cache = {}


def lock_before(stream, deadline):
    while True:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UsageUnavailable('Timed out waiting for the local switcher lock')
            time.sleep(min(.05, remaining))


def file_identity(path):
    try:
        info = Path(path).stat()
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def wait_for_save(path, seen, timeout):
    """Return once path no longer matches the identity seen, at most after timeout seconds."""
    # save() replaces the file through a temporary file in the same folder, so the folder's entries change.
    folder = os.open(Path(path).parent, os.O_RDONLY)
    try:
        with closing(select.kqueue()) as watcher:
            watcher.control([select.kevent(folder, filter=select.KQ_FILTER_VNODE, fflags=select.KQ_NOTE_WRITE,
                                           flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR)], 0, 0)
            deadline = time.monotonic() + timeout
            while file_identity(path) == seen and time.monotonic() < deadline:
                watcher.control([], 1, max(0, deadline - time.monotonic()))
    finally:
        os.close(folder)


def changed_file(path):
    identity = file_identity(path)
    if identity is None:
        return {}
    if path not in _cache or _cache[path][0] != identity:
        try:
            value = json.loads(path.read_text())
        except (OSError, ValueError):
            return {}
        _cache[path] = (identity, value if isinstance(value, dict) else {})
    return _cache[path][1]


def preference():
    value = changed_file(RUNTIME / "preference.json")
    return value if isinstance(value, dict) and value.get("preferred") in ("company", "personal") else {}


def snapshot(result, observed_at=None):
    observed_at = time.time() if observed_at is None else observed_at
    used = utilization(result)
    limits = (result.get("rateLimitsByLimitId") or {}).get("codex")
    limits = limits or result.get("rateLimits") or {}
    windows = {}
    for name in ("primary", "secondary"):
        window = limits.get(name)
        if not window:
            continue
        resets = window.get("resetsAt")
        if isinstance(resets, bool) or not isinstance(resets, (int, float)) or not math.isfinite(resets):
            resets = None
        windows[name] = {
            "used_percent": window["usedPercent"], "resets_at": resets,
            "window_minutes": window.get("windowDurationMins"),
        }
    return {"observed_at": observed_at, "used_percent": used, "account_id": result.get('accountId'),
            "ordinary_usage_allowed": result.get("ordinaryUsageAllowed"),
            "spend_control_reached": limits.get("spendControlReached"),
            "plan_type": limits.get("planType"), "windows": windows}


def record(previous, current):
    previous = previous or {}
    if current.get('account_id') and previous.get('account_id') not in (None, current['account_id']):
        previous = {}
    if previous.get('observed_at', 0) > current.get('observed_at', 0):
        previous, current = current, previous
    current = dict(current, windows={name: dict(w) for name, w in current['windows'].items()})
    for field, blocked in (('ordinary_usage_allowed', False), ('spend_control_reached', True)):
        observed = field + '_observed_at'
        before = previous.get(observed, previous.get('observed_at', 0))
        after = current.get(observed, current.get('observed_at', 0))
        if previous.get(field) is not None and (current.get(field) is None or before > after
                                                or before == after and previous[field] is blocked):
            current[field], current[observed] = previous[field], before
        elif current.get(field) is not None:
            current[observed] = after
        if current.get(field) is blocked:
            current['used_percent'] = 100.0
    history = {**previous.get('window_history', {}), **previous.get('windows', {})}
    for name, window in current["windows"].items():
        old = history.pop(name, {})
        if old.get("last_reset_confirmed_at"):
            window["last_reset_confirmed_at"] = old["last_reset_confirmed_at"]
        if old.get("previous_resets_at"):
            window["previous_resets_at"] = old["previous_resets_at"]
        before, after = old.get("resets_at"), window.get("resets_at")
        if before and after is None:
            window['resets_at'] = before
        if before and after and before <= current["observed_at"] and after > before:
            window["last_reset_confirmed_at"] = current["observed_at"]
            window["previous_resets_at"] = before
    if history:
        current['window_history'] = history
        for missing in history.values():
            if missing.get('resets_at') is None or missing['resets_at'] > current['observed_at']:
                current['used_percent'] = max(current['used_percent'], missing.get('used_percent', 0))
    return current


def known_windows(account):
    return {**account.get('window_history', {}), **account.get('windows', {})}.values()


def usage_history(account_id, supervisor_sample, direct_sample):
    """Join observations only for this registration, retaining the last explicit permission per field."""
    saved = supervisor_sample or {}
    if saved.get('account_id') not in (None, account_id):
        saved = {}
    if direct_sample.get('account_id') != account_id or not direct_sample:
        return saved
    if not saved:
        return direct_sample
    before, after = sorted((saved, direct_sample), key=lambda s: s.get('observed_at', 0))
    after = dict(after, windows={k: dict(v) for k, v in after.get('windows', {}).items()})
    for field, blocked in (('ordinary_usage_allowed', False), ('spend_control_reached', True)):
        key = field + '_observed_at'
        old_time, new_time = before.get(key, before.get('observed_at', 0)), after.get(key, after.get('observed_at', 0))
        if before.get(field) is not None and (old_time > new_time or old_time == new_time and before[field] is blocked):
            after[field] = None
    return record(before, after)


def poll_delay(accounts, active=None, now=None, *, history=None, policy=DEFAULT_POLICY):
    now = time.time() if now is None else now
    future = [window["resets_at"] - now + 1
              for account in (accounts if history is None else history).values()
              for window in known_windows(account)
              if window.get("resets_at") and window["resets_at"] > now]
    known = {**(history or {}), **accounts}
    readings = {name: account_usage(account) for name, account in known.items()
                if 'used_percent' in account and 'observed_at' in account}
    settled = active in accounts and policy.settled(list(known), active, readings, now)
    interval = LONGEST_POLL_SECONDS if settled else poll_interval(policy, account_usage(accounts.get(active)))
    return max(1, min([interval, *future]))


def load(path=STATE_FILE):
    try:
        value = json.loads(Path(path).read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def read_checkpoint(path):
    """A missing first-run checkpoint is empty. An unreadable existing checkpoint is uncertain."""
    try:
        value = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise UsageUnavailable(f"Cannot read checkpoint {Path(path).name}") from error
    if not isinstance(value, dict):
        raise UsageUnavailable(f"Invalid checkpoint {Path(path).name}")
    return value


def save(value, path=STATE_FILE, *, durable=False):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}-{os.getpid()}-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            if durable and hasattr(fcntl, 'F_FULLFSYNC'):
                fcntl.fcntl(stream.fileno(), fcntl.F_FULLFSYNC)
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
            if durable and hasattr(fcntl, 'F_FULLFSYNC'):
                fcntl.fcntl(directory, fcntl.F_FULLFSYNC)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
