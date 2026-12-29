"""Validate the installed credential contract instead of pinning a patch version."""

import hashlib
import json
import mmap
from pathlib import Path
import re
import subprocess

from storage import SwitcherError, email_key


MARKERS = (b'.oauth_refresh.lock', b'.storage-write', b'claudeAiOauth', b'mcpOAuth',
           b'find-generic-password', b'add-generic-password', b'api/oauth/usage',
           b'/v1/oauth/token')
# A pass stands only for the markers it was checked against, also when a process reuses it.
CONTRACT = hashlib.sha256(b'\0'.join(MARKERS)).hexdigest()[:16]
LOGIN_STEP = 'auth_status'  # the only step that reads the login, through Claude Code


class IncompatibleLayout(SwitcherError):
    """The installed binary or configuration has a different credential contract."""


class CompatibilityStepFailed(SwitcherError):
    """A step of the check did not finish, so the same binary may pass on the next poll."""

    def __init__(self, step, error):
        message = (f'Installed Claude credential compatibility check failed: step={step} '
                   f'error={type(error).__name__}')
        if isinstance(error, subprocess.TimeoutExpired):
            message += f' timeout_seconds={error.timeout:g}'
        elif isinstance(error, subprocess.CalledProcessError):
            message += f' status={error.returncode}'
        super().__init__(message)
        # A Keychain prompt holds Claude Code's login read: 2.1.335 gives up on it after 2 s and auth status then
        # exits 1 as logged out, and a slower run outlasts the check's timeout.
        self.may_be_prompt = step == LOGIN_STEP and isinstance(error, subprocess.SubprocessError)


def binary_identity(executable):
    """The installed binary's path, device, inode, size and modification time; a reinstall changes it."""
    path = Path(executable).resolve(strict=True)
    info = path.stat()
    return [str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def check(executable, config_home, accounts, previous=None, runner=None):
    runner = subprocess.run if runner is None else runner
    if (Path(config_home) / '.config.json').exists():
        raise IncompatibleLayout('Legacy Claude config layout needs a separate compatibility check')
    try:
        identity = binary_identity(executable)
    except FileNotFoundError:
        raise SwitcherError(f'Claude Code executable not found: {executable}. Point the configuration at '
                            'the installed one: switcher.py init --refresh-executable') from None
    step = 'version'
    try:
        path = Path(identity[0])
        if (previous and previous.get('binary_identity') == identity
                and previous.get('credential_contract') == CONTRACT):
            # The same binary reads the login the same way, and every tick still reads it through
            # /usr/bin/security (macos.NativeKeychain.read), which halts when it fails. Running
            # the CLI cost 0.17 s of CPU and 145 MB on every tick (2026-11-16).
            return previous
        version = runner([executable, '--version'], capture_output=True, text=True,
                         timeout=5, check=True).stdout.strip().split(' ', 1)[0]
        if not re.fullmatch(r'\d+\.\d+\.\d+', version):
            raise SwitcherError('Could not identify the installed Claude CLI')
        step = 'binary'
        with path.open('rb') as stream, \
                mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as binary:
            if not all(binary.find(marker) >= 0 for marker in MARKERS):
                raise IncompatibleLayout('Claude credential storage or lock contract changed')
        step = LOGIN_STEP
        status = json.loads(runner([executable, 'auth', 'status', '--json'], capture_output=True,
                                   text=True, timeout=5, check=True).stdout)
        if not isinstance(status, dict):
            raise ValueError('Expected a login status object')
        if (status.get('loggedIn') is not True or status.get('authMethod') != 'claude.ai'
                or email_key(status.get('email')) not in {email_key(email) for email in accounts}):
            raise SwitcherError('Installed Claude CLI cannot read the configured subscription login')
        return {'version': version, 'binary_identity': identity, 'credential_contract': CONTRACT,
                'native_login_read': 'ok', 'active': status['email']}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise CompatibilityStepFailed(step, error) from None
