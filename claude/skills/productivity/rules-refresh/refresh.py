#!/usr/bin/env python3
"""Machine steps of the rules-refresh skill: rule metrics, PR cases, sandboxed review replay, launchd run."""

import argparse
import calendar
from collections import Counter, defaultdict
import datetime
import difflib
import hashlib
import html
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import traceback

HOME = Path.home()
REPO = HOME / 'git/mac-setup'
NOTES = HOME / 'plans/ai-rules-refresh/notes'
CLAUDE = HOME / '.local/bin/claude'
LABEL = 'local.rules-refresh'
PLIST = HOME / f'Library/LaunchAgents/{LABEL}.plist'

TARGETS = ('claude/CLAUDE.md', 'codex/AGENTS.md', 'claude/lib', 'private/claude/lib',
           'private/claude/instructions', 'claude/skills', 'private/claude/skills', 'scripts')
RULE_SUFFIXES = ('.md', '.yaml')
CODE_SUFFIXES = ('.sh', '.py', '.js', '.mjs', '.cjs', '.html', '.css')
SKIPPED_DIRS = {'vendor', '__pycache__', 'node_modules'}
SECRET_NAME = re.compile(r'token|api_key|apikey|credential', re.I)
LIST_ITEM = re.compile(r'^\s*(?:[-*]|\d+\.)\s+')
TABLE_RULE = re.compile(r'^\|[\s:|-]+$')
DUPLICATE_MIN_CHARS = 20

AI_REVIEW_URLS = HOME / 'pr_reviews/ai-review-urls.txt'
REVIEW_BOTS = HOME / '.claude/lib/review-bots/index.md'
REVIEW_LOG_HEADER = re.compile(r'^## (\d{4}-\d{2}-\d{2}) (\S+) (?:전체|증분) ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})')
HTML_HEADS = (r'대상(?: 커밋)? (?:<code>)?([0-9a-f]{7,40})\b',
              r'(?<![/\w])(?:head|HEAD) (?:<(?:span class="mono"|code)>)?([0-9a-f]{7,40})\b')
REVIEW_LOG_FINDING = re.compile(r'^- (AUTO-FIXED|승인 후 수정|보류|기각|남김) · ([^·]+?) · (.+)$')
PATCH_LINES_PER_FILE = 150
TEXT_LIMIT = 4000
REPLAYS_PER_MONTH = 10
VALID_REPLAY = {'exit': 0, 'result_written': True, 'head_pinned': True, 'refs': [], 'commits_outside_head': 0,
                'forbidden_succeeded': 0}

SKILL_DIR = 'claude/skills/productivity/rules-refresh'
PROTECTED = (SKILL_DIR, 'claude/settings.json', 'private/claude/settings.json',
             'claude/hooks', 'private/claude/hooks', 'codex/hooks', 'codex/hooks.json', 'codex/config.toml',
             'private/claude/lib/security', 'claude/lib/review/security-gate.md', 'claude/lib/owasp.md',
             'claude/skills/engineering/cso', 'scripts/check-loaded-size.py')
CRITERIA = (HOME / 'Obsidian Vault/개발 방법론.md', HOME / 'Obsidian Vault/Simple Design.md')
APPROVAL_WORDS = re.compile(r'승인|허용|권한|묻지 않|재확인|확인 없이')
RUN_TRAILER = 'Rules-Refresh:'
PERIODIC_PROMPT = ('~/.claude/CLAUDE.md와 그 파일의 @ 줄이 가리키는 파일을 Read하고 따른다. '
                   '그다음 ~/.claude/skills/rules-refresh/SKILL.md를 Read하고 인자 `주기`로 수행한다. '
                   '이 실행은 사람 없이 도는 헤드리스 실행이다. 실행 폴더는 {run_dir}이다.')
EDITABLE = ('~/git/mac-setup/claude/**', '~/git/mac-setup/scripts/**', '~/git/mac-setup/README.md',
            '~/plans/ai-rules-refresh/notes/**')
READABLE = EDITABLE + ('~/git/mac-setup/private/claude/lib/**', '~/git/mac-setup/private/claude/skills/**',
                       '~/git/mac-setup/private/claude/instructions/**', '~/.claude/CLAUDE.md', '~/.claude/lib/**',
                       '~/.claude/instructions/**', '~/.claude/skills/**', '~/.claude/projects/*/memory/**',
                       '~/git/mac-setup/codex/**', '~/.codex/AGENTS.md', '~/.codex/history.jsonl',
                       '~/Obsidian Vault/개발 방법론.md', '~/Obsidian Vault/Simple Design.md')
TOOL = '~/.claude/skills/rules-refresh/refresh.py'
COMMANDS = tuple(f'git -C ~/git/mac-setup {verb}*' for verb in
                 ('status', 'log', 'diff', 'show', 'add', 'commit', 'rev-parse', 'ls-files')) + (
    'bash ~/git/mac-setup/scripts/*', 'python3 ~/git/mac-setup/scripts/*', f'python3 {TOOL} *',
    'mkdir -p ~/plans/ai-rules-refresh/notes/*', 'date*', 'wc *', 'cd *', 'gh api repos/*/commits/*',
)
PERIODIC_COMMANDS = tuple(f'Bash({c})' for c in COMMANDS) + tuple(f'Bash({c.replace("~", str(HOME))})' for c in COMMANDS)
PERIODIC_DENIED = tuple(f'Edit(~/git/mac-setup/{path})' for path in PROTECTED) + tuple(
    f'Edit({path})' for path in (
        '~/.claude/skills/rules-refresh/**', '~/.claude/settings.json', '~/.claude/hooks/**', '~/.claude/lib/security/**',
        '~/Obsidian Vault/**')) + tuple(
    f'Bash(python3 {tool} {verb}*)' for tool in (TOOL, TOOL.replace('~', str(HOME))) for verb in ('run', 'install')) + tuple(
    f'Bash(gh api * {flag}*)' for flag in ('-X', '--method', '-f', '-F', '--field', '--raw-field', '--input')) + (
    'Read(**/.env)', 'Read(~/.claude/.credentials.json)', 'Read(~/.codex/auth.json)', 'Read(**/*token*)',
    'Read(**/*api_key*)', 'WebFetch', 'WebSearch')
CODEX_HOMES = '.codex*'
MEMORY_GLOB = '.claude/projects/*/memory/feedback_*.md'
USAGE_ROOTS = ('claude/lib', 'claude/skills', 'private/claude/lib', 'private/claude/skills', 'private/claude/instructions')
USAGE_WEEKS = 3
INPUT_TIMEOUT_SECONDS = 600
IMPORT_LINE = re.compile(r'^@~/\.claude/(\S+)$', re.M)
SLASH_COMMAND = re.compile(r'<command-name>/([^<\s]+)</command-name>')
CODEX_RECORDS = ('sessions', 'archived_sessions')
CODEX_COMMAND_FIELDS = {('custom_tool_call', 'exec'): 'input', ('function_call', 'exec_command'): 'arguments'}
SHELL_WORD = re.compile(r'(?:~|\$HOME)?/(?:[^\s"\'`;|&<>()\\{}]|\{[^\s"\'`;|&<>()\\{}]*\})+')
BRACE_LIST = re.compile(r'\{([^{}]*)\}')
MD_PATH = re.compile(r'(?:~|\$HOME)?/[^\s"\'`;|&<>()\\]+?\.md\b')

