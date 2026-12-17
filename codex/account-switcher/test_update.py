from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from test_profiles import use_test_subscriptions as setUpModule
from unittest.mock import Mock, patch

import account_launch
import launcher
from policy import UsageUnavailable
from profiles import DEFAULT_SETTINGS
from rpc import RpcRejected
import supervisor
from runtime import Runtime
from test_runtime import SynchronousExecutor


class UpdateTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.installed = root / "Caskroom" / "codex" / "0.170.0" / "bin" / "codex"
        self.installed.parent.mkdir(parents=True)
        self.installed.touch()
        self.runtime = Runtime({"company": Mock()}, home=root, binary=self.installed)
        self.runtime.pid = 321
        self.runtime.pid_start = "original"
        self.runtime.active = "company"
        self.runtime.client = Mock(closed=False)
        stack.enter_context(patch.object(self.runtime, "observe_account"))
        stack.enter_context(patch("runtime.Rpc")).return_value.version = "0.170.0"
        self.peer = stack.enter_context(patch("runtime.peer_process", return_value=(321, "original")))
        self.threads = stack.enter_context(patch("runtime.loaded_threads", return_value=[]))
        self.signal = stack.enter_context(patch("runtime.os.kill"))
        stack.enter_context(patch('runtime.verify_staged_login'))
        self.stage = stack.enter_context(patch("runtime.preserve_server_package"))
        stack.enter_context(patch("runtime.UPGRADE_STAGING", SynchronousExecutor()))
        # 감독 재시작(run_runtimes)이 첫 조회 전에 보는 전원 상태가 이 Mac의 pmset에 따라 달라지지 않게 한다.
        stack.enter_context(patch("supervisor.system_awake", return_value=True))
        self.state = {"runtime_version": "0.169.0"}

    def test_candidate_server_is_verified_outside_the_supervisor_loop(self):
        """새 버전 후보 서버를 띄워 확인하는 동안(initialize 최대 30초) 감독 루프는 기다리지 않고, 확인이 끝나면 교체를 이어 간다."""
        started, release = threading.Event(), threading.Event()
        probe = Mock(version="0.170.0")

        def start_probe(*_):
            started.set()
            release.wait(5)
            return probe

        with ThreadPoolExecutor(max_workers=1) as staging, patch("runtime.UPGRADE_STAGING", staging), \
                patch("runtime.Rpc", side_effect=start_probe):
            began = time.monotonic()
            first = self.runtime.drain_for_upgrade(self.installed)
            waited = time.monotonic() - began
            self.assertTrue(started.wait(5))
            release.set()
            self.runtime.upgrade_staging[1].result(timeout=5)
            second = self.runtime.drain_for_upgrade(self.installed)

        self.assertEqual((first, second), (False, True))
        self.assertLess(waited, .5)
        self.signal.assert_called_once_with(321, signal.SIGHUP)

    def test_current_release_needs_no_thread_queries_or_signals(self):
        self.state["runtime_version"] = "0.170.0"
        supervisor.check_upgrade(self.runtime, self.state)
        self.threads.assert_not_called()
        self.signal.assert_not_called()

    def test_busy_runtime_waits_then_drains_only_its_own_server(self):
        self.threads.return_value = [("t", {"status": {"type": "active"}})]
        supervisor.check_upgrade(self.runtime, self.state)
        self.assertEqual(self.state["upgrade_status"], "waiting_for_idle")
        self.signal.assert_not_called()

        self.threads.return_value = []
        self.runtime.client.request.return_value = {"thread": {"status": {"type": "notLoaded"}}, "data": [], "goal": None}
        supervisor.check_upgrade(self.runtime, self.state)
        self.assertEqual(self.state["upgrade_status"], "draining")
        self.stage.assert_called_once()
        self.signal.assert_called_once_with(321, signal.SIGHUP)

    def test_terminal_turn_started_during_the_update_check_postpones_the_drain(self):
        """업데이트 점검 동안 감독이 구독하지 않는 터미널 대화가 턴을 시작하면 SIGHUP 직전 재확인이 교체를 미룬다.
        그 턴이 drain 120초 뒤 끊기지 않게 한다."""
        scans = []
        def loaded(client, deadline=None, **kwargs):
            scans.append(deadline)
            return [] if len(scans) == 1 else [("terminal", {"status": {"type": "active"}})]
        self.threads.side_effect = loaded
        self.runtime.client.request.return_value = {"data": [], "goal": None}

        supervisor.check_upgrade(self.runtime, self.state)

        self.assertEqual(self.state["upgrade_status"], "waiting_for_idle")
        self.signal.assert_not_called()

    def test_update_waiting_on_a_busy_thread_checks_that_thread_first(self):
        """교체가 바쁜 대화 하나를 기다리는 동안 다음 점검은 그 대화부터 보고, 아직 바쁘면 다른 대화를 다시 읽지 않는다."""
        quiet = {"status": {"type": "idle"}}
        self.threads.return_value = [("first", quiet), ("second", quiet), ("busy", {"status": {"type": "active"}})]
        busy = [True]
        self.runtime.client.request.side_effect = lambda method, params: {
            "thread/read": {"thread": {"status": {"type": "active" if busy[0] else "idle"}}},
            "thread/goal/get": {"goal": None}}.get(method, {"data": []})

        supervisor.check_upgrade(self.runtime, self.state)
        self.runtime.client.request.reset_mock()
        supervisor.check_upgrade(self.runtime, self.state)
        recheck = [(call.args[0], call.args[1]["threadId"]) for call in self.runtime.client.request.call_args_list]
        busy[0] = False
        self.threads.return_value = [("first", quiet), ("second", quiet), ("busy", quiet)]
        supervisor.check_upgrade(self.runtime, self.state)

        self.assertEqual(recheck, [("thread/read", "busy")])
        # 전체 점검 두 번과 SIGHUP 직전 재확인 한 번
        self.assertEqual(self.threads.call_count, 3)
        self.assertEqual(self.state["upgrade_status"], "draining")

    def test_idle_thread_with_background_work_keeps_its_server(self):
        self.threads.return_value = [("t", {"status": {"type": "idle"}, "ephemeral": False})]
        self.runtime.client.request.return_value = {"data": ["terminal"]}
        supervisor.check_upgrade(self.runtime, self.state)
        self.assertEqual(self.state["upgrade_status"], "waiting_for_idle")
        self.signal.assert_not_called()

    def test_wrong_peer_or_unusable_package_leaves_server_running(self):
        self.peer.return_value = (777, "original")
        with self.assertRaises(UsageUnavailable):
            supervisor.check_upgrade(self.runtime, self.state)
        self.peer.return_value = (321, "original")
        self.runtime.prepared_upgrade = None
        self.stage.side_effect = OSError("disk full")
        with self.assertRaises(OSError):
            supervisor.check_upgrade(self.runtime, self.state)
        self.signal.assert_not_called()

    def test_ending_a_drain_interrupts_only_turns_still_running(self):
        self.threads.return_value = [(name, {"status": {"type": status}}) for name, status in (
            ("idle", "idle"), ("starting", "active"), ("done", "active"), ("watch", "active"), ("ended", "active"))]
        turns = {"starting": None, "done": {"id": "d", "status": "completed"},
                 "watch": {"id": "w", "status": "inProgress"}, "ended": {"id": "e", "status": "inProgress"}}

        def request(method, params):
            if params["threadId"] == "ended":
                raise RpcRejected("no active turn to interrupt")
            return {}
        self.runtime.client.request.side_effect = request

        with patch("runtime.newest_turn", side_effect=lambda _, thread_id: turns[thread_id]):
            interrupted = self.runtime.interrupt_running_turns()

        self.assertEqual(interrupted, [["watch", "w"]])
        self.assertEqual([call.args for call in self.runtime.client.request.call_args_list],
                         [("turn/interrupt", {"threadId": "watch", "turnId": "w"}),
                          ("turn/interrupt", {"threadId": "ended", "turnId": "e"})])

    def test_interrupted_turn_is_not_interrupted_again_and_only_its_thread_is_checked(self):
        """drain이 늦어져 다시 확인할 때는 interrupt를 보낸 대화만 thread/read로 보고, 아직 끝나지 않은 같은 턴에 interrupt를 다시 보내지 않는다."""
        self.threads.return_value = [("idle", {"status": {"type": "idle"}}), ("watch", {"status": {"type": "active"}})]
        turns = [{"id": "w", "status": "inProgress"}] * 2 + [{"id": "w", "status": "completed"}]
        self.runtime.client.request.side_effect = lambda method, params: (
            {"thread": {"status": {"type": "active"}}} if method == "thread/read" else {})

        with patch("runtime.newest_turn", side_effect=turns):
            results = [self.runtime.interrupt_running_turns() for _ in range(3)]

        self.assertEqual(results, [[["watch", "w"]], [], []])
        self.assertEqual(self.threads.call_count, 1)
        self.assertEqual([(call.args[0], call.args[1]["threadId"]) for call in self.runtime.client.request.call_args_list],
                         [("turn/interrupt", "watch"), ("thread/read", "watch"), ("thread/read", "watch")])
        self.assertEqual(self.runtime.interrupted_turns, {})

    def test_ending_a_drain_reconnects_a_closed_client_first(self):
        self.runtime.client.closed = True

        self.runtime.interrupt_running_turns()

        self.runtime.observe_account.assert_called_once_with()

    def test_ending_a_drain_on_another_server_interrupts_nothing(self):
        self.peer.return_value = (999, "replacement")

        with self.assertRaises(UsageUnavailable):
            self.runtime.interrupt_running_turns()

        self.runtime.client.request.assert_not_called()

    def test_unavailable_previous_login_defers_the_restart(self):
        self.runtime.profiles["company"].tokens.side_effect = UsageUnavailable("unavailable")
        with self.assertRaises(UsageUnavailable):
            supervisor.check_upgrade(self.runtime, self.state)
        self.signal.assert_not_called()

    def test_bare_update_runs_both_native_updaters_even_if_one_fails(self):
        with patch("account_launch.subprocess.run") as run, patch("account_launch.load", return_value={}), \
                patch("runtime.SOCKET", self.runtime.home / 'fixture-update.sock'), \
                patch.object(launcher, "RUNTIME", self.runtime.home):
            run.side_effect = [Mock(returncode=1), Mock(returncode=0)]
            self.assertNotEqual(launcher.main(["update"]), 0)
        self.assertEqual([str(call.args[0][0]) for call in run.call_args_list],
                         [str(account_launch.BINARY), str(Path.home() / ".local/bin/claude")])
        self.assertTrue(all(call.args[0][1:] == ["update"] for call in run.call_args_list))

    def test_both_zsh_commands_update_together_and_pass_other_arguments_unchanged(self):
        root = self.runtime.home
        rc = root / "mac/ai-cli-update.zsh"
        rc.parent.mkdir()
        shutil.copy(Path(__file__).resolve().parents[2] / "mac/ai-cli-update.zsh", rc)
        hook = root / "hook.zsh"
        hook.symlink_to(rc)
        entry = root / "codex/account-switcher/launcher.py"
        entry.parent.mkdir(parents=True)
        binaries = root / "bin"
        binaries.mkdir()
        for binary, label in [(entry, "both"), (binaries / "codex", "codex"), (binaries / "claude", "claude")]:
            binary.write_text(f'#!/bin/sh\nprintf "%s|" {label} "$@"\n')
            binary.chmod(0o700)
        result = subprocess.run(["/bin/zsh", "-f", "-c",
                                 'source "$1"; codex update; claude update; codex resume "a b"; claude update --help',
                                 "test", str(hook)], env=dict(os.environ, PATH=str(binaries)),
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "both|update|both|update|codex|resume|a b|claude|update|--help|")

    def test_pending_work_and_update_failures_have_distinct_results(self):
        state = {"runtime_version": "0.169.0", "upgrade_target": "0.170.0", "upgrade_status": "waiting_for_idle"}
        with patch.object(account_launch, "BINARY", self.installed), patch("service.running", return_value=True), \
                patch.object(account_launch, "load", return_value=state):
            self.assertTrue(account_launch.report_runtime_update())
            state["upgrade_error"] = "TimeoutError"
            self.assertFalse(account_launch.report_runtime_update())

    def test_thread_read_failure_does_not_hide_other_running_turns(self):
        self.threads.return_value = [(n, {'status': {'type': 'active'}}) for n in ('lost', 'active')]
        with patch('runtime.newest_turn', side_effect=[RpcRejected('read failed'),
                                                     {'id': 'turn', 'status': 'inProgress'}]):
            result = self.runtime.interrupt_running_turns()
        self.assertEqual(result, [['active', 'turn']])
        self.assertIn('lost', self.runtime.drain_errors)

    def test_server_that_exits_while_its_drain_is_verified_is_replaced_not_failed(self):
        """drain 신호를 보냈는지 남기지 않은 옛 감독의 상태(drain_signal_sent 없음)로 이어받은 서버가 drain을 마치고
        끝나면 비정상 종료로 보지 않고 새 서버로 바꾼다."""
        old, new = Mock(pid=101, pid_start="old", process=None), Mock(pid=202, pid_start="new")
        old.client.version, new.client.version = "0.169.0", "0.170.0"
        old.running.return_value = False
        state = {"runtime_pid": 101, "runtime_pid_start": "old", "upgrade_status": "draining",
                 "restore_account": "personal", "runtime_version": "0.169.0"}
        started, watch = [], supervisor.monitor
        def monitor(runtime, profiles, stop, state, first_usage):
            started.append((runtime.pid, state.get("upgrade_status")))
            return False if runtime is new else watch(runtime, profiles, stop, state, first_usage)

        with patch("supervisor.Runtime", side_effect=[old, new]), patch("supervisor.save"), \
                patch("supervisor.collect", return_value=({}, {})), patch.object(supervisor, "monitor", side_effect=monitor):
            supervisor.run_runtimes({}, Mock(**{"is_set.return_value": False}), state, DEFAULT_SETTINGS)

        self.assertEqual(started, [(101, "verifying_drain"), (202, None)])
        new.start.assert_called_once_with(restore_account="personal")

    def test_replacement_gets_the_account_of_the_drained_server(self):
        old, new = Mock(pid=101, pid_start="old", process=None), Mock(pid=202, pid_start="new")
        old.client.version, new.client.version = "0.169.0", "0.170.0"
        state = {"runtime_pid": 101, "runtime_pid_start": "old", "upgrade_status": "draining",
                 "drain_signal_sent": True, "restore_account": "personal"}
        calls = []

        def monitor(runtime, profiles, stop, state, first_usage):
            calls.append((runtime.pid, state.get("upgrade_status"), state["runtime_version"]))
            return runtime is old

        with patch("supervisor.Runtime", side_effect=[old, new]), patch("supervisor.save"), \
                patch("supervisor.collect", return_value=({}, {})), patch("supervisor.monitor", side_effect=monitor):
            supervisor.run_runtimes({}, Mock(**{"is_set.return_value": False}), state, DEFAULT_SETTINGS)

        self.assertEqual(calls, [(101, "draining", "0.169.0"), (202, None, "0.170.0")])
        new.start.assert_called_once_with(restore_account="personal")
        old.close.assert_called_once_with()

    def test_server_restarted_after_a_crash_logs_back_into_the_last_observed_account(self):
        """공유 서버가 비정상 종료돼 새 서버를 띄우면 직전에 쓰던 계정으로 먼저 로그인한다. 그래야 두 계정이 모두 기준 이상인 주간 막바지에도 전환 규칙이 그 계정을 유지한다."""
        replacement = Mock(pid=202, pid_start="new")
        replacement.client.version = "0.170.0"
        state = {"active": None, "last_observed_active": "personal",
                 "runtime_pid": 101, "runtime_pid_start": "crashed"}

        with patch("supervisor.Runtime", return_value=replacement), patch("supervisor.save"), \
                patch("supervisor.monitor", return_value=False):
            supervisor.run_runtimes({}, Mock(**{"is_set.return_value": False}), state, DEFAULT_SETTINGS)

        replacement.start.assert_called_once_with(restore_account="personal")

    def test_failed_recovery_of_the_previous_login_keeps_the_reason(self):
        """새 서버에 직전 계정을 되살리지 못하면 상태 명령에 보일 이유를 예외 이름과 함께 남긴다."""
        runtime = Runtime({"company": Mock()})
        runtime.restore_account = Mock(side_effect=UsageUnavailable("Updated runtime account did not match the previous account"))

        runtime.try_restore_account("company")

        self.assertEqual(runtime.restore_error,
                         "UsageUnavailable: Updated runtime account did not match the previous account")

    def test_replacement_restores_the_previous_login_without_a_new_account_selection(self):
        runtime = Runtime({"personal": Mock(account_id="same")})
        runtime.profiles["personal"].tokens.return_value = {}
        runtime.client = Mock(closed=False)
        runtime.client.request.side_effect = [
            {"account": None}, {}, {"account": {"type": "chatgpt"}, "workspaceRouting": {"chatgptAccountId": "same"}}
        ]
        runtime.restore_account("personal")
        self.assertEqual(runtime.active, "personal")
        runtime.profiles["personal"].usage.assert_not_called()
