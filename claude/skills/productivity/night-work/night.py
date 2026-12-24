"""spoblock 밤 작업 장치. 켜 둔 밤에 개인 계정 사용률이 정한 한도 안에서 안전한 동안만 밤 세션에 짧은 허가를 내준다.

  night.py on | off              밤 작업을 켜거나 끈다
  night.py budget 30|all|auto    그 밤의 한도를 %p로 정하거나, 개인 계정 90%까지 쓰거나, 계산값으로 돌린다
  night.py status                켜짐, 이번 밤 한도와 지금 상태
  night.py install | uninstall   1분마다 도는 감시(launchd local.spoblock-night)를 꺼진 채 등록하거나 내린다
"""
import argparse
from contextlib import contextmanager, suppress
import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import plistlib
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
COORD_ENDED = 'coordinator ended without done'
# 한도를 올리거나 끈 밤을 되살리거나 다른 폴더의 허가로 세션을 띄우는 명령. 사용자만 부르고 밤 세션에는 막는다.
# 리허설 폴더의 세션은 그 폴더를 --root로 불러야 하므로 --root는 실제 밤 폴더의 세션에만 막는다.
USER_COMMANDS = ('on', 'budget', 'rehearse-permit', '--root')

PYTHON = '/opt/homebrew/opt/python@3.14/bin/python3.14'
PLIST = HOME / 'Library/LaunchAgents' / 'local.spoblock-night.plist'
DAY = 86400
START = datetime.time(1)
START_UNTIL = datetime.time(3, 30)
WRAP_AT = datetime.time(8, 30)
END_AT = datetime.time(8, 45)
IDLE_BEFORE_START = 1200
PIN_CONFIRM_SECONDS = 180
COMPANY_WAIT_SECONDS = 300
REREAD_REST_SECONDS = 1800
PAUSE_LIMIT = 1800
OFF_GRACE = 900
REREAD_BELOW = 180
REREAD_EVERY = 60
LATE_VALUE_GAP = 2
TICK_STALE = 180
GATE_KEEP_SECONDS = 14 * 86400
CAP = 90.0
WEEK_DAYS = 7
DAY_SHARE_DAYS = 7
SAME_RESET_SECONDS = DAY
KST = datetime.timezone(datetime.timedelta(hours=9))
# 달러/백만 토큰: 입력, 5분 캐시 쓰기, 1시간 캐시 쓰기, 캐시 읽기, 출력(공식 가격, 2026-12-24). 모르는 모델은 fable로 센다.
PRICES = {'fable': (8, 10, 16, 0.2, 40), 'opus': (4, 5, 8, 0.2, 20), 'sonnet': (2, 2.5, 4, 0.1, 10),
          'haiku': (0.1, 0.125, 0.2, 0.01, 0.5)}
# 평소 주간 한도 1%p의 값. 두 계정 세 구간에서 21.3, 21.5, 21.6달러어치로 쟀다(2026-12-24).
PRICE_PER_PERCENT = 21.0
# 연말 행사 동안 주간 한도는 절반만 줄어든다.
PROMO = (datetime.datetime(2026, 12, 22, 4, tzinfo=KST).timestamp(),
         datetime.datetime(2027, 1, 4, 9, tzinfo=KST).timestamp())
# 최근 2주(12-10~12-24) 가장 많이 쓴 세션 다섯이 허가 한 번에 쓴 최대(달러어치)와 그 허가 분. 허가가 끊기기 전에 훅을
# 통과한 응답은 끊긴 뒤에 끝나도 넣는다.
PEAK_PRICES = ((151.0, 10), (99.1, 6), (56.9, 3))
PERMIT_LONGEST = 600
PERMIT_SHORTEST = 60
ACTIVE = ('working', 'wrapping')
FINISHED = ('ended', 'skipped', 'failed')
STARTING = ('waiting', 'starting', 'pinning')
sys.path[:0] = [str(HERE), str(SWITCHER)]
import turns  # noqa: E402  같은 폴더의 차례 도구. 경로를 넣은 뒤에만 import된다.


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', type=Path, default=ROOT, help='밤 작업 기록 폴더')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('on', help='밤 작업을 켠다')
    commands.add_parser('off', help='밤 작업을 끈다')
    budget_parser = commands.add_parser('budget', help='그 밤의 한도')
    budget_parser.add_argument('value', help='1~90의 %%p, all, auto')
    commands.add_parser('status', help='켜짐과 이번 밤 한도')
    commands.add_parser('tick', help='launchd가 1분마다 부르는 감시')
    commands.add_parser('install', help='감시를 launchd에 꺼진 채 등록한다')
    commands.add_parser('uninstall', help='밤이 돌지 않을 때 감시를 내린다')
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
    if arguments.command == 'on':
        update_control(root, enabled=True, first_night=first_night(now))
        print('밤 작업 켜짐', flush=True)
    elif arguments.command == 'off':
        update_control(root, enabled=False)
        print('밤 작업 꺼짐', flush=True)
    elif arguments.command == 'budget':
        spoken = parse_spoken(arguments.value)
        night = spoken_night(now)
        update_control(root, spoken=None if spoken is None else {'value': spoken, 'night': night})
        print(f'{night} 밤 한도: {describe_spoken(spoken)}', flush=True)
    elif arguments.command == 'status':
        print(status_text(root, now), flush=True)
    elif arguments.command == 'restore-phone':
        sys.exit(restore_phone(root, arguments.folder.resolve()))
    elif arguments.command == 'tick':
        tick(root, now)
    elif arguments.command == 'install':
        print(install(root), flush=True)
    elif arguments.command == 'uninstall':
        print(uninstall(root, now), flush=True)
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
        if real_root(root):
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


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    switcher_module('storage').write_text(path, json.dumps(value, ensure_ascii=False, indent=1))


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


def first_night(now):
    """켠 뒤 처음 시작 창이 오는 밤. 그날 03:30이 지났으면 다음 날이다."""
    moment = local(now)
    day = moment.date() if moment.time() < START_UNTIL else moment.date() + datetime.timedelta(days=1)
    return day.isoformat()


def describe_spoken(spoken):
    return {None: '계산값', 'all': f'개인 계정 {CAP:.0f}%까지'}.get(spoken, f'{spoken}%p')


def spoken_for(control, night):
    spoken = control['spoken']
    return spoken['value'] if spoken and spoken['night'] == night else None


