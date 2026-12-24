"""밤 작업의 차례 도구. 커밋과 폰은 한 세션씩 온 순서로 잡고, 무거운 명령은 자리 둘에서 온 순서로 돈다.

쥔 쪽은 이 명령을 부른 Claude Code 세션이다. 커밋과 폰을 쥔 세션이 놓지 않고 끝나면 차례는 풀리지 않고
`복구 필요`로 남는다. 사람이 `release`로 풀거나 밤 작업의 폰 되돌리기가 성공해야 풀린다.
"""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path.home() / 'plans/spoblock-night/notes'
CLAUDE = Path.home() / '.local/bin/claude'
KINDS = ('commit', 'phone')
HEAVY_SLOTS = 2
POLL_SECONDS = 3
COMMAND_TIMEOUT = 30


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', type=Path, default=ROOT, help='차례 기록을 둘 밤 작업 폴더')
    commands = parser.add_subparsers(dest='command', required=True)
    take_parser = commands.add_parser('take', help='앞 세션이 놓을 때까지 기다렸다가 잡는다(백그라운드로 돌린다)')
    take_parser.add_argument('kind', choices=KINDS)
    take_parser.add_argument('--what', default='', help='무엇을 하려고 잡는지')
    take_parser.add_argument('--folder', type=Path, help='폰 차례에 적을 phone-test 산출물 폴더')
    for name, text in (('give', '잡은 세션이 놓는다'), ('release', '사람이 쥔 쪽과 복구 필요를 지운다')):
        commands.add_parser(name, help=text).add_argument('kind', choices=KINDS)
    commands.add_parser('show', help='누가 무엇을 잡았고 누가 기다리는지')
    heavy_parser = commands.add_parser('heavy', help='무거운 명령을 빈 자리가 날 때 온 순서로 돌린다')
    heavy_parser.add_argument('argv', nargs=argparse.REMAINDER)
    arguments = parser.parse_args()
    root = arguments.root
    if arguments.command == 'take':
        if arguments.folder and arguments.kind != 'phone':
            parser.error('--folder is only for the phone turn')
        folder = str(arguments.folder.resolve()) if arguments.folder else None
        take(root, arguments.kind, dict(current_session(), what=arguments.what, folder=folder))
    elif arguments.command == 'give':
        give(root, arguments.kind, current_session())
    elif arguments.command == 'release':
        print(f'{arguments.kind} released: {release(root, arguments.kind)}', flush=True)
    elif arguments.command == 'show':
        print(describe(root), flush=True)
    elif not arguments.argv:
        parser.error('heavy needs a command')
    else:
        sys.exit(heavy(root, arguments.argv))


def take(root, kind, me):
    """차례를 잡지 못하고 끝나면 줄에서 빠진다. 남으면 뒤에 선 세션이 다시 잡지 않을 이 항목을 기다린다."""
    try:
        if not change(root, kind, lambda data: join(data, kind, me)):
            while not change(root, kind, lambda data: claim(data, kind, me)):
                time.sleep(POLL_SECONDS)
    except BaseException:
        change(root, kind, lambda data: data.update(
            queue=[entry for entry in data['queue'] if entry['session'] != me['session']]))
        raise
    print(f'{kind} taken by {me["name"]}', flush=True)


def join(data, kind, me):
    if data['holder'] and data['holder']['session'] == me['session'] and not data['recovery']:
        return True
    if all(entry['session'] != me['session'] for entry in data['queue']):
        data['queue'].append(dict(me, since=int(time.time())))
    return claim(data, kind, me)


def claim(data, kind, me):
    if data['recovery']:
        raise SystemExit(f'The {kind} turn needs recovery ({data["recovery"]}): {data["holder"]["name"]} held it and '
                         f'ended; after checking its work run `turns.py release {kind}`')
    if kind == 'commit' and data['closed']:
        raise SystemExit('The commit turn is closed while the night wraps up; finish without committing')
    if all(entry['session'] != me['session'] for entry in data['queue']):
        raise SystemExit(f'{me["name"]} left the {kind} queue because its session ended')
    if data['holder'] or data['queue'][0]['session'] != me['session']:
        return False
    data['holder'] = dict(data['queue'].pop(0), since=int(time.time()))
    return True


def give(root, kind, me):
    def edit(data):
        if not data['holder'] or data['holder']['session'] != me['session']:
            return data['holder'] or 'nobody'
        data['holder'] = data['recovery'] = None
        return None
    other = change(root, kind, edit)
    if other:
        raise SystemExit(f'Could not give the {kind} turn; it is held by {other}')
    print(f'{kind} given by {me["name"]}', flush=True)


def release(root, kind):
    def edit(data):
        released = data['holder']
        data['holder'] = data['recovery'] = None
        return released
    return change(root, kind, edit)


