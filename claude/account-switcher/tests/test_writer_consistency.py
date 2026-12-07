import hashlib
import socket
import ssl
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from api import Anthropic, ApiError, parse_usage
from macos import KeychainError
import switcher
from helpers import NOW, FakeConnection, make_app
from storage import LockBusy, State, SwitcherError
from switchcore.policy import StrictPriorityPolicy


class WriterConsistencyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = make_app(self.root)
        self.primary, self.standby = self.app.accounts

    def test_target_renewed_during_preflight_keeps_its_new_generation(self):
        """사용량 확인 뒤 갱신된 대상 인증을 이전 사본으로 교체하지 않는다."""
        app = self.app
        newer = app.vault.read(self.standby)
        newer['oauth']['refreshToken'] = 'renewed'
        app.api.before_usage = lambda: app.vault.write(self.standby, newer)

        with self.assertRaises(SwitcherError):
            app.switch_to(app.vault.read(self.primary), self.standby, NOW)

        self.assertEqual(app.vault.read(self.standby), newer)
        self.assertEqual(app.vault.active_writes, 0)

    def test_other_state_directory_cannot_capture_during_a_write(self):
        """다른 상태 경로가 같은 기본 로그인의 쓰기 구간에 진입하지 않는다."""
        app = self.app
        other = State(self.root / 'moved')
        with app.writer_operation(), patch.object(app, 'state', other):
            with self.assertRaises(LockBusy):
                app.capture(self.primary)

        self.assertFalse(other.load('roster'))

    def test_uncertain_rotation_names_only_the_login_to_reauthorize(self):
        saved = self.app.vault.read(self.standby)
        saved['rotation_pending'] = hashlib.sha256(saved['oauth']['refreshToken'].encode()).hexdigest()
        self.app.vault.write(self.standby, saved)

        report = self.app.tick(True, NOW)

        self.assertEqual(report['reauthentication_required'], [self.standby])
        self.assertEqual(self.app.state.load('runtime')['reauthentication_required'], [self.standby])

    def test_changed_outgoing_identity_does_not_overwrite_registered_backup(self):
        app = self.app
        saved = app.vault.read(self.primary)
        app.api.before_usage = lambda: app.live.write_account(dict(saved['account'], accountUuid='another'))

        with self.assertRaises(SwitcherError):
            app.switch_to(saved, self.standby, NOW)

        self.assertEqual(app.vault.read(self.primary), saved)

    def test_duplicate_active_refresh_token_is_not_rotated_as_the_standby(self):
        app = self.app
        saved = app.vault.read(self.standby)
        saved['oauth']['refreshToken'] = app.vault.read(self.primary)['oauth']['refreshToken']
        app.vault.write(self.standby, saved)

        with self.assertRaises(SwitcherError):
            app.refresh_inactive(self.standby, saved, NOW)

        self.assertEqual(app.api.refreshes, 0)

    def test_incomplete_active_login_preserves_the_renewable_backup(self):
        app = self.app
        original = app.vault.read(self.primary)
        app.vault.active['claudeAiOauth'].pop('refreshToken')

        with self.assertRaises(SwitcherError):
            app.capture(self.primary)
        app.tick(True, NOW)

        self.assertEqual(app.vault.read(self.primary), original)

    def test_a_partial_set_of_windows_does_not_establish_capacity(self):
        reading = parse_usage({'limits': [{'kind': 'weekly_scoped', 'percent': 1}]}, NOW)
        self.assertFalse(self.app.policy.available(reading, NOW))

    def test_strict_policy_cannot_commit_an_expired_reading(self):
        reading = self.app.read_usage(self.standby, self.app.vault.read(self.standby)['oauth'], lambda: NOW)
        self.assertFalse(StrictPriorityPolicy(90, 60).available(reading, NOW + 1800))

    def test_early_unauthorized_standby_refreshes_once_and_active_unauthorized_fails_over(self):
        for denied, expected_refreshes in ((self.primary, 0), (self.standby, 1)):
            with self.subTest(account=denied), tempfile.TemporaryDirectory() as root:
                app = make_app(root)
                ordinary = app.api.usage
                token = app.vault.read(denied)['oauth']['accessToken']
                def usage(oauth, now):
                    if oauth['accessToken'] == token:
                        raise ApiError('usage', 401)
                    return ordinary(oauth, now)
                app.api.usage = usage
                self.assertTrue(app.tick(True, NOW)['switched'])
                self.assertEqual(app.api.refreshes, expected_refreshes)

    def test_only_a_refresh_that_failed_before_sending_releases_its_rotation_reservation(self):
        """연결 단계(이름 해석, 연결 시간 초과, TLS 핸드셰이크)에서 실패한 토큰 갱신은 요청 본문을 보내지 않았으므로 예약을 풀어
        재로그인 없이 다시 갱신하게 한다. 요청을 보낸 뒤 응답을 기다리다 끊긴 갱신은 서버가 토큰을 바꿨을 수 있어 예약을 남긴다."""
        cases = [(FakeConnection(connect_error=socket.gaierror()), False),
                 (FakeConnection(connect_error=TimeoutError('timed out')), False),
                 (FakeConnection(connect_error=ssl.SSLError('handshake failure')), False),
                 (FakeConnection(TimeoutError('timed out')), True)]
        for connection, reserved in cases:
            with self.subTest(connect_error=connection.connect_error, reserved=reserved), \
                    tempfile.TemporaryDirectory() as root:
                app = make_app(root)
                api = Anthropic()
                with patch.object(api, 'connect', return_value=connection), \
                        patch.object(app.api, 'refresh', api.refresh), self.assertRaises(ApiError):
                    app.refresh_inactive(self.standby, app.vault.read(self.standby), NOW)

                self.assertEqual('rotation_pending' in app.vault.read(self.standby), reserved)

    def test_once_apply_records_native_keychain_halt(self):
        args = SimpleNamespace(command='once', apply=True)
        with patch.object(self.app.live, 'read', side_effect=KeychainError('native unavailable')), \
                patch('switcher.system_awake', return_value=True), self.assertRaises(KeychainError):
            switcher.run_app_command(args, self.app.state, self.app)
        self.assertEqual(self.app.state.load('halt')['error_type'], 'KeychainError')

    def test_rejected_unbound_identity_never_rotates(self):
        saved = self.app.vault.read(self.standby)
        with patch.object(self.app.api, 'profile', side_effect=ApiError('profile', 401)):
            with self.assertRaises(ApiError) as failure:
                self.app.refresh_inactive(self.standby, saved, NOW)
        self.assertEqual(failure.exception.oauth_error, 'owner_unverified')
        self.assertEqual(self.app.api.refreshes, 0)

    def test_recovery_obeys_backoff_for_both_possible_owners(self):
        saved = self.app.vault.read(self.primary)
        after = self.app.vault.read(self.standby)
        self.app.vault.active['claudeAiOauth']['accessToken'] = 'unknown-generation'
        self.app.state.save('api_backoff', {self.standby: {'profile': NOW + 900}})
        with patch('service.time.time', return_value=NOW), patch.object(self.app.api, 'profile') as profile:
            with self.assertRaises(ApiError):
                self.app.recover_journal({'before': saved, 'after': after})
        profile.assert_not_called()

    def test_install_refreshes_only_expired_backup_without_switching_live(self):
        saved = self.app.vault.read(self.standby)
        saved['oauth']['expiresAt'] = 1
        self.app.vault.write(self.standby, saved)
        with patch('switcher.Path.home', return_value=self.root), \
                patch('switcher.hook_state_dir', return_value=self.app.state.root.resolve()), \
                patch('switcher.subprocess.run', return_value=Mock(returncode=0)):
            switcher.install_service(self.app)
        self.assertEqual(self.app.api.refreshes, 1)
        self.assertEqual(self.app.vault.active_writes, 0)
