"""Own an isolated app-server; account changes stay in that server's memory."""

import os
import fcntl
import hashlib
import json
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import closing, contextmanager
from itertools import islice
from pathlib import Path
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import weakref

from base import (SWITCH_GATE, SWITCH_HOLD_SECONDS, missing_responses_auth, needs_account_check,
                  peer_process, process_start, remote_terminals)
from filelimit import raise_file_limit
from policy import DEFAULT_POLICY, UsageUnavailable, subscribed_profiles, to_usage, utilization
from profiles import BINARY, DEFAULT_SETTINGS, usage_account
from rpc import REQUEST_TIMEOUT, Rpc, RpcNotSent, RpcRejected, guard_request
from state import RUNTIME, load, read_checkpoint, save
from unix_ws import wait_ready


SOCKET = RUNTIME / "auto.sock"
CONTINUE_PROMPT = "이어서 해줘"
# A thread in systemError runs nothing; leaving it out of the wait keeps one failed thread
# from blocking every later switch.
QUIET = ("idle", "notLoaded", "systemError")
SCAN_COMPLETE = object()
# 자동 세션이 개인 홈(~/.codex)과 함께 쓰는 지침, 스킬, 훅, 실행 규칙이다.
SHARED_ITEMS = ("AGENTS.md", "skills", "agents", "rules", "plugins", "packages", "hooks.json", ".hook-trust")
# 감독이 이만큼 안에 읽은 대상 계정 값은 로그인 직전에 다시 조회하지 않는다.
RECENT_READING_SECONDS = 10
# 전환 표시를 남긴 뒤 중계기가 표시를 보기 전에 보낸 요청이 서버에 닿을 때까지 마지막 유휴 확인을 미루는 시간(초).
SWITCH_SETTLE_SECONDS = .2
# 전환 직전 재확인(is_still_idle)이 loaded 대화를 모두 다시 읽는 예산(초). 그동안 전환 표시가 터미널의 새 턴을 붙잡으므로
# 전환 때문에 새 턴이 늦게 시작하는 시간의 상한이다. 다시 읽는 데 이보다 오래 걸리는 서버에서는 전환하지 않는다.
SWITCH_RECHECK_SECONDS = 10
# 새 버전 후보 서버 확인(패키지 보존, 스키마 확인, 기동과 initialize 최대 30초)은 감독 루프 밖의 이 작업자에서 한다.
UPGRADE_STAGING = ThreadPoolExecutor(max_workers=1, thread_name_prefix='codex-upgrade')


class CleanupBudgetReached(Exception):
    pass


class ActivityChanged(RpcNotSent):
    """New local activity invalidated the check before the write."""


def drain_shared_server(path=SOCKET):
    """소켓 상대로 확인한 공유 서버에 Codex의 drain(SIGHUP)을 요청하고 그 PID를 돌려준다.

    서버는 새 턴 접수를 닫고 실행 중인 턴이 모두 끝나야 종료한다(app-server/src/lib.rs
    ShutdownState::update, 0.170.0).
    """
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(2)
        try:
            probe.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return None
        pid, _ = peer_process(probe)
        try:
            os.kill(pid, signal.SIGHUP)
        except ProcessLookupError:
            return None
    return pid