def status_text(root, now):
    control = load_control(root)
    night = night_of(now)
    state = load_state(root, night)
    tick_file = root / 'last-tick'
    last_tick = tick_file.stat().st_mtime if tick_file.exists() else None
    lines = []
    if control['enabled'] and (last_tick is None or now - last_tick > TICK_STALE):
        lines.append('감시가 돌지 않음: launchd local.spoblock-night을 확인하세요')
    week = state['weeks'][-1] if state.get('weeks') else None
    permit = root / 'permit'
    lines += [f'밤 작업: {"켜짐" if control["enabled"] else "꺼짐"}',
              f'{spoken_night(now)} 밤 한도: {describe_spoken(spoken_for(control, spoken_night(now)))}',
              f'지금 단계: {STAGES.get(state["stage"], state["stage"])}'
              + (f' ({"; ".join(state["waiting_for"])})' if state.get('waiting_for') else ''),
              f'허가 만료: {f"{local(permit.stat().st_mtime):%H:%M:%S}" if permit.exists() else "없음"}',
              f'한도 선: {week["limit"]:.1f}% (시작 {week["P0"]:.0f}%, 지금 {state.get("last_P", week["P0"]):.0f}%, '
              f'추정 {state.get("last_U", 0):.2f}%)' if week and 'limit' in week else '한도 선: 아직 없음',
              '이 장치의 세션: ' + (', '.join(record['name'] for record in state['sessions'].values()) or '없음'),
              turns.describe(root),
              f'마지막 감시: {f"{local(last_tick):%m-%d %H:%M:%S}" if last_tick else "없음"}', '']
    return '\n'.join(lines) + morning_report(root, night, state, now)


STAGES = {'waiting': '대기', 'starting': '시작 중', 'pinning': '시작 중(계정 고정 확인)', 'working': '일함',
          'wrapping': '마무리', 'ending': '끝내는 중', 'ended': '끝남', 'skipped': '건너뜀', 'failed': '실패'}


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
    """그 밤에 개인 계정 주간 한도에서 쓸 %p. daily는 남겨 둘 하루 낮 사용량(평소 기준 %p), company는 믿을 수 있는
    회사 값이거나 None."""
    t = (personal['resets_at'] - now) / DAY
    left = max(0.0, CAP - personal['percent'])
    company_share = 0.0
    if company:
        tc = (company['resets_at'] - now) / DAY
        company_share = max(0.0, CAP - company['percent']) * min(1.0, t / tc) + CAP * max(0.0, t - tc) / WEEK_DAYS
    nights = math.ceil((personal['resets_at'] - at(night, START)) / DAY)
    need = daily * usage_days(now, personal['resets_at'])
    return max(0.0, min(left, left + company_share - need)) / nights


def new_week(week, personal, now):
    return now > week['resets_at'] and personal['resets_at'] > week['resets_at'] + SAME_RESET_SECONDS


def start_week(personal, budget, spent_so_far, spoken_allowed):
    return {'P0': personal['percent'], 'resets_at': personal['resets_at'], 'spent_at_start': spent_so_far,
            'budget': budget, 'spoken_allowed': spoken_allowed}


def limit_line(week, spoken):
    if week['spoken_allowed'] and spoken == 'all':
        return CAP
    budget = spoken if week['spoken_allowed'] and spoken is not None else week['budget']
    return min(CAP, week['P0'] + budget)


def percent_price(now):
    return PRICE_PER_PERCENT * (2 if PROMO[0] <= now < PROMO[1] else 1)


def usage_days(start, end):
    """start부터 end까지 주간 한도가 줄어드는 날 수. 행사와 겹친 시간은 절반으로 센다."""
    overlap = max(0.0, min(end, PROMO[1]) - max(start, PROMO[0]))
    return (end - start - overlap / 2) / DAY


def response_price(message):
    usage = message['usage']
    model = next((name for name in PRICES if name in (message.get('model') or '')), 'fable')
    hour = (usage.get('cache_creation') or {}).get('ephemeral_1h_input_tokens') or 0
    counts = (usage.get('input_tokens') or 0, (usage.get('cache_creation_input_tokens') or 0) - hour, hour,
              usage.get('cache_read_input_tokens') or 0, usage.get('output_tokens') or 0)
    return sum(count * price for count, price in zip(counts, PRICES[model])) / 1e6


def estimate_usage(week, percent, spent_so_far, now):
    return max(percent + 1, week['P0'] + 1 + share(week, spent_so_far, now))


def share(week, spent_so_far, now):
    """이 장치가 그 주 시작부터 쓴 몫(%p)."""
    return (spent_so_far - week['spent_at_start']) / percent_price(now)


def wrapping_up(usage, limit, now):
    return permit_minutes(limit - usage, now) <= PEAK_PRICES[-1][1]


def over_limit(usage, limit, now):
    return permit_minutes(limit - usage, now) == 0


def rests(room, now):
    """시작할 때 10분 허가를 낼 수 없는 한도면 그 밤은 쉰다."""
    return permit_minutes(room - 1, now) < PEAK_PRICES[0][1]


def permit_minutes(room, now):
    """L - U 안에 최근 2주 최대 사용이 들어가는 가장 긴 허가 분."""
    return next((minutes for price, minutes in PEAK_PRICES if room * percent_price(now) >= price), 0)


def permit_expiry(now, personal, usage, limit, end_at):
    """값의 checked_at부터 L - U에 맞춘 계단 길이의 허가 만료 시각. 1분이 안 남으면 None. 맥 시계보다 앞선
    checked_at은 지금으로 본다."""
    expiry = min(min(personal['checked_at'], now) + permit_minutes(limit - usage, now) * 60, end_at,
                 now + PERMIT_LONGEST, personal['resets_at'])
    return expiry if expiry - now >= PERMIT_SHORTEST else None


def day_share(state, night):
    """남겨 둘 하루 낮 사용량(평소 기준 %p). 그 밤 01:00까지 최근 7일 모든 대화 기록에서 밤(01:00~08:45) 밖의 응답을
    가격으로 더해 7로 나눈다. 밤마다 한 번만 센다."""
    if 'day_share' not in state:
        end = at(night, START)
        start = end - DAY_SHARE_DAYS * DAY
        seen = {}
        for path in PROJECTS.rglob('*.jsonl'):
            if path.stat().st_mtime < start:
                continue
            with open(path, 'rb') as stream:
                for _, entry in responses(stream):
                    if entry and start <= stamp(entry) < end and not START <= local(stamp(entry)).time() < END_AT:
                        message = entry['message']
                        seen[message['id']] = max(seen.get(message['id'], 0), response_price(message))
        state['day_share'] = sum(seen.values()) / DAY_SHARE_DAYS / PRICE_PER_PERCENT
    return state['day_share']


def transcript_files(session_id):
    folder = switcher_module('refresh').project_folder(PROJECTS, str(SPOBLOCK))
    return [folder / f'{session_id}.jsonl', *sorted((folder / session_id / 'subagents').rglob('*.jsonl'))]


