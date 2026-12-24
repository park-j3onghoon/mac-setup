"""spoblock 밤 작업 장치. 켜 둔 밤에 개인 계정 사용률이 정한 한도 안에서 안전한 동안만 밤 세션에 짧은 허가를 내준다.

  night.py on | off              밤 작업을 켜거나 끈다
  night.py budget 30|all|auto    그 밤의 한도를 %p로 정하거나, 개인 계정 90%까지 쓰거나, 계산값으로 돌린다
  night.py status                켜짐, 이번 밤 한도와 지금 상태
"""
import argparse
from contextlib import contextmanager
import datetime
import fcntl
import io
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
SWITCHER = REPO / 'claude/account-switcher'
SWITCHER_STATE = Path(os.environ.get('ACCOUNT_SWITCHER_STATE_DIR') or REPO / 'private/claude/account-switcher')
HOME = Path.home()
ROOT = HOME / 'plans/spoblock-night/notes'
PROJECTS = HOME / '.claude/projects'
CLAUDE = HOME / '.local/bin/claude'
SPOBLOCK = HOME / 'git/spoblock'
PHONE_TEST = REPO / 'claude/skills/engineering/phone-test'
LABEL = 'local.spoblock-night'
COMMAND_TIMEOUT = 30
LAUNCH_TIMEOUT = 60
HOOK_WAIT_SECONDS = 60
STOP_GRACE_SECONDS = 10
RESTORE_SECONDS = 600
MAX_WORKERS = 3
PERMIT_SKEW = 660
PERMIT_WAKE_IDLE = 60
LIMIT_WAKE_IDLE = 600
COORD_IDLE = 120
CHECK_PROMPT = "Bash 도구로 `true`를 한 번 실행하고 '준비'라고만 답하라."
COORD_PROMPT = '스킬 night-work의 조율 절을 따라 오늘 밤 spoblock 일을 맡겨라. 밤 폴더: {folder}'
WORKER_PROMPT = '스킬 night-work의 일할 세션 절을 따른다. 카드: {card}. 밤 폴더: {folder}\n\n{text}'
CONTINUE_PROMPT = '밤 작업 허가나 사용 한도가 끊겨 멈췄다가 이어 받았다. 앞에서 하던 일을 확인하고 이어 가라.'
REFUSED_SKILLS = ('schedule', 'refresh-session')

DAY = 86400
START = datetime.time(1)
END_AT = datetime.time(8, 45)
CAP = 90.0
WEEK_DAYS = 7
REST_BELOW = 5
DEFAULT_DAILY = 19
DAILY_WINDOW_DAYS = 7
USAGE_KEEP_DAYS = 14
BOUNDARY_SECONDS = 1800
SAME_RESET_SECONDS = DAY
# 11월 관측 기록(전환기 measurements/2026-11-*.jsonl) 개인 계정 1%p당 가중 토큰 16개: 하위 10% 372만, 중앙값 536만.
TOKENS_PER_PERCENT = 3_700_000
TOKEN_WEIGHTS = {'input_tokens': 1, 'cache_creation_input_tokens': 1.25, 'cache_read_input_tokens': 0.1,
                 'output_tokens': 5}
