import contextlib
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

STATE = Path.home() / '.claude/state/refresh-session'
SURFACE = os.environ.get('CMUX_SURFACE_ID')
WAIT_LIMIT = 600
PROMPT_LIMIT = 10
LIST_INTERVAL = 30
SIGNAL_INTERVAL = 10
CALL_TIMEOUT = 5
READ_LIMIT = 30
LOG_LIMIT = 1024 * 1024
USAGE = ('사용: restart.sh tab <디렉토리> <에이전트 명령> <첫 프롬프트> | '
         'restart 또는 restart-for-size <디렉토리> <세션 pid> <에이전트 명령> <첫 프롬프트> | '
         'codex-tab <디렉토리> <첫 프롬프트> | codex-restart <디렉토리> <첫 프롬프트>')


class RestartError(Exception):
    pass


class CallError(RestartError):
    pass


class CallTimeout(CallError):
    pass


class LookupFailed(RestartError):
    pass


class KeepSession(Exception):
    pass


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    group: int
    tty: str
    started: str
    name: str


@dataclass(frozen=True)
class Session:
    process: Process
    session_id: str
    job_id: str


def main(mode='', *args):
    if mode == 'codex-tab' and len(args) == 2:
        copy_command(args[0], 'codex', args[1], mode)
    elif mode == 'tab' and len(args) == 3:
        copy_command(*args, mode)
    elif mode == 'codex-restart' and len(args) == 2:
        restart(args[0], os.getenv('CMUX_CODEX_PID', ''), 'codex', args[1])
    elif mode in ('restart', 'restart-for-size') and len(args) == 4:
        restart(*args, for_size=mode == 'restart-for-size')
    elif mode == 'notice' and not args:
        tell_failure(json.load(sys.stdin))
    else:
        print(USAGE, file=sys.stderr)
        sys.exit(2)


def restart(directory, pid_text, agent, prompt, for_size=False):
    pid = int(pid_text) if pid_text.isdecimal() else 0
    name = agent.split()[0]
    process, _ = read_process(pid) if pid > 1 else (None, False)
    if not process or process.name != name:
        if for_size:
            raise KeepSession('전경 Claude 세션을 확인할 수 없어 현재 세션에서 이어갑니다.')
        return copy_command(directory, agent, prompt, 'restart')
    try:
        row = lookup(pid) if name == 'claude' else {'kind': 'interactive'}
    except LookupFailed as error:
        if for_size:
            raise KeepSession(f'{error} 현재 세션에서 이어갑니다.') from error
        command = restart_command(directory, agent, quote(prompt))
        raise RestartError(f'{error} 세션을 끄지 않았습니다. /exit 뒤 붙여 넣으세요: {command}') from error
    background = row.get('kind') == 'background' and row.get('id')
    if for_size and (name != 'claude' or row.get('kind') != 'interactive' or not row.get('sessionId') or not SURFACE):
        raise KeepSession('전경 Claude 세션을 확인할 수 없어 현재 세션에서 이어갑니다.')
    if not background and (row.get('kind') != 'interactive' or not SURFACE):
        return copy_command(directory, agent, prompt, 'restart')
    session = Session(process, row.get('sessionId', ''), background or '')
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE / 'restart.lock').open('a') as lock:
        try:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, pid)
        except BlockingIOError:
            raise RestartError(f'세션 {pid}의 재시작이 이미 진행 중입니다.')
        if background:
            return restart_background(session, directory, agent, prompt)
        size_guard = check_size_before_restart(session.session_id) if for_size else None
        restart_in_tab(session, directory, agent, prompt, size_guard)


def check_size_before_restart(session_id):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'hooks'))
    from agent_context_size import LIMIT, TAIL_BYTES, is_user_input, last_request

    paths = list(config_home().glob(f'projects/*/{session_id}.jsonl'))
    unknown = '현재 대화 크기를 확인할 수 없어 이 세션에서 이어갑니다.'
    if len(paths) != 1:
        raise KeepSession(unknown)
    transcript = paths[0]
    try:
        initial = transcript.stat()
    except OSError as error:
        raise KeepSession(unknown) from error

    def check():
        try:
            current = transcript.stat()
            added = current.st_size - initial.st_size
            if not os.path.samestat(initial, current) or not 0 <= added <= TAIL_BYTES:
                raise KeepSession(unknown)
            with transcript.open('rb') as stream:
                stream.seek(initial.st_size)
                for line in stream.read(added).splitlines():
                    record = json.loads(line)
                    if isinstance(record, dict) and is_user_input(record):
                        raise KeepSession('재시작을 기다리는 동안 사용자 입력이 들어와 현재 세션에서 이어갑니다.')
            found = last_request(transcript, main_session=session_id, check_pending_input=True)
            latest = transcript.stat()
            if not found or not os.path.samestat(current, latest) or latest.st_mtime_ns != current.st_mtime_ns:
                raise KeepSession(unknown)
        except (OSError, ValueError) as error:
            raise KeepSession(unknown) from error
        if found[1] < LIMIT:
            raise KeepSession(f'현재 대화가 {found[1]:,}토큰이므로 이 세션에서 이어갑니다.')

    check()
    return check


