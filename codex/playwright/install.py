#!/usr/bin/env python3
"""프로필 토큰을 사용자 전용 launchd 설정에 저장하고 공유 Playwright 서버를 등록한다."""

import argparse
import getpass
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile


RUNTIME = Path.home() / '.local/share/codex-playwright'
HEADLESS_PROFILE = RUNTIME / 'ai-teddy' / 'profile'
# The AI profile neither saves the passwords the sign-in helper types nor fills forms on its own.
PREFERENCES = Path(__file__).resolve().parent / 'headless-preferences.json'


def disable_saved_credentials(profile):
    """Write the settings of headless-preferences.json into the profile, keeping its other preferences."""
    def merge(target, source):
        for key, value in source.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                merge(target[key], value)
            else:
                target[key] = value

    path = profile / 'Default' / 'Preferences'
    preferences = json.loads(path.read_text()) if path.is_file() else {}
    merge(preferences, json.loads(PREFERENCES.read_text()))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name('.Preferences.install')
    temporary.write_text(json.dumps(preferences))
    os.replace(temporary, path)


def install(profile=None, token=None):
    directory = Path(__file__).resolve().parent
    cli = directory / 'server.mjs'
    if not (directory / 'node_modules/@playwright/mcp/cli.js').is_file():
        raise FileNotFoundError(f'Playwright dependency missing: run npm ci in {directory}')
    node = shutil.which('node')
    if node is None:
        raise FileNotFoundError('Node.js is not installed')
    if profile:
        extension = Path.home() / 'Library/Application Support/Google/Chrome' / profile / 'Extensions/mmlmfjhmonkocbjadbfplnigmagldckm'
        if not extension.is_dir():
            raise FileNotFoundError(f'Playwright Extension is not installed in Chrome profile {profile}')
        label, port, runtime = 'local.codex-playwright-performance', 8932, RUNTIME
        options = ['--extension', '--background', '--profile-dir-name', profile]
    else:
        if (HEADLESS_PROFILE / 'SingletonLock').is_symlink():
            raise RuntimeError(f'Close Chrome using {HEADLESS_PROFILE} before installing.')
        label, port, runtime = 'local.codex-playwright-ai-teddy', 8934, HEADLESS_PROFILE.parent
        options = ['--headless', '--browser', 'chrome', '--sandbox', '--user-data-dir', str(HEADLESS_PROFILE),
                   '--shared-browser-context', '--idle-timeout', '0']
    domain = f'gui/{os.getuid()}'
    if subprocess.run(['/bin/launchctl', 'print', f'{domain}/{label}'], capture_output=True, timeout=10).returncode == 0:
        raise RuntimeError('Service is already loaded. Drain active sessions before replacing it.')
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime.chmod(0o700)
    if not profile:
        HEADLESS_PROFILE.mkdir(mode=0o700, exist_ok=True)
        # Chrome writes its preferences back when it quits, so they change while the service is not loaded.
        disable_saved_credentials(HEADLESS_PROFILE)
    log = runtime / 'performance-server.log'
    descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(descriptor, 0o600)
    os.close(descriptor)
    destination = Path.home() / f'Library/LaunchAgents/{label}.plist'
    destination.parent.mkdir(parents=True, exist_ok=True)
    configuration = {
        'Label': label,
        'ProgramArguments': [node, str(cli), *options, '--host', '127.0.0.1', '--port', str(port)],
        'EnvironmentVariables': {'SHARED_PLAYWRIGHT_LOG': str(log),
                                 'PATH': '/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
        'WorkingDirectory': str(runtime),
        'RunAtLoad': True,
        'KeepAlive': True,
        'ThrottleInterval': 10,
        'ProcessType': 'Background',
        'StandardOutPath': str(log),
        'StandardErrorPath': str(log),
    }
    if token:
        configuration['EnvironmentVariables']['PLAYWRIGHT_MCP_EXTENSION_TOKEN'] = token
    descriptor, temporary = tempfile.mkstemp(prefix=f'.{label}-', dir=destination.parent)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            plistlib.dump(configuration, output)
        subprocess.run(['/usr/bin/plutil', '-lint', temporary], check=True, capture_output=True, timeout=10)
        os.replace(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)
    subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(destination)], check=True, timeout=10)
    print(f'Shared Playwright installed: http://127.0.0.1:{port}/mcp')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--profile', help='Extension mode Chrome profile directory, for example Default')
    mode.add_argument('--headless', action='store_true', help='Install using a separate persistent browser profile')
    arguments = parser.parse_args()
    if arguments.headless:
        install()
        sys.exit(0)
    token = getpass.getpass('Playwright extension token: ') if sys.stdin.isatty() else sys.stdin.read().strip()
    if not token or any(character.isspace() for character in token):
        parser.error('Provide the extension token without whitespace')
    if Path(arguments.profile).name != arguments.profile:
        parser.error('Provide a profile directory name, not a path')
    install(arguments.profile, token)