PERMIT_STEPS = ((3.31, 10), (2.15, 6), (1.18, 3))
PERMIT_LONGEST = 600
PERMIT_SHORTEST = 60
WRAP_MARGIN = 3
END_MARGIN = 2


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', type=Path, default=ROOT, help='밤 작업 기록 폴더')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('on', help='밤 작업을 켠다')
    commands.add_parser('off', help='밤 작업을 끈다')
    budget_parser = commands.add_parser('budget', help='그 밤의 한도')
    budget_parser.add_argument('value', help='1~90의 %%p, all, auto')
    commands.add_parser('status', help='켜짐과 이번 밤 한도')
    spawn_parser = commands.add_parser('spawn', help='조율 세션이 일할 세션 하나를 띄운다')
    spawn_parser.add_argument('--card', required=True, help='맡길 Trello 카드 주소')
    spawn_parser.add_argument('--prompt-file', type=Path, required=True, help='일할 세션에게 보낼 지시 파일')
    commands.add_parser('done', help='조율 세션이 그 밤 일을 다 맡겼고 일할 세션이 끝났다고 알린다')
    stop_parser = commands.add_parser('stop', help='허가를 지우고 밤을 바로 끝낸다')
    stop_parser.add_argument('--reason', required=True)
    rehearse_parser = commands.add_parser('rehearse-permit', help='리허설 폴더에만 n분짜리 허가를 쓴다')
    rehearse_parser.add_argument('--minutes', type=int, required=True, choices=range(1, 11))
    rehearse_parser.add_argument('--model', help='리허설 세션의 모델(예: haiku)')
    restore_parser = commands.add_parser('restore-phone', help='폰 차례를 쥔 채 끊긴 phone-test 폴더를 되돌린다')
    restore_parser.add_argument('--folder', type=Path, required=True)
    arguments = parser.parse_args()
    root, now = arguments.root, now_ts()
    if arguments.command in ('on', 'off'):
        update_control(root, enabled=arguments.command == 'on')
        print(f'밤 작업 {"켜짐" if arguments.command == "on" else "꺼짐"}', flush=True)
    elif arguments.command == 'budget':
        spoken = parse_spoken(arguments.value)
        night = spoken_night(now)
        update_control(root, spoken=None if spoken is None else {'value': spoken, 'night': night})
        print(f'{night} 밤 한도: {describe_spoken(spoken)}', flush=True)
    elif arguments.command == 'status':
        print(status_text(root, now), flush=True)
    elif arguments.command == 'restore-phone':
        sys.exit(restore_phone(root, arguments.folder.resolve()))
    else:
        with night_lock(root, blocking=True):
            print(run_session_command(root, arguments, now), flush=True)


def run_session_command(root, arguments, now):
    night = night_of(now)
    state = load_state(root, night)
    try:
        if arguments.command == 'spawn':
            return spawn(root, night, state, arguments.card, arguments.prompt_file.read_text(), now)
        if arguments.command == 'done':
            state['coord_done'] = True
            return 'done recorded; the night ends when no worker is running'
        if arguments.command == 'stop':
            return end_night(root, night, state, arguments.reason, now, wait=True)
        if root.resolve() == ROOT.resolve():
            raise SystemExit('rehearse-permit writes only to a rehearsal folder, never to the real night folder')
        write_permit(root, now + arguments.minutes * 60)
        state.update(stage='working', started_at=state.get('started_at') or now, model=arguments.model)
        return f'rehearsal permit until {local(now + arguments.minutes * 60):%H:%M:%S}'
    finally:
        save_state(root, night, state)


def night_of(now):
    return local(now).date().isoformat()


def load_state(root, night):
    return {'stage': 'waiting', 'sessions': {}, 'woken': {}, 'coord_ends': 0, **read_json(root / night / 'state.json')}


def save_state(root, night, state):
    write_json(root / night / 'state.json', state)


