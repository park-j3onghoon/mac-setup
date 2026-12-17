"""Framework-backed private vault and Claude's login item through /usr/bin/security."""

import ctypes as C
import functools
import getpass
import itertools
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys

# Codex 감독도 같은 판정을 쓰도록 공용 코드에 둔다. 이 모듈에서 가져오던 곳은 그대로 쓴다.
from switchcore.power import system_awake  # noqa: F401

CLAUDE_SERVICE = 'Claude Code-credentials'
SECURITY = '/usr/bin/security'
# Claude Code 2.1.323 passes the command to `security -i` on stdin up to this length,
# and passes it as arguments beyond it ("exceeds security -i stdin limit; using argv").
SECURITY_STDIN_LIMIT = 4032
MAX_CREDENTIAL_BYTES = 262144
CTL_KERN, KERN_PROCARGS2 = 1, 49  # <sys/sysctl.h>
PROC_PIDLISTFDS, PROX_FDTYPE_SOCKET, PROX_FDTYPE_PIPE = 1, 2, 6  # <sys/proc_info.h>
ITEM_NOT_FOUND = 44  # security's exit status for errSecItemNotFound (-25300)
NO_PROCESS_MATCHED = 1  # pgrep's exit status when no process matched
# errSecAuthFailed and errSecInteractionNotAllowed: the item's access list wants a prompt this process
# may not show. A locked keychain answers the same, so its unlock state tells the two apart.
ACCESS_DENIED = (-25293, -25308)


class KeychainError(RuntimeError):
    pass


class KeychainReadTimeout(KeychainError):
    """The security command did not finish reading an item within its deadline."""


class ActiveLoginReadTimeout(KeychainReadTimeout):
    """Reading the active login alone timed out, outside saved items and write verification."""


class KeychainDenied(KeychainError):
    """macOS refused this executable an item without a prompt."""


class SavedCredentialError(KeychainError):
    """The switcher's private saved item was inaccessible."""


class SavedCredentialDenied(SavedCredentialError):
    """macOS refused this Python the saved logins: a Homebrew upgrade changed the Python that owns them."""


class TransientKeychainError(KeychainError):
    """The default user keychain is temporarily locked or unavailable."""


class UnusableLoginError(KeychainError):
    """Claude's login item is absent, oversized or not a JSON object: `security` read it without a prompt.
    /logout and some Claude Code versions delete the item; it returns with the next login."""


@functools.lru_cache(maxsize=None)
def libsystem():
    return C.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)


def process_arguments(pid):
    """Another process's argv word for word; ps joins the words with spaces."""
    return process_strings(pid)[0]


def process_environment(pid):
    """Another process's environment variable by variable. `ps -E` joins argv and the environment with
    spaces, so an argument or a value with 「KEY=」 in it read as a variable (2026-12-01: NODE_OPTIONS
    gave a key 「--max-old-space-size」)."""
    return dict(word.split('=', 1) for word in process_strings(pid)[1] if '=' in word)


def process_strings(pid):
    """(argv, environment) of another process from sysctl KERN_PROCARGS2, without starting ps."""
    libc = libsystem()
    mib = (C.c_int * 3)(CTL_KERN, KERN_PROCARGS2, pid)
    size = C.c_size_t()
    if libc.sysctl(mib, 3, None, C.byref(size), None, 0):
        raise OSError(C.get_errno(), f'Process arguments unreadable: pid={pid}')
    data = C.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, data, C.byref(size), None, 0):
        raise OSError(C.get_errno(), f'Process arguments unreadable: pid={pid}')
    # argc, then the executable path, NUL padding, argv and the environment, each NUL-terminated; an
    # empty string ends the environment.
    raw = data.raw[:size.value]
    words = [os.fsdecode(word) for word in raw[4:].partition(b'\0')[2].lstrip(b'\0').split(b'\0')]
    argc = int.from_bytes(raw[:4], sys.byteorder)
    return words[:argc], list(itertools.takewhile(bool, words[argc:]))


class ProcFdInfo(C.Structure):
    _fields_ = [('proc_fd', C.c_int32), ('proc_fdtype', C.c_uint32)]