def restart_background(session, directory, agent, prompt):
    first = prompt.split(maxsplit=1)[0] if prompt.strip() else ''
    name = first[1:] if re.fullmatch('/[A-Za-z0-9:_-]+', first) else 'refresh'
    args = ['claude', '--bg', '-n', name, *agent.split()[1:]]
    settings = agent_view_settings()
    if settings:
        args.extend(['--settings', settings])
    output = call(*args, '--', prompt, cwd=directory, timeout=30, stderr=subprocess.STDOUT)
    match = re.search(r'^backgrounded · ([0-9a-f]+) · ', output, re.MULTILINE)
    if not match or match[1] == session.job_id:
        raise RestartError('claude --bg에서 새 세션 id를 확인하지 못해 이 세션을 멈추지 않았습니다.')
    try:
        version = call('claude', '--version').split(' ')[0]
    except CallError:
        version = '버전 확인 실패'
    report(f'새 세션 {match[1]}(Claude Code {version})에서 `{prompt}`를 실행합니다. '
           f'이 세션은 이 턴이 끝나면 멈춥니다(`claude attach {session.job_id}`로 다시 열 수 있습니다). '
           'agent view에서 새 행을 여세요.'
           + ('' if settings else '\nagent view의 cmux 설정을 찾지 못해 새 세션에는 cmux 알림이 없습니다.'))
    deadline = time.monotonic() + WAIT_LIMIT
    wait_for_idle(session, deadline)
    call('claude', 'stop', session.job_id, deadline=deadline)
    log(f'세션을 멈췄습니다: {session.job_id}')


def agent_view_settings():
    pid = os.getenv('CMUX_CLAUDE_PID')
    if not pid:
        return
    try:
        args = call('ps', '-ww', '-o', 'args=', '-p', pid)
        match = re.search(r' --settings (\{.*\})(?= --|\s*$)', args)
        if match:
            json.loads(match[1])
            return match[1]
    except (CallError, ValueError):
        return


def restart_in_tab(session, directory, agent, prompt, size_guard=None):
    process = session.process
    if not Path(directory).is_dir():
        raise RestartError(f'디렉토리를 열 수 없습니다: {directory}')
    command, prompt_file = prepare_command(directory, agent, prompt)
    try:
        check_input(process)
        job, shell = read_job(process)
        check_process(process)
    except RestartError as error:
        if size_guard:
            prompt_file.unlink(missing_ok=True)
            raise KeepSession(f'{error} 현재 세션에서 이어갑니다.') from error
        raise RestartError(f'{error} 세션을 끄지 않았습니다. /exit 뒤 붙여 넣으세요: {command}') from error
    try:
        if process.name == 'codex':
            send('/exit')
        if size_guard:
            size_guard()
            report('이 턴이 끝나면 대화 크기를 다시 확인해 같은 탭에서 재시작합니다.')
        else:
            report(f'같은 탭에서 재시작을 예약했습니다. 자동 입력에 실패하면 셸에 붙여 넣으세요: `{command}`')
        deadline = time.monotonic() + WAIT_LIMIT
        if process.name == 'claude':
            if not size_guard and has_active_goal(session.session_id):
                send('/goal clear', deadline)
            end_session(session, deadline, size_guard)
        wait_for_shell(job, shell, deadline)
        send(command, deadline)
    except KeepSession:
        prompt_file.unlink(missing_ok=True)
        raise
    except (RestartError, OSError) as error:
        failure_file(session.session_id).write_text(str(error))
        raise RestartError(f'{error} 세션이 다시 뜨지 않았다면 셸에 붙여 넣으세요: {command}') from error
    failure_file(session.session_id).unlink(missing_ok=True)
    log(f'탭 {SURFACE}에 입력했습니다.')