@contextmanager
def night_lock(root, blocking):
    root.mkdir(parents=True, exist_ok=True)
    with open(root / 'night.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def now_ts():
    return datetime.datetime.now().timestamp()


def local(ts):
    return datetime.datetime.fromtimestamp(ts)


def at(day, clock):
    return datetime.datetime.combine(datetime.date.fromisoformat(day), clock).timestamp()


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {} if default is None else default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.new')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=1))
    os.replace(temporary, path)


def load_control(root):
    return {'enabled': False, 'spoken': None, **read_json(root / 'control.json')}


def update_control(root, **changes):
    write_json(root / 'control.json', {**load_control(root), **changes})


def parse_spoken(value):
    if value == 'auto':
        return None
    if value == 'all':
        return 'all'
    if not value.isdigit() or not 1 <= int(value) <= CAP:
        raise SystemExit(f'budget takes 1~{CAP:.0f} (%p of the personal weekly limit), all or auto: {value}')
    return int(value)


def spoken_night(now):
    moment = local(now)
    day = moment.date() if moment.time() < END_AT else moment.date() + datetime.timedelta(days=1)
    return day.isoformat()


def describe_spoken(spoken):
    return {None: '계산값', 'all': f'개인 계정 {CAP:.0f}%까지'}.get(spoken, f'{spoken}%p')


def spoken_for(control, night):
    spoken = control['spoken']
    return spoken['value'] if spoken and spoken['night'] == night else None


def status_text(root, now):
    control = load_control(root)
    night = spoken_night(now)
    return '\n'.join([f'밤 작업: {"켜짐" if control["enabled"] else "꺼짐"}',
                      f'{night} 밤 한도: {describe_spoken(spoken_for(control, night))}'])


def read_accounts(runtime, config, now):
    """runtime.json에서 개인 계정(config primary)과 회사 계정(config fallback)의 seven_day 값. 못 읽으면 None."""
    accounts = {}
    for role, email in (('personal', config['primary']), ('company', config['fallback'])):
        usage = runtime.get('usage', {}).get(email) or {}
        week = next((window for window in usage.get('windows', []) if window['name'] == 'seven_day'), None)
        unreadable = (not week or usage.get('stale') or week.get('percent') is None or not week.get('resets_at')
                      or week['resets_at'] <= now or usage['checked_at'] > now + 60
                      or email in runtime.get('reauthentication_required', []))
        accounts[role] = None if unreadable else {
            'percent': float(week['percent']), 'resets_at': week['resets_at'], 'checked_at': usage['checked_at'],
            'blocked': any(window.get('blocked') for window in usage['windows'] if window.get('binding'))}
    return accounts


def night_budget(now, night, personal, company, daily):
    """그 밤에 개인 계정 주간 한도에서 쓸 %p. company는 믿을 수 있는 회사 값이거나 None."""
    t = (personal['resets_at'] - now) / DAY
    left = max(0.0, CAP - personal['percent'])
    company_share = 0.0
    if company:
        tc = (company['resets_at'] - now) / DAY
        company_share = max(0.0, CAP - company['percent']) * min(1.0, t / tc) + CAP * max(0.0, t - tc) / WEEK_DAYS
    nights = math.ceil((personal['resets_at'] - at(night, START)) / DAY)
    return max(0.0, min(left, left + company_share - daily * t)) / nights


def new_week(week, personal, now):
    return now > week['resets_at'] and personal['resets_at'] > week['resets_at'] + SAME_RESET_SECONDS


def start_week(personal, budget, tokens, spoken_allowed):
    return {'P0': personal['percent'], 'resets_at': personal['resets_at'], 'tokens_at_start': tokens,
            'budget': budget, 'spoken_allowed': spoken_allowed}


def limit_line(week, spoken):
    if week['spoken_allowed'] and spoken == 'all':
        return CAP
    budget = spoken if week['spoken_allowed'] and spoken is not None else week['budget']
    return min(CAP, week['P0'] + budget)


def estimate_usage(week, personal, tokens):
    return max(personal['percent'] + 1, week['P0'] + 1 + (tokens - week['tokens_at_start']) / TOKENS_PER_PERCENT)


def wrapping_up(percent, usage, limit):
    return percent >= limit - WRAP_MARGIN or usage >= limit - END_MARGIN


def over_limit(percent, usage, limit):
    return percent >= limit - END_MARGIN or usage >= limit - (END_MARGIN - 1)


def permit_minutes(room):
    return next((minutes for floor, minutes in PERMIT_STEPS if room >= floor), 0)


def permit_expiry(now, personal, usage, limit, end_at):
    """값의 checked_at부터 L - U에 맞춘 계단 길이의 허가 만료 시각. 1분이 안 남으면 None."""
    expiry = min(personal['checked_at'] + permit_minutes(limit - usage) * 60, end_at, now + PERMIT_LONGEST,
                 personal['resets_at'])
    return expiry if expiry - now >= PERMIT_SHORTEST else None


def daily_usage(root, today):
    folder = root / 'usage'
    files = sorted(folder.glob('????-??-??.jsonl'))
    first_day = datetime.date.fromisoformat(today) - datetime.timedelta(days=DAILY_WINDOW_DAYS)
    if not files or datetime.date.fromisoformat(files[0].stem) > first_day:
        return float(DEFAULT_DAILY)
    values = {}
    for path in files:
        for line in path.read_text().splitlines():
            row = json.loads(line)
            values.setdefault(row['account'], []).append(row)
    days = [(first_day + datetime.timedelta(days=offset)).isoformat() for offset in range(DAILY_WINDOW_DAYS)]
    recorded = [used for used in (day_usage(values, day) for day in days) if used is not None]
    filler = max(DEFAULT_DAILY, sum(recorded) / len(recorded)) if recorded else DEFAULT_DAILY
    return (sum(recorded) + filler * (DAILY_WINDOW_DAYS - len(recorded))) / DAILY_WINDOW_DAYS


def day_usage(values, day):
    """두 계정이 그날 쓴 %p의 합. 날 경계 양쪽에 값이 없는 계정이 있으면 None."""
    start, end = at(day, datetime.time()), at(day, datetime.time()) + DAY
    total = 0.0
    for rows in values.values():
        times = [row['checked_at'] for row in rows]
        for edge in (start, end):
            if not (any(edge - BOUNDARY_SECONDS <= moment < edge for moment in times)
                    and any(edge <= moment <= edge + BOUNDARY_SECONDS for moment in times)):
                return None
        rows = sorted(rows, key=lambda row: row['checked_at'])
        total += sum(rise(before, after) for before, after in zip(rows, rows[1:]) if start <= after['checked_at'] < end)
    return total


def rise(before, after):
    if after['resets_at'] > before['resets_at'] + SAME_RESET_SECONDS:
        return after['percent']
    return max(0.0, after['percent'] - before['percent'])


def record_usage(root, accounts, now):
    folder = root / 'usage'
    last = read_json(folder / 'last.json')
    lines = []
    for role, reading in accounts.items():
        if reading and reading['checked_at'] != last.get(role):
            lines.append(json.dumps({'account': role, 'checked_at': reading['checked_at'],
                                     'percent': reading['percent'], 'resets_at': reading['resets_at']}))
            last[role] = reading['checked_at']
    if lines:
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / f'{local(now).date().isoformat()}.jsonl', 'a') as stream:
            stream.write(''.join(line + '\n' for line in lines))
        write_json(folder / 'last.json', last)
    oldest = (local(now).date() - datetime.timedelta(days=USAGE_KEEP_DAYS)).isoformat()
    for path in folder.glob('????-??-??.jsonl'):
        if path.stem < oldest:
            path.unlink()


