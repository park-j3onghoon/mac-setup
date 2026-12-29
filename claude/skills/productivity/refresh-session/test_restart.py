import contextlib
import json
import os
from pathlib import Path
import pty
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SCRIPT = Path(__file__).resolve().parent / 'restart.sh'
SURFACE = '3053E67E-182F-4EC0-AD56-5644B979C4C6'
FAKE_CMUX = '''#!{python} -I
import os, sys
command, text = sys.argv[1], sys.argv[-1]
if command == 'send':
    typed = text.replace('\\\\n', '\\n')
elif command == 'send-key':
    typed = '\\n'
else:
    sys.exit(0)
with open(os.environ['TYPED'], 'a', encoding='utf-8') as out:
    out.write(typed)
sys.exit(command == 'send' and int(os.environ['SEND_EXIT']))
'''
FAKE_CLAUDE = '''#!{python} -I
import json, os, sys
if sys.argv[1:] == ['agents', '--json']:
    print(json.dumps([{{'kind': 'interactive', 'id': 'a1', 'pid': int(os.environ['SESSION_PID']), 'status': 'idle'}}]))
else:
    with open(os.environ['STARTED'] + '.part', 'w', encoding='utf-8') as out:
        json.dump(sys.argv[1:], out)
    os.rename(os.environ['STARTED'] + '.part', os.environ['STARTED'])
'''


def wait_until(done, seconds=10):
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def read_screen(master):
    with contextlib.suppress(OSError):
        while os.read(master, 4096):
            pass


class RestartInTab(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.typed, self.started = self.home / 'typed', self.home / 'started'
        self.log = self.home / '.claude/state/refresh-session/restart.log'
        tools = self.home / 'bin'
        tools.mkdir()
        for name, body in (('cmux', FAKE_CMUX), ('claude', FAKE_CLAUDE)):
            (tools / name).write_text(body.format(python=sys.executable), encoding='utf-8')
            (tools / name).chmod(0o755)
        self.env = {'HOME': str(self.home), 'PATH': f'{tools}:/usr/bin:/bin', 'LANG': 'en_US.UTF-8', 'CMUX_SURFACE_ID': SURFACE,
                    'TYPED': str(self.typed), 'STARTED': str(self.started), 'SEND_EXIT': '0'}

    def restart(self, prompt):
        session = subprocess.Popen(['claude', '60'], executable='/bin/sleep')
        self.addCleanup(session.kill)
        self.env['SESSION_PID'] = str(session.pid)
        subprocess.run(['bash', SCRIPT, 'restart', self.home, str(session.pid), 'claude --model opus', prompt],
                       env=self.env, check=True, capture_output=True)
        session.wait(timeout=20)
        self.assertTrue(wait_until(lambda: self.log.stat().st_size))

    def open_shell_after_typing(self):
        """셸이 프롬프트를 띄우기 전에 글자가 먼저 들어온 탭을 만든다. 이때 터미널은 한 줄에 1024바이트까지만 받는다."""
        master, slave = pty.openpty()
        screen = threading.Thread(target=read_screen, args=(master,), daemon=True)
        screen.start()
        os.write(master, self.typed.read_bytes())
        shell = subprocess.Popen(['/bin/bash', '--noprofile', '--norc'], stdin=slave, stdout=slave, stderr=slave,
                                 env=self.env, start_new_session=True)
        os.close(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(screen.join, 5)
        self.addCleanup(shell.wait, 5)
        self.addCleanup(shell.kill)

    def assert_started_with(self, prompt):
        self.assertTrue(wait_until(self.started.exists), '탭의 셸이 claude를 띄우지 않았다')
        self.assertEqual(json.loads(self.started.read_text(encoding='utf-8')), ['--model', 'opus', '--', prompt])

    def test_long_prompt_typed_before_shell_is_ready_starts_whole(self):
        prompt = '''manager.md를 읽고 이어받아줘. "시작할 때 할 일" 1~3, 'env' $HOME `date` 그대로. ''' + '가' * 300 + '끝'

        self.restart(prompt)
        self.open_shell_after_typing()

        self.assert_started_with(prompt)

    def test_backslash_n_in_prompt_stays_text(self):
        self.restart(r'로그의 \n 표기를 확인해줘')
        self.open_shell_after_typing()

        self.assert_started_with(r'로그의 \n 표기를 확인해줘')

    def test_starts_when_cmux_times_out_after_typing(self):
        self.env['SEND_EXIT'] = '1'

        self.restart('이어서 해줘')
        self.open_shell_after_typing()

        self.assert_started_with('이어서 해줘')


if __name__ == '__main__':
    unittest.main()