def failure_file(session_id):
    return STATE / f'failed-{session_id}.txt'


def tell_failure(payload):
    path = failure_file(payload['session_id'])
    if 'agent_id' in payload or not path.exists():
        return
    notice = (f'사용자 설정의 훅(refresh-session)이 알립니다. 이 세션이 예약한 재시작이 실패했습니다: {path.read_text()} '
              '새 세션이 이어받았다는 증거가 없으면 이 세션이 일을 계속 맡습니다. 사용자에게 실패를 알리고, '
              '하던 단계를 마친 뒤 refresh-session 스킬로 한 번 더 넘기세요. 또 실패하면 이 세션에서 이어 하세요.')
    path.unlink()
    print(json.dumps({'hookSpecificOutput': {'hookEventName': payload['hook_event_name'], 'additionalContext': notice}},
                     ensure_ascii=False))


def read_job(process):
    job = [process]
    while True:
        parent, _ = read_process(job[-1].parent)
        if not parent or parent.tty != process.tty or parent.name not in ('bash', 'zsh'):
            raise RestartError('세션을 시작한 탭 셸을 확인하지 못했습니다.')
        if parent.group != process.group:
            return job, parent
        job.append(parent)


def check_input(process, deadline=None):
    params = json.dumps(dict(surface_id=SURFACE, text=''))
    reply = read_json('cmux', 'rpc', 'surface.send_text', params, deadline=deadline)
    if not isinstance(reply, dict) or reply.get('surface_id') != SURFACE or reply.get('queued') is not False:
        raise RestartError('cmux가 탭 입력을 확인하지 못했습니다.')
    check_terminal(process, deadline)


def check_terminal(process, deadline):
    tree = read_json('cmux', '--json', '--id-format', 'uuids', 'tree', '--all', deadline=deadline)
    if not isinstance(tree, dict) or not isinstance(tree.get('windows'), list):
        raise RestartError('cmux 탭 목록을 읽지 못했습니다.')
    for window in tree['windows']:
        for workspace in window.get('workspaces') or []:
            for pane in workspace.get('panes') or []:
                for tab in pane.get('surfaces') or []:
                    if tab.get('id') == SURFACE and tab.get('type') == 'terminal' and tab.get('tty') == process.tty:
                        return
    raise RestartError('cmux 탭과 세션의 터미널이 일치하지 않습니다.')


def send(text, deadline=None):
    call('cmux', 'send', '--surface', SURFACE, '--', text + r'\n', deadline=deadline)


def prepare_command(directory, agent, prompt):
    with tempfile.NamedTemporaryFile(dir=STATE, prefix='prompt-', suffix='.txt', delete=False) as file:
        path = Path(file.name)
        try:
            file.write(prompt.encode())
            file.flush()
            source = shell_path(str(path))
            start = restart_command(directory, agent, '"${p%.}"')
            command = f'(p=$(/bin/cat {source} && printf .) && /bin/rm {source} && {start})'
            if len(command.encode()) >= 1024 or re.search(r'[\x00-\x1f\\]', command):
                raise RestartError('탭에 재시작 명령을 한 줄로 전달할 수 없습니다. 새 탭 명령을 사용하세요.')
            return command, path
        except (OSError, RestartError):
            path.unlink(missing_ok=True)
            raise


def copy_command(directory, agent, prompt, mode):
    command = restart_command(directory, agent, quote(prompt))
    try:
        call('pbcopy', input=command)
    except CallError as error:
        raise RestartError(f'{error} 직접 붙여 넣으세요: {command}') from error
    report(f'`/exit` 뒤 붙여 넣으세요. 클립보드에 복사했습니다: `{command}`' if mode == 'restart' else command)


def restart_command(directory, agent, argument):
    words = [word if re.fullmatch('[A-Za-z0-9._:/=-]+', word) else quote(word) for word in agent.split()]
    return f'cd {shell_path(directory)} && {" ".join(words)} -- {argument}'


def shell_path(path):
    home = str(Path.home()) + '/'
    rest = path[len(home):]
    if path.startswith(home) and re.fullmatch('[A-Za-z0-9._/-]+', rest):
        return '~/' + rest
    return quote(path)


def quote(text):
    return "'" + text.replace("'", "'\\''") + "'"


