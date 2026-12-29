"""Observe versioned plugin hooks on a managed terminal's existing app-server subscription."""

from collections import namedtuple
import json
from pathlib import Path
import re
import shlex
import time

from base import save


LAST_HOOK_REPORT = 'last-plugin-hook.json'
PACKAGE_PART = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._+-]{0,127}\Z')
# uv, Python and the shell each report the path of a missing script differently.
MISSING_EXECUTABLE = re.compile(
    r'Failed to spawn:[ \t]*(?P<spawn>[^\r\n]+)\r?\n[^\r\n]*(?:No such file or directory|\bos error 2\b)'
    r"""|can't open file (?P<python>['"][^\r\n]+?['"]): \[Errno 2\] No such file or directory"""
    r'|^(?:/[^:\r\n]+|(?:ba)?sh): (?P<shell>/[^\r\n]+): No such file or directory'
    r'|^(?:/[^:\r\n]+/)?zsh:\d+: no such file or directory: (?P<zsh>/[^\r\n]+)', re.MULTILINE)


# 중계기가 불러오는 모듈이라 dataclasses 대신 namedtuple과 보통 클래스를 쓴다. dataclasses는 inspect까지 불러와
# 중계기마다 RSS 1.3MiB를 더 차지한다(12-07 측정, 3.10).
# missing_file은 사라진 버전 안의 상대 경로이고, 성공한 실행이면 None이다.
HookCompletion = namedtuple('HookCompletion', 'plugin version declaration relative_declaration order missing_file')


class HookIssue:
    def __init__(self, version, failed_turn, files):
        self.version = version
        self.failed_turn = failed_turn
        self.files = files
        self.checking = None
        self.orders = set()
        self.incomplete = None


class PluginHooks:
    def __init__(self, directory):
        cache = directory / 'plugins' / 'cache'
        try:
            self.cache_paths = (cache, cache.resolve())
        except (OSError, RuntimeError):
            self.cache_paths = (cache,)
        self.report = directory / LAST_HOOK_REPORT
        self.pending = {}

    def completion(self, run):
        """Reduce the hook's own diagnostic before the original wire bytes enter the forwarding queue."""
        if (not isinstance(run, dict) or run.get('eventName') != 'preToolUse' or run.get('source') != 'plugin'
                or run.get('handlerType') != 'command' or run.get('executionMode') != 'sync'
                or not isinstance(run.get('sourcePath'), str) or type(run.get('displayOrder')) is not int):
            return None
        status = run.get('status')
        if status not in ('completed', 'blocked', 'failed'):
            return None
        declaration = Path(run['sourcePath'])
        for cache in self.cache_paths:
            if declaration.is_relative_to(cache):
                break
        else:
            return None
        parts = declaration.relative_to(cache).parts
        if len(parts) < 4 or '..' in parts or not all(PACKAGE_PART.fullmatch(part) for part in parts[:3]):
            return None
        market, name, version = parts[:3]
        script = None
        if status != 'completed':
            # A guard can intentionally return the same exit code as a missing executable.
            # Require its ENOENT to name a file in the vanished version and a replacement declaration on disk.
            roots = tuple(root.joinpath(*parts[:3]) for root in self.cache_paths)
            entries = run.get('entries')
            if not isinstance(entries, list):
                return None
            for entry in entries:
                if isinstance(entry, dict) and entry.get('kind') in ('error', 'feedback'):
                    script = missing_executable(entry.get('text'), roots)
                    if script is not None:
                        break
            if script is None:
                return None
            package = cache / market / name
            try:
                (package / version).stat()
                return None
            except FileNotFoundError:
                try:
                    replacement = any(child.joinpath(*parts[3:]).is_file() for child in package.iterdir()
                                      if child.name != version and PACKAGE_PART.fullmatch(child.name))
                except OSError:
                    return None
                if not replacement:
                    return None
            except OSError:
                return None
        return HookCompletion(f'{name}@{market}', version, declaration, parts[3:], run['displayOrder'], script)

    def notice(self, thread, turn, hook):
        key = (thread, hook.plugin, hook.relative_declaration)
        previous = self.pending.get(key)
        if hook.missing_file is not None:
            if previous and previous.version == hook.version:
                previous.files.add(hook.missing_file)
                previous.failed_turn = turn
                previous.checking = None
                return None
            self.pending[key] = HookIssue(hook.version, turn, {hook.missing_file})
            message = (f'[계정 자동변환기] 업데이트 후 {hook.plugin} {hook.version}의 PreToolUse 파일을 찾을 수 없습니다. '
                       '이 대화에서 다음 입력으로 새 턴이 시작되면 Codex가 hook을 다시 확인합니다.')
        else:
            if not previous or turn == previous.failed_turn:
                return None
            # displayOrder identifies a handler within a turn, but can shift between plugin versions.
            if previous.checking != (turn, hook.version):
                previous.checking = (turn, hook.version)
                previous.orders.clear()
            previous.orders.add(hook.order)
            if not confirmed(hook, previous):
                return None
            del self.pending[key]
            message = f'[계정 자동변환기] {hook.plugin} {hook.version}의 PreToolUse가 이 대화에서 실행됐습니다.'
        try:
            save({'thread_id': thread, 'plugin': hook.plugin, 'version': hook.version,
                  'status': 'missing' if hook.missing_file is not None else 'recovered', 'observed_at': time.time()}, self.report)
        except OSError:
            pass  # The terminal still receives its diagnosis when the status file cannot be written.
        return message

    def forget(self, thread):
        for key in [key for key in self.pending if key[0] == thread]:
            del self.pending[key]


def missing_executable(text, roots):
    if not isinstance(text, str):
        return None
    for match in MISSING_EXECUTABLE.finditer(text):
        target = Path(match[match.lastgroup].strip().strip("`'\""))
        for root in roots:
            if '..' not in target.parts and root in target.parents:
                return target.relative_to(root)
    return None


def confirmed(hook, issue):
    """Every synchronous command in this declaration ran in one later turn, including the missing script."""
    root = hook.declaration.parents[len(hook.relative_declaration) - 1]
    try:
        stamp = hook.declaration.stat()
        signature = (stamp.st_ino, stamp.st_mtime_ns, stamp.st_size, stamp.st_ctime_ns)
        if issue.incomplete and issue.incomplete[0] == signature and len(issue.orders) < issue.incomplete[1]:
            return False
        groups = json.loads(hook.declaration.read_bytes())['hooks']['PreToolUse']
        commands = [handler['command'] for group in groups for handler in group['hooks']
                    if handler.get('type') == 'command' and not handler.get('async') and not handler.get('asyncRewake')]
        if not commands or len(issue.orders) < len(commands):
            issue.incomplete = (signature, len(commands))
            return False
        arguments = {argument for command in commands for argument in shlex.split(command)}
        for path in issue.files:
            names = {str(path), f'./{path}', str(root / path), str((root / path).resolve()),
                     '${CLAUDE_PLUGIN_ROOT}/' + str(path), '$CLAUDE_PLUGIN_ROOT/' + str(path),
                     '${PLUGIN_ROOT}/' + str(path), '$PLUGIN_ROOT/' + str(path)}
            if arguments.isdisjoint(names) or not (root / path).is_file():
                return False
        return True
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        # Incomplete or unrecognised manifests cannot establish which handler succeeded.
        return False
