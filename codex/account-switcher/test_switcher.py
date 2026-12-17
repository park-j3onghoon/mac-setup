from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from io import BytesIO, StringIO
from types import SimpleNamespace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from test_profiles import use_test_subscriptions
from unittest.mock import patch

import account_launch
import base
import launcher
import service
from policy import UsageUnavailable, choose, utilization
from profiles import DEFAULT_SETTINGS
from runtime import SOCKET
from test_profiles import login
from usage import handle_message, read_usage



def setUpModule():
    use_test_subscriptions()
    # launch_automatic starts the quota dialog watcher inside cmux (these tests may run in a cmux pane); a test
    # must not start a real one against the real cmux socket and ~/.codex-auto.
    global QUOTA_WATCHER
    QUOTA_WATCHER = patch('quota_dialogs.start_watcher')
    QUOTA_WATCHER.start()


def tearDownModule():
    QUOTA_WATCHER.stop()


class PolicyTest(unittest.TestCase):
    def test_personal_preference_keeps_automatic_fallback(self):
        """개인 계정을 먼저 쓰고 개인 한도에 도달하면 회사로 전환한다."""
        self.assertEqual(choose({"company": 76, "personal": 0}, preferred="personal"), "personal")
        self.assertEqual(choose({"company": 76, "personal": 90}, preferred="personal"), "company")
        self.assertEqual(choose({"company": 95, "personal": 95}, preferred="personal"), "personal")

    def test_company_preferred_until_threshold(self):
        self.assertEqual(choose({"company": 89.9}), "company")
        self.assertEqual(choose({"company": 90, "personal": 12}), "personal")

    def test_no_fallback_when_company_usage_unknown(self):
        with self.assertRaises(UsageUnavailable):
            choose({"personal": 0})

    def test_both_near_limit_prefer_company(self):
        self.assertEqual(choose({"company": 90, "personal": 95}), "company")
        self.assertEqual(choose({"company": 100, "personal": 100}), "company")

    def test_resets_are_decided_by_reported_usage(self):
        self.assertEqual(choose({"company": 0, "personal": 50}), "company")

    def test_highest_usage_window_wins(self):
        self.assertEqual(utilization({"rateLimits": {
            "primary": {"usedPercent": 10}, "secondary": {"usedPercent": 91},
        }}), 91)

    def test_invalid_or_missing_usage_cannot_select_an_account(self):
        for value in (None, "0", True, -1, 101, float("nan")):
            with self.subTest(value=value), self.assertRaises(UsageUnavailable):
                utilization({"rateLimits": {"primary": {"usedPercent": value}}})
        with self.assertRaises(UsageUnavailable):
            utilization({})

    def test_member_spending_limit_and_other_limit_buckets_count_toward_the_threshold(self):
        """구성원 지출 한도(100 − 남은 비율)와 codex 밖 한도 버킷도 사용률에 넣어 기준에 닿기 전에 넘긴다."""
        codex = {"primary": {"usedPercent": 6}}
        other = {"limitId": "model_alias", "normalModelSlug": "fixture-model"}
        cases = (
            ({"codex": dict(codex, individualLimit={"remainingPercent": 5})}, 95),
            ({"codex": codex, "model_alias": dict(other, primary={"usedPercent": 92})}, 92),
            ({"codex": codex, "model_alias": dict(other, rateLimitReachedType="workspace")}, 100),
        )
        for buckets, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(utilization({"rateLimitsByLimitId": buckets}), expected)

    def test_workspace_spend_control_blocks_usage(self):
        self.assertEqual(utilization({"rateLimits": {"spendControlReached": True}}), 100)
        self.assertEqual(utilization({"ordinaryUsageAllowed": False}), 100)

    def test_reverse_request_with_usage_id_is_not_a_usage_response(self):
        process = SimpleNamespace(stdin=BytesIO())
        self.assertIsNone(handle_message(process, b'{"id":2,"method":"server/question","params":{}}'))
        reply = json.loads(process.stdin.getvalue())
        self.assertEqual((reply['id'], reply['error']['code']), (2, -32601))
        self.assertEqual(handle_message(process, b'{"id":2,"result":{"quota":1}}'), (2, {'quota': 1}))

    def test_server_errors_do_not_echo_secrets(self):
        with self.assertRaises(UsageUnavailable) as error:
            handle_message(None, b'{"id":2,"error":{"message":"secret-token"}}')
        self.assertNotIn("secret-token", str(error.exception))


class SharedCodeTest(unittest.TestCase):
    def test_switchcore_is_the_claude_switcher_original(self):
        """두 전환기의 공용 코드는 Claude 쪽 원본 하나이고 Codex는 그 원본을 상대 심링크로 쓴다."""
        link = Path(__file__).with_name("switchcore")

        target = os.readlink(link)

        self.assertEqual(target, "../../claude/account-switcher/switchcore")


