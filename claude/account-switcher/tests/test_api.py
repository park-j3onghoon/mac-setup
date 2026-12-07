from datetime import datetime, timezone
import os
import tempfile
import threading
import time
import subprocess
import sys
import unittest
from unittest.mock import patch

from api import Anthropic, ApiError, parse_usage
from switchcore.policy import PriorityPolicy
from helpers import NOW, FakeConnection, FakeResponse
from storage import STALE_LOCK_AWAKE_SECONDS, RetryLater, SwitcherError, directory_lock, directory_locks
from pathlib import Path


class ApiTests(unittest.TestCase):
    def test_weekly_breakdown_is_not_a_quota_window(self):
        """실제 응답의 주간 내역 필드를 모델별 한도로 오인하지 않는다."""
        # given
        data = {'five_hour': {'utilization': 12, 'resets_at': NOW + 300},
                'seven_day': {'utilization': 30, 'resets_at': NOW + 86400},
                'seven_day_breakdown': {'as_of': '2033-05-18',
                                        'window_started_at': '2033-05-11', 'rows': []}}
        # when
        reading = parse_usage(data, NOW)
        # then
        self.assertTrue(PriorityPolicy(95, 60).available(reading, NOW))
        self.assertEqual(len(reading.windows), 2)

    def test_refresh_failure_only_retains_a_recognized_oauth_error(self):
        api = Anthropic()
        for code, expected in [('invalid_grant', 'invalid_grant'), ('unknown-private-value', None)]:
            with self.subTest(code=code):
                refused = FakeConnection(FakeResponse(400, ('{"error":"' + code + '"}').encode()))
                with patch.object(api, 'connect', return_value=refused), self.assertRaises(ApiError) as ctx:
                    api.refresh({'refreshToken': 'fixture'}, NOW)
                self.assertEqual(ctx.exception.oauth_error, expected)
                self.assertNotIn(code, str(ctx.exception))

    def test_server_lock_blocks_an_account_with_low_usage(self):
        """사용률이 낮아도 서버가 사용을 막은 계정은 선택하지 않는다."""
        # given
        data = {'five_hour': {'utilization': 0, 'resets_at': NOW + 300,
                              'locked_reason': 'quota_locked'}}
        # when
        reading = parse_usage(data, NOW)
        # then
        self.assertFalse(PriorityPolicy(95, 60).available(reading, NOW))

    def test_parses_server_reset_time(self):
        """초기화 시각을 로컬 추측이 아닌 서버 값으로 보존한다."""
        # given
        data = {'five_hour': {'utilization': 95, 'resets_at': '2033-05-18T03:38:20Z'}}
        expected = datetime(2033, 5, 18, 3, 38, 20, tzinfo=timezone.utc).timestamp()
        # when
        reading = parse_usage(data, NOW)
        # then
        self.assertEqual(reading.windows[0].resets_at, expected)

    def test_missing_all_windows_is_not_unlimited(self):
        """사용량 필드가 사라지면 무제한 계정으로 해석하지 않는다."""
        # given
        data = {'five_hour': None, 'seven_day': None}
        # when & then
        with self.assertRaises(ApiError):
            parse_usage(data, NOW)

    def test_scoped_weekly_limit_prevents_selection(self):
        """모델별 주간 한도가 소진된 계정은 복귀 대상으로 삼지 않는다."""
        # given
        data = {'five_hour': {'utilization': 0}, 'limits': [
            {'kind': 'weekly_scoped', 'scope': {'model': {'display_name': 'Opus'}},
             'percent': 100, 'resets_at': NOW + 86400}]}
        # when
        reading = parse_usage(data, NOW)
        # then
        self.assertFalse(PriorityPolicy(95, 60).available(reading, NOW))

    def test_null_quota_remains_unknown(self):
        """서버의 null 사용률을 0%로 바꾸지 않는다."""
        # given
        data = {'five_hour': {'utilization': None}}
        # when
        reading = parse_usage(data, NOW)
        # then
        self.assertFalse(PriorityPolicy(95, 60).available(reading, NOW))

    def test_redirect_does_not_forward_authorization(self):
        """인증 요청이 다른 주소로 리다이렉트되면 따라가지 않고 실패로 본다."""
        api = Anthropic()
        redirect = FakeConnection(FakeResponse(302, b'', {'Location': 'https://other.example/steal'}))

        with patch.object(api, 'connect', return_value=redirect) as connect, self.assertRaises(ApiError) as raised:
            api.request('https://api.anthropic.com/api/oauth/usage', token='test-secret', operation='usage')

        self.assertEqual((raised.exception.status, connect.call_count, len(redirect.requests)), (302, 1, 1))

    def test_lookups_reuse_one_connection_and_a_refresh_gets_its_own(self):
        """한 주기의 연이은 조회는 연결 하나를 다시 쓰고, 응답을 잃으면 재로그인이 필요한 토큰 갱신은 새 연결로 보낸다."""
        api = Anthropic()
        lookups = FakeConnection(FakeResponse(body=b'{"a": 1}'), FakeResponse(body=b'{"b": 2}'))
        refresh = FakeConnection(FakeResponse(body=b'{"access_token": "fixture", "expires_in": 3600}'))

        with patch.object(api, 'connect', side_effect=[lookups, refresh]) as connect:
            api.request('https://api.anthropic.com/api/oauth/usage', token='one', operation='usage')
            api.request('https://api.anthropic.com/api/oauth/profile', token='two', operation='profile')
            api.refresh({'refreshToken': 'fixture-refresh'}, NOW)

        self.assertEqual((connect.call_count, len(lookups.requests), refresh.requests[0][0]), (2, 2, 'POST'))
        self.assertNotIn('Connection', lookups.requests[0][3])

    def test_lookup_on_a_connection_the_server_closed_goes_again_on_a_new_one(self):
        """다시 쓰려던 연결을 서버가 이미 닫았으면 그 조회를 실패(60초 조회 제한)로 남기지 않고 새 연결로 한 번 더 보낸다.
        새 연결에서 끊긴 조회는 다시 보내지 않는다."""
        from http.client import RemoteDisconnected
        api = Anthropic()
        closed = FakeConnection(FakeResponse(body=b'{"a": 1}'), RemoteDisconnected('closed without response'))
        fresh = FakeConnection(FakeResponse(body=b'{"b": 2}'))
        broken = FakeConnection(ConnectionResetError('reset'))

        with patch.object(api, 'connect', side_effect=[closed, fresh, broken]) as connect:
            api.request('https://api.anthropic.com/api/oauth/usage', token='one', operation='usage')
            answer = api.request('https://api.anthropic.com/api/oauth/profile', token='two', operation='profile')
            api.kept.clear()
            with self.assertRaises(ApiError):
                api.request('https://api.anthropic.com/api/oauth/usage', token='three', operation='usage')

        self.assertEqual((answer, closed.closed, len(fresh.requests)), ({'b': 2}, True, 1))
        self.assertEqual((connect.call_count, len(broken.requests)), (3, 1))

    def test_rejects_non_anthropic_origin(self):
        """허용된 공급자 주소 밖으로 인증을 보내지 않는다."""
        # given
        api = Anthropic()
        # when & then
        with self.assertRaises(SwitcherError):
            api.request('https://api.anthropic.com.other.example/', token='test-secret')

    def test_claude_lock_touched_within_its_stale_time_is_never_taken_over(self):
        """Claude Code가 60초 안에 만진 잠금은 오래 쥐고 있어도 넘겨받지 않고, 기다린 뒤 바쁘다고 알린다."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / '.oauth_refresh.lock'
            path.mkdir()
            touched = time.time() - 50
            os.utime(path, (touched, touched))
            before = path.stat()

            with self.assertRaisesRegex(RetryLater, 'Claude is busy: lock=.oauth_refresh.lock'):
                with directory_lock(path, timeout=0):
                    self.fail('must not enter')

            after = path.stat()
            self.assertEqual((after.st_ino, after.st_birthtime, after.st_mtime),
                             (before.st_ino, before.st_birthtime, before.st_mtime))

    def test_claude_lock_its_holder_keeps_touching_is_not_taken_over_while_waiting(self):
        """주인이 계속 만지는 잠금은, 기다리는 동안 만지지 않았다면 60초를 넘겼을 때도 넘겨받지 않는다."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / '.oauth_refresh.lock'
        path.mkdir()
        created = path.stat()
        stop = threading.Event()

        def hold():
            while not stop.wait(0.02):
                os.utime(path)

        holder = threading.Thread(target=hold)
        holder.start()
        self.addCleanup(holder.join)
        self.addCleanup(stop.set)
        clock = time.time

        with patch('storage.time.time', side_effect=lambda: clock() + 59.5), \
                self.assertRaisesRegex(RetryLater, 'Claude is busy'):
            with directory_lock(path, timeout=1):
                self.fail('must not enter')

        self.assertEqual((path.stat().st_ino, path.stat().st_birthtime), (created.st_ino, created.st_birthtime))

    def awake_clock(self, on_sleep=None):
        """storage's awake time (time.monotonic) from 1000, moved on only by its sleeps; on_sleep(awake time) runs
        after each, as a lock's holder would meanwhile."""
        awake = [1000.0]

        def sleep(seconds):
            awake[0] += seconds
            if on_sleep:
                on_sleep(awake[0])
        for name, fake in (('monotonic', lambda: awake[0]), ('sleep', sleep)):
            patcher = patch(f'storage.time.{name}', fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        return awake

    def test_claude_lock_left_untouched_through_a_sleep_is_not_taken_from_its_live_holder(self):
        """잠자기 뒤처럼 60초 넘게 만지지 않은 잠금도 첫 확인에서는 넘겨받지 않는다. 깬 뒤 주인의 5초 갱신이 돌아 다시 만지면 그대로 두고, 기다린 뒤 바쁘다고 알린다(12-01 2회차 리뷰 L1)."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / '.oauth_refresh.lock'
            path.mkdir()
            slept = time.time() - 120
            os.utime(path, (slept, slept))
            held = path.stat()
            self.awake_clock(on_sleep=lambda awake: awake >= 1004 and os.utime(path))

            with self.assertRaisesRegex(RetryLater, 'Claude is busy: lock=.oauth_refresh.lock'):
                with directory_locks([path]):
                    self.fail('must not enter')

            self.assertEqual((path.stat().st_ino, path.stat().st_birthtime), (held.st_ino, held.st_birthtime))

    def test_claude_lock_its_dead_holder_left_is_taken_over_once_it_stays_untouched_while_awake(self):
        """주인이 죽어 60초 넘게 아무도 만지지 않은 Claude 잠금은, 깨어 있는 시간으로 15초 뒤 다시 봐도 그대로면 Claude Code처럼 지운 뒤 새로 잡는다. 그 두 번째 확인까지는 바쁜 잠금을 기다리는 5초를 넘겨서도 기다린다."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / '.oauth_refresh.lock'
            path.mkdir()
            old = time.time() - 3 * 3600
            os.utime(path, (old, old))
            dead = path.stat()
            awake = self.awake_clock()

            with directory_locks([path]):
                inside = path.stat()
                took = awake[0] - 1000

            self.assertNotEqual((inside.st_ino, inside.st_birthtime), (dead.st_ino, dead.st_birthtime))
            self.assertTrue(STALE_LOCK_AWAKE_SECONDS <= took < STALE_LOCK_AWAKE_SECONDS + 1, took)
            self.assertFalse(path.exists())

    def test_dead_switcher_lock_is_recovered_but_replacement_claude_lock_is_kept(self):
        """죽은 switcher의 잠금만 회수하며 같은 경로에 새로 생긴 Claude 잠금은 지킨다."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / '.oauth_refresh.lock'
            code = ('from storage import directory_lock; from pathlib import Path; import os, sys\n'
                    'with directory_lock(Path(sys.argv[1])): os._exit(0)\n')
            subprocess.run([sys.executable, '-B', '-c', code, str(path)], check=True)
            self.assertTrue(path.is_dir())

            with directory_lock(path, timeout=0):
                self.assertTrue(path.is_dir())
                with self.assertRaises(SwitcherError):
                    with directory_lock(path, timeout=0):
                        self.fail('must preserve the live switcher lock')
            self.assertFalse(path.exists())

            subprocess.run([sys.executable, '-B', '-c', code, str(path)], check=True)
            path.rename(path.with_name('old-switcher-lock'))
            path.mkdir()
            with self.assertRaises(SwitcherError):
                with directory_lock(path, timeout=0):
                    self.fail('must preserve the replacement lock')
            self.assertTrue(path.is_dir())

    def test_owner_record_failure_releases_the_new_directory_lock(self):
        """소유 기록 쓰기에 실패해도 방금 만든 잠금을 남기지 않는다."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / '.oauth_refresh.lock'
            with patch('storage.os.write', side_effect=OSError('disk failure')):
                with self.assertRaises(OSError):
                    with directory_lock(path, timeout=0):
                        self.fail('recording failed')
            self.assertFalse(path.exists())


if __name__ == '__main__':
    unittest.main()
