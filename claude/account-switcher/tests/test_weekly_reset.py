import json
from pathlib import Path
import tempfile
import unittest

from helpers import NOW, make_app
from storage import write_json
from switchcore.quota import Usage, Window


# The scope the usage API's limits list gives the Fable-only weekly limit (runtime.json, 2026-12-07).
FABLE = json.dumps({'model': {'display_name': 'Fable', 'id': None}, 'surface': None}, sort_keys=True)


class WeeklyResetTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        app = make_app(folder.name)
        self.app = type(app)(dict(app.config, policy='earliest-reset'), app.state, app.live, app.vault, app.api)
        self.personal, self.work = self.app.accounts
        self.readings = {
            'token-personal': [Window('five_hour', 2, NOW + 500), Window('seven_day', 39, NOW + 8000)],
            'token-work': [Window('seven_day', 53, NOW + 4000)],
        }
        self.app.api.usage = lambda oauth, now: Usage(now, tuple(self.readings[oauth['accessToken']]))

    def test_the_earlier_week_is_used_up_to_the_threshold(self):
        """주간 한도가 먼저 초기화되는 회사 계정을, 5시간 한도가 있는 개인 계정에 여유가 있어도 기준까지 쓴다."""
        for work, short, target in [(53, 2, self.work), (94.9, 40, self.work), (95, 40, self.personal),
                                    (95, 95, None)]:
            with self.subTest(work=work, short=short):
                self.readings['token-work'][0] = Window('seven_day', work, NOW + 4000)
                self.readings['token-personal'][0] = Window('five_hour', short, NOW + 500)
                self.assertEqual(self.app.tick(now=NOW)['target'], target)

    def test_order_changes_after_the_weekly_reset_and_model_limit_still_binds(self):
        self.readings['token-work'] = [Window('seven_day', 0, NOW + 12000)]
        self.assertEqual(self.app.tick(now=NOW)['target'], self.personal)
        self.readings['token-personal'].append(Window('model', 95, NOW + 20000))
        self.assertEqual(self.app.tick(now=NOW)['target'], self.work)

    def test_model_only_limit_binds_only_for_the_default_model(self):
        """개인 계정의 Fable 전용 주간 한도가 100%여도 기본 모델이 Opus면 주간 한도가 먼저 초기화되는 개인 계정을 쓴다.
        기본 모델이 Fable이거나 정해지지 않았으면 회사 계정으로 넘긴다(12-06 20:00부터 Opus 세션까지 회사로 옮긴 사례)."""
        self.readings['token-personal'] = [Window('five_hour', 0, NOW + 500),
                                           Window('seven_day', 86, NOW + 4000),
                                           Window(FABLE, 100, NOW + 4000)]
        self.readings['token-work'] = [Window('seven_day', 2, NOW + 8000), Window(FABLE, 0, NOW + 8000)]
        settings = Path(self.app.config['config_home']) / 'settings.json'
        for setting, target in [({'model': 'opus'}, self.personal), ({'model': 'fable'}, self.work),
                                ({}, self.work)]:
            with self.subTest(setting=setting):
                write_json(settings, setting)
                self.assertEqual(self.app.tick(now=NOW)['target'], target)

    def test_saved_reading_keeps_which_windows_bind(self):
        """판단에서 뺀 Fable 전용 한도도 runtime.json에 binding false로 남고, 다음 조회 간격은 판단에 넣는 한도로 정한다.
        주간 86%는 기준 95%까지 9%p라 120초다. Fable 100%까지 넣으면 60초이고, 10초 뒤 Fable 초기화에 맞춰 깨면 12초다."""
        self.readings['token-personal'] = [Window('five_hour', 0, NOW + 500),
                                           Window('seven_day', 86, NOW + 4000),
                                           Window(FABLE, 100, NOW + 10)]
        self.readings['token-work'] = [Window('seven_day', 2, NOW + 8000), Window(FABLE, 0, NOW + 8000)]
        write_json(Path(self.app.config['config_home']) / 'settings.json', {'model': 'opus'})

        self.app.tick(apply=True, now=NOW)

        windows = self.app.state.load('runtime')['usage'][self.personal]['windows']
        self.assertEqual([(w['name'], w['binding']) for w in windows],
                         [('five_hour', True), ('seven_day', True), (FABLE, False)])
        self.assertEqual(self.app.next_delay(NOW), 120)

    def test_unreadable_settings_end_the_cycle_without_a_decision(self):
        """settings.json을 JSON으로 읽지 못하면 기본 모델이 없다고 보지 않고 그 주기를 ValueError로 끝낸다. 서비스는
        이 오류를 받아 60초 뒤 다시 조회하므로, 한 주기만 판단이 바뀌어 계정이 오갔다가 돌아오는 일이 없다."""
        (Path(self.app.config['config_home']) / 'settings.json').write_text('{', encoding='utf-8')

        with self.assertRaises(ValueError):
            self.app.tick(apply=True, now=NOW)

    def use_up_limits(self):
        self.readings['token-personal'] = [Window('seven_day', 39, NOW + 8000)]
        self.app = type(self.app)(dict(self.app.config, threshold=100), self.app.state, self.app.live,
                                  self.app.vault, self.app.api)

    def reject(self, at, resets_at=NOW + 4000):
        self.app.state.save('limit_rejections', {'windows': [
            {'window': 'seven_day', 'resets_at': resets_at, 'at': at}]})
        self.app.state.save('usage_request', {'requested_at': at})

    def test_a_limit_error_moves_off_an_account_still_reported_below_100(self):
        """기준 100%에서 회사 주간 99%는 계속 쓰지만, 그 주간 한도의 오류가 기록되면 99%여도 개인 계정으로 넘기고 머문다."""
        self.use_up_limits()
        self.readings['token-work'][0] = Window('seven_day', 99, NOW + 4000.4)
        self.app.tick(apply=True, now=NOW)
        self.assertEqual(self.app.state.load('runtime')['active'], self.work)

        self.reject(NOW + 50)
        self.assertTrue(self.app.tick(apply=True, now=NOW + 60)['switched'])

        self.assertEqual(self.app.tick(apply=True, now=NOW + 700)['target'], self.personal)

    def test_full_five_hour_reading_only_switches_when_the_server_locks_it(self):
        self.use_up_limits()
        self.readings['token-work'].append(Window('five_hour', 100, NOW + 500))

        first = self.app.tick(apply=True, now=NOW)

        self.assertEqual((first['target'], first['switched']), (self.work, True))
        self.assertEqual(self.app.next_delay(NOW), 60)
        self.readings['token-work'][-1] = Window('five_hour', 100, NOW + 500, blocked=True)

        locked = self.app.tick(apply=True, now=NOW + 60)

        self.assertEqual((locked['target'], locked['switched']), (self.personal, True))

    def test_all_accounts_showing_100_keep_polling_until_they_are_locked(self):
        self.use_up_limits()
        self.readings['token-work'] = [Window('seven_day', 100, NOW + 4000)]
        self.readings['token-personal'] = [Window('seven_day', 100, NOW + 8000)]

        self.app.tick(apply=True, now=NOW)

        self.assertEqual(self.app.next_delay(NOW), 60)
        self.reject(NOW + 55)
        moved = self.app.tick(apply=True, now=NOW + 60)

        self.assertEqual((moved['target'], moved['switched']), (self.personal, True))

    def test_a_limit_error_of_another_reset_blocks_nothing(self):
        """초기화 시각이 다른 한도 오류(다른 계정이나 지난 주의 한도)는 회사 계정을 막지 않는다."""
        self.use_up_limits()
        self.reject(NOW - 10, resets_at=NOW + 6000)

        self.assertEqual(self.app.tick(apply=True, now=NOW)['target'], self.work)

    def test_an_early_reset_makes_the_rejected_account_usable_again(self):
        """한도 오류 뒤 초기화 시각은 그대로인데 사용률이 내려가면 일찍 초기화된 것이므로 회사 계정으로 돌아오고, 다시 99%가
        되어도 옛 오류로 막지 않는다. 그 뒤에 난 새 오류는 막는다."""
        self.use_up_limits()
        self.reject(NOW - 10)
        self.readings['token-work'][0] = Window('seven_day', 99, NOW + 4000)
        self.assertEqual(self.app.tick(apply=True, now=NOW)['target'], self.personal)

        self.readings['token-work'][0] = Window('seven_day', 3, NOW + 4000)
        self.assertEqual(self.app.tick(apply=True, now=NOW + 600)['target'], self.work)
        self.readings['token-work'][0] = Window('seven_day', 99, NOW + 4000)
        self.assertEqual(self.app.tick(apply=True, now=NOW + 1200)['target'], self.work)

        self.reject(NOW + 1250)
        self.assertEqual(self.app.tick(apply=True, now=NOW + 1260)['target'], self.personal)

    def test_unknown_weekly_deadline_holds_current_account(self):
        for incomplete in ([], [Window('seven_day', 10, None)], [Window('seven_day', 10, NOW - 1)]):
            with self.subTest(windows=incomplete):
                self.readings['token-work'] = incomplete
                report = self.app.tick(apply=True, now=NOW)
                self.assertFalse(report['switched'])
                self.assertIsNone(report['target'])
                self.assertEqual(self.app.state.load('runtime')['active'], self.personal)

    def test_scoped_deadline_and_short_reset_do_not_change_weekly_priority(self):
        self.readings['token-work'].append(Window('model', 0, NOW + 30000))
        self.assertEqual(self.app.tick(now=NOW)['target'], self.work)
        self.readings['token-work'][0] = Window('seven_day', 87, NOW + 4000)
        self.readings['token-personal'][1] = Window('seven_day', 95, NOW + 8000)
        self.assertEqual(self.app.tick(now=NOW)['target'], self.work)

    def test_missing_reading_after_reapply_is_not_acknowledged(self):
        self.app.state.save('preference', {'preferred': None, 'requested_at': NOW, 'immediate': True})
        self.readings['token-work'] = []
        self.app.tick(apply=True, now=NOW)
        self.assertIsNone(self.app.state.load('runtime').get('preference_at'))

    def test_manual_preference_survives_restart_and_reapply_acknowledges_the_actual_account(self):
        self.app.state.save('preference', {'preferred': self.personal, 'requested_at': NOW, 'immediate': True})
        self.assertEqual(self.app.tick(apply=True, now=NOW)['target'], self.personal)
        request = {'preferred': None, 'requested_at': NOW + 1, 'immediate': True}
        self.app.state.save('preference', request)
        report = self.app.tick(apply=True, now=NOW + 1)
        self.assertTrue(report['switched'])
        runtime = self.app.state.load('runtime')
        self.assertEqual((runtime['active'], runtime['preferred'], runtime['preference_at']),
                         (self.work, None, NOW + 1))
        restarted = type(self.app)(self.app.config, self.app.state, self.app.live, self.app.vault, self.app.api)
        self.assertEqual(restarted.tick(now=NOW + 2)['target'], self.work)

    def test_pin_can_select_the_weekly_account_at_95_and_reapply_allows_fallback(self):
        self.readings['token-work'][0] = Window('seven_day', 95, NOW + 4000)
        self.app.state.save('preference', {'preferred': self.work, 'requested_at': NOW, 'immediate': True})
        self.assertTrue(self.app.tick(apply=True, now=NOW)['switched'])
        self.assertEqual(self.app.state.load('runtime')['active'], self.work)
        self.assertEqual(self.app.tick(apply=True, now=NOW + 1)['target'], self.work)
        self.app.state.save('preference', {'preferred': None, 'requested_at': NOW + 2, 'immediate': True})
        self.assertTrue(self.app.tick(apply=True, now=NOW + 2)['switched'])
        self.assertEqual(self.app.state.load('runtime')['active'], self.personal)

    def test_failed_inactive_reading_keeps_its_weekly_reset_for_ordering(self):
        """쉬는 계정 조회가 429로 실패해도 마지막 조회의 주간 초기화 시각으로 순서를 정해, 지금 계정에 대한 판단을 버리지 않는다."""
        from api import ApiError
        self.readings['token-personal'] = [Window('five_hour', 2, NOW + 5000), Window('seven_day', 39, NOW + 3000)]
        self.app.tick(apply=True, now=NOW)
        usage = self.app.api.usage

        def limited(oauth, now):
            if oauth['accessToken'] == 'token-work':
                raise ApiError('usage', 429, 30)
            return usage(oauth, now)

        self.app.api.usage = limited

        report = self.app.tick(apply=True, now=NOW + 541)

        self.assertEqual((report['target'], report['reason']), (self.personal, 'primary_available'))
        self.assertEqual(report['errors'], {self.work: 'http_429'})

    def test_fallback_login_problem_keeps_recording_the_active_account(self):
        """회사 계정 저장 로그인의 소유자가 달라져도 주기를 예외로 끝내지 않고, 그 오류와 활성 계정 사용량을 계속 기록한다."""
        self.readings['token-personal'] = [Window('five_hour', 2, NOW + 5000), Window('seven_day', 39, NOW + 3000)]
        self.app.tick(apply=True, now=NOW)
        self.app.api.profile_overrides['token-work'] = {'email': 'other@example.com', 'uuid': 'uuid-other'}
        restarted = type(self.app)(self.app.config, self.app.state, self.app.live, self.app.vault, self.app.api)
        restarted.writer_daemon = True

        report = restarted.tick(apply=True, now=NOW + 541)

        runtime = self.app.state.load('runtime')
        self.assertEqual((report['target'], runtime['observed_at'], runtime['sampled_at']),
                         (self.personal, NOW + 541, NOW + 541))
        self.assertEqual(runtime['errors'], {self.work: 'authentication_needs_attention'})
        self.assertEqual(runtime['usage'][self.personal]['checked_at'], NOW + 541)

    def test_a_pinned_account_authentication_error_does_not_select_the_other_account(self):
        from api import ApiError
        from unittest.mock import patch
        self.app.state.save('preference', {'preferred': self.personal, 'requested_at': NOW})
        profile = self.app.api.profile
        def reject_personal(oauth):
            if oauth['accessToken'] == 'token-personal':
                raise ApiError('profile', 401)
            return profile(oauth)
        with patch.object(self.app.api, 'profile', side_effect=reject_personal):
            self.assertFalse(self.app.tick(apply=True, now=NOW)['switched'])
