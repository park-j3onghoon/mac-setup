import contextlib
import io
import os
import subprocess
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from helpers import NOW, MemoryVault, make_app
from macos import ITEM_NOT_FOUND, KeychainError, NativeKeychain, SavedCredentialDenied, Vault, system_awake
from storage import SwitcherError
from refresh import switch_pending
from switcher import HALT_POLL_SECONDS, halts_keychain_work, run_state_command, security_store, tick_once


class KeychainHaltRuleTests(unittest.TestCase):
    def test_keychain_error_halts(self):
        """키체인 읽기·쓰기 실패는 모든 Claude 세션의 승인창으로 번질 수 있어 자동 재시도를 멈춘다."""
        # when
        halted = halts_keychain_work(KeychainError('Native Claude credential read failed'),
                                     awake=lambda: True)
        # then
        self.assertTrue(halted)

    def test_dark_wake_is_read_from_the_system_capabilities(self):
        """pmset이 알려 주는 시스템 기능에 Graphics가 없으면 다크 웨이크로 본다."""
        # given
        cases = (('Current System Capabilities are: CPU Graphics Audio Network', True),
                 ('Current System Capabilities are: CPU Network', False))
        for output, expected in cases:
            with self.subTest(output=output):
                runner = Mock(return_value=Mock(returncode=0, stdout=output))
                # when
                awake = system_awake(runner)
                # then
                self.assertEqual(awake, expected)

    def test_unrelated_switcher_error_keeps_retrying(self):
        """키체인과 무관한 오류(다른 계정으로 로그인됨 등)는 다음 주기에 다시 시도한다."""
        # when
        halted = halts_keychain_work(
            SwitcherError('Current Claude login is outside the configured account roster'))
        # then
        self.assertFalse(halted)


class LoginReadFailureTests(unittest.TestCase):
    def read_error(self, runner):
        with self.assertRaises(KeychainError) as raised:
            NativeKeychain(Mock(), 'fixture', runner).read()
        return raised.exception

    def test_missing_or_unparsable_login_item_retries_instead_of_halting(self):
        """로그인 항목이 없거나(security 종료 코드 44) JSON 객체가 아니면 승인창과 무관하므로 halt하지 않고 다음 주기에 다시 읽는다."""
        for result in (Mock(returncode=44, stdout=b''), Mock(returncode=0, stdout=b''),
                       Mock(returncode=0, stdout=b'[]')):
            with self.subTest(returncode=result.returncode, stdout=result.stdout):
                error = self.read_error(Mock(return_value=result))

                self.assertFalse(halts_keychain_work(error, awake=lambda: True))

    def test_timeout_or_denial_halts_only_while_the_mac_is_fully_awake(self):
        """시간 초과와 거부(종료 코드 51)는 깨어 있을 때 승인창일 수 있어 멈추고, 다크 웨이크에서는 다음 주기에 다시 읽는다."""
        for runner in (Mock(side_effect=subprocess.TimeoutExpired('security', 5)),
                       Mock(return_value=Mock(returncode=51, stdout=b''))):
            with self.subTest(runner=runner):
                error = self.read_error(runner)

                self.assertEqual([halts_keychain_work(error, awake=lambda: True),
                                  halts_keychain_work(error, awake=lambda: False)], [True, False])

    def test_security_that_cannot_start_retries(self):
        """security를 띄우지 못한 실패(BlockingIOError 등)는 승인창과 무관해 다음 주기에 다시 읽는다."""
        error = self.read_error(Mock(side_effect=BlockingIOError('fork failed')))

        self.assertFalse(halts_keychain_work(error, awake=lambda: True))

    def test_service_continues_by_itself_when_the_login_item_returns(self):
        """로그인 항목이 잠깐 사라진 주기는 halt 없이 blocked로 남고, 다시 로그인하면 resume 없이 다음 주기에 계정을 넘긴다."""
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            app = make_app(folder)
            read_active = app.vault.read_active
            app.vault.read_active = NativeKeychain(
                Mock(), 'fixture', Mock(return_value=Mock(returncode=44, stdout=b''))).read
            _, _, outcome = tick_once(app, True, None)
            app.vault.read_active = read_active

            report, _, _ = tick_once(app, True, outcome)

            self.assertEqual(app.state.load('halt'), {})
            self.assertTrue(report['switched'])


class KeychainHaltServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = make_app(self.tmp.name)
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)

    def test_claude_lock_left_by_a_dead_holder_does_not_block_the_poll(self):
        """주인이 죽어 60초 넘게 아무도 만지지 않은 Claude 잠금이 남아 있어도, 주기는 깨어 있는 시간으로 STALE_LOCK_AWAKE_SECONDS(여기서는 0.2초) 동안 그대로인지 본 뒤 같은 주기 안에서 넘겨받아 막히지 않고 알림도 띄우지 않는다."""
        self.app.writer_daemon = True
        lock = self.app.live.home / '.oauth_refresh.lock'
        lock.mkdir()
        touched = time.time() - 120
        os.utime(lock, (touched, touched))

        with patch('switcher.notify') as notify, patch('storage.STALE_LOCK_AWAKE_SECONDS', 0.2):
            report, _, _ = tick_once(self.app, True, None)

        self.assertTrue(report['switched'])
        notify.assert_not_called()
        self.assertFalse(lock.exists())

    @contextlib.contextmanager
    def slow_login_read(self, *, prompting):
        store = Vault(Mock(), 'fixture')
        store.native.runner = Mock(side_effect=subprocess.TimeoutExpired('security', 5))
        with patch.object(self.app.vault, 'read_active', store.read_active), \
                patch('switcher.system_awake', return_value=True), \
                patch('switcher.security_agent_running', return_value=prompting), patch('switcher.notify'):
            yield store.native.runner

    def test_active_read_timeout_without_security_agent_recovers_on_next_poll(self):
        """현재 로그인 조회만 늦으면 다음 주기에 한도를 다시 확인하고 resume 없이 계정을 넘긴다."""
        with self.slow_login_read(prompting=False):
            _, _, log = tick_once(self.app, True, None)

        self.assertEqual(self.app.state.load('switcher_health')['state'], 'blocked')
        self.assertEqual(self.app.state.load('halt'), {})
        report, _, _ = tick_once(self.app, True, log)
        self.assertTrue(report['switched'])
        self.assertEqual(self.app.state.load('switcher_health')['state'], 'running')

    def test_active_read_timeout_with_security_agent_stops_further_reads(self):
        """승인창이 떠 있을 수 있으면 다음 주기도 로그인을 다시 읽지 않는다."""
        with self.slow_login_read(prompting=True) as reader:
            _, _, log = tick_once(self.app, True, None)
            tick_once(self.app, True, log)

        self.assertEqual(self.app.state.load('switcher_health')['state'], 'halted')
        self.assertEqual(reader.call_count, 1)

    def test_probe_failure_rechecks_only_the_prompt_even_after_a_restart(self):
        """승인창 유무를 모르면 로그인 조회를 멈추고 다시 기동해도 승인창이 없다고 확인한 뒤에만 전환한다."""
        with self.slow_login_read(prompting=None) as reader:
            tick_once(self.app, True, None)
            _, _, log = tick_once(self.app, True, None)
            self.assertEqual(reader.call_count, 1)
            self.assertTrue(self.app.state.halt())

        with patch('switcher.security_agent_running', return_value=False):
            report, _, _ = tick_once(self.app, True, log)

        self.assertEqual(self.app.state.halt(), {})
        self.assertTrue(report['switched'])

    def test_confirmed_prompt_after_probe_failure_stays_halted_until_resume(self):
        """재확인에서 승인창을 찾은 뒤에는 승인창이 사라져도 자동으로 다시 읽지 않는다."""
        with self.slow_login_read(prompting=None):
            _, _, log = tick_once(self.app, True, None)
        with patch('switcher.security_agent_running', side_effect=[True, False]):
            _, _, log = tick_once(self.app, True, log)
            report, _, _ = tick_once(self.app, True, log)

        self.assertIsNone(report)
        self.assertEqual(self.app.state.load('switcher_health')['state'], 'halted')

    def test_new_halt_during_prompt_check_is_preserved(self):
        """확인하는 사이 생긴 다른 정지는 승인창이 없다고 풀지 않는다."""
        with self.slow_login_read(prompting=None):
            _, _, log = tick_once(self.app, True, None)
        newer = {'reason': 'write failed'}

        def no_prompt():
            self.app.state.save('halt', newer)
            return False

        with patch('switcher.security_agent_running', no_prompt):
            report, _, _ = tick_once(self.app, True, log)

        self.assertIsNone(report)
        self.assertEqual(self.app.state.halt(), newer)

    def test_failed_saved_login_read_from_security_items_halts(self):
        """보관본을 security 항목에서 읽다 실패하면(승인창이나 거부일 수 있다) 주기마다 security를 다시 띄우지 않도록 halt한다."""
        store = Vault(Mock(allow_interaction=False, **{'locked.return_value': False}), 'fixture', security_store=True)
        self.app.vault.read = store.read
        runs = []

        def denied(command, **kwargs):
            runs.append(command)
            return Mock(returncode=ITEM_NOT_FOUND if command[5].endswith(':__transaction__') else 51, stdout=b'')

        with patch('macos.subprocess.run', side_effect=denied), patch('switcher.system_awake', return_value=True):
            _, _, log = tick_once(self.app, True, None)
            polled = len(runs)
            tick_once(self.app, True, log)

        self.assertIn('status=51', self.app.state.load('halt').get('reason', ''))
        self.assertEqual(len(runs), polled)

    def test_halting_poll_reports_halted_health(self):
        """halt를 거는 주기도 switcher_health.json에 halted로 남겨, 다음 주기까지 halt.json과 어긋나지 않는다."""
        self.app.tick = Mock(side_effect=KeychainError('Native Claude credential read failed: status=51'))

        with patch('switcher.system_awake', return_value=True):
            tick_once(self.app, True, None)

        health = self.app.state.load('switcher_health')
        self.assertEqual((health['state'], health['reason']),
                         ('halted', self.app.state.load('halt')['reason']))

    def test_keychain_error_during_tick_saves_a_halt(self):
        """주기 실행 중 키체인 오류가 나면 halt를 남겨 다음 주기부터 로그인 정보를 읽지 않게 한다."""
        # given
        self.app.tick = Mock(side_effect=KeychainError('Native Claude credential read failed'))
        # when
        with patch('switcher.system_awake', return_value=True):
            tick_once(self.app, True, None)
        # then
        self.assertEqual(self.app.state.load('halt')['error_type'], 'KeychainError')

    def test_halted_service_skips_the_tick(self):
        """halt가 남아 있으면 tick을 부르지 않고 긴 간격으로 기다린다."""
        # given
        self.app.state.save('halt', {'reason': 'Native Claude credential read failed'})
        self.app.tick = Mock()
        # when
        report, delay, _ = tick_once(self.app, True, None)
        # then
        self.app.tick.assert_not_called()
        self.assertEqual((report, delay), (None, HALT_POLL_SECONDS))

    def test_resume_clears_the_halt(self):
        """resume 명령은 남은 halt를 지워 서비스가 다음 주기에 다시 돌게 한다."""
        # given
        self.app.state.save('halt', {'reason': 'Native Claude credential read failed'})
        # when
        run_state_command(SimpleNamespace(command='resume'), self.app.state)
        # then
        self.assertEqual(self.app.state.load('halt'), {})

    def test_changed_usage_response_shape_shows_the_service_as_blocked(self):
        """사용량 응답 형식이 바뀌면 주기 결과는 기록하되, 코드를 고쳐야 하는 문제라 서비스 상태를 blocked로 알린다."""
        self.app.tick = Mock(return_value={'active': 'personal@example.com', 'target': None, 'switched': False,
                                           'reason': 'primary_unverified', 'observed_at': NOW,
                                           'errors': {'personal@example.com': 'schema_changed'}})
        self.app.next_delay = Mock(return_value=60)

        tick_once(self.app, True, None)

        self.assertEqual(self.app.state.load('switcher_health')['state'], 'blocked')

    def test_denied_saved_logins_block_without_halting(self):
        """Python이 바뀌어 보관본을 거부당하면 승인창 위험이 없어 halt하지 않고, 재승인이 필요한 오류로 따로 남긴 채 다시 시도한다."""
        self.app.tick = Mock(side_effect=SavedCredentialDenied('run switcher.py migrate-vault-security'))

        _, delay, _ = tick_once(self.app, True, None)

        health = self.app.state.load('switcher_health')
        self.assertEqual((health['state'], health['error_type'], delay), ('blocked', 'SavedCredentialDenied', 60))
        self.assertFalse(self.app.state.load('halt'))

    def test_commands_that_need_the_service_stopped_say_so(self):
        """서비스가 도는 동안 measure-once, migrate-vault, migrate-vault-security는 서비스를 먼저 멈추라고 알린다."""
        from storage import LockBusy
        from switcher import run_app_command
        commands = ((run_app_command, SimpleNamespace(command='measure-once')),
                    (run_state_command, SimpleNamespace(command='migrate-vault', from_state_dir=Path('/old'))),
                    (run_state_command, SimpleNamespace(command='migrate-vault-security', revert=False,
                                                        delete_old=False)))
        with self.app.state.lock('daemon'):
            for run_command, args in commands:
                with self.subTest(command=args.command), self.assertRaises(LockBusy) as raised:
                    run_command(args, self.app.state, *(() if run_command is run_state_command else (self.app,)))

                self.assertIn('stop the background service first', str(raised.exception))

    def migrate(self, legacy, moved, *flags):
        """Run migrate-vault-security with these flags over two in-memory vaults (old items, security items)."""
        args = SimpleNamespace(command='migrate-vault-security', revert='--revert' in flags,
                               delete_old='--delete-old' in flags)
        with patch('switcher.Keychain'), patch('switcher.Vault', side_effect=lambda keychain, namespace,
                                                    security_store=False: moved if security_store else legacy), \
                contextlib.redirect_stdout(io.StringIO()):
            run_state_command(args, self.app.state)

    def saved_vaults(self):
        self.app.state.save('config', self.app.config)
        legacy, moved = MemoryVault(), MemoryVault()
        legacy.values = {email: self.app.vault.read(email) for email in self.app.accounts}
        moved.values = {'__transaction__': {'stale': 'journal from an earlier try'}}
        return legacy, moved

    def test_vault_migration_copies_logins_and_keeps_the_old_items(self):
        """migrate-vault-security는 보관본을 /usr/bin/security 항목으로 복사하고 그 뒤 새 항목만 읽되, 옛 항목은 지우지 않는다."""
        legacy, moved = self.saved_vaults()
        expected = dict(legacy.values)

        self.migrate(legacy, moved)

        self.assertEqual((moved.values, legacy.values), (expected, expected))
        self.assertTrue(security_store(self.app.state))

    def test_vault_migration_without_every_registered_login_keeps_the_old_store(self):
        """등록된 계정의 옛 보관본을 하나라도 찾지 못하면 저장소를 바꾸지 않고 무엇이 없는지 알린다."""
        legacy, moved = self.saved_vaults()
        del legacy.values['work@example.com']

        with self.assertRaisesRegex(SwitcherError, 'work@example.com'):
            self.migrate(legacy, moved)

        self.assertFalse(security_store(self.app.state))
        self.assertEqual(moved.values, {'__transaction__': {'stale': 'journal from an earlier try'}})

    def test_vault_migration_reverts_with_the_logins_renewed_since(self):
        """--revert는 그사이 서비스가 갱신한 새 항목을 옛 항목에 다시 맞춘 뒤(없어진 journal은 지우고) 옛 항목을 쓰게 한다."""
        legacy, moved = self.saved_vaults()
        self.migrate(legacy, moved)
        moved.values['work@example.com'] = dict(moved.values['work@example.com'], renewed=True)
        legacy.values['__transaction__'] = {'stale': 'journal the service finished'}

        self.migrate(legacy, moved, '--revert')

        self.assertEqual(legacy.values, moved.values)
        self.assertFalse(security_store(self.app.state))

    def test_denied_read_during_migration_tells_what_to_do_now(self):
        """옮기는 중 옛 보관본 읽기를 거부당하면 지금 실행 중인 migrate-vault-security를 실행하라고 하지 않고, 아무것도
        옮기지 않았으니 허용하며 다시 실행하라고 알린다."""
        legacy, moved = self.saved_vaults()
        legacy.read = Mock(side_effect=SavedCredentialDenied(
            'Keychain read denied or unavailable: status=-25293; this Python lost access to the saved logins. '
            'Stop the service, run switcher.py migrate-vault-security, then start the service'))

        with self.assertRaises(SwitcherError) as raised:
            self.migrate(legacy, moved)

        self.assertIn('nothing moved', str(raised.exception))
        self.assertNotIn('Stop the service', str(raised.exception))
        self.assertFalse(security_store(self.app.state))

    def test_revert_without_every_registered_login_keeps_the_security_items_in_use(self):
        """--revert도 등록된 계정의 security 항목이 하나라도 없으면 옛 항목을 건드리지 않고 저장소를 그대로 둔다."""
        legacy, moved = self.saved_vaults()
        self.migrate(legacy, moved)
        del moved.values['work@example.com']
        before = dict(legacy.values)

        with self.assertRaisesRegex(SwitcherError, 'work@example.com'):
            self.migrate(legacy, moved, '--revert')

        self.assertEqual(legacy.values, before)
        self.assertTrue(security_store(self.app.state))

    def test_revert_still_works_after_the_old_items_were_deleted(self):
        """--delete-old 뒤에도 --revert는 지금의 security 항목을 옛 항목으로 다시 써서 되돌린다."""
        legacy, moved = self.saved_vaults()
        self.migrate(legacy, moved)
        self.migrate(legacy, moved, '--delete-old')

        self.migrate(legacy, moved, '--revert')

        self.assertEqual(legacy.values, moved.values)
        self.assertFalse(security_store(self.app.state))

    def test_old_vault_items_are_deleted_only_on_request(self):
        """옛 항목은 --delete-old로만 지우고, 아직 옛 항목을 쓰는 동안에는 지우지 않는다."""
        legacy, moved = self.saved_vaults()
        with self.assertRaisesRegex(SwitcherError, 'still in use'):
            self.migrate(legacy, moved, '--delete-old')
        self.migrate(legacy, moved)

        self.migrate(legacy, moved, '--delete-old')

        self.assertEqual(legacy.values, {})
        self.assertEqual(set(moved.values), set(self.app.accounts))


class RecordSwitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = make_app(self.tmp.name)
        self.state = self.app.state

    def test_switch_is_recorded_for_session_restarts(self):
        """계정을 바꾼 보고는 그 시각을 남겨, 각 세션의 훅이 그 전에 시작된 세션을 다시 띄우게 한다."""
        # when
        self.app.tick(apply=True, now=NOW)
        # then
        self.assertEqual(switch_pending(self.state, NOW + 60), NOW)

    def test_report_without_a_switch_records_nothing(self):
        """계정을 바꾸지 않은 보고는 재시작할 시각을 남기지 않는다."""
        # when
        self.app.api.percent['token-personal'] = 20
        self.app.tick(apply=True, now=NOW)
        # then
        self.assertIsNone(switch_pending(self.state, NOW + 60))


if __name__ == '__main__':
    unittest.main()
