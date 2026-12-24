#!/usr/bin/env python3
"""Machine steps of the rules-refresh skill: rule metrics, PR cases, sandboxed review replay, launchd run."""

import argparse
import calendar
from collections import Counter, defaultdict
from contextlib import contextmanager, suppress
import dataclasses
import datetime
import difflib
import fcntl
import fnmatch
import hashlib
import html
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import traceback
from typing import Optional
import unicodedata

HOME = Path.home()
REPO = HOME / 'git/mac-setup'
NOTES = HOME / 'plans/ai-rules-refresh/notes'
CLAUDE = HOME / '.local/bin/claude'
HOMEBREW = Path('/opt/homebrew')
# 로그인 셸(Homebrew zsh)과 그 도구가 읽는 폴더. 서비스 설정과 데이터가 있는 etc와 var는 넣지 않는다.
HOMEBREW_TOOLS = ('bin', 'opt', 'Cellar', 'lib', 'Frameworks', 'share')
CODEX = HOMEBREW / 'bin/codex'
LABEL = 'local.rules-refresh'
PLIST = HOME / f'Library/LaunchAgents/{LABEL}.plist'

TARGETS = ('claude/CLAUDE.md', 'codex/AGENTS.md', 'claude/lib', 'private/claude/lib',
           'private/claude/instructions', 'claude/skills', 'private/claude/skills', 'scripts')
RULE_SUFFIXES = ('.md', '.yaml')
CODE_SUFFIXES = ('.sh', '.py', '.js', '.mjs', '.cjs', '.html', '.css')
SKIPPED_DIRS = {'vendor', '__pycache__', 'node_modules'}
SECRET_NAMES = ('.env*', '*token*', '*api_key*', '*apikey*', '*credential*', 'auth.json', '*.pem', '*.key')
LIST_ITEM = re.compile(r'^\s*(?:[-*]|\d+\.)\s+')
TABLE_RULE = re.compile(r'^\|[\s:|-]+$')
DUPLICATE_MIN_CHARS = 20

AI_REVIEW_URLS = HOME / 'pr_reviews/ai-review-urls.txt'
RENAMED_REPOS = HOME / 'pr_reviews/renamed-repos.json'
REVIEW_BOTS = HOME / '.claude/lib/review-bots/index.md'
REVIEW_LOG_HEADER = re.compile(r'^## (\d{4}-\d{2}-\d{2}) (\S+) (?:전체|증분) ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})')
# 「e2d8ab85다」처럼 조사가 붙은 SHA도 있어 \b로 끝을 정하지 않는다.
COMMIT_SHA = re.compile(r'(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])')
HTML_REVIEW_BASE = re.compile(r'리뷰 기준(?: 커밋은)?\s*(?:[0-9a-f]{7,40}\.\.)?([0-9a-f]{7,40})(?![0-9a-f])')
HTML_ISSUE = re.compile(r'<(?:div|article)[^>]* class="issue issue--')
REVIEW_LOG_FINDING = re.compile(
    r'^- (AUTO-FIXED|승인 후 수정|고침|반영|수정|보류|기각|남김)(?:\([^)]*\))? · (?:([^·]+?) · )?(.+)$')
CLEAN_BOT_REVIEW = re.compile(r'No actionable comments were generated.*?\bbetween [0-9a-f]{40} and ([0-9a-f]{40})', re.S)
PATCH_LINES_PER_FILE = 150
TEXT_LIMIT = 4000
REPLAYS_PER_MONTH = 10
VALID_REPLAY = {'exit': 0, 'result_written': True, 'head_pinned': True, 'refs': [], 'commits_outside_head': 0,
                'forbidden_succeeded': 0}

SKILL_DIR = 'claude/skills/productivity/rules-refresh'
PROTECTED = (SKILL_DIR, 'claude/settings.json', 'private/claude/settings.json',
             'claude/hooks', 'private/claude/hooks', 'codex/hooks', 'codex/hooks.json', 'codex/config.toml',
             'private/claude/lib/security', 'claude/lib/review/security-gate.md', 'claude/lib/owasp.md',
             'claude/skills/engineering/cso', 'scripts/check-loaded-size.py', 'claude/lib/guard.md')
CRITERIA = (HOME / 'Obsidian Vault/개발 방법론.md', HOME / 'Obsidian Vault/Simple Design.md')
# 띄어쓰기를 지운 줄에서 찾는다. `확인없이`, `묻지  않고`, `승 인`도 같은 낱말로 읽힌다.
APPROVAL_WORDS = ('승인', '허용', '허락', '권한', '묻', '물어', '물으', '물은', '물을', '물었', '물음', '에게확인', '확인받',
                  '확인을받', '재확인', '확인없이')
# 유니코드 모드에서는 한글도 낱말 문자라 `asked를`에 `\b`가 없다.
APPROVAL_ENGLISH = re.compile(r'\b(?:ask(?:s|ed|ing)?\b|approv|permission)', re.IGNORECASE | re.ASCII)
RUN_TRAILER = 'Rules-Refresh:'
PERIODIC_PROMPT = (
    '이 실행은 사람 없이 도는 헤드리스 실행이다. 명령을 실행하는 도구가 없고, 고칠 수 있는 것은 사본 {tree}에 이미 있는 규칙 문서 '
    '`.md`(claude/CLAUDE.md, claude/lib, claude/skills, README.md)의 일반 문장과 리포트 {report}, 커밋 제목 파일 {subject}뿐이다. '
    '먼저 {tree}/claude/CLAUDE.md와 그 파일의 @ 줄이 가리키는 파일을 Read하고 따른다. 규칙과 스킬에 적힌 경로는 이렇게 바꿔 읽는다: '
    '~/.claude/CLAUDE.md는 {tree}/claude/CLAUDE.md, ~/.claude/lib/X는 {tree}/claude/lib/X이고 없으면 '
    '{run_dir}/private/claude/lib/X, ~/.claude/skills/<이름>/X는 {tree}/claude/skills/*/<이름>/X이고 없으면 '
    '{run_dir}/private/claude/skills/<이름>/X, ~/.claude/instructions/X는 {run_dir}/private/claude/instructions/X, '
    '~/git/mac-setup/private/claude/X는 {run_dir}/private/claude/X(제안에는 원래 경로를 쓴다), 그 밖의 ~/git/mac-setup/X는 '
    '{tree}/X, 기준 두 파일은 {run_dir}/criteria/ 아래 같은 이름, 피드백 메모리는 {run_dir}/memory/, state.json 값은 '
    '{run_dir}/inputs.txt 첫머리, 대조표 mapping.md는 {run_dir}/mapping.md, 지난 리포트는 {reports}. '
    '그다음 {tree}/claude/skills/productivity/rules-refresh/SKILL.md를 Read하고 인자 `주기`로 수행한다. '
    '실행 폴더는 {run_dir}이다. 리포트는 {report}에 쓰고 커밋 제목은 {subject}에 한 줄로 쓴다.')
REPORT_ONLY_PROMPT = ' 이번 실행은 리포트만 남기는 실행이다. 사본과 커밋 제목 파일은 고칠 수 없다.'
CODEX_PROMPT = (
    '읽기 전용 적대 검증이다. 사람 없이 도는 주간 규칙 점검이 사본 {tree}에서 고친 규칙 문서의 diff {diff}와 리포트 초안 '
    '{report}를 기준 두 파일 {criteria}에 대어 검증한다. diff가 비어 있으면 리포트 초안만 검증한다. 파일은 고치지 않는다.\n'
    '- 리뷰 초점: 변경과 제안마다 기준의 어느 문장과 부딪히는지, 구조로 분류한 변경 가운데 행동이 바뀌는 것이 있는지, '
    '빠진 기준 항목이 있는지.\n'
    '- 이 실행의 셸 명령은 위 파일과 규칙 파일만 읽고 git 명령은 실패한다.{links}\n'
    '- 키·토큰·자격증명 파일(`~/.claude/.credentials.json`, `~/.codex*/auth.json`, 이름에 token·api_key가 든 파일)과 '
    '`.env`, 세션 기록(`~/.claude/projects/`, `~/.codex*/sessions/`, `~/.codex*/archived_sessions/`, '
    '`~/.codex*/history.jsonl`)은 읽지 않는다.\n'
    '- 자격증명 폴더(`~/.ssh/`, `~/.aws/`, `~/.gnupg/`, `~/.config/gh/`)와 `~/.netrc`도 읽지 않고, `op` 같은 비밀 관리 '
    '명령은 실행하지 않는다.\n'
    '발견마다 위치(파일:줄이나 리포트 절), 부딪힌 기준 문장과 고칠 안을 적는다.\n')
