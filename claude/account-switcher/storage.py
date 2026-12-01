"""Private non-secret state and Claude Code's existing directory-lock protocol."""

from contextlib import contextmanager, ExitStack
import errno
import fcntl
import json
import os
from pathlib import Path
import stat
import threading
import time


class SwitcherError(RuntimeError):
    """An operator-safe error message, never an upstream response or token."""


class LockBusy(SwitcherError):
    """A different process currently owns the requested lock."""


class UnreadableStateFile(ValueError):
    """A state file that is not a JSON object. State files hold no secrets, so the message names it."""

    def __init__(self, path):
        super().__init__(f'State file is not a JSON object: {path}')
        self.path = Path(path)


def fingerprint(oauth):
    import hashlib  # here: the turn-end hook imports this module and must not load OpenSSL (about 3 ms)

    token = oauth.get('accessToken')
    if not isinstance(token, str) or not token:
        raise SwitcherError('Claude subscription OAuth access token is missing')
    return hashlib.sha256(token.encode()).hexdigest()


def email_key(value):
    if not isinstance(value, str):
        return None
    local, at, domain = value.rpartition('@')
    return local + at + domain.lower()


def read_json(path):
    with open(path, encoding='utf-8') as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise SwitcherError(f'Expected a JSON object: {Path(path).name}')
    return data


def write_json(path, value):
    raw = json.dumps(value, indent=2, allow_nan=False) + '\n'
    write_text(path, raw)


def write_text(path, raw):
    # tempfile brings shutil and its compression modules, 11 ms of each turn-end hook (2026-12-01).
    import tempfile
    path = Path(path)
    if path.is_symlink():
        raise SwitcherError(f'Refusing to replace a symlink: {path.name}')
    fd, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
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

    def load(self, name, default=None):
        path = self.root / f'{name}.json'
        if path.is_symlink():
            raise SwitcherError('State files must not be symlinks')
        if not path.exists():
            return {} if default is None else default
        try:
            return read_json(path)
        except (ValueError, SwitcherError):
            raise UnreadableStateFile(path) from None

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
                        active_ids.add(session.get('sessionId'))
                        active_pids.add(session.get('pid'))
                with self.lock('restart-' + key), self.lock('restart-resume-' + key):
                    receipt = read_json(path)
                    if ((not receipt.get('session_id') or receipt['session_id'] not in active_ids)
                            and (not receipt.get('pid') or receipt['pid'] not in active_pids)
                            and path.stat().st_mtime < cutoff):
                        path.unlink()
            except (OSError, ValueError, SwitcherError):
                continue

    def prune_restart_locks(self):
        for path in self.root.glob('restart-*.lock'):
            try:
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
        transient = name.startswith('restart-')
        while True:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                try:
                    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
                    fcntl.flock(fd, flags)
                except BlockingIOError:
                    raise LockBusy(f'Another switcher process holds {name}') from None
                if transient:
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


@contextmanager
def directory_lock(path, timeout=5):
    """Reclaim only our recorded directory after its kernel-held owner lock is released."""
    path = Path(path)
    owner = Path(str(path) + '.switcher-owner')
    fd = os.open(owner, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SwitcherError(f'Claude is busy: lock={path.name}') from None
                time.sleep(0.1)
        try:
            recorded = json.loads(os.read(fd, 1024))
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
        os.close(fd)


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
        rename = ctypes.CDLL(None, use_errno=True).renamex_np
        while rename(os.fsencode(staged), os.fsencode(path), 4) != 0:
            error = ctypes.get_errno()
            if error != errno.EEXIST:
                raise OSError(error, os.strerror(error))
            if time.monotonic() >= deadline:
                raise SwitcherError(f'Claude is busy: lock={path.name}')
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

    @contextmanager
    def locked(self):
        with ExitStack() as stack:
            stack.enter_context(normal_priority())
            for path in (self.home / '.oauth_refresh.lock',
                         Path(str(self.home) + '.lock'),
                         Path(str(self.config) + '.lock')):
                stack.enter_context(directory_lock(path))
            yield

    def read(self):
        blob = self.vault.read_active()
        if not isinstance(blob, dict) or not isinstance(blob.get('claudeAiOauth'), dict):
            raise SwitcherError('Default Claude subscription login was not found')
        config = read_json(self.config)
        account = config.get('oauthAccount')
        if not isinstance(account, dict) or not account.get('emailAddress'):
            raise SwitcherError('Default Claude account identity is missing')
        fingerprint(blob['claudeAiOauth'])
        return blob, account

    def write_account(self, account):
        config = read_json(self.config)
        config['oauthAccount'] = account
        write_json(self.config, config)
