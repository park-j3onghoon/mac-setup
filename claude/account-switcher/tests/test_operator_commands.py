import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from api import ApiError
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
        for patcher in (patch('switcher.Path.home', return_value=self.root),
                        patch('switcher.hook_state_dir', return_value=self.app.state.root.resolve())):
            patcher.start()
            self.addCleanup(patcher.stop)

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

    def test_profile_that_cannot_answer_now_is_not_reported_as_unregistered(self):
        """조회 제한(429), 연결 실패, 만료된 보관 토큰(401)은 등록 실패가 아니라 확인 불가로 보이고 다른 종료 코드(75)를 쓴다."""
        token = self.app.vault.read(self.app.config['fallback'])['oauth']['accessToken']
        profile = self.app.api.profile
        for error in (ApiError('profile', 429, 300), ApiError('profile'), ApiError('profile', 401, 0)):
            with self.subTest(status=error.status):
                self.app._verified_identities = {}
                self.app.state.save('api_backoff', {})
                self.app.api.profile = lambda oauth: (_ for _ in ()).throw(error) if oauth['accessToken'] == token \
                    else profile(oauth)

                code, report = self.doctor()

                self.assertEqual(code, 75)
                self.assertEqual(report['registered'], {self.app.config['primary']: True,
                                                        self.app.config['fallback']: None})
                self.assertIn(f'http_{error.status}' if error.status else 'metadata_unavailable',
                              report['unverified'][self.app.config['fallback']])

    def test_saved_backoff_is_reported_without_asking_the_server(self):
        """서비스가 남긴 profile 조회 제한 기한이 남아 있으면 서버에 묻지 않고 남은 시간과 함께 확인 불가로 보인다."""
        fallback = self.app.config['fallback']
        self.app.state.save('api_backoff', {fallback: {'profile': time.time() + 600}})
        self.app.api.profile = Mock(wraps=self.app.api.profile)

        code, report = self.doctor()

        self.assertEqual(code, 75)
        self.assertEqual(self.app.api.profile.call_count, 1)
        self.assertRegex(report['unverified'][fallback], r'^http_429, retry in (59\d|600) s$')

    def test_service_installed_for_another_state_folder_than_the_hooks_fails(self):
        """설치된 서비스의 상태 폴더가 훅이 읽는 폴더와 다르면 doctor가 실패하고 두 경로를 보인다."""
        self.install_plist(fake_python(self.root, on_request=True))

        with patch('switcher.hook_state_dir', return_value=self.root / 'default-state'):
            code, report = self.doctor()

        self.assertEqual(code, 1)
        self.assertEqual(report['state_dir'], {'service': str(self.app.state.root.resolve()),
                                               'hooks': str(self.root / 'default-state')})

    def test_python_installed_on_request_passes(self):
        """직접 설치로 표시된 Python을 쓰면 doctor가 통과한다."""
        interpreter = fake_python(self.root, on_request=True)
        self.install_plist(interpreter)

        code, report = self.doctor()

        self.assertEqual((code, report['interpreters']), (0, {interpreter: 'ok'}))


class ServiceInstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = make_app(self.root)
        self.primary, self.fallback = self.app.accounts
        for patcher in (patch('switcher.Path.home', return_value=self.root),
                        patch('switcher.hook_state_dir', return_value=self.app.state.root.resolve())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_rate_limited_check_names_the_account_and_when_to_retry(self):
        """설치 전 조회가 429면 거부 메시지에 계정별 오류와 다시 할 시각을 적는다."""
        self.app.api.failed_tokens.add('token-work')

        with self.assertRaises(switcher.SwitcherError) as refused:
            switcher.install_service(self.app)

        deadline = self.app.state.load('api_backoff')[self.fallback]['usage']
        retry = time.strftime('%H:%M:%S', time.localtime(deadline))
        self.assertIn(f'{self.fallback}=http_429', str(refused.exception))
        self.assertIn(f'retry service-install after {retry}', str(refused.exception))

    def test_other_failures_are_named_without_a_retry_time(self):
        """429가 아닌 오류가 섞이면 계정별 오류만 적고 다시 할 시각은 적지 않는다."""
        self.app.vault.delete(self.fallback)

        with self.assertRaises(switcher.SwitcherError) as refused:
            switcher.install_service(self.app)

        self.assertIn(f'{self.fallback}=not_enrolled', str(refused.exception))
        self.assertNotIn('retry service-install', str(refused.exception))

    def test_state_folder_that_the_hooks_do_not_read_is_refused(self):
        """훅과 zsh 관리 실행기가 읽지 않는 상태 폴더로는 서비스를 설치하지 않는다(재시작과 인계가 조용히 멈춘다)."""
        with patch('switcher.hook_state_dir', return_value=self.root / 'default-state'), \
                patch('switcher.subprocess.run') as launchctl:
            with self.assertRaisesRegex(switcher.SwitcherError, 'ACCOUNT_SWITCHER_STATE_DIR'):
                switcher.install_service(self.app)

        launchctl.assert_not_called()
        self.assertFalse((self.root / 'Library/LaunchAgents').exists())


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


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = make_app(temp.name)
        self.primary, self.fallback = self.app.accounts
        self.saved = self.app.vault.read(self.primary)

    def reject(self, token):
        profile = self.app.api.profile

        def rejecting(oauth):
            if oauth['accessToken'] == token:
                raise ApiError('profile', 401)
            return profile(oauth)

        self.app.api.profile = rejecting

    def official_login(self, *_, **__):
        """`claude auth login` finishing in the browser as the fallback account."""
        login = self.app.vault.read(self.fallback)
        self.app.live.write_account(login['account'])
        self.app.vault.active['claudeAiOauth'] = login['oauth']
        return Mock(returncode=0)

    def enroll(self):
        with patch('switcher.subprocess.run', side_effect=self.official_login) as login, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as notes:
            switcher.enroll(self.app, 'fallback')
        return login, notes.getvalue()

    def test_unsavable_current_login_still_opens_the_official_login(self):
        """지금 로그인이 비었거나(accessToken '') 서버가 거절해도(profile 401) 재등록은 공식 로그인을 열고, 지금 계정의 보관본은 그대로 둔다."""
        for damage in ('empty token', 'rejected token'):
            with self.subTest(damage=damage):
                self.setUp()
                if damage == 'empty token':
                    self.app.vault.active['claudeAiOauth'] = dict(self.saved['oauth'], accessToken='')
                else:
                    self.reject(self.saved['oauth']['accessToken'])

                login, notes = self.enroll()

                login.assert_called_once()
                self.assertIn('could not be saved', notes)
                self.assertEqual(self.app.vault.read(self.primary), self.saved)
                self.assertEqual(self.app.state.load('roster')[self.fallback]['registered'], True)

    def test_current_login_unsaved_for_a_passing_reason_stops_enrollment(self):
        """지금 로그인을 지나갈 이유(429, 남은 조회 제한, 응답 없음, 서버 오류, 잠금)로 저장하지 못하면 공식 로그인을 열지 않고
        멈춘다. 열면 이 로그인만 가진 최신 refresh token을 잃는다."""
        from api import BackoffWait
        from storage import RetryLater, SwitcherError
        for error in (ApiError('profile', 429, 60), BackoffWait('profile', 429, 30), ApiError('profile'),
                      ApiError('profile', 503), RetryLater('Claude is busy')):
            with self.subTest(error=str(error)):
                self.setUp()
                self.app.api.profile = Mock(side_effect=error)

                with patch('switcher.subprocess.run') as login, contextlib.redirect_stderr(io.StringIO()), \
                        self.assertRaisesRegex(SwitcherError, 'retry enrollment'):
                    switcher.enroll(self.app, 'fallback')

                login.assert_not_called()
                self.assertEqual(self.app.vault.read(self.primary), self.saved)

    def test_enrollment_waits_for_a_poll_holding_the_operation_lock(self):
        """서비스 주기가 operation 잠금을 쥐고 있으면 재등록은 바로 실패하지 않고 풀릴 때까지 기다렸다 진행한다."""
        poll = State(self.app.state.root).lock()
        poll.__enter__()
        waited = []

        def sleep(seconds):
            waited.append(seconds)
            poll.__exit__(None, None, None)

        with patch('switcher.time.sleep', side_effect=sleep):
            login, _ = self.enroll()

        self.assertEqual(len(waited), 1)
        login.assert_called_once()

    def test_capture_and_restore_wait_for_the_operation_lock_too(self):
        """capture와 restore-enrollment도 operation 잠금을 기다린다."""
        for command in ('capture', 'restore-enrollment'):
            with self.subTest(command=command):
                poll = State(self.app.state.root).lock()
                poll.__enter__()
                waited = []

                def sleep(seconds):
                    waited.append(seconds)
                    poll.__exit__(None, None, None)

                args = SimpleNamespace(command=command, role='primary')
                with patch('switcher.time.sleep', side_effect=sleep), contextlib.redirect_stdout(io.StringIO()):
                    try:
                        switcher.run_app_command(args, self.app.state, self.app)
                    except switcher.SwitcherError as error:
                        self.assertEqual(str(error), 'No pending enrollment to restore')

                self.assertEqual(len(waited), 1)


class StateCommandImportTests(unittest.TestCase):
    def test_state_commands_load_no_http_or_service_modules(self):
        """status, resume, monitor-status는 상태 파일만 다루므로 HTTP·TLS·서비스·측정 모듈을 가져오지 않는다."""
        probe = ('import runpy, sys\n'
                 'script, folder, name = sys.argv[1:]\n'
                 'sys.argv = [script, "--state-dir", folder, name]\n'
                 'try:\n'
                 '    runpy.run_path(script, run_name="__main__")\n'
                 'except SystemExit:\n'
                 '    pass\n'
                 'print(sorted({"http.client", "ssl", "api", "service", "measurement", "concurrent.futures"}'
                 ' & set(sys.modules)))\n')
        with tempfile.TemporaryDirectory() as folder:
            State(Path(folder) / 'state').save('config', {'primary': 'personal@example.com'})
            for name in ('status', 'resume', 'monitor-status'):
                with self.subTest(command=name):
                    result = subprocess.run([sys.executable, '-B', '-c', probe, str(Path(switcher.__file__).resolve()),
                                             str(Path(folder) / 'state'), name],
                                            capture_output=True, text=True, timeout=60)

                    self.assertEqual(result.stdout.splitlines()[-1], '[]')


if __name__ == '__main__':
    unittest.main()