def spent(ledger, paths):
    """대화 기록에서 message.id마다 가장 큰 카운터를 공식 가격으로 센 값의 합. ledger의 읽은 위치와 메시지별 값을 이어 쓴다.
    읽은 위치보다 짧아진 기록은 처음부터 다시 읽는다(메시지별 가장 큰 값만 두므로 두 번 세지 않는다)."""
    offsets, seen = ledger.setdefault('offsets', {}), ledger.setdefault('seen', {})
    for path in paths:
        if not path.exists():
            continue
        with open(path, 'rb') as stream:
            offset = offsets.get(str(path), 0)
            stream.seek(offset if offset <= os.fstat(stream.fileno()).st_size else 0)
            for offsets[str(path)], entry in responses(stream):
                if entry:
                    message = entry['message']
                    seen[message['id']] = max(seen.get(message['id'], 0), response_price(message))
    return sum(seen.values())


def stamp(entry):
    return datetime.datetime.fromisoformat(entry['timestamp'].replace('Z', '+00:00')).timestamp()


def responses(stream):
    """완결된 줄마다 (그 줄 뒤 위치, 모델 응답 줄 또는 None)."""
    for line in iter(stream.readline, b''):
        if not line.endswith(b'\n'):
            return
        entry = json.loads(line) if b'"usage"' in line and b'"assistant"' in line else {}
        message = entry.get('message') or {}
        found = entry.get('type') == 'assistant' and message.get('id') and message.get('usage')
        yield stream.tell(), entry if found else None


def switcher_module(name):
    """전환기 모듈은 쓸 때 import한다. switcher는 python 3.10 이상이 필요하다."""
    return __import__(name)


def switcher_config():
    return read_json(SWITCHER_STATE / 'config.json')


def launchd_loaded():
    return subprocess.run(['/bin/launchctl', 'print', f'gui/{os.getuid()}/{LABEL}'], capture_output=True,
                          timeout=COMMAND_TIMEOUT).returncode == 0


def pin(root, state, now):
    """전환기가 밤 동안 개인 계정만 쓰게 preference.json을 바꾸고, 원래 내용을 state에 둔다. 원래 내용과 고정 표지를
    preference.json보다 먼저 디스크에 쓰고, 앞선 시도가 남긴 원래 내용은 그대로 쓴다."""
    if not launchd_loaded():
        raise RuntimeError(f'{LABEL} is not loaded in launchd; run night.py install before pinning')
    storage = switcher_module('storage')
    store = storage.State(SWITCHER_STATE)
    path = SWITCHER_STATE / 'preference.json'
    with store.lock('preference'):
        earlier = state.get('pin')
        original = earlier['original'] if earlier else path.read_text() if path.exists() else None
        state['pin'] = {'original': original, 'requested_at': now}
        save_state(root, night_of(now), state)
        write_json(root / 'pin.json', {'requested_at': now, 'night': night_of(now)})
        store.save('preference', {'preferred': switcher_config()['primary'], 'requested_at': now, 'immediate': True})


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


def real_root(root):
    return ROOT.exists() and root.samefile(ROOT)