def transcript_files(session_id, cwd):
    folder = PROJECTS / ''.join(character if character.isalnum() else '-' for character in str(cwd))
    return [folder / f'{session_id}.jsonl', *sorted((folder / session_id / 'subagents').glob('*.jsonl'))]


def count_tokens(ledger, paths):
    """대화 기록에서 message.id마다 가장 큰 카운터로 센 가중 토큰의 합. ledger의 읽은 위치와 메시지별 값을 이어 쓴다."""
    sys.path.insert(0, str(SWITCHER))
    import transcript_usage
    offsets, seen = ledger.setdefault('offsets', {}), ledger.setdefault('seen', {})
    for path in paths:
        if not path.exists():
            continue
        with open(path, 'rb') as stream:
            stream.seek(offsets.get(str(path), 0))
            for line in iter(stream.readline, b''):
                if not line.endswith(b'\n'):
                    break
                offsets[str(path)] = stream.tell()
                if b'"usage"' not in line or b'"assistant"' not in line:
                    continue
                row = transcript_usage.project(io.BytesIO(line), len(line), tuple(TOKEN_WEIGHTS))
                message = row.get('message') or {}
                if row.get('type') != 'assistant' or not message.get('id') or not message.get('usage'):
                    continue
                weighted = sum((message['usage'].get(name) or 0) * weight for name, weight in TOKEN_WEIGHTS.items())
                seen[message['id']] = max(seen.get(message['id'], 0), weighted)
    return sum(seen.values())


def switcher_module(name):
    sys.path.insert(0, str(SWITCHER))
    return __import__(name)


def switcher_config():
    return read_json(SWITCHER_STATE / 'config.json')


def launchd_loaded():
    return subprocess.run(['/bin/launchctl', 'print', f'gui/{os.getuid()}/{LABEL}'], capture_output=True,
                          timeout=COMMAND_TIMEOUT).returncode == 0


def pin(root, state, now):
    """전환기가 밤 동안 개인 계정만 쓰게 preference.json을 바꾸고, 원래 내용을 state에 둔다."""
    if not launchd_loaded():
        raise RuntimeError(f'{LABEL} is not loaded in launchd; run night.py install before pinning')
    storage = switcher_module('storage')
    store = storage.State(SWITCHER_STATE)
    path = SWITCHER_STATE / 'preference.json'
    with store.lock('preference'):
        state['pin'] = {'original': path.read_text() if path.exists() else None, 'requested_at': now}
        store.save('preference', {'preferred': switcher_config()['primary'], 'requested_at': now, 'immediate': True})
    write_json(root / 'pin.json', {'requested_at': now})


def pin_confirmed(runtime, state):
    return (runtime.get('preference_at') == state['pin']['requested_at']
            and runtime.get('active') == switcher_config()['primary'] and runtime.get('reason') == 'account_pinned')