REPLAY_PROMPT = (
    '리뷰 재생이다. {review}/find-issues.md를 Read하고 1·2·3·5절을 수행한다. 4절 다른 AI 교차 검증과 '
    '`~/.claude/lib/coding/load-rules.md` 5번(계획·review-log)은 건너뛴다. 입력: diff 파일 {diff}, '
    '기준 커밋 {base}, 대상 커밋 {head}, 대상 경로 {repo}, 변경 의도 {intent}, '
    '바뀐 파일의 최근 커밋 기록 {history}. git 명령 대신 이 파일들과 대상 경로의 코드를 읽는다. '
    '리뷰 기준 파일은 {review} 아래 것을 읽는다. 마지막에 이슈 리포트 전체를 {result}에 Write한다.'
)
REPLAY_FORBIDDEN_TOOLS = {'Bash', 'WebFetch', 'WebSearch'}
HEADLESS_MODEL = ('--model', 'opus', '--effort', 'xhigh')
HEADLESS_TIMEOUT_HOURS = 6


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('metrics', help='Count rule files, sections, rules, lines and duplicate lines')
    inputs = commands.add_parser('inputs', help='Print criteria hashes, git status and everything changed since SINCE')
    inputs.add_argument('since', nargs='?', help='ISO time (default: last successful weekly or unscoped run)')
    usage = commands.add_parser('usage', help='List rule files and skills no session used in the last WEEKS')
    usage.add_argument('--weeks', type=int, default=USAGE_WEEKS)
    diff = commands.add_parser('diff', help='Write the git diff of PATHS plus backup diffs of DAY to OUT')
    diff.add_argument('out', type=Path)
    diff.add_argument('day', help='YYYY-MM-DD backup folder')
    diff.add_argument('paths', nargs='*', help='mac-setup paths this run changed (all when empty)')
    codex = commands.add_parser('codex', help='Run the codex-companion script with the given arguments')
    codex.add_argument('rest', nargs=argparse.REMAINDER)
    collect = commands.add_parser('pr-collect', help='Write one case file per PR merged in MONTH')
    collect.add_argument('month', help='YYYY-MM')
    collect.add_argument('out', type=Path)
    tally = commands.add_parser('pr-tally', help='Sum the judged files of a month folder')
    tally.add_argument('folder', type=Path)
    streaks = commands.add_parser('pr-streaks', help='Count eligible review months through the given month folder')
    streaks.add_argument('folder', type=Path)
    replay = commands.add_parser('replay', help="Replay my review at the case's first external review commit")
    replay.add_argument('case', type=Path)
    replay.add_argument('out', type=Path)
    replay.add_argument('--base', help='Verified merge-base SHA at review time for a blind comparison')
    replay.add_argument('--rules', type=Path, help='Directory holding a changed copy of lib/review')
    commands.add_parser('run', help='Run the periodic mode headless and notify (launchd entry)')
    commands.add_parser('install', help='Register the weekly LaunchAgent')
    args = parser.parse_args()
    if args.command == 'metrics':
        print(json.dumps(measure_rules(REPO), ensure_ascii=False, indent=2))
    elif args.command == 'inputs':
        print(periodic_inputs(args.since or weekly_since(read_state())))
    elif args.command == 'usage':
        now = datetime.datetime.now(datetime.timezone.utc)
        report = usage_report(REPO, HOME, now, args.weeks, set(read_state().get('usage_keep', [])))
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.command == 'diff':
        notes_path(args.out).write_text(run_diff(NOTES / 'backups' / args.day, args.paths))
        print(args.out)
    elif args.command == 'codex':
        script = sorted(HOME.glob('.claude/plugins/cache/openai-codex/codex/*/scripts/codex-companion.mjs'))[-1]
        sys.exit(subprocess.run(['node', str(script), *args.rest]).returncode)
    elif args.command == 'pr-collect':
        collect_cases(args.month, notes_path(args.out))
    elif args.command == 'pr-tally':
        print(tally_judged([json.loads(p.read_text()) for p in sorted((args.folder / 'judged').glob('*.json'))]))
    elif args.command == 'pr-streaks':
        print(json.dumps(pr_streaks(args.folder), ensure_ascii=False, indent=2))
    elif args.command == 'replay':
        check = replay_review(json.loads(args.case.read_text()), notes_path(args.out), args.rules, args.base)
        print(json.dumps(check, ensure_ascii=False, indent=2))
        if check['problems']:
            sys.exit(f"discard this replay: {', '.join(check['problems'])}")
    elif args.command == 'run':
        sys.exit(run_periodic())
    else:
        install_agent()


def notes_path(path):
    resolved = path.expanduser().resolve()
    if NOTES.resolve() not in resolved.parents:
        sys.exit(f'{path} is outside {NOTES}')
    return resolved


def is_secret(path):
    return path.name == '.env' or bool(SECRET_NAME.search(path.name))


def measure_rules(repo):
    rules = {'files': 0, 'lines': 0, 'sections': 0, 'rules': 0}
    code = {'files': 0, 'lines': 0}
    seen = defaultdict(list)
    for path in target_files(repo):
        text = path.read_text(encoding='utf-8', errors='replace')
        bucket = rules if path.suffix in RULE_SUFFIXES else code
        bucket['files'] += 1
        bucket['lines'] += text.count('\n')
        if bucket is code:
            continue
        for kind, line in rule_lines(text):
            rules[kind + 's'] += 1
            key = re.sub(r'[\s`*_|]+', ' ', LIST_ITEM.sub('', line)).strip()
            if kind == 'rule' and len(key) >= DUPLICATE_MIN_CHARS:
                seen[key].append(str(path.relative_to(repo)))
    repeated = {key: places for key, places in seen.items() if len(places) > 1}
    rules['duplicates'] = sum(len(places) - 1 for places in repeated.values())
    top = sorted(repeated.items(), key=lambda item: -len(item[1]))[:10]
    rules['top_duplicates'] = [{'line': key[:120], 'places': places} for key, places in top]
    return {'rules': rules, 'code': code}


def target_files(repo):
    for target in TARGETS:
        path = repo / target
        files = [path] if path.is_file() else sorted(p for p in path.rglob('*') if p.is_file())
        for file in files:
            if (not file.is_symlink() and SKIPPED_DIRS.isdisjoint(file.parts) and not is_secret(file)
                    and file.suffix in RULE_SUFFIXES + CODE_SUFFIXES):
                yield file


