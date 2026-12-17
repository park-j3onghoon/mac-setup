import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

from unittest.mock import patch

from compatibility import CONTRACT, MARKERS, check
from helpers import IsolatedSwitcher, make_app
from macos import KeychainError, NativeKeychain
from storage import SwitcherError
from switcher import halts_keychain_work, tick_once


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.binary = Path(self.tmp.name) / 'claude'
        self.binary.write_bytes(b'\0'.join(MARKERS))
        self.home = Path(self.tmp.name) / 'config'
        self.home.mkdir()
        self.runner = Mock(side_effect=[
            Mock(stdout='2.1.324 (Claude Code)\n'),
            Mock(stdout=json.dumps({'loggedIn': True, 'authMethod': 'claude.ai',
                                    'email': 'personal@example.com'}))])

    def test_patch_upgrade_is_accepted_when_native_login_and_storage_contract_match(self):
        report = check(str(self.binary), self.home, ('personal@example.com',), runner=self.runner)
        self.assertEqual(report['version'], '2.1.324')
        self.assertEqual(report['credential_contract'], CONTRACT)

    def test_actual_storage_contract_change_stops_before_auth_access(self):
        self.binary.write_bytes(b'unrecognized implementation')
        with self.assertRaises(SwitcherError):
            check(str(self.binary), self.home, ('personal@example.com',), runner=self.runner)
        self.assertEqual(self.runner.call_count, 1)

    def test_new_binary_is_rechecked_even_when_version_string_is_unchanged(self):
        report = check(str(self.binary), self.home, ('personal@example.com',), runner=self.runner)
        self.binary.write_bytes(b'unrecognized implementation after reinstall')
        with self.assertRaises(SwitcherError):
            check(str(self.binary), self.home, ('personal@example.com',), report,
                  runner=Mock(return_value=Mock(stdout='2.1.324 (Claude Code)')))

    def test_unchanged_binary_reuses_the_last_check_without_running_the_cli(self):
        """실행 파일이 그대로면 Claude Code(`--version`·`auth status`)를 다시 띄우지 않고 지난 검사 결과를 쓴다."""
        # given
        report = check(str(self.binary), self.home, ('personal@example.com',), runner=self.runner)
        runner = Mock()
        # when
        again = check(str(self.binary), self.home, ('personal@example.com',), report, runner=runner)
        # then
        self.assertEqual((again, runner.call_count), (report, 0))

    def test_binary_without_the_storage_write_lock_stops_before_auth_access(self):
        """저장소 쓰기 잠금(.storage-write) 이름이 없는 Claude Code는 교체와 같은 순간의 쓰기를 막는 방식이 달라 멈춘다."""
        self.binary.write_bytes(b'\0'.join(m for m in MARKERS if m != b'.storage-write'))

        with self.assertRaises(SwitcherError):
            check(str(self.binary), self.home, ('personal@example.com',), runner=self.runner)

        self.assertEqual(self.runner.call_count, 1)

    def test_pass_checked_against_other_markers_is_checked_again(self):
        """다른 표식 목록으로 통과한 결과(예: 이전 버전의 compatibility.json)는 같은 실행 파일이어도 다시 검사한다."""
        report = check(str(self.binary), self.home, ('personal@example.com',), runner=self.runner)
        runner = Mock(side_effect=[Mock(stdout='2.1.324 (Claude Code)\n'), Mock(stdout=json.dumps(
            {'loggedIn': True, 'authMethod': 'claude.ai', 'email': 'personal@example.com'}))])

        check(str(self.binary), self.home, ('personal@example.com',), dict(report, credential_contract='verified'),
              runner=runner)

        self.assertEqual(runner.call_count, 2)

    def test_missing_executable_names_its_path_and_does_not_halt(self):
        """init이 기록한 실행 파일이 사라지면 원인 모를 호환성 실패(halt) 대신 그 경로와 고칠 명령을 알린다."""
        missing = Path(self.tmp.name) / 'gone' / 'claude'

        with self.assertRaises(SwitcherError) as raised:
            check(str(missing), self.home, ('personal@example.com',), runner=self.runner)

        self.assertIn(str(missing), str(raised.exception))
        self.assertIn('init --refresh-executable', str(raised.exception))
        self.assertFalse(halts_keychain_work(raised.exception, awake=lambda: True))
        self.runner.assert_not_called()

    def test_native_login_mismatch_is_rejected(self):
        with self.assertRaises(SwitcherError):
            check(str(self.binary), self.home, ('work@example.com',), runner=self.runner)

    def test_failed_step_is_named_with_its_cause(self):
        """12-03 09:42 실패는 일반 메시지 한 줄만 남겨 어느 단계가 왜 실패했는지 알 수 없었다. 실패한 단계와 예외 종류,
        시간 초과면 그 제한, 끝난 명령이면 종료 코드를 메시지에 남긴다."""
        version = Mock(stdout='2.1.335 (Claude Code)\n')
        cases = ((Mock(side_effect=subprocess.TimeoutExpired('claude', 5)), b'\0'.join(MARKERS),
                  'step=version error=TimeoutExpired timeout_seconds=5'),
                 (Mock(return_value=version), b'', 'step=binary error=ValueError'),
                 (Mock(side_effect=[version, subprocess.CalledProcessError(1, 'claude')]), b'\0'.join(MARKERS),
                  'step=auth_status error=CalledProcessError status=1'))
        for runner, binary, detail in cases:
            with self.subTest(detail=detail):
                self.binary.write_bytes(binary)

                with self.assertRaises(SwitcherError) as raised:
                    check(str(self.binary), self.home, ('personal@example.com',), runner=runner)

                self.assertEqual(str(raised.exception),
                                 f'Installed Claude credential compatibility check failed: {detail}')

    def test_failed_step_halts_only_for_a_login_read_while_a_prompt_is_up(self):
        """12-03 09:42 재부팅 직후 새 Claude Code의 검사가 SecurityAgent(승인창을 띄우는 프로세스) 없이 실패했는데 halt해
        5시간 전환이 멈췄다. Claude Code로 로그인을 읽는 auth status가 승인창이 내는 모양(로그인을 못 읽어 종료 코드 1,
        또는 시간 초과)으로 실패하고, Mac이 깨어 있고(다크 웨이크가 아니고), SecurityAgent가 떠 있을 때만 halt한다."""
        version = Mock(stdout='2.1.335 (Claude Code)\n')
        refused, slow = subprocess.CalledProcessError(1, 'claude'), subprocess.TimeoutExpired('claude', 5)
        cases = (('auth status exit 1 with SecurityAgent', [version, refused], True, True, True),
                 ('auth status timeout with SecurityAgent', [version, slow], True, True, True),
                 ('auth status output not JSON', [version, Mock(stdout='not json')], True, True, False),
                 ('--version exit 1 with SecurityAgent', [refused], True, True, False),
                 ('auth status exit 1 in a dark wake', [version, refused], False, True, False),
                 ('auth status exit 1 without SecurityAgent', [version, refused], True, False, False),
                 ('--version timeout without SecurityAgent', [slow], True, False, False))
        for name, results, awake, prompting, halts in cases:
            with self.subTest(name):
                with self.assertRaises(SwitcherError) as raised:
                    check(str(self.binary), self.home, ('personal@example.com',), runner=Mock(side_effect=results))

                self.assertEqual(halts_keychain_work(raised.exception, awake=lambda: awake,
                                                     prompting=lambda: prompting), halts)


class CompatibilityReuseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = make_app(tmp.name)
        binary = Path(tmp.name) / 'claude'
        binary.write_bytes(b'\0'.join(MARKERS))
        self.parts = (dict(app.config, claude_executable=str(binary)), app.state, app.live, app.vault, app.api)

    def test_failed_check_runs_again_only_after_the_binary_or_login_changes(self):
        """같은 실행 파일과 로그인에서 실패한 호환성 검사는 다시 Claude CLI를 띄우지 않고, 로그인이 바뀌면 다시 검사한다."""
        app = IsolatedSwitcher(*self.parts)
        failure = SwitcherError('Installed Claude CLI cannot read the configured subscription login')
        with patch('service.check_compatibility', side_effect=failure) as check:
            for _ in range(3):
                with self.assertRaises(SwitcherError):
                    app.check_version()
            calls = check.call_count
            app.live.write_account(app.vault.read('work@example.com')['account'])
            with self.assertRaises(SwitcherError):
                app.check_version()

        self.assertEqual((calls, check.call_count), (1, 2))

    def test_passed_check_is_reused_by_a_new_process(self):
        """통과한 검사 결과를 상태 파일에 남겨, 다시 뜬 서비스나 수동 명령은 같은 실행 파일이면 Claude CLI를 띄우지 않는다."""
        runner = Mock(side_effect=[
            Mock(stdout='2.1.333 (Claude Code)\n'),
            Mock(stdout=json.dumps({'loggedIn': True, 'authMethod': 'claude.ai', 'email': 'personal@example.com'}))])
        with patch('compatibility.subprocess.run', runner):
            IsolatedSwitcher(*self.parts).check_version()
            restarted = IsolatedSwitcher(*self.parts)
            restarted.check_version()

        self.assertEqual((runner.call_count, restarted.compatibility['version']), (2, '2.1.333'))


