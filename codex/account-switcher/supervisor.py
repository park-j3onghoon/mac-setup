#!/usr/bin/env python3
"""Monitor saved plan limits and switch idle automatic Codex sessions."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import fcntl
import math
import os
from pathlib import Path
import re
import select
import signal
import stat
import subprocess
import sys
import threading
import time

# launchd는 감독의 stderr를 상태 폴더의 supervisor.log에 덧붙인다(service.py). 아래 import가 실패해 10초마다
# 다시 떠도 그 파일이 1MiB를 넘겨 쌓이지 않도록 import보다 먼저 줄인다.
if __name__ == "__main__" and stat.S_ISREG(os.fstat(2).st_mode) and os.fstat(2).st_size > 1 << 20:
    os.ftruncate(2, 0)

from base import DRAIN_REPORT, usage_timestamp
from switchcore.policy import StrictPriorityPolicy
from switchcore.power import system_awake
from switchcore.version import SWITCHER_VERSION
from policy import UsageUnavailable, choose, is_available, subscribed_profiles
from profiles import (LoginExpired, LoginUnreadable, Profile, RegistrationMismatch, load_settings,
                      registered_accounts, usage_account)
from runtime import Runtime, missing_link_targets, process_start, server_package_cache
from service import source_revision
from state import (RUNTIME, STATE_FILE, accounts_to_read, changed_file, known_windows, poll_delay,
                   preference, reading_waits, record, recover_state, save, snapshot, usage_history)


DRAIN_STATUSES = ("draining", "drain_timeout")
IMMEDIATE_REQUEST_SECONDS = 120
# 계정 전환이 쉬지 않는 대화 때문에 이만큼 미뤄지면 그 가운데 터미널 없는 턴을 멈춘다(12-03 사용자 결정).
DETACHED_TURN_WAIT_SECONDS = 600
# 바뀐 것이 없어도 이 간격으로 상태를 다시 저장한다. service.running()이 updated_at을 300초까지 믿는다.
STATE_REFRESH_SECONDS = 240
# 새 버전 후보 확인이 계속 실패하면 그 버전은 15초에서 이 간격까지 늘려 다시 본다.
UPGRADE_RETRY_LIMIT = 1800
# 할 일이 없을 때 감독 루프가 자는 가장 긴 시간. 한도 실패 알림과 공유 서버 종료를 이 안에 본다.
QUIET_SECONDS = 15
# 벽시계가 단조 시계(잠자는 동안 멈춘다)보다 이만큼 더 가면 그사이 잠들었다고 본다.
SLEEP_GAP_SECONDS = 5
# pmset이 전원 상태를 이만큼 계속 알려 주지 않으면 깨어 있다고 본다. 다크 웨이크는 2~45초였다(12-01 pmset 기록).
POWER_UNKNOWN_SECONDS = 60
# 감독이 같은 이유로 거듭 실패하면 launchd가 다시 띄우는 간격을 10초에서 이 간격까지 늘린다.
RESTART_LIMIT_SECONDS = 600
# 앞선 실패가 이 시간 안이면 같은 이유의 연속 실패로 센다.
FAILURE_STREAK_SECONDS = 900
# 조회가 이 오류로 실패한 계정은 다시 로그인해야 쓸 수 있다. 다른 실패는 지나갈 수 있어 지금 계정을 유지한다.
LOGIN_UNUSABLE = (LoginUnreadable.__name__, LoginExpired.__name__)
# base.save()의 임시 파일 이름 .<JSON 파일 이름>-<pid>-<무작위>, 2026-11-19 이전 이름 .usage-<무작위>
SAVE_TEMPORARY = re.compile(r'\.(?:.+?\.json-(?P<pid>\d+)|usage)-\w+')
# 감독 루프가 조회 응답(계정당 최대 20~28초)을 기다리지 않도록 조회는 이 상주 작업자에서 돈다.
# 조회 한 번(collect)과 그 안의 계정별 조회 두 건이 함께 돌 자리다.
USAGE_LOOKUPS = ThreadPoolExecutor(max_workers=3, thread_name_prefix='codex-usage')


class Wakeup:
    """감독의 멈춤 신호. 루프의 wait()는 멈출 때뿐 아니라 wake()에도 일찍 돌아온다.

    신호 처리기가 같은 스레드에서 set()을 불러도 막히지 않게 재진입 잠금을 쓴다."""

    def __init__(self):
        self.condition = threading.Condition(threading.RLock())
        self.stopped = self.woken = False
        self.watcher_stop = None

    def set(self):
        with self.condition:
            if not self.stopped:
                self.stopped = True
                if self.watcher_stop is not None:
                    os.write(self.watcher_stop, b'x')
            self.condition.notify_all()

    @contextmanager
    def watch_stop(self):
        reader, writer = os.pipe()
        try:
            with self.condition:
                self.watcher_stop = writer
            yield reader
        finally:
            with self.condition:
                self.watcher_stop = None
            os.close(writer)
            os.close(reader)

    def is_set(self):
        return self.stopped

    def wake(self):
        with self.condition:
            self.woken = True
            self.condition.notify_all()

    def wait(self, timeout):
        with self.condition:
            self.condition.wait_for(lambda: self.stopped or self.woken, timeout)
            self.woken = False
            return self.stopped

    def sleep(self, timeout):
        """wake()에는 돌아오지 않는 wait. 다른 스레드가 루프의 깨움을 가로채지 않는다."""
        with self.condition:
            self.condition.wait_for(lambda: self.stopped, timeout)
            return self.stopped


class Wakefulness:
    """감독이 네트워크 일(사용량 조회와 그 안의 선제 토큰 갱신, 전환)을 해도 되는지.

    다크 웨이크(뚜껑을 닫은 동안의 그래픽 없는 깨움)는 잠자기 뒤에만 오므로 pmset은 처음과 잠자기 뒤에만 묻고,
    완전히 깬 것을 확인하면 다음 잠자기까지 다시 묻지 않는다. pmset이 실패하거나 모르는 문구를 내면 깬 뒤 그 상태가
    POWER_UNKNOWN_SECONDS 이어질 때까지 다크 웨이크처럼 미루고 그 뒤에는 깨어 있다고 본다.
    """

    def __init__(self):
        self.confirmed = False
        self.unknown_since = None
        self.wall, self.monotonic = time.time(), time.monotonic()

    def fully_awake(self):
        wall, monotonic = time.time(), time.monotonic()
        if (wall - self.wall) - (monotonic - self.monotonic) > SLEEP_GAP_SECONDS:
            # 모르는 상태도 깬 뒤부터 다시 센다. 그래야 pmset이 계속 모를 때도 다크 웨이크에는 일하지 않는다.
            self.confirmed, self.unknown_since = False, None
        self.wall, self.monotonic = wall, monotonic
        if not self.confirmed:
            awake = system_awake(unknown=None)
            if awake is None:
                if self.unknown_since is None:
                    self.unknown_since = monotonic
                awake = monotonic - self.unknown_since >= POWER_UNKNOWN_SECONDS
            else:
                self.unknown_since = None
            self.confirmed = awake
        return self.confirmed


def watch_folder(folder, stop):
    """상태 폴더의 항목이 바뀌면(요청 파일 저장, 소켓 생성과 삭제) 멈출 때까지 감독 루프를 깨운다."""
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        with closing(select.kqueue()) as queue, stop.watch_stop() as stopped:
            queue.control([select.kevent(descriptor, filter=select.KQ_FILTER_VNODE,
                                         flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                                         fflags=select.KQ_NOTE_WRITE),
                           select.kevent(stopped, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)], 0, 0)
            while not stop.is_set():
                if queue.control(None, 1, None):
                    stop.wake()
    finally:
        os.close(descriptor)


def collect(profiles, runtime=None, names=None):
    """names(없으면 모든 프로필)의 사용량. runtime을 주면 그 공유 서버가 로그인한 계정은 그 서버에서 읽는다."""
    snapshots, errors = {}, {}
    allowed = subscribed_profiles()
    profiles = {name: profile for name, profile in profiles.items() if name in allowed}
    active = None if runtime is None else runtime.active
    futures = {name: USAGE_LOOKUPS.submit(server_usage, runtime, profiles[name]) if name == active
               else USAGE_LOOKUPS.submit(profiles[name].usage) for name in profiles if names is None or name in names}
    for name, future in futures.items():
        try:
            snapshots[name] = future.result()
        except Exception as error:
            errors[name] = type(error).__name__
    identities = [profile.account_id for profile in profiles.values() if profile.account_id is not None]
    if len(identities) != len(set(identities)):
        return {}, {name: 'DuplicateWorkspace' for name in profiles}
    return snapshots, errors


def observe_plans(profiles, state):
    for name, profile in profiles.items():
        profile.observe_plan(state.get('accounts', {}).get(name, {}), changed_file(RUNTIME / f'direct-usage-{name}.json'))


def server_usage(runtime, profile):
    """공유 서버가 로그인한 계정의 사용량을 그 서버에서 읽는다.

    그 계정의 프로필 app-server는 토큰을 갱신할 때만 뜨고 닫힌다. 상주하는 프로필 서버는 다른
    계정 하나만 남는다(서버마다 약 272초마다 모델 목록을 받아 604KB 캐시를 다시 쓴다).
    """
    profile.tokens()
    profile.release()
    result = runtime.client.request("account/rateLimits/read", timeout=20)
    owner = usage_account(result, lambda: runtime.client.request("account/read", {"refreshToken": False}, timeout=20))
    if owner != profile.account_id:
        raise RegistrationMismatch("The shared server usage belongs to another workspace")
    return snapshot(dict(result, accountId=owner))


def check_upgrade(runtime, state):
    installed = runtime.binary.resolve(strict=True)
    if server_package_cache(installed, runtime.home) and installed.parent.parent.name != state["runtime_version"]:
        state["upgrade_target"] = installed.parent.parent.name
        def checkpoint(active):
            state.update(restore_account=active, upgrade_status='draining', drain_signal_sent=False, drain_started_at=time.time(),
                         updated_at=time.time())
            save(state, runtime.home / STATE_FILE.name, durable=True)
        runtime.before_drain = checkpoint
        try:
            if runtime.drain_for_upgrade(installed):
                state.update(upgrade_status='draining', drain_signal_sent=True)
                save(state, runtime.home / STATE_FILE.name, durable=True)
            else:
                if state.get('upgrade_status') != 'verifying_drain':
                    state['upgrade_status'] = 'waiting_for_idle'
        except (OSError, ValueError):
            if state.get('upgrade_status') == 'draining':
                state['upgrade_status'] = 'waiting_for_idle'
                state.pop('restore_account', None)
                save(state, runtime.home / STATE_FILE.name)
            raise
    else:
        state.pop("upgrade_target", None)
        state.pop("upgrade_status", None)


def drain_lost_runtime(state, path):
    """공유 소켓 경로를 잃어 새 터미널이 붙지 못하는 서버(상태에 기록한 PID와 시작 시각이 같은 프로세스)에 drain(SIGHUP)을
    한 번만 보낸다. 서버는 실행 중인 턴을 마치고 끝나고 감독은 그 뒤 새 서버를 띄운다.

    Codex는 두 번째 신호를 실행 중인 턴을 끊는 강제 재시작으로 받는다(0.174.0 「received second shutdown signal;
    forcing restart」). 그래서 보낸다는 기록을 신호보다 먼저 durable로 남겨 그사이 감독이 다시 떠도 다시 보내지 않는다.
    """
    if state.get('socket_recovery'):
        return
    pid, started = state.get('runtime_pid'), state.get('runtime_pid_start')
    if not started or process_start(pid) != started:
        raise UsageUnavailable('Missing socket belongs to an unverified runtime')
    state['socket_recovery'] = True
    save(state, path, durable=True)
    os.kill(pid, signal.SIGHUP)


def monitor(runtime, profiles, stop, state, first_usage=None):
    """first_usage는 공유 서버를 띄우는 동안 미리 시작한 첫 collect(profiles)다. 첫 조회로 이어받는다."""
    policy = runtime.policy

    def usable(account):
        return is_available(account, policy, time.time())

    def observe_runtime_account():
        nonlocal check_limited
        try:
            previous = state.setdefault('last_observed_active', state.get('active', runtime.active))
            runtime.observe_account()
            state['last_observed_active'] = runtime.active
            state["account_observed_at"] = time.time()
            state.pop("account_error", None)
            if previous is not None and previous != runtime.active:
                state["last_external_change"] = {
                    "from": previous, "to": runtime.active,
                    "observed_at": state["account_observed_at"],
                }
                check_limited = True
        except Exception as error:
            state["account_error"] = f'{type(error).__name__}: {error}'

    def poll_now():
        """다음 반복에서 새로 조회한다. 미리 시작한 첫 조회는 그 뒤에 온 직접 조회 요청, 프로필 재등록, 한도 실패
        알림에는 쓰지 않는다(요청 뒤의 값으로 답하고 workspace 귀속을 지킨다). 아직 진행 중이어도 기다리지 않는다."""
        nonlocal next_poll, lookup, first_usage
        if lookup is first_usage:
            lookup = None
        next_poll, first_usage = 0, None

    def stop_detached_turns(waited):
        """터미널 없는 턴을 멈추고, 멈춘 턴이나 멈추지 못한 이유를 상태와 감독 로그(stderr)에 남긴다."""
        now = time.time()
        stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))
        try:
            interrupted = runtime.interrupt_detached_turns()
        except Exception as error:
            reason = f'{type(error).__name__}: {error}'
            if state.get('detached_interrupt_error') != reason:
                print(f'{stamp} Turns without a terminal were not interrupted: {reason}', file=sys.stderr)
            state['detached_interrupt_error'] = reason
            return
        state.pop('detached_interrupt_error', None)
        if runtime.detached_errors:
            state['detached_thread_errors'] = runtime.detached_errors
        else:
            state.pop('detached_thread_errors', None)
        if interrupted:
            state['last_detached_interrupt'] = {'at': now, 'turns': interrupted}
            turns = ', '.join(f'{thread_id}/{turn_id}' for thread_id, turn_id in interrupted)
            print(f'{stamp} Interrupted turns without a terminal after the switch to {desired} waited '
                  f'{waited:.0f}s: {turns}', file=sys.stderr)

    enabled = subscribed_profiles()
    state.setdefault("preferred", "company")
    power = Wakefulness()
    next_poll = 0 if first_usage is None else math.inf
    next_account_check = 0
    next_plan_check = time.monotonic() + 60
    next_release = 0
    next_upgrade = 0
    next_interrupt = 0
    interrupt_delay = 15
    drain_deadline = None
    retry_switch_at = 0
    idle_retry_delay = 2
    # 전환이 필요한데 대화가 쉬지 않아 처음 미룬 때(단조 시계). 잠든 시간은 세지 않는다.
    switch_waiting_since = None
    desired = None
    # 진행 중인 조회, 그 조회가 답하는 직접 조회 요청 시각, 조회한 계정. 미리 시작한 첫 조회는 모든 계정을 읽고
    # 어느 직접 조회 요청에도 답하지 않는다.
    lookup, lookup_request, lookup_names = first_usage, 0, (set() if first_usage is None else set(profiles))
    lookup_enabled = enabled
    refresh_subscriptions = False
    # 한도로 멈춘 대화의 이어하기 점검은 시작 직후와 계정 전환, 초기화 확인, 한도 실패 감지 때만 한다.
    check_limited = True
    scan_in_progress = False
    saved_content = None
    saved_at = 0
    previous_wall = 0
    retry_registration = {}
    upgrade_failures = {}
    next_limit_check = 0
    while not stop.is_set():
        if time.monotonic() >= next_plan_check:
            observe_plans(profiles, state)
            next_plan_check = time.monotonic() + 60
        if not runtime.running():
            # drain을 확인하는 중(verifying_drain)에 끝난 서버도 이전 감독이 보낸 drain을 마친 것이라 새 서버로 바꾼다.
            if state.get("upgrade_status") in (*DRAIN_STATUSES, 'verifying_drain') or state.get('socket_recovery'):
                return True
            raise UsageUnavailable("Automatic runtime exited")
        now = time.time()
        if state.get('socket_recovery') or runtime.has_lost_socket() is True:
            state.update(restore_account=runtime.active, active=None, status='waiting_for_socket', updated_at=now)
            drain_lost_runtime(state, runtime.home / STATE_FILE.name)
            if now - saved_at >= 30 or not saved_at:
                save(state, runtime.home / STATE_FILE.name, durable=True)
                saved_at = now
            stop.wait(2)
            continue
        if isinstance(runtime.package_cleanup_error, str):
            state['package_cleanup_error'] = runtime.package_cleanup_error
        else:
            state.pop('package_cleanup_error', None)
        if state.get('pid') == os.getpid() and not state.get('pid_start'):
            state['pid_start'] = process_start(os.getpid())
        if now < previous_wall:
            next_poll = next_release = next_upgrade = next_interrupt = retry_switch_at = saved_at = next_limit_check = 0
            retry_registration.clear()
            saved_content = None
        previous_wall = now
        if saved_at and now - saved_at >= STATE_REFRESH_SECONDS:
            # 잠자기에서 깬 직후에도 조회 같은 느린 일보다 먼저 저장해야 실행기가 감독을 멈춘 것으로 보지 않는다.
            state['updated_at'] = now
            save(state)
            saved_at = now
        report = changed_file(DRAIN_REPORT)
        if (state.get("upgrade_status") not in DRAIN_STATUSES and runtime.pid and runtime.pid_start
                and isinstance(report.get('observed_at'), (float, int))
                and (report.get('pid'), report.get('pid_start')) == (runtime.pid, runtime.pid_start)):
            # 감독 밖에서 보낸 SIGHUP도 Codex의 같은 drain이라 이 서버가 종료돼야 터미널이 새 턴을 보낼 수 있다.
            # 남은 턴을 끊기 전 120초는 이 감독이 보고를 본 때부터 센다. 정지 명령(--account-stop)의 drain은 감독이
            # 없을 때 보고되므로 보고 시각부터 세면 다시 켠 감독이 첫 반복에 실행 중인 턴을 끊는다.
            state.update(upgrade_status='draining', drain_signal_sent=True, drain_started_at=now)
        if state.get("runtime_version") and state.get("upgrade_status") not in DRAIN_STATUSES and now >= next_upgrade:
            try:
                check_upgrade(runtime, state)
                state.pop("upgrade_error", None)
                upgrade_failures.pop(state.get('upgrade_target'), None)
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
                state["upgrade_error"] = f'{type(error).__name__}: {error}'
                state['upgrade_checked_at'] = now
                upgrade_failures[state.get('upgrade_target')] = upgrade_failures.get(state.get('upgrade_target'), 0) + 1
            retry = min(15 * 2 ** max(upgrade_failures.get(state.get('upgrade_target'), 0) - 1, 0), UPGRADE_RETRY_LIMIT)
            next_upgrade = time.time() + (2 if runtime.upgrade_inspection or runtime.upgrade_staging else retry)
        if state.get("upgrade_status") == "draining":
            started = state.setdefault('drain_started_at', now)
            if drain_deadline is None:
                drain_deadline = time.monotonic() + max(0, 120 - max(0, now - started))
            if time.monotonic() >= drain_deadline:
                state['upgrade_status'] = 'drain_timeout'
                state['upgrade_error'] = 'Server did not exit within 120 seconds'
                next_poll = 0
        else:
            drain_deadline = None
        if state.get("upgrade_status") == "drain_timeout" and now >= next_interrupt:
            # 기다리는 동안 모든 터미널의 새 턴이 거절되므로 남은 턴을 끝내 서버를 교체한다.
            # interrupt를 보낸 턴은 다시 보내지 않으므로 끝나기를 기다리는 확인 간격을 2분까지 늘린다.
            next_interrupt, interrupt_delay = now + interrupt_delay, min(interrupt_delay * 2, 120)
            try:
                interrupted = runtime.interrupt_running_turns()
            except Exception as error:
                state['upgrade_error'] = f'{type(error).__name__}: {error}'
            else:
                if isinstance(runtime.drain_errors, dict):
                    state['drain_thread_errors'] = runtime.drain_errors
                if interrupted:
                    state['last_drain_interrupt'] = {'at': now, 'turns': interrupted}
        if state.get('upgrade_status') in ('verifying_drain', 'draining'):
            if state.get('active') or state.get('restore_account') != runtime.active or now - saved_at >= 30:
                state.update(updated_at=now, active=None, restore_account=runtime.active)
                save(state)
                saved_at = now
            stop.wait(2)
            continue
        current = subscribed_profiles()
        if current != enabled:
            enabled = current
            desired = None
            refresh_subscriptions = True
            next_poll = retry_switch_at = 0
            state.pop('preference_immediate', None)
        eligible = {name: profile for name, profile in profiles.items() if name in enabled}
        if state.get('preferred') not in enabled:
            state['preferred'] = next(iter(enabled), None)
            state.pop('preference_immediate', None)
        requested = preference()
        manual = usage_timestamp(changed_file(RUNTIME / 'usage-request.json').get('requested_at'))
        usage_requested = manual > usage_timestamp(state.get('usage_request_at'))
        if usage_requested:
            poll_now()
        legacy = changed_file(RUNTIME / 'profile-registration.json')
        for name, profile in eligible.items():
            binding = changed_file(RUNTIME / f'profile-registration-{name}.json')
            if (legacy.get('profile') == name and
                    (not binding or legacy.get('requested_at', 0) > binding.get('requested_at', 0))):
                binding = legacy
                if binding.get('requested_at', 0) <= state.get('registration_at', 0):
                    continue
            if not binding or binding.get('profile') != name:
                continue
            request = binding.get('requested_at')
            if state.get('registration_requests', {}).get(name) == request:
                continue
            last, retry_at = retry_registration.get(name, (None, 0))
            if last == request and now < retry_at:
                continue
            errors = state.setdefault('registration_errors', {})
            previous_id = profile.account_id
            if isinstance(previous_id, str) and previous_id != binding.get('account_id'):
                runtime.workspace_handoffs[name] = {'previous': previous_id, 'registered': binding.get('account_id')}
                state['workspace_handoffs'] = dict(runtime.workspace_handoffs)
                save(state, runtime.home / STATE_FILE.name, durable=True)
            try:
                profile.register(binding.get('account_id'))
            except RegistrationMismatch as error:
                errors[name] = str(error)
            except UsageUnavailable as error:
                errors[name] = str(error)
                retry_registration[name] = (request, now + 5)
                state['registration_error'] = '; '.join(f'{key}: {value}' for key, value in errors.items())
                continue
            else:
                errors.pop(name, None)
                state['accounts'] = {key: value for key, value in state.get('accounts', {}).items() if key != name}
            if errors:
                state['registration_error'] = '; '.join(f'{key}: {value}' for key, value in errors.items())
            else:
                state.pop('registration_error', None)
            state.setdefault('registration_requests', {})[name] = request
            state['registration_at'] = max(state.get('registration_at', 0), request)
            poll_now()
        if (requested.get('preferred') in enabled and
                (requested.get('requested_at') != state.get('preference_at')
                 or requested['preferred'] != state['preferred'])):
            state.update(preferred=requested["preferred"], preference_at=requested.get("requested_at"),
                         preference_immediate=requested.get('immediate') is True)
            next_poll = retry_switch_at = 0
            idle_retry_delay = 2
        if state.get('preference_immediate'):
            requested_at = state.get('preference_at')
            if not isinstance(requested_at, (int, float)) or not 0 <= now - requested_at <= IMMEDIATE_REQUEST_SECONDS:
                state.pop('preference_immediate', None)
        if now >= next_release:
            complete = True
            try:
                if lookup is None:
                    for name, profile in profiles.items():
                        if name not in enabled:
                            profile.release()
                complete = runtime.release_subscriptions()
                # 재시도 시각을 기다리기만 한 호출은 실패 표시를 지우지 않는다. 다시 시도해 놓아야 지운다.
                if not runtime.release_retries:
                    state.pop("release_error", None)
            except Exception as error:
                state["release_error"] = type(error).__name__
                complete = not (runtime.release_ids or runtime.release_cursor or runtime.release_retries)
            next_release = time.time() + (2 if complete is False else 60)
        if now >= next_limit_check and runtime.take_limit_failure() is True:
            poll_now()
            next_limit_check = now + 15
            check_limited = True
        # 다크 웨이크에는 조회와 그 안의 선제 토큰 갱신, 전환을 미룬다. 응답 전에 다시 잠들면 갱신 결과를
        # 잃을 수 있다.
        dark = (((lookup is None and now >= next_poll) or desired not in (None, runtime.active))
                and not power.fully_awake())
        if power.unknown_since is None:
            state.pop('power_state_error', None)
        else:
            state['power_state_error'] = (f'pmset -g systemstate did not report the power state; '
                                          f'treated as awake after {POWER_UNKNOWN_SECONDS} seconds')
        if lookup is None and now >= next_poll and not dark:
            if usage_requested or refresh_subscriptions:
                lookup_names = set(eligible)
            else:
                lookup_names = accounts_to_read(eligible, state.get('accounts', {}), state.get('errors', {}),
                                                runtime.active, state['preferred'], policy, now)
            lookup, lookup_request = USAGE_LOOKUPS.submit(collect, eligible, runtime, lookup_names), manual
            lookup_enabled, refresh_subscriptions = enabled, False
            # 조회 중에 들어온 요청이 next_poll을 0으로 두면 이 조회가 끝난 뒤 바로 다시 조회한다.
            next_poll = math.inf
        if lookup is not None and lookup.done():
            if lookup_enabled != enabled:
                lookup = first_usage = None
                next_poll = 0
                continue
            fresh, errors = lookup.result()
            if lookup is first_usage and set(eligible) - fresh.keys() - errors.keys():
                refresh_subscriptions = True
                next_poll = 0
            fresh = {name: value for name, value in fresh.items() if name in enabled}
            errors = {name: reason for name, reason in errors.items() if name in enabled}
            lookup = first_usage = None
            previous_desired = desired
            state["errors"] = errors
            state['subscribed_profiles'] = list(enabled)
            state["last_attempt_at"] = time.time()
            state['missing_link_targets'] = missing_link_targets(RUNTIME)
            existing = state.get('accounts', {})
            history = dict(existing)
            for name, value in fresh.items():
                account = value.get('account_id')
                prior = existing.get(name)
                if account:
                    prior = usage_history(account, prior, changed_file(RUNTIME / f'direct-usage-{name}.json'))
                history[name] = fresh[name] = record(prior, value)
            state['accounts'] = history
            for name, value in fresh.items():
                if name in profiles and value.get('plan_type'):
                    profiles[name].observe_plan(value)
            if subscribed_profiles() != enabled:
                next_poll = 0
                continue
            subscribed_history = {name: value for name, value in history.items() if name in enabled}
            unread = set(eligible) - lookup_names
            # 판단에 필요한데 지난 값을 쓸 수 없는 계정은 아래 repoll이 바로 다시 읽는다.
            readings = {**{name: history[name] for name in unread
                           if name in history and reading_waits(history[name], None, policy, now)},
                        **fresh}
            if lookup_request > usage_timestamp(state.get('usage_request_at')):
                state['usage_request_at'] = lookup_request
                # A foreground failure can reach only the terminal proxy after we released the subscription.
                check_limited = True
                state['updated_at'] = time.time()
                save(state)
            reauthentication = sorted({name for name, error in errors.items() if error in LOGIN_UNUSABLE}
                                      | (set(state.get('reauthentication_required', [])) & unread))
            if reauthentication:
                state['reauthentication_required'] = reauthentication
            else:
                state.pop('reauthentication_required', None)
            try:
                desired = choose({name: value["used_percent"] for name, value in readings.items()},
                                 preferred=state["preferred"], policy=policy, unusable=reauthentication)
                repoll = False
            except UsageUnavailable:
                repoll = bool(unread - readings.keys())
                desired = previous_desired if repoll else None
            if enabled:
                observe_runtime_account()
            next_account_check = time.time() + 60
            if isinstance(runtime.restore_error, str) and runtime.active is None and 'account_error' not in state:
                for name in (state['preferred'], *eligible):
                    if name in fresh and usable(fresh[name]):
                        desired = name
                        break
            runtime.initial_threshold_account = None
            if enabled and set(readings) == set(enabled) and not any(usable(v) for v in readings.values()):
                desired = runtime.active if runtime.active in enabled else None
                if desired is None and isinstance(policy, StrictPriorityPolicy):
                    desired = next((name for name in (state['preferred'], *enabled)
                                    if readings[name]['used_percent'] < 100), None)
                    runtime.initial_threshold_account = desired
            if state['preferred'] in readings and not usable(readings[state['preferred']]):
                state.pop('preference_immediate', None)
            if desired != previous_desired:
                retry_switch_at, idle_retry_delay = 0, 2
            if repoll:
                next_poll = 0
            elif next_poll:
                # 서버 계정을 모르는 동안(account_error, 등록 밖 workspace)은 전환할 계정의 사용률로 간격을 정한다.
                next_poll = time.time() + poll_delay(fresh, runtime.active or desired,
                                                     history=subscribed_history, policy=policy)
            state["next_check_at"] = next_poll
            periods = {name: max((window.get('last_reset_confirmed_at', 0) for window in known_windows(value)),
                                 default=0)
                       for name, value in state['accounts'].items()}
            if periods != runtime.quota_periods:
                runtime.quota_periods = periods
                check_limited = True
        elif enabled and 'account_error' in state and (now >= next_account_check or runtime.must_observe_account is True):
            # 계정을 바로잡으면 다음 사용량 조회를 기다리지 않도록 계정만 짧게 다시 확인한다.
            observe_runtime_account()
            next_account_check = time.time() + 60
        state["desired"] = desired
        continuing = False
        if (desired is not None and time.time() >= retry_switch_at and not (dark and desired != runtime.active)
                and "account_error" not in state):
            try:
                old = runtime.active
                changed = runtime.select(desired, force=state.get('preference_immediate', False)
                                         and desired == state["preferred"]
                                         and 0 <= time.time() - state['preference_at'] <= IMMEDIATE_REQUEST_SECONDS,
                                         reading=state.get('accounts', {}).get(desired))
                if changed and runtime.active == state['preferred']:
                    state.pop('preference_immediate', None)
                if changed and old != runtime.active:
                    if isinstance(runtime.workspace_handoffs, dict):
                        runtime.workspace_handoffs.clear()
                        state.pop('workspace_handoffs', None)
                    runtime.restore_error = None
                    state.pop('restore_error', None)
                    next_poll = time.time() + poll_delay(
                        {name: value for name, value in state['accounts'].items() if name in enabled},
                        runtime.active, policy=policy)
                    state['next_check_at'] = next_poll
                    state['last_observed_active'] = runtime.active
                    state["last_switch_at"] = time.time()
                    state["switch_count"] = state.get("switch_count", 0) + 1
                    check_limited = True
                # 한도 실패 뒤의 점검은 그 실패로 시작한 조회가 끝나 지금 계정에 여유가 있는지 본 다음에 한다.
                if (changed and (check_limited or scan_in_progress) and lookup is None
                        and usable(state["accounts"][runtime.active])):
                    more = runtime.continue_limited() is False
                    # A failure reported mid-scan may belong to a thread already inspected.
                    if not scan_in_progress:
                        check_limited = False
                    scan_in_progress = more
                    continuing = more or check_limited
                state["status"] = "ready" if changed else "waiting_for_idle"
                if changed:
                    retry_switch_at, idle_retry_delay = 0, 2
                else:
                    retry_switch_at = time.time() + idle_retry_delay
                    idle_retry_delay = (2 if runtime.idle_pending is True
                                        else min(idle_retry_delay * 2, 30))
                    if switch_waiting_since is None:
                        switch_waiting_since = time.monotonic()
                    waited = time.monotonic() - switch_waiting_since
                    # 유휴 검사가 끝나 바쁜 대화를 확인한 재시도에서만 본다.
                    if (waited >= DETACHED_TURN_WAIT_SECONDS and runtime.idle_pending is False
                            and desired != runtime.active):
                        stop_detached_turns(waited)
                cleared = state.pop("runtime_error", None)
                if cleared:
                    stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time()))
                    print(f'{stamp} Switcher checks recovered after: {cleared}', file=sys.stderr)
            except Exception as error:
                state["status"] = "degraded"
                reason = f'{type(error).__name__}: {error}'
                # 상태 파일의 이유는 다음 성공에서 지워지므로, 지나간 실패를 나중에 볼 수 있게 이유가 바뀔 때 로그에 남긴다.
                if state.get("runtime_error") != reason:
                    stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time()))
                    print(f'{stamp} Switcher check failed: {reason}', file=sys.stderr)
                state["runtime_error"] = reason
                retry_switch_at = time.time() + 60
        elif desired is None or 'account_error' in state:
            state["status"] = "degraded"
        state['active'] = runtime.active if runtime.active in enabled else None
        if desired in (None, runtime.active):
            switch_waiting_since = None
            state.pop('detached_interrupt_error', None)
            state.pop('detached_thread_errors', None)
        if state.get('upgrade_status') == 'drain_timeout' and runtime.active is not None:
            state['restore_account'] = runtime.active
        if isinstance(runtime.continuation_error, str):
            state['continuation_error'] = runtime.continuation_error
        else:
            state.pop('continuation_error', None)
        if isinstance(runtime.invalid_receipts, dict):
            state['invalid_continuation_count'] = len(runtime.invalid_receipts) + len(runtime.invalid_followups)
        if isinstance(runtime.missing_methods, set):
            state['missing_methods'] = sorted(runtime.missing_methods)
        uncertain = getattr(runtime, 'uncertain_continuations', {})
        if isinstance(uncertain, dict) and uncertain:
            state['uncertain_continuation_count'] = len(uncertain)
        else:
            state.pop('uncertain_continuation_count', None)
        content = {key: value for key, value in state.items() if key != 'updated_at'}
        if content != saved_content:
            state['updated_at'] = time.time()
            save(state)
            saved_content, saved_at = content, state['updated_at']
        # 진행 중인 일(조회, 전환 대기, 이어하기 배치, 다크 웨이크)이 있으면 2초 뒤 다시 보고, 조용하면 다음 할 일
        # 시각까지 잔다. 요청 파일과 소켓이 바뀌면 watch_folder가 깨우고, 한도 실패 알림과 서버 종료는
        # QUIET_SECONDS 안에 본다.
        if (lookup is not None or dark or continuing or desired not in (None, runtime.active)
                or runtime.idle_pending is True):
            stop.wait(2)
            continue
        due = [next_poll, next_release, saved_at + STATE_REFRESH_SECONDS, now + QUIET_SECONDS,
               *(retry_at for _, retry_at in retry_registration.values() if retry_at > now)]
        if state.get("runtime_version") and state.get("upgrade_status") not in DRAIN_STATUSES:
            due.append(next_upgrade)
        if state.get("upgrade_status") == "drain_timeout":
            due.append(next_interrupt)
        stop.wait(max(0, min(due) - time.time()))


def loaded_sources():
    """이 프로세스가 불러온 전환기 코드 파일(폴더 기준 상대 경로). switchcore는 심링크 경로 그대로다."""
    root = Path(__file__).parent
    paths = (Path(module.__file__) for module in list(sys.modules.values()) if getattr(module, '__file__', None))
    return sorted(str(path.relative_to(root)) for path in paths if root in path.parents)


def remove_orphan_temporaries(directory):
    """save()가 쓰다 남긴 임시 파일 중 쓰던 프로세스가 끝난 것을 지운다. pid가 없는 옛 이름은 하루 뒤에 지운다."""
    _remove_save_temporaries(directory)
    followups = Path(directory) / 'continuation-followups'
    if followups.is_dir() and not followups.is_symlink():
        _remove_save_temporaries(followups)


def _remove_save_temporaries(directory):
    with os.scandir(directory) as entries:
        for entry in entries:
            match = SAVE_TEMPORARY.fullmatch(entry.name)
            try:
                if not match or not entry.is_file(follow_symlinks=False):
                    continue
                if match['pid']:
                    try:
                        os.kill(int(match['pid']), 0)
                        continue
                    except ProcessLookupError:
                        pass
                    except (PermissionError, OverflowError, ValueError):
                        continue
                elif time.time() - entry.stat(follow_symlinks=False).st_mtime < 86400:
                    continue
                os.unlink(entry.path)
            except FileNotFoundError:
                pass


def run_runtimes(profiles, stop, state, settings):
    recovery_saved = None
    while not stop.is_set():
        observe_plans(profiles, state)
        if not subscribed_profiles():
            stop.wait(60)
            continue
        runtime = Runtime(profiles, policy=settings.policy, server_config=settings.server_config)
        pid, started = state.get('runtime_pid'), state.get('runtime_pid_start')
        if started and (not runtime.socket.exists() or not runtime.socket.is_socket()) and process_start(pid) == started:
            now = time.monotonic()
            if recovery_saved is None or now - recovery_saved >= 30:
                state.update(status='waiting_for_socket', active=None, updated_at=time.time())
                drain_lost_runtime(state, runtime.home / STATE_FILE.name)
                save(state, runtime.home / STATE_FILE.name)
                recovery_saved = now
            stop.wait(2)
            continue
        recovery_saved = None
        runtime.workspace_handoffs = dict(state.get('workspace_handoffs', {}))
        # 첫 사용량 조회(프로필 서버 기동과 백엔드 왕복)를 공유 서버 기동과 함께 시작한다. 다크 웨이크에는 조회와
        # 그 안의 선제 토큰 갱신을 미루므로 감독 루프가 완전히 깬 뒤 조회한다.
        first_usage = None
        if system_awake(unknown=False):
            pool = ThreadPoolExecutor(max_workers=1)
            first_usage = pool.submit(collect, profiles)
            pool.shutdown(wait=False)
        try:
            # 비정상 종료 뒤 새로 띄운 서버는 로그아웃 상태다. 직전 계정으로 먼저 로그인해야 두 계정이
            # 모두 기준 이상일 때도 전환 규칙이 그 계정을 유지한다.
            previous = state.get("restore_account") or state.get('last_observed_active')
            runtime.start(restore_account=previous if previous in subscribed_profiles() else None)
            if isinstance(runtime.restore_error, str):
                state['restore_error'] = runtime.restore_error
            if isinstance(runtime.displaced_socket, str):
                state['displaced_socket'] = runtime.displaced_socket
            same_runtime = (runtime.pid, runtime.pid_start) == (state.get("runtime_pid"), state.get("runtime_pid_start"))
            if same_runtime and state.get('upgrade_status') in DRAIN_STATUSES and not state.get('drain_signal_sent'):
                state['upgrade_status'] = 'verifying_drain'
            elif not same_runtime or state.get("upgrade_status") not in DRAIN_STATUSES:
                state.pop("upgrade_status", None)
                state.pop("upgrade_target", None)
                state.pop("restore_account", None)
            if not same_runtime:
                state.pop('socket_recovery', None)
            state.update(runtime_pid=runtime.pid, runtime_pid_start=runtime.pid_start,
                         runtime_version=runtime.client.version)
            if runtime.active in subscribed_profiles():
                # 인계했거나 복원한 계정은 첫 사용량 조회를 기다리지 않고 기록해 새 터미널이 바로 붙게 한다.
                state.update(active=runtime.active, updated_at=time.time())
                save(state)
            if not monitor(runtime, profiles, stop, state, first_usage):
                return
        finally:
            runtime.close()
        state.update(status="starting", active=None, runtime_pid=None, runtime_pid_start=None, updated_at=time.time())
        save(state)


def main():
    """감독 한 번의 수명. 다시 띄워도 소용없는 설정 오류면 0으로 끝나 launchd가 다시 띄우지 않고
    (KeepAlive SuccessfulExit=false), 그 밖에는 1로 끝나 launchd가 10초 뒤 다시 띄운다."""
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (RUNTIME / "supervisor.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1
        state = recover_state(STATE_FILE)
        # 저장소 코드가 바뀌어도 실행 중인 감독은 옛 코드로 돈다. 상태 명령이 비교하고 보일 수 있게 그 코드를 남긴다.
        files = loaded_sources()
        state.update(source_files=files, source_revision=source_revision(files), switcher_version=SWITCHER_VERSION)
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} Supervisor {SWITCHER_VERSION} started", file=sys.stderr)
        try:
            settings = load_settings()
        except UsageUnavailable as error:
            state.update(status="failed", runtime_error=f'{type(error).__name__}: {error}', settings_error=str(error),
                         updated_at=time.time())
            save(state)
            return 0
        state.pop('settings_error', None)
        stop = Wakeup()
        heartbeat_path = RUNTIME / 'supervisor-heartbeat'
        def heartbeat():
            while not stop.sleep(25):
                try:
                    heartbeat_path.touch(mode=0o600)
                except OSError:
                    pass
        pulse = threading.Thread(target=heartbeat, daemon=True)
        watcher = threading.Thread(target=watch_folder, args=(RUNTIME, stop), daemon=True)
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        profiles = {}
        try:
            remove_orphan_temporaries(RUNTIME)
            if 'active' in state:
                state.setdefault('last_observed_active', state['active'])
            state.update(status="starting", active=None, pid=os.getpid(), pid_start=process_start(os.getpid()),
                         updated_at=time.time())
            save(state)
            heartbeat_path.touch(mode=0o600)
            pulse.start()
            watcher.start()
            bindings = registered_accounts(settings.subscribed_homes, RUNTIME, state)
            profiles = {name: Profile(name, home, bindings_dir=RUNTIME, account_id=bindings.get(name))
                        for name, home in settings.homes.items()}
            run_runtimes(profiles, stop, state, settings)
        except Exception as error:
            failure = f'{type(error).__name__}: {error}'
            repeated = (state.get('last_failure') == failure
                        and 0 <= time.time() - state.get('last_failure_at', 0) < FAILURE_STREAK_SECONDS)
            count = state.get('failure_count', 0) + 1 if repeated else 1
            state.update(status="failed", runtime_error=failure, last_failure=failure,
                         last_failure_at=time.time(), failure_count=count, updated_at=time.time())
            save(state)
            # launchd는 ThrottleInterval 10초 뒤 다시 띄운다. 같은 이유가 거듭되면 그 간격을 늘린다.
            stop.sleep(min(10 * 2 ** (count - 1), RESTART_LIMIT_SECONDS) - 10)
        finally:
            stop.set()
            for thread in (pulse, watcher):
                if thread.ident is not None:
                    thread.join()
            for profile in profiles.values():
                profile.close()
            if state.get("status") != "failed":
                state.update(status="stopped", updated_at=time.time())
                save(state)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
