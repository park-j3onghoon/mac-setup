"""Recovery contracts at the command and service boundaries."""
from contextlib import ExitStack, redirect_stderr
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from test_profiles import use_test_subscriptions
from unittest.mock import patch, Mock

import account_launch
import launcher
import service
import state
from policy import UsageUnavailable
from profiles import DEFAULT_SETTINGS, Settings
from switchcore.policy import StrictPriorityPolicy
from test_profiles import login



def setUpModule():
    use_test_subscriptions()
    # launch_automatic starts the quota dialog watcher inside cmux (these tests may run in a cmux pane); a test
    # must not start a real one against the real cmux socket and ~/.codex-auto.
    global QUOTA_WATCHER
    QUOTA_WATCHER = patch('quota_dialogs.start_watcher')
    QUOTA_WATCHER.start()


def tearDownModule():
    QUOTA_WATCHER.stop()


class LauncherRecoveryTests(unittest.TestCase):
    def test_directory_is_an_option_only_before_separator(self):
        self.assertFalse(account_launch.has_directory_option(['--', '-C shopping list']))
        self.assertFalse(account_launch.has_directory_option(['--model', '-Ctest', 'prompt']))
        self.assertTrue(account_launch.has_directory_option(['resume', '--cd=/work']))
        self.assertTrue(account_launch.has_directory_option(['-C/work']))

    def test_direct_launches_exec_before_loading_the_account_modules(self):
        """명시한 CODEX_HOME과 --version은 계정 선택, 설정, 사용량, 상태 모듈을 불러오기 전에 공식 CLI로 넘어간다."""
        account_modules = {'account_launch', 'profiles', 'policy', 'rpc', 'runtime', 'state', 'unix_ws', 'usage'}
        code = ("import os, sys, launcher\n"
                "def report(*_):\n"
                f"    print(sorted(set(sys.modules) & {account_modules!r}), flush=True)\n"
                "    os._exit(0)\n"
                "os.execv = os.execve = report\n"
                "launcher.main(sys.argv[1:])\n")
        environment = {name: value for name, value in os.environ.items() if name not in ('CODEX_HOME', 'CODEX_ACCOUNT')}
        for extra, arguments in (({'CODEX_HOME': '/chosen'}, ['exec', 'hello']), ({}, ['--version'])):
            with self.subTest(arguments=arguments):
                result = subprocess.run([sys.executable, '-c', code, *arguments], env={**environment, **extra},
                                        cwd=Path(launcher.__file__).parent, capture_output=True, text=True, timeout=30)

                self.assertEqual((result.returncode, result.stdout.strip()), (0, '[]'), result.stderr)

    def test_doctor_needs_no_auth_file(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(launcher, 'raise_file_limit'), \
                patch.object(account_launch, 'load_settings', return_value=DEFAULT_SETTINGS), \
                patch.object(Path, 'is_file', return_value=False), patch.object(os, 'execve') as run:
            launcher.main(['doctor'])
        self.assertEqual(run.call_args.args[1][-1], 'doctor')

    def test_timeout_is_a_service_error(self):
        with patch('service.subprocess.run', side_effect=subprocess.TimeoutExpired('launchctl', 10)):
            with self.assertRaises(UsageUnavailable):
                service.job_status('fixture')

    def test_old_supervisor_state_is_not_readiness_for_a_replacement_socket(self):
        with patch.object(service, 'peer_process', return_value=(12, 'new')):
            self.assertFalse(service.matches_runtime(Mock(), {'runtime_pid': 10, 'runtime_pid_start': 'old'}))
            self.assertTrue(service.matches_runtime(Mock(), {'runtime_pid': 12, 'runtime_pid_start': 'new'}))

    def test_update_timeout_still_updates_second_product(self):
        with patch('account_launch.subprocess.run', side_effect=[
            subprocess.TimeoutExpired('update', 300), Mock(returncode=0)
        ]) as run, patch('account_launch.report_runtime_update', return_value=True):
            self.assertEqual(account_launch.update_clis(), 1)
        self.assertEqual(run.call_count, 2)

    def test_stopped_supervisor_with_unverified_existing_socket_cannot_confirm_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'server.sock'
            path.touch()
            with patch('runtime.SOCKET', path), patch('account_launch.load', return_value={}), \
                    patch('service.running', return_value=False), \
                    patch('account_launch.server_version', side_effect=ConnectionRefusedError):
                self.assertFalse(account_launch.report_runtime_update())


class DirectSelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.homes = {name: self.home / name for name in ('company', 'personal')}
        for name, path in self.homes.items():
            path.mkdir()
            login(path, name)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(account_launch, 'RUNTIME', self.home))
        self.settings = replace(DEFAULT_SETTINGS, homes=self.homes)
        stack.enter_context(patch.object(account_launch, 'load_settings', return_value=self.settings))

    def sample(self, name, used, observed=1, **additional):
        return {'account_id': name, 'used_percent': used, 'observed_at': observed, 'windows': {}, **additional}

    def test_only_subscribed_home_is_read_even_when_both_logins_match(self):
        login(self.homes['personal'], 'company')
        with patch('policy.subscribed', return_value={'codex.company'}), \
                patch.object(account_launch, 'read_snapshot', return_value=self.sample('company', 99)) as read:
            usages = account_launch.direct_usages({}, self.settings)

        self.assertEqual(usages, {'company': 99})
        self.assertEqual([call.args[1] for call in read.call_args_list], [self.homes['company']])

    def test_explicit_unsubscribed_profile_is_refused_before_exec(self):
        with patch('policy.subscribed', return_value={'codex.company'}), \
                patch.dict(os.environ, {'CODEX_ACCOUNT': 'personal'}, clear=True), patch.object(os, 'execve') as run:
            with self.assertRaisesRegex(UsageUnavailable, 'not subscribed'):
                launcher.main(['login'])
        run.assert_not_called()

    def test_no_subscription_stops_automatic_launch_before_contacting_the_service(self):
        with patch('policy.subscribed', return_value={'claude.company'}), patch.dict(os.environ, {}, clear=True), \
                patch('service.ensure') as ensure, self.assertRaisesRegex(UsageUnavailable, 'No subscribed'):
            launcher.main(['resume', '--last'])
        ensure.assert_not_called()

    def test_first_launch_discovers_an_eligible_login_before_starting_the_supervisor(self):
        from switchcore import subscriptions
        config = self.home / 'subscriptions.json'
        config.write_text('{"subscribed":["codex.personal:auto"]}')
        login(self.homes['personal'], 'personal', 'pro')
        with patch.object(subscriptions, 'SETTINGS_FILE', config), patch.dict(os.environ, {}, clear=True), \
                patch.object(account_launch, 'load', return_value={}), patch.object(account_launch, 'launch_automatic') as run:
            launcher.main([])
            self.assertEqual(subscriptions.subscribed(), {'codex.personal'})
        run.assert_called_once_with([], self.settings)

    def test_cached_quota_cannot_select_the_unsubscribed_fallback(self):
        saved = {'accounts': {name: self.sample(name, used) for name, used in [('company', 96), ('personal', 0)]},
                 'next_check_at': 1e12, 'preferred': 'personal'}
        with patch('policy.subscribed', return_value={'codex.company'}), patch.dict(os.environ, {}, clear=True), \
                patch('service.running', return_value=True), patch.object(account_launch, 'load', return_value=saved), \
                patch.object(os, 'execve', side_effect=SystemExit) as run, self.assertRaises(SystemExit):
            launcher.main(['exec', 'hello'])

        self.assertEqual(run.call_args.args[2]['CODEX_HOME'], str(self.homes['company']))

    def test_broken_unused_profile_allows_healthy_company_only(self):
        (self.homes['personal'] / 'auth.json').write_text('{')
        with patch.object(account_launch, 'read_snapshot', return_value=self.sample('company', 5)) as read:
            self.assertEqual(account_launch.direct_usages({}, self.settings), {'company': 5})
        self.assertEqual([call.args[1] for call in read.call_args_list], [self.homes['company']])

    def test_duplicate_status_fails_without_forecasting_a_profile(self):
        login(self.homes['personal'], 'company')
        with patch('service.running', return_value=False), patch.object(account_launch, 'load', return_value={}), \
                patch('service.service_plist',
                      return_value=self.homes['personal'].parent / 'local.codex-account-switcher.plist'), \
                patch.object(account_launch, 'read_snapshot') as read:
            self.assertEqual(account_launch.show_status(self.settings), 1)
            read.assert_not_called()

    def test_nonfinite_idle_seconds_fails_before_contacting_supervisor(self):
        for value in ('nan', 'inf', '-1'):
            with patch.dict(launcher.os.environ, {'CODEX_IDLE_SECONDS': value}), patch('service.ensure') as ensure:
                with self.assertRaises(UsageUnavailable):
                    account_launch.launch_automatic([])
                ensure.assert_not_called()

    def test_local_provider_does_not_require_shared_settings(self):
        with patch.dict(launcher.os.environ, {}, clear=True), patch.object(launcher.os, 'execv', side_effect=SystemExit), \
                patch.object(launcher.os, 'execve', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                launcher.main(['--oss', '--local-provider=ollama'])
            account_launch.load_settings.assert_not_called()

    def test_local_provider_keeps_explicit_company_history_without_login(self):
        (self.homes['company'] / 'auth.json').unlink()
        with patch.dict(launcher.os.environ, {'CODEX_ACCOUNT': 'company'}, clear=True), \
                patch.object(launcher.os, 'execve', side_effect=SystemExit) as run:
            with self.assertRaises(SystemExit):
                launcher.main(['resume', '--oss', '--last'])
            self.assertEqual(run.call_args.args[2]['CODEX_HOME'], str(self.homes['company']))

    def test_known_duplicate_rejected_without_quota_call(self):
        login(self.homes['personal'], 'company')
        with patch.object(account_launch, 'read_snapshot') as read, self.assertRaisesRegex(UsageUnavailable, 'duplicated'):
            account_launch.direct_usages({}, self.settings)
        read.assert_not_called()

    def test_unreadable_preferred_login_is_passed_over_for_the_other_account(self):
        """감독 없이 실행할 때도 읽을 수 없는 회사 로그인은 건너뛰고 개인 계정으로 실행한다."""
        (self.homes['company'] / 'auth.json').write_text('{')
        with patch.dict(os.environ, {}, clear=True), patch.object(launcher, 'raise_file_limit'), \
                patch.object(account_launch, 'load', return_value={}), \
                patch.object(service, 'running', return_value=False), \
                patch.object(account_launch, 'read_snapshot', return_value=self.sample('personal', 4)) as read, \
                patch.object(os, 'execve') as run, redirect_stderr(io.StringIO()):
            launcher.main(['exec', 'hello'])

        self.assertEqual([call.args[1] for call in read.call_args_list], [self.homes['personal']])
        self.assertEqual(run.call_args.args[2]['CODEX_HOME'], str(self.homes['personal']))

    def test_unusable_preferred_login_without_other_capacity_names_the_sign_in(self):
        """회사 로그인을 쓸 수 없는데 개인 계정도 기준 이상이면 다시 로그인할 계정을 알리고 실행하지 않는다."""
        (self.homes['company'] / 'auth.json').write_text('{')
        with patch.dict(os.environ, {}, clear=True), patch.object(launcher, 'raise_file_limit'), \
                patch.object(account_launch, 'load', return_value={}), \
                patch.object(service, 'running', return_value=False), \
                patch.object(account_launch, 'read_snapshot', return_value=self.sample('personal', 95)), \
                patch.object(os, 'execve') as run, redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(UsageUnavailable, 'company'):
                launcher.main(['exec', 'hello'])

        run.assert_not_called()

    def test_direct_rejects_unregistered_workspace_change(self):
        with patch.object(account_launch, 'read_snapshot', return_value=self.sample('company', 1)):
            self.assertEqual(account_launch.direct_usages({}, self.settings), {'company': 1})
            login(self.homes['company'], 'replacement')
            with self.assertRaisesRegex(UsageUnavailable, 'needs registration'):
                account_launch.direct_usages({}, self.settings)

    def test_registration_without_a_running_supervisor_applies_to_the_next_direct_launch(self):
        """감독이 없을 때 --account-register는 묶음을 바로 갱신해 다음 직접 조회가 새 workspace로 진행한다."""
        with patch.object(account_launch, 'read_snapshot', return_value=self.sample('company', 1)):
            account_launch.direct_usages({}, self.settings)
        login(self.homes['company'], 'replacement')
        with patch.object(launcher, 'raise_file_limit'), patch.object(account_launch, 'load', return_value={}), \
                patch.object(service, 'running', return_value=False):
            self.assertEqual(launcher.main(['--account-register', 'company']), 0)

        with patch.object(account_launch, 'read_snapshot', return_value=self.sample('replacement', 1)):
            self.assertEqual(account_launch.direct_usages({}, self.settings), {'company': 1})

    def test_unreadable_bindings_are_set_aside_and_rebuilt_from_the_saved_logins(self):
        """비거나 잘리거나 형식이 틀리거나 읽을 수 없는 묶음 파일은 옆에 두고 지금 로그인으로 다시 만든다."""
        path = self.home / 'profile-bindings.json'
        for content, mode in (('', 0o600), ('{"company": "comp', 0o600), ('{"company": 5}', 0o600),
                              ('{"company": "company"}', 0o000)):
            with self.subTest(content=content, mode=mode):
                path.write_text(content)
                path.chmod(mode)
                with patch.object(account_launch, 'read_snapshot', return_value=self.sample('company', 1)):
                    self.assertEqual(account_launch.direct_usages({}, self.settings), {'company': 1})

                self.assertEqual(json.loads(path.read_text()), {'company': 'company', 'personal': 'personal'})
                aside = path.with_name(path.name + '.unreadable')
                aside.chmod(0o600)
                self.assertEqual(aside.read_text(), content)

    def test_direct_and_supervisor_history_keep_independent_blocks(self):
        direct = self.sample('company', 100, 10, ordinary_usage_allowed=False)
        state.save(direct, self.home / 'direct-usage-company.json')
        saved = {'accounts': {'company': self.sample('company', 100, 20, spend_control_reached=True)}}
        def run(company):
            with patch.object(account_launch, 'read_snapshot', side_effect=[company, self.sample('personal', 4)]):
                return account_launch.direct_usages(saved, self.settings)
        self.assertEqual(run(self.sample('company', 3, 30)), {'company': 100, 'personal': 4})
        self.assertEqual(run(self.sample('company', 3, 35, ordinary_usage_allowed=True)),
                         {'company': 100, 'personal': 4})
        self.assertEqual(run(self.sample('company', 3, 40, spend_control_reached=False)), {'company': 3})

    def test_newer_unknown_observation_cannot_erase_direct_block(self):
        saved = {'accounts': {'company': self.sample('company', 3, 20, ordinary_usage_allowed=None)}}
        with patch.object(account_launch, 'read_snapshot', side_effect=[
                self.sample('company', 100, 10, ordinary_usage_allowed=False), self.sample('personal', 1),
                self.sample('company', 2, 30), self.sample('personal', 1)]):
            account_launch.direct_usages({}, self.settings)
            self.assertEqual(account_launch.direct_usages(saved, self.settings), {'company': 100, 'personal': 1})

    def test_the_configured_threshold_ends_the_direct_lookup(self):
        """기준을 95로 설정하면 92%인 회사 계정에서 바로 조회를 멈춘다. 기본 90이면 개인까지 읽는다."""
        settings = Settings(self.homes, 95, StrictPriorityPolicy(95, 60))
        with patch.object(account_launch, 'read_snapshot', return_value=self.sample('company', 92)) as read:
            usages = account_launch.direct_usages({}, settings)

        self.assertEqual((usages, read.call_count), ({'company': 92}, 1))

    def test_direct_launch_opens_company_when_both_are_over_the_threshold(self):
        """감독 없이 바로 여는 실행은 두 계정이 모두 기준 이상이면 회사 계정으로 연다."""
        samples = [self.sample('company', 95), self.sample('personal', 97)]
        with patch.dict(os.environ, {}, clear=True), patch.object(launcher, 'raise_file_limit'), \
                patch.object(account_launch, 'load', return_value={}), \
                patch.object(service, 'running', return_value=False), \
                patch.object(account_launch, 'read_snapshot', side_effect=samples), \
                patch.object(os, 'execve') as run, redirect_stderr(io.StringIO()):
            launcher.main(['exec', 'hello'])

        self.assertEqual(run.call_args.args[2]['CODEX_HOME'], str(self.homes['company']))

    def test_unreadable_existing_direct_cache_does_not_assume_quota_recovery(self):
        (self.home / 'direct-usage-company.json').write_text('{')
        with patch.object(account_launch, 'read_snapshot') as read, self.assertRaises(UsageUnavailable):
            account_launch.direct_usages({}, self.settings)
        read.assert_not_called()


if __name__ == '__main__':
    unittest.main()