def wait_for_idle(session, deadline):
    process = session.process
    refresh_at = time.monotonic() + LIST_INTERVAL
    while True:
        remaining(deadline)
        if time.monotonic() >= refresh_at or not registered_busy(session):
            refresh_at = time.monotonic() + LIST_INTERVAL
            try:
                if is_idle(session, deadline):
                    if not session.job_id:
                        check_input(process, deadline)
                    if is_idle(session, deadline):
                        check_process(process, deadline, require_foreground=not session.job_id)
                        remaining(deadline)
                        return
                elif not session.job_id:
                    check_process(process, deadline, require_foreground=False)
            except LookupFailed:
                pass
        time.sleep(min(2, remaining(deadline)))


def has_active_goal(session_id):
    active = False
    for path in config_home().glob(f'projects/*/{session_id}.jsonl'):
        with path.open('rb') as lines:
            for line in lines:
                if b'"goal_status"' in line and (state := goal_status(line)):
                    active = not state.get('met')
    return active


def goal_status(line):
    try:
        attachment = json.loads(line).get('attachment')
    except ValueError:
        return
    if isinstance(attachment, dict) and attachment.get('type') == 'goal_status':
        return attachment


def config_home():
    return Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')


def end_session(session, deadline, size_guard=None):
    process = session.process
    try:
        wait_for_idle(session, deadline)
    except (RestartError, OSError) as error:
        if size_guard:
            raise KeepSession(f'{error} 전경 세션을 종료하지 않았습니다.') from error
        raise
    if size_guard:
        size_guard()
    os.kill(process.pid, signal.SIGTERM)
    signal_at = time.monotonic() + SIGNAL_INTERVAL
    while read_process(process.pid, deadline)[0] == process:
        if time.monotonic() >= signal_at:
            signal_at = time.monotonic() + SIGNAL_INTERVAL
            with contextlib.suppress(LookupFailed):
                # Claude Code는 /restart를 처리하는 동안 받은 SIGTERM을 버리고 같은 pid로 다시 뜬다.
                if is_idle(session, deadline):
                    if size_guard:
                        size_guard()
                    os.kill(process.pid, signal.SIGTERM)
        time.sleep(min(1, remaining(deadline)))


def registered_busy(session):
    process = session.process
    try:
        record = json.loads((config_home() / 'sessions' / f'{process.pid}.json').read_bytes())
    except (OSError, ValueError):
        return False
    if not isinstance(record, dict) or not session.session_id:
        return False
    started = record.get('procStart')
    return (record.get('pid') == process.pid and isinstance(started, str)
            and ' '.join(started.split()) == process.started
            and record.get('sessionId') == session.session_id
            and record.get('kind') == ('bg' if session.job_id else 'interactive')
            and (not session.job_id or record.get('jobId') == session.job_id)
            and record.get('status') in ('busy', 'shell'))


def is_idle(session, deadline):
    row = lookup(session.process.pid, deadline)
    if not row and not session.job_id:
        return False
    kind = 'background' if session.job_id else 'interactive'
    if (row.get('kind') != kind or row.get('sessionId', '') != session.session_id
            or session.job_id and row.get('id') != session.job_id):
        raise RestartError(f'세션 {session.process.pid}이 바뀌었거나 목록에 없습니다.')
    return row.get('status') == 'idle'


def lookup(pid, deadline=None):
    try:
        rows = read_json('claude', 'agents', '--json', deadline=deadline)
    except CallError as error:
        raise LookupFailed(str(error)) from error
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise LookupFailed('claude agents 응답 형식 오류')
    return next((row for row in rows if row.get('pid') == pid), {})


def wait_for_shell(job, shell, deadline):
    for process in job:
        while True:
            current, _ = read_process(process.pid, deadline)
            if current is None:
                break
            if current.started != process.started:
                raise RestartError(f'프로세스 {process.pid}가 바뀌었습니다.')
            time.sleep(min(1, remaining(deadline)))
    check_terminal(shell, deadline)
    give_up = time.monotonic() + PROMPT_LIMIT
    # 프롬프트 훅이 실행한 명령이 끝날 때까지 셸은 전경이 아니다.
    while not check_process(shell, deadline, require_foreground=time.monotonic() >= give_up):
        time.sleep(min(0.2, remaining(deadline)))


def check_process(expected, deadline=None, *, require_foreground=True):
    current, foreground = read_process(expected.pid, deadline)
    if current != expected:
        raise RestartError(f'프로세스 {expected.pid}가 바뀌었거나 끝났습니다.')
    if require_foreground and not foreground:
        raise RestartError(f'프로세스 {expected.pid}가 탭의 전경에 없습니다.')
    return foreground