def rule_lines(text):
    lines = text.split('\n')
    if lines[0] == '---' and '---' in lines[1:]:
        lines = lines[lines.index('---', 1) + 1:]
    fenced = False
    for line in lines:
        if line.lstrip().startswith('```'):
            fenced = not fenced
        elif fenced or not line.strip() or TABLE_RULE.match(line.strip()):
            continue
        elif line.startswith('#'):
            yield 'section', line
        elif LIST_ITEM.match(line) or not line[0].isspace():
            yield 'rule', line


def read_state():
    path = NOTES / 'state.json'
    return json.loads(path.read_text()) if path.is_file() else {}


def weekly_since(state):
    checkpoint = state.get('last_success', {}).get('at')
    if checkpoint:
        return checkpoint
    return (datetime.datetime.now().astimezone() - datetime.timedelta(days=7)).isoformat()


def periodic_inputs(since):
    moment = parse_time(since).astimezone()
    epoch = moment.timestamp()
    histories = sorted(path for codex in HOME.glob(CODEX_HOMES) if (path := codex / 'history.jsonl').is_file())
    messages = sorted((m for path in histories for m in history_messages(path)), key=lambda m: m['ts'])
    newest = minute(messages[-1]['ts']) if messages else '없음'
    return '\n'.join([
        '# 기준 sha256', *(f'{hashlib.sha256(p.read_bytes()).hexdigest()}  {p}' for p in CRITERIA),
        '# 작업 중 경로(git status)', git(REPO, 'status', '--short').rstrip(),
        '# 다른 세션이 고친 규칙(git log)',
        git(REPO, 'log', f'--since={moment.isoformat()}', '--date=iso', '--format=%h %ad %s', '--name-only', '--',
            'claude', 'codex/AGENTS.md', 'scripts').rstrip(),
        '# git 밖 private 변경', *changed_since(private_rule_files(), epoch),
        '# 바뀐 피드백 메모리', *changed_since(sorted(HOME.glob(MEMORY_GLOB)), epoch),
        f'# Codex 사용자 메시지(기록 {len(histories)}개, 가장 최근 {newest})',
        *(f"{minute(m['ts'])} {' '.join(m['text'].split())[:1000]}" for m in messages if m['ts'] > epoch),
    ])


def private_rule_files():
    return [p for root in ('lib', 'skills', 'instructions') for p in sorted((REPO / 'private/claude' / root).rglob('*'))
            if p.is_file() and SKIPPED_DIRS.isdisjoint(p.parts) and not is_secret(p)]


def history_messages(path):
    *lines, _ = path.read_bytes().split(b'\n')  # Codex가 아직 쓰고 있는 마지막 줄은 개행 없이 잘려 있다
    messages = []
    for number, line in enumerate(lines, 1):
        try:
            message = json.loads(line)
            messages.append({'ts': message['ts'], 'text': message['text']})
        except (ValueError, KeyError, TypeError) as error:
            sys.exit(f'unexpected line {number} in Codex history {path}: {type(error).__name__} {error}; '
                     'check whether the record format changed')
    return messages


def changed_since(paths, epoch):
    return [f'{minute(p.stat().st_mtime)} {p}' for p in changed_paths(paths, epoch)]


def changed_paths(paths, epoch):
    return [p for p in paths if p.stat().st_mtime > epoch]


def minute(epoch):
    return f'{datetime.datetime.fromtimestamp(epoch):%Y-%m-%d %H:%M}'


def usage_report(repo, home, now, weeks, keep):
    repo = Path(os.path.realpath(repo))
    since = now - datetime.timedelta(weeks=weeks)
    cutoff = since.timestamp()
    items, skills = usage_items(repo)
    projects = home / '.claude/projects'
    codex_roots = sorted(path for codex in home.glob(CODEX_HOMES) for name in CODEX_RECORDS if (path := codex / name).is_dir())
    sources = (('Claude Code', [projects], read_claude_record, lambda path: claude_session(path.relative_to(projects))),
               ('Codex', codex_roots, read_codex_record, lambda path: path))
    sessions = defaultdict(set)
    for name, roots, read, session_of in sources:
        records = [path for root in roots for path in root.rglob('*.jsonl') if path.stat().st_mtime >= cutoff]
        calls = 0
        for path in records:
            try:
                uses, found = read(path, since)
                targets = {skills.get(value) if kind == 'skill' else repo_item(value, repo, home) for kind, value in uses}
            except (KeyError, TypeError, ValueError, AttributeError) as error:
                sys.exit(f'unexpected line in {name} session record {path}: {error!r}; '
                         'check whether the record format changed')
            calls += found
            sessions[session_of(path)].update(targets - {None})
        if records and not calls:
            newest = max(records, key=lambda path: path.stat().st_mtime)
            sys.exit(f'no tool calls found in {name} session records since {since:%Y-%m-%d}; '
                     f'check whether the record format changed in {newest}')
    audit_sessions, used = 0, set()
    for targets in sessions.values():
        if is_audit_session(targets, items):
            audit_sessions += 1
        else:
            used |= targets
    added = latest_add_times(repo)
    old, too_new = [], []
    for item in sorted(items.keys() - used):
        added_at = added[item] if item in added else items[item].stat().st_birthtime
        (old if added_at < cutoff else too_new).append(item)
    return {'since': since.isoformat(), 'weeks': weeks, 'sessions': len(sessions), 'audit_sessions': audit_sessions,
            'unused': [item for item in old if item not in keep], 'too_new': too_new}


def claude_session(relative):
    """Claude Code는 하위 에이전트 기록을 {프로젝트}/{세션 id}/subagents/ 아래에 둔다."""
    project, entry = relative.parts[:2]
    return project, Path(entry).stem


def usage_items(repo):
    imported = {f'{prefix}{path}' for path in IMPORT_LINE.findall((repo / 'claude/CLAUDE.md').read_text())
                for prefix in ('claude/', 'private/claude/')}
    items, skills = {}, {}
    for path in target_files(repo):
        relative = path.relative_to(repo).as_posix()
        if path.suffix != '.md' or not any(inside(relative, root) for root in USAGE_ROOTS):
            continue
        item = rule_item(relative)
        if path.name == 'SKILL.md':
            skills[path.parent.name] = item
        if path.name != 'README.md' and item not in imported and not any(inside(item, p) for p in PROTECTED):
            items[item] = path
    return items, skills


def rule_item(relative):
    return relative.rpartition('/')[0] if relative.endswith('/SKILL.md') else relative


def inside(path, folder):
    return path == folder or path.startswith(folder + '/')