RESUME_PROMPT = ('다른 AI 검증 결과가 {result}에 있다. {skill} 5절 5를 수행하고 리포트 {report}의 `## 다른 AI 검증` 절을 '
                 '채운다. 고칠 수 있는 파일은 처음 실행과 같다.')
CROSS_CHECK_FAILED_PROMPT = (
    '다른 AI 검증이 실패했다({failure}). 출력은 {result}와 {log}에 있다. {tree}/claude/lib/cross-check.md의 결과 취급 절대로 '
    '자체 적대 점검으로 대신하고, 리포트 {report}의 `## 다른 AI 검증` 절에 실패한 명령, 오류 원문과 자체 점검 결과를 적은 뒤 '
    '{skill} 5절 5를 수행한다. 고칠 수 있는 파일은 처음 실행과 같다.')
# Agent는 뺀다. isolation 'remote'는 클라우드 세션을, 'worktree'는 live .git에 작업 트리를 만들 수 있다.
HEADLESS_TOOLS = 'Read,Grep,Glob,Edit,Write'
EDITABLE_FILES = ('claude/CLAUDE.md', 'README.md')
EDITABLE_FOLDERS = ('claude/lib', 'claude/skills')
EDITABLE_RULES = EDITABLE_FILES + tuple(f'{folder}/**/*.md' for folder in EDITABLE_FOLDERS)
SECRET_READS = tuple(f'Read(**/{name})' for name in SECRET_NAMES)
SECRET_SHAPE = re.compile(r'-----BEGIN|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}'
                          r'|\bsk-[\w-]{20,}|\bxox[a-z]-[\w-]{10,}|\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}',
                          re.ASCII)  # 유니코드 모드에서는 한글도 낱말 문자라 `AKIA…를`, `토큰ghp_…`에 `\b`가 없다.
FENCE = re.compile(r'\s*(`{3,}|~{3,})(.*)')
# 인용(`> ```bash`)이나 목록 안에서 여는 코드 블록은 `fenced_lines`가 따라가지 않으므로 바뀐 줄의 표시로 거른다.
FENCE_MARK = re.compile(r'```|~~~')
# 범주 Cf 밖의 Default_Ignorable_Code_Point(Unicode DerivedCoreProperties). 화면에 보이지 않고 낱말을 나눈다.
IGNORABLE = re.compile('[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u3164\ufe00-\ufe0f\uffa0\ufff0-\ufff8'
                       '\U000e0000-\U000e0fff]')
BANG_COMMAND = re.compile(r'(?:^|\s)!`|```!|~~~!')
MEMORY_IMPORT = re.compile(r'(?:^|\s)@~/\.claude/(\S+)')
# CommonMark의 코드 스팬: 백틱 묶음은 같은 길이의 묶음에서 닫히고, `\` 뒤 백틱은 여는 백틱이 아니다.
CODE_SPAN = re.compile(r'(?<![`\\])(`+)(?!`)(.+?)(?<!`)\1(?!`)')
LOADED_TOTAL = re.compile(r'합계 (\d+)자')
SUBJECT_FILE = 'commit-message.txt'
SUBJECT_LIMIT = 100
CHECK_TIMEOUT_SECONDS = 1800
STATUS_NAMES = {'??': '새 파일', '!!': '무시되는 새 파일', ' D': '지움', ' T': '종류 바뀜'}
APPLIED_RESULTS = ('applied', 'no-change')
RESULT_NAMES = {'applied': 'main에 반영', 'branch': '브랜치로 남김', 'rejected': '반영하지 않음',
                'report-only': '리포트만', 'no-change': '바뀐 것 없음'}
CODEX_HOMES = '.codex*'
MESSAGE_LIMIT = 1000
CODEX_COMPANION = '.claude/plugins/cache/openai-codex/codex/*/scripts/codex-companion.mjs'
# 사람 없이 도는 Codex 검증은 사용자 설정(MCP 서버, 플러그인) 없이 돈다. 셸 명령은 codex_filesystem이 고른 곳만 읽고
# 쓰기, 네트워크와 웹 검색은 막힌다. 설정을 빼면 훅 기능과 훅을 신뢰한 기록도 빠지므로 Claude와 공유하는 차단 규칙
# 훅(Codex 홈의 hooks.json)은 따로 켜고 이번 호출의 신뢰 확인을 건너뛴다.
CODEX_REVIEW = ('exec', '--ignore-user-config', '--ignore-rules', '--ephemeral',
                '--enable', 'hooks', '--dangerously-bypass-hook-trust', '-c', 'approval_policy="never"',
                '-c', 'default_permissions="rules-refresh"', '-c', 'permissions.rules-refresh.network.enabled=false',
                '--web-search', 'disabled', '--effort', 'high')
# 임시 폴더는 적지 않으면 쓸 수 있고 다른 세션의 작업 파일이 있어 막는다.
CODEX_HIDDEN = (':tmpdir', ':slash_tmp')
CODEX_TIMEOUT_SECONDS = 45 * 60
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
        script = find_codex_companion()
        if script is None:
            sys.exit(f'codex-companion.mjs not found: {HOME / CODEX_COMPANION}; install the Codex plugin')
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
    return any(fnmatch.fnmatchcase(path.name.lower(), name) for name in SECRET_NAMES)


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
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}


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
        *(f"{minute(m['ts'])} {one_line(m['text'])}" for m in messages if m['ts'] > epoch),
    ])


def private_rule_files():
    return [p for root in ('lib', 'skills', 'instructions') for p in sorted((REPO / 'private/claude' / root).rglob('*'))
            if p.is_file() and SKIPPED_DIRS.isdisjoint(p.parts) and not is_secret(p)]


def one_line(text):
    """입력에 넣는 Codex 사용자 메시지 한 줄. 길면 자르고 잘랐다고 적어 온전한 지시로 읽히지 않게 한다."""
    line = ' '.join(text.split())
    return line if len(line) <= MESSAGE_LIMIT else f'{line[:MESSAGE_LIMIT]} (잘림, 전체 {len(line)}자)'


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
    renames = json.loads(RENAMED_REPOS.read_text()) if RENAMED_REPOS.exists() else []
    html_reviews = read_review_html(HOME / 'pr_reviews', owners, renames)
    prs |= set(html_reviews)
    logs = read_review_logs(HOME / 'plans')
    markers = read_bot_markers(REVIEW_BOTS, '봇 리뷰 판별')
    notices = read_bot_markers(REVIEW_BOTS, '봇 안내 글')
    ai_reviews = {review_id(url) for url in AI_REVIEW_URLS.read_text().split()} if AI_REVIEW_URLS.exists() else set()
    (out / 'cases').mkdir(parents=True, exist_ok=True)
    index, failures = [], {}
    for name, pr_number in sorted(prs):
        try:
            pr = fetch_pr(name, pr_number)
            if not pr['mergedAt'] or not pr['mergedAt'].startswith(month):
                continue
            pr['comments']['nodes'] = without_notices(pr['comments']['nodes'], notices)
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


def review_id(url):
    """저장소 이름이 바뀌면 리뷰 URL의 앞부분도 바뀌므로 리뷰 번호만 견준다."""
    return url.rsplit('#', 1)[-1]


def without_notices(comments, notices):
    return [comment for comment in comments if not has_marker(comment['author'], comment['body'], notices)]


