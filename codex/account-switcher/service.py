"""Start the user-owned supervisor only when an automatic session is requested."""

from contextlib import closing
import errno
import fcntl
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import sys
import tempfile
import time

from policy import UsageUnavailable
from runtime import SOCKET, peer_process, prepare_home, process_start
from state import RUNTIME, load, lock_before, request_usage


LABEL = 'local.codex-account-switcher'


def running(state):
    updated = state.get('updated_at', 0)
    if (state.get('status') in ('stopped', 'failed') or not state.get('pid_start')
            or not isinstance(updated, (int, float))):
        return False
    if not 0 <= time.time() - updated < 120:
        try:
            stamp = (RUNTIME / 'supervisor-heartbeat').stat().st_mtime
        except OSError:
            return False
        if (not updated <= stamp <= time.time() < stamp + 120
                or time.time() - updated > 300):
            return False
    return process_start(state.get('pid')) == state['pid_start']


def service_plist():
    return Path.home() / f'Library/LaunchAgents/{LABEL}.plist'


def launchctl(*args):
    try:
        return subprocess.run(['/bin/launchctl', *args], capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired as error:
        raise UsageUnavailable(f'launchctl {args[0]} timed out') from error


def job_status(target):
    return launchctl('print', target)


def matches_runtime(connection, state):
    try:
        return peer_process(connection) == (state.get('runtime_pid'), state.get('runtime_pid_start'))
    except UsageUnavailable:
        return False


def job_pid(output):
    match = re.search(r'^\s*pid = ([1-9]\d*)\s*$', output, re.M)
    return int(match[1]) if match else None


def start_reload_watcher(pending):
    with pending.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--finish-reload', str(lock.fileno())],
                             pass_fds=(lock.fileno(),), start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as error:
            print(f'Codex service registration is pending: {error}', file=sys.stderr)


def finish_pending_reload():
    target = f'gui/{os.getuid()}/{LABEL}'
    pending = service_plist().with_suffix('.reload-pending')
    while pending.exists():
        try:
            registered = job_status(target)
            pid = job_pid(registered.stdout) if registered.returncode == 0 else None
            if pid:
                with closing(select.kqueue()) as watcher:
                    watcher.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD,
                                                   fflags=select.KQ_NOTE_EXIT)], 0, 0)
                    # Recheck the job after registering so a recycled PID cannot strand this watcher.
                    if job_pid(job_status(target).stdout) == pid:
                        watcher.control([], 1, None)
            install_service(watch=False)
        except (OSError, subprocess.TimeoutExpired, UsageUnavailable):
            pass
        if pending.exists():
            time.sleep(2)


def install_service(*, watch=True, deadline=None):
    deadline = time.monotonic() + 60 if deadline is None else deadline
    destination = service_plist()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.with_suffix('.install-lock').open('a') as lock:
        lock_before(lock, deadline)
        install_registration(destination, watch)


def publish_registration(destination, data):
    descriptor, temporary = tempfile.mkstemp(prefix=f'.{LABEL}-', dir=destination.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)