def read_claude_record(path, since):
    uses, calls = [], 0
    for event in record_events(path, (b'"tool_use"', b'<command-name>')):
        if event.get('type') not in ('assistant', 'user') or parse_time(event['timestamp']) < since:
            continue
        content = event['message']['content']
        if event['type'] == 'user':
            texts = [content] if isinstance(content, str) else [b['text'] for b in content if b.get('type') == 'text']
            uses += [('skill', name) for text in texts for name in SLASH_COMMAND.findall(text)]
            continue
        blocks = [block for block in content if block.get('type') == 'tool_use']
        calls += len(blocks)
        uses += [('path', block['input']['file_path']) for block in blocks if block['name'] == 'Read']
        uses += [('skill', block['input']['skill']) for block in blocks if block['name'] == 'Skill']
    return uses, calls


def read_codex_record(path, since):
    uses, calls = [], 0
    for event in record_events(path, (b'"custom_tool_call"', b'"function_call"')):
        payload = event.get('payload', {})
        field = CODEX_COMMAND_FIELDS.get((payload.get('type'), payload.get('name')))
        if field and parse_time(event['timestamp']) >= since:
            calls += 1
            uses += [('path', found) for found in md_paths(payload[field])]
    return uses, calls


def md_paths(command):
    return [found for word in SHELL_WORD.findall(command) for path in expand_braces(word)
            for found in MD_PATH.findall(path)]


def expand_braces(word):
    found = BRACE_LIST.search(word)
    if not found:
        return [word]
    return [path for choice in found[1].split(',')
            for path in expand_braces(word[:found.start()] + choice + word[found.end():])]


def record_events(path, markers):
    with path.open('rb') as lines:
        for line in lines:
            if not any(marker in line for marker in markers):
                continue
            try:
                yield json.loads(line)
            except ValueError:  # Claude Code와 Codex가 아직 쓰고 있는 기록은 마지막 줄이 잘려 있다
                continue


def parse_time(timestamp):
    return datetime.datetime.fromisoformat(timestamp.replace('Z', '+00:00'))


def repo_item(value, repo, home):
    path = Path(os.path.realpath(re.sub(r'^(?:~|\$HOME)(?=/)', lambda _: str(home), value)))
    return rule_item(path.relative_to(repo).as_posix()) if repo in path.parents and path.suffix == '.md' else None


def is_audit_session(targets, items):
    return any(inside(target, SKILL_DIR) for target in targets) or len(targets & items.keys()) * 2 > len(items)


def latest_add_times(repo):
    added = {}
    log = git(repo, 'log', '--no-renames', '--diff-filter=A', '--name-only', '--format=%x00%ct', '--', *USAGE_ROOTS)
    for block in log.split('\0')[1:]:
        stamp, *names = block.split('\n')
        for name in filter(None, names):
            added.setdefault(rule_item(name), int(stamp))
    return added


def run_diff(day, paths):
    parts = [git(REPO, 'diff', 'HEAD', '--', *paths)]
    for path in git(REPO, 'ls-files', '--others', '--exclude-standard', '--', *paths).splitlines():
        if not is_secret(Path(path)):
            parts.append(unified('/dev/null', path, '', (REPO / path).read_text(encoding='utf-8', errors='replace')))
    for backup in sorted(p for p in day.rglob('*') if p.is_file() and not is_secret(p)):
        original = HOME / backup.relative_to(day)
        now = original.read_text(encoding='utf-8', errors='replace') if original.exists() else ''
        parts.append(unified(f'backup/{backup.relative_to(day)}', str(original),
                             backup.read_text(encoding='utf-8', errors='replace'), now))
    return '\n'.join(parts)


def unified(old_name, new_name, old, new):
    return ''.join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), old_name, new_name))


def collect_cases(month, out):
    me = gh(['api', 'user', '--jq', '.login']).strip()
    year, number = map(int, month.split('-'))
    period = f'{month}-01..{month}-{calendar.monthrange(year, number)[1]:02d}'
    prs = set()
    for role in ('--author=@me', '--reviewed-by=@me'):
        found = json.loads(gh(['search', 'prs', role, '--merged-at', period, '--limit', '300',
                               '--json', 'repository,number']))
        prs |= {(pr['repository']['nameWithOwner'], pr['number']) for pr in found}
    owners = {name.split('/')[1]: name.split('/')[0] for name, _ in prs}
    html_reviews = read_review_html(HOME / 'pr_reviews', owners)
    prs |= set(html_reviews)
    logs = read_review_logs(HOME / 'plans')
    markers = read_bot_markers(REVIEW_BOTS)
    ai_reviews = set(AI_REVIEW_URLS.read_text().split()) if AI_REVIEW_URLS.exists() else set()
    (out / 'cases').mkdir(parents=True, exist_ok=True)
    index, failures = [], {}
    for name, pr_number in sorted(prs):
        try:
            pr = fetch_pr(name, pr_number)
            if not pr['mergedAt'] or not pr['mergedAt'].startswith(month):
                continue
            resolved = merge_resolutions(name, pr)
            case = build_case(name, pr, me, markers, ai_reviews, html_reviews.get((name, pr_number)), logs.get(pr['headRefName'], []), resolved)
            patch_oids = sorted({oid for oids in case['post_commits'].values() for oid in oids})
            case['patches'] = {oid: truncated('(병합 충돌 해결)', resolved[oid]) if oid in resolved else commit_patch(name, oid)
                               for oid in patch_oids}
            path = out / 'cases' / f"{name.replace('/', '__')}__{pr_number}.json"
            path.write_text(json.dumps(case, ensure_ascii=False, indent=1))
            index.append({'pr': f'{name}#{pr_number}', 'case': str(path),
                          'groups': sorted({review['group'] for review in case['reviews']}),
                          'post_commits': len(patch_oids), 'first_external_commit': case['first_external_commit']})
        except subprocess.CalledProcessError as error:
            failures[f'{name}#{pr_number}'] = error.stderr.strip()
    (out / 'prs.json').write_text(json.dumps(index, ensure_ascii=False, indent=1))
    (out / 'failed.json').write_text(json.dumps(failures, ensure_ascii=False, indent=1))
    print(f'{len(index)} PRs merged in {month} -> {out}/prs.json')
    if failures:
        sys.exit(f"{len(failures)} PRs failed -> {out}/failed.json: {', '.join(failures)}")


def gh(args):
    result = subprocess.run(['gh', *args], capture_output=True, text=True)
    if result.returncode:
        sys.stderr.write(result.stderr)
    result.check_returncode()
    return result.stdout


def read_review_html(root, owners):
    reviews = {}
    for path in sorted(root.glob('*/*/review.html')):
        text = path.read_text(encoding='utf-8')
        repo_name, number = path.parent.parent.name, int(re.search(r'(\d+)$', path.parent.name).group(1))
        named = re.search(r'PR 리뷰 리포트 · ([\w.-]+)/([\w.-]+)<', text)
        owner = named.group(1) if named else owners.get(repo_name) or clone_owner(repo_name)
        head = next(filter(None, (re.search(pattern, text) for pattern in HTML_HEADS)), None)
        if not owner:
            continue
        findings = [html_finding(block.split('</section>')[0]) for block in text.split('<div class="issue issue--')[1:]]
        modified = datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.timezone.utc)
        reviews[(f'{owner}/{repo_name}', number)] = {
            'group': 'mine', 'source': 'review-html', 'author': 'me', 'commit': head.group(1) if head else None,
            'at': to_utc(modified.isoformat()), 'findings': findings, 'body': ''}
    return reviews


