"""cmux, the default terminal: its surface is the pane (cmux 0.64.22)."""

import json
import os
from pathlib import Path
import subprocess

from .terminal import TerminalUnavailable


CMUX_PATHS = ('/opt/homebrew/bin/cmux', '/Applications/cmux.app/Contents/Resources/bin/cmux')


def find_cmux():
    """The CLI of the cmux app a process runs in: cmux 0.64.22 puts its path in its terminals'
    CMUX_BUNDLED_CLI_PATH, also for an app outside /Applications."""
    paths = (os.environ.get('CMUX_BUNDLED_CLI_PATH'), *CMUX_PATHS)
    return next((path for path in paths if path and Path(path).is_file()), None)


class CmuxTerminal:
    def __init__(self, *, runner=subprocess.run, path=None):
        self.runner, self.path = runner, path or find_cmux()

    def pane_in(self, environment):
        return environment.get('CMUX_SURFACE_ID') or None

    def read_screen(self, pane, lines):
        try:
            result = self._run('read-screen', '--surface', pane, '--lines', str(lines))
        except subprocess.TimeoutExpired as error:
            raise TerminalUnavailable('cmux did not answer the screen read in time') from error
        if result.returncode:
            raise TerminalUnavailable('Could not read the terminal screen')
        return result.stdout

    def submit(self, pane, text):
        # cmux dispatches the paste and its submit key together on its main actor. It has no
        # empty-input precondition, so only text typed after the caller's last look can mix in.
        result = self._send('rpc', 'terminal.paste', json.dumps({
            'surface_id': pane, 'text': text, 'submit_key': 'enter'}))
        if self._confirmation(result).get('submitted') is not True:
            raise OSError('cmux accepted the paste without confirming submission')

    def press_enter(self, pane):
        self.press_key(pane, 'enter')

    def press_key(self, pane, key):
        self._send('send-key', '--surface', pane, key)

    def type_keys(self, pane, keys):
        # 0.64.22 answers {"queued": true} when it holds the keys for a surface whose terminal has not started
        # (pendingSocketInputQueue) and sends them in order with later input once it starts.
        result = self._send('rpc', 'terminal.input', json.dumps({'surface_id': pane, 'text': keys}))
        return self._confirmation(result).get('queued') is True

    @staticmethod
    def _confirmation(result):
        try:
            message = json.loads(result.stdout)
        except ValueError:
            message = None
        if not isinstance(message, dict):
            raise OSError('cmux did not return a readable input confirmation')
        return message

    def _send(self, *args):
        """Run a command that types into a pane. A command cmux ends with an error status typed
        nothing; one it does not answer in time may still have been typed."""
        try:
            result = self._run(*args)
        except UnicodeDecodeError as error:
            raise OSError('cmux did not return a readable input confirmation') from error
        except subprocess.TimeoutExpired as error:
            raise OSError(f'cmux {args[0]} did not answer in time; it may have been typed') from error
        if result.returncode:
            raise TerminalUnavailable(f'cmux {args[0]} failed: status={result.returncode}')
        return result

    def _run(self, *args):
        if self.path is None:
            raise TerminalUnavailable('cmux CLI not found')
        try:
            return self.runner([self.path, *args], capture_output=True, text=True, timeout=10, check=False)
        except (FileNotFoundError, PermissionError) as error:
            raise TerminalUnavailable('cmux CLI cannot be executed') from error
