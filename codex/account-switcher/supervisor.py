#!/usr/bin/env python3
"""Monitor saved plan limits and switch idle automatic Codex sessions."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import os
import signal
import subprocess
import threading
import time

from switchcore.policy import StrictPriorityPolicy
from policy import UsageUnavailable, choose, is_available
from profiles import Profile, RegistrationMismatch, load_settings, registered_accounts
from runtime import Runtime, missing_link_targets, server_package_cache
from service import process_start
from state import (DRAIN_REPORT, RUNTIME, STATE_FILE, changed_file, known_windows, load, poll_delay,
                   preference, record, save, usage_history)


DRAIN_STATUSES = ("draining", "drain_timeout")
IMMEDIATE_REQUEST_SECONDS = 120


def collect(profiles):
    snapshots, errors = {}, {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {name: pool.submit(profile.usage) for name, profile in profiles.items()}
        for name, future in futures.items():
            try:
                snapshots[name] = future.result()
            except Exception as error:
                errors[name] = type(error).__name__
    identities = [profile.account_id for profile in profiles.values() if profile.account_id is not None]
    if len(identities) != len(set(identities)):
        return {}, {name: 'DuplicateWorkspace' for name in profiles}
    return snapshots, errors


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


def monitor(runtime, profiles, stop, state, first_usage=None):
    """first_usage는 공유 서버를 띄우는 동안 미리 시작한 첫 collect(profiles) 결과다."""
    policy = runtime.policy

    def usable(account):
        return is_available(account, policy, time.time())

    def observe_runtime_account():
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
        except Exception as error:
            state["account_error"] = type(error).__name__

    state.setdefault("preferred", "company")
    next_poll = 0
    next_account_check = 0
    next_release = 0
    next_upgrade = 0
    next_interrupt = 0
    drain_deadline = None
    retry_switch_at = 0
    idle_retry_delay = 2
    desired = None
    check_limited = False
    saved_content = None
    saved_at = 0
    previous_wall = 0
    retry_registration = {}
    next_limit_check = 0
    while not stop.is_set():
        if not runtime.running():
            if state.get("upgrade_status") in DRAIN_STATUSES or state.get('socket_recovery'):
                return True
            raise UsageUnavailable("Automatic runtime exited")
        now = time.time()
        if runtime.recover_missing_socket() is True:
            state.update(socket_recovery=True, restore_account=runtime.active, active=None,
                         status='waiting_for_socket', updated_at=now)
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
        report = changed_file(DRAIN_REPORT)
        if (state.get("upgrade_status") not in DRAIN_STATUSES and runtime.pid and runtime.pid_start
                and isinstance(report.get('observed_at'), (float, int))
                and (report.get('pid'), report.get('pid_start')) == (runtime.pid, runtime.pid_start)):
            # 감독 밖에서 보낸 SIGHUP도 Codex의 같은 drain이라 이 서버가 종료돼야 터미널이 새 턴을 보낼 수 있다.
            state.update(upgrade_status='draining', drain_signal_sent=True, drain_started_at=report['observed_at'])
        if state.get("runtime_version") and state.get("upgrade_status") not in DRAIN_STATUSES and now >= next_upgrade:
            try:
                check_upgrade(runtime, state)
                state.pop("upgrade_error", None)
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
                state["upgrade_error"] = type(error).__name__
                state['upgrade_checked_at'] = now
            next_upgrade = time.time() + (2 if runtime.upgrade_inspection else 15)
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
            next_interrupt = now + 15
            try:
                interrupted = runtime.interrupt_running_turns()
            except Exception as error:
                state['upgrade_error'] = type(error).__name__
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
        requested = preference()
        manual = changed_file(RUNTIME / 'usage-request.json').get('requested_at', 0)
        if manual > state.get('usage_request_at', 0):
            next_poll, first_usage = 0, None
        legacy = changed_file(RUNTIME / 'profile-registration.json')
        for name, profile in profiles.items():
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
            next_poll, first_usage = 0, None
        if requested and requested.get("requested_at") != state.get("preference_at"):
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
                complete = runtime.release_subscriptions()
                state.pop("release_error", None)
            except Exception as error:
                state["release_error"] = type(error).__name__
                complete = not (runtime.release_ids or runtime.release_cursor or runtime.release_retries)
            next_release = time.time() + (2 if complete is False else 60)
        if now >= next_limit_check and runtime.take_limit_failure() is True:
            next_poll, first_usage = 0, None
            next_limit_check = now + 15
        if now >= next_poll:
            previous_desired = desired
            fresh, errors = first_usage.result() if first_usage is not None else collect(profiles)
            first_usage = None
            state["errors"] = errors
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
            if manual > state.get('usage_request_at', 0):
                state['usage_request_at'] = manual
                state['updated_at'] = time.time()
                save(state)
            try:
                desired = choose({name: value["used_percent"] for name, value in fresh.items()},
                                 preferred=state["preferred"], policy=policy)
            except UsageUnavailable:
                desired = None
            observe_runtime_account()
            next_account_check = time.time() + 60
            if isinstance(runtime.restore_error, str) and runtime.active is None and 'account_error' not in state:
                for name in (state['preferred'], *profiles):
                    if name in fresh and usable(fresh[name]):
                        desired = name
                        break
            runtime.initial_threshold_account = None
            if len(fresh) == 2 and not any(usable(v) for v in fresh.values()):
                desired = runtime.active
                if desired is None and isinstance(policy, StrictPriorityPolicy):
                    desired = next((name for name in (state['preferred'], *profiles)
                                    if fresh[name]['used_percent'] < 100), None)
                    runtime.initial_threshold_account = desired
            if state['preferred'] in fresh and not usable(fresh[state['preferred']]):
                state.pop('preference_immediate', None)
            if desired != previous_desired:
                retry_switch_at, idle_retry_delay = 0, 2
            # 서버 계정을 모르는 동안(account_error, 등록 밖 workspace)은 전환할 계정의 사용률로 간격을 정한다.
            next_poll = time.time() + poll_delay(fresh, runtime.active or desired, history=state.get('accounts', {}),
                                                 policy=policy)
            state["next_check_at"] = next_poll
            runtime.quota_periods = {name: max((window.get('last_reset_confirmed_at', 0)
                                      for window in known_windows(value)), default=0)
                                     for name, value in state['accounts'].items()}
            check_limited = True
        elif 'account_error' in state and (now >= next_account_check or runtime.must_observe_account is True):
            # 계정을 바로잡으면 다음 사용량 조회를 기다리지 않도록 계정만 짧게 다시 확인한다.
            observe_runtime_account()
            next_account_check = time.time() + 60
        state["desired"] = desired
        if (desired is not None and time.time() >= retry_switch_at
                and "account_error" not in state):
            try:
                old = runtime.active
                changed = runtime.select(desired, force=state.get('preference_immediate', False)
                                         and desired == state["preferred"]
                                         and 0 <= time.time() - state['preference_at'] <= IMMEDIATE_REQUEST_SECONDS)
                if changed and runtime.active == state['preferred']:
                    state.pop('preference_immediate', None)
                if changed and old != runtime.active:
                    if isinstance(runtime.workspace_handoffs, dict):
                        runtime.workspace_handoffs.clear()
                        state.pop('workspace_handoffs', None)
                    runtime.restore_error = None
                    state.pop('restore_error', None)
                    next_poll = time.time() + poll_delay(state['accounts'], runtime.active, policy=policy)
                    state['next_check_at'] = next_poll
                    state['last_observed_active'] = runtime.active
                    state["last_switch_at"] = time.time()
                    state["switch_count"] = state.get("switch_count", 0) + 1
                if changed and check_limited and usable(state["accounts"][runtime.active]):
                    check_limited = runtime.continue_limited() is False
                state["status"] = "ready" if changed else "waiting_for_idle"
                if changed:
                    retry_switch_at, idle_retry_delay = 0, 2
                else:
                    retry_switch_at = time.time() + idle_retry_delay
                    idle_retry_delay = (2 if runtime.idle_pending is True
                                        else min(idle_retry_delay * 2, 30))
                state.pop("runtime_error", None)
            except Exception as error:
                state["status"] = "degraded"
                state["runtime_error"] = type(error).__name__
                retry_switch_at = time.time() + 60
        elif desired is None or 'account_error' in state:
            state["status"] = "degraded"
        state['active'] = runtime.active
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
        if content != saved_content or time.time() - saved_at >= 30:
            state['updated_at'] = time.time()
            save(state)
            saved_content, saved_at = content, state['updated_at']
        stop.wait(2)


def run_runtimes(profiles, stop, state, settings):
    while not stop.is_set():
        runtime = Runtime(profiles, policy=settings.policy, server_config=settings.server_config)
        pid, started = state.get('runtime_pid'), state.get('runtime_pid_start')
        if started and not runtime.socket.exists() and process_start(pid) == started:
            state.update(status='waiting_for_socket', active=None, updated_at=time.time())
            save(state, runtime.home / STATE_FILE.name)
            stop.wait(2)
            continue
        runtime.workspace_handoffs = dict(state.get('workspace_handoffs', {}))
        # 첫 사용량 조회(프로필 서버 기동과 백엔드 왕복)를 공유 서버 기동과 함께 시작한다.
        pool = ThreadPoolExecutor(max_workers=1)
        first_usage = pool.submit(collect, profiles)
        pool.shutdown(wait=False)
        try:
            runtime.start(restore_account=state.get("restore_account"))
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
            if isinstance(runtime.active, str):
                # 인계했거나 복원한 계정은 첫 사용량 조회를 기다리지 않고 기록해, 새 터미널이 바로 붙게 한다.
                state.update(active=runtime.active, updated_at=time.time())
                save(state)
            if not monitor(runtime, profiles, stop, state, first_usage):
                return
        finally:
            runtime.close()
        state.update(status="starting", active=None, runtime_pid=None, runtime_pid_start=None, updated_at=time.time())
        save(state)


def main():
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (RUNTIME / "supervisor.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            settings = load_settings()
        except UsageUnavailable as error:
            # launchd discards this process's output, so the status file carries the reason.
            state = load()
            state.update(status="failed", runtime_error=type(error).__name__, settings_error=str(error),
                         updated_at=time.time())
            save(state)
            return
        for prefix in (f'.{STATE_FILE.name}-', '.continuation-receipts.json-', '.usage-request.json-',
                       '.profile-registration.json-', '.profile-registration-company.json-',
                       '.profile-registration-personal.json-', '.continuation-followups.json-', '.usage-',
                       f'.{DRAIN_REPORT.name}-'):
            for orphan in STATE_FILE.parent.glob(prefix + '*'):
                try:
                    if not orphan.is_file() or orphan.is_symlink():
                        continue
                    pid, _, _ = orphan.name[len(prefix):].partition('-')
                    if pid.isdecimal():
                        try:
                            os.kill(int(pid), 0)
                            continue
                        except ProcessLookupError:
                            pass
                        except PermissionError:
                            continue
                    elif prefix not in (f'.{STATE_FILE.name}-', '.continuation-receipts.json-') and time.time() - orphan.stat().st_mtime < 86400:
                        continue
                    orphan.unlink(missing_ok=True)
                except FileNotFoundError:
                    pass
        state = load()
        if 'active' in state:
            state.setdefault('last_observed_active', state['active'])
        state.update(status="starting", active=None, pid=os.getpid(),
                     pid_start=process_start(os.getpid()), updated_at=time.time())
        save(state)
        stop = threading.Event()
        heartbeat_path = RUNTIME / 'supervisor-heartbeat'
        heartbeat_path.touch(mode=0o600)
        def heartbeat():
            while not stop.wait(25):
                try:
                    heartbeat_path.touch(mode=0o600)
                except OSError:
                    pass
        pulse = threading.Thread(target=heartbeat, daemon=True)
        pulse.start()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        profiles = {}
        try:
            bindings = registered_accounts(settings.homes, RUNTIME, state)
            profiles = {name: Profile(name, home, bindings_dir=RUNTIME, account_id=bindings.get(name))
                        for name, home in settings.homes.items()}
            run_runtimes(profiles, stop, state, settings)
        except Exception as error:
            state.update(status="failed", runtime_error=type(error).__name__, updated_at=time.time())
            save(state)
        finally:
            stop.set()
            pulse.join()
            for profile in profiles.values():
                profile.close()
            if state.get("status") != "failed":
                state.update(status="stopped", updated_at=time.time())
                save(state)


if __name__ == "__main__":
    main()