def has_stream_stdio(pid):
    """True when another process's fds 0 and 1 are both sockets or pipes, read with libproc rather than lsof;
    False also once it exited or when it cannot be read."""
    # libproc lists the open descriptors from fd 0 up, so two entries hold fds 0 and 1 while both are open.
    entries = (ProcFdInfo * 2)()
    size = libsystem().proc_pidinfo(pid, PROC_PIDLISTFDS, C.c_uint64(0), entries, C.sizeof(entries))
    types = {entry.proc_fd: entry.proc_fdtype for entry in entries[:size // C.sizeof(ProcFdInfo)]}
    return all(types.get(fd) in (PROX_FDTYPE_SOCKET, PROX_FDTYPE_PIPE) for fd in (0, 1))


def security_agent_running(runner=subprocess.run) -> bool | None:
    """None means only the process check may be retried until pgrep gives a definite answer."""
    try:
        result = runner(['/usr/bin/pgrep', '-x', 'SecurityAgent'], capture_output=True, timeout=5, check=False,
                        close_fds=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: True, NO_PROCESS_MATCHED: False}.get(result.returncode)


class DictionaryKeyCallbacks(C.Structure):
    _fields_ = [('version', C.c_long), ('retain', C.c_void_p),
                ('release', C.c_void_p), ('describe', C.c_void_p),
                ('equal', C.c_void_p), ('hash', C.c_void_p)]


class DictionaryValueCallbacks(C.Structure):
    _fields_ = [('version', C.c_long), ('retain', C.c_void_p),
                ('release', C.c_void_p), ('describe', C.c_void_p),
                ('equal', C.c_void_p)]


class Keychain:
    def __init__(self, allow_interaction=False):
        if sys.platform != 'darwin':
            raise KeychainError('macOS is required')
        self.cf = C.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
        self.sec = C.CDLL('/System/Library/Frameworks/Security.framework/Security')
        self.constants = {}
        self.declare_core_foundation()
        self.declare_security()
        self.allow_interaction = allow_interaction
        status = self.sec.SecKeychainSetUserInteractionAllowed(allow_interaction)
        if status:
            raise KeychainError(f'Could not disable Keychain UI: status={status}')

    def declare_core_foundation(self):
        self.cf.CFStringCreateWithCString.argtypes = [C.c_void_p, C.c_char_p, C.c_uint32]
        self.cf.CFStringCreateWithCString.restype = C.c_void_p
        self.cf.CFDataCreate.argtypes = [C.c_void_p, C.c_void_p, C.c_long]
        self.cf.CFDataCreate.restype = C.c_void_p
        self.cf.CFDictionaryCreate.argtypes = [C.c_void_p, C.c_void_p, C.c_void_p,
                                             C.c_long, C.c_void_p, C.c_void_p]
        self.cf.CFDictionaryCreate.restype = C.c_void_p
        self.key_callbacks = DictionaryKeyCallbacks.in_dll(
            self.cf, 'kCFTypeDictionaryKeyCallBacks')
        self.value_callbacks = DictionaryValueCallbacks.in_dll(
            self.cf, 'kCFTypeDictionaryValueCallBacks')
        self.cf.CFDataGetLength.argtypes = [C.c_void_p]
        self.cf.CFDataGetLength.restype = C.c_long
        self.cf.CFDataGetBytePtr.argtypes = [C.c_void_p]
        self.cf.CFDataGetBytePtr.restype = C.c_void_p
        self.cf.CFRelease.argtypes = [C.c_void_p]

    def declare_security(self):
        self.sec.SecItemCopyMatching.argtypes = [C.c_void_p, C.POINTER(C.c_void_p)]
        self.sec.SecItemCopyMatching.restype = C.c_int32
        self.sec.SecItemUpdate.argtypes = [C.c_void_p, C.c_void_p]
        self.sec.SecItemUpdate.restype = C.c_int32
        self.sec.SecItemAdd.argtypes = [C.c_void_p, C.c_void_p]
        self.sec.SecItemAdd.restype = C.c_int32
        self.sec.SecItemDelete.argtypes = [C.c_void_p]
        self.sec.SecItemDelete.restype = C.c_int32
        self.sec.SecKeychainFindGenericPassword.argtypes = [
            C.c_void_p, C.c_uint32, C.c_char_p, C.c_uint32, C.c_char_p,
            C.c_void_p, C.c_void_p, C.POINTER(C.c_void_p)]
        self.sec.SecKeychainFindGenericPassword.restype = C.c_int32
        self.sec.SecKeychainItemModifyAttributesAndData.argtypes = [
            C.c_void_p, C.c_void_p, C.c_uint32, C.c_void_p]
        self.sec.SecKeychainItemModifyAttributesAndData.restype = C.c_int32
        self.sec.SecKeychainItemFreeContent.argtypes = [C.c_void_p, C.c_void_p]
        self.sec.SecKeychainItemFreeContent.restype = C.c_int32
        self.sec.SecKeychainSetUserInteractionAllowed.argtypes = [C.c_bool]
        self.sec.SecKeychainCopyDefault.argtypes = [C.POINTER(C.c_void_p)]
        self.sec.SecKeychainCopyDefault.restype = C.c_int32
        self.sec.SecKeychainGetStatus.argtypes = [C.c_void_p, C.POINTER(C.c_uint32)]
        self.sec.SecKeychainGetStatus.restype = C.c_int32

    def locked(self):
        keychain, flags = C.c_void_p(), C.c_uint32()
        status = self.sec.SecKeychainCopyDefault(C.byref(keychain))
        if status == -25291:  # errSecNotAvailable
            raise TransientKeychainError('User Keychain is temporarily unavailable')
        if status or not keychain:
            return None
        try:
            if self.sec.SecKeychainGetStatus(keychain, C.byref(flags)):
                return None
            return not bool(flags.value & 1)  # kSecUnlockStateStatus
        finally:
            self.cf.CFRelease(keychain)

    def failure(self, action, status):
        denied = status in ACCESS_DENIED and self.locked() is False
        return (KeychainDenied if denied else KeychainError)(
            f'Keychain {action} denied or unavailable: status={status}')

    def constant(self, name):
        if name not in self.constants:
            library = self.cf if name.startswith('kCF') else self.sec
            self.constants[name] = C.c_void_p.in_dll(library, name).value
        return self.constants[name]

    def dictionary(self, values):
        owned = []
        keys, vals = [], []
        for key, value in values.items():
            keys.append(self.constant(key))
            if isinstance(value, str):
                ptr = self.cf.CFStringCreateWithCString(None, value.encode(), 0x08000100)
                owned.append(ptr)
            elif isinstance(value, bytes):
                ptr = self.cf.CFDataCreate(None, value, len(value))
                owned.append(ptr)
            else:
                ptr = value
            vals.append(ptr)
        array = C.c_void_p * len(keys)
        result = self.cf.CFDictionaryCreate(None, array(*keys), array(*vals),
                                             len(keys), C.byref(self.key_callbacks),
                                             C.byref(self.value_callbacks))
        return result, owned

    def query(self, service, account):
        return {'kSecClass': self.constant('kSecClassGenericPassword'),
                'kSecAttrService': service, 'kSecAttrAccount': account,
                'kSecUseAuthenticationUI': self.constant(
                    'kSecUseAuthenticationUIAllow' if self.allow_interaction
                    else 'kSecUseAuthenticationUIFail')}

    def release(self, dictionary, owned):
        self.cf.CFRelease(dictionary)
        for item in owned:
            self.cf.CFRelease(item)

    def read(self, service, account):
        values = self.query(service, account)
        values['kSecReturnData'] = self.constant('kCFBooleanTrue')
        values['kSecMatchLimit'] = self.constant('kSecMatchLimitOne')
        query, owned = self.dictionary(values)
        result = C.c_void_p()
        try:
            status = self.sec.SecItemCopyMatching(query, C.byref(result))
            if status == -25300:
                return None
            if status:
                raise self.failure('read', status)
            try:
                raw = C.string_at(self.cf.CFDataGetBytePtr(result),
                                  self.cf.CFDataGetLength(result))
                return json.loads(raw)
            finally:
                self.cf.CFRelease(result)
        finally:
            self.release(query, owned)

    def write(self, service, account, value):
        raw = json.dumps(value, separators=(',', ':'), allow_nan=False).encode()
        query, owned = self.dictionary(self.query(service, account))
        attrs, attr_owned = self.dictionary({'kSecValueData': raw})
        try:
            status = self.sec.SecItemUpdate(query, attrs)
            if status == -25300:
                values = self.query(service, account)
                values['kSecValueData'] = raw
                added, added_owned = self.dictionary(values)
                try:
                    status = self.sec.SecItemAdd(added, None)
                finally:
                    self.release(added, added_owned)
            if status:
                raise self.failure('write', status)
        finally:
            self.release(query, owned)
            self.release(attrs, attr_owned)
        if self.read(service, account) != value:
            raise KeychainError('Keychain read-back verification failed')

    def delete(self, service, account):
        query, owned = self.dictionary(self.query(service, account))
        try:
            status = self.sec.SecItemDelete(query)
            if status not in (0, -25300):
                raise self.failure('delete', status)
        finally:
            self.release(query, owned)

    def replace_existing(self, service, account, value):
        """Read, update and verify the existing login through the owning Apple CLI."""
        native = NativeKeychain(self, account, service=service)
        native.read()
        native.write_item(value)

    def read_existing(self, service, account):
        """Read a legacy item using the same Keychain API family as security."""
        service_bytes, account_bytes = service.encode(), account.encode()
        size, data, item = C.c_uint32(), C.c_void_p(), C.c_void_p()
        status = self.sec.SecKeychainFindGenericPassword(
            None, len(service_bytes), service_bytes, len(account_bytes), account_bytes,
            C.byref(size), C.byref(data), C.byref(item))
        if status == -25300:
            return None
        if status:
            raise KeychainError(f'Native Keychain read denied or unavailable: status={status}')
        try:
            return json.loads(C.string_at(data, size.value))
        finally:
            self.sec.SecKeychainItemFreeContent(None, data)
            self.cf.CFRelease(item)



class FrameworkItem:
    """One item through Security.framework. Its access list admits only the executable that created it."""

    def __init__(self, keychain, service, account):
        self.keychain, self.service, self.account = keychain, service, account

    def find(self):
        return self.keychain.read(self.service, self.account)

    def write_item(self, value):
        self.keychain.write(self.service, self.account, value)

    def delete(self):
        self.keychain.delete(self.service, self.account)


class Vault:
    SERVICE = 'local.mac-setup.claude-account-switcher'
    # SERVICE items admit only the Python that created them, and a Homebrew upgrade changes its cdhash.
    # Items /usr/bin/security creates carry its partition (apple-tool:) like Claude's own login item, so
    # any Python reads them through security without a prompt. switcher.py migrate-vault-security moves
    # the items; the same user's processes could already read SERVICE items by running that Python.
    SECURITY_SERVICE = SERVICE + '.security'

    def __init__(self, keychain, namespace, *, security_store=False):
        self.keychain = keychain
        self.namespace = namespace
        self.security_store = security_store
        self.username = getpass.getuser()
        self.writer_lock_directory = Path(pwd.getpwuid(os.getuid()).pw_dir) / '.claude'
        self.native = NativeKeychain(keychain, self.username)

    def read_active(self):
        try:
            return self.native.read()
        except KeychainReadTimeout as exc:
            raise ActiveLoginReadTimeout(str(exc)) from exc

    def require_unlocked(self):
        self.native.require_unlocked()

    def write_active(self, value):
        self.native.write(value)

    def read_active_for_measurement(self):
        """Use SecItemCopyMatching with kSecUseAuthenticationUIFail; never launch a CLI."""
        return self.keychain.read(CLAUDE_SERVICE, self.username)

    def read_saved_for_measurement(self, name):
        service = self.SECURITY_SERVICE if self.security_store else self.SERVICE
        return self.keychain.read(service, f'{self.namespace}:{name}')

    def read(self, name):
        return self.saved_item(self.item(name).find)

    def write(self, name, value):
        self.saved_item(self.item(name).write_item, value)

    def delete(self, name):
        self.saved_item(self.item(name).delete)

    def item(self, name):
        account = f'{self.namespace}:{name}'
        if self.security_store:
            return NativeKeychain(self.keychain, account, service=self.SECURITY_SERVICE,
                                  label=f'Saved login of {name}', relogin='enroll that account again')
        return FrameworkItem(self.keychain, self.SERVICE, account)

    def saved_item(self, operation, *args):
        try:
            return operation(*args)
        except KeychainDenied as exc:
            raise SavedCredentialDenied(
                f'{exc}; this Python lost access to the saved logins. Stop the service, '
                'run switcher.py migrate-vault-security, then start the service') from exc
        except (TransientKeychainError, UnusableLoginError) as exc:
            raise SavedCredentialError(str(exc)) from exc
        except KeychainError as exc:
            if self.security_store:
                # Unlike the no-UI framework read, a failed or slow security run can be a prompt: the error
                # halts the polls (halts_keychain_work) rather than showing it again every minute.
                raise
            raise SavedCredentialError(str(exc)) from exc


class NativeKeychain:
    """Read and write an item with /usr/bin/security, as Claude Code does for its login item.

    Claude Code reads the item with /usr/bin/security, whose Keychain partition is
    "apple-tool:". A write from any other binary replaces the item's partition list
    with that binary's partition, and every Claude session then asks for the login
    password on each read. On 2026-11-13 11:23 a /usr/bin/ruby writer left only
    "apple:" (securityd: "ACL partition mismatch: client apple-tool:"), which caused
    a prompt storm. Writing through /usr/bin/security keeps "apple-tool:".

    Every run passes close_fds=False: macOS has no POSIX_SPAWN_CLOSEFROM, so Python otherwise forks this
    process instead of posix_spawn (9.31 ms against 5.08 ms in the background, 12-01), and descriptors
    Python opens are not inherited anyway (PEP 446).
    """

    def __init__(self, keychain, username, runner=None, *, service=None, label='Native Claude credential',
                 relogin='log in to Claude again'):
        """label names the item in errors and relogin says how to replace an unreadable one."""
        self.service = CLAUDE_SERVICE if service is None else service
        self.label, self.relogin = label, relogin
        for name in (self.service, username):
            if not name or not name.isprintable() or any(c in name for c in ('"', '\\')):
                raise KeychainError('Unsupported name for the Keychain command')
        self.keychain, self.username = keychain, username
        self.runner = subprocess.run if runner is None else runner

    def require_unlocked(self):
        if (self.keychain is not None and not self.keychain.allow_interaction
                and self.keychain.locked() is True):
            raise TransientKeychainError('Default user Keychain is locked; retry after unlock')

    def read(self):
        value = self.find()
        if value is None:
            raise UnusableLoginError(f'{self.label} item is missing; {self.relogin}')
        return value

    def find(self):
        """The item's JSON object, or None when the keychain has no such item."""
        try:
            self.require_unlocked()
            result = self.runner([SECURITY, 'find-generic-password',
                                  '-s', self.service, '-a', self.username, '-w'],
                                 stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                                 check=False, close_fds=False)
            if result.returncode == ITEM_NOT_FOUND:
                return None
            if result.returncode:
                self.require_unlocked()
                raise KeychainError(f'{self.label} read failed: status={result.returncode}')
            if len(result.stdout) > MAX_CREDENTIAL_BYTES:
                raise UnusableLoginError(f'{self.label} data exceeds the reader limit')
            value = json.loads(result.stdout)
            if not isinstance(value, dict):
                raise UnusableLoginError(f'{self.label} schema changed')
            return value
        except ValueError:
            raise UnusableLoginError(f'{self.label} is not JSON; {self.relogin}') from None
        except subprocess.TimeoutExpired:
            raise KeychainReadTimeout(f'{self.label} read timed out') from None
        except (OSError, subprocess.SubprocessError):
            raise TransientKeychainError(f'{self.label} reader could not run') from None

    def delete(self):
        try:
            self.require_unlocked()
            result = self.runner([SECURITY, 'delete-generic-password',
                                  '-s', self.service, '-a', self.username],
                                 stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False,
                                 close_fds=False)
        except (OSError, subprocess.SubprocessError):
            raise KeychainError('Keychain delete through security failed') from None
        if result.returncode not in (0, ITEM_NOT_FOUND):
            raise KeychainError(f'Keychain delete through security failed: status={result.returncode}')

    def write(self, value):
        if not isinstance(value, dict) or not isinstance(value.get('claudeAiOauth'), dict):
            raise KeychainError(f'{self.label} schema changed')
        self.write_item(value)

    def write_item(self, value):
        try:
            self.require_unlocked()
            raw = json.dumps(value, separators=(',', ':'), allow_nan=False).encode()
            if len(raw) > MAX_CREDENTIAL_BYTES:
                raise KeychainError(f'{self.label} data exceeds the writer limit')
            data = raw.hex()
            command = (f'add-generic-password -U -a "{self.username}" '
                       f'-s "{self.service}" -X "{data}"\n')
            if len(command) <= SECURITY_STDIN_LIMIT:
                result = self.runner([SECURITY, '-i'], input=command.encode(),
                                     capture_output=True, timeout=5, check=False, close_fds=False)
            else:
                # Same fallback as Claude Code: `security -i` cannot read a longer line.
                result = self.runner([SECURITY, 'add-generic-password', '-U', '-a', self.username,
                                      '-s', self.service, '-X', data],
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                                     check=False, close_fds=False)
            if result.returncode:
                self.require_unlocked()
                raise KeychainError(f'{self.label} update failed')
            if self.read() != value:
                raise KeychainError(f'{self.label} read-back verification failed')
        except (OSError, ValueError, subprocess.SubprocessError):
            raise KeychainError(f'{self.label} update failed') from None
