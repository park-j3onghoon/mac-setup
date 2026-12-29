"""Start the user-owned supervisor only when an automatic session is requested."""

from contextlib import closing, contextmanager
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import sys
import tempfile
import time

from policy import UsageUnavailable, subscribed_profiles
from runtime import SOCKET, drain_shared_server, peer_process, prepare_home, process_start
from base import request_usage
from state import RUNTIME, STATE_FILE, file_identity, load, lock_before, wait_for_save


LABEL = 'local.codex-account-switcher'
# 다시 등록이 계속 거부되면 간격을 2초에서 30분까지 늘려 이만큼 시도하고 감시를 끝낸다. 대기 표시는 남아
# 다음 codex 실행이 다시 시도한다.
RELOAD_ATTEMPTS = 12
RELOAD_RETRY_LIMIT = 1800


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


def source_revision(files):
    """이 전환기 폴더 안 파일들(폴더 기준 상대 경로)의 내용 해시. 없어진 파일도 해시를 바꾼다."""
    digest = hashlib.sha256()
    for name in files:
        try:
            stream = (Path(__file__).parent / name).open('rb')
        except FileNotFoundError:
            digest.update(name.encode() + b'\x007\x00missing')
            continue
        with stream:
            digest.update(f'{name}\0{os.fstat(stream.fileno()).st_size}\0'.encode())
            while chunk := stream.read(128 << 10):
                digest.update(chunk)
    return digest.hexdigest()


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
    failures = 0
    while pending.exists():
        try:
            registered = job_status(target)
            pid = job_pid(registered.stdout) if registered.returncode == 0 else None
            if pid:
                with pending.open('rb') as marker, closing(select.kqueue()) as watcher:
                    watcher.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD,
                                                   fflags=select.KQ_NOTE_EXIT),
                                     select.kevent(marker, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD,
                                                  fflags=select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME)], 0, 0)
                    # Recheck the job after registering so a recycled PID cannot strand this watcher.
                    if job_pid(job_status(target).stdout) == pid:
                        if not os.fstat(marker.fileno()).st_nlink:
                            return
                        if any(event.filter == select.KQ_FILTER_VNODE for event in watcher.control([], 1, None)):
                            return
            with registration_lock(time.monotonic() + 60) as destination:
                # 감독이 끝나기를 기다리는 동안 정지 명령(stop_service)이 대기 표시를 지웠으면 다시 등록하지 않는다.
                if not pending.exists():
                    return
                if pid and job_pid(job_status(target).stdout) not in (None, pid):
                    # launchd가 끝난 감독을 옛 구성으로 곧바로 다시 띄웠다. 그 감독을 또 기다리지 않고 지금 다시 등록한다.
                    launchctl('bootout', target)
                install_registration(destination, False)
        except (OSError, subprocess.TimeoutExpired, UsageUnavailable) as error:
            failures += 1
            try:
                with pending.open('r+') as record:
                    record.write(f'{type(error).__name__}: {error}\n')
                    record.truncate()
            except FileNotFoundError:
                return
            if failures >= RELOAD_ATTEMPTS:
                return
        if pending.exists():
            time.sleep(min(2 * 2 ** max(failures - 1, 0), RELOAD_RETRY_LIMIT))


def install_service(*, watch=True, deadline=None):
    with registration_lock(time.monotonic() + 60 if deadline is None else deadline) as destination:
        install_registration(destination, watch)