def install_registration(destination, watch):
    import plistlib  # 등록할 때만 쓴다. exec, 상태 명령, 감독 시작은 약 2.6ms를 아낀다.
    domain = f'gui/{os.getuid()}'
    target = f'{domain}/{LABEL}'
    # Cellar의 패치 버전 경로는 Homebrew 업데이트로 사라질 수 있다.
    python = Path(f'/opt/homebrew/opt/python@{sys.version_info.major}.{sys.version_info.minor}'
                  f'/bin/python{sys.version_info.major}.{sys.version_info.minor}')
    if not python.is_file():
        python = Path(sys.executable)
    configuration = {
        'Label': LABEL,
        'ProgramArguments': [str(python), str(Path(__file__).with_name('supervisor.py').resolve())],
        # 감독은 다시 띄워도 소용없는 설정 오류에서만 0으로 끝나고 그때는 다시 띄우지 않는다.
        'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 10,
        'AbandonProcessGroup': True, 'ProcessType': 'Background',
        'EnvironmentVariables': {'PATH': '/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
        'StandardOutPath': '/dev/null', 'StandardErrorPath': str(RUNTIME / 'supervisor.log'),
    }
    pending = destination.with_suffix('.reload-pending')
    registered = job_status(target)
    already_loaded = replace_loaded = False
    original = destination.read_bytes() if destination.exists() else None
    if registered.returncode == 0:
        try:
            saved = plistlib.loads(original or b'')
        except (FileNotFoundError, ValueError, plistlib.InvalidFileException):
            saved = {}
        output = registered.stdout if isinstance(registered.stdout, str) else ''
        match = re.search(r'^\s*arguments = \{\n(.*?)^\s*\}', output, re.M | re.S)
        arguments = [line.strip() for line in match[1].splitlines() if line.strip()] if match else saved.get('ProgramArguments')
        already_loaded = arguments == configuration['ProgramArguments'] and all(
            Path(path).is_file() for path in arguments)
        properties = re.search(r'^\s*properties = (.+)$', output, re.M)
        # launchctl print는 KeepAlive {SuccessfulExit: false}를 properties가 아니라 semaphores의
        # 「successful exit => 0」으로 보인다(macOS 26.5).
        restarts = re.search(r'^\s*successful exit => 0\s*$', output, re.M)
        stale = saved != configuration or pending.exists() or properties is not None and not restarts
        inactive = re.search(r'^\s*state = (?:not running|exited|waiting|spawn scheduled)\s*$', output, re.M)
        if already_loaded and not stale:
            if inactive and not job_pid(output):
                # 설정 오류로 스스로 멈춘 감독은 launchd가 다시 띄우지 않으므로 이 실행이 띄운다.
                result = launchctl('kickstart', target)
                if result.returncode:
                    raise UsageUnavailable(f'Could not start the stopped supervisor: status={result.returncode}')
            return
        if already_loaded and (not inactive or job_pid(output)):
            # Reload only once launchd reports that the existing supervisor has exited.
            if not pending.exists():
                pending.touch(mode=0o600)
            if watch and job_pid(output):
                start_reload_watcher(pending)
            if saved == configuration:
                return
        else:
            already_loaded = False
            replace_loaded = True
            if not saved:
                raise UsageUnavailable('Previous supervisor registration is unavailable for rollback')
    publish_registration(destination, plistlib.dumps(configuration))
    if already_loaded:
        return
    removed = False
    try:
        if replace_loaded:
            result = launchctl('bootout', target)
            if result.returncode:
                raise UsageUnavailable("Could not replace the obsolete supervisor registration")
            removed = True
        result = launchctl('bootstrap', domain, str(destination))
        if result.returncode and job_status(target).returncode:
            raise UsageUnavailable(f'Automatic supervisor registration failed: status={result.returncode}')
    except (OSError, subprocess.SubprocessError, UsageUnavailable):
        if original is not None:
            publish_registration(destination, original)
            if removed and job_status(target).returncode:
                rollback = launchctl('bootstrap', domain, str(destination))
                if rollback.returncode and job_status(target).returncode:
                    raise UsageUnavailable('Previous service file restored; supervisor bootstrap failed')
        raise
    pending.unlink(missing_ok=True)


def ensure(settings):
    """감독이 로그인한 공유 서버를 쓸 수 있을 때의 상태. 이미 준비돼 있으면 launchctl과 공유 홈 준비 없이 돌려준다."""
    state = load()
    if serving(state):
        return state
    started_at = time.time()
    deadline = time.monotonic() + 60
    prepare_home(config=settings.server_config)
    install_service(deadline=deadline)
    requested = False
    while time.monotonic() < deadline:
        state = load()
        if serving(state):
            return state
        if state.get("status") == "failed" and state.get("updated_at", 0) >= started_at:
            raise UsageUnavailable(f"Automatic account service could not start ({unready_reason(state)})")
        if not requested and not state.get('active') and running(state):
            # 첫 조회가 실패해 로그인 전인 서버는 다음 정기 조회(최대 60초)를 기다리지 않고 바로 다시 조회하게 한다.
            request_usage(RUNTIME, state, deadline)
            requested = True
        time.sleep(0.2)
    raise UsageUnavailable(f"Automatic account service is not ready ({unready_reason(state)}); saved logins are unchanged")


def serving(state):
    """감독이 공유 서버를 로그인한 채 돌리고 소켓의 상대가 그 서버인지."""
    if not (state.get("active") and state.get("upgrade_status") not in ("draining", "drain_timeout", "verifying_drain")
            and SOCKET.exists() and running(state)):
        return False
    try:
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(.3)
            probe.connect(str(SOCKET))
            return matches_runtime(probe, state)
    except OSError as error:
        if not isinstance(error, TimeoutError) and error.errno not in (errno.ECONNREFUSED, errno.ENOENT, errno.ENOTSOCK):
            raise
        return False


def unready_reason(state):
    """준비되지 않은 감독의 상태, 마지막 실패나 설정 오류, 계정별 조회 실패를 한 줄로."""
    failure = state.get('settings_error') or state.get('last_failure')
    return '; '.join([f"status {state.get('status', 'not started')}", *([failure] if failure else []),
                      *(f'{name}: {error}' for name, error in state.get('errors', {}).items())])


if __name__ == '__main__' and len(sys.argv) == 3 and sys.argv[1] == '--finish-reload':
    # The inherited flock keeps this the only watcher through exec and until exit.
    with os.fdopen(int(sys.argv[2]), 'a'):
        finish_pending_reload()