def pin_held(state):
    preference = read_json(SWITCHER_STATE / 'preference.json')
    return bool(state.get('pin')) and preference.get('requested_at') == state['pin']['requested_at']


def unpin(root, state, live_sessions):
    """이 장치가 쓴 고정이 그대로이고 이 장치의 세션이 모두 멈췄을 때만 원래 preference.json으로 되돌린다."""
    if live_sessions or not state.get('pin') or state['pin'].get('released'):
        return None
    storage = switcher_module('storage')
    store = storage.State(SWITCHER_STATE)
    with store.lock('preference'):
        if read_json(SWITCHER_STATE / 'preference.json').get('requested_at') != state['pin']['requested_at']:
            released = 'changed by someone else; left as it is'
        elif state['pin']['original'] is None:
            store.save('preference', {})
            released = 'restored (automatic rule)'
        else:
            storage.write_text(SWITCHER_STATE / 'preference.json', state['pin']['original'])
            released = 'restored'
    state['pin']['released'] = released
    (root / 'pin.json').unlink(missing_ok=True)
    return released


def write_permit(root, until):
    path = root / 'permit'
    path.touch()
    os.utime(path, (until, until))


def revoke_permit(root):
    (root / 'permit').unlink(missing_ok=True)


def permit_alive(root, now):
    try:
        until = (root / 'permit').stat().st_mtime
    except FileNotFoundError:
        return False
    return now < until <= now + PERMIT_SKEW


def hook_command(root, event):
    """허가 파일의 수정 시각을 만료 시각으로 읽어, 없거나 지났거나 너무 먼 미래면 세션을 멈추는 셸 한 줄."""
    reason = 'night permit is missing or expired'
    stop = {'continue': False, 'stopReason': reason}
    if event == 'PreToolUse':
        stop['hookSpecificOutput'] = {'hookEventName': event, 'permissionDecision': 'deny',
                                      'permissionDecisionReason': reason}
    permit, log = shlex.quote(str(root / 'permit')), shlex.quote(str(root / 'gate.log'))
    return (f"now=$(/bin/date +%s); id=$(/usr/bin/grep -o '\"session_id\" *: *\"[^\"]*\"' | /usr/bin/head -1 | "
            f"/usr/bin/cut -d'\"' -f4); until=$(/usr/bin/stat -f %m {permit} 2>/dev/null || echo 0); "
            f"if [ \"$until\" -gt \"$now\" ] && [ \"$until\" -le $((now + {PERMIT_SKEW})) ]; "
            f"then echo \"$now {event} $id ok\" >> {log}; "
            f"else echo \"$now {event} $id stop\" >> {log}; echo {shlex.quote(json.dumps(stop))}; fi")


def guard_command():
    """원격 agent와 예약 작업처럼 맥 밖에서 허가 검사 없이 도는 일을 막는다."""
    deny = {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                   'permissionDecisionReason': 'night sessions run only on this Mac under the permit'}}
    skills = '|'.join(REFUSED_SKILLS)
    return (f"if /usr/bin/grep -Eq '\"isolation\" *: *\"remote\"|\"skill\" *: *\"({skills})\"'; "
            f"then echo {shlex.quote(json.dumps(deny))}; fi")


def night_settings(root):
    def hooks(event):
        return [{'type': 'command', 'command': hook_command(root, event)}]
    absolute = [f'//{path}'.replace('///', '//') for path in (root / 'permit', root / 'gate.log')]
    return json.dumps({
        'hooks': {'UserPromptSubmit': [{'hooks': hooks('UserPromptSubmit')}],
                  'PreToolUse': [{'matcher': '*', 'hooks': hooks('PreToolUse')},
                                 {'matcher': 'Agent|Skill', 'hooks': [{'type': 'command', 'command': guard_command()}]}],
                  'Stop': [{'hooks': hooks('Stop')}], 'SubagentStop': [{'hooks': hooks('SubagentStop')}]},
        'permissions': {'deny': ['Bash(claude:*)', 'Bash(~/.local/bin/claude:*)', f'Bash({CLAUDE}:*)',
                                 *[f'{tool}({path})' for path in absolute for tool in ('Edit', 'Write')]]}})


