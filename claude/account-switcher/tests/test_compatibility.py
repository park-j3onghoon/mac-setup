import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

from unittest.mock import patch

from compatibility import CONTRACT, MARKERS, check
from helpers import make_app
from macos import KeychainError, NativeKeychain
from service import Switcher
from storage import SwitcherError
from switcher import halts_keychain_work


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

    def test_failed_step_halts_only_while_the_mac_is_fully_awake(self):
        """Claude Code로 로그인을 읽는 검사가 깨어 있을 때 실패하면 승인창일 수 있어 멈추고, 뚜껑을 닫은 채 깬
        다크 웨이크(그래픽 없음)에서는 승인창이 뜨지 않으니 다음 주기에 다시 검사한다."""
        runner = Mock(side_effect=[Mock(stdout='2.1.335 (Claude Code)\n'), subprocess.CalledProcessError(1, 'claude')])
        with self.assertRaises(SwitcherError) as raised:
            check(str(self.binary), self.home, ('personal@example.com',), runner=runner)

        self.assertEqual([halts_keychain_work(raised.exception, awake=lambda: True),
                          halts_keychain_work(raised.exception, awake=lambda: False)], [True, False])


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
        app = Switcher(*self.parts)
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
            Switcher(*self.parts).check_version()
            restarted = Switcher(*self.parts)
            restarted.check_version()

        self.assertEqual((runner.call_count, restarted.compatibility['version']), (2, '2.1.333'))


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