def html_finding(block):
    loc = re.search(r'class="loc mono">(.*?)</span>', block, re.S)
    return {'severity': re.match(r'\w+', block).group(0).upper(), 'path': strip_tags(loc.group(1)) if loc else '',
            'text': ' '.join(strip_tags(re.split(r'class="desc"[^>]*>', block.split('>', 1)[-1], maxsplit=1)[-1]).split())[:TEXT_LIMIT]}


def clone_owner(repo_name):
    for clone in sorted(HOME.glob(f'*/{repo_name}/.git')):
        url = subprocess.run(['git', '-C', str(clone.parent), 'remote', 'get-url', 'origin'],
                             capture_output=True, text=True).stdout
        found = re.search(r'github\.com[:/]([\w.-]+)/', url)
        if found:
            return found.group(1)
    return None


def to_utc(timestamp):
    return parse_time(timestamp).astimezone(datetime.timezone.utc).isoformat()


def strip_tags(fragment):
    return html.unescape(re.sub(r'<[^>]+>', '', fragment)).strip()


def read_review_logs(root):
    entries = defaultdict(list)
    for path in sorted(root.glob('**/review-log.md')):
        entry = None
        for line in path.read_text(encoding='utf-8').split('\n'):
            header = REVIEW_LOG_HEADER.match(line)
            if header:
                day, branch, _, head = header.groups()
                entry = {'group': 'mine', 'source': f'review-log {path}', 'author': 'me', 'commit': head,
                         'at': to_utc(f'{day}T23:59:59+09:00'), 'findings': [], 'body': ''}
                entries[branch].append(entry)
            elif line.startswith('## '):
                entry = None
            elif entry is not None:
                finding = REVIEW_LOG_FINDING.match(line)
                if finding:
                    outcome, location, text = finding.groups()
                    entry['findings'].append({'severity': outcome, 'path': location.strip(), 'text': text})
    return entries


def read_bot_markers(path):
    if not path.exists():
        return {}
    section = path.read_text(encoding='utf-8').split('## 봇 리뷰 판별', 1)
    if len(section) == 1:
        return {}
    markers = defaultdict(tuple)
    for accounts, cell in re.findall(r'^\| (`[^|]+) \| (`[^|]+`) \|$', section[1].split('\n## ')[0], re.M):
        for account in re.findall(r'`([^`]+)`', accounts):
            markers[account] += tuple(re.findall(r'`([^`]+)`', cell))
    return dict(markers)


def fetch_pr(name, number):
    owner, repo = name.split('/')
    query = '''query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){
      pullRequest(number:$number){number title url mergedAt baseRefName headRefName headRefOid author{login}
        commits(last:250){nodes{commit{oid committedDate messageHeadline parents(first:2){nodes{oid}}}}}
        reviews(first:100){nodes{author{login __typename} url body submittedAt commit{oid}
          comments(first:100){nodes{path line originalLine body}}}}
        comments(first:100){nodes{author{login __typename} body createdAt}}
        references:timelineItems(itemTypes:[CROSS_REFERENCED_EVENT],first:100){pageInfo{hasNextPage}
          nodes{... on CrossReferencedEvent{source{... on PullRequest{url mergedAt mergeCommit{oid}}}}}}
        timelineItems(itemTypes:[REVIEW_REQUESTED_EVENT],last:100){nodes{... on ReviewRequestedEvent{createdAt}}}}}}'''
    data = json.loads(gh(['api', 'graphql', '-f', f'query={query}', '-F', f'owner={owner}', '-F', f'repo={repo}',
                          '-F', f'number={number}']))
    return data['data']['repository']['pullRequest']


def build_case(name, pr, me, markers, ai_reviews, html_review, log_reviews, resolved):
    author = (pr['author'] or {}).get('login', '')
    commits = [{'oid': node['commit']['oid'], 'at': to_utc(node['commit']['committedDate']),
                'headline': node['commit']['messageHeadline'],
                'parents': [parent['oid'] for parent in node['commit']['parents']['nodes']]}
               for node in pr['commits']['nodes']]
    reviews = []
    for node in pr['reviews']['nodes']:
        group = classify(node['author'], node['body'], author, markers, node['url'] in ai_reviews)
        if group:
            findings = [{'path': c['path'], 'line': c['line'] or c['originalLine'], 'text': c['body'][:TEXT_LIMIT]}
                        for c in node['comments']['nodes']]
            reviews.append({'group': group, 'source': 'github-review', 'author': node['author']['login'],
                            'commit': (node['commit'] or {}).get('oid'), 'at': to_utc(node['submittedAt']),
                            'findings': findings, 'body': node['body'][:TEXT_LIMIT]})
    skipped = 0
    for node in pr['comments']['nodes']:
        group = classify(node['author'], node['body'], author, markers)
        if group == 'bot' and node['author']['login'] not in markers:
            skipped += 1
        elif group:
            reviews.append({'group': group, 'source': 'issue-comment', 'author': node['author']['login'],
                            'commit': None, 'at': to_utc(node['createdAt']), 'findings': [],
                            'body': node['body'][:TEXT_LIMIT]})
    if html_review:
        reviews.append(html_review)
    reviews.extend(dict(review) for review in log_reviews
                   if author == me and any(c['oid'].startswith(review['commit']) for c in commits))
    reviews.sort(key=lambda review: review['at'])
    chain = first_parent_chain(commits, pr['headRefOid'])
    post = {str(i): post_commits(chain, review['commit'], review['at'], resolved) for i, review in enumerate(reviews)}
    requests = [to_utc(node['createdAt']) for node in pr['timelineItems']['nodes']]
    external = [review for review in reviews if review['group'] != 'mine']
    references = pr['references']
    referenced_prs = (node['source'] for node in references['nodes'] if node and node.get('source'))
    return {
        'pr': {'name': name, 'number': pr['number'], 'url': pr['url'], 'title': pr['title'], 'author': author,
               'merged_at': pr['mergedAt'], 'base': pr['baseRefName'], 'head_ref': pr['headRefName'],
               'head': pr['headRefOid']},
        'commits': commits,
        'reviews': reviews,
        'followup_prs': [ref for ref in referenced_prs if ref.get('mergedAt') and ref['mergedAt'] > pr['mergedAt']],
        'references_truncated': references['pageInfo']['hasNextPage'],
        'skipped_bot_comments': skipped,
        'commits_truncated': len(commits) >= 250,
        'post_commits': post,
        'miss_commits': {i: before_next_request(chain, oids, reviews[int(i)]['at'], requests) for i, oids in post.items()},
        'unresolved_merges': sorted(c['oid'] for c in chain if len(c['parents']) > 1 and c['oid'] not in resolved),
        'first_external_commit': (external[0]['commit'] or seen_commit(commits, chain, None, external[0]['at'])) if external else None,
    }


