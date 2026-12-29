import contextlib
import io
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from api import ApiError
from helpers import NOW, bundle, make_app
from service import validate_config
from storage import SwitcherError
from switchcore.quota import Usage, Window
from switcher import main

PERSONAL, WORK, THIRD = 'personal@example.com', 'work@example.com', 'third@example.com'


class ThreeAccountTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        app = make_app(folder.name)
        self.app = type(app)(dict(app.config, threshold=100, policy='earliest-reset', personal2=THIRD),
                             app.state, app.live, app.vault, app.api)
        self.app.vault.write(THIRD, bundle(THIRD, 'token-third'))
        self.app.state.save('roster', {email: {'registered': True} for email in self.app.accounts})
        self.app.api.profile_overrides['token-third'] = {'email': THIRD, 'uuid': 'uuid-' + THIRD}
        self.week = {'token-personal': (50, NOW + 5000), 'token-work': (50, NOW + 9000), 'token-third': (10, NOW + 7000)}
        self.reads = []
        self.app.api.usage = self.usage

    def usage(self, oauth, now):
        self.reads.append(oauth['accessToken'])
        return Usage(now, (Window('seven_day', *self.week[oauth['accessToken']]),))

    def sign_out(self, email):
        saved = self.app.vault.read(email)
        saved['oauth']['expiresAt'] = (NOW - 1) * 1000
        self.app.vault.write(email, saved)

        def refused(oauth, now):
            raise ApiError('token refresh', 400, 0, 'invalid_grant')
        self.app.api.refresh = refused

    def use(self, email):
        saved = self.app.vault.read(email)
        self.app.vault.active['claudeAiOauth'] = saved['oauth']
        self.app.live.write_account(saved['account'])

    def test_each_account_is_used_up_in_weekly_reset_order(self):
        """주간 한도가 먼저 초기화되는 순서대로 셋을 쓰고, 셋이 모두 차면 옮기지 않는다."""
        for full, target in [((), PERSONAL), (('token-personal',), THIRD),
                             (('token-personal', 'token-third'), WORK),
                             (('token-personal', 'token-third', 'token-work'), None)]:
            with self.subTest(full=full):
                for token in full:
                    self.week[token] = (100, self.week[token][1])

                self.assertEqual(self.app.tick(now=NOW)['target'], target)

    def test_an_account_unused_this_week_waits_behind_the_started_weeks(self):
        """사용량이 0%인 한도 창은 초기화 시각이 비어서 온다(2026-11 다섯 시간 창 기록). 그 계정이 나머지 전환을 멈추지 않는다."""
        self.week['token-third'] = (0, None)
        self.assertEqual(self.app.tick(now=NOW)['target'], PERSONAL)

        self.week['token-personal'] = (100, NOW + 5000)
        self.assertEqual(self.app.tick(now=NOW)['target'], WORK)

        self.week['token-work'] = (100, NOW + 9000)
        self.assertEqual(self.app.tick(now=NOW)['target'], THIRD)

    def test_a_signed_out_account_does_not_hold_the_other_two(self):
        """먼저 초기화되는 개인 계정의 로그인이 풀려 있어도, 회사 한도가 차면 새 계정으로 옮긴다."""
        self.use(WORK)
        self.sign_out(PERSONAL)
        self.week['token-third'] = (10, NOW + 9500)
        self.app.tick(apply=True, now=NOW)
        self.assertEqual(self.app.state.load('runtime')['reauthentication_required'], [PERSONAL])
        self.week['token-work'] = (100, NOW + 9000)

        report = self.app.tick(apply=True, now=NOW + 60)

        self.assertEqual((report['active'], report['target'], report['switched']), (WORK, THIRD, True))
        self.assertEqual(self.app.live.read()[1]['emailAddress'], THIRD)

    def test_a_pinned_account_that_signed_out_is_not_replaced_by_another(self):
        self.use(WORK)
        self.sign_out(THIRD)
        self.app.state.save('preference', {'preferred': THIRD, 'requested_at': NOW, 'immediate': True})

        report = self.app.tick(apply=True, now=NOW)

        self.assertEqual((report['target'], report['switched']), (None, False))

    def test_an_emptied_login_is_replaced_by_the_earliest_available_account(self):
        self.app.vault.active['claudeAiOauth'] = dict(self.app.vault.active['claudeAiOauth'], accessToken='')

        report = self.app.tick(apply=True, now=NOW)

        self.assertEqual((report['target'], report['reason'], report['switched']),
                         (THIRD, 'active_reauthentication_required', True))

    def test_idle_accounts_that_cannot_take_over_are_not_read_every_poll(self):
        self.app.tick(apply=True, now=NOW)
        self.reads.clear()

        self.app.tick(apply=True, now=NOW + 60)

        self.assertEqual(self.reads, ['token-personal'])
        self.assertEqual(set(self.app.state.load('runtime')['usage']), {PERSONAL, WORK, THIRD})

    def test_enrolling_the_third_account_keeps_the_current_login(self):
        self.app.vault.delete(THIRD)
        self.app.state.save('config', self.app.config)

        def official_login(*args, **kwargs):
            signed_in = bundle(THIRD, 'token-third')
            self.app.vault.active['claudeAiOauth'] = signed_in['oauth']
            self.app.live.write_account(signed_in['account'])
            return subprocess.CompletedProcess([], 0)

        with patch('switcher.build', return_value=self.app), patch('switcher.time.time', return_value=NOW), \
                patch('switcher.subprocess.run', side_effect=official_login), contextlib.redirect_stdout(io.StringIO()):
            main(['--state-dir', str(self.app.state.root), 'enroll', 'personal2'])

        self.assertEqual(self.app.vault.read(THIRD)['oauth']['accessToken'], 'token-third')
        self.assertEqual(self.app.live.read()[1]['emailAddress'], PERSONAL)

    def test_the_same_address_cannot_fill_two_roles(self):
        with self.assertRaisesRegex(SwitcherError, 'different account'):
            validate_config(dict(self.app.config, personal2='Work@Example.com'))