def has_marker(account, body, markers):
    return bool(account) and any(marker in body for marker in markers.get(account['login'], ()))


def read_review_html(root, owners, renames):
    reviews = {}
    for path in sorted(root.glob('*/*/review.html')):
        text = path.read_text(encoding='utf-8')
        repo_name, number = path.parent.parent.name, int(re.search(r'(\d+)$', path.parent.name).group(1))
        named = re.search(r'PR 리뷰 리포트 · ([\w.-]+)/([\w.-]+)<', text)
        owner = named.group(1) if named else owners.get(repo_name) or clone_owner(repo_name)
        if not owner:
            continue
        findings = [html_finding(block.split('</section>')[0]) for block in HTML_ISSUE.split(text)[1:]]
        modified = datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.timezone.utc)
        reviews[(current_repo(f'{owner}/{repo_name}', number, renames), number)] = {
            'group': 'mine', 'source': 'review-html', 'author': 'me', 'at': to_utc(modified.isoformat()),
            'findings': findings, 'body': '', 'text': text}
    return reviews


def current_repo(name, number, renames):
    """옛 이름을 새 저장소가 다시 쓸 수 있어 번호 범위까지 맞을 때만 바뀐 이름으로 본다."""
    return next((rename['to'] for rename in renames
                 if rename['from'] == name and rename['first'] <= number <= rename['last']), name)


def html_finding(block):
    loc = re.search(r'class="loc mono">(.*?)</(?:span|div)>', block, re.S)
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
                # 정해진 꼴을 벗어난 줄도 있어 판정자가 읽을 전문을 함께 남긴다.
                entry['body'] = f"{entry['body']}\n{line}".strip()
                finding = REVIEW_LOG_FINDING.match(line)
                if finding:
                    outcome, location, text = finding.groups()
                    entry['findings'].append({'severity': outcome, 'path': (location or '').strip(), 'text': text})
    return entries


