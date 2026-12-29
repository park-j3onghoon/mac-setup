"""감독, 실행기, 유휴 중계기가 함께 쓰는 바닥: 고정 위치, 오류, 원자적 저장, 전환 표시, 프로세스 확인.

중계기는 자동 터미널마다 새 Python으로 뜨고 실행기는 codex를 부를 때마다 뜨므로 이 모듈은 표준 라이브러리만
import한다(12-01 점검 P-082, P-071).
"""

import fcntl
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import socket
import struct
import sys
import time


BINARY = Path("/opt/homebrew/bin/codex")
RUNTIME = Path.home() / ".codex-auto"
STATE_FILE = RUNTIME / "account-switcher.json"
DRAIN_REPORT = RUNTIME / "runtime-draining.json"
# 감독이 공유 서버의 계정을 바꾸는 동안 그 서버의 중계기가 터미널의 새 모델 호출을 붙잡게 하는 표시 파일.
# 공유 소켓과 같은 폴더에 두고 {"pid": 쓴 감독, "expires_at": 만료 시각(epoch 초)}을 담는다.
SWITCH_GATE = "switch-gate.json"
# 전환 하나가 터미널의 새 모델 호출을 붙잡는 가장 긴 시간(초). 전환은 보통 1초 안에 끝나고 감독이 표시를 지우면
# 바로 풀린다. 이 값은 감독이 답 없는 서버를 기다리는 전환 전체를 덮는다: 전환과 되돌리기의 유휴 재확인 각 10초,
# 로그인과 사용량·계정 확인 각 30초, 실패하면 되돌리기의 계정 읽기 세 번과 로그인 각 30초, 이전 계정 토큰(다른 조회가
# 쥔 잠금 최대 40초와 갱신 8초)까지 약 278초다(12-07 계산).
SWITCH_HOLD_SECONDS = 300
# macOS sys/sysctl.h: CTL_KERN, KERN_PROC, KERN_PROC_PID. struct kinfo_proc는 648바이트이고 첫 필드가
# p_starttime(struct timeval)이다.
KERN_PROC_PID = (1, 14, 1)
# 자동 세션 터미널은 `codex --remote unix://<공유 서버나 중계기 주소>`로 붙는다(account_launch.launch_automatic).
REMOTE_ENDPOINT = re.compile(r'\s--remote[= ]unix://(\S+)')


class UsageUnavailable(ValueError):
    pass


def missing_responses_auth(turn):
    error = turn.get('error') or {}
    if error.get('codexErrorInfo') != {'httpConnectionFailed': {'httpStatusCode': 401}}:
        return False
    message = error.get('message') or ''
    detail = ('unexpected status 401 Unauthorized: Missing bearer or basic authentication in header, '
              'url: https://api.openai.com/v1/responses')
    return message == detail or message.startswith(detail + ',')


def needs_account_check(turn):
    return (turn.get('status') == 'failed' and
            ((turn.get('error') or {}).get('codexErrorInfo') == 'usageLimitExceeded' or missing_responses_auth(turn)))


def save(value, path=STATE_FILE, *, durable=False):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 감독은 끝난 프로세스가 이 이름(.<대상>-<pid>-<임의 문자>)으로 남긴 임시 파일을 지운다(supervisor.SAVE_TEMPORARY).
    # tempfile.mkstemp와 같게 연다. tempfile은 중계기가 쓰지 않는 모듈을 함께 불러온다(idle.start_proxy).
    temporary = path.parent / f".{path.name}-{os.getpid()}-{os.urandom(8).hex()}"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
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


# Several terminals that hit the limit at once ask once: a request the supervisor has not answered for this
# long is reused (2026-12-01: many automatic sessions stopped at the same limit).
USAGE_REQUEST_COALESCE_SECONDS = 15


def usage_timestamp(value):
    if type(value) in (int, float) and 0 <= value < sys.float_info.max:
        return value
    return 0


def request_usage(directory, acknowledged=0, deadline=None, *, coalesce=False):
    """Ask the supervisor for an immediate usage lookup; the request time, always later than an earlier
    request and than acknowledged (its state's usage_request_at). deadline (time.monotonic) bounds the
    wait for the lock. With coalesce, an unanswered request from the last USAGE_REQUEST_COALESCE_SECONDS is
    reused, and acknowledged comes from the supervisor's state file."""
    directory = Path(directory)
    path = directory / 'usage-request.json'
    with (directory / 'usage-request.lock').open('a') as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if deadline is None else fcntl.LOCK_NB))
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise UsageUnavailable('Timed out waiting for the local switcher lock') from None
                time.sleep(min(.05, remaining))
        if coalesce:
            acknowledged = read_record(directory / STATE_FILE.name).get('usage_request_at', 0)
        acknowledged = usage_timestamp(acknowledged)
        previous = max(acknowledged, usage_timestamp(read_record(path).get('requested_at')))
        now = time.time()
        if coalesce and previous > acknowledged and 0 <= now - previous < USAGE_REQUEST_COALESCE_SECONDS:
            return previous
        requested = max(now, math.nextafter(previous, math.inf))
        save({'requested_at': requested}, path)
        return requested


