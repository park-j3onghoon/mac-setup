from pathlib import Path
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import stat
import threading
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from policy import UsageUnavailable
from profiles import (ANSWER_GRACE, DEFAULT_SETTINGS, RESTART_DELAY, LoginExpired, Profile, load_settings,
                      registered_accounts)
from rpc import RpcRejected
from runtime import Runtime
from switchcore.policy import PriorityPolicy


def use_test_subscriptions():
    folder = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(folder.cleanup)
    setting = patch('switchcore.subscriptions.SETTINGS_FILE', Path(folder.name) / 'subscriptions.json')
    setting.start()
    unittest.addModuleCleanup(setting.stop)


setUpModule = use_test_subscriptions


def login(home, workspace, plan='fixture'):
    home.mkdir(exist_ok=True)
    claims = {'exp': 1e12, 'https://api.openai.com/auth': {
        'chatgpt_account_id': workspace, 'chatgpt_plan_type': plan}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    (home / 'auth.json').write_text(json.dumps({'tokens': {'access_token': f'x.{payload}.x'}}))


class SettingsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / 'account-switcher'
        self.folder.mkdir()
        self.path = self.folder / 'config.json'

    def write(self, value):
        self.path.write_text(json.dumps(value))

    def test_without_a_file_the_built_in_settings_apply(self):
        """설정 파일이 없으면 지금 값(회사와 개인 홈, 90%, 지금 Codex 규칙)으로 돈다."""
        settings = load_settings(self.path)

        self.assertIs(settings, DEFAULT_SETTINGS)

    def test_a_file_sets_the_homes_threshold_and_rule(self):
        """설정 파일은 홈 바로 아래 폴더 이름, 기준, repo 안 규칙 이름을 받고 빠진 값은 기본값이다."""
        self.write({'homes': {'company': '.codex-work'}, 'threshold': 95, 'policy': 'priority'})

        settings = load_settings(self.path)

        self.assertEqual(settings.homes, {'company': Path.home() / '.codex-work',
                                          'personal': Path.home() / '.codex'})
        self.assertEqual((settings.threshold, type(settings.policy), settings.policy.threshold),
                         (95, PriorityPolicy, 95))

    def test_the_folder_is_closed_to_others_before_it_is_read(self):
        """다른 사용자도 열 수 있는 폴더(0755)는 읽기 전에 0700으로 닫는다."""
        self.folder.chmod(0o755)
        self.write({'threshold': 80})

        settings = load_settings(self.path)

        self.assertEqual((stat.S_IMODE(self.folder.stat().st_mode), settings.threshold), (0o700, 80))

    def test_a_linked_or_foreign_file_is_refused(self):
        """설정은 token을 읽을 홈을 고르므로 링크이거나 내 소유가 아니면 읽지 않는다."""
        real = self.folder / 'real.json'
        real.write_text('{}')
        self.path.symlink_to(real)
        with self.assertRaisesRegex(UsageUnavailable, 'not a link'):
            load_settings(self.path)
        self.path.unlink()
        self.write({})
        with patch('profiles.os.getuid', return_value=os.getuid() + 1), \
                self.assertRaisesRegex(UsageUnavailable, 'your own file'):
            load_settings(self.path)

    def test_an_invalid_value_names_what_to_fix(self):
        """잘못 쓴 값은 시작을 막고 어느 값을 어떻게 고칠지 알려 준다."""
        cases = (({'theshold': 95}, 'keys: homes, threshold, policy'),
                 ({'homes': {'company': 'work/codex'}}, 'homes.company=work/codex'),
                 ({'homes': {'company': '.codex-auto'}}, 'homes.company=.codex-auto'),
                 ({'homes': {'company': '.codex'}}, 'company and personal must differ'),
                 ({'threshold': True}, 'threshold (a number from 1 to 100)'),
                 ({'policy': 'rules.py:Mine'}, 'policy=rules.py:Mine'))
        for value, message in cases:
            with self.subTest(value=value):
                self.write(value)
                with self.assertRaisesRegex(UsageUnavailable, re.escape(message)):
                    load_settings(self.path)

    def test_a_home_holding_another_workspace_waits_for_registration(self):
        """홈을 다른 워크스페이스 폴더로 바꾸면 그 이름을 다시 등록할 때까지 그 계정 token을 쓰지 않는다."""
        old, new = self.root / 'old', self.root / 'new'
        login(old, 'first')
        login(new, 'second')
        registered_accounts({'company': old}, self.root)

        with self.assertRaisesRegex(UsageUnavailable, 'company workspace changed'):
            Profile('company', new, bindings_dir=self.root).tokens()
        registered_accounts({'company': new}, self.root, registration=('company', 'second'))
        tokens = Profile('company', new, bindings_dir=self.root).tokens()

        self.assertEqual(tokens['chatgptAccountId'], 'second')


class ProfileTest(unittest.TestCase):
    def test_plan_discovery_reads_saved_claims_for_a_disabled_profile_and_prefers_newer_verified_quota(self):
        from switchcore import subscriptions
        import profiles
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            login(home, 'saved-workspace')
            os.utime(home / 'auth.json', (100, 100))
            with patch('policy.subscribed', return_value=set()), patch.object(profiles, 'Rpc') as rpc, \
                    patch.object(subscriptions, 'record_plan') as record:
                profiles.observe_plan('personal', home, 'saved-workspace')
                profiles.observe_plan('personal', home, 'saved-workspace',
                                      {'plan_type': 'pro', 'account_id': 'saved-workspace', 'observed_at': 101})
                profiles.observe_plan('personal', home, 'saved-workspace',
                                      {'plan_type': 'plus', 'account_id': 'old-workspace', 'observed_at': 200})
                with patch('profiles.time.time', return_value=2e12):
                    profiles.observe_plan('personal', home, 'saved-workspace')
            self.assertEqual([c.args for c in record.call_args_list],
                             [('codex.personal', 'fixture'), ('codex.personal', 'pro'),
                              ('codex.personal', 'fixture'), ('codex.personal', None)])
            rpc.assert_not_called()

    def test_refresh_for_an_unsubscribed_profile_does_not_read_the_saved_login(self):
        profile = Profile('personal', Path('/unused'), bindings_dir=Path('/unused'), account_id='fixture')
        server = Runtime({'personal': profile})
        with patch('policy.subscribed', return_value={'codex.company'}), patch('profiles.credentials') as read, \
                self.assertRaisesRegex(UsageUnavailable, 'not subscribed'):
            server.refresh({'previousAccountId': 'fixture'})
        read.assert_not_called()

    def test_wrong_shaped_login_only_disables_that_profile(self):
        """null 또는 다른 형태의 로그인도 보조 계정 오류로 격리한다."""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            for content in ('null', '{"tokens": null}', '{"tokens":{"access_token":null}}'):
                with self.subTest(content=content):
                    (home / 'auth.json').write_text(content)
                    profile = Profile('personal', home)
                    self.assertIsNone(profile.account_id)
                    with self.assertRaises(UsageUnavailable):
                        profile.tokens()

    def test_login_without_a_plan_type_is_still_usable(self):
        """0.172.0이 선택으로 다루는 chatgpt_plan_type이 없어도 workspace와 만료 시각으로 프로필을 쓴다."""
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            claims = {'exp': 1e12, 'https://api.openai.com/auth': {'chatgpt_account_id': 'workspace'}}
            payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
            (home / 'auth.json').write_text(json.dumps({'tokens': {'access_token': f'x.{payload}.x'}}))

            profile = Profile('company', home)

            self.assertEqual(profile.account_id, 'workspace')
            self.assertIsNone(profile.tokens()['chatgptPlanType'])

    def test_duplicate_workspaces_cannot_be_automatic_candidates(self):
        """두 프로필이 같은 워크스페이스이면 현재 연결을 유지하고 후보를 만들지 않는다."""
        from supervisor import collect
        profiles = {name: Mock(account_id='same') for name in ('company', 'personal')}
        for profile in profiles.values():
            profile.usage.return_value = {'used_percent': 10}
        snapshots, errors = collect(profiles, Mock(active=None), profiles)
        self.assertEqual(snapshots, {})
        self.assertEqual(set(errors.values()), {'DuplicateWorkspace'})

    def test_server_account_is_read_through_the_shared_server_without_its_own_app_server(self):
        """공유 서버가 로그인한 계정은 그 서버에서 사용량을 읽고 그 계정의 프로필 서버는 갱신할 때만 띄운다. 다른 계정만 프로필 서버로 읽는다."""
        from supervisor import collect
        runtime = Mock(active='company')
        runtime.client.request.return_value = {'accountId': 'company-id', 'rateLimits': {'primary': {'usedPercent': 7}}}
        company, personal = Mock(account_id='company-id'), Mock(account_id='personal-id')
        personal.usage.return_value = {'used_percent': 3, 'account_id': 'personal-id'}

        snapshots, errors = collect({'company': company, 'personal': personal}, runtime, ('company', 'personal'))

        self.assertEqual((snapshots['company']['used_percent'], snapshots['personal']['used_percent'], errors),
                         (7, 3, {}))
        runtime.client.request.assert_called_once_with('account/rateLimits/read', timeout=20)
        company.tokens.assert_called_once_with()
        company.release.assert_called_once_with()
        company.usage.assert_not_called()

    def test_shared_server_usage_without_an_account_id_is_identified_by_account_read(self):
        """공유 서버의 사용량 응답에 accountId가 없으면 같은 연결의 account/read workspace로 계정을 확인한다."""
        from supervisor import server_usage
        answers = {'account/rateLimits/read': {'accountId': None, 'rateLimits': {'primary': {'usedPercent': 7}}},
                   'account/read': {'workspaceRouting': {'chatgptAccountId': 'company-id'}}}
        runtime = Mock()
        runtime.client.request.side_effect = lambda method, *args, **kwargs: answers[method]

        sample = server_usage(runtime, Mock(account_id='company-id'))

        self.assertEqual((sample['used_percent'], sample['account_id']), (7, 'company-id'))

    def test_shared_server_usage_of_another_workspace_is_not_the_server_account_usage(self):
        """공유 서버의 사용량이 그 계정의 워크스페이스가 아니면 그 계정의 조회 실패로 본다."""
        from supervisor import collect
        runtime = Mock(active='company')
        runtime.client.request.return_value = {'accountId': 'other', 'rateLimits': {'primary': {'usedPercent': 7}}}

        snapshots, errors = collect({'company': Mock(account_id='company-id')}, runtime, ('company',))

        self.assertEqual((snapshots, errors), ({}, {'company': 'RegistrationMismatch'}))

    def test_missing_fallback_preserves_current_account_and_can_recover(self):
        """보조 로그인 파일 오류는 정상 서버 관찰을 막지 않고 파일 복구 후 다시 조회한다."""
        restored = [False]

        def credentials(home):
            if home.name == 'personal' and not restored[0]:
                raise UsageUnavailable('fixture login missing')
            return {'accessToken': 'fixture', 'chatgptAccountId': home.name,
                    'chatgptPlanType': 'fixture', 'expires': 9_999_999_999}

        with patch('profiles.credentials', side_effect=credentials):
            profiles = {name: Profile(name, Path('/fixture') / name) for name in ('company', 'personal')}
            server = Runtime(profiles)
            server.client = Mock(closed=False)
            server.client.request.return_value = {'account': {'type': 'chatgpt'},
                'workspaceRouting': {'chatgptAccountId': 'company'}}
            server.observe_account()
            self.assertEqual(server.active, 'company')
            with self.assertRaises(UsageUnavailable):
                profiles['personal'].usage()

            restored[0] = True
            profiles['personal'].client = Mock(closed=False)
            profiles['personal'].client.request.return_value = {
                'accountId': 'personal', 'rateLimits': {'primary': {'usedPercent': 10}}}
            result = profiles['personal'].usage()

        self.assertEqual(result['used_percent'], 10)
        self.assertEqual(profiles['personal'].account_id, 'personal')

    def test_concurrent_forced_refreshes_share_one_successful_refresh(self):
        """같은 토큰을 갱신하려고 동시에 대기한 요청은 한 번의 성공 결과를 공유한다."""
        barrier, mutex = threading.Barrier(8), threading.Lock()
        class BatchedLock:
            def __enter__(self):
                barrier.wait(timeout=3)
                mutex.acquire()

            def __exit__(self, *args):
                mutex.release()

        credential = {'accessToken': 'old', 'chatgptAccountId': 'company',
                      'chatgptPlanType': 'fixture', 'expires': 9_999_999_999}
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)):
            profile = Profile('company', Path('/unused'))
            profile.lock = BatchedLock()
            profile.client = Mock(closed=False)
            profile.client.request.side_effect = lambda *args, **kwargs: credential.update(accessToken='new')
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: profile.tokens(force=True), range(8)))

        self.assertTrue(all(result['accessToken'] == 'new' for result in results))
        profile.client.request.assert_called_once()

    def test_proactive_failure_can_use_unexpired_login_but_forced_refresh_requires_rotation(self):
        credential = {'accessToken': 'fixture', 'chatgptAccountId': 'company',
                      'chatgptPlanType': 'fixture', 'expires': 120}
        clock = [1000.0]
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)), \
                patch('profiles.time.time', return_value=100), \
                patch('profiles.time.monotonic', side_effect=lambda: clock[0]), \
                patch('profiles.Rpc', return_value=Mock(closed=False)):
            profile = Profile('company', Path('/unused'))
            client = Mock(closed=False)
            client.request.side_effect = UsageUnavailable('temporary')
            profile.client = client
            self.assertEqual(profile.tokens()['accessToken'], 'fixture')
            self.assertEqual(profile.tokens()['accessToken'], 'fixture')
            client.request.assert_called_once()
            clock[0] += ANSWER_GRACE
            with self.assertRaisesRegex(UsageUnavailable, 'rejected credential'):
                profile.tokens(force=True)

    def test_refused_proactive_refresh_keeps_the_unexpired_login_until_it_expires(self):
        """만료 200초 전의 선제 갱신을 서버가 오류로 거절해도 전송 실패나 시간 초과처럼 지금 로그인을 쓰고 60초 동안 다시
        갱신하지 않는다. 그동안 그 계정의 조회와 전환이 막히지 않는다. 강제 갱신의 거절은 지금처럼 오류다."""
        credential = {'accessToken': 'fixture', 'chatgptAccountId': 'company',
                      'chatgptPlanType': 'fixture', 'expires': 300}
        clock = [1000.0]
        client = Mock(closed=False)
        client.request.side_effect = RpcRejected('Codex account/read failed')
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)), \
                patch('profiles.time.time', return_value=100), \
                patch('profiles.time.monotonic', side_effect=lambda: clock[0]):
            profile = Profile('company', Path('/unused'))
            profile.client = client

            within_a_minute = [profile.tokens()['accessToken'] for _ in range(2)]
            refreshes_within_a_minute = client.request.call_count
            clock[0] += 60
            after_a_minute = profile.tokens()['accessToken']

            self.assertEqual((within_a_minute, refreshes_within_a_minute), (['fixture', 'fixture'], 1))
            self.assertEqual((after_a_minute, client.request.call_count), ('fixture', 2))
            with self.assertRaises(RpcRejected):
                profile.tokens(force=True)

    def test_refused_refresh_of_an_expired_login_needs_a_new_sign_in(self):
        """만료된 로그인의 갱신을 서버가 거부하면 일시 오류가 아니라 다시 로그인해야 하는 로그인으로 알린다."""
        credential = {'accessToken': 'synthetic', 'chatgptAccountId': 'company',
                      'chatgptPlanType': 'fixture', 'expires': 0}
        client = Mock(closed=False)
        client.request.side_effect = RpcRejected('Codex account/read failed')
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)):
            profile = Profile('company', Path('/unused'))
            profile.client = client

            with self.assertRaises(LoginExpired):
                profile.usage()

    def refreshing_profile(self, credential, clock):
        """선제 갱신 요청(account/read refreshToken)이 응답 없이 시간을 넘긴 회사 프로필."""
        slow = Mock(closed=False)
        slow.request.side_effect = UsageUnavailable('Codex account/read timed out')
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)), \
                patch('profiles.time.monotonic', side_effect=lambda: clock[0]):
            profile = Profile('company', Path('/unused'))
            profile.client = slow
            profile.tokens()
        return profile, slow

    def test_active_account_usage_keeps_a_server_that_may_be_saving_a_refreshed_login(self):
        """공유 서버로 활성 계정 사용량을 읽은 뒤에도, 응답 없이 끝난 갱신을 저장 중일 수 있는 프로필 서버는 끄지 않고
        새 로그인이 저장된 다음 조회에서 끈다."""
        from supervisor import server_usage
        credential = {'accessToken': 'before', 'chatgptAccountId': 'company-id', 'chatgptPlanType': 'fixture',
                      'expires': time.time() + 200}
        clock = [1000.0]
        runtime = Mock()
        runtime.client.request.return_value = {'accountId': 'company-id', 'rateLimits': {'primary': {'usedPercent': 7}}}
        profile, slow = self.refreshing_profile(credential, clock)
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)), \
                patch('profiles.time.monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(server_usage(runtime, profile)['used_percent'], 7)
            slow.close.assert_not_called()

            credential.update(accessToken='rotated', expires=time.time() + 3600)
            server_usage(runtime, profile)

        slow.close.assert_called_once_with()

    def test_supervisor_exit_waits_until_a_pending_refresh_is_saved(self):
        """감독이 끝날 때 응답 없는 갱신을 저장 중일 수 있으면 새 로그인이 저장될 때까지 기다린 뒤 프로필 서버를 끈다."""
        credential = {'accessToken': 'before', 'chatgptAccountId': 'company-id', 'chatgptPlanType': 'fixture',
                      'expires': time.time() + 200}
        clock = [1000.0]
        profile, slow = self.refreshing_profile(credential, clock)
        waits = []
        def wait(seconds):
            waits.append(seconds)
            clock[0] += seconds
            if len(waits) == 3:
                credential.update(accessToken='rotated')
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)), \
                patch('profiles.time.monotonic', side_effect=lambda: clock[0]), \
                patch('profiles.time.sleep', side_effect=wait):
            profile.close()

        self.assertEqual(len(waits), 3)
        slow.close.assert_called_once_with()

    def test_supervisor_exit_stops_an_unanswered_server_once_the_grace_period_ends(self):
        """새 로그인이 저장되지 않아도 답 없는 프로필 서버는 남은 유예가 지나면 끈다."""
        credential = {'accessToken': 'before', 'chatgptAccountId': 'company-id', 'chatgptPlanType': 'fixture',
                      'expires': time.time() + 200}
        clock = [1000.0]
        profile, slow = self.refreshing_profile(credential, clock)
        clock[0] += 30
        def wait(seconds):
            clock[0] += seconds
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)), \
                patch('profiles.time.monotonic', side_effect=lambda: clock[0]), \
                patch('profiles.time.sleep', side_effect=wait):
            profile.close()

        self.assertGreaterEqual(clock[0], 1000 + ANSWER_GRACE)
        self.assertLess(clock[0], 1000 + ANSWER_GRACE + 1)
        slow.close.assert_called_once_with()

    def test_unanswered_refresh_keeps_the_server_until_it_saves_the_rotated_login(self):
        """갱신 요청이 시간 초과돼도 서버를 내리지 않고, 서버가 새 로그인을 저장하면 같은 서버로 이어서 조회한다."""
        credential = {'accessToken': 'before', 'chatgptAccountId': 'company',
                      'chatgptPlanType': 'fixture', 'expires': 0}
        slow = Mock(closed=False)
        slow.request.side_effect = UsageUnavailable('Codex account/read timed out')
        clock = [1000.0]
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)), \
                patch('profiles.time.monotonic', side_effect=lambda: clock[0]), \
                patch('profiles.Rpc') as spawn:
            profile = Profile('company', Path('/unused'))
            profile.client = slow
            with self.assertRaises(UsageUnavailable):
                profile.usage()
            clock[0] += 30
            with self.assertRaisesRegex(UsageUnavailable, 'not answered'):
                profile.usage()

            credential.update(accessToken='rotated', expires=9_999_999_999)
            slow.request.side_effect = None
            slow.request.return_value = {'accountId': 'company', 'rateLimits': {'primary': {'usedPercent': 10}}}
            result = profile.usage()

        self.assertEqual(result['used_percent'], 10)
        self.assertEqual(slow.request.call_count, 2)
        slow.close.assert_not_called()
        spawn.assert_not_called()

    def test_server_without_an_answer_or_saved_login_is_replaced_after_the_grace_period(self):
        """응답도 새 로그인 저장도 없이 유예가 지나야 그 서버를 내리고 새 서버로 조회한다."""
        credential = {'accessToken': 'synthetic', 'chatgptAccountId': 'company',
                      'chatgptPlanType': 'fixture', 'expires': 9_999_999_999}
        stuck = Mock(closed=False)
        stuck.request.side_effect = UsageUnavailable('Codex account/rateLimits/read timed out')
        healthy = Mock(closed=False)
        healthy.request.return_value = {'accountId': 'company', 'rateLimits': {'primary': {'usedPercent': 10}}}
        clock = [1000.0]
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)), \
                patch('profiles.time.monotonic', side_effect=lambda: clock[0]), \
                patch('profiles.Rpc', return_value=healthy):
            profile = Profile('company', Path('/unused'))
            profile.client = stuck
            with self.assertRaises(UsageUnavailable):
                profile.usage()
            clock[0] += ANSWER_GRACE - 1
            with self.assertRaises(UsageUnavailable):
                profile.usage()
            stuck.close.assert_not_called()

            clock[0] += 1
            result = profile.usage()

        self.assertEqual(result['used_percent'], 10)
        stuck.close.assert_called_once()

    def test_rejected_lookup_keeps_the_server_connection(self):
        """서버가 오류로 답하면 연결을 유지하고 다음 조회도 같은 서버에 묻는다."""
        credential = {'accessToken': 'synthetic', 'chatgptAccountId': 'company',
                      'chatgptPlanType': 'fixture', 'expires': 9_999_999_999}
        server = Mock(closed=False)
        server.request.side_effect = [RpcRejected('Codex account/rateLimits/read failed'),
                                      {'accountId': 'company', 'rateLimits': {'primary': {'usedPercent': 10}}}]
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)), \
                patch('profiles.Rpc') as spawn:
            profile = Profile('company', Path('/unused'))
            profile.client = server
            with self.assertRaises(RpcRejected):
                profile.usage()
            result = profile.usage()

        self.assertEqual(result['used_percent'], 10)
        server.close.assert_not_called()
        spawn.assert_not_called()

    def test_usage_without_an_account_id_is_identified_on_the_same_connection(self):
        """사용량 응답에 accountId가 없으면 같은 연결의 account/read workspace로 계정을 확인한다."""
        credential = {'accessToken': 'synthetic', 'chatgptAccountId': 'company',
                      'chatgptPlanType': 'fixture', 'expires': 9_999_999_999}
        def answer(method, *args, **kwargs):
            if method == 'account/rateLimits/read':
                return {'accountId': None, 'rateLimits': {'primary': {'usedPercent': 10}}}
            return {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}
        server = Mock(closed=False)
        server.request.side_effect = answer
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)):
            profile = Profile('company', Path('/unused'))
            profile.client = server
            result = profile.usage()

        self.assertEqual((result['used_percent'], result['account_id']), (10, 'company'))

    def test_usage_without_any_account_identity_is_not_trusted(self):
        """accountId와 workspace가 모두 없으면 다른 계정의 사용량일 수 있어 쓰지 않는다."""
        credential = {'accessToken': 'synthetic', 'chatgptAccountId': 'company',
                      'chatgptPlanType': 'fixture', 'expires': 9_999_999_999}
        server = Mock(closed=False)
        server.request.side_effect = [{'rateLimits': {'primary': {'usedPercent': 10}}}, {'account': None}]
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)):
            profile = Profile('company', Path('/unused'))
            profile.client = server
            with self.assertRaises(UsageUnavailable):
                profile.usage()

    def test_ended_server_is_started_again_only_after_a_pause(self):
        """서버 프로세스가 끝나면 바로 다시 띄우지 않고 잠시 뒤 새 서버로 조회한다."""
        credential = {'accessToken': 'synthetic', 'chatgptAccountId': 'company',
                      'chatgptPlanType': 'fixture', 'expires': 9_999_999_999}
        ended = Mock(closed=True)
        healthy = Mock(closed=False)
        healthy.request.return_value = {'accountId': 'company', 'rateLimits': {'primary': {'usedPercent': 10}}}
        clock = [1000.0]
        with patch('profiles.credentials', side_effect=lambda _: dict(credential)), \
                patch('profiles.time.monotonic', side_effect=lambda: clock[0]), \
                patch('profiles.Rpc', return_value=healthy) as spawn:
            profile = Profile('company', Path('/unused'))
            profile.client = ended
            with self.assertRaises(UsageUnavailable):
                profile.usage()
            spawn.assert_not_called()

            clock[0] += RESTART_DELAY
            result = profile.usage()

        self.assertEqual(result['used_percent'], 10)
        spawn.assert_called_once()


if __name__ == '__main__':
    unittest.main()