class FailedCheckPollTests(unittest.TestCase):
    """서비스 주기(tick_once)가 새 실행 파일의 호환성 검사에 실패한 뒤의 halt, blocked, 알림과 다음 주기."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = make_app(tmp.name)
        binary = Path(tmp.name) / 'claude'
        binary.write_bytes(b'\0'.join(MARKERS))
        self.app = IsolatedSwitcher(dict(app.config, claude_executable=str(binary)), app.state, app.live, app.vault, app.api)
        self.app.writer_daemon = True
        for name in ('switcher.system_awake', 'service.system_awake'):
            awake = patch(name, return_value=True)
            awake.start()
            self.addCleanup(awake.stop)
        notify = patch('switcher.notify')
        self.notify = notify.start()
        self.addCleanup(notify.stop)
        self.output = io.StringIO()
        quiet = contextlib.redirect_stdout(self.output)
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.version = Mock(stdout='2.1.335 (Claude Code)\n')
        self.logged_in = Mock(stdout=json.dumps({'loggedIn': True, 'authMethod': 'claude.ai',
                                                 'email': 'personal@example.com'}))

    def poll(self, results, *, prompting=False, log=None):
        """Claude CLI 실행이 차례로 `results`를 돌려주는 서비스 주기 한 번."""
        runner = Mock(side_effect=results)
        with patch('compatibility.subprocess.run', runner), \
                patch('switcher.security_agent_running', return_value=prompting):
            report, _, log = tick_once(self.app, True, log)
        return report, log, runner.call_count

    def test_check_that_fails_without_a_prompt_is_retried_and_switching_goes_on(self):
        """12-03 09:42 재부팅 직후 새 Claude Code의 검사가 SecurityAgent 없이 실패하자 halt해, 14:44 resume까지 계정을
        넘기지 못했다. 승인창 근거가 없으면 halt하지 않고 blocked로 남긴 뒤 다음 주기에 다시 검사하고, 통과하면 resume
        없이 계정을 넘긴다."""
        _, log, _ = self.poll([subprocess.TimeoutExpired('claude', 5)])
        halt, health = self.app.state.load('halt'), self.app.state.load('switcher_health')['state']

        report, _, _ = self.poll([self.version, self.logged_in], log=log)

        self.assertEqual((halt, health), ({}, 'blocked'))
        self.assertTrue(report['switched'])

    def test_same_failure_on_every_poll_stays_blocked_with_one_notification(self):
        """승인창 근거 없는 같은 실패가 주기마다 이어지면 halt 없이 blocked로 남아 원인을 runtime.json에 보이고,
        알림은 처음 한 번만 띄우며, 검사는 주기마다 다시 한다."""
        log, runs = None, 0
        for _ in range(3):
            _, log, count = self.poll([self.version, subprocess.CalledProcessError(1, 'claude')], log=log)
            runs += count

        self.assertEqual((self.app.state.load('halt'), self.app.state.load('switcher_health')['state']),
                         ({}, 'blocked'))
        self.assertEqual(self.app.state.load('runtime')['blocked_reason'],
                         'Installed Claude credential compatibility check failed: '
                         'step=auth_status error=CalledProcessError status=1')
        self.assertEqual((self.notify.call_count, runs), (1, 6))

    def test_unknown_prompt_status_defers_the_cli_until_the_probe_recovers(self):
        """승인창 확인이 실패하면 호환성 검사를 다시 실행하지 않고 확인이 끝난 뒤에만 재시도한다."""
        _, log, _ = self.poll([self.version, subprocess.TimeoutExpired('claude', 5)], prompting=None)
        _, log, calls = self.poll([], prompting=None, log=log)
        self.assertEqual(calls, 0)
        self.assertEqual(self.notify.call_count, 1)

        report, _, _ = self.poll([self.version, self.logged_in], prompting=False, log=log)

        self.assertTrue(report['switched'])
        self.assertNotIn('blocked_reason', self.app.state.load('runtime'))

    def test_login_read_failure_while_a_prompt_is_up_halts_with_its_step(self):
        """auth status가 실패할 때 SecurityAgent가 떠 있으면 승인창일 수 있어 지금처럼 halt한다. service.log의 오류 줄과
        halted 줄, halt.json에 실패한 단계와 이유가 남는다."""
        self.poll([self.version, subprocess.CalledProcessError(1, 'claude')], prompting=True)

        reason = ('Installed Claude credential compatibility check failed: '
                  'step=auth_status error=CalledProcessError status=1')
        lines = [{key: value for key, value in json.loads(line).items() if key != 'observed_at'}
                 for line in self.output.getvalue().splitlines()]
        self.assertEqual(self.app.state.load('halt')['reason'], reason)
        self.assertEqual(lines, [{'error': 'CompatibilityStepFailed', 'message': reason}, {'halted': reason}])


def hex_of(value):
    return json.dumps(value, separators=(',', ':')).encode().hex()


def written_then_read(value):
    return Mock(side_effect=[Mock(returncode=0),
                             Mock(returncode=0, stdout=json.dumps(value).encode())])


class NativeWriterTests(unittest.TestCase):
    def test_small_payload_is_written_through_security_stdin(self):
        """짧은 로그인 정보는 Claude Code처럼 `security -i` 표준 입력으로 써서 비밀값이 인자에 실리지 않는다."""
        # given
        value = {'claudeAiOauth': {'accessToken': 'fake-private-token'}}
        runner = written_then_read(value)
        # when
        NativeKeychain(Mock(), 'test', runner).write(value)
        # then
        call = runner.call_args_list[0]
        self.assertEqual(call.args[0], ['/usr/bin/security', '-i'])
        self.assertEqual(call.kwargs['input'].decode(),
                         'add-generic-password -U -a "test" -s "Claude Code-credentials" '
                         f'-X "{hex_of(value)}"\n')

    def test_large_payload_is_written_through_security_arguments(self):
        """`security -i` 한도(4032자)를 넘는 로그인 정보는 Claude Code처럼 같은 명령을 인자로 넘긴다."""
        # given
        value = {'claudeAiOauth': {'accessToken': 'fake-private-token'},
                 'mcpOAuth': {'connector': {'accessToken': 'x' * 16000}}}
        runner = written_then_read(value)
        # when
        NativeKeychain(Mock(), 'test', runner).write(value)
        # then
        self.assertEqual(runner.call_args_list[0].args[0],
                         ['/usr/bin/security', 'add-generic-password', '-U', '-a', 'test',
                          '-s', 'Claude Code-credentials', '-X', hex_of(value)])

    def test_failed_security_write_is_reported(self):
        """`security`가 실패 코드를 돌려주면 쓰기를 성공으로 보지 않는다."""
        # given
        runner = Mock(return_value=Mock(returncode=1))
        # when & then
        with self.assertRaises(KeychainError):
            NativeKeychain(Mock(), 'test', runner).write({'claudeAiOauth': {'accessToken': 'fake'}})

    def test_readback_mismatch_is_rejected(self):
        """쓴 뒤 `security`로 다시 읽은 값이 다르면 쓰기를 성공으로 보지 않는다."""
        # given
        runner = Mock(side_effect=[Mock(returncode=0), Mock(returncode=0, stdout=b'{}')])
        # when & then
        with self.assertRaises(KeychainError):
            NativeKeychain(Mock(), 'test', runner).write({'claudeAiOauth': {'accessToken': 'fake'}})

    def test_account_name_that_breaks_the_command_is_rejected(self):
        """따옴표가 든 macOS 계정 이름은 `security -i` 명령을 깨뜨리므로 처음부터 거절한다."""
        # when & then
        with self.assertRaises(KeychainError):
            NativeKeychain(Mock(), 'te"st', Mock())


if __name__ == '__main__':
    unittest.main()
