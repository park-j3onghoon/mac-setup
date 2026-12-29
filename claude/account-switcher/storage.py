"""Private non-secret state and Claude Code's existing directory-lock protocol."""

from contextlib import contextmanager, ExitStack
import copy
import errno
import fcntl
import functools
import json
import os
from pathlib import Path
import stat
import threading
import time


# Claude Code 2.1.330-2.1.333 takes its lock directories with a bundled proper-lockfile, touches each every
# 5 s while holding it (7.5 s for .storage-write.lock) and takes over one untouched for longer than `stale`
# by removing it and creating it again: 60 s for .oauth_refresh.lock and ~/.claude.lock, 15 s for
# .storage-write.lock and the library default 10 s for ~/.claude.json.lock. The longest of them takes
# over no lock that a Claude session would not take over itself.
STALE_LOCK_SECONDS = 60
# No holder touches its lock while the Mac sleeps, yet the wall clock runs on: the first look after a long sleep
# finds every lock held through it untouched. So a lock is taken over only once it also kept its look this long,
# twice the longest update period, by the awake clock (time.monotonic, mach_absolute_time) (12-01 round-2
# review L1).
STALE_LOCK_AWAKE_SECONDS = 15
# Each Claude lock directory's look when this process first saw it so, and the awake time then.
_first_seen = {}
_owned_locks = threading.local()
MAX_CACHED_STATE_BYTES = 64 * 1024  # 128 cached snapshots retain at most 8 MiB of file contents.
SESSION_RECORDS = ('continue-', 'stop-', 'tasks-', 'plugin-reload-', 'background-')
# What an operator does when another switcher process holds one of these locks.
LOCK_ADVICE = {
    'daemon': 'stop the background service first (switcher.py service-uninstall; service-install '
              'starts it again), then run this again',
    'operation': 'another switcher command is changing accounts; retry in a few seconds',
}


class SwitcherError(RuntimeError):
    """An operator-safe error message, never an upstream response or token."""


class LockBusy(SwitcherError):
    """A different process currently owns the requested lock."""


class UnreadableStateFile(ValueError):
    """A state file that is not a JSON object. State files hold no secrets, so the message names it."""

    def __init__(self, path):
        super().__init__(f'State file is not a JSON object: {path}')
        self.path = Path(path)


class RetryLater(SwitcherError):
    """A condition that clears by itself; a later poll tries the same step again."""


def fingerprint(oauth):
    import hashlib  # here: the turn-end hook imports this module and must not load OpenSSL (about 3 ms)

    token = oauth.get('accessToken')
    if not isinstance(token, str) or not token:
        raise SwitcherError('Claude subscription OAuth access token is missing')
    return hashlib.sha256(token.encode()).hexdigest()


def email_key(value):
    """The address compared without case: Claude reports a login's address in lower case, whatever
    capitals init or the dashboard used."""
    return value.lower() if isinstance(value, str) else None


def read_json(path):
    with open(path, encoding='utf-8') as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise SwitcherError(f'Expected a JSON object: {Path(path).name}')
    return data


def json_text(value):
    return json.dumps(value, indent=2, allow_nan=False) + '\n'


def write_json(path, value):
    write_text(path, json_text(value))


def write_text(path, raw):
    # tempfile brings shutil and its compression modules, 11 ms of each turn-end hook (2026-12-01).
    import tempfile
    path = Path(path)
    if path.is_symlink():
        raise SwitcherError(f'Refusing to replace a symlink: {path.name}')
    fd, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', closefd=False) as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.close(fd)
        if os.path.exists(temporary):
            os.unlink(temporary)