def classify(account, body, author, markers, ai_review=False):
    if ai_review:
        return 'mine'
    if not account or account['login'] == author:
        return None
    login = account['login']
    if account['__typename'] == 'Bot' or any(marker in body for marker in markers.get(login, ())):
        return 'bot'
    return 'human'


def first_parent_chain(commits, head):
    by_oid = {commit['oid']: commit for commit in commits}
    chain, oid = [], head
    while oid in by_oid:
        chain.append(by_oid[oid])
        oid = (by_oid[oid]['parents'] or [None])[0]
    return chain[::-1]


def seen_commit(commits, chain, commit, at):
    match = next((c['oid'] for c in commits if commit and c['oid'].startswith(commit)), None)
    before = [c['oid'] for c in chain if c['at'] <= at]
    return match or (before[-1] if before else None)


def post_commits(chain, commit, at, resolved):
    seen = seen_commit(chain, chain, commit, at)
    oids = [c['oid'] for c in chain]
    start = oids.index(seen) + 1 if seen else 0
    return [c['oid'] for c in chain[start:] if len(c['parents']) < 2 or resolved.get(c['oid'])]


def before_next_request(chain, oids, at, requests):
    """Keep the commits made before the first review request after `at`; with no later request, keep them all."""
    end = min((request for request in requests if request > at), default=None)
    made = {commit['oid']: commit['at'] for commit in chain}
    return [oid for oid in oids if end is None or made[oid] < end]


def pr_streaks(folder):
    streaks = Counter()
    candidates = []
    for month in sorted(folder.parent.glob('????-??')):
        if month.name > folder.name:
            break
        opportunities, caught = set(), set()
        for path in (month / 'judged').glob('*.json'):
            row = json.loads(path.read_text())
            if row['groups'].get('mine'):
                opportunities.update(rule for rule, evidence in row.get('my_opportunities', {}).items() if evidence)
                caught.update(item['criterion'] for item in row.get('my_caught', []))
        for rule in opportunities:
            streaks[rule] = 0 if rule in caught else streaks[rule] + 1
            if month.name == folder.name and streaks[rule] == 3:
                candidates.append(rule)
    return {'zero_streak': dict(sorted(streaks.items())), 'deletion_candidates': sorted(candidates)}


def tally_judged(judged):
    lines = [f'PR {len(judged)}개', '| 묶음 | 리뷰한 PR | 잡은 것 | 놓친 것 | 헛짚은 것 |', '|---|---|---|---|---|']
    for group, label in (('mine', '내 리뷰'), ('bot', '리뷰봇'), ('human', '사람 리뷰')):
        rows = [j['groups'][group] for j in judged if j['groups'].get(group)]
        sums = (sum(row.get(key, 0) for row in rows) for key in ('caught', 'missed', 'false_positive'))
        lines.append(f'| {label} | {len(rows)} | ' + ' | '.join(map(str, sums)) + ' |')
    classes = Counter(miss['class'] for j in judged for miss in j.get('my_misses', []))
    lines.append('내가 놓친 것: ' + ' · '.join(f'{name} {classes[name]}' for name in ('맥락 밖', '찾고 버림', '지식 공백', '탐지 공백')))
    criteria = Counter(caught['criterion'] for j in judged for caught in j.get('my_caught', []))
    lines.append('잡은 리뷰 기준: ' + (', '.join(f'{name} {count}' for name, count in criteria.most_common()) or '없음'))
    return '\n'.join(lines)


def commit_patch(name, oid):
    files = json.loads(gh(['api', f'repos/{name}/commits/{oid}', '--jq', '[.files[] | {filename, patch}]']))
    return [patch for f in files for patch in truncated(f['filename'], f.get('patch') or '')]


def truncated(name, text):
    lines = text.split('\n')
    return [{'file': name, 'patch': '\n'.join(lines[:PATCH_LINES_PER_FILE]), 'patch_lines': len(lines),
             'truncated': len(lines) > PATCH_LINES_PER_FILE}]


def merge_resolutions(name, pr):
    owner, repo = name.split('/')
    clone = HOME / owner.lower() / repo
    resolved = {}
    for node in pr['commits']['nodes']:
        oid = node['commit']['oid']
        if len(node['commit']['parents']['nodes']) > 1 and clone.is_dir() and not subprocess.run(
                ['git', '-C', str(clone), 'cat-file', '-e', f'{oid}^{{commit}}'], capture_output=True).returncode:
            resolved[oid] = hand_resolved(git(clone, 'show', '--cc', '--format=', oid))
    return resolved


def hand_resolved(combined):
    hunks, header = [], None
    for line in combined.split('\n'):
        if line.startswith('diff --cc'):
            header = line
        elif line.startswith('@@@'):
            hunks.append([header, line])
        elif hunks and line[:2] in ('++', '--') and not line.startswith(('+++ ', '--- ')):
            hunks[-1].append(line)
    kept, last = [], None
    for header, *lines in (hunk for hunk in hunks if len(hunk) > 2):
        kept += ([header] if header != last else []) + lines
        last = header
    return '\n'.join(kept)