class LauncherTest(unittest.TestCase):
    def test_status_lookup_does_not_overwrite_a_concurrently_started_supervisor(self):
        """조회 도중 감독이 시작돼도 조회 명령은 최신 PID와 실제 계정을 덮어쓰지 않는다."""
        stored = {'status': 'stopped', 'pid': 1, 'runtime_pid': 2}

        def query(*args):
            stored.update(status='ready', pid=101, runtime_pid=202, active='company')
            return {'used_percent': 10, 'observed_at': 1000, 'windows': {}}

        with tempfile.TemporaryDirectory() as directory, \
                patch('service.running', return_value=False), \
                patch.object(account_launch, 'load', side_effect=lambda: copy.deepcopy(stored)), \
                patch.object(account_launch, 'read_snapshot', side_effect=query), \
                patch.object(account_launch, 'save', side_effect=stored.update, create=True), \
                redirect_stdout(StringIO()):
            homes = {name: Path(directory) / name for name in ('company', 'personal')}
            for name, home in homes.items():
                login(home, name)
            account_launch.show_status(replace(DEFAULT_SETTINGS, homes=homes))

        self.assertEqual(stored['pid'], 101)
        self.assertEqual(stored['runtime_pid'], 202)
        self.assertEqual(stored['active'], 'company')

    def test_unverified_running_account_is_not_displayed_as_the_preferred_account(self):
        """현재 계정을 확인할 수 없을 때 우선 계정을 실제 로그인처럼 표시하지 않는다."""
        output = StringIO()
        state = {"active": None, "preferred": "company", "status": "degraded",
                 "account_error": "UsageUnavailable"}
        with patch("service.running", return_value=True), \
             patch.object(account_launch, "load", return_value=state), redirect_stdout(output):
            account_launch.show_status()

        self.assertIn("selected: unknown", output.getvalue())

    def test_status_tells_when_the_supervisor_runs_older_code(self):
        """실행 중인 감독이 시작할 때 기록한 코드 해시가 지금 저장소 코드와 다르면 상태 명령이 감독을 다시 띄우라고 알린다."""
        for revision, shown in (('older', True), (None, False)):
            with self.subTest(revision=revision):
                output = StringIO()
                files = ['state.py']
                state = {"active": "company", "status": "ready", "source_files": files,
                         "source_revision": revision or service.source_revision(files)}
                with patch("service.running", return_value=True), \
                        patch.object(account_launch, "load", return_value=state), redirect_stdout(output):
                    account_launch.show_status()

                self.assertEqual('launchctl kickstart -k' in output.getvalue(), shown)

    def test_status_shows_the_switcher_version_the_supervisor_recorded(self):
        """상태 명령은 감독이 시작할 때 남긴 전환기 버전을 보인다. 버전을 남기기 전의 감독이면 그 줄이 없다."""
        for recorded, expected in (({'switcher_version': '1.2.3'}, ['switcher version: 1.2.3']), ({}, [])):
            with self.subTest(recorded=recorded):
                output = StringIO()
                state = {"active": "company", "status": "ready", **recorded}
                with patch("service.running", return_value=True), \
                        patch.object(account_launch, "load", return_value=state), redirect_stdout(output):
                    account_launch.show_status()

                shown = [line for line in output.getvalue().splitlines() if line.startswith('switcher version')]
                self.assertEqual(shown, expected)

    def test_status_names_the_login_to_sign_in_again(self):
        """감독이 다시 로그인해야 한다고 본 계정은 상태 명령에 로그인 명령과 함께 보인다."""
        output = StringIO()
        state = {"active": "personal", "status": "ready", "errors": {"company": "LoginExpired"},
                 "reauthentication_required": ["company"]}
        with patch("service.running", return_value=True), \
             patch.object(account_launch, "load", return_value=state), redirect_stdout(output):
            account_launch.show_status()

        self.assertIn("company: sign in again with CODEX_ACCOUNT=company codex login", output.getvalue())

    def test_status_shows_a_pending_or_refused_service_registration(self):
        """재등록이 거부돼 감독이 등록 없이 남으면 상태 명령이 그 이유를 보인다(11-27 점검 047). 실행 중인 감독이
        끝나기를 기다리는 동안은 기다린다고 보이고, 대기 표시가 없으면 아무것도 보이지 않는다."""
        with tempfile.TemporaryDirectory() as directory:
            plist = Path(directory) / "local.codex-account-switcher.plist"
            pending = plist.with_suffix(".reload-pending")
            for content, expected in (
                    (None, None),
                    ("", "service registration: waits for the running supervisor to exit"),
                    ("UsageUnavailable: Bootstrap failed: 5: Input/output error\n",
                     "service registration: refused (UsageUnavailable: Bootstrap failed: 5: Input/output error); "
                     "the next codex run registers it again")):
                with self.subTest(content=content):
                    if content is None:
                        pending.unlink(missing_ok=True)
                    else:
                        pending.write_text(content)
                    output = StringIO()
                    # 감독이 돌 때 상태 명령은 계정 로그인 파일을 읽지 않는다(돌지 않으면 다음 선택을 직접 계산한다).
                    with patch("service.running", return_value=True), \
                         patch("service.service_plist", return_value=plist), \
                         patch.object(account_launch, "load", return_value={"active": "company", "status": "ready"}), \
                         redirect_stdout(output):
                        account_launch.show_status()
                    shown = [line for line in output.getvalue().splitlines() if line.startswith("service registration")]
                    self.assertEqual(shown, [] if expected is None else [expected])

    def setUp(self):
        proxy_patch = patch.object(account_launch, "start_proxy", return_value=SOCKET)
        self.proxy = proxy_patch.start()
        self.addCleanup(proxy_patch.stop)
        for module in (launcher, account_launch):
            binary_patch = patch.object(module, "BINARY", Path(sys.executable))
            binary_patch.start()
            self.addCleanup(binary_patch.stop)
        settings_patch = patch.object(account_launch, "load_settings", return_value=DEFAULT_SETTINGS)
        settings_patch.start()
        self.addCleanup(settings_patch.stop)
        # A launcher path a test leaves unpatched must not reach the running supervisor's files.
        runtime = tempfile.TemporaryDirectory()
        self.addCleanup(runtime.cleanup)
        for module, name, value in ((launcher, "RUNTIME", Path(runtime.name)),
                                    (account_launch, "RUNTIME", Path(runtime.name)),
                                    (account_launch, "load", lambda *_: {}),
                                    (service, "service_plist",
                                     lambda: Path(runtime.name) / "local.codex-account-switcher.plist")):
            isolation = patch.object(module, name, value)
            isolation.start()
            self.addCleanup(isolation.stop)
        running = patch("service.running", return_value=False)
        running.start()
        self.addCleanup(running.stop)

    def test_automatic_terminal_gets_idle_proxy_and_can_opt_out(self):
        """새 자동 터미널은 15분 회수 proxy를 사용하고 0으로 기존 직접 연결을 선택한다."""
        with patch("service.ensure", return_value={"active": "company"}), \
             patch.dict(launcher.os.environ, {}, clear=True), \
             patch.object(launcher.os, "execve", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                account_launch.launch_automatic([])

        self.assertEqual(self.proxy.call_args.args[1], 900)
        self.proxy.reset_mock()
        with patch("service.ensure", return_value={"active": "company"}), \
             patch.dict(launcher.os.environ, {"CODEX_IDLE_SECONDS": "0"}, clear=True), \
             patch.object(launcher.os, "execve", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                account_launch.launch_automatic([])

        self.proxy.assert_not_called()

    def test_account_stop_command_stops_the_service(self):
        output = StringIO()
        with patch('service.stop_service', return_value=4321) as stop, redirect_stdout(output):

            code = launcher.main(['--account-stop'])

        self.assertEqual(code, 0)
        stop.assert_called_once_with()
        self.assertIn('pid 4321', output.getvalue())

    def test_status_names_experimental_methods_the_server_no_longer_has(self):
        output = StringIO()
        state = {"active": "company", "status": "ready", "missing_methods": ["thread/queue/list"]}
        with patch("service.running", return_value=True), patch.object(account_launch, "load", return_value=state), \
                redirect_stdout(output):
            account_launch.show_status()

        self.assertIn("thread/queue/list", output.getvalue())

    def test_launch_and_status_warn_about_missing_shared_items(self):
        """끊긴 공유 링크가 있으면 자동 실행과 상태 명령이 어떤 항목 없이 도는지 알린다."""
        launch, status = StringIO(), StringIO()
        with patch('runtime.missing_link_targets', return_value=['AGENTS.md', 'skills']), \
                patch("service.ensure", return_value={"active": "company"}), \
                patch.object(launcher.os, "execve", side_effect=SystemExit), redirect_stderr(launch):
            with self.assertRaises(SystemExit):
                account_launch.launch_automatic([])
        with patch('runtime.missing_link_targets', return_value=['AGENTS.md', 'skills']), \
                patch("service.running", return_value=True), \
                patch.object(account_launch, "load", return_value={"active": "company", "status": "ready"}), \
                redirect_stdout(status):
            account_launch.show_status()

        self.assertIn('AGENTS.md, skills', launch.getvalue())
        self.assertIn('AGENTS.md, skills', status.getvalue())

    def test_stopped_service_status_honors_saved_personal_preference(self):
        """서비스가 꺼져 있어도 다음 실행에서 선택할 개인 계정을 표시한다."""
        output = StringIO()
        ids = {name: name for name in ('company', 'personal')}
        snapshots = {DEFAULT_SETTINGS.homes[name]: {"used_percent": percent, "observed_at": 100, "windows": {},
                                                    "account_id": name}
                     for name, percent in zip(ids, (76, 0))}
        with patch("service.running", return_value=False), \
             patch.object(account_launch, "load", return_value={"preferred": "personal"}), \
             patch.object(account_launch, "profile_identities", return_value=(ids, ids)), \
             patch.object(account_launch, "read_snapshot", side_effect=lambda _binary, home: snapshots[home]), \
             redirect_stdout(output):
            account_launch.show_status()

        self.assertIn("selected: unknown", output.getvalue())
        self.assertIn("next selection: personal", output.getvalue())

    def test_stopped_service_status_reads_both_logins_at_once(self):
        """감독이 멈췄을 때 상태 명령은 두 계정을 차례로가 아니라 동시에 조회한다."""
        ids = {name: name for name in ('company', 'personal')}
        both = threading.Barrier(2, timeout=5)
        def lookup(_binary, home):
            both.wait()
            name = next(key for key, value in DEFAULT_SETTINGS.homes.items() if value == home)
            return {"used_percent": 10, "observed_at": 100, "windows": {}, "account_id": name}
        output = StringIO()
        with patch.object(account_launch, "profile_identities", return_value=(ids, ids)), \
             patch.object(account_launch, "read_snapshot", side_effect=lookup), \
             redirect_stdout(output):
            account_launch.show_status()

        self.assertIn("company: 10% used", output.getvalue())
        self.assertIn("personal: 10% used", output.getvalue())

    CMUX_HOOKS = ["--enable", "hooks", "--dangerously-bypass-hook-trust",
                  "-c", "hooks.SessionStart=[{hooks=[{type=\"command\",command='''/h/start.sh''',timeout=120000}]}]",
                  "-c", "hooks.Stop=[{hooks=[{type=\"command\",command='''/h/stop.sh''',timeout=120000}]}]"]

    def test_status_through_the_cmux_wrapper_shows_status(self):
        """cmux 래퍼가 훅 옵션을 앞에 붙여도 --account-status는 상태 명령으로 처리한다."""
        with patch.object(account_launch, "show_status", return_value=0) as status, \
             patch.object(account_launch, "launch_automatic") as automatic:
            self.assertEqual(launcher.main([*self.CMUX_HOOKS, "--account-status"]), 0)

        status.assert_called_once_with(DEFAULT_SETTINGS)
        automatic.assert_not_called()

    def test_registration_through_the_cmux_wrapper_records_the_login(self):
        """cmux 래퍼를 거친 --account-register도 등록 요청으로 처리한다."""
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(account_launch, "RUNTIME", Path(directory)), \
             patch.object(account_launch, "credentials", return_value={"chatgptAccountId": "workspace"}), \
             patch.object(account_launch, "registered_accounts"), \
             patch.object(account_launch, "launch_automatic") as automatic:
            self.assertEqual(launcher.main([*self.CMUX_HOOKS, "--account-register", "company"]), 0)
            saved = json.loads((Path(directory) / "profile-registration-company.json").read_text())

        self.assertEqual(saved["account_id"], "workspace")
        automatic.assert_not_called()

    def test_cmux_permission_hook_skips_auto_review_turns(self):
        """cmux 래퍼가 붙인 PermissionRequest 훅 명령만 검토자 필터 뒤로 옮겨, auto_review 대화의 승인 요청은 cmux 훅에 가지 않는다."""
        with tempfile.TemporaryDirectory() as directory:
            permission, launched = self.launch_with_cmux_permission_hook(directory)
            routed = launched.pop(len(self.CMUX_HOOKS) + 1)

            reached = [self.cmux_hook_reached(directory, routed, reviewer) for reviewer in ("auto_review", "user")]

            self.assertEqual(routed.replace(routed.split("'''")[1], str(Path(directory, "cmux-hook.sh"))), permission)
        self.assertEqual(reached, [False, True])
        self.assertEqual(launched, [*self.CMUX_HOOKS, "-c", "exec", "hi"])

    def test_cmux_permission_hook_runs_without_the_filter_file(self):
        """실행 중인 세션의 필터 파일을 열 수 없으면, Codex가 승인 거절로 읽는 종료 코드 2 대신 cmux 훅을 바로 부른다."""
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(launcher, "__file__", str(Path(directory, "moved", "codex", "account-switcher", "launcher.py"))):
            _, launched = self.launch_with_cmux_permission_hook(directory)

            reached = self.cmux_hook_reached(directory, launched[len(self.CMUX_HOOKS) + 1], "auto_review")

        self.assertTrue(reached)

    def launch_with_cmux_permission_hook(self, directory):
        """입력을 received.json에 적는 cmux 훅을 PermissionRequest 옵션으로 붙여 실행기를 돌리고, 그 옵션과 실행기가 넘긴 인자를 돌려준다."""
        hook = Path(directory, "cmux-hook.sh")
        hook.write_text(f'#!/bin/sh\ncat > "{Path(directory, "received.json")}"\n')
        hook.chmod(0o755)
        permission = f"hooks.PermissionRequest=[{{hooks=[{{type=\"command\",command='''{hook}''',timeout=120000}}]}}]"
        with patch.dict(launcher.os.environ, {"CODEX_HOME": "/chosen"}), \
             patch.object(launcher.os, "execv", side_effect=SystemExit) as run:
            with self.assertRaises(SystemExit):
                launcher.main([*self.CMUX_HOOKS, "-c", permission, "exec", "hi"])
        return permission, run.call_args.args[1][1:]

    @staticmethod
    def cmux_hook_reached(directory, routed, reviewer):
        """바뀐 PermissionRequest 명령을 셸로 실행해, 마지막 turn_context 검토자가 reviewer인 대화에서 cmux 훅이 입력을 받았는지 돌려준다."""
        received, transcript = Path(directory, "received.json"), Path(directory, "rollout.jsonl")
        received.unlink(missing_ok=True)
        transcript.write_text(json.dumps({"type": "turn_context", "payload": {"approvals_reviewer": reviewer}}))
        subprocess.run(["sh", "-c", routed.split("'''")[1]], input=json.dumps({"transcript_path": str(transcript)}).encode(),
                       check=True, timeout=10)
        return received.exists()

    def test_explicit_home_is_preserved(self):
        with patch.dict(launcher.os.environ, {"CODEX_HOME": "/chosen"}), \
             patch.object(launcher.os, "execv", side_effect=SystemExit) as run:
            with self.assertRaises(SystemExit):
                launcher.main(["resume", "my-thread"])
        self.assertEqual(run.call_args.args[1][1:], ["resume", "my-thread"])

    def test_codex_inside_an_automatic_session_chooses_a_saved_login(self):
        """자동 세션의 셸이 물려받은 공유 서버 홈(로그인 없음)은 명시한 홈으로 보지 않고 계정을 고른다."""
        def sample(_state, _settings, *, observed_ids, unusable):
            observed_ids.update(company='company', personal='personal')
            return {'company': 5, 'personal': 5}
        with patch.dict(launcher.os.environ, {"CODEX_HOME": str(account_launch.RUNTIME)}, clear=True), \
             patch.object(Path, "is_file", return_value=True), \
             patch.object(account_launch, 'credentials', return_value={'chatgptAccountId': 'company'}), \
             patch.object(account_launch, "direct_usages", side_effect=sample), \
             patch.object(launcher.os, "execv", side_effect=AssertionError("ran on the server home")), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run, \
             redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                launcher.main(["exec", "review this"])

        self.assertEqual(run.call_args.args[1][1:], ["exec", "review this"])
        self.assertEqual(run.call_args.args[2]["CODEX_HOME"], str(DEFAULT_SETTINGS.homes["company"]))

    def test_commands_that_skip_account_selection_do_not_pass_on_the_shared_server_home(self):
        """자동 세션의 셸은 공유 서버의 CODEX_HOME을 물려받는다. 그 셸에서 실행한 codex --oss, --help, --remote는 계정을
        고르지 않으므로 그 홈을 넘기지 않고, 터미널에서 실행한 것과 같은 홈을 쓴다."""
        for arguments in (["--oss", "exec", "hi"], ["--help"], ["--remote", "ws://127.0.0.1:1"]):
            with self.subTest(arguments=arguments), \
                 patch.dict(launcher.os.environ, {"CODEX_HOME": str(launcher.RUNTIME), "LANG": "C"}, clear=True), \
                 patch.object(launcher.os, "execv", side_effect=AssertionError("ran on the shared server home")), \
                 patch.object(launcher.os, "execve", side_effect=SystemExit) as run:
                with self.assertRaises(SystemExit):
                    launcher.main(arguments)

                self.assertEqual(run.call_args.args[1][1:], arguments)
                self.assertEqual(run.call_args.args[2], {"LANG": "C"})

    def test_explicit_home_runs_even_with_broken_switcher_settings(self):
        """CODEX_HOME을 직접 준 실행은 전환기 설정을 읽지 않으므로 설정이 잘못돼도 막히지 않는다."""
        broken = UsageUnavailable("Invalid switcher setting: threshold (a number from 1 to 100)")
        with patch.object(account_launch, "load_settings", side_effect=broken), \
             patch.dict(launcher.os.environ, {"CODEX_HOME": "/chosen"}), \
             patch.object(launcher.os, "execv", side_effect=SystemExit) as run:
            with self.assertRaises(SystemExit):
                launcher.main(["resume", "my-thread"])

        self.assertEqual(run.call_args.args[1][1:], ["resume", "my-thread"])

    def test_company_management_does_not_query_or_select_personal(self):
        with patch.dict(launcher.os.environ, {}, clear=True), \
             patch.object(Path, "is_file", return_value=True), \
             patch.object(account_launch, "direct_usages") as query, \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run:
            with self.assertRaises(SystemExit):
                launcher.main(["login", "status"])
        query.assert_not_called()
        self.assertEqual(run.call_args.args[2]["CODEX_HOME"], str(DEFAULT_SETTINGS.homes["company"]))

    def test_resume_uses_same_automatic_runtime_history(self):
        with patch.dict(launcher.os.environ, {}, clear=True), \
             patch.object(account_launch, "launch_automatic", return_value=0) as run:
            self.assertEqual(launcher.main(["resume", "--last"]), 0)
        run.assert_called_once_with(["resume", "--last"], DEFAULT_SETTINGS)

    def test_full_company_falls_back_without_rewriting_credentials(self):
        def sample(_state, _settings, *, observed_ids, unusable):
            observed_ids.update(company='company', personal='personal')
            return {'company': 90, 'personal': 5}
        with patch.dict(launcher.os.environ, {}, clear=True), \
             patch.object(account_launch, "load", return_value={}), \
             patch("service.running", return_value=False), \
             patch.object(Path, "is_file", return_value=True), \
             patch.object(account_launch, 'credentials', return_value={'chatgptAccountId': 'personal'}), \
             patch.object(account_launch, "direct_usages", side_effect=sample), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run:
            with self.assertRaises(SystemExit):
                launcher.main(["--cd", "/project", "exec", "do work"])
        self.assertEqual(run.call_args.args[1][1:], ["--cd", "/project", "exec", "do work"])
        self.assertEqual(run.call_args.args[2]["CODEX_HOME"], str(DEFAULT_SETTINGS.homes["personal"]))

    def test_plugin_app_server_starts_on_the_account_the_usage_rule_selects(self):
        """Claude 플러그인이 띄우는 app-server도 회사가 기준 이상이면 개인 계정으로 시작한다."""
        def sample(_state, _settings, *, observed_ids, unusable):
            observed_ids.update(company='company', personal='personal')
            return {'company': 100, 'personal': 5}
        with patch.dict(launcher.os.environ, {}, clear=True), \
             patch.object(account_launch, "load", return_value={}), \
             patch("service.running", return_value=False), \
             patch.object(Path, "is_file", return_value=True), \
             patch.object(account_launch, 'credentials', return_value={'chatgptAccountId': 'personal'}), \
             patch.object(account_launch, "direct_usages", side_effect=sample), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run, \
             redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                launcher.main(["app-server"])

        self.assertEqual(run.call_args.args[1][1:], ["app-server"])
        self.assertEqual(run.call_args.args[2]["CODEX_HOME"], str(DEFAULT_SETTINGS.homes["personal"]))

    def test_exec_uses_a_supervisor_reading_still_inside_its_policy_interval(self):
        """감독의 마지막 조회가 정책 간격 안이면 exec는 새 조회를 요청하지 않고 그 값으로 고른다."""
        now = 1_000_000.0
        state = {"next_check_at": now + 300, "errors": {}, "accounts": {
            "company": {"used_percent": 95, "account_id": "company"},
            "personal": {"used_percent": 5, "account_id": "personal"}}}
        with patch.dict(launcher.os.environ, {}, clear=True), \
             patch.object(account_launch, "load", return_value=state), \
             patch("service.running", return_value=True), \
             patch.object(account_launch.time, "time", return_value=now), \
             patch.object(account_launch, "save", side_effect=AssertionError("requested a fresh reading")), \
             patch.object(Path, "is_file", return_value=True), \
             patch.object(account_launch, 'credentials', return_value={'chatgptAccountId': 'personal'}), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run, \
             redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                launcher.main(["exec", "do work"])

        self.assertEqual(run.call_args.args[2]["CODEX_HOME"], str(DEFAULT_SETTINGS.homes["personal"]))

    def test_interactive_session_uses_automatic_runtime(self):
        with patch.dict(launcher.os.environ, {}, clear=True), \
             patch.object(account_launch, "launch_automatic", return_value=0) as run:
            self.assertEqual(launcher.main(["--model", "chosen-model"]), 0)
        run.assert_called_once_with(["--model", "chosen-model"], DEFAULT_SETTINGS)

    def test_automatic_session_runs_in_the_terminal_directory(self):
        with patch("service.ensure", return_value={"active": "company"}), \
             patch.dict(launcher.os.environ, {}, clear=True), \
             patch.object(launcher.os, "getcwd", return_value="/project"), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run:
            with self.assertRaises(SystemExit):
                account_launch.launch_automatic(["fix the bug"])
        self.assertEqual(run.call_args.args[1][1:],
                         ["--remote", "unix://" + str(SOCKET), "-C", "/project", "fix the bug"])

    def test_resumed_or_forked_conversation_keeps_its_recorded_directory(self):
        """resume과 fork에는 지금 폴더를 -C로 붙이지 않아 대화가 기록된 폴더(워크트리)를 쓴다."""
        for arguments in (["resume", "019a-session-id"], ["resume", "--last"], ["fork", "--last"]):
            with self.subTest(arguments=arguments), \
                 patch("service.ensure", return_value={"active": "company"}), \
                 patch.dict(launcher.os.environ, {}, clear=True), \
                 patch.object(launcher.os, "getcwd", return_value="/main-tree"), \
                 patch.object(launcher.os, "execve", side_effect=SystemExit) as run:
                with self.assertRaises(SystemExit):
                    account_launch.launch_automatic(arguments)

                self.assertEqual(run.call_args.args[1][1:], ["--remote", "unix://" + str(SOCKET), *arguments])

    def test_directory_given_by_the_user_is_kept(self):
        with patch("service.ensure", return_value={"active": "company"}), \
             patch.dict(launcher.os.environ, {}, clear=True), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run:
            with self.assertRaises(SystemExit):
                account_launch.launch_automatic(["--cd", "/chosen"])
        self.assertEqual(run.call_args.args[1][1:], ["--remote", "unix://" + str(SOCKET), "--cd", "/chosen"])

    def test_session_in_a_cmux_tab_passes_the_tab_to_its_shell_commands(self):
        with patch("quota_dialogs.start_watcher") as watch, \
             patch("service.ensure", return_value={"active": "company"}), \
             patch.dict(launcher.os.environ, {"CMUX_SURFACE_ID": "SURFACE-1",
                                              "CMUX_SOCKET_CAPABILITY": "v1.CAP"}, clear=True), \
             patch.object(launcher.os, "getpid", return_value=4321), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run:
            with self.assertRaises(SystemExit):
                account_launch.launch_automatic(["--cd", "/chosen"])
        watch.assert_called_once_with()
        self.assertEqual(run.call_args.args[1][1:], [
            "--remote", "unix://" + str(SOCKET),
            "-c", 'shell_environment_policy.set.CMUX_SURFACE_ID="SURFACE-1"',
            "-c", 'shell_environment_policy.set.CMUX_SOCKET_CAPABILITY="v1.CAP"',
            "-c", 'shell_environment_policy.set.CMUX_CODEX_PID="4321"',
            "--cd", "/chosen",
        ])

    def test_shell_commands_get_the_terminal_context_but_not_its_secrets(self):
        """셸 명령은 터미널의 PATH와 가상환경·클라우드·클러스터 선택을 받고, 비밀 이름의 변수는 이름만 알린다."""
        terminal = {"PATH": "/venv/bin:/usr/bin", "VIRTUAL_ENV": "/venv", "AWS_PROFILE": "staging",
                    "KUBECONFIG": "/kube/config", "GITHUB_TOKEN": "hidden", "AWS_SECRET_ACCESS_KEY": "hidden",
                    "LESS": "-R"}
        notice = StringIO()
        with patch("service.ensure", return_value={"active": "company"}), \
             patch.dict(launcher.os.environ, terminal, clear=True), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run, \
             redirect_stderr(notice):
            with self.assertRaises(SystemExit):
                account_launch.launch_automatic(["--cd", "/chosen"])

        self.assertEqual(run.call_args.args[1][1:], [
            "--remote", "unix://" + str(SOCKET),
            "-c", 'shell_environment_policy.set.PATH="/venv/bin:/usr/bin"',
            "-c", 'shell_environment_policy.set.VIRTUAL_ENV="/venv"',
            "-c", 'shell_environment_policy.set.AWS_PROFILE="staging"',
            "-c", 'shell_environment_policy.set.KUBECONFIG="/kube/config"',
            "--cd", "/chosen",
        ])
        self.assertIn("AWS_SECRET_ACCESS_KEY, GITHUB_TOKEN", notice.getvalue())
        self.assertNotIn("hidden", notice.getvalue())

    @unittest.skipIf(sys.version_info < (3, 11), 'tomllib은 3.11부터 표준 라이브러리에 있다')
    def test_shell_context_values_reach_the_server_unchanged(self):
        """터미널 경로에 이모지, 한글, 따옴표, 역슬래시, DEL이 있어도 서버가 -c 값을 TOML로 읽은 셸 변수는 터미널 값과 같다."""
        import tomllib
        terminal = {"PATH": '/Users/me/🐍 프로젝트/"v"\\bin:/usr/bin', "VIRTUAL_ENV": "/Users/me/🐍 프로젝트\x7f"}
        with patch("service.ensure", return_value={"active": "company"}), \
             patch.dict(launcher.os.environ, terminal, clear=True), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run, \
             redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                account_launch.launch_automatic([])

        prefix = "shell_environment_policy.set."
        sent = dict(argument.removeprefix(prefix).split("=", 1)
                    for argument in run.call_args.args[1] if argument.startswith(prefix))
        self.assertEqual({name: tomllib.loads(f"value = {value}")["value"] for name, value in sent.items()}, terminal)

    def test_codex_tool_commands_run_on_the_company_login_instead_of_the_shared_server(self):
        """자동 경로는 TUI 명령만 받고, Codex의 다른 하위 명령은 --remote 없이 회사 로그인으로 실행한다."""
        for arguments in (["execpolicy", "check", "rule"], ["git-credential", "get"],
                          ["responses-api-proxy"], ["tcp-tunnel", "--port", "22"]):
            with self.subTest(arguments=arguments), \
                 patch.dict(launcher.os.environ, {}, clear=True), \
                 patch.object(account_launch, "launch_automatic") as automatic, \
                 patch.object(launcher.os, "execve", side_effect=SystemExit) as run, \
                 redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit):
                    launcher.main(arguments)

                automatic.assert_not_called()
                self.assertEqual(run.call_args.args[1][1:], arguments)
                self.assertEqual(run.call_args.args[2]["CODEX_HOME"], str(DEFAULT_SETTINGS.homes["company"]))

    def test_cloud_tasks_and_their_apply_use_the_same_announced_account(self):
        """codex cloud와 apply는 사용률과 관계없이 같은 회사 계정을 쓰고 그 계정을 알린다."""
        for arguments in (["cloud"], ["apply", "task-1"]):
            notice = StringIO()
            with self.subTest(arguments=arguments), \
                 patch.dict(launcher.os.environ, {}, clear=True), \
                 patch.object(account_launch, "direct_usages") as query, \
                 patch.object(launcher.os, "execve", side_effect=SystemExit) as run, \
                 redirect_stderr(notice):
                with self.assertRaises(SystemExit):
                    launcher.main(arguments)

                query.assert_not_called()
                self.assertEqual(run.call_args.args[2]["CODEX_HOME"], str(DEFAULT_SETTINGS.homes["company"]))
                self.assertIn("company", notice.getvalue())

    def test_session_store_commands_reach_the_automatic_sessions(self):
        """archive·delete·unarchive·queue는 자동 세션 기록을 가진 공유 서버로 보낸다."""
        with tempfile.TemporaryDirectory() as directory, \
             patch("runtime.SOCKET", Path(directory) / "auto.sock") as shared, \
             patch("service.ensure", return_value={"active": "company"}) as ensure, \
             patch.dict(launcher.os.environ, {}, clear=True), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run, \
             redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                launcher.main(["-c", "model=chosen", "archive", "my-session"])

        ensure.assert_called_once()
        self.assertEqual(run.call_args.args[1][1:], [
            "-c", "model=chosen", "archive", "--remote", "unix://" + str(shared), "my-session"])
        self.assertEqual(run.call_args.args[2]["CODEX_HOME"], str(account_launch.RUNTIME))

    def test_session_store_command_waits_for_an_account_switch_to_finish(self):
        """중계기를 거치지 않는 queue도 감독이 계정을 바꾸는 동안에는 공유 서버에 보내지 않고 전환이 끝난 뒤 보낸다."""
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory) / 'auto.sock'
            gate = shared.with_name(base.SWITCH_GATE)
            base.save({'pid': os.getpid(), 'expires_at': time.time() + 60}, gate)
            marked_at_send = []
            def send(*arguments):
                marked_at_send.append(gate.exists())
                raise SystemExit
            with patch("service.ensure", return_value={"active": "company"}), \
                 patch("runtime.SOCKET", shared), \
                 patch.dict(launcher.os.environ, {}, clear=True), \
                 patch.object(launcher.os, "execve", side_effect=send), \
                 patch("account_launch.time.sleep", side_effect=lambda _: gate.unlink()), \
                 redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit):
                    launcher.main(["queue", "--resume", "my-session", "next step"])

        self.assertEqual(marked_at_send, [False])

    def test_session_store_command_for_a_chosen_account_uses_that_home(self):
        """계정을 고른 archive는 그 계정 홈의 기록을 다룬다."""
        with patch.dict(launcher.os.environ, {"CODEX_ACCOUNT": "company"}, clear=True), \
             patch.object(launcher.os, "execve", side_effect=SystemExit) as run:
            with self.assertRaises(SystemExit):
                launcher.main(["archive", "my-session"])

        self.assertEqual(run.call_args.args[1][1:], ["archive", "my-session"])
        self.assertEqual(run.call_args.args[2]["CODEX_HOME"], str(DEFAULT_SETTINGS.homes["company"]))

    def test_options_the_shared_server_rejects_start_a_session_on_the_selected_account(self):
        """--add-dir나 writable_roots 덮어쓰기는 공유 서버가 거부하므로 고른 계정의 일반 세션으로 연다."""
        def sample(_state, _settings, *, observed_ids, unusable):
            observed_ids.update(company='company', personal='personal')
            return {'company': 5, 'personal': 5}
        for arguments in (["--add-dir", "/other"], ["--add-dir=/other"],
                          ["-c", 'sandbox_workspace_write.writable_roots=["/other"]']):
            notice = StringIO()
            with self.subTest(arguments=arguments), \
                 patch.dict(launcher.os.environ, {}, clear=True), \
                 patch.object(Path, "is_file", return_value=True), \
                 patch.object(account_launch, 'credentials', return_value={'chatgptAccountId': 'company'}), \
                 patch.object(account_launch, "direct_usages", side_effect=sample), \
                 patch.object(account_launch, "launch_automatic") as automatic, \
                 patch.object(launcher.os, "execve", side_effect=SystemExit) as run, \
                 redirect_stderr(notice):
                with self.assertRaises(SystemExit):
                    launcher.main(arguments)

                automatic.assert_not_called()
                self.assertEqual(run.call_args.args[1][1:], arguments)
                self.assertEqual(run.call_args.args[2]["CODEX_HOME"], str(DEFAULT_SETTINGS.homes["company"]))
                self.assertIn("shared server", notice.getvalue())

    def test_reopening_an_automatic_session_with_an_option_the_shared_server_rejects_stops_with_guidance(self):
        """자동 세션 기록은 공유 서버에만 있으므로, 그 서버가 받지 않는 옵션이나 --no-daemon을 준 resume·fork는 그 기록이
        없는 계정 홈으로 열지 않고 옵션을 알려 주며 멈춘다."""
        for arguments in (["resume", "--add-dir", "/other", "my-session"], ["fork", "--no-daemon", "my-session"]):
            with self.subTest(arguments=arguments), \
                 patch.dict(launcher.os.environ, {}, clear=True), \
                 patch.object(account_launch, "launch_automatic") as automatic, \
                 patch.object(account_launch, "direct_usages", side_effect=AssertionError("chose an account")), \
                 patch.object(launcher.os, "execve", side_effect=SystemExit) as run:
                with self.assertRaises(UsageUnavailable) as stopped:
                    launcher.main(arguments)

                automatic.assert_not_called()
                run.assert_not_called()
                self.assertIn(arguments[1], str(stopped.exception))

    def test_management_after_global_options_is_recognized(self):
        self.assertFalse(account_launch.interactive(["-c", "model=chosen", "login", "status"]))
        self.assertFalse(account_launch.interactive(["--cd=/project", "exec", "do work"]))


class TerminalVersionTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        cask = root / "Caskroom" / "codex"
        self.installed = cask / "0.170.0" / "bin" / "codex"
        self.previous = cask / "0.169.0" / "bin" / "codex"
        for cli in (self.installed, self.previous):
            cli.parent.mkdir(parents=True)
            cli.touch(mode=0o700)
        link = root / "codex"
        link.symlink_to(self.installed)
        stack.enter_context(patch.object(account_launch, "BINARY", link))
        stack.enter_context(patch.object(account_launch, "RUNTIME", root / "auto"))
        self.connection = stack.enter_context(patch.object(account_launch, "UnixWebSocket")).return_value
        stack.enter_context(patch("service.ensure", return_value={"active": "company"}))
        stack.enter_context(patch.dict(launcher.os.environ, {"CODEX_IDLE_SECONDS": "0"}, clear=True))
        self.run = stack.enter_context(patch.object(launcher.os, "execve", side_effect=SystemExit))

    def launched(self, version, arguments):
        self.connection.messages.return_value = [
            json.dumps({"id": 1, "result": {"userAgent": f"codex/{version} (macOS)"}}).encode()
        ]
        with self.assertRaises(SystemExit):
            account_launch.launch_automatic(arguments)
        executable, argv, _ = self.run.call_args.args
        self.assertEqual(argv[0], executable)
        return Path(executable)

    def test_terminal_tracks_the_live_server_across_a_homebrew_upgrade_and_restart(self):
        """새 대화와 resume은 구형 서버에 맞추고 서버가 교체되면 새 CLI를 쓴다."""
        self.assertEqual(self.launched("0.169.0", []), self.previous)
        self.assertEqual(self.run.call_args.args[1][1:3], ["-c", "check_for_update_on_startup=false"])
        saved = account_launch.RUNTIME / "app-server-packages" / "0.169.0" / "bin" / "codex"
        saved.parent.mkdir(parents=True)
        self.previous.rename(saved)
        self.assertEqual(self.launched("0.169.0", ["resume", "--last"]), saved)
        self.assertEqual(self.run.call_args.args[1][1:3], ["-c", "check_for_update_on_startup=false"])
        self.assertEqual(self.launched("0.170.0", []), self.installed)
        self.assertNotIn("check_for_update_on_startup=false", self.run.call_args.args[1])

    def test_version_the_supervisor_reported_needs_no_extra_server_connection(self):
        """감독이 알려 준 서버 버전이 있으면 새 연결로 initialize하지 않고 그 버전의 CLI를 고른다."""
        with patch("service.ensure", return_value={"active": "company", "runtime_version": "0.169.0"}), \
             redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                account_launch.launch_automatic([])

        self.assertEqual(Path(self.run.call_args.args[0]), self.previous)
        account_launch.UnixWebSocket.assert_not_called()

    def test_current_server_uses_homebrew_for_future_updates(self):
        """같은 버전 보관본이 있어도 Homebrew 설치를 인식하는 CLI로 새 업데이트를 확인한다."""
        cached = account_launch.RUNTIME / "app-server-packages" / "0.170.0" / "bin" / "codex"
        cached.parent.mkdir(parents=True)
        cached.touch(mode=0o700)

        self.assertEqual(self.launched("0.170.0", []), self.installed)
        self.assertNotIn("check_for_update_on_startup=false", self.run.call_args.args[1])

    def test_unavailable_version_or_package_keeps_the_installed_cli_usable(self):
        """소켓 조회 실패나 이전 패키지 부재에도 기존 CLI로 resume을 열 수 있다."""
        self.assertEqual(self.launched("0.168.0", ["resume"]), self.installed)
        self.assertNotIn("check_for_update_on_startup=false", self.run.call_args.args[1])
        for failure in (TimeoutError(), EOFError()):
            with self.subTest(failure=failure):
                self.connection.messages.side_effect = failure
                self.assertEqual(self.launched("0.169.0", ["resume"]), self.installed)
                self.connection.close.assert_called()


