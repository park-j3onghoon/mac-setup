import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

STATE = Path.home() / '.claude/state/refresh-session'
SURFACE = os.environ.get('CMUX_SURFACE_ID')
WAIT_LIMIT = 600
USAGE = ('사용: restart.sh tab <디렉토리> <에이전트 명령> <첫 프롬프트> | '
         'restart <디렉토리> <세션 pid> <에이전트 명령> <첫 프롬프트> | '
         'codex-tab <디렉토리> <첫 프롬프트> | codex-restart <디렉토리> <첫 프롬프트>')


def main(mode='', *args):
    if mode == 'codex-tab' and len(args) == 2:
        copy_command(args[0], 'codex', args[1], mode)
    elif mode == 'tab' and len(args) == 3:
        copy_command(*args, mode)
    elif mode == 'codex-restart' and len(args) == 2:
        restart(args[0], os.getenv('CMUX_CODEX_PID', ''), 'codex', args[1])
    elif mode == 'restart' and len(args) == 4:
        restart(*args)
    elif mode == 'stop-when-idle':
        stop_when_idle(args[0], int(args[1]))
    elif mode == 'end-when-idle':
        end_when_idle(int(args[0]), args[1])
    elif mode == 'type-after-exit':
        type_after_exit(int(args[0]), args[1])
    else:
        print(USAGE, file=sys.stderr)
        sys.exit(2)


def restart(directory, pid_text, agent, prompt):
    name = agent.split()[0]
    pid = int(pid_text) if pid_text.isdecimal() else 0
    if pid and name in process_args(pid):
        session = session_info('pid', pid) if name == 'claude' else {'kind': 'interactive'}
        if session.get('kind') == 'background':
            return restart_background(directory, agent, prompt, session['id'], pid)
        if session.get('kind') == 'interactive' and SURFACE:
            return restart_in_tab(directory, agent, prompt, pid)
    copy_command(directory, agent, prompt, 'restart')


def restart_background(directory, agent, prompt, job_id, pid):
    first = prompt.split(maxsplit=1)[0] if prompt.strip() else ''
    name = first[1:] if re.fullmatch('/[A-Za-z0-9:_-]+', first) else 'refresh'
    args = ['claude', '--bg', '-n', name, *agent.split()[1:]]
    settings = agent_view_settings()
    if settings:
        args.extend(['--settings', settings])
    result = subprocess.run([*args, '--', prompt], cwd=directory, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    if result.returncode:
        sys.exit(f'claude --bg 실패: {result.stdout.strip()}')
    match = re.search(r'^backgrounded · ([0-9a-f]+) · ', result.stdout, re.MULTILINE)
    if not match:
        sys.exit(f'claude --bg 출력에서 새 세션 id를 찾지 못해 이 세션을 멈추지 않았습니다: {result.stdout.strip()}')
    detach('stop-when-idle', job_id, str(pid))
    version = subprocess.getoutput('claude --version').split(' ')[0]
    print(f'새 세션 {match[1]}(Claude Code {version})에서 `{prompt}`를 실행합니다. '
          f'이 세션은 이 턴이 끝나면 멈춥니다(`claude attach {job_id}`로 다시 열 수 있습니다). '
          'agent view에서 새 행을 여세요.')
    if not settings:
        print('agent view의 cmux 설정을 찾지 못해 새 세션에는 cmux 알림이 없습니다.')


def agent_view_settings():
    pid = os.getenv('CMUX_CLAUDE_PID')
    if not pid:
        return
    match = re.search(r' --settings (\{.*\})(?= --|\s*$)', process_args(pid))
    if match:
        try:
            json.loads(match[1])
        except ValueError:
            return
        return match[1]


def process_args(pid):
    return subprocess.run(['ps', '-ww', '-o', 'args=', '-p', str(pid)], capture_output=True, text=True).stdout


def restart_in_tab(directory, agent, prompt, pid):
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / f'prompt-{SURFACE}.txt'
    path.write_text(prompt, encoding='utf-8')
    command = restart_command(directory, agent, f'"$(< {shell_path(str(path))})"')
    if agent.split()[0] == 'claude':
        detach('end-when-idle', str(pid), command)
    else:
        cmux('send', '--surface', SURFACE, '--', '/exit')
        cmux('send-key', '--surface', SURFACE, 'enter')
        detach('type-after-exit', str(pid), command)
    print(f'세션을 끄고 같은 탭에서 다시 띄웁니다: `{command}`')


def copy_command(directory, agent, prompt, mode):
    command = restart_command(directory, agent, quote(prompt))
    subprocess.run(['pbcopy'], input=command, check=True, text=True)
    print(f'`/exit` 뒤 붙여 넣으세요. 클립보드에 복사했습니다: `{command}`' if mode == 'restart' else command)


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


def detach(*args):
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'restart.log').open('ab') as output:
        subprocess.Popen([sys.executable, '-I', __file__, *args], stdin=subprocess.DEVNULL,
                         stdout=output, stderr=output, start_new_session=True)


def stop_when_idle(job_id, pid):
    for _ in range(0, WAIT_LIMIT, 2):
        row = session_info('id', job_id)
        if row.get('kind') != 'background' or row.get('pid') != pid:
            return notify(f'세션이 다른 프로세스로 바뀌었거나 목록에 없어 멈추지 않았습니다: {job_id}')
        if row.get('status') == 'idle':
            if subprocess.run(['claude', 'stop', job_id]).returncode:
                return notify(f'claude stop {job_id} 실패')
            return log(f'세션을 멈췄습니다: {job_id}')
        time.sleep(2)
    notify(f'세션 {job_id}의 턴이 {WAIT_LIMIT}초 안에 끝나지 않아 멈추지 않았습니다. 직접 멈추려면: claude stop {job_id}')


def end_when_idle(pid, command):
    for waited in range(0, WAIT_LIMIT + 1, 2):
        if not alive(pid):
            break
        row = session_info('pid', pid)
        if row.get('kind') == 'interactive' and row.get('status') == 'idle':
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            break
        if waited == WAIT_LIMIT:
            return notify(f'세션(pid {pid})의 턴이나 백그라운드 작업이 {WAIT_LIMIT}초 안에 끝나지 않아 다시 띄우지 않았습니다: {command}')
        time.sleep(2)
    type_after_exit(pid, command)


def type_after_exit(pid, command):
    for waited in range(WAIT_LIMIT + 1):
        if not alive(pid):
            break
        if waited == WAIT_LIMIT:
            return notify(f'세션 프로세스(pid {pid})가 {WAIT_LIMIT}초 안에 끝나지 않아 다시 띄우지 않았습니다')
        time.sleep(1)
    try:
        cmux('send', '--surface', SURFACE, '--', command + r'\n')
    except subprocess.CalledProcessError:
        notify(f'탭에 재시작 명령이 들어갔는지 확인하지 못했습니다. 세션이 뜨지 않았으면 치세요: {command}')
    else:
        log(f'탭 {SURFACE}에 입력했습니다: {command}')


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def session_info(key, value):
    try:
        rows = json.loads(subprocess.check_output(['claude', 'agents', '--json']))
    except (ValueError, subprocess.CalledProcessError):
        return {}
    return next((row for row in rows if row.get(key) == value), {})


def cmux(*args):
    subprocess.run(['cmux', *args], stdout=subprocess.DEVNULL, check=True)


def notify(message):
    log(message)
    if SURFACE:
        subprocess.run(['cmux', 'notify', '--title', 'refresh-session', '--body', message],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def log(message):
    print(time.strftime('%F %T'), message, flush=True)


if __name__ == '__main__':
    main(*sys.argv[1:])
