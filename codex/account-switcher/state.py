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

from policy import (DEFAULT_POLICY, UsageUnavailable, account_usage, limit_buckets, limit_windows,
                    percent_available, utilization)
from switchcore.policy import LONGEST_POLL_SECONDS, poll_interval


RUNTIME = Path.home() / ".codex-auto"
STATE_FILE = RUNTIME / "account-switcher.json"
DRAIN_REPORT = RUNTIME / "runtime-draining.json"
# 관리자가 지출 한도 차단을 풀었는지는 이 간격으로만 다시 본다.
SPENDING_BLOCK_RECHECK_SECONDS = 1800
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


def request_usage(directory, state, deadline):
    """감독에 즉시 사용량 조회를 요청하고 요청 시각을 돌려준다. 앞선 요청과 확인 시각보다 늘 늦은 시각을 쓴다."""
    path = Path(directory) / 'usage-request.json'
    with (Path(directory) / 'usage-request.lock').open('a') as lock:
        lock_before(lock, deadline)
        previous = max(state.get('usage_request_at', 0), load(path).get('requested_at', 0))
        requested = max(time.time(), math.nextafter(previous, math.inf))
        save({'requested_at': requested}, path)
    return requested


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
    """The accounts a usage lookup reads: all of them without a known server account, otherwise the
    server's account and each other account whose reading can still change the choice.

    An account blocked by a window waits for that window's known reset (poll_delay looks again just
    after it) and one under a spending block is read every SPENDING_BLOCK_RECHECK_SECONDS. While the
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
    if account.get('spend_control_reached') is True or account.get('ordinary_usage_allowed') is False:
        return age < SPENDING_BLOCK_RECHECK_SECONDS
    if blocked_by_window(account, policy, now):
        return True
    return serving is not None and age + poll_interval(policy, account_usage(serving)) <= LONGEST_POLL_SECONDS


def blocked_by_window(account, policy, now):
    """Whether windows at the threshold keep the account unavailable until their known future resets."""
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
    except UsageUnavailable:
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