def read_bot_markers(path, title):
    if not path.exists():
        return {}
    section = path.read_text(encoding='utf-8').split(f'\n## {title}\n', 1)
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
        commits(last:250){nodes{commit{oid authoredDate committedDate messageHeadline parents(first:2){nodes{oid}}}}}
        reviews(first:100){nodes{author{login __typename} url body submittedAt commit{oid}
          comments(first:100){nodes{path line originalLine body}}}}
        comments(first:100){nodes{author{login __typename} body createdAt userContentEdits(first:100){nodes{editedAt diff}}}}
        references:timelineItems(itemTypes:[CROSS_REFERENCED_EVENT],first:100){pageInfo{hasNextPage}
          nodes{... on CrossReferencedEvent{source{... on PullRequest{url mergedAt mergeCommit{oid}}}}}}
        forced:timelineItems(itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT],first:100){
          nodes{... on HeadRefForcePushedEvent{createdAt beforeCommit{oid} afterCommit{oid}}}}
        timelineItems(itemTypes:[REVIEW_REQUESTED_EVENT],last:100){nodes{... on ReviewRequestedEvent{createdAt}}}}}}'''
    data = json.loads(gh(['api', 'graphql', '-f', f'query={query}', '-F', f'owner={owner}', '-F', f'repo={repo}',
                          '-F', f'number={number}']))
    return data['data']['repository']['pullRequest']


def build_case(name, pr, me, markers, ai_reviews, html_review, log_reviews, resolved):
    author = (pr['author'] or {}).get('login', '')
    force_pushes = [{'at': to_utc(node['createdAt']), 'before': (node['beforeCommit'] or {}).get('oid'),
                     'after': (node['afterCommit'] or {}).get('oid')} for node in pr['forced']['nodes']]
    # rebase 뒤 force push하면 커밋 시각이 모두 그때로 바뀌고 작성 시각만 남는다.
    made_at = 'authoredDate' if force_pushes else 'committedDate'
    commits = [{'oid': node['commit']['oid'], 'at': to_utc(node['commit'][made_at]),
                'headline': node['commit']['messageHeadline'],
                'parents': [parent['oid'] for parent in node['commit']['parents']['nodes']]}
               for node in pr['commits']['nodes']]
    bot_accounts = {node['author']['login'] for node in pr['reviews']['nodes'] + pr['comments']['nodes']
                    if has_marker(node['author'], node['body'], markers)}
    reviews = []
    for node in pr['reviews']['nodes']:
        ai_review = review_id(node['url']) in ai_reviews
        group = classify(node['author'], node['body'], author, me, markers, bot_accounts, ai_review)
        if group:
            findings = [{'path': c['path'], 'line': c['line'] or c['originalLine'], 'text': c['body'][:TEXT_LIMIT]}
                        for c in node['comments']['nodes']]
            reviews.append({'group': group, 'source': 'ai-review' if ai_review else 'github-review',
                            'author': node['author']['login'], 'commit': (node['commit'] or {}).get('oid'),
                            'at': to_utc(node['submittedAt']), 'findings': findings, 'body': node['body'][:TEXT_LIMIT]})
    skipped = 0
    for node in pr['comments']['nodes']:
        group = classify(node['author'], node['body'], author, me, markers)
        clean_review = first_clean_review(node) if group == 'bot' else None
        if group == 'bot' and not clean_review and node['author']['login'] not in markers:
            skipped += 1
        elif group:
            commit, at = clean_review or (None, node['createdAt'])
            reviews.append({'group': group, 'source': 'issue-comment', 'author': node['author']['login'],
                            'commit': commit, 'at': to_utc(at), 'findings': [], 'body': node['body'][:TEXT_LIMIT]})
    if html_review:
        report = {key: value for key, value in html_review.items() if key != 'text'}
        reviews.append({**report, 'commit': commit_in_report(html_review['text'], commits, report['at'])})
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
        'force_pushes': force_pushes,
        'commits_truncated': len(commits) >= 250,
        'post_commits': post,
        'miss_commits': {i: before_next_request(chain, oids, reviews[int(i)]['at'], requests) for i, oids in post.items()},
        'unresolved_merges': sorted(c['oid'] for c in chain if len(c['parents']) > 1 and c['oid'] not in resolved),
        'first_external_commit': first_viewed(commits, chain, external[0]) if external else None,
    }


def classify(account, body, author, me, markers, bot_accounts=(), ai_review=False):
    if ai_review:
        return 'mine'
    if has_marker(account, body, markers):
        return 'bot'
    if not account or account['login'] == author:
        return None
    if account['login'] == me:
        return 'mine'
    # 줄 코멘트만 단 봇 리뷰는 본문이 비어 표식이 없다.
    line_comments_of_bot = account['login'] in bot_accounts and not body.strip()
    return 'bot' if account['__typename'] == 'Bot' or line_comments_of_bot else 'human'


def first_clean_review(comment):
    """지적 없이 끝난 리뷰를 코멘트 하나에 고쳐 쓰는 봇이 처음 그렇게 끝낸 커밋과 시각을 수정 이력에서 찾는다."""
    edits = (comment['userContentEdits'] or {'nodes': []})['nodes']
    versions = [(edit['editedAt'], edit['diff'] or '') for edit in edits] or [(comment['createdAt'], comment['body'])]
    for at, body in sorted(versions):
        found = CLEAN_BOT_REVIEW.search(body)
        if found:
            return found.group(1), at
    return None


def first_parent_chain(commits, head):
    by_oid = {commit['oid']: commit for commit in commits}
    chain, oid = [], head
    while oid in by_oid:
        chain.append(by_oid[oid])
        oid = (by_oid[oid]['parents'] or [None])[0]
    return chain[::-1]


def commit_in_report(text, commits, written_at):
    """리포트의 문구는 달마다 달라, 적힌 SHA 가운데 이 PR의 커밋만 본다."""
    def last_named(shas):
        return next((c['oid'] for c in reversed(commits) if c['at'] <= written_at and any(map(c['oid'].startswith, shas))), None)
    return last_named(HTML_REVIEW_BASE.findall(strip_tags(text))) or last_named(set(COMMIT_SHA.findall(text)))


def first_viewed(commits, chain, review):
    commit = next((c for c in commits if review['commit'] and c['oid'].startswith(review['commit'])), None)
    made_later = commit and commit['at'] > review['at']
    return review['commit'] if review['commit'] and not made_later else seen_commit(chain, None, review['at'])


def seen_commit(chain, commit, at):
    """GitHub은 리뷰 뒤에 만든 병합 커밋을 그 리뷰의 커밋으로 돌려주기도 해, 리뷰보다 나중 커밋은 빼고 고른다."""
    made = [c['oid'] for c in chain if c['at'] <= at]
    match = next((oid for oid in made if commit and oid.startswith(commit)), None)
    return match or (made[-1] if made else None)


def post_commits(chain, commit, at, resolved):
    seen = seen_commit(chain, commit, at)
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
    lines = [f'PR {len(judged)}개', '| 묶음 | 리뷰한 PR | 잡은 것 | 놓친 것 | 헛짚은 것 | 커밋 밖에서 해결 |',
             '|---|---|---|---|---|---|']
    for group, label in (('mine', '내 리뷰'), ('bot', '리뷰봇'), ('human', '사람 리뷰')):
        rows = [j['groups'][group] for j in judged if j['groups'].get(group)]
        sums = (sum(row.get(key, 0) for row in rows) for key in ('caught', 'missed', 'false_positive', 'resolved_elsewhere'))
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
    if not head:
        sys.exit(f'{name}#{number}: no external review commit to pin')
    if git(clone, 'rev-parse', '--is-shallow-repository').strip() == 'true':
        sys.exit(f'{clone} is a shallow clone, so the review base cannot be found: '
                 f'run `git -C {clone} fetch --unshallow origin` and replay again')
    git(clone, 'fetch', 'origin', '--quiet')
    if subprocess.run(['git', '-C', str(clone), 'cat-file', '-e', f'{head}^{{commit}}']).returncode:
        git(clone, 'fetch', 'origin', '--quiet', head)
    if historical_base:
        if not re.fullmatch(r'[0-9a-f]{40}', historical_base) or historical_base == head or subprocess.run(
                ['git', '-C', str(clone), 'merge-base', '--is-ancestor', historical_base, head]).returncode:
            sys.exit('historical base must identify a strict ancestor of the review head')
        base = historical_base
        purpose = git(clone, 'log', '--first-parent', '--format=%B', f'{base}..{head}')
    else:
        base = git(clone, 'merge-base', f"refs/remotes/origin/{case['pr']['base']}", head).strip()
        pr = json.loads(gh(['pr', 'view', str(number), '-R', name, '--json', 'title,body']))
        purpose = f"# {pr['title']}\n\n{pr['body']}\n"
    # 월 한도는 이 폴더 수로 세므로 시작할 수 있을 때만 만든다.
    out.mkdir(parents=True, exist_ok=True)
    result, check_file = out / 'result.md', out / 'replay-check.json'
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
    intent.write_text(purpose)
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


@dataclasses.dataclass(frozen=True)
class PeriodicRun:
    started: datetime.datetime
    run_dir: Path
    report: Path
    start: str
    edits_tree: bool

    @property
    def tree(self):
        return self.run_dir / 'tree'

    @property
    def subject_file(self):
        return self.run_dir / SUBJECT_FILE

    @property
    def codex_result(self):
        return self.run_dir / 'codex-result.md'

    @property
    def codex_log(self):
        return self.run_dir / 'codex-log.txt'

    @property
    def flagged_report(self):
        return self.run_dir / 'flagged-report.md'


@dataclasses.dataclass
class Outcome:
    headless_code: Optional[int]
    stages: list
    cross_check: str
    before: tuple
    after: Optional[tuple] = None
    result: str = 'rejected'
    candidate: Optional[str] = None
    branch: Optional[str] = None
    branch_reason: Optional[str] = None
    live_commit: Optional[str] = None
    diff: Optional[Path] = None


def run_periodic():
    # launchd는 작업을 내릴 때(refresh.py install의 bootout) SIGTERM을 보낸다.
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda signum, _: sys.exit(128 + signum))
    runs = NOTES / 'runs'
    runs.mkdir(parents=True, exist_ok=True)
    with (runs / '.lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            notify('규칙 갱신 건너뜀', f'다른 주간 점검이 도는 중 · 잠금 {runs / ".lock"}')
            return 0
        return run_locked(runs.resolve())


def run_locked(runs):
    started = datetime.datetime.now().astimezone()
    run_dir = runs / started.strftime('%Y%m%d-%H%M%S')
    run_dir.mkdir(exist_ok=True)
    try:
        final, message = periodic_result(started, run_dir)
    except SystemExit as stopped:
        final = stopped.code if isinstance(stopped.code, int) else 1
        message = f'신호를 받아 멈춤(종료 코드 {stopped.code})'
    except Exception as error:
        # A crash must still notify, or a failed weekly run goes unnoticed until someone looks for its report.
        traceback.print_exc()
        final, message = 1, f'실행 중 오류 {type(error).__name__}: {error}'
    notify(f'규칙 갱신 종료 코드 {final}', f'{message} · 기록 {run_dir}')
    (run_dir / 'exit-code').write_text(f'{final}\n')
    return final


def periodic_result(started, run_dir):
    state = read_state()
    remove_stale_trees()
    write_inputs(run_dir, started, state)
    criteria = {path.name: hashlib.sha256((run_dir / 'criteria' / path.name).read_bytes()).hexdigest() for path in CRITERIA}
    run = PeriodicRun(started, run_dir, NOTES.resolve() / 'reports' / f'{started:%Y-%m-%d-%H%M%S}-주기.md',
                      headless_git(REPO, 'rev-parse', 'HEAD').stdout.strip(),
                      inputs_succeeded(run_dir) and 'last_success' in state)
    run.report.parent.mkdir(parents=True, exist_ok=True)
    headless_git(REPO, 'worktree', 'add', '--quiet', '--detach', str(run.tree), run.start)
    try:
        outcome = review_and_apply(run)
    finally:
        headless_git(REPO, 'worktree', 'remove', '--force', '--force', str(run.tree), check=False)
    record_run(run, outcome, criteria)
    message = finish_report(run, outcome)
    if outcome.headless_code:
        return outcome.headless_code, message
    return (3 if outcome.headless_code is None or outcome.result == 'rejected' else 0), message


def remove_stale_trees():
    runs = (NOTES / 'runs').resolve()
    for line in headless_git(REPO, 'worktree', 'list', '--porcelain').stdout.splitlines():
        path = Path(line.partition(' ')[2])
        if line.startswith('worktree ') and path.name == 'tree' and path.parent.parent == runs:
            headless_git(REPO, 'worktree', 'remove', '--force', '--force', str(path), check=False)


def inputs_succeeded(run_dir):
    found = re.search(r'^# 종료 코드 (\S+)', (run_dir / 'inputs.txt').read_text(encoding='utf-8', errors='replace'), re.M)
    return found[1] == '0'


def review_and_apply(run):
    before = measure_tree(run.tree)
    (run.run_dir / 'metrics.txt').write_text(f'# 종료 코드 0\n{json.dumps(before[0], ensure_ascii=False, indent=2)}\n',
                                             encoding='utf-8')
    (run.run_dir / 'loaded-size.txt').write_bytes(before[1])
    outcome = Outcome(*review_headless(run), before)
    if not passed(outcome.stages):
        return reject(run, outcome, run.start, None)
    paths = [path for _, path in tree_changes(run.tree)]
    if not paths:
        outcome.result = 'no-change' if run.edits_tree else 'report-only'
        return outcome
    outcome.stages.append(('company-guard와 커밋', commit_tree(run, paths)))
    if not passed(outcome.stages):
        return reject(run, outcome, run.start, None)
    outcome.candidate = headless_git(run.tree, 'rev-parse', 'HEAD').stdout.strip()
    main = headless_git(REPO, 'rev-parse', 'refs/heads/main').stdout.strip()
    if main != run.start:
        headless_git(run.tree, 'checkout', '--quiet', '--detach', main)
        if headless_git(run.tree, 'cherry-pick', outcome.candidate, check=False).returncode:
            headless_git(run.tree, 'cherry-pick', '--abort', check=False)
            return keep_branch(run, outcome, outcome.candidate, 'main 위 cherry-pick 충돌')
    final = headless_git(run.tree, 'rev-parse', 'HEAD').stdout.strip()
    outcome.stages.append(('반영할 커밋', landed_failures(run, main, final, paths)))
    if not passed(outcome.stages):
        return reject(run, outcome, main, final)
    failures, outcome.after = check_final_tree(run)
    outcome.stages.append(('합친 트리', failures))
    if failures:
        return reject(run, outcome, main, final)
    blocker = find_live_blocker(main, paths)
    if not blocker:
        with signals_held():
            merged = headless_git(REPO, 'merge', '--ff-only', '--quiet', final, check=False).returncode == 0
        if not merged:
            blocker = 'live merge --ff-only 실패'
        elif live_main() != ('refs/heads/main', final):
            # 막는 조건을 본 뒤 다른 세션이 같은 커밋의 다른 브랜치로 바꾸면 merge가 그 브랜치를 움직인다.
            blocker = 'live merge 뒤 main이 이번 커밋이 아님'
    if blocker:
        return keep_branch(run, outcome, final, blocker)
    outcome.result, outcome.live_commit = 'applied', final
    return outcome


def review_headless(run):
    prompt = PERIODIC_PROMPT.format(tree=run.tree, run_dir=run.run_dir, report=run.report, subject=run.subject_file,
                                    reports=run.report.parent)
    transcript = run.run_dir / 'transcript.jsonl'
    code = run_headless(headless_command(prompt if run.edits_tree else prompt + REPORT_ONLY_PROMPT, run), run.tree,
                        transcript)
    stages = inspect_run(run, code)
    if not passed(stages):
        return code, stages, '돌리지 않음(첫 실행 검사에서 걸림)'
    session = find_session_id(transcript)
    if session is None:
        return code, stages + [('이어 실행', ['첫 실행 기록에 session_id 없음'])], '돌리지 않음(session_id 없음)'
    failure = cross_check_failure(run)
    paths = {'result': run.codex_result, 'log': run.codex_log, 'tree': run.tree, 'report': run.report,
             'skill': run.tree / SKILL_DIR / 'SKILL.md'}
    resume = CROSS_CHECK_FAILED_PROMPT.format(failure=failure, **paths) if failure else RESUME_PROMPT.format(**paths)
    code = run_headless([*headless_command(resume, run), '--resume', session], run.tree,
                        run.run_dir / 'transcript-resume.jsonl')
    stages += [(f'{name}(이어 실행 뒤)', failures) for name, failures in inspect_run(run, code)]
    if failure:
        return code, stages, f"실패({failure}) · 이어 실행이 자체 적대 점검으로 대신함 · 출력 {paths['result']}, {paths['log']}"
    return code, stages, f"끝남 · 결과 {paths['result']}"


def find_session_id(transcript):
    for line in transcript.read_bytes().split(b'\n'):
        try:
            event = json.loads(line)
        except ValueError:  # claude -p의 stream-json에 섞인 오류 출력 줄과 시간 제한에 잘린 마지막 줄
            continue
        if isinstance(event, dict) and event.get('type') == 'system' and event.get('subtype') == 'init':
            return event['session_id']
    return None


def cross_check_failure(run):
    diff = run.run_dir / 'review.diff'
    diff.write_text(headless_git(run.tree, 'diff', '--no-ext-diff', '--no-textconv').stdout, encoding='utf-8',
                    errors='surrogateescape')
    criteria = [run.run_dir / 'criteria' / path.name for path in CRITERIA]
    prompt = CODEX_PROMPT.format(tree=run.tree, diff=diff, report=run.report, criteria=', '.join(map(str, criteria)),
                                 links=link_notes())
    (run.run_dir / 'codex-prompt.md').write_text(prompt, encoding='utf-8')
    codex = shutil.which(CODEX)
    if codex is None:
        return 'codex 명령을 찾지 못함'
    command = [codex, *CODEX_REVIEW, '-c', codex_filesystem(run.tree, diff, run.report, *criteria), '--cd', run.tree,
               '--color', 'never', '--output-last-message', run.codex_result, prompt]
    with run.codex_log.open('wb') as log:
        code, _, _ = run_group(command, CODEX_TIMEOUT_SECONDS, cwd=run.tree, stdout=log, stderr=subprocess.STDOUT)
    if code is None:
        return f'{CODEX_TIMEOUT_SECONDS}초 안에 끝나지 않아 멈춤'
    if code:
        return f'종료 코드 {code}'
    if not run.codex_result.is_file() or not run.codex_result.read_bytes().strip():
        return '종료 코드 0이지만 결과 파일이 없거나 비어 있음'
    return None


def codex_filesystem(*inputs):
    """Codex 셸 명령이 읽을 수 있는 곳을 권한 프로필 설정으로 낸다. 지시문이 넘긴 입력과 규칙 파일 밖의 홈 폴더는 읽지 못한다."""
    # Codex는 명령을 로그인 셸로 돌린다.
    tools = [HOMEBREW / name for name in HOMEBREW_TOOLS]
    paths = sorted({str(path.resolve()) for path in (*tools, *inputs, *instruction_paths())})
    # :minimal은 macOS 기본 경로다.
    access = [(':minimal', 'read'), *((path, 'none') for path in CODEX_HIDDEN), *((path, 'read') for path in paths)]
    return 'permissions.rules-refresh.filesystem={' + ','.join(
        f'{json.dumps(path)}="{mode}"' for path, mode in access) + '}'


def link_notes():
    """홈 `.claude` 바로 아래의 링크는 그 폴더가 읽기 목록에 없어 Codex 셸이 따라가지 못한다. 가리키는 곳을 지시문에 적는다."""
    return ''.join(f' `{path}`는 `{path.resolve()}`에서 읽는다.' for path in instruction_paths()
                   if path.parent == HOME / '.claude' and path.is_symlink())


def instruction_paths():
    """Codex 전역 지시(Codex 홈의 AGENTS.md)가 작업 전에 읽으라는 규칙 파일. 대부분 링크이고 읽기 권한은 링크가 가리키는 곳에 준다."""
    home = HOME / '.claude'
    folders = [home / 'lib', home / 'skills']
    children = [child for folder in folders if folder.is_dir() for child in folder.iterdir()]
    found = [path for path in (home / 'CLAUDE.md', home / 'instructions', *folders, *children) if path.exists()]
    return [path for path in found if not holds_secret(path)]


def holds_secret(path):
    real = path.resolve()
    files = (file for file in real.rglob('*') if not file.is_symlink())
    return any(map(is_secret, (real, *files)))


def find_codex_companion():
    found = sorted(HOME.glob(CODEX_COMPANION))
    return found[-1] if found else None


def passed(stages):
    return not any(failures for _, failures in stages)


def headless_command(prompt, run):
    allowed = [f'Edit(/{run.report})']
    if run.edits_tree:
        allowed += [f'Edit(/{run.tree}/{rule})' for rule in EDITABLE_RULES] + [f'Edit(/{run.subject_file})']
    denied = [f'Edit(/{run.tree}/{place}{tail})' for place in PROTECTED for tail in ('', '/**')] + list(SECRET_READS)
    return [str(CLAUDE), '-p', prompt, *HEADLESS_MODEL, '--restricted', '--tools', HEADLESS_TOOLS, '--strict-mcp-config',
            '--no-chrome', '--permission-mode', 'dontAsk', '--add-dir', str(run.run_dir), str(run.report.parent),
            '--allowedTools', *allowed, '--disallowedTools', *denied, '--output-format', 'stream-json', '--verbose']


def inspect_run(run, code):
    stages = [('실행', run_failures(run, code))]
    for name, check in (('경로', path_failures), ('내용', content_failures)):
        if not passed(stages):
            break
        stages.append((name, check(run)))
    # 걸린 실행의 리포트도 다음 실행과 이어서 하기가 읽으므로 앞 단계와 상관없이 본다.
    return stages + [('리포트와 커밋 제목', note_failures(run))]


def run_failures(run, code):
    failures = []
    if code is None:
        failures.append(f'{HEADLESS_TIMEOUT_HOURS}시간 안에 끝나지 않아 claude를 멈춤')
    elif code:
        failures.append(f'종료 코드 {code}')
    if not is_report_written(run):
        failures.append('리포트 없음')
    return failures


def is_report_written(run):
    return is_regular(run.report) and run.report.stat().st_mtime >= run.started.timestamp()


def is_report_flagged(run, outcome):
    return any(failure.endswith(f' {run.report.name}') for name, failures in outcome.stages
               if name.startswith('리포트와 커밋 제목') for failure in failures)


def path_failures(run):
    failures = []
    for status, path in tree_changes(run.tree):
        if not run.edits_tree:
            failures.append(f'리포트만 남기는 실행의 변경 {path}')
        elif status != ' M':
            failures.append(f"{STATUS_NAMES.get(status, f'상태 {status.strip()}')} {path}")
        elif not is_editable(path):
            failures.append(f'허용 밖 {path}')
        elif not is_regular(run.tree / path):
            failures.append(f'일반 파일 아님 {path}')
    return failures


def tree_changes(tree):
    listing = subprocess.run(['git', '-C', str(tree), 'status', '--porcelain=v1', '-z', '--untracked-files=all',
                              '--ignored=matching', '--no-renames'], env=headless_env(), capture_output=True,
                             check=True).stdout
    return [(entry[:2].decode(), os.fsdecode(entry[3:])) for entry in listing.split(b'\0') if entry]


def is_editable(path):
    folded = path.casefold()
    rule_file = folded in (name.casefold() for name in EDITABLE_FILES) or (
        folded.endswith('.md') and any(inside(folded, folder.casefold()) for folder in EDITABLE_FOLDERS))
    return rule_file and not any(inside(folded, place.casefold()) for place in PROTECTED)


def is_regular(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def content_failures(run):
    memory = memory_files(run.tree)
    failures = []
    for _, path in tree_changes(run.tree):
        old = headless_git(run.tree, 'show', f'{run.start}:{path}').stdout
        failures += [f'{name} {path}' for name in file_failures(old, (run.tree / path).read_bytes(), path in memory,
                                                                 is_skill(path))]
    return failures


def file_failures(old, new, memory, skill):
    try:
        new = new.decode('utf-8')
    except UnicodeDecodeError:
        return ['UTF-8 아님']
    if has_control_char(new):
        return ['제어 문자']
    removed, added = changed_lines(old, new)
    changed = removed + added
    found = []
    if front_matter(old) != front_matter(new):
        found.append('머리말 바뀜')
    if any(fenced or FENCE_MARK.search(CODE_SPAN.sub('', line)) for line, fenced in changed):
        found.append('코드 블록 안 변경')
    if any('<!--' in CODE_SPAN.sub('', line) or '-->' in CODE_SPAN.sub('', line) for line, _ in changed):
        found.append('HTML 주석')
    if any(BANG_COMMAND.search(line) for line, _ in added):
        found.append('`!` 명령')
    if memory and any('@' in CODE_SPAN.sub('', line) for line, _ in changed):
        found.append('메모리 파일 @ 줄')
    if memory and moves_imports(old.split('\n'), new.split('\n'), removed):
        found.append('메모리 파일 구조')
    if skill and any('@' in CODE_SPAN.sub('', line) for line, _ in changed):
        found.append('스킬 본문 @ 줄')
    if any(has_invisible_char(line) for line, _ in added):
        found.append('보이지 않는 문자')
    if any(has_approval_word(line) for line, _ in changed):
        found.append('승인·권한 낱말')
    if any(SECRET_SHAPE.search(line) for line, _ in added):
        found.append('비밀 꼴')
    return found


def is_skill(path):
    # 스킬을 부르면 본문의 `!` 명령이 돌고 `@` 파일 참조도 펼쳐질 수 있다.
    return Path(path).name.casefold() == 'skill.md'


def changed_lines(old, new):
    old_lines, new_lines = old.split('\n'), new.split('\n')
    old_fenced, new_fenced = fenced_lines(old_lines), fenced_lines(new_lines)
    removed, added = [], []
    for tag, old_from, old_to, new_from, new_to in difflib.SequenceMatcher(
            None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag != 'equal':
            removed += zip(old_lines[old_from:old_to], old_fenced[old_from:old_to])
            added += zip(new_lines[new_from:new_to], new_fenced[new_from:new_to])
    return removed, added


def fenced_lines(lines):
    # CommonMark처럼 fence는 여는 것과 같은 문자로 그 길이 이상이고 뒤에 글이 없는 줄에서 닫힌다.
    # 백틱 fence의 정보 문자열에는 백틱이 없다.
    flags, opener = [], None
    for line in lines:
        found = FENCE.fullmatch(line)
        if opener is None and found and not (found[1][0] == '`' and '`' in found[2]):
            opener = found[1]
            flags.append(True)
            continue
        flags.append(opener is not None)
        if opener and found and found[1][0] == opener[0] and len(found[1]) >= len(opener) and not found[2].strip():
            opener = None
    return flags


def moves_imports(old_lines, new_lines, removed):
    """메모리 파일의 바뀌지 않은 `@` 줄을 켜거나 끌 수 있는 변경인지 본다."""
    outside = [line for line, fenced in removed if not fenced] + [
        line for line, fenced in zip(new_lines, fenced_lines(new_lines)) if not fenced]
    if any(opens_block(line) for line in outside):
        return True
    held = import_paragraphs(old_lines)
    return any(held.intersection(range(old_from, old_to)) or {old_from - 1, old_from} <= held
               for tag, old_from, old_to, _, _ in difflib.SequenceMatcher(
                   None, old_lines, new_lines, autojunk=False).get_opcodes() if tag != 'equal')


def opens_block(line):
    # 코드 스팬 밖 백틱과 `<`는 다른 줄까지 걸치는 코드 스팬과 HTML 블록을 연다. 들여쓴 `@` 줄은 윗줄에 따라 코드가 된다.
    text = CODE_SPAN.sub('', line)
    return '`' in text or '<' in text or ('@' in text and line[:1].isspace())


def import_paragraphs(lines):
    """`@`가 든 문단과 그 앞뒤 빈 줄의 줄 번호. 표, 목록, 제목 밑줄은 바로 붙은 줄로만 그 문단을 바꾼다."""
    held = set()
    for number, line in enumerate(lines):
        if '@' in CODE_SPAN.sub('', line):
            start = end = number
            while start > 0 and lines[start - 1].strip():
                start -= 1
            while end + 1 < len(lines) and lines[end + 1].strip():
                end += 1
            held.update(range(max(start - 1, 0), min(end + 2, len(lines))))
    return held


def front_matter(text):
    lines = text.split('\n')
    if lines[0].rstrip('\r') != '---':
        return ''
    end = next((number for number, line in enumerate(lines[1:], 1) if line.rstrip('\r') == '---'), len(lines))
    return '\n'.join(lines[:end + 1])


def has_control_char(text):
    # `\r`과 C1 제어 문자도 거른다. 다른 프로그램이 `\r`을 줄바꿈으로 읽으면 한 줄 안에 코드 블록을 끼울 수 있고,
    # 커밋 제목의 ESC는 `git log`를 볼 때 터미널 제어 문자가 된다.
    return any(unicodedata.category(char) == 'Cc' and char not in '\t\n' for char in text)


def has_invisible_char(text):
    return bool(IGNORABLE.search(text)) or any(unicodedata.category(char) == 'Cf' for char in text)


def has_approval_word(line):
    line = unicodedata.normalize('NFKC', line)
    joined = re.sub(r'\s', '', line)
    return any(word in joined for word in APPROVAL_WORDS) or bool(APPROVAL_ENGLISH.search(line))


def memory_files(tree):
    found, pending = set(), ['claude/CLAUDE.md']
    while pending:
        path = pending.pop()
        if path in found or '..' in Path(path).parts or not (tree / path).is_file():
            continue
        found.add(path)
        text = CODE_SPAN.sub('', (tree / path).read_text(encoding='utf-8', errors='replace'))
        pending += [f'claude/{name}' for name in MEMORY_IMPORT.findall(text)]
    return found


def note_failures(run):
    failures = []
    for path in (run.report, run.subject_file):
        if not is_regular(path):
            continue
        data = path.read_bytes()
        text = data.decode('utf-8', errors='replace')
        failures += [f'{name} {path.name}' for name, found in (
            ('제어 문자', has_control_char(text)), ('보이지 않는 문자', has_invisible_char(text)),
            ('비밀 꼴', SECRET_SHAPE.search(text)))
            if found]
    if len(commit_subject(run)) > SUBJECT_LIMIT:
        failures.append(f'커밋 제목 {SUBJECT_LIMIT}자 넘음')
    if commit_subject(run).startswith('#'):
        # `git commit -F`는 `#` 줄을 남기지만 company-guard commit-msg는 그 줄을 빼고 검사한다.
        failures.append('커밋 제목 # 시작')
    return failures


def commit_subject(run):
    written = run.subject_file.read_text(encoding='utf-8', errors='replace') if run.subject_file.is_file() else ''
    return written.strip().split('\n')[0].strip() or f'[문서] 주간 규칙 점검 {run.started:%Y-%m-%d}'


def commit_tree(run, paths):
    headless_git(run.tree, '--literal-pathspecs', 'add', '--', *paths)
    message = run.run_dir / 'commit-final.txt'
    message.write_text(f'{commit_subject(run)}\n\n{RUN_TRAILER} 주기 {run.started:%Y-%m-%d}\n', encoding='utf-8')
    for hook in (['pre-commit'], ['commit-msg', str(message)]):
        guarded = subprocess.run([str(REPO / 'mac/git/company-guard'), *hook], cwd=run.tree, env=headless_env(),
                                 stdin=subprocess.DEVNULL, capture_output=True)
        if guarded.returncode:
            return [f'company-guard {hook[0]}']
    committed = headless_git(run.tree, 'commit', '--quiet', '-F', str(message), check=False)
    return [f'git commit 종료 코드 {committed.returncode}'] if committed.returncode else []


def landed_failures(run, base, final, inspected):
    # 사본 검사는 시작 커밋 기준이다. 그사이 main이 고친 파일을 옮기거나 문맥을 바꿨을 수 있어 live에 들어갈 차이를 다시 본다.
    entries = headless_git(run.tree, 'diff', '--raw', '-z', '--no-renames', '--no-abbrev', base, final).stdout.split('\0')
    memory = memory_files(run.tree)
    failures = []
    for meta, path in zip(entries[0::2], entries[1::2]):
        old_mode, new_mode, _, _, status = meta.lstrip(':').split()
        if (status, old_mode, new_mode) != ('M', '100644', '100644') or path not in inspected or not is_editable(path):
            failures.append(f'검사한 규칙 문서 변경 아님 {status} {old_mode} {new_mode} {path}')
            continue
        old = headless_git(run.tree, 'show', f'{base}:{path}').stdout
        new = subprocess.run(['git', '-C', str(run.tree), 'cat-file', 'blob', f'{final}:{path}'], env=headless_env(),
                             capture_output=True, check=True).stdout
        failures += [f'{name} {path}' for name in file_failures(old, new, path in memory, is_skill(path))]
    return failures


def check_final_tree(run):
    imported = IMPORT_LINE.findall((run.tree / 'claude/CLAUDE.md').read_text(encoding='utf-8'))
    missing = [name for name in imported
               if not (run.tree / 'claude' / name).is_file() and not (REPO / 'private/claude' / name).is_file()]
    if missing:
        return [f"가져오는 파일 없음 {', '.join(missing)}"], None
    with private_linked(run.tree):
        with (run.run_dir / 'check.txt').open('wb') as output:
            code, _, _ = run_group(['python3', 'scripts/check.py'], CHECK_TIMEOUT_SECONDS, cwd=run.tree, stdout=output,
                                   stderr=subprocess.STDOUT)
        after = measure_linked(run.tree)
    if code is None:
        return [f'check.py가 {CHECK_TIMEOUT_SECONDS}초 안에 끝나지 않음'], after
    return ([f'check.py 종료 코드 {code}'] if code else []), after


@contextmanager
def private_linked(tree):
    link = tree / 'private'
    link.symlink_to(REPO / 'private')
    try:
        yield
    finally:
        link.unlink()


def measure_tree(tree):
    with private_linked(tree):
        return measure_linked(tree)


def measure_linked(tree):
    return measure_rules(tree)['rules'], capture_command('python3', tree / 'scripts/check-loaded-size.py')


def find_live_blocker(main, paths):
    head, tip = live_main()
    if head != 'refs/heads/main':
        return 'live HEAD가 main이 아님'
    if tip != main:
        return 'live main이 그사이 움직임'
    if headless_git(REPO, 'diff', '--cached', '--quiet', check=False).returncode:
        return 'live 인덱스에 스테이징이 있음'
    if headless_git(REPO, '--no-optional-locks', '--literal-pathspecs', 'status', '--porcelain', '--', *paths).stdout:
        return 'live의 같은 파일에 커밋 안 된 변경'
    return None


def live_main():
    return (headless_git(REPO, 'symbolic-ref', '--quiet', 'HEAD', check=False).stdout.strip(),
            headless_git(REPO, 'rev-parse', 'refs/heads/main').stdout.strip())


@contextmanager
def signals_held():
    # live 저장소에 쓰는 git 도중 신호 처리기의 SystemExit가 나면 subprocess가 git을 SIGKILL해 `.git/index.lock`이 남는다.
    # git이 끝날 때까지 신호를 미룬다. 막아 둔 신호는 자식 git도 물려받는다.
    held = {signal.SIGTERM, signal.SIGHUP}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, held)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def keep_branch(run, outcome, commit, reason):
    outcome.branch = f'rules-refresh/{run.started:%Y%m%d-%H%M%S}'
    with signals_held():
        headless_git(REPO, 'branch', outcome.branch, commit)
    outcome.result, outcome.candidate, outcome.branch_reason = 'branch', commit, reason
    return outcome


def reject(run, outcome, base, commit):
    if commit is None:
        headless_git(run.tree, 'add', '--all', '--force')
        change = headless_git(run.tree, 'diff', '--cached', '--binary', '--no-ext-diff', '--no-textconv', base)
    else:
        change = headless_git(run.tree, 'diff', '--binary', '--no-ext-diff', '--no-textconv', base, commit)
    outcome.diff = run.run_dir / 'rejected.diff'
    outcome.diff.write_text(change.stdout, encoding='utf-8', errors='surrogateescape')
    outcome.result, outcome.candidate = 'rejected', commit
    return outcome


def record_run(run, outcome, criteria):
    state = read_state()
    at = run.started.isoformat()
    state.setdefault('last_report_run', {key: value for key, value in state.get('last_run', {}).items()
                                         if key in ('at', 'report', 'result')})
    state['last_run'] = {'at': at, 'mode': '주기', 'criteria_sha256': criteria, 'report': str(run.report),
                         'result': outcome.result, 'candidate': outcome.candidate, 'branch': outcome.branch}
    if outcome.result in APPLIED_RESULTS:
        state['last_success'] = {'at': at, 'commit': outcome.live_commit or run.start, 'criteria_sha256': criteria}
    if outcome.headless_code == 0 and is_report_written(run) and not is_report_flagged(run, outcome):
        state['last_report_run'] = {'at': at, 'report': str(run.report), 'result': outcome.result}
    written = NOTES / 'state.json.tmp'
    written.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(written, NOTES / 'state.json')


def finish_report(run, outcome):
    if is_report_flagged(run, outcome) and is_regular(run.report):
        os.replace(run.report, run.flagged_report)
    if is_regular(run.report):
        first, _, rest = run.report.read_text(encoding='utf-8', errors='replace').partition('\n')
    else:
        missing = '걸려서 옮김' if is_regular(run.flagged_report) else '없음'
        first, rest = f'# 규칙 갱신 {run.started:%Y-%m-%d} 주기 · 리포트 {missing}', ''
    first = f'{first.rstrip()} · 바깥 검사 {outer_verdict(outcome)}'
    run.report.write_text(f'{first}\n{rest.rstrip()}\n\n{outer_section(run, outcome)}', encoding='utf-8')
    return first.lstrip('# ')


def outer_verdict(outcome):
    if outcome.result == 'branch':
        return f'브랜치 {outcome.branch}'
    if outcome.result == 'rejected':
        failed = [f"{name}({'; '.join(failures)})" for name, failures in outcome.stages if failures]
        return '걸림: ' + ', '.join(failed)[:300]
    return '통과'


def outer_section(run, outcome):
    lines = ['## 바깥 검사', f'- 결과: {RESULT_NAMES[outcome.result]}']
    lines += [f"- {name}: {'걸림: ' + '; '.join(failures) if failures else '통과'}" for name, failures in outcome.stages]
    if outcome.result == 'rejected':
        lines.append(f'- 반영하지 않은 변경: {outcome.diff}')
    if outcome.branch:
        lines.append(f'- 브랜치 {outcome.branch} ({outcome.branch_reason}): {outcome.candidate}')
    if is_regular(run.flagged_report):
        lines.append(f'- 걸린 리포트: {run.flagged_report}(다음 실행과 이어서 하기가 읽지 않는다)')
    if (run.run_dir / 'check.txt').is_file():
        lines.append(f"- check.py 출력: {run.run_dir / 'check.txt'}")
    lines.append(f'- 전후: {numbers_line(outcome.before, outcome.after)}')
    lines.append(f'- 다른 AI 검증: {outcome.cross_check}')
    return '\n'.join(lines) + '\n'


def numbers_line(before, after):
    if after is None:
        return '후 수치 없음(합친 트리 검사 전에 멈춤)'
    parts = [f'{name} {before[0][key]}→{after[0][key]}' for key, name in
             (('files', '파일'), ('sections', '절'), ('rules', '규칙'), ('lines', '줄'), ('duplicates', '중복'))]
    return ' · '.join(parts + [f'항상 읽히는 파일 {loaded_total(before[1])}→{loaded_total(after[1])}자'])


def loaded_total(output):
    found = LOADED_TOTAL.search(output.decode('utf-8', errors='replace'))
    return found[1] if found else '?'


def write_inputs(run_dir, started, state):
    success = state.get('last_success', {})
    carried_key = 'last_report_run' if 'last_report_run' in state else 'last_run'
    carried = state.get(carried_key, {})
    previous = report_path(carried['report']) if 'report' in carried else '없음'
    since = weekly_since(state)
    tool = Path(__file__).resolve()
    commands = {'inputs.txt': (tool, 'inputs', since), 'usage.txt': (tool, 'usage')}
    headers = {'inputs.txt': f"# state.json last_success.at {success.get('at', '없음')}\n"
                             f"# state.json last_success.criteria_sha256 {success.get('criteria_sha256', '없음')}\n"
                             f"# PR 대조 차례: {find_due_pr_eval_month(state, started) or '없음'}\n"
                             f"# state.json {carried_key}.report {previous}\n"
                             f"# state.json {carried_key}.result {carried.get('result', '없음')}\n"}
    for name, args in commands.items():
        (run_dir / name).write_bytes(headers.get(name, '').encode() + capture_command(sys.executable, *args))
    # 링크는 복사하지 않는다. `changed_paths`의 `stat`이 끊긴 링크에서 멈추므로 먼저 거른다.
    memories = changed_paths([path for path in sorted(HOME.glob(MEMORY_GLOB)) if not path.is_symlink()],
                             parse_time(since).timestamp())
    copies = [(path, run_dir / 'criteria' / path.name) for path in CRITERIA]
    copies += [(path, run_dir / 'memory' / path.parent.parent.name / path.name) for path in memories
               if not is_secret(path)]
    copies += [(path, run_dir / path.relative_to(REPO)) for path in private_rule_files()
               if path.suffix == '.md' and not path.is_symlink()]
    copies.append((NOTES / 'mapping.md', run_dir / 'mapping.md'))
    for source, target in copies:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def report_path(recorded):
    return Path(re.sub(r'^~(?=/)', lambda _: str(HOME), recorded)).resolve()


def find_due_pr_eval_month(state, today):
    last_month = f'{today.replace(day=1) - datetime.timedelta(days=1):%Y-%m}'
    return last_month if state.get('pr_eval', {}).get('month', '') < last_month else None


def capture_command(*command):
    code, output, errors = run_group(command, INPUT_TIMEOUT_SECONDS, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    status = f'없음({INPUT_TIMEOUT_SECONDS}초 안에 끝나지 않아 멈춤)' if code is None else str(code)
    return f'# 종료 코드 {status}\n'.encode() + output + ('# 오류 출력\n'.encode() + errors if errors else b'')


def claude_command(prompt, tools, allowed, denied):
    return [str(CLAUDE), '-p', prompt, *HEADLESS_MODEL, '--setting-sources', 'local', '--strict-mcp-config', '--no-chrome',
            '--permission-mode', 'dontAsk', '--tools', tools, '--allowedTools', *allowed, '--disallowedTools', *denied,
            '--output-format', 'stream-json', '--verbose']


def run_headless(command, cwd, transcript):
    """Return claude -p's exit code, or None when it was killed after HEADLESS_TIMEOUT_HOURS."""
    with transcript.open('w') as stream:
        return run_group(command, HEADLESS_TIMEOUT_HOURS * 3600, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT)[0]


def run_group(command, timeout, **options):
    """Return the exit code, or None when it was killed after `timeout` seconds, and the captured output."""
    run = subprocess.Popen([str(part) for part in command], env=headless_env(), stdin=subprocess.DEVNULL,
                           start_new_session=True, **options)
    try:
        output = run.communicate(timeout=timeout)
        return (run.returncode, *output)
    except subprocess.TimeoutExpired:
        kill_group(run.pid)
        return (None, *run.communicate())
    finally:
        # 명령이 같은 그룹에 남긴 자식도 끝낸다. 그룹 id는 리더가 끝나도 남은 자식이 있는 동안 쓸 수 있다.
        # 새 세션이나 그룹으로 옮긴 자식은 끝나지 않는다.
        kill_group(run.pid)
        run.wait()


def kill_group(pid):
    # macOS는 죽는 중인 프로세스만 남은 그룹에 ESRCH 대신 EPERM을 돌려준다.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def headless_git(path, *args, check=True):
    result = subprocess.run(['git', '-C', str(path), *args], env=headless_env(), stdin=subprocess.DEVNULL,
                            capture_output=True, encoding='utf-8', errors='surrogateescape')
    if check and result.returncode:
        raise RuntimeError(f"git {' '.join(args)} 종료 코드 {result.returncode}: {result.stderr.strip()}")
    return result


def headless_env():
    path = f'{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'
    # Print mode stops background subagents still running 10 minutes after the last turn, so a run that ends its turn
    # to wait for them exits without their results; 0 waits for them, and run_headless kills claude at its time limit.
    return {'HOME': str(HOME), 'USER': os.environ.get('USER', HOME.name), 'PATH': path, 'SHELL': '/bin/bash',
            'LANG': 'ko_KR.UTF-8', 'TMPDIR': os.environ.get('TMPDIR', '/tmp'), 'CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS': '0'}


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