def claude(*args, timeout=COMMAND_TIMEOUT, cwd=None):
    return subprocess.run([str(CLAUDE), *args], capture_output=True, text=True, timeout=timeout, cwd=cwd)


def agents():
    return json.loads(claude('agents', '--json').stdout)


def gate_size(root):
    path = root / 'gate.log'
    return path.stat().st_size if path.exists() else 0


def gate_lines(root, offset=0):
    path = root / 'gate.log'
    if not path.exists():
        return []
    with open(path, 'rb') as stream:
        stream.seek(offset)
        return [line.split() for line in stream.read().decode('utf-8', 'replace').splitlines() if line.strip()]


def hooks_seen(root, short_id, offset):
    deadline = time.monotonic() + HOOK_WAIT_SECONDS
    while True:
        events = {fields[1] for fields in gate_lines(root, offset) if len(fields) == 4 and fields[2].startswith(short_id)}
        if {'UserPromptSubmit', 'PreToolUse'} <= events:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


def launch(root, night, state, name, role, card, work_prompt, now):
    """확인 지시로 허가 훅이 붙었는지 본 뒤에만 일을 보낸다. 훅이 안 보이면 멈추고 None."""
    state['launching'] = {'name': name, 'at': now}
    save_state(root, night, state)
    offset = gate_size(root)
    model = ['--model', state['model']] if state.get('model') else []
    result = claude('--bg', '--name', name, *model, '--settings', night_settings(root), CHECK_PROMPT,
                    timeout=LAUNCH_TIMEOUT, cwd=SPOBLOCK)
    found = re.search(r'backgrounded · ([0-9a-f]{8})', result.stdout + result.stderr)
    short_id = found.group(1) if found else find_launched(name, now)
    if not short_id:
        raise RuntimeError(f'claude --bg did not start {name}: {(result.stdout + result.stderr).strip()[-300:]}')
    state['sessions'][short_id] = {'name': name, 'role': role, 'card': card, 'launched_at': now}
    state.pop('launching')
    save_state(root, night, state)
    if not hooks_seen(root, short_id, offset):
        claude('stop', short_id)
        state['sessions'][short_id]['failed'] = 'permit hooks did not run on the check prompt'
        return None
    send_after_turn(short_id, work_prompt)
    return short_id


def find_launched(name, now):
    deadline = time.monotonic() + LAUNCH_TIMEOUT
    while time.monotonic() < deadline:
        for entry in agents():
            if entry.get('name') == name and entry.get('startedAt', 0) / 1000 >= now - 5:
                return entry['id']
        time.sleep(2)
    return None


def send_after_turn(short_id, prompt):
    refresh = switcher_module('refresh')
    deadline = time.monotonic() + HOOK_WAIT_SECONDS
    while time.monotonic() < deadline and not refresh.completed(last_entry(short_id)):
        time.sleep(1)
    claude('--bg', '--resume', short_id, prompt, timeout=LAUNCH_TIMEOUT)


def session_id_of(short_id):
    return next((entry['sessionId'] for entry in agents() if entry.get('id') == short_id), short_id)


def last_entry(short_id):
    refresh = switcher_module('refresh')
    session = session_id_of(short_id)
    try:
        return refresh.last_message(PROJECTS, session)
    except refresh.SessionUnavailable:
        return None


def spawn(root, night, state, card, text, now):
    if not permit_alive(root, now):
        raise SystemExit('spawn refused: no live night permit')
    if state['stage'] != 'working':
        raise SystemExit(f'spawn refused: the night is {state["stage"]}, not working; do not hand out new work')
    if sum(1 for short_id, record in state['sessions'].items() if record['role'] == 'worker'
           and not record.get('failed') and working(short_id)) >= MAX_WORKERS:
        raise SystemExit(f'spawn refused: {MAX_WORKERS} workers are already working')
    number = 1 + sum(1 for record in state['sessions'].values() if record['role'] == 'worker')
    prompt = WORKER_PROMPT.format(card=card, folder=root / night, text=text)
    short_id = launch(root, night, state, f'night-{night}-w{number}', 'worker', card, prompt, now)
    if not short_id:
        raise SystemExit('spawn failed: the permit hooks did not run on the check prompt; the session was stopped')
    return f'spawned {short_id} night-{night}-w{number} for {card}'


def working(short_id):
    return not switcher_module('refresh').completed(last_entry(short_id))


def ours(state, entry):
    return (entry.get('id') in state['sessions'] and entry.get('kind') == 'background'
            and str(entry.get('name', '')).startswith('night-'))