def read_record(path):
    """A small JSON object file; {} when it is missing or not an object (the next save replaces it)."""
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def is_switching_accounts(gate):
    """새 모델 호출 요청마다 부르므로 표시가 없을 때는 파일을 한 번 여는 것으로 끝낸다."""
    try:
        mark = json.loads(gate.read_bytes())
    except FileNotFoundError:
        return False
    if mark['expires_at'] <= time.time():
        return False
    try:
        os.kill(mark['pid'], 0)
    except (ProcessLookupError, PermissionError):
        # 표시를 쓴 감독이 끝났다. 그 pid를 다른 사용자의 프로세스가 다시 쓰면 PermissionError다.
        return False
    return True


def peer_process(connection):
    # Darwin의 LOCAL_PEERPID=2, LOCAL_PEERCRED=1은 연결한 상대의 커널 정보를 돌려준다.
    pid = connection.getsockopt(0, 2)
    credentials = connection.getsockopt(0, socket.LOCAL_PEERCRED, 128)
    _, uid = struct.unpack_from('II', credentials)
    started = process_start(pid)
    if uid != os.getuid() or not started:
        raise UsageUnavailable('Automatic runtime socket owner could not be verified')
    return pid, started


@lru_cache(maxsize=1)
def process_sysctl():
    import ctypes
    sysctl = ctypes.CDLL(None, use_errno=True).sysctl
    sysctl.argtypes = (ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                       ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t)
    return sysctl


def process_start(pid):
    """명령 인자와 환경을 읽지 않고 PID의 재사용을 구분한다.

    상태 파일에 남은 값과 비교하므로 이전에 쓰던 `ps -o lstart=`(LC_ALL=C, TZ=UTC)와 같은 문자열을 돌려준다.
    sysctl은 하위 프로세스 없이 다른 사용자의 프로세스도 읽는다.
    """
    # ctypes는 import에 약 3ms와 0.4MiB가 들어(12-01 측정) 쓰는 프로세스만 불러온다. 오래 사는 중계기는 시작할 때
    # 불러 둔다(idle.main).
    import ctypes
    if not isinstance(pid, int) or pid < 2:
        return None
    sysctl = process_sysctl()
    info = ctypes.create_string_buffer(1024)
    size = ctypes.c_size_t(len(info))
    if sysctl((ctypes.c_int * 4)(*KERN_PROC_PID, pid), 4, info, ctypes.byref(size), None, 0) or not size.value:
        return None
    return time.asctime(time.gmtime(struct.unpack_from('q', info.raw)[0]))


def remote_terminals():
    """이 사용자의 codex 프로세스 가운데 `--remote unix://`로 붙은 터미널마다 (pid, tty, stat, 명령줄, 접속 주소, 중계기
    상태)를 돌려준다. 중계기 상태는 접속 주소가 중계기(idle.start_proxy의 codex-idle-*/tui.sock)이면 옆 tui.json의
    내용이고(없거나 읽지 못하면 {}) 다른 주소면 None이다.
    """
    # subprocess는 import에 약 5ms가 들어(12-07 측정) 이 함수를 쓰는 감독과 실행기 쪽 프로세스만 불러온다.
    import subprocess
    found = subprocess.run(['/usr/bin/pgrep', '-U', str(os.getuid()), '-x', 'codex'],
                           capture_output=True, text=True, timeout=5)
    if found.returncode == 1:
        return []
    found.check_returncode()
    rows = subprocess.run(['/bin/ps', '-ww', '-p', ','.join(found.stdout.split()), '-o', 'pid=,tty=,stat=,command='],
                          capture_output=True, text=True, errors='surrogateescape', timeout=5)
    # pgrep 뒤에 그 codex가 모두 끝났을 때도 macOS ps는 1로 끝난다(12-03 실측). 그때는 부른 쪽이 다음에 다시 본다.
    if rows.returncode == 1 and not rows.stdout.strip() and not rows.stderr.strip():
        return []
    rows.check_returncode()
    terminals = []
    for row in rows.stdout.splitlines():
        fields = row.split(None, 3)
        if len(fields) != 4:
            if len(fields) == 3 and fields[2].startswith('Z'):
                continue
            raise UsageUnavailable('Cannot identify a terminal from incomplete process data')
        pid, tty, stat, command = fields
        match = REMOTE_ENDPOINT.search(command)
        if not match:
            continue
        endpoint = Path(match[1])
        relay = None
        if endpoint.name == 'tui.sock' and endpoint.parent.name.startswith('codex-idle-'):
            relay = read_record(endpoint.with_suffix('.json'))
        terminals.append((int(pid), tty, stat, command, endpoint, relay))
    return terminals
