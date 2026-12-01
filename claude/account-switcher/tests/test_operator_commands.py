import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

from helpers import make_app
import switcher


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


if __name__ == '__main__':
    unittest.main()
