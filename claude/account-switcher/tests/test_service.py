import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from helpers import NOW, FakeSecurity, make_app
from storage import SwitcherError, account_moves, read_json, write_json
from switchcore.policy import StrictPriorityPolicy


def rate_limited(usage, tokens, seconds):
    """The fake usage call, answering HTTP 429 with this Retry-After for the given tokens."""
    def call(oauth, now):
        if oauth['accessToken'] in tokens:
            from api import ApiError
            raise ApiError('usage', 429, seconds)
        return usage(oauth, now)
    return call


class ServiceTests(unittest.TestCase):
    def test_sleep_during_usage_query_does_not_accept_stale_capacity(self):
        """절전 뒤에는 주기 시작 시각으로 오래된 사용량을 승인하지 않는다."""
        clock = [NOW]
        usage = self.app.api.usage

        def slow_usage(oauth, now):
            result = usage(oauth, now)
            if oauth['accessToken'] == 'token-work':
                clock[0] += 120
            return result

        self.app.api.usage = slow_usage
        with patch('service.time.time', side_effect=lambda: clock[0]):
            self.app.tick(apply=True)
        self.assertEqual(self.app.vault.active_writes, 0)

    def test_sleep_during_a_poll_dates_readings_by_their_answer_and_polls_again(self):
        """조회 중 잠들면 사용량은 응답을 받은 시각으로 남기고, 그 주기 판단은 버린 뒤 깨어나자마자 다시 조회한다."""
        clock = [NOW]
        usage = self.app.api.usage

        def sleepy_usage(oauth, now):
            if oauth['accessToken'] == 'token-personal':
                clock[0] += 1000
            return usage(oauth, now)

        self.app.api.usage = sleepy_usage
        with patch('service.time.time', side_effect=lambda: clock[0]):
            report = self.app.tick(apply=True)
            delay = self.app.next_delay(clock[0])

        self.assertEqual((report['reason'], report['switched']), ('slept_during_poll', False))
        self.assertEqual(self.app.state.load('runtime')['usage']['personal@example.com']['checked_at'], NOW + 1000)
        self.assertEqual(delay, 2)

    def test_rate_limit_deadline_counts_from_the_answer_after_a_sleep(self):
        """잠든 사이 끝난 조회의 Retry-After 기한은 응답을 받은 시각부터 센다."""
        from api import ApiError
        clock = [NOW]

        def limited_after_sleep(oauth, now):
            clock[0] += 1000
            raise ApiError('usage', 429, 30)

        self.app.api.usage = limited_after_sleep
        with patch('service.time.time', side_effect=lambda: clock[0]):
            self.app.tick(apply=True)

        self.assertEqual(self.app.state.load('api_backoff')['personal@example.com']['usage'], NOW + 1030)

    def test_commit_rechecks_capacity_after_waiting_for_claude_lock(self):
        """정상 사용량을 읽었어도 잠금 대기 중 오래되면 인증 쓰기 전에 재검사한다."""
        clock = [NOW]
        locked = self.app.live.locked_for_write

        @contextmanager
        def delayed_lock():
            clock[0] += 120
            with locked():
                yield

        with patch.object(self.app.live, 'locked_for_write', delayed_lock), \
                patch('service.time.time', side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(SwitcherError, 'capacity'):
                self.app.tick(apply=True)
        self.assertEqual(self.app.vault.active_writes, 0)

    def test_settle_window_starts_when_credentials_are_committed(self):
        """조회가 지연돼도 교체 후 캐시 대기 시간은 실제 교체 시각부터 보장한다."""
        clock = [NOW]
        usage = self.app.api.usage

        def slow_usage(oauth, now):
            result = usage(oauth, now)
            if oauth['accessToken'] == 'token-work':
                clock[0] += 20
            return result

        self.app.api.usage = slow_usage
        with patch('service.time.time', side_effect=lambda: clock[0]):
            self.app.tick(apply=True)
        runtime = self.app.state.load('runtime')
        self.assertEqual(runtime['switched_at'], NOW + 20)
        self.assertEqual(runtime['settle_until'], NOW + 65)

    def test_switch_metadata_failure_is_recovered_with_session_marker(self):
        """인증 교체 뒤 runtime 저장이 실패해도 다음 복구가 세션 재시작 신호까지 남긴다."""
        app = self.app
        expected = app.vault.read('personal@example.com')
        save = app.state.save

        def fail_runtime(name, value):
            if name == 'runtime':
                raise OSError('synthetic state failure')
            save(name, value)

        with patch.object(app.state, 'save', side_effect=fail_runtime):
            with self.assertRaises(OSError):
                app.switch_to(expected, 'work@example.com', NOW)
        app.recover()

        self.assertEqual(app.state.load('runtime')['active'], 'work@example.com')
        self.assertEqual(app.state.load('session_refresh')['since'], NOW)
        self.assertIsNone(app.vault.read('__transaction__'))

    def test_session_marker_failure_keeps_recoverable_switch(self):
        """재시작 신호 저장 실패 뒤에도 복구 기록이 남아 같은 전환 시각으로 재시도한다."""
        app = self.app
        save = app.state.save

        def fail_marker(name, value):
            if name == 'session_refresh':
                raise OSError('synthetic marker failure')
            save(name, value)

        with patch.object(app.state, 'save', side_effect=fail_marker):
            with self.assertRaises(OSError):
                app.switch_to(app.vault.read('personal@example.com'), 'work@example.com', NOW)
        app.recover()

        self.assertEqual(app.state.load('session_refresh')['since'], NOW)
        self.assertEqual(app.live.read()[1]['emailAddress'], 'work@example.com')
        self.assertIsNone(app.vault.read('__transaction__'))

    def test_switch_journal_keeps_tokens_out_of_security_arguments(self):
        """보관본이 /usr/bin/security 항목이면 두 계정 로그인이 든 전환 기록도 항목마다 security -i 한 줄(4032자)에 들어가,
        토큰이 다른 프로세스가 읽는 명령 인자에 오르지 않는다."""
        from macos import Vault
        app = self.app
        security = FakeSecurity()
        store = Vault(Mock(allow_interaction=False, **{'locked.return_value': False}), 'fixture',
                      security_store=True)
        with patch('macos.subprocess.run', side_effect=security):
            for email in app.accounts:
                saved = app.vault.read(email)
                saved['oauth'].update(refreshToken=saved['oauth']['refreshToken'].ljust(108, 'r'),
                                      scopes=['user:file_upload', 'user:inference', 'user:mcp_servers',
                                              'user:profile', 'user:sessions:claude_code'],
                                      subscriptionType='max', rateLimitTier='default_claude_max_20x',
                                      refreshTokenExpiresAt=(NOW + 30 * 86400) * 1000)
                saved['account']['displayName'] = ''  # oauthAccount is 745 bytes on a real Mac
                saved['account']['displayName'] = 'n' * (745 - len(json.dumps(saved['account'])))
                store.write(email, saved)
            live = store.read('personal@example.com')
            app.vault.active['claudeAiOauth'] = live['oauth']
            app.live.write_account(live['account'])
            app.vault.read, app.vault.write, app.vault.delete = store.read, store.write, store.delete
            security.calls.clear()

            report = app.tick(apply=True, now=NOW)
            journal = store.read('__transaction__')  # inside the patch: never the real Keychain

        self.assertTrue(report['switched'])
        self.assertEqual([command[:2] for command, _ in security.calls if 'add-generic-password' in command], [])
        self.assertIsNone(journal)

    def test_journal_left_by_the_previous_version_still_recovers(self):
        """로그인을 기록 한 항목에 담던 이전 버전이 전환 도중 남긴 기록도 다음 주기에 마저 복구한다."""
        app = self.app
        before, after = app.vault.read('personal@example.com'), app.vault.read('work@example.com')
        app.vault.write('__transaction__', {'before': before, 'after': after, 'switched_at': NOW, 'generation': 1})
        app.vault.active['claudeAiOauth'] = after['oauth']

        app.recover()

        self.assertEqual(app.live.read()[1]['emailAddress'], 'work@example.com')
        self.assertIsNone(app.journal())

    def test_manual_switch_does_not_wait_for_credential_cache(self):
        """수동 전환은 직전 교체의 캐시 대기 시간에도 선택한 로그인으로 바꾼다."""
        app = self.app
        app.state.save('runtime', {'active': 'personal@example.com', 'settle_until': NOW + 45})
        app.state.save('preference', {'preferred': 'work@example.com', 'requested_at': NOW,
                                      'immediate': True})

        report = app.tick(apply=True, now=NOW)

        self.assertTrue(report['switched'])
        self.assertEqual(app.state.load('runtime')['active'], 'work@example.com')
        self.assertEqual(app.live.read()[1]['emailAddress'], 'work@example.com')

    def test_manual_request_survives_a_temporary_usage_failure(self):
        """사용량 조회 실패는 즉시 전환 요청의 완료로 처리하지 않는다."""
        from api import ApiError
        app = self.app
        app.state.save('runtime', {'active': 'personal@example.com', 'settle_until': NOW + 300})
        app.state.save('preference', {'preferred': 'work@example.com', 'requested_at': NOW,
                                      'immediate': True})
        usage = app.api.usage

        def unavailable(oauth, now):
            if oauth['accessToken'] == 'token-work':
                raise ApiError('usage', 500, 0)
            return usage(oauth, now)

        app.api.usage = unavailable
        app.tick(apply=True, now=NOW)
        app.api.usage = usage
        report = app.tick(apply=True, now=NOW + 1)
        self.assertTrue(report['switched'])

    def test_dry_run_preserves_the_pending_manual_switch(self):
        """사전 확인이 수동 선택을 소비하지 않아 다음 실제 전환도 대기 없이 적용된다."""
        app = self.app
        app.state.save('runtime', {'active': 'personal@example.com', 'settle_until': NOW + 45})
        app.state.save('preference', {'preferred': 'work@example.com', 'requested_at': NOW,
                                      'immediate': True})

        app.tick(apply=False, now=NOW)
        report = app.tick(apply=True, now=NOW + 1)

        self.assertTrue(report['switched'])
        self.assertEqual(app.state.load('runtime')['active'], 'work@example.com')

    def test_preferred_address_matches_regardless_of_letter_case(self):
        """대시보드가 대소문자를 달리 적은 주소로 계정을 고정해도 설정의 같은 계정으로 알아본다."""
        app = self.app
        app.state.save('preference', {'preferred': 'Work@Example.com', 'requested_at': NOW, 'immediate': True})

        report = app.tick(apply=True, now=NOW)

        self.assertEqual((report['target'], report['switched']), ('work@example.com', True))
        self.assertEqual(app.state.load('runtime')['preference_at'], NOW)

    def test_unrecognized_preferred_account_is_reported_in_runtime(self):
        """설정에 없는 주소로 계정 고정을 요청하면 이전 선택을 계속 쓰되 그 요청을 runtime.json의 preference_error로 알린다."""
        app = self.app
        app.state.save('preference', {'preferred': 'other@example.com', 'requested_at': NOW, 'immediate': True})

        app.tick(apply=True, now=NOW)
        error = app.state.load('runtime')['preference_error']
        app.state.save('preference', {'preferred': None, 'requested_at': NOW + 1, 'immediate': True})
        app.tick(apply=True, now=NOW + 1)

        self.assertEqual(error, {'preferred': 'other@example.com', 'requested_at': NOW})
        self.assertIsNone(app.state.load('runtime')['preference_error'])

    def test_dashboard_pin_holds_the_selected_account_at_its_limit(self):
        """개인 ID 고정은 한도에 닿아도 다른 계정을 선택하지 않는다."""
        app = self.app
        app.state.save('preference', {'preferred': 'personal@example.com', 'requested_at': NOW})
        app.api.percent['token-personal'] = 10

        report = app.tick(apply=True, now=NOW)

        self.assertEqual(report['target'], 'personal@example.com')
        self.assertFalse(report['switched'])
        self.assertEqual(app.state.load('runtime')['preference_at'], NOW)
        app.api.percent['token-personal'] = 95
        report = app.tick(apply=True, now=NOW + 1)
        self.assertEqual(report['target'], 'personal@example.com')
        self.assertFalse(report['switched'])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.app = make_app(self.directory.name)

    def test_expired_live_token_waits_for_claude_code_instead_of_switching(self):
        """Claude Code가 아직 갱신하지 않아 만료되기만 한 지금 로그인은 그 토큰으로 조회하지 않고, 401을 재로그인 근거로 삼아 넘기지 않는다."""
        from api import ApiError
        app = self.app
        app.api.percent['token-personal'] = 50
        usage = app.api.usage
        sent = []

        def rejects_expired(oauth, now):
            sent.append(oauth['accessToken'])
            if oauth['expiresAt'] <= now * 1000:
                raise ApiError('usage', 401)
            return usage(oauth, now)

        app.api.usage = rejects_expired
        app.tick(apply=True, now=NOW)
        sent.clear()

        report = app.tick(apply=True, now=NOW + 86410)

        self.assertEqual((report['target'], report['switched']), ('personal@example.com', False))
        self.assertEqual(report['errors']['personal@example.com'], 'active_token_needs_native_refresh')
        self.assertNotIn('token-personal', sent)
        self.assertEqual(app.vault.active_writes, 0)

    def test_emptied_login_is_replaced_by_the_other_saved_account(self):
        """Claude Code가 갱신을 거절당해 기본 로그인의 접근 토큰을 비우면, 다른 계정이 이번 주기에 여유가 확인될 때 그 저장 로그인을 넣는다."""
        app = self.app
        saved = app.vault.read('personal@example.com')
        app.vault.active['claudeAiOauth'] = dict(saved['oauth'], accessToken='')
        app.api.percent['token-personal'] = 10

        report = app.tick(apply=True, now=NOW)

        self.assertEqual((report['target'], report['reason'], report['switched']),
                         ('work@example.com', 'active_reauthentication_required', True))
        self.assertEqual(app.vault.active['claudeAiOauth'], app.vault.read('work@example.com')['oauth'])
        self.assertEqual(app.vault.active['mcpOAuth'], {'keep': 'independent-connector-secret'})
        self.assertEqual(app.vault.read('personal@example.com'), saved)

    def test_emptied_login_without_another_account_is_reported(self):
        """비운 로그인을 대신할 계정이 없으면(고정이나 한도) 주기를 실패로 끝내지 않고 그 상태를 남긴다."""
        app = self.app
        app.vault.active['claudeAiOauth'] = dict(app.vault.active['claudeAiOauth'], accessToken='')
        app.api.percent['token-work'] = 99

        report = app.tick(apply=True, now=NOW)

        self.assertEqual((report['target'], report['switched']), (None, False))
        self.assertEqual(report['errors']['personal@example.com'], 'login_empty')
        self.assertEqual(app.state.load('runtime')['reauthentication_required'], ['personal@example.com'])
        self.assertEqual(app.vault.active_writes, 0)

    def test_expired_other_login_is_renewed_while_the_active_login_is_empty(self):
        """비운 기본 로그인에는 다른 계정과 겹칠 토큰이 없으니, 만료된 다른 계정 저장 로그인을 갱신해 그 계정으로 넘긴다."""
        app = self.app
        app.vault.active['claudeAiOauth'] = dict(app.vault.active['claudeAiOauth'], accessToken='')
        saved = app.vault.read('work@example.com')
        saved['oauth']['expiresAt'] = (NOW - 1) * 1000
        app.vault.write('work@example.com', saved)

        report = app.tick(apply=True, now=NOW)

        self.assertEqual((app.api.refreshes, report['switched']), (1, True))
        self.assertEqual(app.vault.active['claudeAiOauth']['refreshToken'], 'rotated-refresh-token')

    def test_interrupted_replacement_of_an_emptied_login_is_recovered(self):
        """비운 로그인을 바꾸다 프로세스가 죽어도 다음 실행이 교체를 마무리한다."""
        app = self.app
        app.vault.active['claudeAiOauth'] = dict(app.vault.active['claudeAiOauth'], accessToken='')
        app.vault.crash_after_write = True
        with self.assertRaises(KeyboardInterrupt):
            app.tick(apply=True, now=NOW)

        app.recover()

        self.assertEqual(app.live.read()[1]['emailAddress'], 'work@example.com')
        self.assertIsNone(app.vault.read('__transaction__'))

    def test_transient_refresh_conflict_is_not_reported_as_a_login_problem(self):
        """Claude Code가 활성 토큰을 갱신해 둔 채 확인을 못 하면 비활성 계정 갱신은 다음 주기로 미룰 뿐, 재로그인이 필요한 오류로 남기지 않는다."""
        from api import ApiError
        app = self.app
        app.vault.active['claudeAiOauth'] = dict(app.vault.active['claudeAiOauth'], accessToken='token-native')
        profile = app.api.profile

        def offline_for_the_native_token(oauth):
            if oauth['accessToken'] == 'token-native':
                raise ApiError('profile')
            return profile(oauth)

        app.api.profile = offline_for_the_native_token
        saved = app.vault.read('work@example.com')
        saved['oauth']['expiresAt'] = (NOW - 1) * 1000
        app.vault.write('work@example.com', saved)

        report = app.tick(apply=True, now=NOW)

        self.assertEqual(report['errors'], {'personal@example.com': 'metadata_unavailable',
                                            'work@example.com': 'inactive_token_needs_refresh'})
        self.assertEqual(app.api.refreshes, 0)

    def test_limits_this_code_does_not_know_are_named_in_runtime(self):
        """사용량 응답에 처음 보는 한도가 있으면 계정별로 그 이름을 runtime.json에 남긴다."""
        from switchcore.quota import Usage, Window
        app = self.app
        usage = app.api.usage

        def with_new_limit(oauth, now):
            reading = usage(oauth, now)
            if oauth['accessToken'] == 'token-work':
                return Usage(reading.checked_at, (*reading.windows, Window('monthly_scoped:{}', 10, None)))
            return reading

        app.api.usage = with_new_limit

        app.tick(apply=True, now=NOW)

        self.assertEqual(app.state.load('runtime')['unrecognized_quota_windows'],
                         {'work@example.com': ['monthly_scoped:{}']})

    def test_swap_holds_claude_storage_write_lock_from_read_to_write(self):
        """계정 교체는 Claude Code 2.1.333의 저장소 쓰기 잠금(.storage-write.lock)을 로그인을 읽을 때부터 쓸 때까지 잡아, 같은 순간의 MCP 인증 저장과 덮어쓰지 않는다."""
        app = self.app
        lock = Path(app.live.home) / '.storage-write.lock'
        held = []
        write_active = app.vault.write_active

        def record(value):
            held.append(lock.is_dir())
            write_active(value)

        app.vault.write_active = record

        self.assertTrue(app.tick(apply=True, now=NOW)['switched'])
        self.assertEqual(held, [True])
        self.assertFalse(lock.exists())

    def test_swap_waits_for_claude_storage_write(self):
        """Claude Code가 저장소 쓰기 잠금을 쥐고 있으면 교체하지 않고 다음 주기에 다시 시도한다."""
        from storage import RetryLater
        app = self.app
        (Path(app.live.home) / '.storage-write.lock').mkdir()

        with patch('storage.time.sleep'), patch('storage.time.monotonic', side_effect=range(100)):
            with self.assertRaisesRegex(RetryLater, 'storage-write'):
                app.tick(apply=True, now=NOW)

        self.assertEqual(app.vault.active_writes, 0)

    def test_blocked_active_account_switches_to_the_other_one_past_the_threshold(self):
        """두 계정이 모두 기준 이상이어도 지금 계정이 100%로 막혔고 다른 계정은 막히지 않았으면 실제로 그 계정으로 바꾼다."""
        app = self.app
        app.api.percent.update({'token-personal': 100, 'token-work': 96})

        report = app.tick(apply=True, now=NOW)

        self.assertEqual((report['target'], report['reason'], report['switched']),
                         ('work@example.com', 'active_blocked', True))
        self.assertEqual(app.live.read()[1]['emailAddress'], 'work@example.com')

    def test_login_nearing_its_absolute_expiry_is_announced(self):
        """저장 로그인의 refresh token 절대 만료(refreshTokenExpiresAt)가 사흘 안이면 runtime.json에 미리 알리고, 값이 없으면 알리지 않는다."""
        app = self.app
        app.api.percent['token-personal'] = 20
        saved = app.vault.read('work@example.com')
        saved['oauth']['refreshTokenExpiresAt'] = (NOW + 86400) * 1000
        app.vault.write('work@example.com', saved)

        app.tick(apply=True, now=NOW)
        first = app.state.load('runtime')['login_expires_soon']
        app.tick(apply=True, now=NOW + 60)

        self.assertEqual(first, {'work@example.com': NOW + 86400})
        self.assertEqual(app.state.load('runtime')['login_expires_soon'], {'work@example.com': NOW + 86400})

    def test_unchanged_verified_login_is_read_once_per_poll(self):
        """신원이 확인된 지금 로그인이 그대로면 주기마다 로그인 항목을 한 번만 읽고 보관본을 다시 쓰지 않는다."""
        app = self.app
        app.api.percent['token-personal'] = 20
        app.tick(apply=True, now=NOW)
        read_active, write = app.vault.read_active, app.vault.write
        app.vault.read_active = Mock(side_effect=read_active)
        app.vault.write = Mock(side_effect=write)

        app.tick(apply=True, now=NOW + 60)

        self.assertEqual(app.vault.read_active.call_count, 1)
        app.vault.write.assert_not_called()

    def test_poll_parses_claude_config_and_compares_the_saved_login_after_releasing_claude_locks(self):
        """주기의 첫 읽기는 Claude 잠금 안에서 로그인 항목과 ~/.claude.json 바이트만 읽고, ~/.claude.json 해석과 보관본 비교는 잠금을 놓은 뒤 한다."""
        app = self.app
        app.api.percent['token-personal'] = 20
        app.tick(apply=True, now=NOW)
        config = read_json(app.live.config)
        write_json(app.live.config, dict(config, numStartups=7))
        lock = app.live.home / '.oauth_refresh.lock'
        held = []
        loads, read = json.loads, app.vault.read

        def parse(raw, *args, **kwargs):
            if isinstance(raw, bytes) and b'"oauthAccount"' in raw:
                held.append(('parse', lock.exists()))
            return loads(raw, *args, **kwargs)

        def read_saved(name):
            if name == 'personal@example.com':
                held.append(('saved login', lock.exists()))
            return read(name)

        app.vault.read = read_saved
        with patch('storage.json.loads', side_effect=parse):
            app.tick(apply=True, now=NOW + 60)

        self.assertEqual(held, [('parse', False), ('saved login', False)])

    def test_verified_login_that_differs_from_its_saved_copy_is_saved_under_claude_locks(self):
        """신원이 확인된 로그인이 보관본과 다르면(토큰은 같고 만료 시각만 바뀜) Claude 잠금을 다시 잡고 그 안에서 같은 로그인인지 본 뒤 보관본을 바꾼다."""
        app = self.app
        app.api.percent['token-personal'] = 20
        app.tick(apply=True, now=NOW)
        renewed = dict(app.vault.active['claudeAiOauth'], expiresAt=(NOW + 9 * 3600) * 1000)
        app.vault.active['claudeAiOauth'] = renewed
        lock = app.live.home / '.oauth_refresh.lock'
        held, write = [], app.vault.write
        app.vault.write = lambda name, value: (held.append(lock.exists()), write(name, value))

        app.tick(apply=True, now=NOW + 60)

        self.assertEqual(held, [True])
        self.assertEqual(app.vault.read('personal@example.com')['oauth'], renewed)

    def test_unchanged_claude_config_is_not_parsed_again(self):
        """~/.claude.json 바이트가 지난 읽기와 같으면 다시 파싱하지 않는다(291KB, 잠금 안에서 읽는다)."""
        app = self.app
        app.live.read()

        with patch('storage.json.loads', side_effect=AssertionError('parsed again')):
            _, account = app.live.read()

        self.assertEqual(account['emailAddress'], 'personal@example.com')

    def test_runtime_records_each_decision_without_a_second_report_file(self):
        """주기의 결정 이유와 교체 여부는 runtime.json에만 남기고, 같은 내용을 담던 last_report.json은 쓰지 않는다."""
        app = self.app
        first = app.tick(apply=True, now=NOW)
        app.api.percent['token-personal'] = 0
        app.state.save('usage_request', {'requested_at': NOW + 1})

        second = app.tick(apply=True, now=NOW + 1)

        runtime = app.state.load('runtime')
        self.assertEqual((first['reason'], first['switched']), ('fallback_available', True))
        self.assertEqual((runtime['reason'], runtime['switched']), (second['reason'], False))
        self.assertEqual(second['reason'], 'waiting_for_credential_cache')
        self.assertFalse((app.state.root / 'last_report.json').exists())

    def test_switching_tick_marks_runtime_as_switched(self):
        """계정을 바꾼 주기는 runtime.json에 바꿨다고 남긴다."""
        report = self.app.tick(apply=True, now=NOW)

        runtime = self.app.state.load('runtime')
        self.assertEqual((runtime['reason'], runtime['switched'], runtime['active']),
                         (report['reason'], True, 'work@example.com'))

    def test_dark_wake_defers_the_inactive_token_refresh(self):
        """다크 웨이크에서는 갱신 요청이 응답 전에 끊겨 재로그인이 필요해질 수 있어, 만료된 비활성 계정 토큰을 완전히 깬 뒤에 갱신한다."""
        app = self.app
        app.api.percent['token-personal'] = 10
        saved = app.vault.read('work@example.com')
        saved['oauth']['expiresAt'] = (NOW - 1) * 1000
        app.vault.write('work@example.com', saved)
        app.awake = lambda: False

        report = app.tick(apply=True, now=NOW)

        self.assertEqual(app.api.refreshes, 0)
        self.assertEqual(report['errors']['work@example.com'], 'inactive_token_needs_refresh')
        self.assertNotIn('rotation_pending', app.vault.read('work@example.com'))
        app.awake = lambda: True
        app.tick(apply=True, now=NOW + 60)
        self.assertEqual(app.api.refreshes, 1)

    def test_dark_wake_defers_the_switch_until_a_full_wake(self):
        """다크 웨이크에서는 넘길 계정이 있어도 바꾸지 않고, 완전히 깬 뒤 다음 주기에 바꾼다."""
        app = self.app
        app.awake = lambda: False

        report = app.tick(apply=True, now=NOW)

        self.assertEqual((report['target'], report['reason'], report['switched']),
                         ('work@example.com', 'waiting_for_full_wake', False))
        self.assertEqual(app.vault.active_writes, 0)
        app.awake = lambda: True
        self.assertTrue(app.tick(apply=True, now=NOW + 60)['switched'])

    def test_profile_backoff_survives_the_next_tick(self):
        from api import ApiError
        self.app.api.profile = Mock(side_effect=ApiError('profile', 429, 1800))
        self.app.tick(apply=True, now=NOW)
        report = self.app.tick(apply=True, now=NOW + 60)
        self.assertEqual(report['reason'], 'active_authentication_unverified')
        for email in self.app.accounts:
            self.assertAlmostEqual(self.app.state.load('api_backoff')[email]['profile'], NOW + 1800, delta=1)
        self.assertEqual(self.app.api.profile.call_count, 2)
        self.assertEqual(self.app.vault.active_writes, 0)

    def test_dry_run_does_not_write_live_credentials(self):
        """사전 확인은 전환을 제안해도 현재 인증을 변경하지 않는다."""
        # given
        app = self.app
        # when
        report = app.tick(now=NOW)
        # then
        self.assertEqual(report['target'], 'work@example.com')
        self.assertEqual(app.vault.active_writes, 0)

    def test_external_login_replaces_the_recorded_active_account(self):
        """다른 프로그램이 회사 계정으로 로그인하면 다음 주기에 실제 계정을 기록한다."""
        app = self.app
        app.state.save('runtime', {'active': 'personal@example.com'})
        external = app.vault.read('work@example.com')
        app.vault.active['claudeAiOauth'] = external['oauth']
        app.live.write_account(external['account'])

        report = app.tick(apply=True, now=NOW)

        self.assertEqual(report['active'], 'work@example.com')
        self.assertFalse(report['switched'])
        self.assertEqual(app.state.load('runtime')['active'], 'work@example.com')
        self.assertEqual(app.vault.active_writes, 0)

    def test_strict_priority_stays_on_the_active_account_when_both_are_at_the_threshold(self):
        """strict-priority 규칙에서 두 계정이 모두 기준 이상이면 지금 쓰는 fallback 계정에 머물고 교체를 시도하지 않는다."""
        # given
        app = self.app
        app.policy = StrictPriorityPolicy(app.config['threshold'], app.config['poll_seconds'])
        external = app.vault.read('work@example.com')
        app.vault.active['claudeAiOauth'] = external['oauth']
        app.live.write_account(external['account'])
        app.api.percent.update({'token-personal': 96, 'token-work': 97})
        # when
        report = app.tick(apply=True, now=NOW)
        # then
        self.assertEqual((report['active'], report['target'], report['switched']),
                         ('work@example.com', 'work@example.com', False))
        self.assertEqual(app.vault.active_writes, 0)

    def test_switch_reuses_the_verified_target_usage_without_duplicate_api_calls(self):
        app = self.app
        app.api.usage = Mock(wraps=app.api.usage)
        app.tick(apply=True, now=NOW)
        self.assertEqual(app.api.usage.call_count, 2)

    def test_changed_target_token_rejects_the_previous_usage_reading(self):
        app = self.app
        original = app.api.usage

        def change_after_read(oauth, now):
            reading = original(oauth, now)
            if oauth['accessToken'] == 'token-work':
                updated = app.vault.read('work@example.com')
                updated['oauth']['accessToken'] = 'token-work-newer'
                app.vault.write('work@example.com', updated)
            return reading

        app.api.usage = change_after_read
        with self.assertRaises(SwitcherError):
            app.tick(apply=True, now=NOW)
        self.assertEqual(app.vault.active_writes, 0)

    def test_verified_token_identity_is_cached_until_token_or_account_changes(self):
        app = self.app
        app.api.profile = Mock(wraps=app.api.profile)
        b = app.vault.read('personal@example.com')
        app.verify_identity(b)
        app.verify_identity(b)
        self.assertEqual(app.api.profile.call_count, 1)
        b['oauth']['accessToken'] += '-renewed'
        app.verify_identity(b)
        self.assertEqual(app.api.profile.call_count, 2)

    def test_identity_cache_retains_only_the_latest_token_per_account(self):
        """토큰이 여러 번 갱신돼도 계정당 최신 identity 하나만 보유하고 이전 토큰은 다시 검증한다."""
        app = self.app
        app.api.profile = Mock(wraps=app.api.profile)
        bundle = app.vault.read('personal@example.com')
        original = bundle['oauth']['accessToken']
        for version in range(100):
            bundle['oauth']['accessToken'] = original + '-' + str(version)
            app.verify_identity(bundle)

        self.assertEqual(len(app._verified_identities), 1)
        bundle['oauth']['accessToken'] = original + '-0'
        app.verify_identity(bundle)
        self.assertEqual(app.api.profile.call_count, 101)

    def test_switch_preserves_mcp_credentials(self):
        """전환 시 계정 OAuth만 바꾸고 MCP 인증은 유지한다."""
        # given
        app = self.app
        # when
        report = app.tick(apply=True, now=NOW)
        # then
        self.assertTrue(report['switched'])
        self.assertEqual(app.vault.active['mcpOAuth'], {'keep': 'independent-connector-secret'})

    def test_switch_preserves_unrelated_global_config(self):
        """계정 메타데이터를 교체해도 기존 MCP 설정은 유지한다."""
        # given
        app = self.app
        # when
        app.tick(apply=True, now=NOW)
        # then
        self.assertEqual(read_json(app.live.config)['mcpServers'],
                         {'existing': {'command': 'keep-me'}})

    def test_switch_approves_account_moves_both_ways(self):
        """계정을 바꾸면 두 계정 사이 양쪽 이동을 Claude Code가 다시 묻지 않게 기록하고, 다른 이동 기록은 둔다."""
        # given
        app = self.app
        config = read_json(app.live.config)
        config['approvedAccountMoves'] = {'login:other:>login:another:': True,
                                          'login:uuid-work@example.com:>login:uuid-personal@example.com:': True}
        write_json(app.live.config, config)
        # when
        app.tick(apply=True, now=NOW)
        # then
        self.assertEqual(read_json(app.live.config)['approvedAccountMoves'], {
            'login:other:>login:another:': True,
            'login:uuid-work@example.com:>login:uuid-personal@example.com:': True,
            'login:uuid-personal@example.com:>login:uuid-work@example.com:': True})

    def test_switch_saves_latest_outgoing_token(self):
        """처음 등록한 값이 아닌 현재 Claude가 갱신한 토큰을 보관한다."""
        # given
        app = self.app
        app.vault.active['claudeAiOauth']['refreshToken'] = 'latest-native-refresh'
        # when
        app.tick(apply=True, now=NOW)
        # then
        self.assertEqual(app.vault.read('personal@example.com')['oauth']['refreshToken'],
                         'latest-native-refresh')

    def test_disk_failure_restores_original_login(self):
        """인증 교체 뒤 설정 저장이 실패하면 원래 계정으로 복구한다."""
        # given
        app = self.app
        app.live.fail_next_config_write = True
        # when & then
        with self.assertRaises(SwitcherError):
            app.tick(apply=True, now=NOW)
        self.assertEqual(app.vault.active['claudeAiOauth']['accessToken'], 'token-personal')
        self.assertEqual(read_json(app.live.config)['oauthAccount']['emailAddress'],
                         'personal@example.com')
        self.assertNotIn('approvedAccountMoves', read_json(app.live.config))

    def test_process_death_is_recovered_from_keychain_journal(self):
        """프로세스가 인증 쓰기 직후 죽어도 다음 실행이 전환을 마무리한다."""
        # given
        app = self.app
        app.vault.crash_after_write = True
        # when
        with self.assertRaises(KeyboardInterrupt):
            app.tick(apply=True, now=NOW)
        app.recover()
        # then
        self.assertEqual(read_json(app.live.config)['oauthAccount']['emailAddress'],
                         'work@example.com')
        self.assertIsNone(app.vault.read('__transaction__'))
        self.assertEqual(app.state.load('runtime')['active'], 'work@example.com')
        self.assertEqual(set(read_json(app.live.config)['approvedAccountMoves']), {
            'login:uuid-personal@example.com:>login:uuid-work@example.com:',
            'login:uuid-work@example.com:>login:uuid-personal@example.com:'})

    def test_recovery_does_not_overwrite_a_newer_login(self):
        """중단 이후 다른 로그인이 생겼으면 오래된 복구 기록으로 덮어쓰지 않는다."""
        # given
        app = self.app
        app.vault.crash_after_write = True
        with self.assertRaises(KeyboardInterrupt):
            app.tick(apply=True, now=NOW)
        app.vault.active['claudeAiOauth']['accessToken'] = 'new-external-login'
        app.api.profile_overrides['new-external-login'] = {
            'email': 'other@example.com', 'uuid': 'uuid-other@example.com'}
        # when & then
        with self.assertRaises(SwitcherError):
            app.recover()
        self.assertEqual(app.vault.active['claudeAiOauth']['accessToken'], 'new-external-login')

    def test_recovery_keeps_the_targets_renewed_token_after_an_interrupted_swap(self):
        """교체 직후 중단되어도 대상 계정이 갱신한 최신 인증으로 전환을 마무리한다."""
        app = self.app
        app.vault.crash_after_write = True
        with self.assertRaises(KeyboardInterrupt):
            app.tick(apply=True, now=NOW)
        renewed = app.api.refresh(app.vault.active['claudeAiOauth'], NOW + 1)
        app.vault.active['claudeAiOauth'] = renewed

        app.recover()

        self.assertEqual(app.live.read()[1]['emailAddress'], 'work@example.com')
        self.assertEqual(app.vault.read('work@example.com')['oauth'], renewed)
        self.assertEqual(app.vault.active['claudeAiOauth'], renewed)
        self.assertEqual(app.state.load('session_refresh')['since'], NOW)
        self.assertIsNone(app.vault.read('__transaction__'))

    def test_recovery_rechecks_login_after_network_verification(self):
        """복구 소유자 확인 중 다시 바뀐 인증에는 이전 결과를 적용하지 않는다."""
        app = self.app
        app.vault.crash_after_write = True
        with self.assertRaises(KeyboardInterrupt):
            app.tick(apply=True, now=NOW)
        app.vault.active['claudeAiOauth'] = app.api.refresh(app.vault.active['claudeAiOauth'], NOW)
        profile = app.api.profile

        def replace(oauth):
            app.vault.active['claudeAiOauth']['refreshToken'] = 'newer-generation'
            return profile(oauth)

        app.api.profile = replace
        with self.assertRaises(SwitcherError):
            app.recover()
        self.assertEqual(app.live.read()[1]['emailAddress'], 'personal@example.com')
        self.assertIsNotNone(app.vault.read('__transaction__'))

    def test_target_ownership_mismatch_prevents_switch(self):
        """저장된 인증의 실제 소유자가 다르면 교체하지 않는다."""
        # given
        app = self.app
        app.api.profile_overrides['token-work'] = {
            'email': 'other@example.com', 'uuid': 'other'}

        report = app.tick(apply=True, now=NOW)

        self.assertEqual((report['switched'], report['errors']['work@example.com']),
                         (False, 'authentication_needs_attention'))
        self.assertEqual(app.vault.active_writes, 0)

    def test_native_refresh_during_preflight_prevents_overwrite(self):
        """사용량 조회 중 Claude가 새 토큰을 쓰면 이전 값으로 덮어쓰지 않는다."""
        # given
        app = self.app
        def renewed_login():
            app.vault.active['claudeAiOauth']['accessToken'] = 'new-native-generation'
        app.api.before_usage = renewed_login
        # when & then
        with self.assertRaises(SwitcherError):
            app.tick(apply=True, now=NOW)
        self.assertEqual(app.vault.active['claudeAiOauth']['accessToken'],
                         'new-native-generation')
        self.assertEqual(app.vault.active_writes, 0)

    def test_expired_inactive_successor_survives_usage_failure(self):
        """토큰 갱신 뒤 사용량 조회가 실패해도 갱신된 인증을 잃지 않는다."""
        # given
        app = self.app
        saved = app.vault.read('work@example.com')
        saved['oauth']['expiresAt'] = (NOW - 1) * 1000
        app.vault.write('work@example.com', saved)
        app.api.failed_tokens.add('token-work-new')
        # when
        report = app.tick(apply=True, now=NOW)
        # then
        self.assertFalse(report['switched'])
        self.assertEqual(app.vault.read('work@example.com')['oauth']['refreshToken'],
                         'rotated-refresh-token')

    def test_unenrolled_account_blocks_activation(self):
        """두 계정을 등록하기 전에는 자동 교체를 허용하지 않는다."""
        # given
        app = self.app
        app.state.save('roster', {})
        # when & then
        with self.assertRaises(SwitcherError):
            app.tick(apply=True, now=NOW)
        self.assertEqual(app.vault.active_writes, 0)

    def test_keychain_secrets_never_reach_state_files(self):
        """사용량과 복귀 시각 파일에 토큰이나 MCP 비밀 값이 남지 않는다."""
        # given
        app = self.app
        # when
        app.tick(apply=True, now=NOW)
        contents = ''.join(p.read_text() for p in app.state.root.glob('*.json'))
        # then
        self.assertNotIn('token-personal', contents)
        self.assertNotIn('token-work', contents)
        self.assertNotIn('independent-connector-secret', contents)

    def test_primary_returns_after_settling(self):
        """캐시 안정화 뒤 개인 계정이 회복되면 회사 잔량과 무관하게 복귀한다."""
        # given
        app = self.app
        app.tick(apply=True, now=NOW)
        app.api.percent['token-personal'] = 0
        # when
        report = app.tick(apply=True, now=NOW + 601)
        # then
        self.assertTrue(report['switched'])
        self.assertEqual(read_json(app.live.config)['oauthAccount']['emailAddress'],
                         'personal@example.com')

    def test_does_not_switch_again_during_cache_settling(self):
        """직전 계정의 캐시가 남아 있는 동안 재전환하지 않는다."""
        # given
        app = self.app
        app.tick(apply=True, now=NOW)
        app.api.percent['token-personal'] = 0
        app.state.save('usage_request', {'requested_at': NOW + 1})
        # when
        report = app.tick(apply=True, now=NOW + 1)
        # then
        self.assertFalse(report['switched'])
        self.assertEqual(report['reason'], 'waiting_for_credential_cache')

    def test_reset_timestamp_controls_next_wakeup(self):
        """평소 점검 주기보다 초기화 시각이 빠르면 그 직후에 깨어난다."""
        # given
        app = self.app
        app.state.save('runtime', {'usage': {'personal@example.com': {
            'windows': [{'resets_at': NOW + 10}]}}})
        # when
        delay = app.next_delay(NOW)
        # then
        self.assertEqual(delay, 12)

    def test_unreadable_account_past_its_reset_is_retried_soon_only_once(self):
        """읽지 못하는 계정의 마지막 사용량에 지난 초기화가 있으면, 그 초기화 뒤 한 번 읽어 본 다음에는 정상 간격으로 돌아간다."""
        app = self.app
        later = NOW + 86400
        for sampled_at, expected in ((NOW - 100, 60), (NOW, 540)):
            with self.subTest(sampled_at=sampled_at):
                app.state.save('runtime', {
                    'active': 'work@example.com', 'sampled_at': sampled_at,
                    'errors': {'personal@example.com': 'http_400'},
                    'usage': {'work@example.com': {'checked_at': sampled_at,
                                                   'windows': [{'percent': 20, 'resets_at': later}]},
                              'personal@example.com': {'checked_at': NOW - 7 * 3600, 'stale': True,
                                                       'windows': [{'percent': 90, 'resets_at': NOW - 10}]}}})

                delay = app.next_delay(NOW)

                self.assertEqual(delay, expected)

    def test_poll_interval_uses_the_active_account_usage(self):
        """다음 조회 시각은 지금 쓰는 계정의 사용률로 정한다. 쓰지 않는 계정이 기준에 가까워도 앞당기지 않는다."""
        # given
        app = self.app
        later = NOW + 86400
        app.state.save('runtime', {'active': 'personal@example.com', 'usage': {
            'personal@example.com': {'windows': [{'percent': 20, 'resets_at': later}]},
            'work@example.com': {'windows': [{'percent': 88, 'resets_at': later}]}}})
        # when
        delay = app.next_delay(NOW)
        # then
        self.assertEqual(delay, 540)

    def test_inactive_account_is_read_only_when_due(self):
        """쉬는 계정은 결정에 필요하지 않으면 마지막 조회를 쓰고, 그 조회가 540초 넘었거나 초기화가 지났거나 대시보드가 지금 확인을 요청했을 때 다시 읽는다."""
        app = self.app
        app.api.percent['token-personal'] = 20
        app.api.usage = Mock(wraps=app.api.usage)
        app.tick(apply=True, now=NOW)

        def read_tokens(at):
            app.api.usage.reset_mock()
            app.tick(apply=True, now=at)
            return sorted(call.args[0]['accessToken'] for call in app.api.usage.call_args_list)

        self.assertEqual(read_tokens(NOW + 60), ['token-personal'])
        self.assertEqual(app.state.load('runtime')['usage']['work@example.com']['checked_at'], NOW)
        self.assertEqual(read_tokens(NOW + 541), ['token-personal', 'token-work'])
        app.state.save('usage_request', {'requested_at': NOW + 600})
        self.assertEqual(read_tokens(NOW + 601), ['token-personal', 'token-work'])

    def test_failed_fresh_read_never_switches_on_the_last_reading(self):
        """넘어갈 수 있어 새로 읽은 쉬는 계정 조회가 실패하면, 90초 안의 지난 조회가 있어도 그 값으로 바꾸지 않는다."""
        app = self.app
        app.api.percent['token-personal'] = 20
        app.tick(apply=True, now=NOW)
        app.api.percent['token-personal'] = 95
        app.api.usage = rate_limited(app.api.usage, {'token-work'}, 30)

        report = app.tick(apply=True, now=NOW + 60)

        self.assertEqual((report['target'], report['switched'], report['errors']),
                         (None, False, {'work@example.com': 'http_429'}))

    def test_inactive_account_is_read_again_once_its_window_resets(self):
        """쉬는 계정의 마지막 조회에 있던 창이 초기화되면 540초 전이라도 다시 읽는다."""
        from switchcore.quota import Usage, Window
        app = self.app
        app.api.usage = Mock(side_effect=lambda oauth, now: Usage(now, (Window('five_hour', 20, now + 100),
                                                                        Window('seven_day', 10, now + 86400))))
        app.tick(apply=True, now=NOW)
        app.api.usage.reset_mock()

        app.tick(apply=True, now=NOW + 101)

        self.assertEqual(app.api.usage.call_count, 2)

    def test_inactive_account_is_read_when_the_rule_may_move_to_it(self):
        """지금 계정이 기준에 닿아 쉬는 계정으로 넘어갈 수 있으면 그 주기에 쉬는 계정을 새로 읽어 바로 넘긴다."""
        app = self.app
        app.api.percent['token-personal'] = 20
        app.tick(apply=True, now=NOW)
        app.api.percent['token-personal'] = 95

        report = app.tick(apply=True, now=NOW + 60)

        self.assertEqual((report['target'], report['switched']), ('work@example.com', True))
        self.assertEqual(app.state.load('runtime')['usage']['work@example.com']['checked_at'], NOW + 60)

    def test_polls_wait_the_longest_interval_while_no_switch_can_happen(self):
        """계정 고정 중이거나, 다른 계정이 막혔거나 재로그인이 필요해 넘길 곳이 없으면 가장 긴 간격으로 조회한다."""
        def pinned(app):
            app.state.save('preference', {'preferred': 'personal@example.com', 'requested_at': NOW})

        def other_blocked(app):
            app.api.percent['token-work'] = 100

        def other_needs_login(app):
            saved = app.vault.read('work@example.com')
            saved['rotation_pending'] = hashlib.sha256(saved['oauth']['refreshToken'].encode()).hexdigest()
            app.vault.write('work@example.com', saved)

        for case in (pinned, other_blocked, other_needs_login):
            with self.subTest(case=case.__name__), tempfile.TemporaryDirectory() as folder:
                app = make_app(folder)
                app.api.percent['token-personal'] = 97
                case(app)

                app.tick(apply=True, now=NOW)

                self.assertEqual(app.next_delay(NOW), 540)

    def test_accounts_past_the_threshold_keep_short_polls_while_one_could_take_over(self):
        """두 계정이 기준 이상이어도 다른 계정이 막히지 않았으면 지금 계정이 막히는 때를 잡도록 짧은 간격을 유지한다."""
        app = self.app
        app.api.percent.update({'token-personal': 97, 'token-work': 96})

        app.tick(apply=True, now=NOW)

        self.assertEqual(app.next_delay(NOW), 60)

    def test_error_codes_tell_a_self_imposed_wait_and_a_changed_response_apart(self):
        """스스로 기다린 조회는 backoff_wait, 읽을 수 없는 응답 형식은 schema_changed로 남겨 서버 429와 연결 실패와 구분한다."""
        from api import SchemaChanged
        app = self.app
        app.state.save('api_backoff', {'work@example.com': {'usage': NOW + 30}})
        usage = app.api.usage

        def changed_shape(oauth, now):
            if oauth['accessToken'] == 'token-personal':
                raise SchemaChanged('usage schema')
            return usage(oauth, now)

        app.api.usage = changed_shape

        report = app.tick(apply=True, now=NOW)

        self.assertEqual(report['errors'], {'personal@example.com': 'schema_changed',
                                            'work@example.com': 'backoff_wait'})

    def test_clock_set_back_does_not_stretch_a_rate_limit_wait(self):
        """시계를 되돌려도 저장한 조회 제한 기한은 받은 Retry-After보다 길게 기다리지 않는다."""
        app = self.app
        usage = app.api.usage
        app.api.usage = rate_limited(usage, {'token-personal', 'token-work'}, 30)
        app.tick(apply=True, now=NOW)
        app.api.usage = usage

        report = app.tick(apply=True, now=NOW - 7200)

        self.assertEqual(report['errors'], {})
        self.assertLessEqual(app.next_delay(NOW - 7200), 540)

    def test_clock_set_back_does_not_stretch_the_credential_cache_wait(self):
        """시계를 되돌려도 교체 뒤 인증 캐시 대기(settle)는 설정한 45초보다 길게 이어지지 않는다."""
        app = self.app
        app.tick(apply=True, now=NOW)
        app.api.percent['token-personal'] = 0
        app.state.save('usage_request', {'requested_at': NOW + 1})

        report = app.tick(apply=True, now=NOW - 3600)

        self.assertEqual((report['target'], report['switched']), ('personal@example.com', True))

    def test_one_rate_limited_account_does_not_pull_the_next_poll_forward(self):
        """한 계정만 조회 제한(Retry-After)을 받아도 백그라운드 조회는 정상 간격보다 앞당기지 않는다."""
        app = self.app
        app.api.percent['token-personal'] = 20
        app.api.usage = rate_limited(app.api.usage, {'token-work'}, 30)

        app.tick(apply=True, now=NOW)

        self.assertEqual(app.next_delay(NOW), 540)

    def test_dashboard_request_is_retried_right_after_the_rate_limit(self):
        """처리하지 못한 대시보드 즉시 요청은 정상 간격이 아니라 조회 제한 기한 직후 다시 시도한다."""
        app = self.app
        app.api.percent['token-personal'] = 20
        app.state.save('preference', {'preferred': 'work@example.com', 'requested_at': NOW, 'immediate': True})
        app.api.usage = rate_limited(app.api.usage, {'token-personal', 'token-work'}, 30)

        # The spacing after repeated 429s (P-001) is tested on its own; here only Retry-After sets the wait.
        with patch.object(type(app), 'rate_limit_spacing', return_value=0):
            report = app.tick(apply=True, now=NOW)

        self.assertEqual(report['reason'], 'pinned_account_unverified')
        self.assertAlmostEqual(app.next_delay(NOW), 30, delta=1)

    def test_metadata_rate_limit_is_backed_off(self):
        """조회 서버의 제한 응답은 계정 한도 소진으로 오해하지 않는다."""
        # given
        app = self.app
        app.api.failed_tokens.update(('token-personal', 'token-work'))
        # when
        report = app.tick(apply=True, now=NOW)
        # then
        self.assertFalse(report['switched'])
        self.assertGreaterEqual(app.next_delay(NOW), 300)


class AccountMovesTests(unittest.TestCase):
    def test_key_names_each_account_with_its_organization(self):
        """이동 기록의 키는 Claude Code처럼 계정마다 `login:계정:조직`이고, 조직이 없으면 빈 칸이다."""
        # given
        first = {'accountUuid': 'account-a', 'organizationUuid': 'org-a'}
        second = {'accountUuid': 'account-b', 'organizationUuid': None}
        # when
        moves = account_moves(first, second)
        # then
        self.assertEqual(moves, {'login:account-a:org-a>login:account-b:': True,
                                 'login:account-b:>login:account-a:org-a': True})


if __name__ == '__main__':
    unittest.main()