def prepare_home(home=RUNTIME, shared=Path.home() / ".codex", *, config):
    if not Path(config).exists():
        raise UsageUnavailable(f'Company configuration is missing: {config}')
    home = Path(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if home.stat().st_mode & 0o7777 != 0o700:
        home.chmod(0o700)
    # Company comes first, so the shared server opens with the company setup (MCP servers,
    # model); earlier versions linked the personal config here.
    target = home / "config.toml"
    previous_config = target.readlink() if target.is_symlink() else None
    if (target.is_file() and not target.is_symlink()
            or target.is_symlink() and target.readlink() != config):
        with tempfile.TemporaryDirectory(dir=home) as directory:
            replacement = Path(directory) / 'config.toml'
            replacement.symlink_to(config)
            if not target.is_symlink():
                # A setting saved by an automatic session replaced the link with a file; keep the latest
                # one and say where it went, since the company config does not have it.
                backup = home / 'previous-config.toml'
                new_backup = Path(directory) / 'previous-config.toml'
                os.link(target, new_backup)
                os.replace(new_backup, backup)
                for older in home.glob('previous-config-*'):
                    if older.is_dir() and not older.is_symlink():
                        shutil.rmtree(older)
                print(f'[codex] An automatic session saved settings; they are now in {backup}. '
                      f'Copy what you need into {config} (diff "{config}" "{backup}").', file=sys.stderr)
            os.replace(replacement, target)
    elif target.exists() and not target.is_symlink():
        raise UsageUnavailable(f'Cannot link shared configuration over {target}')
    else:
        link_missing(target, config)
    sources = {path.name: path for path in Path(config).parent.glob('*.config.toml')}
    for link in home.glob('*.config.toml'):
        if not link.is_symlink():
            continue
        source = sources.get(link.name)
        if source and source != link.readlink():
            with tempfile.TemporaryDirectory(dir=home) as directory:
                replacement = Path(directory) / link.name
                replacement.symlink_to(source)
                os.replace(replacement, link)
        elif not source and previous_config and link.readlink() == previous_config.parent / link.name:
            link.unlink()
    for name, source in sources.items():
        link_missing(home / name, source)
    for name in SHARED_ITEMS:
        target = home / name
        if not target.exists() and not target.is_symlink() and (shared / name).exists():
            link_missing(target, shared / name)


def missing_link_targets(home=RUNTIME):
    home = Path(home)
    links = [home / 'config.toml', *home.glob('*.config.toml'), *(home / name for name in SHARED_ITEMS)]
    return sorted(link.name for link in links if link.is_symlink() and not link.exists())


def link_missing(target, source):
    if not target.exists() and not target.is_symlink():
        try:
            target.symlink_to(source)
        except FileExistsError:
            if not target.is_symlink() or target.readlink() != source:
                raise


def server_package_cache(installed, home):
    if installed.parent.name == "bin" and installed.parent.parent.parent.parts[-2:] == ("Caskroom", "codex"):
        return home / "app-server-packages"
    return None


@contextmanager
def package_lock(packages):
    descriptor = os.open(packages, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


def preserve_server_package(binary, home):
    installed = Path(binary).resolve(strict=True)
    packages = server_package_cache(installed, home)
    if packages is None:
        return installed

    packages.mkdir(mode=0o700, exist_ok=True)
    with package_lock(packages):
        return cache_server_package(installed, packages)


def cache_server_package(installed, packages):
    release = installed.parent.parent
    current = packages / release.name
    manifest = '.switcher-checksums.json'

    def identity(package):
        # 0.169.0부터 Cask의 codex-package.json이 서버가 실행하는 파일(entrypoint, execServer)을 선언한다.
        declared = load(package / 'codex-package.json')
        for name in {f'bin/{installed.name}', *(declared[key] for key in ('entrypoint', 'execServer')
                                                if isinstance(declared.get(key), str))}:
            path = package / name
            if not path.is_file() or not os.access(path, os.X_OK):
                return None
        result = {}
        for path in sorted(package.rglob('*')):
            if path == package / manifest or not path.is_file():
                continue
            try:
                info = path.stat()
            except FileNotFoundError:
                return None
            if info.st_mode & 0o111 and not info.st_size:
                # 길이 0인 실행 파일은 복사나 설치가 중간에 끊긴 흔적이다.
                return None
            result[str(path.relative_to(package))] = [
                info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode]
        return result

    cached, original = identity(current), identity(release)
    recorded = load(current / manifest)
    source = recorded.get('source')
    # 원본이 같거나 온전하지 않거나 기록보다 파일을 잃었으면(Homebrew가 지우는 중) 기록한 그대로인 보관본을 쓴다.
    if cached and cached == recorded.get('cache') and (
            original is None or original == source or isinstance(source, dict) and bool(source.keys() - original.keys())):
        return current / "bin" / installed.name
    if original is None:
        raise UsageUnavailable(f"Codex package {release.name} has incomplete executables")
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=packages) as temporary:
        staging = Path(temporary)
        staged = staging / "package"
        # APFS clonefile로 블록을 공유해 복사한다. 다른 파일 시스템이면 cp가 일반 복사로 대신한다(man cp).
        subprocess.run(['/bin/cp', '-c', '-R', str(release), str(staged)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600, check=True)
        copied = identity(staged)
        sizes = {name: info[2] for name, info in original.items()}
        if copied is None or {name: info[2] for name, info in copied.items()} != sizes or identity(release) != original:
            raise UsageUnavailable(f"Codex package {release.name} changed during staging")
        save({'source': original, 'cache': copied}, staged / manifest)
        replaced = staging / 'replaced'
        if current.exists() or current.is_symlink():
            current.rename(replaced)
        try:
            staged.rename(current)
        except OSError:
            if replaced.exists() or replaced.is_symlink():
                replaced.rename(current)
            raise
    return current / "bin" / installed.name


def prune_server_packages(server_binary, home, keep=()):
    current = Path(server_binary).parent.parent
    packages = home / "app-server-packages"
    if current.parent != packages:
        return
    with package_lock(packages), tempfile.TemporaryDirectory(prefix=".staging-", dir=packages) as temporary:
        staging = Path(temporary)
        # 정리 중 종료돼도 다음 시작에서 반쯤 지운 릴리스를 재사용하지 않도록 먼저 이름을 옮긴다.
        for previous in packages.iterdir():
            if previous not in (current, staging) and previous.name not in keep and previous.is_dir() and not previous.is_symlink():
                previous.rename(staging / previous.name)


def verify_staged_login(binary, home):
    output = Path(home) / 'schema'
    subprocess.run([str(binary), 'app-server', 'generate-json-schema', '--experimental', '--out', str(output)],
                   env=dict(os.environ, CODEX_HOME=str(home)), stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=True)
    schema = json.loads((output / 'v2/LoginAccountParams.json').read_text())
    for variant in schema.get('oneOf', []):
        properties = variant.get('properties', {})
        if ('chatgptAuthTokens' in properties.get('type', {}).get('enum', ())
                and {'type', 'accessToken', 'chatgptAccountId'} <= properties.keys()
                and set(variant.get('required', ())) <= {'type', 'accessToken', 'chatgptAccountId', 'chatgptPlanType'}):
            return
    raise UsageUnavailable('Staged server does not support the registered workspace login interface')


def scan_request(client, method, params, deadline=None):
    if deadline is None:
        return client.request(method, params)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise UsageUnavailable('Idle scan budget exhausted')
    result = client.request(method, params, timeout=min(REQUEST_TIMEOUT, remaining))
    if time.monotonic() >= deadline:
        raise UsageUnavailable('Idle scan budget exhausted')
    return result


def next_loaded_cursor(page, cursors):
    cursor = page.get("nextCursor")
    if not cursor:
        cursors.clear()
        return None
    if not isinstance(cursor, str) or cursor in cursors:
        cursors.clear()
        raise UsageUnavailable('Repeated cursor while listing loaded threads')
    cursors.add(cursor)
    return cursor


def loaded_thread_ids(client, deadline=None):
    cursor = None
    cursors = set()
    while True:
        response = scan_request(client, 'thread/loaded/list', {'cursor': cursor}, deadline)
        yield from response['data']
        cursor = next_loaded_cursor(response, cursors)
        if not cursor:
            return


def loaded_threads(client, deadline=None, *, errors=None):
    """Yield (thread id, thread without turns) for every thread loaded in the runtime."""
    for thread_id in loaded_thread_ids(client, deadline):
        try:
            thread = scan_request(client, 'thread/read', {
                'threadId': thread_id, 'includeTurns': False,
            }, deadline).get('thread', {})
        except (OSError, UsageUnavailable) as exc:
            if errors is None:
                raise
            errors[thread_id] = type(exc).__name__
            continue
        yield thread_id, thread


def quiet(thread):
    return thread.get("status", {}).get("type") in QUIET


def all_idle(client, deadline=None, progress=None):
    if progress is None:
        return all(quiet(thread) for _, thread in loaded_threads(client, deadline))
    # Each RPC keeps its own timeout. Save the iterator between maintenance slices.
    if 'threads' not in progress:
        busy = progress.get('busy')
        try:
            still_busy = busy is not None and not quiet(
                client.request('thread/read', {'threadId': busy, 'includeTurns': False}).get('thread', {}))
        except RpcRejected:
            still_busy = False
        if still_busy:
            return False
        progress['threads'] = loaded_threads(client)
    for thread_id, thread in progress['threads']:
        progress['observed_at'] = time.monotonic()
        if not quiet(thread):
            progress['busy'] = thread_id
            return False
        if time.monotonic() >= deadline:
            return None
    return True


def newest_turn(client, thread_id):
    try:
        turns = client.request("thread/turns/list", {
            "threadId": thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
        }).get("data", [])
    except RpcRejected as error:
        if error.no_history:
            return None
        raise
    return turns[0] if turns else None


def read_held_threads(shared_socket):
    """살아 있는 터미널들의 중계기가 붙잡았다고 알린 대화 ID를 모은다.

    중계기 없이 공유 서버에 바로 붙은 터미널과 붙잡은 대화를 알리지 않는 중계기(held_threads를 적기 전 코드, 상태
    파일을 잃은 중계기)가 있으면 어느 대화가 터미널 없는지 몰라 UsageUnavailable을 낸다.
    """
    held = set()
    for pid, _tty, _stat, _command, endpoint, relay in remote_terminals():
        if endpoint == shared_socket:
            raise UsageUnavailable(f'A terminal is connected to the shared server without a relay: pid={pid}')
        if relay is not None:
            threads = relay.get('held_threads')
            if not isinstance(threads, list):
                raise UsageUnavailable(f'A terminal relay does not report its conversations: pid={pid}')
            held.update(threads)
    return held


def parent_of(thread):
    """하위 대화의 부모(parentThreadId)나 곁 대화가 붙은 대화(attachedToThreadId). 최상위 대화면 None이다."""
    return thread.get('parentThreadId') or thread.get('attachedToThreadId')


def orphaned_subagent(thread):
    """출처(source)가 하위 에이전트라는 구조값인데 부모를 알려 주지 않는 대화다. 서버가 만드는 승인 검토 대화의
    출처는 {"subagent": {"other": "guardian"}}이고 부모 대화 ID를 담지 않는다(12-07 공유 서버 상태 DB의 819개).
    어느 터미널의 대화에 딸렸는지 알 수 없으므로 터미널 없는 턴으로 멈추지 않는다."""
    return parent_of(thread) is None and isinstance(thread.get('source'), dict)


class Runtime:
    def __init__(self, profiles, home=RUNTIME, binary=BINARY, policy=DEFAULT_POLICY,
                 server_config=DEFAULT_SETTINGS.server_config):
        self.profiles, self.home, self.binary, self.policy = profiles, Path(home), binary, policy
        self.server_config = server_config
        self.socket = self.home / "auto.sock"
        self.process = self.client = None
        self.pid = None
        self.pid_start = None
        self.exit_watch = None
        self.active = None
        self.must_observe_account = False
        self.observed_account_id = None
        self.workspace_handoffs = {}
        self.continued = {}
        self.followups = {}
        self.invalid_receipts = {}
        self.invalid_followups = set()
        self.quota_periods = {}
        self.limit_failure = False
        self.continuation_seen = set()
        self.continuation_missing = None
        self.uncertain_continuations = {}
        self.uncertain_periods = {}
        self.unloaded_periods = {}
        self.rejected_continuations = {}
        self.missing_methods = set()
        self.missing_method_clients = {}
        self.continuation_error = None
        self.restore_error = None
        self.displaced_socket = None
        self.package_cleanup_error = None
        self.server_binary = None
        self.socket_connected = False
        self.before_drain = None
        self.drain_errors = {}
        self.interrupted_turns = {}
        self.detached_errors = {}
        self.detached_interrupts = {}
        self.initial_threshold_account = None
        self.continuation_future = None
        self.continuation_ids = deque()
        self.continuation_cursor = None
        self.continuation_cursors = set()
        self.continuation_started = False
        # 이번 이어하기 한 바퀴에서 실패한 대화와 이유. 한 바퀴가 끝나면 오류 문구에 넣고 비운다.
        self.continuation_failures = {}
        self.release_ids = deque()
        self.release_cursor = None
        self.release_cursors = set()
        self.idle_pool = None
        self.idle_job = None
        self.busy_thread = None
        self.activity_lock = threading.Lock()
        self.activity_serial = 0
        self.continuing_thread = None
        self.continuation_changed = False
        self.prepared_upgrade = None
        self.upgrade_staging = None
        self.upgrade_inspection = None
        self.upgrade_busy = None
        self.continuation_path = None
        self.next_subscription_scan = 0
        self.scanned_client = None
        self.new_subscriptions = set()
        self.held_subscriptions = set()
        self.release_retries = {}
        self.release_progress = {}
        self.settled_threads = {}

    def start(self, *, restore_account=None):
        prepare_home(self.home, config=self.server_config)
        self.continuation_path = self.home / 'continuation-receipts.json'
        try:
            self.load_continuations()
        except UsageUnavailable as error:
            self.continuation_error = str(error)
        if (self.socket.exists() or self.socket.is_symlink()) and not self.socket.is_socket():
            # 복원이나 수동 작업으로 생긴 파일이나 폴더는 지우지 않고 옮긴 뒤 그 자리에 새 서버를 띄운다.
            displaced = self.socket.with_name(f'{self.socket.name}.not-socket-{time.time_ns()}')
            self.socket.rename(displaced)
            self.displaced_socket = str(displaced)
        if self.socket.is_socket():
            probe = socket.socket(socket.AF_UNIX)
            try:
                probe.settimeout(2)
                probe.connect(str(self.socket))
            except (ConnectionRefusedError, FileNotFoundError):
                self.socket.unlink(missing_ok=True)
            else:
                self.pid, self.pid_start = peer_process(probe)
                self.socket_connected = True
                try:
                    self.observe_account()
                except UsageUnavailable:
                    # 연결한 서버의 계정만 확인하지 못했으면 실행 중과 같이 계정을 모르는 보류 상태로
                    # 인계한다. 감독의 첫 조회가 account_error로 남긴다. 연결조차 못 하면 시작 실패다.
                    if self.client is None:
                        raise
                if restore_account and self.active is None:
                    self.try_restore_account(restore_account)
                return
            finally:
                probe.close()
        # Every loaded conversation can retain MCP pipes and sockets in this one process.
        # macOS's inherited soft limit of 256 is insufficient for the shared server.
        raise_file_limit()
        server_binary = preserve_server_package(self.binary, self.home)
        # The company config locks logins to the company workspace; the shared server must also
        # accept the personal workspace. A terminal attached to it does not enforce the lock
        # (both measured on 0.168.0, 2026-11-13).
        # 감독의 Background 우선순위를 물려받지 않게 normal_priority.py가 같은 PID로 서버를 exec한다.
        report, reported = os.pipe()
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).with_name("normal_priority.py")), str(reported),
                 str(server_binary), "app-server", "-c", 'forced_chatgpt_workspace_id=""',
                 "--listen", "unix://" + str(self.socket)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=dict(os.environ, CODEX_HOME=str(self.home)),
                start_new_session=True, pass_fds=(reported,),
            )
        except BaseException:
            os.close(report)
            raise
        finally:
            os.close(reported)
        self.pid = self.process.pid
        try:
            with os.fdopen(report, 'rb') as stream:
                self.pid_start = process_start(self.pid)
                deadline = time.monotonic() + 20
                if not wait_ready([stream], timeout=max(0, deadline - time.monotonic())):
                    raise UsageUnavailable('Automatic Codex runtime did not start before the deadline')
                failure = os.read(stream.fileno(), 4096).decode(errors='replace')
            if failure:
                raise UsageUnavailable(f"Automatic Codex runtime did not start: {failure}")
            while True:
                if self.process.poll() is not None or time.monotonic() >= deadline:
                    raise UsageUnavailable("Automatic Codex runtime did not start")
                if self.socket.exists():
                    try:
                        self.client = self.connect()
                        break
                    except (ConnectionRefusedError, FileNotFoundError):
                        pass
                time.sleep(.01)
            self.socket_connected = True
            self.server_binary = server_binary
            if restore_account:
                self.try_restore_account(restore_account)
                if self.active == restore_account and not self.restore_error:
                    self.finish_package_cleanup()
        except BaseException:
            self.stop()
            raise

    def finish_package_cleanup(self):
        if self.server_binary is not None:
            try:
                prune_server_packages(self.server_binary, self.home)
            except OSError as error:
                self.package_cleanup_error = type(error).__name__
            else:
                self.package_cleanup_error = None
                self.server_binary = None

    def connect(self):
        return Rpc(self.binary, self.home, self.socket, {'account/chatgptAuthTokens/refresh': self.refresh},
                   notification=self.activity)

    def has_lost_socket(self):
        """연결했던 공유 소켓 경로가 사라졌다. 새 터미널은 이 서버에 붙지 못한다."""
        return self.socket_connected and not self.socket.is_socket()

    def observe_account(self):
        """Read the server's current identity even when another client changed it.

        Logging in again would restart every loaded thread's MCP servers, and token refresh
        requests reach every connection anyway (app-server/src/outgoing_message.rs in 0.169.0).
        """
        self.active = None
        self.must_observe_account = False
        if self.client is None or self.client.closed:
            if self.client:
                self.client.close()
            self.client = self.connect()
        response = self.client.request("account/read", {"refreshToken": False})
        self.observed_account_id = None
        if 'account' not in response:
            raise UsageUnavailable('Runtime did not report its current login')
        if response['account'] is None:
            return
        account = (response.get("workspaceRouting") or {}).get("chatgptAccountId")
        self.observed_account_id = account
        self.active = next((name for name, profile in self.profiles.items()
                            if account and profile.account_id == account), None)
        if self.active is None:
            for name, handoff in self.workspace_handoffs.items():
                if (name in self.profiles and account and handoff.get('previous') == account
                        and handoff.get('registered') == self.profiles[name].account_id):
                    return
            raise UsageUnavailable("Existing runtime account is outside the saved profiles")

    def running(self):
        if self.process is not None:
            alive = self.process.poll() is None
            if alive and not self.pid_start:
                self.pid_start = process_start(self.process.pid)
            return alive
        if not self.pid_start:
            return False
        if self.exit_watch:
            if not self.exit_watch.control([], 1, 0):
                return True
            self.exit_watch.close()
            self.exit_watch = None
            self.pid_start = None
            return False
        watch = None
        try:
            try:
                watch = select.kqueue()
                watch.control([select.kevent(self.pid, filter=select.KQ_FILTER_PROC,
                                             flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                             fflags=select.KQ_NOTE_EXIT)], 0, 0)
            except (OSError, ValueError):
                # The kernel may deny event registration. Only a confirmed exit or PID reuse
                # means this adopted server is gone.
                started = process_start(self.pid)
                if started:
                    return started == self.pid_start
                try:
                    os.kill(self.pid, 0)
                except ProcessLookupError:
                    return False
                except PermissionError:
                    pass
                return True
            started = process_start(self.pid)
            if not started:
                return True
            if started != self.pid_start:
                return False
            self.exit_watch, watch = watch, None
            return True
        finally:
            if watch is not None:
                watch.close()

    def drain_for_upgrade(self, installed):
        if self.prepared_upgrade != installed:
            if self.upgrade_staging is None or self.upgrade_staging[0] != installed:
                if self.upgrade_staging and not self.upgrade_staging[1].done():
                    return False
                self.upgrade_staging = installed, UPGRADE_STAGING.submit(self.stage_upgrade, installed)
            if not self.upgrade_staging[1].done():
                return False
            staging = self.upgrade_staging[1]
            self.upgrade_staging = None
            candidate = staging.result()
            self.prepared_upgrade = installed
            self.upgrade_inspection = None
            if isinstance(self.client.version, str):
                try:
                    prune_server_packages(candidate, self.home, keep=(self.client.version,))
                except OSError as error:
                    self.package_cleanup_error = type(error).__name__
        if self.client.closed:
            self.observe_account()
        if self.idle_pending or (self.continuation_future and not self.continuation_future.done()):
            return False
        with self.activity_lock:
            serial = self.activity_serial
        deadline = time.monotonic() + 4
        job = self.upgrade_inspection
        if not job or (job['serial'], job['client']) != (serial, self.client):
            if job and job['future'] and not job['future'].done():
                return False
            job = self.upgrade_inspection = {'serial': serial, 'client': self.client,
                'checks': self.upgrade_checks(self.client), 'future': None}
        try:
            while time.monotonic() < deadline:
                if job['future'] is None:
                    job['future'] = self.worker_pool().submit(next, job['checks'], SCAN_COMPLETE)
                try:
                    safe = job['future'].result(timeout=min(.05, max(0, deadline - time.monotonic())))
                except FutureTimeout:
                    if job['future'].done():
                        job['future'].result()
                    return False
                job['future'] = None
                if safe is SCAN_COMPLETE:
                    break
                if not safe:
                    self.upgrade_inspection = None
                    return False
            else:
                return False
        except Exception:
            self.upgrade_inspection = None
            raise
        self.upgrade_inspection = None
        return self.finish_upgrade(serial)

    def stage_upgrade(self, installed):
        """보존한 새 버전 패키지를 임시 홈에서 띄워 그 버전인지 확인하고 그 서버 경로를 돌려준다."""
        candidate = preserve_server_package(installed, self.home)
        with tempfile.TemporaryDirectory(dir=self.home) as probe:
            config = self.home / "config.toml"
            if config.exists():
                (Path(probe) / "config.toml").symlink_to(config)
            verify_staged_login(candidate, probe)
            with closing(Rpc(candidate, probe)) as client:
                if client.version != installed.parent.parent.name:
                    raise UsageUnavailable("The staged Codex server reported a different version")
        return candidate

    def upgrade_checks(self, client):
        if self.upgrade_busy is not None:
            # 직전 점검에서 바빴던 대화를 먼저 본다. 아직 바쁘면 다른 대화를 처음부터 다시 읽지 않는다.
            try:
                thread = client.request('thread/read', {'threadId': self.upgrade_busy, 'includeTurns': False})
            except (UsageUnavailable, OSError):
                thread = None
            if thread is not None:
                yield from self.thread_upgrade_checks(client, self.upgrade_busy, thread.get('thread', {}))
            self.upgrade_busy = None
        for thread_id, thread in loaded_threads(client):
            yield from self.thread_upgrade_checks(client, thread_id, thread)

    def thread_upgrade_checks(self, client, thread_id, thread):
        """대화 하나가 서버 교체를 막지 않는지 단계마다 알린다. 모두 통과할 때까지 그 대화를 바쁜 대화로 둔다."""
        self.upgrade_busy = thread_id
        yield quiet(thread) and not thread.get("ephemeral")
        params = {"threadId": thread_id}
        yield not self.experimental_list(client, "thread/backgroundTerminals/list", params)
        yield not self.experimental_list(client, "thread/queue/list", params)
        goal = client.request("thread/goal/get", params)["goal"]
        yield not goal or goal["status"] in ("complete", "paused", "blocked", "usageLimited", "budgetLimited")
        self.upgrade_busy = None

    def finish_upgrade(self, serial):
        self.observe_account()
        if self.active is None:
            raise UsageUnavailable("Cannot restore an unknown account after the update")
        self.profiles[self.active].tokens()
        if peer_process(self.client.websocket.socket) != (self.pid, self.pid_start):
            raise UsageUnavailable("The shared socket no longer belongs to the recorded runtime")
        # 대화를 하나씩 읽는 점검은 오래 걸릴 수 있고 감독은 터미널 대화의 새 턴을 보지 못한다. SIGHUP 직전에 다시
        # 읽어, 그사이 시작된 턴이 drain 120초 뒤 끊기지 않게 교체를 미룬다(로그인 직전 재확인과 같다).
        if not self.is_still_idle():
            return False
        # Codex의 SIGHUP은 유휴 확인 도중 시작한 턴도 끝까지 기다린다.
        with self.activity_lock:
            if serial != self.activity_serial:
                return False
            if self.before_drain:
                self.before_drain(self.active)
            os.kill(self.pid, signal.SIGHUP)
        return True

    def interrupt_running_turns(self):
        """drain 중인 서버는 새 턴 접수를 다시 열지 않고, 실행 중인 턴이 모두 끝나야 종료한다.

        app-server/src/lib.rs ShutdownState::update, turn_admission.rs begin_drain (0.170.0).
        그래서 interrupt를 보낸 뒤에는 그 대화들만 다시 보고, 아직 끝나지 않은 같은 턴에는 다시 보내지 않는다.
        """
        self.verify_own_server()
        retry = list(dict.fromkeys((*self.interrupted_turns, *self.drain_errors)))
        self.drain_errors = {}
        if self.interrupted_turns:
            threads = []
            for thread_id in retry:
                try:
                    threads.append((thread_id, self.client.request('thread/read', {
                        'threadId': thread_id, 'includeTurns': False}).get('thread', {})))
                except (UsageUnavailable, OSError) as error:
                    self.drain_errors[thread_id] = type(error).__name__
        else:
            threads = loaded_threads(self.client, errors=self.drain_errors)
        return self.interrupt_turns(threads, self.interrupted_turns, self.drain_errors)

    def interrupt_detached_turns(self):
        """어느 터미널도 붙잡지 않은 대화의 실행 중인 턴(터미널 없는 턴)에 turn/interrupt를 보내고
        [[대화 ID, 턴 ID], ...]를 돌려준다.

        하위 대화와 곁 대화는 자신이나 상위 대화(parent_of) 하나를 터미널이 붙잡았으면 붙은 것으로 본다. 터미널 목록은
        서버의 대화를 다 읽은 뒤에 읽는다. 그사이 터미널이 연 대화는 붙잡은 것으로 보인다.
        """
        self.verify_own_server()
        self.detached_errors = {}
        threads = list(loaded_threads(self.client, errors=self.detached_errors))
        loaded = {thread_id for thread_id, _ in threads} | self.detached_errors.keys()
        for gone in self.detached_interrupts.keys() - loaded:
            del self.detached_interrupts[gone]
        held = read_held_threads(self.socket)
        parents = {thread_id: parent_of(thread) for thread_id, thread in threads}
        attached = dict.fromkeys(held, True)

        def is_held(thread_id):
            seen = set()
            while thread_id is not None and thread_id not in attached:
                if thread_id in seen:
                    raise UsageUnavailable(f'Conversation ancestry loops: id={thread_id}')
                seen.add(thread_id)
                if thread_id not in parents:
                    # 서버가 내린 상위 대화는 읽어서 parents에 둔다. 같은 상위 대화를 둔 다른 대화는 다시 읽지 않는다.
                    parents[thread_id] = parent_of(self.client.request('thread/read', {
                        'threadId': thread_id, 'includeTurns': False})['thread'])
                thread_id = parents[thread_id]
            result = attached.get(thread_id, False)
            attached.update(dict.fromkeys(seen, result))
            return result

        detached = []
        for thread_id, thread in threads:
            try:
                if not quiet(thread) and not orphaned_subagent(thread) and not is_held(thread_id):
                    detached.append((thread_id, thread))
            except (UsageUnavailable, OSError) as error:
                self.detached_errors[thread_id] = type(error).__name__
        return self.interrupt_turns(detached, self.detached_interrupts, self.detached_errors)

    def verify_own_server(self):
        if self.client.closed:
            self.observe_account()
        if peer_process(self.client.websocket.socket) != (self.pid, self.pid_start):
            raise UsageUnavailable("The shared socket no longer belongs to the recorded runtime")

    def interrupt_turns(self, threads, sent, errors):
        """(대화 ID, 대화) 가운데 최신 턴이 실행 중인 대화에 turn/interrupt를 보내고 [[대화 ID, 턴 ID], ...]를 돌려준다.

        sent는 대화마다 interrupt를 보낸 턴 ID다. 아직 끝나지 않은 같은 턴에는 다시 보내지 않는다. 대화 하나의 실패는
        errors에 남기고 다음 대화를 본다.
        """
        interrupted = []
        for thread_id, thread in threads:
            try:
                if not isinstance(thread, dict) or not isinstance(thread.get('status'), dict):
                    raise UsageUnavailable('Invalid thread status')
                if quiet(thread):
                    sent.pop(thread_id, None)
                    continue
                turn = newest_turn(self.client, thread_id)
                if turn and (not isinstance(turn, dict) or not turn.get('status') or not turn.get('id')):
                    raise UsageUnavailable('Invalid turn status')
                if not turn or turn["status"] != "inProgress":
                    sent.pop(thread_id, None)
                    continue
                if sent.get(thread_id) == turn["id"]:
                    continue
                self.client.request("turn/interrupt", {"threadId": thread_id, "turnId": turn["id"]})
                sent[thread_id] = turn["id"]
            except (UsageUnavailable, OSError) as error:
                if not getattr(error, 'no_active_turn', False):
                    errors[thread_id] = type(error).__name__
                continue
            interrupted.append([thread_id, turn["id"]])
        return interrupted

    def login(self, tokens):
        self.client.request("account/login/start", {
            "type": "chatgptAuthTokens", **tokens,
        })

    def restore_account(self, name):
        self.observe_account()
        if self.active is None:
            self.login(self.profiles[name].tokens())
            self.observe_account()
        if self.active != name:
            raise UsageUnavailable("Updated runtime account did not match the previous account")

    def try_restore_account(self, name):
        try:
            self.restore_account(name)
        except (UsageUnavailable, OSError) as error:
            self.restore_error = f'{type(error).__name__}: {error}'

    def refresh(self, params, *, cancel=None):
        previous = params.get("previousAccountId")
        for profile in self.profiles.values():
            if previous and profile.account_id == previous:
                return profile.tokens(force=True, cancel=cancel) if cancel is not None else profile.tokens(force=True)
        raise UsageUnavailable("Unknown account requested a token refresh")

    def release_subscriptions(self):
        """한 대화씩 최대 2초 안에 정리하여 감독 루프에 제어를 돌려준다."""
        if self.continuation_future is not None and not self.continuation_future.done():
            return False
        if self.idle_pending:
            return False
        if self.client.closed:
            self.release_ids.clear()
            self.release_progress.clear()
            self.release_retries.clear()
            self.held_subscriptions.clear()
            with self.activity_lock:
                self.new_subscriptions.clear()
            self.scanned_client = None
            self.release_cursor = None
            self.release_cursors.clear()
            return True
        deadline = time.monotonic() + 2

        def request(method, params):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CleanupBudgetReached
            return self.client.request(method, params, timeout=remaining)

        if not self.release_ids:
            # 이 연결이 구독하는 대화는 연결 중에 서버가 만든 하위 대화뿐이고 그 알림으로 모인다.
            # loaded 전체 스캔은 놓친 구독이 없는지 연결마다 한 번만 확인한다.
            if self.release_cursor or self.scanned_client is not self.client:
                if not self.release_cursor:
                    self.held_subscriptions.clear()
                page = self.client.request('thread/loaded/list', {'cursor': self.release_cursor}, timeout=2)
                try:
                    self.release_cursor = next_loaded_cursor(page, self.release_cursors)
                except UsageUnavailable:
                    self.release_cursor = self.scanned_client = None
                    raise
                self.release_ids.extend(page.get('data', []))
                if not self.release_cursor:
                    self.scanned_client = self.client
            elif time.monotonic() >= self.next_subscription_scan:
                self.release_ids.extend(self.held_subscriptions)
                self.next_subscription_scan = time.monotonic() + 600
            with self.activity_lock:
                self.release_ids.extend(self.new_subscriptions)
                self.held_subscriptions |= self.new_subscriptions
                self.new_subscriptions.clear()
            now = time.monotonic()
            self.release_ids.extend(key for key, retry in self.release_retries.items() if now >= retry)
            self.release_ids = deque(dict.fromkeys(self.release_ids))
        if self.release_ids:
            thread_id = self.release_ids[0]
            params = {'threadId': thread_id}
            stamp = (thread_id, self.client, self.activity_serial)
            progress = self.release_progress.get(thread_id)
            if progress is None or progress[0] != stamp:
                self.release_progress[thread_id] = progress = stamp, {}
            completed = progress[1]

            def inspect(method, arguments):
                if method not in completed:
                    completed[method] = request(method, arguments)
                return completed[method]

            released = False
            try:
                thread = inspect('thread/read', {**params, 'includeTurns': False}).get('thread', {})
                # 언로드된 대화에는 놓을 구독이 없다.
                released = thread.get('status', {}).get('type') == 'notLoaded'
                if (not released and quiet(thread)
                        and not self.experimental_list(self.client, 'thread/backgroundTerminals/list', params, inspect)):
                    goal = inspect('thread/goal/get', params)['goal']
                    if ((not goal or goal.get('status') == 'complete')
                            and not self.experimental_list(self.client, 'thread/queue/list', params, inspect)):
                        @contextmanager
                        def unchanged():
                            with self.activity_lock:
                                if self.activity_serial != stamp[2]:
                                    raise ActivityChanged('Activity during subscription cleanup')
                                yield
                        if self.activity_serial == stamp[2]:
                            with guard_request('thread/unsubscribe', unchanged):
                                request('thread/unsubscribe', params)
                            released = True
            except CleanupBudgetReached:
                return False
            except RpcRejected:
                # 서버가 대화를 내렸다는 확정 응답이라 같은 질문을 다시 보내도 결과가 같다.
                released = True
            except (UsageUnavailable, OSError):
                self.release_ids.popleft()
                if time.monotonic() < deadline:
                    self.release_progress.pop(thread_id, None)
                self.release_retries[thread_id] = time.monotonic() + 5
                raise
            self.release_retries.pop(thread_id, None)
            self.release_ids.popleft()
            self.release_progress.pop(thread_id, None)
            if released:
                self.held_subscriptions.discard(thread_id)
        return not self.release_ids and not self.release_cursor and not self.release_retries

    def take_limit_failure(self):
        with self.activity_lock:
            pending, self.limit_failure = self.limit_failure, False
            return pending

    def activity(self, method, params):
        owner = params.get('threadId') or (params.get('thread') or {}).get('id')
        with self.activity_lock:
            turn = params.get('turn') or {}
            if method == 'turn/completed' and needs_account_check(turn):
                self.limit_failure = True
            if method == 'account/updated':
                self.must_observe_account = True
                if self.continuing_thread:
                    self.continuation_changed = True
                    self.limit_failure = True
            if owner:
                if method in ('thread/started', 'turn/completed') or (method == 'thread/status/changed'
                        and params.get('status', {}).get('type') in QUIET):
                    self.new_subscriptions.add(owner)
                self.settled_threads.pop(owner, None)
            else:
                self.settled_threads.clear()
        if (method in ('thread/started', 'turn/started', 'turn/completed', 'thread/queue/changed',
                       'thread/goal/updated', 'thread/goal/cleared') or method == 'thread/status/changed'
                and params.get('status', {}).get('type') not in QUIET):
            with self.activity_lock:
                self.activity_serial += 1
                if self.continuing_thread and owner in (None, self.continuing_thread):
                    self.continuation_changed = True

    @property
    def idle_pending(self):
        return self.idle_job is not None and not self.idle_job['future'].done()

    def idle_ready(self, name, tokens):
        if self.idle_job is None:
            with self.activity_lock:
                # 직전 검사에서 바빴던 대화가 아직 바쁘면 앞의 쉬는 대화를 처음부터 다시 읽지 않는다.
                progress = {'observed_at': time.monotonic(), 'busy': self.busy_thread}
                self.idle_job = {'name': name, 'tokens': tokens, 'client': self.client,
                                 'serial': self.activity_serial, 'progress': progress,
                                 'future': self.worker_pool().submit(all_idle, self.client,
                                     deadline=time.monotonic() + 30, progress=progress)}
        job = self.idle_job
        try:
            idle = job['future'].result(timeout=.02)
        except FutureTimeout:
            if job['future'].done():
                self.idle_job = None
                idle = job['future'].result()
            else:
                return False
        except Exception:
            self.idle_job = None
            raise
        self.idle_job = None
        if idle is not None:
            self.busy_thread = job['progress']['busy'] if idle is False else None
        with self.activity_lock:
            valid = (time.monotonic() - job['progress']['observed_at'] < 300
                     and job['name'] == name and job['tokens'] == tokens
                     and job['client'] is self.client and job['serial'] == self.activity_serial)
            if valid and idle is None:
                job['future'] = self.worker_pool().submit(all_idle, self.client,
                    deadline=time.monotonic() + 30, progress=job['progress'])
                self.idle_job = job
            return valid and idle is True

    def worker_pool(self):
        if self.idle_pool is None:
            self.idle_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='codex-maintenance')
        return self.idle_pool

    def select(self, name, *, force=False, reading=None):
        if self.client.closed or self.must_observe_account:
            self.observe_account()
        if name == self.active:
            if self.idle_job is not None and not self.idle_pending:
                self.idle_job = None
            return True
        if not force and self.idle_pending:
            return False
        profile = self.profiles[name]
        tokens = profile.tokens()
        with self.activity_lock:
            serial = self.activity_serial
        if not force and not self.idle_ready(name, tokens):
            return False
        now = time.time()
        recent = reading is not None and 0 <= now - reading['observed_at'] <= RECENT_READING_SECONDS
        used = reading['used_percent'] if recent else profile.usage()['used_percent']
        initial_capacity = (self.initial_threshold_account == name and used < 100
                            and self.active not in subscribed_profiles())
        if not initial_capacity and not self.policy.available(to_usage(used, now), now):
            raise UsageUnavailable('Target account no longer has available quota')
        tokens = profile.tokens()
        old, old_id = self.active, self.observed_account_id
        with self.activity_lock:
            if not force and serial != self.activity_serial:
                return False
        self.observe_account()
        if self.active != old or old_id is not None and self.observed_account_id != old_id:
            return False
        with self.hold_new_turns():
            if not force and not self.is_still_idle(SWITCH_RECHECK_SECONDS):
                return False
            with self.activity_lock:
                if not force and serial != self.activity_serial:
                    return False
                self.activity_serial += 1
                serial = self.activity_serial
                self.settled_threads.clear()
                if self.continuing_thread:
                    self.continuation_changed = True
            @contextmanager
            def idle_at_send():
                with self.activity_lock:
                    if not force and serial != self.activity_serial:
                        raise ActivityChanged('New activity before account switch')
                    yield
            login_sent = False
            try:
                with guard_request('account/login/start', idle_at_send):
                    self.login(tokens)
                login_sent = True
                verified = self.client.request("account/rateLimits/read")
                owner = usage_account(verified, lambda: self.client.request("account/read", {"refreshToken": False}))
                if owner != profile.account_id:
                    raise UsageUnavailable("Runtime account verification did not match")
                if utilization(verified) >= (100 if initial_capacity else self.policy.threshold):
                    raise UsageUnavailable('Runtime rejected the target workspace capacity')
                self.active, self.observed_account_id = name, profile.account_id
                self.finish_package_cleanup()
                return True
            except Exception as error:
                if isinstance(error, ActivityChanged):
                    return False
                if isinstance(error, (RpcNotSent, RpcRejected)) and not login_sent:
                    raise
                self.active = None
                self.must_observe_account = True
                if old in subscribed_profiles():
                    try:
                        self.observe_account()
                        if self.active == name:
                            self.roll_back(old, name, serial, force=force)
                    except (UsageUnavailable, OSError):
                        self.active = None
                raise

    def roll_back(self, old, name, serial, *, force):
        """확인에 실패한 전환을 원래 계정으로 되돌린다.

        로그인 뒤 확인이 전환 표시 시간(SWITCH_HOLD_SECONDS)을 넘기면 중계기는 붙잡은 턴을 이미 보냈다. 되돌리는
        로그인도 계정을 바꾸므로 표시를 다시 두고, 그사이 터미널이 시작한 턴이 없을 때만 보낸다. 턴이 있으면 서버는
        확인한 대로 그 계정에 남고 감독이 다음 반복에서 다시 고른다.
        """
        tokens = self.profiles[old].tokens()
        with self.hold_new_turns():
            if not force and not self.is_still_idle(SWITCH_RECHECK_SECONDS):
                return
            self.observe_account()
            if self.active != name:
                return
            @contextmanager
            def rollback_guard():
                with self.activity_lock:
                    if serial != self.activity_serial:
                        raise ActivityChanged('Activity started before rollback')
                    yield
            with self.activity_lock:
                if serial != self.activity_serial:
                    raise ActivityChanged('Activity started before rollback')
            with guard_request('account/login/start', rollback_guard):
                self.login(tokens)
            self.observe_account()

    @contextmanager
    def hold_new_turns(self):
        """계정을 바꾸는 동안 이 서버의 터미널 중계기가 새 모델 호출을 붙잡게 공유 소켓 옆에 전환 표시를 둔다.

        감독 연결은 터미널이 연 대화를 구독하지 않아 그 대화의 새 턴을 보지 못한다(12-01 점검 S-042).
        """
        gate = self.socket.with_name(SWITCH_GATE)
        save({'pid': os.getpid(), 'expires_at': time.time() + SWITCH_HOLD_SECONDS}, gate)
        try:
            time.sleep(SWITCH_SETTLE_SECONDS)
            yield
        finally:
            gate.unlink(missing_ok=True)

    def is_still_idle(self, seconds=2):
        """로그인이나 SIGHUP 직전에 loaded 대화가 모두 쉬는지 seconds 예산으로 다시 읽는다.

        감독 연결은 TUI가 연 대화를 구독하지 않아 그 대화의 turn/started를 받지 못한다. 백그라운드
        유휴 검사 뒤 대상 계정 사용량 조회(네트워크) 동안 시작된 턴은 여기서만 보인다. 업데이트 교체는 전환 표시 없이
        부르므로 다시 읽는 사이 이미 읽은 대화에서 시작한 턴을 보지 못한다. 그 구간을 늘리지 않게 기본 예산은 2초다.
        """
        try:
            return all_idle(self.client, deadline=time.monotonic() + seconds)
        except UsageUnavailable:
            return False

    def continue_limited(self):
        """Continue quiet threads stopped by quota and recover their failed automatic followups.

        A turn started from this connection still sends its approval requests to the terminal
        that opened the thread (measured on 0.168.0, 2026-11-13).
        """
        if self.continuation_error:
            self.load_continuations()
            self.continuation_error = None
        if self.continuation_future is None:
            self.continuation_future = self.worker_pool().submit(self.continue_batch, self.client)
        try:
            complete = self.continuation_future.result(timeout=.02)
        except FutureTimeout:
            if not self.continuation_future.done():
                return False
            completed, self.continuation_future = self.continuation_future, None
            return completed.result()
        except Exception:
            self.continuation_future = None
            raise
        self.continuation_future = None
        return complete

    def continue_batch(self, client):
        """Keep the page cursor across bounded background batches."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if not self.continuation_ids:
                if self.continuation_started and not self.continuation_cursor:
                    failed = self.continuation_failures
                    if self.continuation_missing is None:
                        self.continuation_missing = deque()
                        for gone in self.continued.keys() - self.continuation_seen - self.uncertain_continuations.keys():
                            self.continued.pop(gone)
                        unloaded = (self.uncertain_continuations.keys() | self.followups.keys()) - self.continuation_seen
                        self.unloaded_periods = {key: value for key, value in self.unloaded_periods.items()
                                                 if key in unloaded}
                        # 언로드된 대화의 기록은 사용 주기가 바뀔 때까지 다시 읽어도 달라지지 않는다.
                        self.continuation_missing.extend(key for key in unloaded
                                                         if self.unloaded_periods.get(key) != self.quota_periods)
                        with self.activity_lock:
                            for gone in self.settled_threads.keys() - self.continuation_seen:
                                self.settled_threads.pop(gone)
                    if self.continuation_missing:
                        gone = self.continuation_missing.popleft()
                        # An unloaded conversation may return. Confirm deletion before permitting replay.
                        try:
                            client.request('thread/read', {'threadId': gone, 'includeTurns': False})
                            if gone in self.followups:
                                latest = newest_turn(client, gone)
                                turn_id, account, period = self.followups[gone]
                                # 계정의 사용 주기가 지난 기록은 다시 이어하기를 막을 일이 없다.
                                if latest and (latest['id'] != turn_id or latest['status'] == 'completed'
                                               or period != self.quota_periods.get(self.profile_name(account), 0)):
                                    self.remove_followup(gone)
                        except RpcRejected as error:
                            if not error.thread_missing:
                                continue
                            if gone in self.uncertain_continuations:
                                self.remove_receipt(gone)
                            self.continued.pop(gone, None)
                            if gone in self.followups:
                                self.remove_followup(gone)
                        except UsageUnavailable:
                            continue
                        self.unloaded_periods[gone] = dict(self.quota_periods)
                        continue
                    self.continuation_missing = None
                    self.continuation_started = False
                    self.continuation_failures = {}
                    self.continuation_seen.clear()
                    if failed:
                        details = '; '.join(f'{thread}: {reason}' for thread, reason in islice(failed.items(), 3))
                        raise UsageUnavailable(f'Some limited threads could not be continued ({len(failed)}): {details}')
                    return True
                page = scan_request(client, 'thread/loaded/list',
                                    {'cursor': self.continuation_cursor}, deadline)
                try:
                    self.continuation_cursor = next_loaded_cursor(page, self.continuation_cursors)
                except UsageUnavailable:
                    self.continuation_cursor = None
                    self.continuation_started = False
                    self.continuation_seen.clear()
                    self.continuation_failures.clear()
                    raise
                self.continuation_ids.extend(page.get('data', []))
                self.continuation_seen.update(page.get('data', []))
                self.continuation_started = True
                continue
            thread_id = self.continuation_ids[0]
            try:
                # Finish one thread with the per-RPC timeout; restarting its metadata phases
                # at every batch boundary would starve both slow and later threads.
                self.continue_thread(thread_id, client)
            except (UsageUnavailable, OSError, KeyError, AttributeError, IndexError, TypeError) as error:
                # 목록을 받은 뒤 끝난 대화는 이어 갈 것이 없다. 저장되지 않은 채 끝난 임시 대화는 「thread not loaded」로
                # 거절된다(12-07 실제 공유 서버에서 확인). 저장된 기록이 없어 다시 올라오지 않는다. 지워진 대화(「thread not
                # found」)도 같다.
                if not (getattr(error, 'thread_missing', False) or getattr(error, 'thread_unloaded', False)):
                    self.continuation_failures[thread_id] = f'{type(error).__name__}: {error}'
            self.continuation_ids.popleft()
        return False

    def continue_thread(self, thread_id, client):
        if thread_id in self.invalid_receipts or self.followup_key(thread_id) in self.invalid_followups:
            self.load_continuations()
            if thread_id in self.invalid_receipts or self.followup_key(thread_id) in self.invalid_followups:
                return
        with self.activity_lock:
            cached = self.settled_threads.get(thread_id)
            if cached and cached[0] is client and cached[1] == self.continuation_period():
                return
            self.continuing_thread, self.continuation_changed = thread_id, False
        try:
            self._continue_thread(thread_id, client)
        finally:
            with self.activity_lock:
                self.continuing_thread = None

    def _continue_thread(self, thread_id, client):
        thread = client.request('thread/read', {
            'threadId': thread_id, 'includeTurns': False,
        }).get('thread', {})
        # A parent drives its sub-agents; direct turn/start on a child is rejected.
        # 임시(ephemeral) 대화는 서버가 턴 목록, goal, 대기열을 주지 않아(0.169.0과 0.174.0 app-server에서 확인) 한도로
        # 멈췄는지 알 수 없다. 터미널 중계(idle.py)처럼 읽지 않고 넘긴다.
        if thread.get('parentThreadId') or thread.get('ephemeral') or not quiet(thread):
            return
        turn = newest_turn(client, thread_id)
        period = self.continuation_period()
        prior = self.followups.get(thread_id)
        auth_retry = bool(prior and turn and prior[0] == turn['id'] and turn['status'] == 'failed'
                          and missing_responses_auth(turn))
        if prior and turn:
            if prior == [turn['id'], *period] and turn['status'] == 'failed' and not auth_retry:
                return
            if prior[0] != turn['id'] or turn['status'] == 'completed':
                self.remove_followup(thread_id)
        uncertain = self.uncertain_continuations.get(thread_id)
        if uncertain and turn and turn['id'] != uncertain:
            submitted_period = self.uncertain_periods.get(thread_id)
            # An unknown send can also be followed by a manual turn. Only an acknowledged
            # automatic turn is eligible for the additional missing-auth retry.
            if (turn['status'] == 'failed' and not missing_responses_auth(turn)
                    and (submitted_period is None or submitted_period == period)):
                self.followups[thread_id] = [turn['id'], *period]
                self.store_followups(thread_id)
            self.uncertain_continuations.pop(thread_id, None)
            self.store_continuations()
            if self.followups.get(thread_id) == [turn['id'], *period] and not auth_retry:
                return
        if (not turn or self.continued.get(thread_id) == turn['id'] or turn['status'] != 'failed'
                or not auth_retry and (turn.get('error') or {}).get('codexErrorInfo') != 'usageLimitExceeded'):
            if turn and turn['status'] == 'completed':
                self.settle(thread_id, client)
            return
        if self.continuation_changed or self.rejected_continuations.get(thread_id) == [turn['id'], *period]:
            return
        goal = client.request('thread/goal/get', {'threadId': thread_id})['goal']
        # 실패한 턴이 시작되기 전에 바뀐 goal 상태는 그 턴을 멈추라는 뜻이 아니다.
        if (goal and goal['status'] not in ('active', 'usageLimited')
                and (turn.get('startedAt') is None or goal['updatedAt'] >= turn['startedAt'])):
            self.settle(thread_id, client)
            return
        if self.experimental_list(client, 'thread/queue/list', {'threadId': thread_id}):
            return
        if auth_retry and not self.can_retry_after_missing_auth(client, thread_id, turn):
            return
        latest = newest_turn(client, thread_id)
        if self.continuation_changed or latest != turn:
            return
        if self.experimental_list(client, 'thread/queue/list', {'threadId': thread_id}) or self.continuation_changed:
            return
        self.uncertain_continuations[thread_id] = turn['id']
        self.uncertain_periods[thread_id] = period
        self.store_continuations()
        self.continued[thread_id] = turn['id']
        @contextmanager
        def unchanged_at_send():
            with self.activity_lock:
                if self.continuation_changed:
                    raise ActivityChanged('Conversation changed before continuation')
                yield
        try:
            with guard_request('turn/start', unchanged_at_send):
                result = client.request('turn/start', {
                    "threadId": thread_id, "input": [{"type": "text", "text": CONTINUE_PROMPT}],
                })
        except (RpcRejected, RpcNotSent) as error:
            self.continued.pop(thread_id, None)
            self.uncertain_continuations.pop(thread_id, None)
            self.store_continuations()
            if isinstance(error, RpcRejected):
                # 서버가 같은 실패 턴과 계정과 사용 주기로 다시 받아 줄 근거가 없다. 서버 교체(drain) 같은
                # 일시 거절도 있어 감독 메모리에만 둔다. 새 서버나 감독 재시작 뒤에는 한 번 더 보낸다.
                self.rejected_continuations[thread_id] = [turn['id'], *period]
                return
            if isinstance(error, ActivityChanged):
                return
            raise
        except UsageUnavailable:
            self.uncertain_continuations[thread_id] = turn['id']
            raise
        else:
            started = (result.get('turn') or {}).get('id') if isinstance(result, dict) else None
            if not isinstance(started, str) or not started:
                raise UsageUnavailable('Continuation acknowledgement did not identify the new turn')
            self.followups[thread_id] = [started, *period]
            self.store_followups(thread_id)
            self.uncertain_continuations.pop(thread_id, None)
            self.store_continuations()

    def can_retry_after_missing_auth(self, client, thread_id, turn):
        # Only the first automatic followup to a quota failure gets an auth retry.
        # Reading the two turn headers also works with checkpoints from older supervisors.
        recent = client.request('thread/turns/list', {
            'threadId': thread_id, 'limit': 2, 'sortDirection': 'desc', 'itemsView': 'notLoaded',
        })['data']
        if len(recent) != 2 or recent[0]['id'] != turn['id'] or recent[1]['status'] != 'failed':
            return False
        if (recent[1].get('error') or {}).get('codexErrorInfo') != 'usageLimitExceeded':
            return False
        profile = self.profiles.get(self.active)
        if not profile or not profile.account_id:
            return False
        usage = client.request('account/rateLimits/read')
        owner = usage_account(usage, lambda: client.request('account/read', {'refreshToken': False}))
        now = time.time()
        return owner == profile.account_id and self.policy.available(to_usage(utilization(usage), now), now)

    def continuation_period(self):
        """지금 계정의 워크스페이스와 그 사용 주기. 이어하기 기록과, 끝난 대화를 다시 읽지 않는 캐시의 키다.
        계정이나 사용 주기가 바뀌기 전에는 끝난 대화를 이어 갈 일이 없다."""
        workspace = getattr(self.profiles.get(self.active), 'account_id', None)
        return [workspace if isinstance(workspace, str) else self.active, self.quota_periods.get(self.active, 0)]

    def experimental_list(self, client, method, params, request=None):
        """0.169.0과 0.172.0의 실험 API 목록을 읽는다.

        서버에서 그 메서드가 없어졌으면 빈 목록으로 보고 thread/read 상태와 턴 확인만으로 판단하며 상태에
        남겨 확인이 줄었음을 알린다.
        """
        missing_on = self.missing_method_clients.get(method)
        if missing_on is not None and missing_on() is client:
            return []
        try:
            if request is None:
                request = client.request
            return request(method, params)['data']
        except RpcRejected as error:
            if not error.method_missing:
                raise
            self.missing_methods.add(method)
            self.missing_method_clients[method] = weakref.ref(client)
            return []

    def settle(self, thread_id, client):
        """이어할 일이 없다고 확인한 대화는 그 대화의 활동이 관측되거나 지금 계정이나 사용 주기가 바뀌기 전까지
        다시 읽지 않는다."""
        with self.activity_lock:
            if not self.continuation_changed:
                self.settled_threads[thread_id] = (client, self.continuation_period())

    def profile_name(self, account):
        """이어하기 기록의 계정(workspace ID나 그것이 없을 때의 프로필 이름)을 가진 프로필."""
        return next((name for name, profile in self.profiles.items() if account in (name, profile.account_id)), None)

    @staticmethod
    def followup_key(thread_id):
        return hashlib.sha256(thread_id.encode()).hexdigest()

    def remove_receipt(self, thread_id):
        previous = self.uncertain_continuations.pop(thread_id)
        period = self.uncertain_periods.get(thread_id)
        try:
            self.store_continuations()
        except BaseException:
            self.uncertain_continuations[thread_id] = previous
            if period is not None:
                self.uncertain_periods[thread_id] = period
            raise

    def remove_followup(self, thread_id):
        previous = self.followups.pop(thread_id)
        try:
            self.store_followups(thread_id)
        except BaseException:
            self.followups[thread_id] = previous
            raise

    def store_followups(self, thread_id):
        if self.continuation_path:
            path = self.home / 'continuation-followups' / (self.followup_key(thread_id) + '.json')
            if thread_id not in self.followups and thread_id not in read_checkpoint(self.home / 'continuation-followups.json'):
                try:
                    path.unlink()
                except FileNotFoundError:
                    return
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
                return
            save({'thread_id': thread_id, 'value': self.followups.get(thread_id)}, path, durable=True)

    def store_continuations(self):
        self.uncertain_periods = {key: value for key, value in self.uncertain_periods.items()
                                  if key in self.uncertain_continuations}
        if self.continuation_path:
            receipts = {}
            if self.invalid_receipts:
                latest = read_checkpoint(self.continuation_path)
                receipts.update({key: latest[key] for key in self.invalid_receipts if key in latest})
            receipts.update({key: {'turn_id': turn, 'period': self.uncertain_periods[key]}
                             if key in self.uncertain_periods else turn
                             for key, turn in self.uncertain_continuations.items()})
            save(receipts, self.continuation_path, durable=True)

    def load_continuations(self):
        receipts = read_checkpoint(self.continuation_path)
        followups = read_checkpoint(self.home / 'continuation-followups.json')
        turns, periods, invalid_receipts, invalid_followups = {}, {}, {}, set()
        for key, value in receipts.items():
            if isinstance(value, str) and value:
                turns[key] = value
            elif (isinstance(value, dict) and isinstance(value.get('turn_id'), str)
                  and isinstance(value.get('period'), list) and len(value['period']) == 2):
                turns[key], periods[key] = value['turn_id'], value['period']
            else:
                invalid_receipts[key] = value
        directory = self.home / 'continuation-followups'
        if directory.is_symlink():
            raise UsageUnavailable('Invalid continuation checkpoint directory')
        try:
            with os.scandir(directory) as entries:
                paths = [Path(entry.path) for entry in entries if entry.name.endswith('.json')]
        except FileNotFoundError:
            paths = []
        except OSError as error:
            raise UsageUnavailable('Cannot read continuation checkpoint directory') from error
        for path in paths:
            try:
                if path.is_symlink():
                    raise ValueError
                checkpoint = read_checkpoint(path)
                key = checkpoint.get('thread_id')
                if not isinstance(key, str) or self.followup_key(key) != path.stem or 'value' not in checkpoint:
                    raise ValueError
                if checkpoint['value'] is None:
                    if key in followups:
                        del followups[key]
                    else:
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass  # A redundant tombstone is safe in a read-only checkpoint directory.
                else:
                    followups[key] = checkpoint['value']
            except (UsageUnavailable, ValueError):
                invalid_followups.add(path.stem)
        for key, value in list(followups.items()):
            if not isinstance(value, list) or len(value) != 3 or not isinstance(value[0], str):
                invalid_followups.add(self.followup_key(key))
                del followups[key]
        self.invalid_receipts, self.invalid_followups = invalid_receipts, invalid_followups
        self.uncertain_continuations, self.uncertain_periods, self.followups = turns, periods, followups
        self.continued.update(turns)

    def close(self):
        if self.upgrade_staging:
            self.upgrade_staging[1].cancel()
            self.upgrade_staging = None
        if self.exit_watch is not None:
            self.exit_watch.close()
            self.exit_watch = None
        try:
            if self.client:
                self.client.close()
        finally:
            self.client = None
            self.settled_threads.clear()
            if self.idle_pool:
                self.idle_pool.shutdown(wait=False, cancel_futures=True)
                self.idle_pool = None
                self.idle_job = None

    def stop(self):
        """새 서버 시작 실패와 명시적인 종료에서만 소유 프로세스를 내린다."""
        try:
            self.close()
        finally:
            if self.process and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
