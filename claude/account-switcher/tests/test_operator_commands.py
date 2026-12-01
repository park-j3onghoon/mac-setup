import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import make_app
from refresh import ALTERNATE_PROFILE_ENV
from storage import State
import switcher


def command(state, *arguments):
    """switcher.py as the operator runs it, outside any alternate Claude profile."""
    environment = {k: v for k, v in os.environ.items() if k not in ALTERNATE_PROFILE_ENV}
    return subprocess.run([sys.executable, '-B', str(Path(switcher.__file__).resolve()),
                           '--state-dir', str(state.root), *arguments],
                          capture_output=True, text=True, timeout=60, env=environment)


def fake_python(root, *, on_request):
    """A Homebrew keg's python3.14 and its receipt, as `brew` leaves them."""
    keg = root / 'Cellar/python@3.14/3.14.7'
    executable = keg / 'bin/python3.14'
    executable.parent.mkdir(parents=True)
    executable.write_text('#!/bin/sh\n')
    executable.chmod(0o755)
    (keg / 'INSTALL_RECEIPT.json').write_text(json.dumps({'installed_on_request': on_request}))
    return str(executable)


class DoctorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = make_app(self.root)
        self.app.compatibility = {'version': 'fixture'}
        home = patch('switcher.Path.home', return_value=self.root)
        home.start()
        self.addCleanup(home.stop)

    def install_plist(self, interpreter):
        agents = self.root / 'Library/LaunchAgents'
        agents.mkdir(parents=True, exist_ok=True)
        arguments = [interpreter, str(Path(switcher.__file__).resolve()), '--state-dir',
                     str(self.app.state.root.resolve()), 'run', '--apply']
        with (agents / f'{switcher.LABEL}.plist').open('wb') as stream:
            plistlib.dump({'Label': switcher.LABEL, 'ProgramArguments': arguments}, stream)

    def install_hook(self, command):
        hook = {'hooks': [{'type': 'command', 'command': command}]}
        settings = Path(self.app.config['config_home']) / 'settings.json'
        settings.write_text(json.dumps({'hooks': {'Stop': [hook], 'StopFailure': [hook]}}))

    def doctor(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = switcher.doctor(self.app)
        return code, json.loads(output.getvalue())

    def test_python_kept_only_as_a_homebrew_dependency_fails_with_the_command_that_keeps_it(self):
        """서비스와 훅의 Python이 Homebrew 의존성으로만 남아 brew autoremove로 지워질 수 있으면 doctor가 실패하고 막는 명령을 알려 준다."""
        interpreter = fake_python(self.root, on_request=False)
        self.install_plist(interpreter)
        self.install_hook(f'{interpreter} {self.root}/refresh_hook.py')

        code, report = self.doctor()

        self.assertEqual(code, 1)
        self.assertEqual(report['interpreters'], {
            interpreter: 'removable by brew autoremove; run: brew tab --installed-on-request python@3.14'})

    def test_missing_python_of_the_service_or_hook_fails(self):
        """plist나 훅 명령이 가리키는 Python이 없으면 doctor가 실패한다."""
        for target in ('plist', 'hook'):
            with self.subTest(target=target):
                missing = str(self.root / f'{target}/python3.14')
                kept = fake_python(self.root / target, on_request=True)
                self.install_plist(missing if target == 'plist' else kept)
                self.install_hook(f'{missing if target == "hook" else kept} refresh_hook.py')

                code, report = self.doctor()

                self.assertEqual(code, 1)
                self.assertEqual(report['interpreters'], {missing: 'missing', kept: 'ok'})

    def test_python_installed_on_request_passes(self):
        """직접 설치로 표시된 Python을 쓰면 doctor가 통과한다."""
        interpreter = fake_python(self.root, on_request=True)
        self.install_plist(interpreter)

        code, report = self.doctor()

        self.assertEqual((code, report['interpreters']), (0, {interpreter: 'ok'}))


class DamagedStateCommandTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = State(Path(temp.name) / 'state')
        self.state.save('config', {'primary': 'personal@example.com'})

    def test_status_names_the_damaged_state_file(self):
        """상태 파일이 비거나 깨지면 status가 「Operation failed」 대신 그 파일의 위치를 알려 준다."""
        for name in ('runtime', 'monitoring'):
            with self.subTest(name=name):
                (self.state.root / f'{name}.json').write_text('{')

                result = command(self.state, 'status')

                self.assertEqual(result.returncode, 1)
                self.assertIn(str(self.state.root / f'{name}.json'), result.stderr)
                (self.state.root / f'{name}.json').unlink()

    def test_resume_clears_an_unreadable_halt(self):
        """halt.json이 깨져 있어도 resume이 {}로 덮어써 halt를 푼다."""
        (self.state.root / 'halt.json').write_text('')

        result = command(self.state, 'resume')

        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.state.load('halt'), {})

    def test_config_syntax_error_names_config_json(self):
        """config.json에 손으로 키를 더하다 생긴 문법 오류도 status와 once가 그 파일을 알려 준다."""
        (self.state.root / 'config.json').write_text('{"primary": "a@example.com",')
        for name in ('status', 'once'):
            with self.subTest(command=name):
                result = command(self.state, name)

                self.assertEqual(result.returncode, 1)
                self.assertIn(str(self.state.root / 'config.json'), result.stderr)


if __name__ == '__main__':
    unittest.main()