class ProtocolTest(unittest.TestCase):
    def test_real_subprocess_handshake_and_notification_handling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "auth.json").write_text("{}")
            fake = root / "codex"
            fake.write_text("#!" + sys.executable + "\n" + '''import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "initialize":
        print('{"id":1,"result":{}}', flush=True)
    elif message["method"] == "account/rateLimits/read":
        print('{"method":"account/updated","params":{}}', flush=True)
        print('{"id":2,"result":{"accountId":"fixture","rateLimits":{"primary":{"usedPercent":42}}}}', flush=True)
''')
            fake.chmod(0o700)
            with patch('usage.credentials', return_value={'chatgptAccountId': 'fixture', 'accessToken': 'fixture'}):
                # 실제 하위 프로세스라 기계가 잠깐 바쁘면 2초 안에 뜨지 않는다. 제품과 같은 기본 제한 시간(20초)을 쓴다.
                self.assertEqual(read_usage(fake, root), 42)

    def fake_server(self, root, on_usage):
        login(root, 'fixture')
        fake = root / 'codex'
        fake.write_text('#!' + sys.executable + '\n' + '''import json, os, sys, time
from pathlib import Path
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "initialize":
        print('{"id":1,"result":{}}', flush=True)
    elif message["method"] == "account/rateLimits/read":
''' + on_usage)
        fake.chmod(0o700)
        return fake

    def test_slow_direct_lookup_uses_the_late_answer_instead_of_stopping_the_server(self):
        """직접 조회가 시간을 넘겨도 서버를 바로 끝내지 않고, 갱신을 마친 서버의 늦은 답을 쓴다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = self.fake_server(root, '''        time.sleep(1)
        print('{"id":2,"result":{"accountId":"fixture","rateLimits":{"primary":{"usedPercent":42}}}}', flush=True)
''')
            with patch('usage.ANSWER_GRACE', 10), redirect_stderr(StringIO()):
                self.assertEqual(read_usage(fake, root, timeout=.2), 42)

    def test_direct_usage_without_an_account_id_is_identified_by_account_read(self):
        """직접 조회의 사용량 응답에 accountId가 없으면 같은 서버의 account/read workspace로 확인한다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = self.fake_server(root, '''        print('{"id":2,"result":{"accountId":null,"rateLimits":{"primary":{"usedPercent":42}}}}', flush=True)
    elif message["method"] == "account/read":
        print(json.dumps({"id": message["id"], "result": {"account": {"type": "chatgpt"},
              "workspaceRouting": {"chatgptAccountId": "fixture"}}}), flush=True)
''')
            # 실제 하위 프로세스라 기계가 잠깐 바쁘면 2초 안에 뜨지 않는다. 제품과 같은 기본 제한 시간(20초)을 쓴다.
            self.assertEqual(read_usage(fake, root), 42)

    def test_direct_lookup_stops_waiting_once_the_server_saves_a_refreshed_login(self):
        """답을 기다리는 동안 서버가 새 로그인을 저장하면 더 기다리지 않고 정리한다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = self.fake_server(root, '''        auth = Path(os.environ["CODEX_HOME"]) / "auth.json"
        saved = json.loads(auth.read_text())
        saved["tokens"]["access_token"] += "-rotated"
        auth.write_text(json.dumps(saved))
        time.sleep(30)
''')
            started = time.monotonic()
            with patch('usage.ANSWER_GRACE', 20), redirect_stderr(StringIO()), \
                    self.assertRaisesRegex(UsageUnavailable, 'timed out'):
                read_usage(fake, root, timeout=.2)

        self.assertLess(time.monotonic() - started, 10)


if __name__ == "__main__":
    unittest.main()
import copy