def night_settings(root):
    def hook(command):
        # 훅이 실패하거나 시간을 넘기면 Claude Code는 통과시키는 것이 기본이라 막게 한다(Stop 계열에는 효과가 없다).
        return {'type': 'command', 'command': command, 'onFailure': 'block'}

    def hooks(event):
        return [hook(hook_command(root, event))]
    guarded = ('permit', 'gate.log', 'control.json', '*/state.json')
    absolute = [f'/{root / name}' for name in guarded]
    night_py = [f'python3 -I -B {home}/.claude/skills/night-work/night.py' for home in ('~', HOME)]
    refused = USER_COMMANDS if real_root(root) else tuple(name for name in USER_COMMANDS if name != '--root')
    return json.dumps({
        'hooks': {'UserPromptSubmit': [{'hooks': hooks('UserPromptSubmit')}],
                  'PreToolUse': [{'matcher': '*', 'hooks': hooks('PreToolUse')},
                                 {'matcher': 'Agent|Skill', 'hooks': [hook(guard_command())]}],
                  'Stop': [{'hooks': hooks('Stop')}], 'SubagentStop': [{'hooks': hooks('SubagentStop')}]},
        'permissions': {'deny': ['Bash(claude:*)', 'Bash(~/.local/bin/claude:*)', f'Bash({CLAUDE}:*)',
                                 *[f'Bash({command} {name}:*)' for command in night_py for name in refused],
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


def hooks_seen(root, session, offset):
    deadline = time.monotonic() + HOOK_WAIT_SECONDS
    while True:
        events = {fields[1] for fields in gate_lines(root, offset) if len(fields) == 4 and fields[2] == session}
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
    try:
        result = claude('--bg', '--name', name, *model, '--settings', night_settings(root), CHECK_PROMPT,
                        timeout=LAUNCH_TIMEOUT, cwd=SPOBLOCK)
        output = result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        output = f'timed out after {LAUNCH_TIMEOUT} seconds'
    found = re.search(r'backgrounded · ([0-9a-f]{8})', output)
    short_id = found.group(1) if found else find_launched(name, now)
    if not short_id:
        raise RuntimeError(f'claude --bg did not start {name}: {output.strip()[-300:]}')
    state['sessions'][short_id] = {'name': name, 'role': role, 'card': card, 'launched_at': now,
                                   'session': session_id_of(short_id)}
    state.pop('launching')
    save_state(root, night, state)
    if not check_then_send(root, state, short_id, offset, work_prompt, 'permit hooks did not run on the check prompt'):
        return None
    return short_id


def check_then_send(root, state, short_id, offset, prompt, failure):
    """적어 둔 길이 뒤에 그 세션의 허가 훅 두 줄이 생긴 뒤에만 일을 보낸다. 안 생기면 멈추고 False."""
    record = state['sessions'][short_id]
    if not hooks_seen(root, record['session'], offset):
        claude('stop', short_id)
        record['failed'] = failure
        return False
    send_after_turn(record['session'], short_id, prompt)
    return True


def find_launched(name, now):
    deadline = time.monotonic() + LAUNCH_TIMEOUT
    while time.monotonic() < deadline:
        for entry in agents():
            if entry.get('name') == name and entry.get('startedAt', 0) / 1000 >= now - 5:
                return entry['id']
        time.sleep(2)
    return None


def send_after_turn(session, short_id, prompt):
    refresh = switcher_module('refresh')
    deadline = time.monotonic() + HOOK_WAIT_SECONDS
    while time.monotonic() < deadline and not refresh.completed(last_entry(session)):
        time.sleep(1)
    claude('--bg', '--resume', short_id, prompt, timeout=LAUNCH_TIMEOUT)


def session_id_of(short_id):
    return next((entry['sessionId'] for entry in agents() if entry.get('id') == short_id), short_id)


def last_entry(session):
    transcript = transcript_files(session)[0]
    return switcher_module('refresh').last_entry(transcript) if transcript.exists() else None


def spawn(root, night, state, card, text, now):
    if not permit_alive(root, now):
        raise SystemExit('spawn refused: no live night permit')
    if state['stage'] != 'working':
        raise SystemExit(f'spawn refused: the night is {state["stage"]}, not working; do not hand out new work')
    if len(running_workers(state)) >= MAX_WORKERS:
        raise SystemExit(f'spawn refused: {MAX_WORKERS} workers are already working')
    number = 1 + sum(1 for record in state['sessions'].values() if record['role'] == 'worker')
    prompt = WORKER_PROMPT.format(card=card, folder=root / night, text=text)
    short_id = launch(root, night, state, f'night-{night}-w{number}', 'worker', card, prompt, now)
    if not short_id:
        raise SystemExit('spawn failed: the permit hooks did not run on the check prompt; the session was stopped')
    return f'spawned {short_id} night-{night}-w{number} for {card}'


def running_workers(state):
    refresh = switcher_module('refresh')
    return [record['name'] for record in state['sessions'].values() if record['role'] == 'worker'
            and not record.get('failed') and not refresh.completed(last_entry(record['session']))]


def ours(state, entry):
    return (entry.get('id') in state['sessions'] and entry.get('kind') == 'background'
            and str(entry.get('name', '')).startswith('night-'))


def live_sessions(state, listing):
    return [entry['id'] for entry in listing if ours(state, entry) and entry.get('pid')
            and turns.pid_alive(entry['pid'])]


def foreign_sessions(state, listing):
    """밤 시작 뒤 spoblock 아래에 생겼는데 이 장치가 띄우지 않은 세션. 끄지 않고 밤을 끝내는 근거로만 쓴다."""
    launching = state.get('launching')
    known = set(state['sessions']) | ({launching['name']} if launching else set())
    return [entry.get('name') or entry['sessionId'] for entry in listing
            if entry.get('startedAt', 0) / 1000 >= state.get('started_at', float('inf'))
            and Path(entry.get('cwd', '/')).resolve().is_relative_to(SPOBLOCK.resolve())
            and entry.get('id') not in known and entry.get('name') not in known]


def process_tree():
    rows = subprocess.run(['/bin/ps', '-axo', 'pid=,ppid=,lstart='], capture_output=True, text=True,
                          timeout=COMMAND_TIMEOUT, env=turns.ps_environment()).stdout.splitlines()
    children = {}
    for row in rows:
        fields = row.split(None, 2)
        if len(fields) == 3:
            children.setdefault(int(fields[1]), []).append((int(fields[0]), fields[2].strip()))
    return children


def descendants(children, pid):
    found, queue = [], [pid]
    while queue:
        for child in children.get(queue.pop(), []):
            found.append(child)
            queue.append(child[0])
    return found


def stop_sessions(state, listing, keep=()):
    """이 장치의 세션만 claude stop하고, 멈추기 전에 적어 둔 자손 가운데 같은 프로세스로 살아 있는 것만 끝낸다."""
    targets = [entry for entry in listing if ours(state, entry) and entry['id'] not in keep and entry.get('pid')]
    if not targets:
        return
    children = process_tree()
    recorded = [child for entry in targets for child in descendants(children, entry['pid'])]
    for entry in targets:
        claude('stop', entry['id'])
    survivors = [(pid, started) for pid, started in recorded if turns.process_start(pid) == started]
    for sent in (signal.SIGTERM, signal.SIGKILL):
        survivors = [(pid, started) for pid, started in survivors if turns.process_start(pid) == started]
        for pid, _ in survivors:
            with suppress(ProcessLookupError):
                os.kill(pid, sent)
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        while time.monotonic() < deadline and any(turns.process_start(pid) == started for pid, started in survivors):
            time.sleep(0.2)


def end_night(root, night, state, reason, now, wait=False):
    """허가를 지우고 이 장치의 세션을 멈춘 뒤, 모두 멈췄을 때만 고정을 푼다. 다 멈출 때까지 tick마다 다시 부른다.
    끝낸 때의 셈은 단계를 끝내는 중으로 바꾼 뒤에 하므로, 셈이 실패해도 다음 tick이 멈춤과 풀기를 잇는다."""
    revoke_permit(root)
    if state['stage'] != 'ending':
        state.update(stage='ending', end={'reason': reason, 'at': now})
        turns.close_commit(root, True)
        ledger = state.setdefault('spent', {})
        state['end'].update(spent=spent(ledger, session_transcripts(state)), calls=len(ledger.get('seen', {})))
    deadline = time.monotonic() + (STOP_GRACE_SECONDS * 3 if wait else 0)
    while True:
        listing = agents()
        stop_sessions(state, listing)
        live = live_sessions(state, agents())
        if not live or time.monotonic() >= deadline:
            break
        time.sleep(2)
    hand_back_phone(root, night, state)
    if live:
        return f'ending ({reason}); still running: {", ".join(live)}'
    unpin(root, state, live)
    state['stage'] = 'failed' if state.get('failed') else 'ended'
    turns.close_commit(root, False)
    return f'{state["stage"]} ({reason}); account pin: {pin_status(state)}'


def pin_status(state):
    if not state.get('pin'):
        return 'none'
    return state['pin'].get('released') or ('held' if pin_held(state) else 'released')


def hand_back_phone(root, night, state):
    phone = turns.read(root, 'phone')
    holder = phone['holder']
    if not holder or holder['session'] not in our_session_ids(state) or phone['recovery'] == 'restoring':
        return
    if not holder.get('folder'):
        turns.mark(root, 'phone', 'needed')
        return
    start_restore(root, night, holder['folder'])


def our_session_ids(state):
    return {record.get('session') for record in state['sessions'].values()}


def start_restore(root, night, folder):
    turns.mark(root, 'phone', 'restoring')
    (root / night).mkdir(parents=True, exist_ok=True)
    with open(root / night / 'restore-phone.log', 'a') as log:
        subprocess.Popen([sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--root', str(root),
                          'restore-phone', '--folder', folder], stdout=log, stderr=subprocess.STDOUT,
                         start_new_session=True)


def wake(root, night, state, now, only=None):
    """허가 훅이나 한도 오류, 끊김으로 멈춘 이 장치의 세션을 같은 멈춤마다 한 번만 깨운다. only가 있으면 그 세션만."""
    if state['stage'] not in ACTIVE or not permit_alive(root, now):
        return []
    refresh = switcher_module('refresh')
    listing = {entry['id']: entry for entry in agents() if 'id' in entry}
    last_gate = {fields[2]: fields[3] for fields in gate_lines(root) if len(fields) == 4}
    woken = []
    for short_id, record in state['sessions'].items():
        entry = listing.get(short_id)
        if record.get('failed') or not entry or not ours(state, entry) or only is not None and short_id not in only:
            continue
        transcript = transcript_files(record['session'])[0]
        if not transcript.exists() or state['woken'].get(short_id) == transcript.stat().st_size:
            continue
        idle = now - transcript.stat().st_mtime
        last = refresh.last_entry(transcript)
        if last_gate.get(record['session']) == 'stop' and idle >= PERMIT_WAKE_IDLE:
            why = 'permit'
        elif (refresh.is_limit_error(last) or refresh.is_interruption(last)) and idle >= LIMIT_WAKE_IDLE:
            why = 'limit or interruption'
        elif (record['role'] == 'coord' and refresh.completed(last) and not state.get('coord_done')
              and idle >= COORD_IDLE):
            if state['coord_ends']:
                state['failed'] = 'the coordinator ended twice without done'
                continue
            why = COORD_ENDED
        else:
            continue
        woken.append((short_id, entry, why, transcript.stat().st_size))
    return resume(root, state, woken)


def resume(root, state, woken):
    """멈춘 세션마다 확인 지시를 먼저 다 보내고, 훅 두 줄이 생긴 세션에만 이어하기 지시를 보낸다. 확인 지시가 나간
    멈춤만 깨운 것으로 적으므로, 그 전에 실패하면 다음 tick이 다시 깨운다."""
    offset = gate_size(root)
    for short_id, entry, why, size in woken:
        if entry.get('pid') and turns.pid_alive(entry['pid']):
            claude('stop', short_id)
        claude('--bg', '--resume', short_id, CHECK_PROMPT, timeout=LAUNCH_TIMEOUT)
        state['woken'][short_id] = size
        if why == COORD_ENDED:
            state['coord_ends'] += 1
    lines = [f'{state["sessions"][short_id]["name"]}: {why}'
             + ('' if check_then_send(root, state, short_id, offset, CONTINUE_PROMPT,
                                      'permit hooks did not run when it was woken')
                else ', hooks did not run on the check prompt') for short_id, entry, why, _ in woken]
    if any(state['sessions'][short_id]['role'] == 'coord' and state['sessions'][short_id].get('failed')
           for short_id, *_ in woken):
        state['failed'] = 'permit hooks did not run when the coordinator was woken'
    return lines


def restore_phone(root, folder):
    """phone-test 2절의 멈춤 순서로 쓰는 앱을 되돌린다. 아무 사본도 지우지 않는다. 어떤 실패든 폰 차례를 복구 필요로 둔다."""
    deadline = time.monotonic() + RESTORE_SECONDS
    state_path = folder / 'phone.json'

    def run(*command):
        result = subprocess.run([str(part) for part in command], capture_output=True, text=True,
                                timeout=max(1.0, deadline - time.monotonic()))
        print(f'$ {" ".join(str(part) for part in command)}\n{result.stdout}{result.stderr}', flush=True)
        if result.returncode:
            raise RuntimeError(f'{command[1] if len(command) > 1 else command[0]} exited {result.returncode}')
        return result.stdout
    copies = [sys.executable, '-I', '-B', PHONE_TEST / 'copies.py', '--folder', folder]
    try:
        if not folder.name or not state_path.exists() or json.loads(state_path.read_text())['ended']:
            print(f'nothing to restore in {folder}: no running phone test', flush=True)
            turns.release(root, 'phone')
            return 0
        phone = json.loads(state_path.read_text())
        sdk = Path(phone['sdk'])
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
    except Exception as error:
        turns.mark(root, 'phone', 'needed')
        print(f'phone restore failed: {type(error).__name__}: {error}', flush=True)
        notify('밤 작업 폰 되돌리기 실패', f'{folder.name}: {type(error).__name__}')
        return 1
    turns.release(root, 'phone')
    return 0


def tick(root, now):
    """1분마다 한 번: 사용률 기록, 허가와 단계, 끝내기, 남은 고정 풀기, 시작, 깨우기, 보고. 단계마다 실패를 따로 잡는다.
    허가는 govern이 이번 tick에 읽은 값으로만 쓰므로 어느 단계가 실패해도 늘지 않는다."""
    with night_lock(root, blocking=False) as held:
        if not held:
            return
        (root / 'last-tick').touch()
        night = night_of(now)
        state = load_state(root, night)
        control = load_control(root)
        context = {}
        saved = json.dumps(state)
        for step in (observe, govern, release_orphan_pin, start, wake_step, report_step):
            try:
                step(root, night, state, control, now, context)
            except Exception as error:
                log(root, night, f'{step.__name__} failed: {type(error).__name__}: {error}')
                notify_once(state, f'error:{step.__name__}:{type(error).__name__}', '밤 작업 감시 오류',
                            f'{step.__name__}: {type(error).__name__}')
            finally:
                if json.dumps(state) != saved:
                    save_state(root, night, state)
                    saved = json.dumps(state)


def log(root, night, text):
    (root / night).mkdir(parents=True, exist_ok=True)
    with open(root / night / 'tick.log', 'a') as stream:
        stream.write(f'{datetime.datetime.now():%m-%d %H:%M:%S} {text}\n')


def notify_once(state, key, title, message):
    if key in state.setdefault('notified', []):
        return
    state['notified'].append(key)
    notify(title, message)


def notify(title, message):
    try:
        switcher_module('switcher').notify(title, message)
    except Exception:
        pass


def observe(root, night, state, control, now, context):
    context['runtime'] = read_json(SWITCHER_STATE / 'runtime.json')
    context['accounts'] = read_accounts(context['runtime'], switcher_config(), now)
    end = state.get('end')
    personal = context['accounts']['personal']
    if end and personal and personal['checked_at'] > end['at'] and 'after_end' not in state:
        state['after_end'] = personal
    prune_gate_log(root, now)


def prune_gate_log(root, now):
    path = root / 'gate.log'
    if not path.exists():
        return
    with open(path, 'rb') as stream:
        first = stream.readline().split()
    if first and float(first[0]) < now - GATE_KEEP_SECONDS:
        lines = gate_lines(root)
        kept = [' '.join(fields) for fields in lines if float(fields[0]) >= now - GATE_KEEP_SECONDS]
        (root / 'gate.log').write_text(''.join(line + '\n' for line in kept))


def govern(root, night, state, control, now, context):
    if state['stage'] == 'ending':
        end_night(root, night, state, state['end']['reason'], now)
        return
    if state['stage'] not in ACTIVE:
        return
    if not permit_alive(root, now) and not state.get('paused_since'):
        state['paused_since'] = now
        state['pauses'] = state.get('pauses', 0) + 1
    if not control['enabled']:
        state.setdefault('off_at', now)
    else:
        state.pop('off_at', None)
    found = next(end_reasons(root, night, state, control, now), None) or measure_and_permit(
        root, night, state, control, now, context)
    if found:
        reason, alert = found
        if alert:
            notify_once(state, 'early-end', '밤 작업을 일찍 끝냄', reason)
        end_night(root, night, state, reason, now)


def measure_and_permit(root, night, state, control, now, context):
    """사용량을 세어 그 값으로만 끝낼 까닭을 보고, 없으면 허가를 낸다. 끝낼 까닭과 알릴지, 없으면 None."""
    runtime, personal, company = context['runtime'], context['accounts']['personal'], context['accounts']['company']
    spent_so_far = spent(state.setdefault('spent', {}), session_transcripts(state))
    weeks = state['weeks']
    if personal and new_week(weeks[-1], personal, now):
        budget = night_budget(now, night, personal, company, day_share(state, night))
        weeks.append(start_week(personal, budget, spent_so_far, False))
    week = weeks[-1]
    if personal:
        state['last_P'] = personal['percent']
    limit = limit_line(week, spoken_for(control, night))
    percent = state.get('last_P', week['P0'])
    usage = estimate_usage(week, percent, spent_so_far, now)
    week.update(limit=limit, max_P=max(week.get('max_P', 0), percent), max_U=max(week.get('max_U', 0), usage))
    state['last_U'] = usage
    listing = agents()
    found = next(measured_end_reasons(state, now, company, listing, percent, usage, limit), None)
    if found:
        return found
    if state['stage'] == 'working' and (not control['enabled'] or local(now).time() >= WRAP_AT
                                        or wrapping_up(usage, limit, now)):
        state['stage'] = 'wrapping'
        turns.close_commit(root, True)
    if not control['enabled']:
        stop_sessions(state, listing, keep=commit_holders(root, state))
    if issue_permit(root, night, state, runtime, personal, usage, limit, now):
        state['paused_since'] = None
    remaining = (root / 'permit').stat().st_mtime - now if (root / 'permit').exists() else 0
    if remaining < REREAD_BELOW and now - state.get('usage_requested_at', 0) >= REREAD_EVERY:
        request_usage(state, now)
    mine, risen = share(week, spent_so_far, now), percent - week['P0']
    if abs(mine - risen) > LATE_VALUE_GAP:
        notify_once(state, 'late-value', '밤 작업', f'이 장치가 쓴 몫 {mine:.1f}%p와 사용률 오름 {risen:.0f}%p가 '
                    f'{LATE_VALUE_GAP}%p 넘게 다릅니다. 값이 늦거나, 다른 세션이 쓰거나, 환산이 낡았을 수 있습니다')


def end_reasons(root, night, state, control, now):
    """사용량과 세션 목록 없이 정해지는 끝낼 까닭과 알릴지를 순서대로 낸다. 셈이 실패해도 밤이 끝나도록 셈보다 먼저 본다."""
    if now >= at(night, END_AT):
        yield 'the night ended at 08:45', False
    if not control['enabled'] and (not commit_holders(root, state) or now - state['off_at'] >= OFF_GRACE):
        yield 'turned off', False
    if state.get('coord_done') and not running_workers(state):
        yield 'the coordinator finished', False
    if not pin_held(state):
        yield 'the account pin was released', True
    if state.get('paused_since') and now - state['paused_since'] >= PAUSE_LIMIT:
        yield 'paused for 30 minutes', True
    if state.get('failed'):
        yield state['failed'], True


def measured_end_reasons(state, now, company, listing, percent, usage, limit):
    """이번 tick에 센 사용량과 세션 목록으로 정해지는 끝낼 까닭과 알릴지."""
    if over_limit(usage, limit, now):
        yield f'reached the limit line {limit:.1f}% (P {percent:.0f}, U {usage:.2f})', False
    if company_rose(state, company):
        yield 'the company account usage rose during the night', True
    foreign = foreign_sessions(state, listing)
    if foreign:
        yield 'a session this device did not start appeared under spoblock: ' + ', '.join(foreign), True


def issue_permit(root, night, state, runtime, personal, usage, limit, now):
    """고정이 그대로이고 막히지 않은 값을 읽었을 때만 허가를 쓴다. 쓴 만료 시각이나 None. 그 값이 1분짜리 허가도
    받치지 못하면 앞서 낸 더 긴 허가를 지운다."""
    if not personal or personal['blocked'] or not pin_held(state) or not pin_confirmed(runtime, state):
        return None
    expiry = permit_expiry(now, personal, usage, limit, at(night, END_AT))
    if expiry:
        write_permit(root, expiry)
    else:
        revoke_permit(root)
    return expiry


def commit_holders(root, state):
    holder = turns.read(root, 'commit')['holder']
    return [short_id for short_id, record in state['sessions'].items()
            if holder and holder['session'] == record.get('session')]


def company_rose(state, company):
    """시작 때 회사 값이 없었으면 처음 읽힌 회사 값을 기준으로 둔다."""
    before = state.get('company0')
    if not company:
        return False
    if not before or company['resets_at'] > before['resets_at'] + SAME_RESET_SECONDS:
        state['company0'] = company
        return False
    return company['percent'] > before['percent']


def session_transcripts(state):
    return [path for record in state['sessions'].values() if record.get('session')
            for path in transcript_files(record['session'])]


def request_usage(state, now):
    switcher_module('storage').State(SWITCHER_STATE).save('usage_request', {'requested_at': now})
    state['usage_requested_at'] = now


def release_orphan_pin(root, night, state, control, now, context):
    """감시가 풀기 전에 죽었던 밤의 고정을, 그 밤의 세션이 모두 멈췄을 때 푼다. 날짜가 바뀌도록 끝나지 않은 밤은
    govern이 더 보지 않으므로 여기서 끝낸다."""
    marker = read_json(root / 'pin.json')
    if not marker:
        return
    owner_night = marker['night']
    owner = state if owner_night == night else load_state(root, owner_night)
    try:
        if owner is not state and owner['stage'] in (*ACTIVE, 'ending'):
            end_night(root, owner_night, owner, 'the night ended at 08:45', now)
        elif owner['stage'] in FINISHED or (now >= at(owner_night, END_AT)
                                            and owner['stage'] not in (*ACTIVE, 'ending')):
            unpin(root, owner, live_sessions(owner, agents()))
    finally:
        if owner is not state:
            save_state(root, owner_night, owner)


def start(root, night, state, control, now, context):
    if state['stage'] not in STARTING or now < at(night, START):
        return
    if not control['enabled']:
        if state['stage'] == 'pinning':
            back_to_waiting(root, state)
        return
    if state['stage'] == 'waiting' and night < control.get('first_night', night):
        return
    if now >= at(night, START_UNTIL):
        if state.get('pin'):
            unpin(root, state, [])
        reason = ('; '.join(state.get('waiting_for') or []) or state.get('rest_reason')
                  or ('no tick ran between 01:00 and 03:30' if 'waiting_for' not in state else 'not ready by 03:30'))
        state.update(stage='skipped', skip_reason=reason)
        notify_once(state, 'skipped', '밤 작업을 건너뜀', reason)
        return
    accounts = context['accounts']
    if state['stage'] == 'waiting':
        state['waiting_for'] = start_blockers(root, now)
        if state['waiting_for']:
            return
        phone = turns.read(root, 'phone')
        if phone['recovery'] == 'needed' and phone['holder'].get('folder'):
            start_restore(root, night, phone['holder']['folder'])
        request_usage(state, now)
        state['stage'] = 'starting'
    elif state['stage'] == 'starting':
        begin_week(root, night, state, control, now, accounts)
    else:
        launch_coordinator(root, night, state, control, now, context)


def begin_week(root, night, state, control, now, accounts):
    personal, company = accounts['personal'], accounts['company']
    requested_at = state['usage_requested_at']
    if not personal or personal['checked_at'] <= requested_at:
        return
    if not company or company['checked_at'] <= requested_at:
        if now - requested_at < COMPANY_WAIT_SECONDS:
            return
        company = None
        notify_once(state, 'no-company', '밤 작업', '회사 계정 값이 오지 않아 회사 몫을 0으로 계산했습니다')
    budget = night_budget(now, night, personal, company, day_share(state, night))
    # 말로 정한 한도는 초기화 전까지만 쓰므로, 그 밤 01:00 뒤에 시작한 주에서는 쓰지 않는다.
    week = start_week(personal, budget, 0, personal['resets_at'] - WEEK_DAYS * DAY <= at(night, START))
    room = limit_line(week, spoken_for(control, night)) - personal['percent']
    if rests(room, now):
        state['rest_reason'] = f'tonight budget {room:.1f}%p cannot carry a 10-minute permit'
        if now - requested_at >= REREAD_REST_SECONDS:
            request_usage(state, now)
        return
    blockers = start_blockers(root, now)
    if blockers:
        state.update(stage='waiting', waiting_for=blockers)
        return
    state.update(weeks=[week], company0=company, users_at_start=user_sessions(state, agents()))
    state.pop('rest_reason', None)
    pin(root, state, now)
    state['stage'] = 'pinning'


def launch_coordinator(root, night, state, control, now, context):
    if not pin_confirmed(context['runtime'], state):
        if now - state['pin']['requested_at'] >= PIN_CONFIRM_SECONDS:
            back_to_waiting(root, state)
            notify_once(state, 'pin-unconfirmed', '밤 작업', '계정 고정을 확인하지 못해 다시 시도합니다')
        return
    blockers = start_blockers(root, now)
    if blockers:
        back_to_waiting(root, state, waiting_for=blockers)
        return
    personal = context['accounts']['personal']
    week = state['weeks'][-1]
    if personal and new_week(week, personal, now):
        back_to_waiting(root, state)
        return
    week['limit'] = limit_line(week, spoken_for(control, night))
    usage = personal and estimate_usage(week, personal['percent'], week['spent_at_start'], now)
    if not issue_permit(root, night, state, context['runtime'], personal, usage, week['limit'], now):
        return
    state.update(stage='working', started_at=now)
    folder = root / night
    try:
        launched = launch(root, night, state, f'night-{night}-coord', 'coord', None, COORD_PROMPT.format(folder=folder),
                          now)
    except Exception:
        state['failed'] = 'the coordinator did not start'
        raise
    if not launched:
        state['failed'] = 'the permit hooks did not run on the coordinator check prompt'
        notify_once(state, 'coord-hooks', '밤 작업 실패', state['failed'])
        end_night(root, night, state, state['failed'], now)


def back_to_waiting(root, state, **changes):
    unpin(root, state, [])
    state.pop('pin')
    state.update(stage='waiting', **changes)


def start_blockers(root, now):
    blockers = []
    if idle_seconds() < IDLE_BEFORE_START:
        blockers.append('the user used the Mac within 20 minutes')
    listing = agents()
    refresh = switcher_module('refresh')
    for entry in listing:
        if entry.get('kind') != 'interactive':
            continue
        name = entry.get('name') or entry['sessionId']
        if entry.get('status') == 'busy' and Path(entry.get('cwd', '/')).resolve().is_relative_to(HOME / 'git'):
            blockers.append(f'busy session {name}')
        elif refresh.ended_with_limit_error(PROJECTS, entry['sessionId'], user_transcript(refresh, entry)):
            blockers.append(f'session {name} stopped on a usage limit')
    for kind in turns.KINDS:
        data = turns.read(root, kind)
        if data['holder'] and not data['recovery']:
            blockers.append(f'{kind} turn held by {data["holder"]["name"]}')
    if daemon_running():
        blockers.append('a claude daemon is running')
    marker = read_json(root / 'pin.json')
    if marker and marker['night'] != night_of(now):
        blockers.append(f'the account pin of night {marker["night"]} is still held')
    return blockers


def user_transcript(refresh, entry):
    transcript = refresh.project_folder(PROJECTS, entry.get('cwd', '')) / f"{entry['sessionId']}.jsonl"
    return transcript if transcript.exists() else None


def idle_seconds():
    output = subprocess.run(['/usr/sbin/ioreg', '-c', 'IOHIDSystem'], capture_output=True, text=True,
                            timeout=COMMAND_TIMEOUT).stdout
    return int(re.search(r'"HIDIdleTime" = (\d+)', output).group(1)) / 1e9


def daemon_running():
    return subprocess.run(['/usr/bin/pgrep', '-f', 'claude daemon'], capture_output=True,
                          timeout=COMMAND_TIMEOUT).returncode == 0


def user_sessions(state, listing):
    return [{'session': entry.get('sessionId'), 'pid': entry.get('pid'), 'name': entry.get('name')}
            for entry in listing if entry.get('sessionId') not in our_session_ids(state)]


def wake_step(root, night, state, control, now, context):
    """끈 뒤에는 방금 멈춘 세션을 되살리지 않고, 놓을 때까지 기다리는 커밋 차례를 쥔 세션만 깨운다."""
    for line in wake(root, night, state, now, None if control['enabled'] else commit_holders(root, state)):
        log(root, night, f'woke {line}')


def report_step(root, night, state, control, now, context):
    if state['stage'] in FINISHED and 'users_at_end' not in state and 'users_at_start' in state:
        state['users_at_end'] = user_sessions(state, agents())
    if state['stage'] == 'waiting' or state.get('report_final'):
        return
    write_text(root / night / 'morning.md', morning_report(root, night, state, now))
    if (state['stage'] in FINISHED and (state.get('after_end') or not state.get('end'))
            and turns.read(root, 'phone')['recovery'] != 'restoring'):
        state['report_final'] = True


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def morning_report(root, night, state, now):
    folder = root / night

    def read(name):
        path = folder / name
        return (path.read_text().strip() if path.exists() else '') or '없음'
    first = [f'- 실패: {state["failed"]}'] if state.get('failed') else []
    if state['stage'] == 'skipped':
        first.append(f'- 건너뜀: {state.get("skip_reason")}')
    for kind, label in (('commit', '커밋'), ('phone', '폰')):
        data = turns.read(root, kind)
        if data['recovery']:
            first.append(f'- {label} 차례 {"복구 필요" if data["recovery"] == "needed" else "복구 중"}: '
                         f'{data["holder"]["name"]} {recovery_detail(kind, data, state, folder)}')
    if state.get('pin'):
        first.append(f'- 계정 고정: {pin_status(state)}')
    if state.get('end'):
        first.append(f'- 밤을 끝낸 까닭: {state["end"]["reason"]} ({local(state["end"]["at"]):%H:%M})')
    return '\n'.join([f'# {night} 밤 작업 아침 보고', '', '## 1. 먼저 알릴 것', *(first or ['- 없음']), '',
                      '## 2. 먼저 답할 것', read('questions.md'), '', '## 3. 폰으로 함께 할 것', read('hands.md'), '',
                      '## 4. 끝낸 카드', read('done.md'), '', '## 5. 쓴 한도', *usage_section(state), '',
                      '## 6. 사용자 세션', *user_section(state), ''])


def recovery_detail(kind, data, state, folder):
    if kind == 'phone':
        log_path = folder / 'restore-phone.log'
        last = log_path.read_text().strip().splitlines()[-1:] if log_path.exists() else []
        return f'폴더 {data["holder"].get("folder")}, 되돌리기 끝 줄: {last[0] if last else "없음"}'
    card = next((record.get('card') for record in state['sessions'].values()
                 if record.get('session') == data['holder']['session']), None)
    changed = subprocess.run(['git', '-C', str(SPOBLOCK), 'status', '--porcelain'], capture_output=True, text=True,
                             timeout=COMMAND_TIMEOUT).stdout.splitlines()
    unpushed = subprocess.run(['git', '-C', str(SPOBLOCK), 'rev-list', '--count', '@{upstream}..HEAD'],
                              capture_output=True, text=True, timeout=COMMAND_TIMEOUT).stdout.strip() or '미확인'
    return (f'카드 {card}, 바뀐 파일 {len(changed)}개, push 안 된 커밋 {unpushed}개. 마무리한 뒤 '
            f'`python3 -I -B ~/.claude/skills/night-work/turns.py release commit`')


def usage_section(state):
    if not state.get('weeks'):
        return ['- 밤을 시작하지 않았다']
    lines = []
    for index, week in enumerate(state['weeks']):
        last = index == len(state['weeks']) - 1
        after = state.get('after_end') if last else None
        after = after if after and after['resets_at'] <= week['resets_at'] + SAME_RESET_SECONDS else None
        measured = after['percent'] if after else week.get('max_P', week['P0'])
        judged = (verdict(measured, week['limit']) if 'limit' in week and (after or not last)
                  else '미확인(끝낸 뒤 이 주의 값 없음)')
        lines.append(f'- 주 {index + 1}: 한도 선 L {week.get("limit", 0):.1f}% = 시작값 P0 {week["P0"]:.0f}% + '
                     f'{"말로 정한 한도 또는 " if week["spoken_allowed"] else ""}계산 한도 {week["budget"]:.1f}%p, '
                     f'가장 큰 P {week.get("max_P", week["P0"]):.0f}%, U {week.get("max_U", 0):.2f}%, '
                     f'판정 값 {measured:.0f}%(실제 {measured:.0f}~{measured + 1:.0f}%) {judged}')
    if state.get('company0'):
        lines.append(f'- 회사 계정 밤 전 {state["company0"]["percent"]:.0f}%')
    lines.append(f'- 잠시 멈춤 {state.get("pauses", 0)}번')
    if state.get('end') and 'spent' not in state['end']:
        lines.append('- 끝낸 뒤 이 장치 세션의 모델 호출: 미확인(끝낼 때 대화 기록을 세지 못함)')
    elif state.get('end'):
        ledger = state.setdefault('spent', {})
        after_end = (spent(ledger, session_transcripts(state)) - state['end']['spent']) / percent_price(state['end']['at'])
        calls = len(ledger.get('seen', {})) - state['end']['calls']
        lines.append(f'- 끝낸 뒤 이 장치 세션의 모델 호출 {calls}번, 쓴 몫 {after_end:.2f}%p')
        lines.append(f'- 끝낸 뒤 고쳐진 다른 대화 기록 {others_after(state)}개')
    return lines


def verdict(percent, limit):
    if percent + 1 <= limit:
        return '통과'
    return '넘침' if percent > limit else '미확인'


def others_after(state):
    ours_paths = set(map(str, session_transcripts(state)))
    return sum(1 for path in PROJECTS.glob('*/*.jsonl')
               if str(path) not in ours_paths and path.stat().st_mtime > state['end']['at'])


def user_section(state):
    before, after = state.get('users_at_start'), state.get('users_at_end')
    if before is None or after is None:
        return ['- 대조할 목록이 아직 없다']
    now_by_session = {entry['session']: entry for entry in after}
    gone = [entry['name'] for entry in before if entry['session'] not in now_by_session]
    moved = [entry['name'] for entry in before if entry['session'] in now_by_session and entry['pid']
             and now_by_session[entry['session']]['pid'] != entry['pid']]
    return [f'- 시작 때 {len(before)}개, 끝낸 뒤 {len(after)}개', f'- 사라진 세션: {", ".join(gone) or "없음"}',
            f'- pid가 바뀐 세션: {", ".join(moved) or "없음"}']


def install(root):
    update_control(root, enabled=False)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        'Label': LABEL,
        'ProgramArguments': [PYTHON, '-I', '-B', str(Path(__file__).resolve()), '--root', str(root), 'tick'],
        'StartInterval': 60, 'RunAtLoad': True,
        'StandardOutPath': str(root / 'launchd.log'), 'StandardErrorPath': str(root / 'launchd.log')}))
    domain = f'gui/{os.getuid()}'
    subprocess.run(['/bin/launchctl', 'bootout', f'{domain}/{LABEL}'], capture_output=True, timeout=COMMAND_TIMEOUT)
    subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(PLIST)], check=True, timeout=COMMAND_TIMEOUT)
    return f'{LABEL} registered (night work off) -> {PLIST}'


def uninstall(root, now):
    night = night_of(now)
    state = load_state(root, night)
    if live_sessions(state, agents()):
        raise SystemExit('밤 작업이 도는 중입니다. `night.py off` 뒤 밤이 끝나면 다시 하세요')
    marker = read_json(root / 'pin.json')
    if marker:
        owner = load_state(root, marker['night'])
        unpin(root, owner, [])
        save_state(root, marker['night'], owner)
    subprocess.run(['/bin/launchctl', 'bootout', f'gui/{os.getuid()}/{LABEL}'], capture_output=True,
                   timeout=COMMAND_TIMEOUT)
    PLIST.unlink(missing_ok=True)
    return f'{LABEL} removed'


if __name__ == '__main__':
    main()