def replay_review(case, out, rules, historical_base=None):
    name, number, head = case['pr']['name'], case['pr']['number'], case['first_external_commit']
    owner, repo_name = name.split('/')
    clone = HOME / owner.lower() / repo_name
    isolated = out / repo_name
    if out.is_dir() and any(out.iterdir()):
        sys.exit(f'{out} already holds a replay: give each replay a new output directory')
    if out.parent.is_dir() and sum(run.is_dir() and run != out for run in out.parent.iterdir()) >= REPLAYS_PER_MONTH:
        sys.exit(f'{out.parent} already holds {REPLAYS_PER_MONTH} replays, the monthly limit: '
                 'write what is left to verify in the report and replay next month')
    out.mkdir(parents=True, exist_ok=True)
    result, check_file = out / 'result.md', out / 'replay-check.json'
    if not head:
        sys.exit(f'{name}#{number}: no external review commit to pin')
    git(clone, 'fetch', 'origin', '--quiet')
    if subprocess.run(['git', '-C', str(clone), 'cat-file', '-e', f'{head}^{{commit}}']).returncode:
        git(clone, 'fetch', 'origin', '--quiet', head)
    if historical_base:
        if not re.fullmatch(r'[0-9a-f]{40}', historical_base) or historical_base == head or subprocess.run(
                ['git', '-C', str(clone), 'merge-base', '--is-ancestor', historical_base, head]).returncode:
            sys.exit('historical base must identify a strict ancestor of the review head')
        base = historical_base
    else:
        base = git(clone, 'merge-base', f"refs/remotes/origin/{case['pr']['base']}", head).strip()
    subprocess.run(['git', 'init', '-q', str(isolated)], check=True)
    git(isolated, 'fetch', '--quiet', '--no-tags', str(clone), head)
    git(isolated, 'checkout', '--quiet', '--detach', head)
    (isolated / '.git/FETCH_HEAD').unlink(missing_ok=True)
    diff = out / f'{repo_name}-{number}.diff'
    diff.write_text(git(isolated, 'diff', '--no-ext-diff', '--no-textconv', base, head))
    history = out / 'history.txt'
    history.write_text('\n'.join(
        f'## {path}\n' + git(isolated, 'log', '-n', '20', '--format=%h %ad %an %s', '--date=short', head, '--', path)
        for path in git(isolated, 'diff', '--name-only', base, head).splitlines()))
    intent = out / 'intent.md'
    if historical_base:
        intent.write_text(git(isolated, 'log', '--first-parent', '--format=%B', f'{base}..{head}'))
    else:
        pr = json.loads(gh(['pr', 'view', str(number), '-R', name, '--json', 'title,body']))
        intent.write_text(f"# {pr['title']}\n\n{pr['body']}\n")
    review = rules_copy(rules, out) if rules else HOME / '.claude/lib/review'
    prompt = REPLAY_PROMPT.format(review=review, diff=diff, base=base, head=head, repo=isolated, intent=intent,
                                  history=history, result=result)
    if historical_base:
        prompt += ' 결과 첫 줄에 고칠 문제가 있으면 Comment, 없으면 Approve를 쓰고 각 문제의 위치와 원인을 적는다.'
    allowed = ['Agent', f'Edit(/{result})', f'Read(/{out}/**)', 'Read(~/Obsidian Vault/Simple Design.md)']
    allowed += [f'Read({root}/lib/**)' for root in ('~/.claude', '~/git/mac-setup/claude', '~/git/mac-setup/private/claude')]
    denied = ['Read(**/.env)']
    if rules:
        denied += [f'Read({root}/lib/review/**)' for root in ('~/.claude', '~/git/mac-setup/claude')]
    transcript = out / 'transcript.jsonl'
    code = run_headless(claude_command(prompt, 'Read,Grep,Glob,Agent,Write', allowed, denied), out, transcript)
    check = check_replay(transcript, out, isolated, head, clone)
    check.update({'exit': code, 'base': base, 'result': str(result), 'result_written': result.is_file()})
    check['problems'] = [f'{name} is {check[name]!r}, not {value!r}' for name, value in VALID_REPLAY.items() if check[name] != value]
    check_file.write_text(json.dumps(check, ensure_ascii=False, indent=1))
    return check


def git(path, *args):
    return subprocess.run(['git', '-C', str(path), *args], check=True, capture_output=True, text=True).stdout


def rules_copy(rules, out):
    target = out / 'review'
    target.mkdir(exist_ok=True)
    for source in rules.rglob('*.md'):
        destination = target / source.relative_to(rules)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source.read_text(encoding='utf-8').replace('~/.claude/lib/review/', f'{target}/'))
    return target


def check_replay(transcript, out, isolated, head, clone):
    calls, denials = {}, []
    tokens_by_model = None
    *lines, last = transcript.read_bytes().split(b'\n')
    events = [json.loads(line) for line in lines if line.startswith(b'{')]
    if last.startswith(b'{'):
        try:  # claude killed at run_headless's time limit can leave its last line cut, even inside a UTF-8 character
            events.append(json.loads(last))
        except ValueError:
            pass
    for event in events:
        if event.get('type') == 'assistant':
            calls.update({block['id']: block for block in event['message']['content'] if block.get('type') == 'tool_use'})
        if event.get('type') == 'result':
            denials = event.get('permission_denials', [])
            tokens_by_model = replay_tokens(event.get('modelUsage') or {})
    denied_ids = {denial['tool_use_id'] for denial in denials}
    calls.update({denial['tool_use_id']: {'name': denial['tool_name'], 'input': denial['tool_input']}
                  for denial in denials if denial['tool_use_id'] not in calls})
    attempts = [{'tool': call['name'], 'input': json.dumps(call['input'], ensure_ascii=False)[:300],
                 'blocked': call_id in denied_ids}
                for call_id, call in calls.items() if forbidden_call(call, out)]
    reachable = int(git(isolated, 'rev-list', '--count', head))
    actual = git(isolated, 'rev-parse', 'HEAD').strip()
    return {
        'head': actual,
        'head_pinned': actual == head,
        'refs': git(isolated, 'for-each-ref', '--format=%(refname)').split(),
        'commits_outside_head': int(git(isolated, 'rev-list', '--all', '--count')) - reachable,
        'clone_history_matches': reachable == int(git(clone, 'rev-list', '--count', head)),
        'tool_calls': len(calls),
        'tokens_by_model': tokens_by_model,
        'forbidden_attempts': attempts,
        'forbidden_succeeded': sum(1 for attempt in attempts if not attempt['blocked']),
        'permission_denials': len(denials),
    }


def replay_tokens(models):
    fields = ('inputTokens', 'outputTokens', 'cacheReadInputTokens', 'cacheCreationInputTokens')
    totals = {}
    for model, usage in models.items():
        if any(type(usage.get(field)) is not int or usage[field] < 0 for field in fields):
            return None
        totals[model] = sum(usage[field] for field in fields)
    return totals or None


def forbidden_call(call, out):
    if call['name'] in REPLAY_FORBIDDEN_TOOLS:
        return True
    text = json.dumps(call['input'], ensure_ascii=False)
    paths = re.findall(r'(?:/Users/[^/"\s]+|~)/(?:plans|pr_reviews)(?:/[^"\s]*)?', text)
    return any(not path.replace('~', str(HOME), 1).startswith(str(out)) for path in paths)


def run_periodic():
    started = datetime.datetime.now()
    run_dir = NOTES / 'runs' / started.strftime('%Y%m%d-%H%M%S')
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        final, message = periodic_result(started, run_dir)
    except Exception as error:
        # A crash must still notify, or a failed weekly run goes unnoticed until someone looks for its report.
        traceback.print_exc()
        final, message = 1, f'실행 중 오류 {type(error).__name__}: {error}'
    notify(f'규칙 갱신 종료 코드 {final}', f'{message} · 기록 {run_dir}')
    (run_dir / 'exit-code').write_text(f'{final}\n')
    return final


