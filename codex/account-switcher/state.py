"""Persist only usage metadata, never credentials or conversation contents."""

from contextlib import closing
import json
import fcntl
import math
import os
from pathlib import Path
import select
import time

from base import RUNTIME, STATE_FILE, UsageUnavailable, save  # noqa: F401  save: re-exported for runtime and tests
from policy import DEFAULT_POLICY, account_usage, limit_buckets, limit_windows, percent_available, utilization
from switchcore.policy import LONGEST_POLL_SECONDS, poll_interval


# 막힌 쉬는 계정은 이 간격으로 다시 읽는다. 관리자가 지출 한도 차단을 풀 수 있고, 창은 알려진 초기화보다 먼저 초기화될
# 수 있다.
BLOCKED_RECHECK_SECONDS = 1800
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
        _cache.pop(path, None)
        return {}
    if path not in _cache or _cache[path][0] != identity:
        try:
            value = json.loads(path.read_text())
        except OSError:
            return {}
        except ValueError:
            value = {}
        _cache[path] = (identity, value if isinstance(value, dict) else {})
    return _cache[path][1]


def preference():
    value = changed_file(RUNTIME / "preference.json")
    return value if isinstance(value, dict) and value.get("preferred") in ("company", "personal") else {}


def snapshot(result, observed_at=None):
    observed_at = time.time() if observed_at is None else observed_at
    used = utilization(result)
    buckets = limit_buckets(result)
    windows = {}
    for limit_id, bucket in buckets:
        for name, window in limit_windows(bucket).items():
            resets = window.get("resetsAt")
            if isinstance(resets, bool) or not isinstance(resets, (int, float)) or not math.isfinite(resets):
                resets = None
            windows[name if limit_id == "codex" else f"{limit_id}.{name}"] = {
                "used_percent": window["usedPercent"], "resets_at": resets,
                "window_minutes": window.get("windowDurationMins"),
            }
    limits = buckets[0][1]
    return {"observed_at": observed_at, "used_percent": used, "account_id": result.get('accountId'),
            "ordinary_usage_allowed": result.get("ordinaryUsageAllowed"),
            "spend_control_reached": limits.get("spendControlReached"),
            "plan_type": limits.get("planType"), "windows": windows}


def newer_window(window, old, now):
    observed, before = window.get('observed_at'), old.get('observed_at')
    if observed is not None and before is not None and observed != before:
        return observed > before
    # Old checkpoints do not have per-window timestamps. Keep the stricter
    # unexpired limit until a direct observation resolves the ambiguity.
    def remaining_limit(item):
        return item.get('used_percent', 0) if (item.get('resets_at') or 0) > now else -1
    return remaining_limit(window) > remaining_limit(old)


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
    # A fresh response may carry an older retained window. Compare when that
    # window was actually read, independently of the enclosing response.
    history = dict(previous.get('window_history', {}))
    for name, window in previous.get('windows', {}).items():
        history[name] = dict(window, observed_at=previous.get('observed_at', 0))
    for name, window in current.pop('window_history', {}).items():
        old = history.get(name)
        if old is None or newer_window(window, old, current['observed_at']):
            history[name] = window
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
        # 응답에서 빠진 창은 알려진 초기화 전까지만 붙잡는다.
        for missing in history.values():
            if missing.get('resets_at') is not None and missing['resets_at'] > current['observed_at']:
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
    if before is direct_sample:
        # 감독 표본의 창이 더 새것이다. 지난 창을 든 직접 조회와 다시 비교하면 이미 확인한 초기화를
        # 조회마다 새로 확인한 것으로 찍으므로, 오래된 직접 조회에서는 명시적 허용 값만 잇는다.
        before = dict(before, windows={}, window_history={})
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


def accounts_to_read(names, accounts, errors, active, preferred, policy, now):
    """The accounts whose new reading can change the choice: all of them without a known server
    account, otherwise the server's account and each other account whose last reading would not
    decide as well as a new one.

    An account blocked by a window or a spending block is read every BLOCKED_RECHECK_SECONDS, and one
    blocked by a window also just after its known reset (poll_delay looks again then). While the
    preferred account serves below the threshold the policy never needs the other one, which is read
    only before its reading would age past LONGEST_POLL_SECONDS (the workspace dashboard trusts a
    reading for 10 minutes); once the preferred one reaches the threshold the next lookup reads both.
    """
    if active not in names:
        return set(names)
    current = accounts.get(active)
    preferred_serves = (active == preferred and current is not None and active not in errors
                        and percent_available(current['used_percent'], policy, now))
    return {name for name in names if name == active or not reading_waits(
        accounts.get(name), current if preferred_serves else None, policy, now)}


def reading_waits(account, serving, policy, now):
    """Whether an inactive account's last reading decides as well as a new one would; serving is the
    preferred account's reading while it serves below the threshold, else None."""
    if account is None:
        return False
    age = now - account['observed_at']
    if age < 0:
        return False
    if (account.get('spend_control_reached') is True or account.get('ordinary_usage_allowed') is False
            or blocked_by_window(account, policy, now)):
        return age < BLOCKED_RECHECK_SECONDS
    return serving is not None and age + poll_interval(policy, account_usage(serving)) <= LONGEST_POLL_SECONDS


def blocked_by_window(account, policy, now):
    """Whether some window is at the threshold and every such window has a known future reset."""
    blocking = [window for window in known_windows(account)
                if not percent_available(window['used_percent'], policy, now)]
    return bool(blocking) and all(window.get('resets_at') and window['resets_at'] > now for window in blocking)


def load(path=STATE_FILE):
    try:
        value = json.loads(Path(path).read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def recover_state(path):
    """감독이 시작할 때 이어받는 상태. 읽을 수 없는 파일은 덮어쓰기 전에 <이름>.corrupt로 옮겨 두고 빈 상태로 시작한다."""
    try:
        return read_checkpoint(path)
    except UsageUnavailable as error:
        if isinstance(error.__cause__, OSError) and not isinstance(error.__cause__, PermissionError):
            raise
        os.replace(path, Path(path).with_name(Path(path).name + '.corrupt'))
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
