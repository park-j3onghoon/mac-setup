"""Dismiss the previous workspace's quota dialog in managed cmux terminals after recovery."""

from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from policy import is_available
from profiles import BINARY, load_settings
from rpc import Rpc
from runtime import SOCKET
from state import RUNTIME, STATE_FILE, changed_file, load, snapshot
from switchcore.cmux import CmuxTerminal


PROMPTS = (
    "Usage limit reached Request a limit increase from your owner to continue using codex. Request increase?",
    "You've reached your workspace credit limit Your workspace is out of credits. "
    "Ask your workspace owner to add more. Notify owner?",
)
CHOICES = re.compile(r"(?:› 1\. Yes \(y\) 2\.|1\. Yes \(y\) › 2\.) No \(default\) \(n\) enter select · esc back$")


def quota_dialog(screen):
    lines = [line.strip() for line in screen.splitlines() if line.strip()]
    for i, line in enumerate(lines):
        if not any(prompt.startswith(line + " ") for prompt in PROMPTS):
            continue
        text = " ".join(" ".join(lines[i:]).split())
        if any(text.startswith(prompt + " ") and CHOICES.fullmatch(text[len(prompt) + 1:])
               for prompt in PROMPTS):
            return True
    return False


class Terminal(CmuxTerminal):
    def surfaces(self):
        result = self._run('--json', '--id-format', 'uuids', 'tree', '--all')
        result.check_returncode()
        return {surface['tty']: surface['id'] for window in json.loads(result.stdout)['windows']
                for workspace in window['workspaces'] for pane in workspace['panes']
                for surface in pane['surfaces'] if surface.get('type') == 'terminal' and surface.get('tty')}

    def dismiss(self, pane):
        self._run('send-key', '--surface', pane, 'Escape').check_returncode()


def managed_surfaces(terminal):
    # Read only Codex process rows. A fixed login and a terminal connected to an unrelated
    # remote server must keep their own quota prompts.
    found = subprocess.run(['/usr/bin/pgrep', '-U', str(os.getuid()), '-x', 'codex'],
                           capture_output=True, text=True, timeout=5)
    if found.returncode == 1:
        return []
    found.check_returncode()
    rows = subprocess.run(['/bin/ps', '-ww', '-p', ','.join(found.stdout.split()),
                           '-o', 'pid=,tty=,stat=,command='], capture_output=True, text=True, timeout=5)
    surfaces = terminal.surfaces()
    managed = []
    for row in rows.stdout.splitlines():
        parts = row.split(None, 3)
        if len(parts) != 4:
            continue
        pid, tty, flags, command = parts
        if tty not in surfaces or '+' not in flags:
            continue
        match = re.match(r'\S*/bin/codex (?:-c check_for_update_on_startup=false )?--remote unix://(\S+) ', command)
        if not match:
            continue
        endpoint = Path(match[1])
        if endpoint != SOCKET:
            if endpoint.name != 'tui.sock' or not endpoint.parent.name.startswith('codex-idle-'):
                continue
            owner = load(endpoint.with_suffix('.json')).get('owner_pid')
            if owner is None:
                # Some live proxies predate tui.json or lost it during temporary-file cleanup.
                # The launcher also binds the real exec PID and cmux surface in its own argv.
                pane_arg = f' shell_environment_policy.set.CMUX_SURFACE_ID="{surfaces[tty]}"'
                if (f' shell_environment_policy.set.CMUX_CODEX_PID="{pid}"' not in command
                        or pane_arg.lower() not in command.lower()
                        or not endpoint.is_socket()):
                    continue
            elif owner != int(pid):
                continue
        managed.append(surfaces[tty])
    return managed


def has_capacity(account_id):
    with closing(Rpc(BINARY, RUNTIME, SOCKET)) as client:
        reading = snapshot(client.request('account/rateLimits/read'))
    return reading['account_id'] == account_id and is_available(reading, load_settings().policy, time.time())


def recover(terminal):
    state = load()
    active = state.get('active')
    switched = state.get('last_switch_at')
    account_id = state.get('accounts', {}).get(active, {}).get('account_id')
    if not (state.get('status') == 'ready' and active == state.get('desired') and switched and account_id):
        return 0
    verified = False
    dismissed = 0
    for pane in managed_surfaces(terminal):
        try:
            if not quota_dialog(terminal.read_screen(pane, 18)):
                continue
            if not verified:
                if not has_capacity(account_id):
                    break
                verified = True
            current = load()
            if (current.get('active'), current.get('last_switch_at'), current.get('status')) != (active, switched, 'ready'):
                break
            if quota_dialog(terminal.read_screen(pane, 18)):
                terminal.dismiss(pane)
                dismissed += 1
        except (OSError, subprocess.SubprocessError):
            continue  # A pane can close during a sweep; the other terminals still need recovery.
    return dismissed


def start_watcher():
    if not os.environ.get('CMUX_SURFACE_ID'):
        return
    # launchd cannot control cmux. One helper inherits access from the automatic launcher.
    socket_path = Path(os.environ.get('CMUX_SOCKET_PATH') or Path.home() / '.local/state/cmux/cmux.sock')
    socket_info = socket_path.stat()
    generation = f'{socket_info.st_dev}-{socket_info.st_ino}'
    with (RUNTIME / f'quota-dialog-watch-{generation}.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--watch', str(socket_path), generation],
                         pass_fds=(lock.fileno(),), start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def recover_once():
    with (RUNTIME / 'quota-dialog-recovery.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        return recover(Terminal())


def watch(socket_path, generation):
    previous = None
    retry_at = 0
    while True:
        try:
            info = socket_path.stat()
        except FileNotFoundError:
            return
        if f'{info.st_dev}-{info.st_ino}' != generation:
            return
        state = changed_file(STATE_FILE)
        checkpoint = (state.get('active'), state.get('last_switch_at'), state.get('last_attempt_at'))
        now = time.monotonic()
        if state.get('status') == 'ready' and (checkpoint != previous or 0 < retry_at <= now):
            switched = previous is None or checkpoint[:2] != previous[:2]
            retry_at = now + 10 if switched else 0
            try:
                recover_once()
            except (OSError, ValueError, subprocess.SubprocessError):
                retry_at = now + 30
            previous = checkpoint
        time.sleep(2)


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--watch':
        watch(Path(sys.argv[2]), sys.argv[3])
    elif sys.argv[1:] == ['--start']:
        start_watcher()
    elif sys.argv[1:] == ['--recover']:
        print(f'Dismissed quota dialogs: {recover_once()}')