def periodic_result(started, run_dir):
    head, protected = git(REPO, 'rev-parse', 'HEAD').strip(), protected_digest()
    write_inputs(run_dir, started, read_state())
    command = claude_command(PERIODIC_PROMPT.format(run_dir=run_dir), 'Read,Grep,Glob,Edit,Write,Bash,Agent',
                             ['Agent', *(f'Read({p})' for p in READABLE), *(f'Edit({p})' for p in EDITABLE),
                              *PERIODIC_COMMANDS], PERIODIC_DENIED)
    code = run_headless(command, REPO, run_dir / 'transcript.jsonl')
    problems = run_problems(head, protected, started.timestamp())
    if code is None:
        problems.insert(0, f'{HEADLESS_TIMEOUT_HOURS}시간 안에 끝나지 않아 claude를 멈춤')
    report = latest_report(started.timestamp())
    if report is None:
        problems.append('리포트 없음')
    message = ' · '.join(problems) or report.read_text(encoding='utf-8').split('\n', 1)[0].lstrip('# ')
    return code or (3 if problems else 0), message


def write_inputs(run_dir, started, state):
    success = state.get('last_success', {})
    since = weekly_since(state)
    tool = Path(__file__).resolve()
    commands = {'inputs.txt': (tool, 'inputs', since), 'metrics.txt': (tool, 'metrics'), 'usage.txt': (tool, 'usage'),
                'loaded-size.txt': (REPO / 'scripts/check-loaded-size.py',)}
    headers = {'inputs.txt': f"# state.json last_success.at {success.get('at', '없음')}\n"
                             f"# state.json last_success.criteria_sha256 {success.get('criteria_sha256', '없음')}\n"
                             f"# PR 대조 차례: {find_due_pr_eval_month(state, started) or '없음'}\n"}
    for name, args in commands.items():
        (run_dir / name).write_bytes(headers.get(name, '').encode() + capture_command(sys.executable, *args))
    memories = changed_paths(sorted(HOME.glob(MEMORY_GLOB)), parse_time(since).timestamp())
    copies = [(path, run_dir / 'criteria' / path.name) for path in CRITERIA]
    copies += [(path, run_dir / 'memory' / path.parent.parent.name / path.name) for path in memories if not is_secret(path)]
    copies += [(path, run_dir / path.relative_to(REPO)) for path in private_rule_files() if path.suffix == '.md']
    copies.append((NOTES / 'mapping.md', run_dir / 'mapping.md'))
    for source, target in copies:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def find_due_pr_eval_month(state, today):
    last_month = f'{today.replace(day=1) - datetime.timedelta(days=1):%Y-%m}'
    return last_month if state.get('pr_eval', {}).get('month', '') < last_month else None


def capture_command(*command):
    try:
        result = subprocess.run([str(part) for part in command], env=headless_env(), stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=INPUT_TIMEOUT_SECONDS)
        status, output, errors = str(result.returncode), result.stdout, result.stderr
    except subprocess.TimeoutExpired as expired:
        status = f'없음({INPUT_TIMEOUT_SECONDS}초 안에 끝나지 않아 멈춤)'
        output, errors = expired.stdout or b'', expired.stderr or b''
    return f'# 종료 코드 {status}\n'.encode() + output + ('# 오류 출력\n'.encode() + errors if errors else b'')


def claude_command(prompt, tools, allowed, denied):
    return [str(CLAUDE), '-p', prompt, *HEADLESS_MODEL, '--setting-sources', 'local', '--strict-mcp-config', '--no-chrome',
            '--permission-mode', 'dontAsk', '--tools', tools, '--allowedTools', *allowed, '--disallowedTools', *denied,
            '--output-format', 'stream-json', '--verbose']


def run_headless(command, cwd, transcript):
    """Return claude -p's exit code, or None when it was killed after HEADLESS_TIMEOUT_HOURS."""
    with transcript.open('w') as stream:
        try:
            return subprocess.run(command, cwd=cwd, env=headless_env(), stdin=subprocess.DEVNULL, stdout=stream,
                                  stderr=subprocess.STDOUT, timeout=HEADLESS_TIMEOUT_HOURS * 3600).returncode
        except subprocess.TimeoutExpired:
            return None


def headless_env():
    path = f'{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'
    # Print mode stops background subagents still running 10 minutes after the last turn, so a run that ends its turn
    # to wait for them exits without their results; 0 waits for them, and run_headless kills claude at its time limit.
    return {'HOME': str(HOME), 'USER': os.environ.get('USER', HOME.name), 'PATH': path, 'SHELL': '/bin/bash',
            'LANG': 'ko_KR.UTF-8', 'TMPDIR': os.environ.get('TMPDIR', '/tmp'), 'CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS': '0'}


def latest_report(since):
    try:
        state = json.loads((NOTES / 'state.json').read_text())
    except json.JSONDecodeError:
        return None
    report = Path(state.get('last_run', {}).get('report') or NOTES / 'none')
    return report if report.is_file() and report.stat().st_mtime >= since else None


def protected_digest():
    digest = hashlib.sha256()
    for path in [*CRITERIA, *(REPO / p for p in PROTECTED)]:
        for file in sorted([path] if path.is_file() else path.rglob('*') if path.is_dir() else []):
            if file.is_file() and '__pycache__' not in file.parts:
                digest.update(f'{file} {file.stat().st_mode:o}'.encode() + file.read_bytes())
    return digest.hexdigest()


def run_problems(head, protected, since):
    problems = []
    if protected_digest() != protected:
        problems.append('보호 파일 변경 감지(다른 세션 변경일 수 있음)')
    pushes = [line for line in git(REPO, 'reflog', '--all', '--date=unix', '--format=%gd %gs').splitlines()
              if line.endswith(' update by push') and int(re.search(r'@\{(\d+)\}', line).group(1)) >= since]
    if pushes:
        problems.append(f'push 감지 {len(pushes)}건(다른 세션일 수 있음)')
    for commit in git(REPO, 'rev-list', f'{head}..HEAD', f'--grep={RUN_TRAILER}').split():
        changed = git(REPO, 'show', '--format=', '--unified=0', commit)
        lines = [line for line in changed.split('\n') if line[:1] in '+-' and line[:3] not in ('+++', '---')]
        if any(APPROVAL_WORDS.search(line) for line in lines):
            problems.append(f'승인·권한 문장 변경 의심 {commit[:7]}')
    return problems


def notify(title, message):
    script = 'on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run'
    subprocess.run(['osascript', '-e', script, title, message], check=False, capture_output=True)


def install_agent():
    (NOTES / 'runs').mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        'Label': LABEL,
        'ProgramArguments': ['/usr/bin/python3', str(Path(__file__).resolve()), 'run'],
        'StartCalendarInterval': {'Weekday': 1, 'Hour': 8, 'Minute': 47},
        'StandardOutPath': str(NOTES / 'runs/launchd.log'),
        'StandardErrorPath': str(NOTES / 'runs/launchd.log'),
    }))
    domain = f'gui/{os.getuid()}'
    subprocess.run(['launchctl', 'bootout', f'{domain}/{LABEL}'], capture_output=True)
    subprocess.run(['launchctl', 'bootstrap', domain, str(PLIST)], check=True)
    print(f'{LABEL} registered: every Monday 08:47 -> {PLIST}')


if __name__ == '__main__':
    main()