class State:
    def __init__(self, root):
        self.root = Path(root).expanduser()
        if self.root.is_symlink():
            raise SwitcherError('State directory must not be a symlink')
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = self.root.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise SwitcherError('State directory must be owned by you with mode 0700')
        # name -> ((inode, mtime ns, size), bytes) of the last read. Every writer of this folder (State.save,
        # the dashboard) replaces a file, so the same identity means the same bytes.
        self.last_read = {}

    def load(self, name, default=None):
        """A new dict on every call, which the caller may change. A file is read again only when it changed;
        its kept bytes are parsed again rather than deep-copied (5.7 us against 19.8 us for runtime.json,
        2026-12-01)."""
        path = self.root / f'{name}.json'
        try:
            info = path.lstat()
        except FileNotFoundError:
            self.last_read.pop(name, None)
            return {} if default is None else default
        if stat.S_ISLNK(info.st_mode):
            raise SwitcherError('State files must not be symlinks')
        identity = (info.st_ino, info.st_mtime_ns, info.st_size)
        kept = self.last_read.get(name)
        raw = kept[1] if kept and kept[0] == identity else path.read_bytes()
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise UnreadableStateFile(path) from None
        if not isinstance(data, dict):
            raise UnreadableStateFile(path)
        if len(raw) > MAX_CACHED_STATE_BYTES:
            self.last_read.pop(name, None)
            return data
        if kept is None and len(self.last_read) >= 128:
            self.last_read.clear()
        self.last_read[name] = identity, raw
        return data

    def halt(self):
        """halt.json. A damaged one still halts: only resume, which replaces it, lets the writer go on."""
        try:
            return self.load('halt')
        except UnreadableStateFile as error:
            return {'reason': f'{error}; the writer stays halted until resume'}

    def load_record(self, name):
        """A record that a later save replaces. An empty or torn file, which a crash or a hand edit can
        leave, reads as no record, so the next save repairs it instead of every reader failing on it."""
        try:
            return self.load(name)
        except ValueError:
            return {}

    def save(self, name, data):
        write_json(self.root / f'{name}.json', data)

    def prune_handoffs(self, registry):
        active_ids, active_pids = None, set()
        cutoff = time.time() - 7 * 86400

        def ended(receipt):
            return ((not receipt.get('session_id') or receipt['session_id'] not in active_ids)
                    and (not receipt.get('pid') or receipt['pid'] not in active_pids))
        for path in self.root.glob('handoff-*.json'):
            key = path.stem.removeprefix('handoff-')
            if len(key) != 32 or any(c not in '0123456789abcdef' for c in key):
                continue
            try:
                if path.is_symlink() or path.stat().st_mtime >= cutoff:
                    continue
                if active_ids is None:
                    active_ids = set()
                    for registration in registry.glob('*.json'):
                        try:
                            session = read_json(registration)
                        except FileNotFoundError:
                            continue
                        except (ValueError, OSError, SwitcherError):
                            return
                        session_id, pid = session.get('sessionId'), session.get('pid')
                        if (session_id is not None and not isinstance(session_id, str)
                                or pid is not None and type(pid) is not int):
                            return
                        active_ids.add(session_id)
                        active_pids.add(pid)
                # Its helpers' locks only for a receipt to remove: taking each makes and removes its file here,
                # which wakes the watcher and the service, and a long-lived session's receipt was locked to be
                # kept at every sweep (12-07 round-3 review W6).
                if not ended(read_json(path)):
                    continue
                with self.lock('restart-' + key), self.lock('restart-resume-' + key):
                    if ended(read_json(path)) and path.stat().st_mtime < cutoff:
                        path.unlink()
            except (OSError, ValueError, SwitcherError):
                continue

    def prune_restart_locks(self):
        from itertools import chain
        for path in chain(self.root.glob('restart-*.lock'), self.root.glob('background-*.lock')):
            try:
                if not stat.S_ISREG(path.lstat().st_mode):
                    continue
                fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
            except FileNotFoundError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.path.samestat(os.fstat(fd), path.lstat()):
                    path.unlink()
            except (BlockingIOError, FileNotFoundError):
                pass
            finally:
                os.close(fd)

    @contextmanager
    def lock(self, name='operation', *, blocking=False, directory=None):
        path = (self.root if directory is None else Path(directory)) / f'{name}.lock'
        transient = name.startswith(('restart-', 'background-'))
        while True:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                try:
                    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
                    fcntl.flock(fd, flags)
                except BlockingIOError:
                    advice = f'; {LOCK_ADVICE[name]}' if name in LOCK_ADVICE else ''
                    raise LockBusy(f'Another switcher process holds {name}{advice}') from None
                if transient or name.startswith(SESSION_RECORDS):
                    # A contender can open the old inode just before its owner unlinks it.
                    try:
                        if not os.path.samestat(os.fstat(fd), path.stat()):
                            continue
                    except FileNotFoundError:
                        continue
                try:
                    yield fd
                finally:
                    if transient:
                        path.unlink()
                return
            finally:
                os.close(fd)

    def lock_held(self, name):
        """True while another process holds the lock name. Unlike lock() it creates and removes no file: the
        watcher and the service sleep until a file in this folder changes, and the watcher looking at the lock
        of its parked waits every round kept waking both (12-01 round-2 review W1)."""
        try:
            fd = os.open(self.root / f'{name}.lock', os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return False  # its holder creates it before taking it
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False


@contextmanager
def directory_locks(paths, timeout=5):
    """Claude's directory locks in this order. While a later one is busy the earlier ones are let go, so a
    Claude session waiting for them is not held up meanwhile; tries start 5 ms apart and double to 0.1 s. One
    untouched past STALE_LOCK_SECONDS is waited on past timeout until it may be taken over or is touched: the
    lock a dead holder left delays a call by up to STALE_LOCK_AWAKE_SECONDS and fails none."""
    deadline, pause = time.monotonic() + timeout, 0.005
    while True:
        with ExitStack() as stack:
            try:
                for path in paths:
                    stack.enter_context(directory_lock(path, timeout=0))
            except RetryLater:
                stack.close()
                takeovers = [at for at in map(takeover_at, paths) if at is not None]
                if time.monotonic() >= max([deadline, *takeovers]):
                    raise
            else:
                yield
                return
        time.sleep(pause)
        pause = min(pause * 2, 0.1)


@contextmanager
def directory_lock(path, timeout=5):
    """Reclaim our recorded directory once its kernel-held owner lock is released, and any directory once
    takeover_at allows it."""
    path = Path(path)
    owner = Path(str(path) + '.switcher-owner')
    held = _owned_locks.__dict__.setdefault('held', set())
    if owner in held:
        raise RetryLater(f'Claude is busy: lock={path.name}')
    deadline = time.monotonic() + timeout
    fd = os.open(owner, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.add(owner)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RetryLater(f'Claude is busy: lock={path.name}') from None
                time.sleep(0.1)
        try:
            recorded = json.loads(os.pread(fd, 1024, 0))
        except (ValueError, UnicodeDecodeError):
            recorded = None
        try:
            if recorded == directory_identity(path):
                path.rmdir()
        except FileNotFoundError:
            pass
        with owned_directory_lock(path, max(0, deadline - time.monotonic()), fd):
            yield
    finally:
        held.discard(owner)
        os.close(fd)


@contextmanager
def signal_handlers(handlers):
    import signal
    with ExitStack() as restore:
        for signum, handler in handlers:
            previous = signal.signal(signum, handler)
            restore.callback(signal.signal, signum, previous)
        yield


@contextmanager
def folder_changes(folder, listener=None):
    """Wait for state file changes or a connection on the watcher's optional local socket."""
    import select
    with ExitStack() as resources:
        descriptor = os.open(folder, os.O_RDONLY | os.O_EVTONLY)
        resources.callback(os.close, descriptor)
        queue = select.kqueue()
        resources.callback(queue.close)
        events = [select.kevent(descriptor, select.KQ_FILTER_VNODE,
                                select.KQ_EV_ADD | select.KQ_EV_CLEAR, select.KQ_NOTE_WRITE)]
        if listener is not None:
            events.append(select.kevent(listener.fileno(), select.KQ_FILTER_READ, select.KQ_EV_ADD))
        queue.control(events, 0)
        yield lambda timeout: queue.control(None, 1, timeout)


@functools.lru_cache(maxsize=None)
def renamex_np():
    import ctypes  # first use only: a turn-end hook imports this module and must not load ctypes
    return ctypes.CDLL(None, use_errno=True).renamex_np


def takeover_at(path):
    """The awake time from which the lock directory at path may be taken over, by its look now; None while it
    was touched within STALE_LOCK_SECONDS by the wall clock, or is gone. That is STALE_LOCK_AWAKE_SECONDS after
    this process first saw the look: a live holder touches it again before then, also after a wake."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    look = (info.st_ino, info.st_birthtime, info.st_mtime_ns)
    seen = _first_seen.get(path)
    if seen is None or seen[0] != look:
        seen = _first_seen[path] = (look, time.monotonic())
    if time.time() - info.st_mtime <= STALE_LOCK_SECONDS:
        return None
    return seen[1] + STALE_LOCK_AWAKE_SECONDS


def directory_identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_birthtime]


@contextmanager
def owned_directory_lock(path, timeout, owner_fd):
    import ctypes  # only the service takes Claude's locks, so a turn-end hook does not load it
    deadline = time.monotonic() + timeout
    # Record the inode before publishing it. A crash before publication leaves only staging.
    staged = path.with_name(path.name + '.switcher-staging')
    if staged.exists():
        staged.rmdir()
    staged.mkdir(mode=0o700)
    try:
        identity = directory_identity(staged)
        os.lseek(owner_fd, 0, os.SEEK_SET)
        os.ftruncate(owner_fd, 0)
        record = json.dumps(identity).encode()
        if os.write(owner_fd, record) != len(record):
            raise OSError('Incomplete Claude lock ownership record')
        os.fsync(owner_fd)
        # macOS renamex_np(RENAME_EXCL) never replaces another owner's empty lock.
        while renamex_np()(os.fsencode(staged), os.fsencode(path), 4) != 0:
            error = ctypes.get_errno()
            if error != errno.EEXIST:
                raise OSError(error, os.strerror(error))
            takeover = takeover_at(path)
            if takeover is not None and time.monotonic() >= takeover:
                try:
                    path.rmdir()
                except FileNotFoundError:
                    pass
                continue
            if time.monotonic() >= deadline:
                raise RetryLater(f'Claude is busy: lock={path.name}')
            time.sleep(0.1)
    finally:
        if staged.exists():
            staged.rmdir()
    stop = threading.Event()

    def heartbeat():
        while not stop.wait(1):
            try:
                if directory_identity(path) != identity:
                    return
                os.utime(path)
            except OSError:
                return

    thread = threading.Thread(target=heartbeat, daemon=True)
    started = False
    try:
        thread.start()
        started = True
        yield
        if directory_identity(path) != identity:
            raise SwitcherError('Claude credential lock ownership changed')
    finally:
        stop.set()
        if started:
            thread.join(timeout=2)
        try:
            if directory_identity(path) == identity:
                path.rmdir()
        except FileNotFoundError:
            pass


PRIO_DARWIN_PROCESS, PRIO_DARWIN_BG = 4, 0x1000  # <sys/resource.h>; os.PRIO_DARWIN_* needs Python 3.12


@contextmanager
def normal_priority():
    """Run at normal priority while holding Claude Code's locks. launchd's Background ProcessType made
    /usr/bin/security about 3 times slower (14 to 45 ms), and Claude sessions wait on these locks meanwhile."""
    background = os.getpriority(PRIO_DARWIN_PROCESS, 0) == 1
    if background:
        os.setpriority(PRIO_DARWIN_PROCESS, 0, 0)
    try:
        yield
    finally:
        if background:
            os.setpriority(PRIO_DARWIN_PROCESS, 0, PRIO_DARWIN_BG)


class LiveClaude:
    def __init__(self, config_home, config_path, vault):
        self.home = Path(config_home).expanduser().resolve()
        self.config = Path(config_path).expanduser().resolve()
        self.vault = vault
        self.parsed_config = (None, None)  # the last ~/.claude.json bytes read and their oauthAccount

    def locks(self):
        return [self.home / '.oauth_refresh.lock', Path(str(self.home) + '.lock'),
                Path(str(self.config) + '.lock')]

    @contextmanager
    def locked(self):
        with normal_priority(), directory_locks(self.locks()):
            yield

    @contextmanager
    def locked_for_write(self):
        """locked(), plus the secure-storage lock Claude Code 2.1.333 alone holds for its own
        read-modify-write of the login item (MCP tokens, overflow slots): ~/.claude/.storage-write.lock."""
        with normal_priority(), directory_locks([*self.locks(), self.home / '.storage-write.lock']):
            yield

    def read(self):
        """The login item and account, for a caller that decides under Claude's locks what to write. The
        access token may be empty: Claude Code 2.1.332 empties it when the server refuses its refresh token,
        until the next /login."""
        return self.parse(self.vault.read_active(), self.config.read_bytes())

    def read_snapshot(self):
        """read() taking Claude's locks only for the login item and the bytes of ~/.claude.json, which is
        parsed after they are released (291 KB on 2026-12-01)."""
        with self.locked():
            blob, raw = self.vault.read_active(), self.config.read_bytes()
        return self.parse(blob, raw)

    def parse(self, blob, raw):
        if not isinstance(blob, dict) or not isinstance(blob.get('claudeAiOauth'), dict):
            raise SwitcherError('Default Claude subscription login was not found')
        account = self.account(raw)
        if not isinstance(account, dict) or not account.get('emailAddress'):
            raise SwitcherError('Default Claude account identity is missing')
        return blob, account

    def account(self, raw):
        """oauthAccount of these ~/.claude.json bytes, parsed again only when they changed."""
        if raw != self.parsed_config[0]:
            config = json.loads(raw)
            if not isinstance(config, dict):
                raise SwitcherError(f'Expected a JSON object: {self.config.name}')
            self.parsed_config = (raw, config.get('oauthAccount'))
        return copy.deepcopy(self.parsed_config[1])

    def write_account(self, account, *, approve_move=False):
        """approve_move: the replaced account and this one are both roster accounts, so Claude Code's sessions
        that started on either go on with the other without asking (account_moves)."""
        config = read_json(self.config)
        if approve_move:
            config.setdefault('approvedAccountMoves', {}).update(account_moves(config['oauthAccount'], account))
        config['oauthAccount'] = account
        write_json(self.config, config)


def account_moves(first, second):
    """approvedAccountMoves entries, as Claude Code 2.1.337 keys them, for sessions moving either way between first
    and second; 2.1.341 honours them (README, 2026-12-10)."""
    first_key, second_key = (f"login:{a['accountUuid']}:{a.get('organizationUuid') or ''}" for a in (first, second))
    return {f'{first_key}>{second_key}': True, f'{second_key}>{first_key}': True}
