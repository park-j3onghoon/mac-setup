"""spoblock 밤 작업 장치. 켜 둔 밤에 개인 계정 사용률이 정한 한도 안에서 안전한 동안만 밤 세션에 짧은 허가를 내준다.

  night.py on | off              밤 작업을 켜거나 끈다
  night.py budget 30|all|auto    그 밤의 한도를 %p로 정하거나, 개인 계정 90%까지 쓰거나, 계산값으로 돌린다
  night.py status                켜짐, 이번 밤 한도와 지금 상태
"""
import argparse
import datetime
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
SWITCHER = REPO / 'claude/account-switcher'
SWITCHER_STATE = Path(os.environ.get('ACCOUNT_SWITCHER_STATE_DIR') or REPO / 'private/claude/account-switcher')
HOME = Path.home()
ROOT = HOME / 'plans/spoblock-night/notes'
PROJECTS = HOME / '.claude/projects'
LABEL = 'local.spoblock-night'
COMMAND_TIMEOUT = 30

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
    else:
        print(status_text(root, now), flush=True)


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


if __name__ == '__main__':
    main()