def live_sessions(state, listing):
    return [entry['id'] for entry in listing if ours(state, entry) and entry.get('pid') and pid_alive(entry['pid'])]


def foreign_sessions(state, listing):
    """밤 시작 뒤 spoblock 아래에 생겼는데 이 장치가 띄우지 않은 세션. 끄지 않고 밤을 끝내는 근거로만 쓴다."""
    known = set(state['sessions']) | {state.get('launching', {}).get('name')}
    return [entry.get('name') or entry['id'] for entry in listing
            if entry.get('startedAt', 0) / 1000 >= state.get('started_at', float('inf'))
            and Path(entry.get('cwd', '/')).resolve().is_relative_to(SPOBLOCK.resolve())
            and entry.get('id') not in known and entry.get('name') not in known]


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def descendants(pid):
    rows = subprocess.run(['/bin/ps', '-axo', 'pid=,ppid=,lstart='], capture_output=True, text=True,
                          timeout=COMMAND_TIMEOUT).stdout.splitlines()
    children = {}
    for row in rows:
        fields = row.split(None, 2)
        if len(fields) == 3:
            children.setdefault(int(fields[1]), []).append((int(fields[0]), fields[2].strip()))
    found, queue = [], [pid]
    while queue:
        for child in children.get(queue.pop(), []):
            found.append(child)
            queue.append(child[0])
    return found


def stop_sessions(state, listing, keep=()):
    """이 장치의 세션만 claude stop하고, 멈추기 전에 적어 둔 자손 가운데 같은 프로세스로 살아 있는 것만 끝낸다."""
    for entry in listing:
        if not ours(state, entry) or entry['id'] in keep or not entry.get('pid'):
            continue
        recorded = descendants(entry['pid'])
        claude('stop', entry['id'])
        survivors = [(pid, started) for pid, started in recorded if process_start(pid) == started]
        for sent in (signal.SIGTERM, signal.SIGKILL):
            for pid, started in survivors:
                if process_start(pid) == started:
                    os.kill(pid, sent)
            deadline = time.monotonic() + STOP_GRACE_SECONDS
            while time.monotonic() < deadline and any(process_start(pid) == started for pid, started in survivors):
                time.sleep(0.2)