def read_process(pid, deadline=None):
    try:
        fields = call('ps', '-ww', '-o', 'ppid=,pgid=,tty=,stat=,lstart=,comm=', '-p', str(pid),
                      env=dict(os.environ, LC_ALL='C', TZ='UTC'), deadline=deadline).split(None, 9)
    except CallError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None, False
        raise
    if len(fields) != 10:
        raise RestartError(f'프로세스 {pid}의 정보를 읽지 못했습니다.')
    parent, group, tty, state = fields[:4]
    name = Path(fields[-1].strip().lstrip('-')).name.split()[0]
    return Process(pid, int(parent), int(group), tty, ' '.join(fields[4:9]), name), '+' in state


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise RestartError(f'{WAIT_LIMIT}초 안에 재시작 조건이 충족되지 않았습니다.')
    return seconds


def read_json(*args, deadline):
    output = call_until_answered(*args, deadline=deadline or time.monotonic() + READ_LIMIT)
    try:
        return json.loads(output)
    except ValueError as error:
        raise CallError(f'{" ".join(args[:2])} 응답 형식 오류') from error


def call_until_answered(*args, deadline):
    while True:
        try:
            return call(*args, deadline=deadline)
        except CallTimeout:
            if time.monotonic() >= deadline:
                raise


def call(*args, deadline=None, timeout=CALL_TIMEOUT, stderr=subprocess.PIPE, **kwargs):
    if deadline is not None:
        timeout = min(timeout, remaining(deadline))
    label = ' '.join(args[:2])
    try:
        result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=stderr, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired as error:
        raise CallTimeout(f'{label} 시간 초과') from error
    except OSError as error:
        raise CallError(f'{label} 실행 실패: {error}') from error
    if result.returncode:
        message = (result.stderr or result.stdout).strip()[:300]
        raise CallError(f'{label} 실패({result.returncode}): {message}')
    return result.stdout


def notify(message):
    with contextlib.suppress(OSError):
        log(message)
    if SURFACE:
        try:
            call('cmux', 'notify', '--surface', SURFACE, '--title', 'refresh-session', '--body', message)
            return
        except CallError:
            pass
    with contextlib.suppress(CallError):
        call('osascript', '-e', 'on run argv', '-e', 'display notification (item 1 of argv) '
             'with title "refresh-session"', '-e', 'end run', message)


def log(message):
    path = STATE / 'restart.log'
    with (STATE / 'log.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists() and path.stat().st_size >= LOG_LIMIT:
            path.replace(STATE / 'restart.log.1')
        with path.open('a', encoding='utf-8') as output:
            print(time.strftime('%F %T'), message, file=output)


def report(message):
    print(message, flush=True)
    sys.stdout.close()


def detach():
    reader, writer = os.pipe()
    child = os.fork()
    if child:
        os.close(writer)
        os.waitpid(child, 0)
        with os.fdopen(reader) as stream:
            message = stream.read()
        if not message:
            sys.exit('재시작 작업을 시작하지 못했습니다.')
        if message.startswith('ERROR\n'):
            sys.exit(message[6:].rstrip('\n'))
        print(message, end='')
        sys.exit()
    os.close(reader)
    os.setsid()
    if os.fork():
        os._exit(0)
    with open(os.devnull, 'r+') as null:
        for fd in (0, 1, 2):
            os.dup2(null.fileno(), fd)
    sys.stdout = os.fdopen(writer, 'w')
    deadline = time.monotonic() + CALL_TIMEOUT
    while os.getppid() != 1:
        if time.monotonic() >= deadline:
            report('ERROR\n부모 프로세스가 끝나지 않아 재시작하지 않았습니다.')
            sys.exit()
        time.sleep(0.01)


if __name__ == '__main__':
    detached = len(sys.argv) > 1 and len(sys.argv) == {'restart': 6, 'restart-for-size': 6, 'codex-restart': 4}.get(sys.argv[1])
    if detached:
        detach()
    try:
        main(*sys.argv[1:])
    except KeepSession as kept:
        if sys.stdout.closed:
            notify(str(kept))
        else:
            report(str(kept))
    except (RestartError, OSError) as error:
        if sys.stdout.closed:
            notify(str(error))
        elif detached:
            report(f'ERROR\n{error}')
        else:
            sys.exit(str(error))
