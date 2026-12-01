"""Start the user-owned supervisor only when an automatic session is requested."""

from contextlib import closing
import errno
import fcntl
import os
from pathlib import Path
import plistlib
import re
import select
import socket
import subprocess
import sys
import tempfile
import time

from policy import UsageUnavailable
from runtime import SOCKET, drain_shared_server, peer_process, prepare_home, process_start
from state import RUNTIME, STATE_FILE, file_identity, load, lock_before, wait_for_save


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
    domain = f'gui/{os.getuid()}'
    target = f'{domain}/{LABEL}'
    original = destination.read_bytes() if destination.exists() else None
    try:
        saved = plistlib.loads(original or b'')
    except (ValueError, plistlib.InvalidFileException):
        saved = {}
    # 처음 등록할 때 고른 인터프리터를 계속 쓴다. 가상환경이나 다른 PATH의 python으로 실행기를
    # 불러도 감독을 다시 등록하지 않는다. Cellar의 패치 버전 경로는 Homebrew 업데이트로 사라질 수 있다.
    previous = saved.get('ProgramArguments')
    python = Path(previous[0]) if isinstance(previous, list) and previous else None
    if python is None or not python.is_file():
        python = Path(f'/opt/homebrew/opt/python@{sys.version_info.major}.{sys.version_info.minor}'
                      f'/bin/python{sys.version_info.major}.{sys.version_info.minor}')
    if not python.is_file():
        python = Path(sys.executable)
    configuration = {
        'Label': LABEL,
        'ProgramArguments': [str(python), str(Path(__file__).with_name('supervisor.py').resolve())],
        'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 10,
        'AbandonProcessGroup': True, 'ProcessType': 'Background',
        'EnvironmentVariables': {'PATH': '/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
        'StandardOutPath': '/dev/null', 'StandardErrorPath': '/dev/null',
    }
    pending = destination.with_suffix('.reload-pending')
    registered = job_status(target)
    replace_loaded = False
    if registered.returncode == 0:
        output = registered.stdout if isinstance(registered.stdout, str) else ''
        match = re.search(r'^\s*arguments = \{\n(.*?)^\s*\}', output, re.M | re.S)
        arguments = [line.strip() for line in match[1].splitlines() if line.strip()] if match else saved.get('ProgramArguments')
        already_loaded = arguments == configuration['ProgramArguments'] and all(
            Path(path).is_file() for path in arguments)
        properties = re.search(r'^\s*properties = (.+)$', output, re.M)
        stale = (saved != configuration or pending.exists() or properties is not None
                 and 'keepalive' not in properties[1].lower().split(' | '))
        if already_loaded and not stale:
            return
        inactive = re.search(r'^\s*state = (?:not running|exited|waiting|spawn scheduled)\s*$', output, re.M)
        if not inactive or job_pid(output):
            # Reload only once launchd reports that the existing supervisor has exited.
            if not pending.exists():
                pending.touch(mode=0o600)
            if watch and job_pid(output):
                start_reload_watcher(pending)
            if saved != configuration:
                publish_registration(destination, plistlib.dumps(configuration))
            return
        replace_loaded = True
        if not saved:
            raise UsageUnavailable('Previous supervisor registration is unavailable for rollback')
    publish_registration(destination, plistlib.dumps(configuration))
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


def stop_service():
    """감독을 내리고 공유 서버를 drain하며 다음 로그인 때 다시 뜨지 않게 등록을 지운다."""
    target = f'gui/{os.getuid()}/{LABEL}'
    registration = service_plist()
    registration.with_suffix('.reload-pending').unlink(missing_ok=True)
    if job_status(target).returncode == 0:
        result = launchctl('bootout', target)
        if result.returncode:
            raise UsageUnavailable(f'Could not stop the automatic supervisor: status={result.returncode}')
    registration.unlink(missing_ok=True)
    return drain_shared_server()


def ensure(settings):
    started_at = time.time()
    deadline = time.monotonic() + 60
    prepare_home(config=settings.server_config)
    install_service(deadline=deadline)
    while time.monotonic() < deadline:
        seen = file_identity(STATE_FILE)
        state = load()
        if state.get("active") and state.get("upgrade_status") not in ("draining", "drain_timeout", "verifying_drain") and SOCKET.exists() and running(state):
            try:
                with socket.socket(socket.AF_UNIX) as probe:
                    probe.settimeout(.3)
                    probe.connect(str(SOCKET))
                    if matches_runtime(probe, state):
                        return state
            except OSError as error:
                if not isinstance(error, TimeoutError) and error.errno not in (
                        errno.ECONNREFUSED, errno.ENOENT, errno.ENOTSOCK):
                    raise
        if state.get("status") == "failed" and state.get("updated_at", 0) >= started_at:
            raise UsageUnavailable("Automatic account service could not start")
        wait_for_save(STATE_FILE, seen, 1)
    raise UsageUnavailable("Automatic account service is not ready; saved logins are unchanged")


if __name__ == '__main__' and len(sys.argv) == 3 and sys.argv[1] == '--finish-reload':
    # The inherited flock keeps this the only watcher through exec and until exit.
    with os.fdopen(int(sys.argv[2]), 'a'):
        finish_pending_reload()