def process_start(pid):
    return subprocess.run(['/bin/ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True,
                          timeout=COMMAND_TIMEOUT).stdout.strip()


def turns_module():
    sys.path.insert(0, str(HERE))
    import turns
    return turns


def end_night(root, night, state, reason, now, wait=False):
    """허가를 지우고 이 장치의 세션을 멈춘 뒤, 모두 멈췄을 때만 고정을 푼다. 다 멈출 때까지 tick마다 다시 부른다."""
    revoke_permit(root)
    turns = turns_module()
    if state['stage'] != 'ending':
        state.update(stage='ending', end={'reason': reason, 'at': now})
        turns.close_commit(root, True)
    deadline = time.monotonic() + (STOP_GRACE_SECONDS * 3 if wait else 0)
    while True:
        listing = agents()
        stop_sessions(state, listing)
        live = live_sessions(state, agents())
        if not live or time.monotonic() >= deadline:
            break
        time.sleep(2)
    hand_back_phone(root, night, state, turns)
    if live:
        return f'ending ({reason}); still running: {", ".join(live)}'
    state['pin_release'] = unpin(root, state, live)
    state['stage'] = 'ended'
    turns.close_commit(root, False)
    return f'ended ({reason}); account pin: {state["pin_release"] or "none"}'


def hand_back_phone(root, night, state, turns):
    phone = turns.read(root, 'phone')
    holder = phone['holder']
    names = {record['name'] for record in state['sessions'].values()}
    if not holder or holder['name'] not in names or phone['recovery'] == 'restoring':
        return
    if not holder.get('folder'):
        turns.mark(root, 'phone', 'needed')
        return
    turns.mark(root, 'phone', 'restoring')
    start_restore(root, night, holder['folder'])


def start_restore(root, night, folder):
    (root / night).mkdir(parents=True, exist_ok=True)
    with open(root / night / 'restore-phone.log', 'a') as log:
        subprocess.Popen([sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--root', str(root),
                          'restore-phone', '--folder', folder], stdout=log, stderr=subprocess.STDOUT,
                         start_new_session=True)


def wake(root, night, state, now):
    """허가 훅이나 한도 오류, 끊김으로 멈춘 이 장치의 세션을 같은 멈춤마다 한 번만 깨운다."""
    if state['stage'] not in ('working', 'wrapping') or not permit_alive(root, now):
        return []
    refresh = switcher_module('refresh')
    listing = {entry['id']: entry for entry in agents()}
    last_gate = {fields[2]: fields[3] for fields in gate_lines(root) if len(fields) == 4}
    woken = []
    for short_id, record in state['sessions'].items():
        entry = listing.get(short_id)
        if record.get('failed') or not entry or not ours(state, entry):
            continue
        transcript = transcript_files(entry['sessionId'], SPOBLOCK)[0]
        if not transcript.exists() or state['woken'].get(short_id) == transcript.stat().st_size:
            continue
        idle = now - transcript.stat().st_mtime
        last = refresh.last_entry(transcript)
        if last_gate.get(entry['sessionId']) == 'stop' and idle >= PERMIT_WAKE_IDLE:
            why = 'permit'
        elif (refresh.is_limit_error(last) or refresh.is_interruption(last)) and idle >= LIMIT_WAKE_IDLE:
            why = 'limit or interruption'
        elif (record['role'] == 'coord' and refresh.completed(last) and not state.get('coord_done')
              and idle >= COORD_IDLE):
            state['coord_ends'] += 1
            if state['coord_ends'] > 1:
                state['coord_failed'] = True
                continue
            why = 'coordinator ended without done'
        else:
            continue
        state['woken'][short_id] = transcript.stat().st_size
        woken.append(f'{record["name"]}: {why}' if resume(root, state, short_id, entry)
                     else f'{record["name"]}: {why}, hooks did not run on the check prompt')
    return woken


def resume(root, state, short_id, entry):
    if entry.get('pid') and pid_alive(entry['pid']):
        claude('stop', short_id)
    offset = gate_size(root)
    claude('--bg', '--resume', short_id, CHECK_PROMPT, timeout=LAUNCH_TIMEOUT)
    if not hooks_seen(root, short_id, offset):
        claude('stop', short_id)
        state['sessions'][short_id]['failed'] = 'permit hooks did not run when it was woken'
        return False
    send_after_turn(short_id, CONTINUE_PROMPT)
    return True


def restore_phone(root, folder):
    """phone-test 2절의 멈춤 순서로 쓰는 앱을 되돌린다. 아무 사본도 지우지 않는다."""
    turns = turns_module()
    deadline = time.monotonic() + RESTORE_SECONDS
    state_path = folder / 'phone.json'
    if not folder.name or not state_path.exists() or json.loads(state_path.read_text())['ended']:
        print(f'nothing to restore in {folder}: no running phone test', flush=True)
        turns.release(root, 'phone')
        return 0
    phone = json.loads(state_path.read_text())
    sdk = Path(phone['sdk'])

    def run(*command):
        result = subprocess.run([str(part) for part in command], capture_output=True, text=True,
                                timeout=max(1.0, deadline - time.monotonic()))
        print(f'$ {" ".join(str(part) for part in command)}\n{result.stdout}{result.stderr}', flush=True)
        if result.returncode:
            raise RuntimeError(f'{command[1] if len(command) > 1 else command[0]} exited {result.returncode}')
        return result.stdout
    copies = [sys.executable, '-I', '-B', PHONE_TEST / 'copies.py', '--folder', folder]
    try:
        if 'phone ready' not in run(sys.executable, '-I', '-B', PHONE_TEST / 'adb_wait.py', '--sdk', sdk,
                                    '--timeout', 60):
            raise RuntimeError('the phone is not ready on adb')
        packages = run(sdk / 'platform-tools/adb', 'shell', 'pm', 'list', 'packages', phone['app'] + '.')
        names = [line.split(':', 1)[1].strip()[len(phone['app']) + 1:] for line in packages.splitlines()
                 if line.startswith('package:')]
        run(*copies, 'use', 'app')
        if names:
            run(*copies, 'remove', '--keep', *names)
        if 'restored and verified' not in run(*copies, 'end'):
            raise RuntimeError('copies.py end did not report restored and verified')
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        turns.mark(root, 'phone', 'needed')
        print(f'phone restore failed: {error}', flush=True)
        return 1
    turns.release(root, 'phone')
    return 0


if __name__ == '__main__':
    main()