def mark(root, kind, recovery):
    def edit(data):
        data['recovery'] = recovery
    change(root, kind, edit)


def close_commit(root, closed):
    def edit(data):
        data['closed'] = closed
    change(root, 'commit', edit)


def read(root, kind):
    return change(root, kind, lambda data: data)


def describe(root):
    lines = []
    for kind in KINDS:
        data = read(root, kind)
        holder = data['holder']
        state = {'needed': ' [복구 필요]', 'restoring': ' [복구 중]', None: ''}[data['recovery']]
        closed = ' [닫힘]' if data['closed'] else ''
        folder = f' folder={holder["folder"]}' if holder and holder.get('folder') else ''
        lines.append(f'{kind}{state}{closed}: ' + (f'{holder["name"]} {holder["what"]}{folder}' if holder else '비어 있음'))
        lines += [f'  기다림 {entry["name"]} {entry["what"]}' for entry in data['queue']]
    lines.append(f'heavy: 기다림 {len(os.listdir(heavy_folder(root) / "line"))}')
    return '\n'.join(lines)


def change(root, kind, edit):
    folder = root / 'turns'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f'{kind}.json'
    with locked(folder / f'{kind}.lock'):
        before = path.read_text() if path.exists() else ''
        data = json.loads(before) if before else {'holder': None, 'queue': [], 'recovery': None, 'closed': False}
        settle(data)
        result = edit(data)
        after = json.dumps(data, ensure_ascii=False)
        if after != before:
            temporary = path.with_suffix('.new')
            temporary.write_text(after)
            os.replace(temporary, path)
        return result


def settle(data):
    data['queue'] = [entry for entry in data['queue'] if alive(entry)]
    if data['holder'] and not data['recovery'] and not alive(data['holder']):
        data['recovery'] = 'needed'


@contextmanager
def locked(path):
    with open(path, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def current_session():
    sessions = {entry['pid']: entry for entry in agents() if entry.get('pid')}
    pid = os.getpid()
    while pid > 1:
        if pid in sessions:
            entry = sessions[pid]
            return {'session': entry['sessionId'], 'name': entry.get('name') or entry['id'], 'pid': pid,
                    'started': process_start(pid)}
        pid = parent_of(pid)
    raise SystemExit('turns.py must run inside a Claude Code session listed by `claude agents --json`')


def agents():
    result = subprocess.run([str(CLAUDE), 'agents', '--json'], capture_output=True, text=True, check=True,
                            timeout=COMMAND_TIMEOUT)
    return json.loads(result.stdout)


def parent_of(pid):
    result = subprocess.run(['/bin/ps', '-o', 'ppid=', '-p', str(pid)], capture_output=True, text=True,
                            timeout=COMMAND_TIMEOUT)
    return int(result.stdout.strip() or 1)


def process_start(pid):
    result = subprocess.run(['/bin/ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True,
                            timeout=COMMAND_TIMEOUT, env=ps_environment())
    return result.stdout.strip()


def ps_environment():
    """lstart는 로캘마다 꼴이 달라, launchd의 밤 세션과 한국어 터미널이 같은 값을 쓰도록 C 로캘로 읽는다."""
    return dict(os.environ, LC_ALL='C')


def alive(record):
    return bool(record['started']) and process_start(record['pid']) == record['started']


def heavy(root, command):
    if os.environ.get('NIGHT_TURN_HEAVY'):
        return subprocess.run(command).returncode
    folder = heavy_folder(root)
    mine = f'{time.time_ns()}-{os.getpid()}'
    ticket = folder / 'line' / mine
    ticket.write_text(process_start(os.getpid()))
    try:
        slot = wait_for_slot(folder, mine)
    finally:
        ticket.unlink()
    with slot:
        print('heavy slot taken', flush=True, file=sys.stderr)
        return subprocess.run(command, env=dict(os.environ, NIGHT_TURN_HEAVY='1')).returncode


def heavy_folder(root):
    folder = root / 'turns' / 'heavy'
    (folder / 'line').mkdir(parents=True, exist_ok=True)
    return folder


def wait_for_slot(folder, mine):
    while True:
        earlier = [name for name in os.listdir(folder / 'line') if name < mine and ticket_alive(folder / 'line' / name)]
        if not earlier:
            for number in range(HEAVY_SLOTS):
                slot = open(folder / f'slot.{number}', 'w')
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return slot
                except BlockingIOError:
                    slot.close()
        time.sleep(POLL_SECONDS)


def ticket_alive(path):
    """신호로 끝난 명령은 표를 지우지 못하므로, 표의 pid가 그 표를 쓴 프로세스일 때만 산 것으로 본다."""
    try:
        started = path.read_text()
    except FileNotFoundError:
        return False
    return process_start(int(path.name.split('-')[1])) == started


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


if __name__ == '__main__':
    main()