@contextmanager
def registration_lock(deadline):
    """감독 등록(plist와 launchd 작업)을 바꾸는 쪽(실행기의 등록, 재등록 감시, 정지 명령)이 한 번에 하나만 돌게 한다."""
    destination = service_plist()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.with_suffix('.install-lock').open('a') as lock:
        lock_before(lock, deadline)
        yield destination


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
    import plistlib  # 등록할 때만 불러 exec, 상태 명령, 감독 시작이 그 비용을 내지 않는다.
    from xml.parsers.expat import ExpatError
    domain = f'gui/{os.getuid()}'
    target = f'{domain}/{LABEL}'
    original = destination.read_bytes() if destination.exists() else None
    try:
        saved = plistlib.loads(original or b'')
    except (ValueError, plistlib.InvalidFileException, ExpatError):
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    # 처음 등록할 때 고른 인터프리터와 감독 파일을 그 파일이 있는 동안 계속 쓴다. 가상환경이나 다른 PATH의
    # python, 다른 체크아웃(작업 트리)의 실행기로 불러도 감독을 다시 등록하지 않는다. Cellar의 패치 버전 경로는
    # Homebrew 업데이트로 사라질 수 있다.
    previous = saved.get('ProgramArguments')
    if not (isinstance(previous, list) and len(previous) == 2 and all(isinstance(arg, str) for arg in previous)):
        previous = [None, None]
    python = Path(previous[0]) if previous[0] else None
    if python is None or not python.is_file():
        python = Path(f'/opt/homebrew/opt/python@{sys.version_info.major}.{sys.version_info.minor}'
                      f'/bin/python{sys.version_info.major}.{sys.version_info.minor}')
    if not python.is_file():
        python = Path(sys.executable)
    supervisor = Path(previous[1]) if previous[1] else None
    if supervisor is None or not supervisor.is_file():
        supervisor = Path(__file__).with_name('supervisor.py').resolve()
    configuration = {
        'Label': LABEL,
        'ProgramArguments': [str(python), str(supervisor)],
        # 감독은 다시 띄워도 소용없는 설정 오류에서만 0으로 끝나고 그때는 다시 띄우지 않는다.
        'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 10,
        'AbandonProcessGroup': True, 'ProcessType': 'Background',
        'EnvironmentVariables': {'PATH': '/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
        'StandardOutPath': '/dev/null', 'StandardErrorPath': str(RUNTIME / 'supervisor.log'),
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
                    raise UsageUnavailable(f'Could not start the stopped supervisor: {refusal(result)}')
            return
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
    if saved != configuration:
        publish_registration(destination, plistlib.dumps(configuration))
    removed = False
    try:
        if replace_loaded:
            result = launchctl('bootout', target)
            if result.returncode:
                raise UsageUnavailable(f"Could not replace the obsolete supervisor registration: {refusal(result)}")
            removed = True
        result = launchctl('bootstrap', domain, str(destination))
        if result.returncode and job_status(target).returncode:
            raise UsageUnavailable(f'Automatic supervisor registration failed: {refusal(result)}')
    except (OSError, subprocess.SubprocessError, UsageUnavailable):
        if original is None:
            destination.unlink(missing_ok=True)
        else:
            if saved != configuration:
                publish_registration(destination, original)
            if removed and job_status(target).returncode:
                rollback = launchctl('bootstrap', domain, str(destination))
                if rollback.returncode and job_status(target).returncode:
                    raise UsageUnavailable('Previous service file restored; supervisor bootstrap failed')
        raise
    pending.unlink(missing_ok=True)


def refusal(result):
    """launchctl이 거부한 이유: 종료 코드와 그 오류 출력, launchd가 이 작업을 꺼 뒀으면 켜는 곳."""
    error = result.stderr.strip() if isinstance(result.stderr, str) else ''
    reason = f'status={result.returncode} {error}'.rstrip()
    try:
        disabled = launchctl('print-disabled', f'gui/{os.getuid()}').stdout
    except (OSError, UsageUnavailable):
        return reason
    if isinstance(disabled, str) and re.search(rf'^\s*"{re.escape(LABEL)}" => (?:disabled|true)\s*$', disabled, re.M):
        reason += '; launchd has it disabled: allow it in System Settings > General > Login Items'
    return reason


def stop_service():
    """감독을 내리고 공유 서버를 drain하며 다음 로그인 때 다시 뜨지 않게 등록을 지운다."""
    target = f'gui/{os.getuid()}/{LABEL}'
    with registration_lock(time.monotonic() + 60) as registration:
        registration.with_suffix('.reload-pending').unlink(missing_ok=True)
        if job_status(target).returncode == 0:
            result = launchctl('bootout', target)
            if result.returncode:
                raise UsageUnavailable(f'Could not stop the automatic supervisor: status={result.returncode}')
        registration.unlink(missing_ok=True)
        return drain_shared_server()


def ensure(settings):
    """감독이 로그인한 공유 서버를 쓸 수 있을 때의 상태. 이미 준비돼 있고 저장소와 같은 코드로 돌면 launchctl과
    공유 홈 준비 없이 돌려준다. 코드가 바뀌었으면 등록(plist)도 바뀌었을 수 있어 등록을 확인한다."""
    state = load()
    if serving(state) and state.get('source_revision') == source_revision(state.get('source_files', [])):
        return state
    started_at = time.time()
    deadline = time.monotonic() + 60
    prepare_home(config=settings.server_config)
    install_service(deadline=deadline)
    requested = False
    while time.monotonic() < deadline:
        seen = file_identity(STATE_FILE)
        state = load()
        if serving(state):
            return state
        if state.get("status") == "failed" and state.get("updated_at", 0) >= started_at:
            raise UsageUnavailable(f"Automatic account service could not start ({unready_reason(state)})")
        if not requested and not state.get('active') and running(state):
            # 첫 조회가 실패해 로그인 전인 서버는 다음 정기 조회(최대 60초)를 기다리지 않고 바로 다시 조회하게 한다.
            request_usage(RUNTIME, state.get('usage_request_at', 0), deadline)
            requested = True
        wait_for_save(STATE_FILE, seen, 1)
    raise UsageUnavailable(f"Automatic account service is not ready ({unready_reason(state)}); saved logins are unchanged")


def serving(state):
    """감독이 공유 서버를 로그인한 채 돌리고 소켓의 상대가 그 서버인지."""
    if not (state.get("active") in subscribed_profiles()
            and state.get("upgrade_status") not in ("draining", "drain_timeout", "verifying_drain")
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
    """준비되지 않은 감독의 상태, 실패했으면 그 이유, 전원 상태를 몰라 조회를 미루는 이유, 공유 서버 계정을 읽지 못한
    이유, 계정별 조회 실패를 한 줄로."""
    failure = (state.get('settings_error') or state.get('last_failure')) if state.get('status') == 'failed' else None
    reasons = [failure, state.get('power_state_error'), state.get('account_error')]
    return '; '.join([f"status {state.get('status', 'not started')}", *(reason for reason in reasons if reason),
                      *(f'{name}: {error}' for name, error in state.get('errors', {}).items())])


if __name__ == '__main__' and len(sys.argv) == 3 and sys.argv[1] == '--finish-reload':
    # The inherited flock keeps this the only watcher through exec and until exit.
    with os.fdopen(int(sys.argv[2]), 'a'):
        finish_pending_reload()
