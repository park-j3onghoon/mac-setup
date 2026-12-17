import os
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from test_profiles import use_test_subscriptions as setUpModule
from unittest.mock import Mock, patch

import account_launch
from base import SWITCH_GATE, SWITCH_HOLD_SECONDS
from policy import DEFAULT_POLICY, UsageUnavailable
from profiles import DEFAULT_SETTINGS
from rpc import RpcRejected
from runtime import CONTINUE_PROMPT, Runtime, all_idle, prepare_home
from state import accounts_to_read, file_identity, load, poll_delay, record, save, snapshot, wait_for_save
import service
import supervisor
from supervisor import monitor
from switchcore.policy import StrictPriorityPolicy
from switchcore.version import SWITCHER_VERSION


def usage(percent, resets, observed):
    return snapshot({"rateLimits": {"primary": {
        "usedPercent": percent, "resetsAt": resets, "windowDurationMins": 10080,
    }}}, observed_at=observed)


class SynchronousExecutor:
    """submit이 그 자리에서 실행해 끝난 Future를 돌려준다. 감독의 사용량 조회가 같은 반복에 반영된다."""

    def submit(self, function, *args, **kwargs):
        future = Future()
        try:
            future.set_result(function(*args, **kwargs))
        except Exception as error:
            future.set_exception(error)
        return future


def isolate_supervisor(test):
    """감독 루프 테스트가 이 Mac의 실제 전원 상태(pmset), 작업 스레드 순서, 실제 ~/.codex-auto 요청 파일에 따라
    달라지지 않게 한다."""
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    runtime = Path(folder.name)
    for patcher in (patch('supervisor.system_awake', return_value=True),
                    patch('supervisor.USAGE_LOOKUPS', SynchronousExecutor()),
                    patch('supervisor.RUNTIME', runtime),
                    patch('supervisor.DRAIN_REPORT', runtime / 'runtime-draining.json')):
        patcher.start()
        test.addCleanup(patcher.stop)


class StateTest(unittest.TestCase):
    def test_other_limits_are_kept_as_windows_with_their_resets(self):
        """구성원 지출 한도와 codex 밖 한도 버킷도 창으로 남겨 상태 파일에 보이고 그 초기화 직후 다시 조회한다."""
        result = {"rateLimitsByLimitId": {
            "codex": {"primary": {"usedPercent": 6, "resetsAt": 5000, "windowDurationMins": 300},
                      "individualLimit": {"remainingPercent": 40, "resetsAt": 9000}},
            "model_alias": {"limitId": "model_alias", "primary": {"usedPercent": 30, "resetsAt": 7000}}}}

        sample = snapshot(result, observed_at=1000)

        self.assertEqual({name: (window["used_percent"], window["resets_at"])
                          for name, window in sample["windows"].items()},
                         {"primary": (6, 5000), "individual": (60, 9000), "model_alias.primary": (30, 7000)})
        self.assertEqual(sample["used_percent"], 60)
        self.assertEqual(poll_delay({"company": sample}, "company", now=6800), 201)

    def test_reset_time_and_observation_are_preserved(self):
        value = usage(91, 200, 100)
        self.assertEqual(value["observed_at"], 100)
        self.assertEqual(value["windows"]["primary"]["resets_at"], 200)

    def test_elapsed_time_does_not_fabricate_a_reset(self):
        value = record(usage(91, 200, 100), usage(91, 200, 201))
        self.assertNotIn("last_reset_confirmed_at", value["windows"]["primary"])
        self.assertEqual(value["used_percent"], 91)

    def test_server_rollover_is_recorded_and_survives_next_poll(self):
        old = usage(91, 200, 100)
        new = record(old, usage(0, 1000, 201))
        again = record(new, usage(4, 1000, 250))
        self.assertEqual(again["windows"]["primary"]["last_reset_confirmed_at"], 201)

    def test_reset_triggers_earlier_check_without_past_time_busy_loop(self):
        self.assertEqual(poll_delay({"company": usage(91, 110, 100)}, now=100), 11)
        self.assertEqual(poll_delay({"company": usage(91, 90, 100)}, now=100), 60)

    def test_poll_interval_follows_the_active_account_headroom(self):
        later = 10_000_000
        for percent, seconds in ((20, 540), (61, 300), (80, 120), (88, 60)):
            with self.subTest(percent=percent):
                accounts = {"company": usage(percent, later, 100), "personal": usage(95, later, 100)}
                self.assertEqual(poll_delay(accounts, active="company", now=100), seconds)

    def test_every_account_past_the_threshold_waits_the_longest_interval(self):
        """두 계정이 모두 기준 이상이면 초기화 전에는 결정이 바뀌지 않아 가장 긴 간격(그보다 이른 초기화는 그때)으로 조회한다."""
        later = 10_000_000
        accounts = {"company": usage(100, later, 100), "personal": usage(94, later, 100)}

        delays = [poll_delay(accounts, active=active, now=100) for active in ("personal", "company")]

        self.assertEqual(delays, [540, 540])

    def test_blocked_active_account_is_checked_again_at_the_shortest_interval(self):
        """사용 차단을 받은 지금 계정은 창 사용률이 낮아도 가장 짧은 간격으로 다시 본다."""
        later = 10_000_000
        blocked = snapshot({"rateLimits": {"spendControlReached": True, "primary": {
            "usedPercent": 10, "resetsAt": later, "windowDurationMins": 10080}}}, observed_at=100)
        accounts = {"company": record(None, blocked), "personal": usage(20, later, 100)}

        delay = poll_delay(accounts, active="company", now=100)

        self.assertEqual((accounts["company"]["used_percent"], delay), (100, 60))

    def test_lookups_read_only_the_accounts_whose_reading_can_change_the_choice(self):
        """지금 계정과 우선 계정은 늘 읽고, 기준 아래인 우선 계정을 쓰는 동안 다른 계정은 540초를 넘기기 전에만, 창 사용률이나
        지출 한도로 막힌 계정은 30분마다 읽는다."""
        now, later = 100_000, 900_000
        spend_blocked = snapshot({"rateLimits": {"spendControlReached": True, "primary": {
            "usedPercent": 10, "resetsAt": later, "windowDurationMins": 10080}}}, observed_at=now - 100)
        usage_blocked = snapshot({"ordinaryUsageAllowed": False, "rateLimits": {"primary": {
            "usedPercent": 10, "resetsAt": later, "windowDurationMins": 10080}}}, observed_at=now - 100)
        failed = {"company": "Timeout"}
        cases = (
            ("no server account", None, {"company": usage(85, later, now), "personal": usage(10, later, now - 100)}, {},
             {"company", "personal"}),
            ("preferred below the threshold", "company",
             {"company": usage(85, later, now), "personal": usage(10, later, now - 100)}, {}, {"company"}),
            ("other reading would age past 540 s", "company",
             {"company": usage(85, later, now), "personal": usage(10, later, now - 450)}, {}, {"company", "personal"}),
            ("preferred at the threshold", "company",
             {"company": usage(95, later, now), "personal": usage(10, later, now - 100)}, {}, {"company", "personal"}),
            ("preferred lookup failed", "company",
             {"company": usage(85, later, now - 120), "personal": usage(10, later, now - 100)}, failed,
             {"company", "personal"}),
            ("preferred waits for its window reset", "personal",
             {"company": usage(95, later, now - 100), "personal": usage(10, later, now)}, {}, {"personal"}),
            ("window block rechecked after 30 minutes", "personal",
             {"company": usage(95, later, now - 1800), "personal": usage(10, later, now)}, {}, {"company", "personal"}),
            ("preferred below the threshold is read", "personal",
             {"company": usage(50, later, now - 100), "personal": usage(10, later, now)}, {}, {"company", "personal"}),
            ("spending block rechecked after 30 minutes", "personal",
             {"company": record(None, spend_blocked), "personal": usage(10, later, now)}, {}, {"personal"}),
            ("ordinary usage block rechecked after 30 minutes", "personal",
             {"company": record(None, usage_blocked), "personal": usage(10, later, now)}, {}, {"personal"}),
        )
        for name, active, accounts, errors, expected in cases:
            with self.subTest(name):
                due = accounts_to_read(("company", "personal"), accounts, errors, active, "company",
                                       DEFAULT_POLICY, now)

                self.assertEqual(due, expected)
        self.assertEqual(accounts_to_read(("company", "personal"), {"company": record(None, spend_blocked),
                                                                     "personal": usage(10, later, now)},
                                          {}, "personal", "company", DEFAULT_POLICY, now + 1800),
                         {"company", "personal"})

    def test_save_names_its_temporary_file_so_the_supervisor_can_remove_it(self):
        """save()가 쓰는 도중 프로세스가 끝나 남은 임시 파일은 감독이 그 pid로 알아보고 지울 수 있는 이름이다."""
        names = []
        original = os.replace

        def replace(source, target):
            names.append(Path(source).name)
            original(source, target)

        with tempfile.TemporaryDirectory() as directory, patch('base.os.replace', side_effect=replace):
            save({'pid': 1}, Path(directory) / 'tui.json')

        self.assertEqual(supervisor.SAVE_TEMPORARY.fullmatch(names[0])['pid'], str(os.getpid()))

    def test_only_metadata_is_written_with_private_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            value = {"accounts": {"company": usage(20, 200, 100)}}
            save(value, path)
            self.assertEqual(load(path), value)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("token", path.read_text())


class StateFileWaitTest(unittest.TestCase):
    def test_waiting_for_the_state_file_ends_when_it_is_saved(self):
        """상태 파일을 기다리면 다음 확인 주기를 기다리지 않고 저장 직후 깬다."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            save({"status": "starting"}, path)
            seen = file_identity(path)
            timer = threading.Timer(.2, save, ({"status": "ready"}, path))
            timer.start()
            self.addCleanup(timer.join)

            started = time.monotonic()
            wait_for_save(path, seen, 10)

            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual(load(path)["status"], "ready")


class HomeTest(unittest.TestCase):
    def test_live_socket_recovers_identity_without_saved_runtime_pid(self):
        """상태 파일을 잃어도 현재 사용자 소켓의 실제 프로세스를 확인해 서버를 이어받는다."""
        profiles = {'company': Mock(account_id='company')}
        with tempfile.TemporaryDirectory(dir='/tmp') as directory, socket.socket(socket.AF_UNIX) as listener:
            server = Runtime(profiles, home=directory)
            listener.bind(str(server.socket))
            listener.listen(1)
            with patch('runtime.prepare_home'), patch('runtime.Rpc') as rpc, \
                    patch('base.process_start', return_value='peer-start'), \
                    patch('runtime.subprocess.Popen') as spawn:
                rpc.return_value.request.return_value = {'account': {'type': 'chatgpt'},
                    'workspaceRouting': {'chatgptAccountId': 'company'}}

                server.start()

                self.assertEqual(server.pid, os.getpid())
                self.assertEqual(server.pid_start, 'peer-start')
                self.assertEqual(server.active, 'company')
                spawn.assert_not_called()
                server.close()

    def test_adopted_server_outside_the_saved_profiles_is_kept_for_the_monitor(self):
        """감독이 다시 시작할 때 서버 계정이 등록 밖이어도 끝나지 않고 실행 중과 같이 계정을 모르는 상태로 인계한다."""
        profiles = {'company': Mock(account_id='company')}
        with tempfile.TemporaryDirectory(dir='/tmp') as directory, socket.socket(socket.AF_UNIX) as listener:
            server = Runtime(profiles, home=directory)
            listener.bind(str(server.socket))
            listener.listen(1)
            with patch('runtime.prepare_home'), patch('runtime.Rpc') as rpc, \
                    patch('base.process_start', return_value='peer-start'), \
                    patch('runtime.subprocess.Popen') as spawn:
                rpc.return_value.closed = False
                rpc.return_value.request.return_value = {'account': {'type': 'chatgpt'},
                    'workspaceRouting': {'chatgptAccountId': 'other-workspace'}}

                server.start()

                self.assertEqual((server.pid, server.active, server.client), (os.getpid(), None, rpc.return_value))
                spawn.assert_not_called()
                server.close()

    def test_process_start_matches_saved_ps_values_without_running_ps(self):
        """상태 파일에 남은 ps -o lstart 값과 같은 문자열을 ps 없이 만들고(다른 사용자의 프로세스 포함) 끝난 PID는 None이다."""
        from runtime import process_start
        finished = subprocess.Popen(['/usr/bin/true'])
        finished.wait()
        running = subprocess.Popen(['/bin/sleep', '30'])
        self.addCleanup(running.wait)
        self.addCleanup(running.kill)
        listing = subprocess.run(['/bin/ps', '-axo', 'pid=,uid='], capture_output=True, text=True, check=True).stdout
        root = next(pid for pid, uid in map(str.split, listing.splitlines()) if uid == '0' and int(pid) > 1)
        pids = (os.getpid(), running.pid, int(root))
        saved = [subprocess.run(['/bin/ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True,
                                env={'LC_ALL': 'C', 'TZ': 'UTC'}, check=True).stdout.strip() for pid in pids]

        with patch('runtime.subprocess.run', side_effect=AssertionError('ran a subprocess')):
            starts = [process_start(pid) for pid in pids]
            gone = process_start(finished.pid)

        self.assertEqual(starts, saved)
        self.assertIsNone(gone)

    def test_reused_native_pid_is_not_a_live_runtime(self):
        """공유 서버 PID가 다른 프로세스에 재사용되면 살아 있다고 보지 않는다."""
        server = Runtime({})
        server.pid, server.pid_start = 4321, 'original'
        with patch('runtime.os.kill'), patch('runtime.process_start', return_value='reused', create=True):
            self.assertFalse(server.running())

    def test_start_retries_transient_connect_refusal_after_socket_creation(self):
        """bind 뒤 listen 전의 연결 거부는 새 서버를 종료하지 않고 시작 예산 안에서 재시도한다."""
        server = Runtime({}, home='/unused', binary=Path(sys.executable))
        client = Mock(closed=False)
        with patch('runtime.prepare_home'), patch('runtime.preserve_server_package', return_value='/fixture'), \
                patch.object(Path, 'exists', side_effect=[False, True, True]), \
                patch('runtime.subprocess.Popen') as spawn, \
                patch('runtime.Rpc', side_effect=[ConnectionRefusedError(), client]) as rpc, \
                patch('runtime.time.sleep'), \
                patch('runtime.process_start', return_value='new-start', create=True):
            spawn.return_value.poll.return_value = None

            server.start()

            self.assertIs(server.client, client)
            self.assertEqual(rpc.call_count, 2)
            spawn.return_value.terminate.assert_not_called()

    def test_non_socket_at_the_socket_path_is_moved_aside_before_a_new_server_starts(self):
        """공유 소켓 자리에 일반 파일이나 폴더가 있으면 이름을 바꿔 옮기고 새 서버를 띄운다."""
        for make in (Path.touch, Path.mkdir):
            with self.subTest(make.__name__), tempfile.TemporaryDirectory(dir='/tmp') as directory:
                server = Runtime({}, home=directory, binary=Path(sys.executable))
                make(server.socket)
                listener = socket.socket(socket.AF_UNIX)
                self.addCleanup(listener.close)
                def launch(*args, **kwargs):
                    listener.bind(str(server.socket))
                    return Mock(pid=4321, **{'poll.return_value': None})
                with patch('runtime.prepare_home'), patch('runtime.preserve_server_package', return_value='/fixture'), \
                        patch('runtime.subprocess.Popen', side_effect=launch) as spawn, patch('runtime.Rpc'), \
                        patch('runtime.process_start', return_value='new-start'):

                    server.start()

                displaced = Path(server.displaced_socket)
                self.assertEqual((displaced.parent, displaced.is_dir()), (server.home, make is Path.mkdir))
                spawn.assert_called_once()

    def test_new_server_socket_is_checked_every_10ms(self):
        """새 서버를 띄운 뒤 소켓이 생겼는지 10ms마다 확인해 서버를 시작할 때마다 평균 50ms를 그냥 기다리지 않는다."""
        server = Runtime({}, home='/unused', binary=Path(sys.executable))
        with patch('runtime.prepare_home'), patch('runtime.preserve_server_package', return_value='/fixture'), \
                patch.object(Path, 'exists', side_effect=[False, False, False, True]), \
                patch('runtime.subprocess.Popen') as spawn, patch('runtime.Rpc'), patch('runtime.time.sleep') as sleep, \
                patch('runtime.process_start', return_value='new-start'):
            spawn.return_value.poll.return_value = None

            server.start()

        self.assertEqual([call.args[0] for call in sleep.call_args_list], [.01, .01])

    def test_standalone_launcher_inherits_capacity_for_more_than_256_open_files(self):
        """CODEX_HOME을 지정한 --no-daemon도 exec 전에 파일 한도를 보완한다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "codex"
            binary.write_text(
                f"#!{sys.executable}\n"
                "import json, resource\nfrom pathlib import Path\n"
                "handles = [open('/dev/null') for _ in range(300)]\n"
                "Path(__file__).with_name('capacity.json').write_text(json.dumps(\n"
                "    resource.getrlimit(resource.RLIMIT_NOFILE)))\n"
            )
            binary.chmod(0o700)
            script = """
import os, resource, sys
from pathlib import Path
import launcher
resource.setrlimit(resource.RLIMIT_NOFILE, (256, resource.RLIM_INFINITY))
launcher.BINARY = Path(sys.argv[1]) / 'codex'
os.environ['CODEX_HOME'] = sys.argv[1]
launcher.main(['--no-daemon'])
"""

            subprocess.run([sys.executable, "-c", script, directory], cwd=Path(__file__).parent,
                           check=True, timeout=10)

            self.assertEqual(json.loads((root / "capacity.json").read_text())[0], 4096)

    def test_new_runtime_inherits_capacity_for_more_than_256_open_files(self):
        """낮은 기본 한도를 높여 자식이 파일 300개를 열고, hard limit과 더 높은 한도는 보존한다."""
        for soft, hard, expected in ((256, resource.RLIM_INFINITY, 4096),
                                     (256, 512, 512), (8192, 8192, 8192)):
            with self.subTest(soft=soft, hard=hard), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                binary = root / "codex"
                binary.write_text(
                    f"#!{sys.executable}\n"
                    "import json, resource\nfrom pathlib import Path\n"
                    "handles = [open('/dev/null') for _ in range(300)]\n"
                    "Path(__file__).with_name('capacity.json').write_text(json.dumps(\n"
                    "    resource.getrlimit(resource.RLIMIT_NOFILE)))\n"
                )
                binary.chmod(0o700)
                script = """
import resource, sys
from pathlib import Path
import runtime
resource.setrlimit(resource.RLIMIT_NOFILE, (int(sys.argv[2]), int(sys.argv[3])))
runtime.prepare_home = lambda home, **kwargs: None
root = Path(sys.argv[1])
server = runtime.Runtime({}, home=root, binary=root / 'codex')
try:
    server.start()
except runtime.UsageUnavailable:
    pass
finally:
    server.stop()
"""

                subprocess.run([sys.executable, "-c", script, directory, str(soft), str(hard)],
                               cwd=Path(__file__).parent, check=True, timeout=10)

                self.assertEqual(json.loads((root / "capacity.json").read_text()),
                                 [expected, hard])

    def test_existing_runtime_is_reattached_without_restarting_conversations(self):
        """감독 프로세스만 바뀌면 실행 중인 서버와 대화를 그대로 사용한다."""
        profiles = {name: Mock(account_id=name) for name in ("company", "personal")}
        with tempfile.TemporaryDirectory(dir='/tmp') as directory, socket.socket(socket.AF_UNIX) as listener:
            runtime = Runtime(profiles, home=Path(directory))
            listener.bind(str(runtime.socket))
            listener.listen(1)
            with patch("runtime.prepare_home"), patch("runtime.os.kill"), \
                 patch('runtime.peer_process', return_value=(4321, 'original')), \
                 patch('runtime.process_start', return_value='original'), \
                 patch("runtime.Rpc") as rpc, patch("runtime.subprocess.Popen") as popen:
                rpc.return_value.request.return_value = {
                    "account": {"type": "chatgpt"}, "workspaceRouting": {"chatgptAccountId": "company"}}

                runtime.start()
                running = runtime.running()
                runtime.close()

        self.assertTrue(running)
        self.assertEqual(runtime.pid, 4321)
        self.assertEqual(runtime.active, "company")
        popen.assert_not_called()
        rpc.return_value.close.assert_called_once()

    def test_shared_server_opens_with_the_company_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            company = root / "company.toml"
            company.write_text("model = 'company'\n")
            shared = root / "shared"
            shared.mkdir()
            (shared / "config.toml").write_text("model = 'personal'\n")
            home = root / "auto"
            home.mkdir()
            (home / "config.toml").symlink_to(shared / "config.toml")
            prepare_home(home, shared=shared, config=company)
            self.assertEqual((home / "config.toml").read_text(), "model = 'company'\n")

    def test_company_workspace_lock_is_lifted_only_on_the_shared_server(self):
        """공유 서버만 회사 워크스페이스 잠금을 풀고, 감독의 백그라운드 우선순위를 벗어나 일반 우선순위로 뜬다."""
        runtime = Runtime({}, home=Path("/auto"), binary=Path(sys.executable))
        with patch("runtime.prepare_home"), patch("runtime.subprocess.Popen") as popen, \
             patch.object(Path, "exists", return_value=False):
            popen.return_value.poll.return_value = 1
            with self.assertRaises(UsageUnavailable):
                runtime.start()
        arguments = popen.call_args.args[0]
        self.assertEqual(arguments[:3] + arguments[4:8], [
            sys.executable, "-I", str(Path(__file__).with_name("normal_priority.py")), str(Path(sys.executable).resolve()),
            "app-server", "-c", 'forced_chatgpt_workspace_id=""'])
        self.assertEqual(popen.call_args.kwargs['pass_fds'], (int(arguments[3]),))


# launchd의 ProcessType Background처럼 프로세스 종류를 DAEMON_BACKGROUND로 주고 같은 PID로 exec한다.
LAUNCHD_BACKGROUND = '''
import ctypes, os, sys
libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
attributes = ctypes.c_void_p()
libc.posix_spawnattr_init(ctypes.byref(attributes))
libc.posix_spawnattr_setflags(ctypes.byref(attributes), ctypes.c_short(0x0040))
libc.posix_spawnattr_setprocesstype_np(ctypes.byref(attributes), 0x0500)
argv = (ctypes.c_char_p * len(sys.argv))(*map(os.fsencode, sys.argv[1:]), None)
error = libc.posix_spawn(None, os.fsencode(sys.argv[1]), None, ctypes.byref(attributes), argv, None)
raise OSError(error, os.strerror(error))
'''
# 감독 자리에서 공유 서버 자리의 셸을 띄워 「Popen PID, 셸 PID, 셸 PRI, 셸이 띄운 명령의 PRI」를 출력한다.
SUPERVISOR_STAND_IN = '''
import os, subprocess, sys
command = 'echo $$; /bin/ps -o pri= -p $$; /bin/sh -c "/bin/ps -o pri= -p \\\\$\\\\$"'
report, reported = os.pipe()
server = subprocess.Popen([sys.executable, '-I', sys.argv[1], str(reported), '/bin/sh', '-c', command],
                          stdout=subprocess.PIPE, text=True, pass_fds=(reported,))
os.close(reported)
os.close(report)
print(server.pid, *server.stdout.read().split())
server.wait()
'''


class WakeupTest(unittest.TestCase):
    def test_request_file_wakes_the_sleeping_supervisor(self):
        """감독이 다음 할 일까지 자는 동안 상태 폴더에 요청 파일이 저장되면 기다리지 않고 바로 깬다."""
        with tempfile.TemporaryDirectory() as directory:
            folder, stop, written = Path(directory), supervisor.Wakeup(), threading.Event()
            watcher = threading.Thread(target=supervisor.watch_folder, args=(folder, stop), daemon=True)
            watcher.start()

            def request():
                while not written.wait(.1):
                    save({'preferred': 'personal'}, folder / 'preference.json')

            writer = threading.Thread(target=request, daemon=True)
            writer.start()
            began = time.monotonic()
            stopped = stop.wait(10)
            waited = time.monotonic() - began
            written.set()
            stop.set()
            watcher.join(5)
            writer.join(5)

        self.assertEqual((stopped, waited < 2, watcher.is_alive()), (False, True, False))


class ServerPriorityTest(unittest.TestCase):
    def test_server_and_its_commands_leave_the_background_priority_of_the_supervisor(self):
        """감독이 백그라운드 우선순위(PRI 4)여도 공유 서버는 같은 PID로 일반 우선순위(PRI 31)가 되고 그 서버가 띄운 명령도 따른다."""
        helper = str(Path(__file__).with_name("normal_priority.py"))
        parents = {"launchd Background": [sys.executable, "-I", "-c", LAUNCHD_BACKGROUND, sys.executable],
                   "taskpolicy -b": ["/usr/sbin/taskpolicy", "-b", sys.executable]}
        for name, parent in parents.items():
            with self.subTest(parent=name):
                result = subprocess.run([*parent, "-I", "-c", SUPERVISOR_STAND_IN, helper],
                                        capture_output=True, text=True, timeout=20, check=True)

                popen_pid, server_pid, server_priority, command_priority = result.stdout.split()

                self.assertEqual(popen_pid, server_pid)
                self.assertEqual((server_priority, command_priority), ("31", "31"))

    def test_server_gets_the_default_handling_of_signals_python_ignores(self):
        """Popen이 그러듯 공유 서버는 Python이 시작할 때 무시로 둔 SIGPIPE와 SIGXFSZ를 기본 처리로 받는다. 무시를
        물려받은 셸은 그 신호를 스스로 보내도 살아남는다."""
        helper = str(Path(__file__).with_name("normal_priority.py"))
        for name in ('SIGPIPE', 'SIGXFSZ'):
            with self.subTest(signal=name):
                report, reported = os.pipe()
                with os.fdopen(report, 'rb') as stream:
                    server = subprocess.Popen(
                        [sys.executable, '-I', helper, str(reported), '/bin/sh', '-c', f'kill -{name[3:]} $$; echo survived'],
                        stdout=subprocess.PIPE, pass_fds=(reported,))
                    os.close(reported)
                    failure = stream.read()
                output = server.communicate(timeout=20)[0]

                self.assertEqual((failure, output, server.returncode), (b'', b'', -getattr(signal, name)))


class PackagedRuntimeTest(unittest.TestCase):
    def test_existing_cache_missing_host_is_rebuilt_before_server_start(self):
        """원본 설치가 정상일 때 손상된 보관본을 재사용하지 않고 도구 실행까지 복구한다."""
        self.install('0.170.0')
        first = self.start_server()
        self.assertEqual(self.call_tool(first), '0.170.0')
        first.stop()
        cached = self.home / 'app-server-packages/0.170.0/bin/codex-code-mode-host'
        cached.unlink()

        repaired = self.start_server()

        self.assertEqual(self.call_tool(repaired), '0.170.0')

    def test_corrupt_install_does_not_replace_the_working_cache(self):
        from runtime import preserve_server_package
        release = self.install('0.170.0')
        cached = preserve_server_package(self.binary, self.home)
        host = cached.parent / 'codex-code-mode-host'
        good = host.read_bytes()
        (release / 'bin' / host.name).write_bytes(b'')
        preserve_server_package(self.binary, self.home)
        self.assertEqual(host.read_bytes(), good)

    def test_server_that_cannot_be_executed_names_the_reason(self):
        """공유 서버를 일반 우선순위로 exec하지 못하면 감독의 시작 실패에 그 이유가 남는다."""
        self.install("0.170.0")
        unusable = self.root / "codex-not-executable"
        unusable.write_text("#!/bin/sh\n")
        unusable.chmod(0o600)
        runtime = Runtime({}, home=self.home, binary=self.binary, server_config=self.config)
        self.addCleanup(runtime.stop)

        with patch("runtime.preserve_server_package", return_value=unusable), \
                self.assertRaisesRegex(UsageUnavailable, "did not start: .*Permission denied"):
            runtime.start()

    def test_supervisor_disconnect_keeps_owned_server_available(self):
        """감독의 상태 저장 오류나 종료가 공유 서버의 대화와 도구를 종료하지 않는다."""
        self.install("0.170.0")
        running = self.start_server()

        running.close()

        self.assertIsNone(running.process.poll())
        self.assertEqual(self.call_tool(running), "0.170.0")

    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.home = self.root / "auto"
        self.home.mkdir()
        self.config = self.root / "company" / "config.toml"
        self.config.parent.mkdir()
        self.config.touch()
        self.binary = self.root / "codex"
        rpc = patch("runtime.Rpc")
        rpc.start()
        self.addCleanup(rpc.stop)

    def install(self, version):
        release = self.root / "Caskroom" / "codex" / version
        (release / "bin").mkdir(parents=True)
        (release / "codex-package.json").write_text(json.dumps({
            "layoutVersion": 1, "version": version, "entrypoint": "bin/codex",
            "execServer": "bin/codex-exec-server"}))
        (release / "codex-resources").mkdir()
        (release / "codex-resources" / "version").write_text(version)
        cli = release / "bin" / "codex"
        cli.write_text(f"#!{sys.executable}\n" + """
import socket, subprocess, sys
from pathlib import Path
host = Path(__file__).resolve().with_name("codex-code-mode-host")
with socket.socket(socket.AF_UNIX) as server:
    server.bind(sys.argv[-1].removeprefix("unix://"))
    server.listen()
    with server.accept()[0] as client:
        client.sendall(subprocess.check_output([host]))
""")
        cli.chmod(0o700)
        host = cli.with_name("codex-code-mode-host")
        host.write_text(f"#!{sys.executable}\nfrom pathlib import Path\n"
                        "print((Path(__file__).parents[1] / 'codex-resources/version').read_text())\n")
        host.chmod(0o700)
        shutil.copy2(host, host.with_name("codex-exec-server"))
        self.binary.unlink(missing_ok=True)
        self.binary.symlink_to(cli)
        return release

    def start_server(self):
        runtime = Runtime({}, home=self.home, binary=self.binary, server_config=self.config)
        self.addCleanup(runtime.stop)
        runtime.start()
        return runtime

    def call_tool(self, runtime):
        # Rpc를 가짜로 바꿔 start()는 소켓 파일만 보고 돌아온다. 가짜 서버가 아직 listen()하기 전이면 연결이 거부되므로
        # 제품의 start()처럼 다시 시도한다.
        deadline = time.monotonic() + 20
        while True:
            with socket.socket(socket.AF_UNIX) as client:
                # This fixture execs another Python interpreter for its first reply.
                client.settimeout(20)
                try:
                    client.connect(str(runtime.socket))
                except ConnectionRefusedError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.01)
                    continue
                with client.makefile() as response:
                    return response.readline().strip()

    def test_resumed_client_can_call_the_original_tool_after_cask_cleanup(self):
        """공유 서버는 원본 Cask가 지워진 뒤에도 같은 릴리스의 host와 리소스를 사용한다."""
        previous = self.install("0.169.0")
        running = self.start_server()

        self.install("0.170.0")
        shutil.rmtree(previous)
        self.assertEqual(self.call_tool(running), "0.169.0")
        running.stop()

        restarted = self.start_server()
        self.assertEqual(self.call_tool(restarted), "0.170.0")
        self.assertTrue((self.home / 'app-server-packages/0.169.0').exists())
        restarted.finish_package_cleanup()
        self.assertEqual([p.name for p in (self.home / "app-server-packages").iterdir()], ["0.170.0"])

    def test_server_starts_without_an_undeclared_host_and_follows_the_repaired_cask(self):
        """manifest가 선언하지 않은 host가 빠진 Cask로도 서버를 띄우고 Cask를 복구하면 같은 버전 보관본도 다시 만든다."""
        release = self.install("0.170.0")
        host = release / "bin" / "codex-code-mode-host"
        host.rename(self.root / "saved-host")
        self.start_server().stop()

        (self.root / "saved-host").rename(host)

        self.assertEqual(self.call_tool(self.start_server()), "0.170.0")

    def test_rollback_after_cleanup_interruption_uses_the_complete_package(self):
        """이전 버전 정리가 일부만 끝난 상태에서 다운그레이드해도 리소스를 다시 보존한다."""
        previous = self.install("0.169.0")
        running = self.start_server()
        self.assertEqual(self.call_tool(running), "0.169.0")
        running.stop()
        self.install("0.170.0")
        rmtree = shutil.rmtree

        def interrupt_cleanup(path, *args, **kwargs):
            for resource_file in Path(path).rglob("codex-resources/version"):
                if resource_file.read_text() == "0.169.0":
                    resource_file.unlink()
                    raise InterruptedError("interrupted cleanup")
            return rmtree(path, *args, **kwargs)

        restarted = self.start_server()
        with patch("shutil.rmtree", side_effect=interrupt_cleanup):
            restarted.finish_package_cleanup()
        self.assertEqual(restarted.package_cleanup_error, 'InterruptedError')
        self.assertEqual(self.call_tool(restarted), "0.170.0")
        restarted.stop()
        self.binary.unlink()
        self.binary.symlink_to(previous / "bin" / "codex")

        self.assertEqual(self.call_tool(self.start_server()), "0.169.0")


class IdleTest(unittest.TestCase):
    def test_cleanup_returns_between_threads_and_bounds_each_rpc(self):
        """대화가 많아도 한 주기에는 하나만 정리하고 각 RPC에 남은 시간만 준다."""
        runtime = Runtime({})
        runtime.client = Mock(closed=False)
        def answer(method, params=None, timeout=30):
            self.assertLessEqual(timeout, 2)
            if method == 'thread/loaded/list':
                return {'data': [str(number) for number in range(100)]}
            if method == 'thread/read':
                return {'thread': {'status': {'type': 'idle'}}}
            if method == 'thread/goal/get':
                return {'goal': None}
            return {'data': []}
        runtime.client.request.side_effect = answer

        self.assertFalse(runtime.release_subscriptions())
        self.assertLessEqual(runtime.client.request.call_count, 6)
        for _ in range(99):
            complete = runtime.release_subscriptions()
        self.assertTrue(complete)
        self.assertEqual(sum(call.args[0] == 'thread/unsubscribe'
                             for call in runtime.client.request.call_args_list), 100)

    def test_observer_releases_only_its_quiet_subscriptions_without_background_jobs(self):
        """감독 연결은 유휴 구독만 놓고 active·백그라운드 명령이 있는 대화는 보존한다."""
        runtime = Runtime({})
        runtime.client = Mock(closed=False)
        def answer(method, params=None, **kwargs):
            if method == "thread/loaded/list":
                return {"data": ["idle", "active", "background"]}
            if method == "thread/read":
                return {"thread": {"status": {"type": "active" if params["threadId"] == "active" else "idle"}}}
            if method == "thread/backgroundTerminals/list":
                return {"data": ["running"] if params["threadId"] == "background" else []}
            if method == "thread/unsubscribe":
                return {"status": "unsubscribed"}
            if method == 'thread/queue/list':
                return {'data': []}
            if method == 'thread/goal/get':
                return {'goal': None}
            raise AssertionError(method)
        runtime.client.request.side_effect = answer

        for _ in range(3):
            complete = runtime.release_subscriptions()
        self.assertTrue(complete)

        releases = [call.args[1]["threadId"] for call in runtime.client.request.call_args_list
                    if call.args[0] == "thread/unsubscribe"]
        self.assertEqual(releases, ["idle"])

    def test_cleanup_does_not_retry_threads_the_server_no_longer_loads(self):
        """언로드된 하위 대화는 놓을 구독이 없으므로 notLoaded 응답이나 그 대화의 거절 뒤 다시 묻지 않는다."""
        unloaded = RpcRejected('Codex thread/backgroundTerminals/list failed')
        cases = {
            'read reports notLoaded': {'thread/read': {'thread': {'status': {'type': 'notLoaded'}}}},
            'unloaded between read and check': {'thread/read': {'thread': {'status': {'type': 'idle'}}},
                                                'thread/backgroundTerminals/list': unloaded},
            'read rejected without rollout': {'thread/read': RpcRejected('Codex thread/read failed')},
        }
        for case, answers in cases.items():
            with self.subTest(case):
                runtime = Runtime({})
                runtime.client = Mock(closed=False)
                def answer(method, params=None, **kwargs):
                    if method == 'thread/loaded/list':
                        return {'data': []}
                    result = answers[method]
                    if isinstance(result, Exception):
                        raise result
                    return result
                runtime.client.request.side_effect = answer
                runtime.activity('thread/started', {'thread': {'id': 'child'}})

                completed = [runtime.release_subscriptions() for _ in range(3)]

                self.assertEqual(completed, [True] * 3)
                self.assertEqual(runtime.release_retries, {})
                self.assertEqual([call.args[0] for call in runtime.client.request.call_args_list
                                  if call.args[0] != 'thread/loaded/list'], list(answers))

    def test_periodic_cleanup_checks_only_its_own_subscriptions_it_could_not_release(self):
        """전체 loaded 스캔은 연결마다 한 번만 한다. 10분 주기에는 바빠서 못 놓은 자기 구독만 다시 확인한다."""
        clock = [1000]
        busy = {'child': True}
        runtime = Runtime({})
        runtime.client = Mock(closed=False)
        def answer(method, params=None, **kwargs):
            if method == 'thread/loaded/list':
                return {'data': ['terminal', 'child']}
            if method == 'thread/read':
                return {'thread': {'status': {'type': 'active' if busy.get(params['threadId']) else 'idle'}}}
            if method == 'thread/goal/get':
                return {'goal': None}
            if method == 'thread/unsubscribe':
                return {'status': 'unsubscribed'}
            return {'data': []}
        runtime.client.request.side_effect = answer
        runtime.activity('thread/started', {'thread': {'id': 'child'}})
        with patch('runtime.time.monotonic', side_effect=lambda: clock[0]):
            while not runtime.release_subscriptions():
                pass
            first = [call.args for call in runtime.client.request.call_args_list]
            runtime.client.request.reset_mock()
            busy['child'] = False
            clock[0] += 600
            while not runtime.release_subscriptions():
                pass
            second = [call.args for call in runtime.client.request.call_args_list]

        self.assertEqual([args[0] for args in first].count('thread/loaded/list'), 1)
        self.assertEqual({args[1]['threadId'] for args in second}, {'child'})
        self.assertEqual(second[-1], ('thread/unsubscribe', {'threadId': 'child'}))

    def test_all_pages_are_checked(self):
        client = Mock()
        client.request.side_effect = [
            {"data": ["a"], "nextCursor": "next"},
            {"thread": {"status": {"type": "idle"}}},
            {"data": ["b"]},
            {"thread": {"status": {"type": "active", "activeFlags": ["waitingOnApproval"]}}},
        ]
        self.assertFalse(all_idle(client))

    def test_unknown_thread_state_blocks_switch(self):
        client = Mock()
        client.request.side_effect = [{"data": ["a"]}, {"thread": {}}]
        self.assertFalse(all_idle(client))

    def test_idle_scan_has_one_total_budget_across_threads(self):
        """대화별 제한뿐 아니라 전체 점검 예산을 넘으면 유휴로 승인하지 않는다."""
        clock = [0]
        client = Mock()

        def slow(method, params, timeout):
            self.assertLessEqual(timeout, 5 - clock[0])
            clock[0] += 2
            if method == 'thread/loaded/list':
                return {'data': ['a', 'b', 'c']}
            return {'thread': {'status': {'type': 'idle'}}}

        client.request.side_effect = slow
        with patch('runtime.time.monotonic', side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(UsageUnavailable, 'budget'):
                all_idle(client, deadline=5)
        self.assertEqual(client.request.call_count, 3)

    def test_thread_stopped_by_an_error_does_not_block_switch(self):
        client = Mock()
        client.request.side_effect = [{"data": ["a"]}, {"thread": {"status": {"type": "systemError"}}}]
        self.assertTrue(all_idle(client))


LIMITED = {"data": [{"id": "turn-1", "status": "failed",
                     "error": {"codexErrorInfo": "usageLimitExceeded"}}]}


class ContinueTest(unittest.TestCase):
    def setUp(self):
        self.runtime = Runtime({})
        self.runtime.client = Mock()
        self.addCleanup(self.runtime.close)

    def test_slow_continuation_scan_keeps_supervisor_responsive(self):
        """이어하기 점검도 감독을 막지 않고 다음 호출에서 진행을 이어간다."""
        entered, release = threading.Event(), threading.Event()
        self.answer({'t1': ('idle', LIMITED)})
        answer = self.runtime.client.request.side_effect

        def request(method, params=None, **kwargs):
            if method == 'thread/read':
                entered.set()
                release.wait(2)
            return answer(method, params, **kwargs)

        self.runtime.client.request.side_effect = request
        started = time.monotonic()
        try:
            self.assertFalse(self.runtime.continue_limited())
            self.assertLess(time.monotonic() - started, .5)
            self.assertTrue(entered.wait(.5))
            release.set()
            self.runtime.continuation_future.result(timeout=1)
            self.assertTrue(self.runtime.continue_limited())
            self.assertEqual(len(self.started()), 1)
        finally:
            release.set()

    def answer(self, threads, parents=None):
        def request(method, params=None, timeout=30):
            if method == "thread/loaded/list":
                return {"data": list(threads)}
            status, turns = threads.get(params.get("threadId"), (None, None))
            if method == 'thread/goal/get':
                return {'goal': None}
            if method == 'turn/start':
                return {'turn': {'id': 'continued-' + params['threadId']}}
            if method == 'thread/queue/list':
                return {'data': []}
            if method == "thread/read":
                return {"thread": {"status": {"type": status},
                                   "parentThreadId": (parents or {}).get(params["threadId"])}}
            if method == "thread/turns/list" and isinstance(turns, Exception):
                raise turns
            return turns if method == "thread/turns/list" else {}

        self.runtime.client.request.side_effect = request

    def started(self):
        return [call.args[1] for call in self.runtime.client.request.call_args_list
                if call.args[0] == "turn/start"]

    def test_an_ephemeral_conversation_is_neither_continued_nor_a_failed_continuation(self):
        """임시(ephemeral) 대화는 서버가 턴 목록을 주지 않아(「ephemeral threads do not support thread/turns/list」,
        0.169.0과 0.174.0 app-server에서 확인) 한도로 멈췄는지 알 수 없다. 이어 가지 않고 실패로도 세지 않는다.
        조용한 최상위 임시 대화 하나가 불러와 있는 동안 모든 이어하기 점검이 실패해 감독이 degraded가 되던 결함이다
        (12-07 17:23 감독 재시작 직후)."""
        self.answer({'ok': ('idle', LIMITED), 'side': ('idle', LIMITED)})
        answer = self.runtime.client.request.side_effect

        def request(method, params=None, **kwargs):
            if (params or {}).get('threadId') == 'side':
                if method == 'thread/read':
                    return {'thread': {'status': {'type': 'idle'}, 'parentThreadId': None, 'ephemeral': True}}
                if method in ('thread/turns/list', 'thread/goal/get', 'thread/queue/list', 'turn/start'):
                    raise RpcRejected(f'Codex {method} failed')
            return answer(method, params, **kwargs)

        self.runtime.client.request.side_effect = request
        deadline = time.monotonic() + 5
        while not self.runtime.continue_limited() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual([started['threadId'] for started in self.started()], ['ok'])

    def test_a_conversation_that_ended_during_the_check_is_not_a_failed_continuation(self):
        """대화 목록을 받은 뒤 끝난 대화는 이어 갈 것이 없어 실패로 치지 않는다. 서버는 지워진 대화를 「thread not found」로,
        끝난 임시 대화를 「thread not loaded」로 거절한다(12-07 17:16에 3~5초만 산 임시 대화를 실제 서버에 읽어 확인).
        승인 검토처럼 금방 생겼다 사라지는 대화 때문에 감독이 degraded가 되지 않는다."""
        for flag in ('thread_missing', 'thread_unloaded'):
            with self.subTest(flag=flag):
                self.runtime.client.request.reset_mock()
                self.runtime.continued.clear()
                self.answer({'ok': ('idle', LIMITED), 'gone': ('idle', LIMITED)})
                answer = self.runtime.client.request.side_effect

                def request(method, params=None, answer=answer, flag=flag, **kwargs):
                    if method == 'thread/read' and params['threadId'] == 'gone':
                        error = RpcRejected('Codex thread/read failed')
                        setattr(error, flag, True)
                        raise error
                    return answer(method, params, **kwargs)

                self.runtime.client.request.side_effect = request
                deadline = time.monotonic() + 5
                while not self.runtime.continue_limited() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual([started['threadId'] for started in self.started()], ['ok'])

    def test_a_failed_continuation_names_the_conversation_and_why(self):
        """이어하기에 실패한 대화와 그 이유를 오류에 남긴다. 감독은 이 오류를 runtime_error로 두어 상태 명령의
        switcher 줄에 보인다(12-07 재시작 직후 이유 없이 degraded가 된 일)."""
        self.answer({'ok': ('idle', LIMITED), 'broken': ('idle', UsageUnavailable('Codex thread/turns/list failed'))})
        with self.assertRaises(UsageUnavailable) as raised:
            deadline = time.monotonic() + 5
            while not self.runtime.continue_limited() and time.monotonic() < deadline:
                time.sleep(.01)
        self.assertEqual(str(raised.exception), 'Some limited threads could not be continued (1): '
                         'broken: UsageUnavailable: Codex thread/turns/list failed')
        self.assertEqual(len(self.started()), 1)

    def test_completed_thread_is_not_read_again_until_the_account_or_quota_period_changes(self):
        """마지막 턴이 끝난 대화는 5분이 지나도 다시 읽지 않고, 지금 계정의 사용 주기가 바뀌면 다시 읽는다."""
        clock = [1000]
        self.runtime.active = 'company'
        self.answer({'t1': ('idle', {'data': [{'id': 'turn-1', 'status': 'completed'}]})})
        client = self.runtime.client

        def reads():
            return [call.args[0] for call in client.request.call_args_list].count('thread/read')

        with patch('runtime.time.monotonic', side_effect=lambda: clock[0]):
            self.runtime.continue_thread('t1', client)
            clock[0] += 600
            self.runtime.continue_thread('t1', client)
            after_five_minutes = reads()
            self.runtime.quota_periods['company'] = 5000
            self.runtime.continue_thread('t1', client)

        self.assertEqual((after_five_minutes, reads()), (1, 2))

    def test_turn_stopped_by_the_usage_limit_is_continued_once(self):
        self.answer({"t1": ("idle", LIMITED)})
        self.runtime.continue_limited()
        self.runtime.continue_limited()
        self.assertEqual(self.started(), [
            {"threadId": "t1", "input": [{"type": "text", "text": CONTINUE_PROMPT}]},
        ])

    def test_new_user_turn_prevents_an_extra_continuation(self):
        self.answer({'t1': ('idle', LIMITED)})
        answer = self.runtime.client.request.side_effect
        def request(method, params=None, **kwargs):
            if method == 'thread/turns/list':
                self.runtime.activity('turn/started', {'threadId': 't1'})
            return answer(method, params, **kwargs)
        self.runtime.client.request.side_effect = request
        self.runtime.continue_limited()
        self.assertEqual(self.started(), [])

    def test_running_threads_and_other_endings_are_left_alone(self):
        unprompted = RpcRejected("Codex thread/turns/list failed")
        unprompted.no_history = True
        self.answer({
            "running": ("active", LIMITED),
            "done": ("idle", {"data": [{"id": "turn-2", "status": "completed"}]}),
            "crashed": ("systemError", {"data": [{"id": "turn-3", "status": "failed",
                                                  "error": {"codexErrorInfo": "other"}}]}),
            "unprompted": ("idle", unprompted),
        })
        self.runtime.continue_limited()
        self.assertEqual(self.started(), [])

    def test_sub_agents_stopped_by_the_limit_are_left_to_their_parent(self):
        """한도로 멈춘 하위 에이전트에는 직접 이어서 하라고 하지 않는다. 부모가 이어서 하면서 하위 에이전트를 다시 움직인다."""
        child_limited = {"data": [{"id": "turn-9", "status": "failed",
                                   "error": {"codexErrorInfo": "usageLimitExceeded"}}]}
        self.answer({"parent": ("systemError", LIMITED), "child": ("systemError", child_limited)},
                    parents={"child": "parent"})

        self.runtime.continue_limited()

        self.assertEqual([params["threadId"] for params in self.started()], ["parent"])

    def test_failed_thread_does_not_starve_later_continuations(self):
        """앞 대화의 재개가 거절돼도 배치는 실패하지 않고 뒤 대화를 계속하며 거절된 대화는 같은 주기에 다시 보내지 않는다."""
        from rpc import RpcRejected
        self.answer({'bad': ('idle', LIMITED), 'good': ('idle', {
            'data': [dict(LIMITED['data'][0], id='turn-good')]})})
        answer = self.runtime.client.request.side_effect
        failures = [RpcRejected('rejected')]

        def request(method, params=None, **kwargs):
            if method == 'turn/start' and params['threadId'] == 'bad' and failures:
                raise failures.pop()
            return answer(method, params, **kwargs)

        self.runtime.client.request.side_effect = request
        completed = [self.runtime.continue_batch(self.runtime.client) for _ in range(2)]

        self.assertEqual(completed, [True, True])
        self.assertEqual([value['threadId'] for value in self.started()], ['bad', 'good'])

    def test_continuation_batches_preserve_progress_at_the_time_budget(self):
        """예산 경계의 대화까지 다음 묶음에서 이어 처리해 어느 대화도 계속 누락되지 않는다."""
        clock = [0]
        self.answer({f't{i}': ('idle', {'data': [dict(LIMITED['data'][0], id=f'turn-{i}')]})
                     for i in range(20)})
        answer = self.runtime.client.request.side_effect

        def slow(method, params=None, **kwargs):
            clock[0] += 2
            return answer(method, params, **kwargs)

        self.runtime.client.request.side_effect = slow
        with patch('runtime.time.monotonic', side_effect=lambda: clock[0]):
            for _ in range(30):
                if self.runtime.continue_limited():
                    break
            else:
                self.fail('scan did not finish')
        self.assertEqual(len(self.started()), 20)
        self.assertEqual(len({value['threadId'] for value in self.started()}), 20)

    def test_one_thread_timeout_does_not_repeat_at_the_head_of_every_batch(self):
        """한 대화가 예산 끝까지 시간 초과해도 다음 묶음은 뒤 대화로 진행한다."""
        clock = [0]
        self.answer({'bad': ('idle', LIMITED), 'good': ('idle', {
            'data': [dict(LIMITED['data'][0], id='good-turn')]})})
        answer = self.runtime.client.request.side_effect

        def request(method, params=None, timeout=30):
            if method == 'thread/read' and params['threadId'] == 'bad':
                clock[0] += timeout
                raise UsageUnavailable('thread read timed out')
            return answer(method, params, timeout)

        self.runtime.client.request.side_effect = request
        with patch('runtime.time.monotonic', side_effect=lambda: clock[0]):
            self.assertFalse(self.runtime.continue_batch(self.runtime.client))
            with self.assertRaises(UsageUnavailable):
                self.runtime.continue_batch(self.runtime.client)
        self.assertEqual([value['threadId'] for value in self.started()], ['good'])

    def test_definite_pre_send_failure_can_retry_after_reconnection(self):
        """전송하기 전 끊긴 연결은 복구 후 자동 이어하기를 다시 시도한다."""
        from rpc import RpcNotSent
        self.answer({'t1': ('idle', LIMITED)})
        answer = self.runtime.client.request.side_effect
        failures = [RpcNotSent('connection was already closed')]

        def request(method, params=None, **kwargs):
            if method == 'turn/start' and failures:
                raise failures.pop()
            return answer(method, params, **kwargs)

        self.runtime.client.request.side_effect = request
        with self.assertRaises(UsageUnavailable):
            self.runtime.continue_limited()
        self.runtime.continue_limited()
        self.assertEqual(len(self.started()), 2)

    def test_unconfirmed_continuation_is_reported_without_failing_later_batches(self):
        """응답을 잃은 이어하기는 확인 필요 건수로만 남고 그 대화가 loaded로 남아 있어도 다음 배치는 정상 완료한다."""
        self.answer({'t1': ('idle', LIMITED)})
        self.runtime.uncertain_continuations, self.runtime.continued = {'t1': 'turn-1'}, {'t1': 'turn-1'}

        completed = [self.runtime.continue_batch(self.runtime.client) for _ in range(3)]

        self.assertEqual(completed, [True] * 3)
        self.assertEqual(self.started(), [])
        self.assertEqual(self.runtime.uncertain_continuations, {'t1': 'turn-1'})

    def test_uncertain_turn_start_is_not_blindly_replayed(self):
        """응답을 잃은 재개는 이미 실행됐을 수 있으므로 같은 한도 오류로 중복 전송하지 않는다."""
        self.answer({'t1': ('idle', LIMITED)})
        answer = self.runtime.client.request.side_effect

        def request(method, params=None, **kwargs):
            if method == 'turn/start':
                raise UsageUnavailable('connection ended after send')
            return answer(method, params, **kwargs)

        self.runtime.client.request.side_effect = request
        with self.assertRaises(UsageUnavailable):
            self.runtime.continue_limited()
        self.runtime.continue_batch(self.runtime.client)
        self.assertEqual(len(self.started()), 1)
        self.assertEqual(self.runtime.uncertain_continuations, {'t1': 'turn-1'})
        self.answer({'t1': ('idle', {'data': [{'id': 'new-turn', 'status': 'completed'}]})})
        self.runtime.continue_limited()
        self.assertEqual(self.runtime.uncertain_continuations, {})


class SwitchingTest(unittest.TestCase):
    def setUp(self):
        self.profiles = {name: Mock(account_id=name) for name in ("company", "personal")}
        for name, profile in self.profiles.items():
            profile.tokens.return_value = {"accessToken": "dummy", "chatgptAccountId": name}
            profile.usage.return_value = usage(10, 9999, 1000)
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        settle = patch('runtime.SWITCH_SETTLE_SECONDS', 0)
        settle.start()
        self.addCleanup(settle.stop)
        self.runtime = Runtime(self.profiles, home=self.home)
        self.runtime.active = "company"
        self.runtime.client = Mock(closed=False)
        self.addCleanup(self.runtime.close)

    def test_slow_idle_scan_returns_control_and_rejects_activity_during_scan(self):
        """느린 전체 점검은 감독을 막지 않으며 그 사이 새 활동이 관측되면 다시 검사한다."""
        entered, release = threading.Event(), threading.Event()

        def scan(_client, **_kwargs):
            entered.set()
            release.wait(2)
            return True

        with patch('runtime.all_idle', side_effect=scan):
            started = time.monotonic()
            try:
                self.assertFalse(self.runtime.select('personal'))
                self.assertLess(time.monotonic() - started, .5)
                self.assertTrue(entered.wait(.5))
                self.runtime.activity('thread/status/changed', {'status': {'type': 'active'}})
                release.set()
                self.runtime.idle_job['future'].result(timeout=1)
                self.assertFalse(self.runtime.select('personal'))
                self.assertNotIn('account/login/start', [
                    call.args[0] for call in self.runtime.client.request.call_args_list])
            finally:
                release.set()

    def test_switch_wait_reads_the_busy_thread_before_rereading_every_loaded_thread(self):
        """전환을 기다리는 동안 직전에 바빴던 대화가 아직 바쁘면 그 대화만 읽고 쉬게 된 뒤에만 전체를 다시 읽는다."""
        busy = {'work'}
        def request(method, params=None, **kwargs):
            if method == 'thread/loaded/list':
                return {'data': ['quiet-1', 'quiet-2', 'work']}
            return {'thread': {'status': {'type': 'active' if params['threadId'] in busy else 'idle'}}}
        self.runtime.client.request.side_effect = request
        tokens = self.profiles['personal'].tokens()
        def scan():
            self.runtime.client.request.reset_mock()
            idle = self.runtime.idle_ready('personal', tokens)
            if self.runtime.idle_job is not None:
                self.runtime.idle_job['future'].result(timeout=1)
                idle = self.runtime.idle_ready('personal', tokens)
            return idle, [call.args[1].get('threadId') for call in self.runtime.client.request.call_args_list]

        first, still_busy = scan(), scan()
        busy.clear()
        finished = scan()

        self.assertEqual(first, (False, [None, 'quiet-1', 'quiet-2', 'work']))
        self.assertEqual(still_busy, (False, ['work']))
        self.assertEqual(finished, (True, ['work', None, 'quiet-1', 'quiet-2', 'work']))

    def test_token_preparation_finishes_before_the_idle_snapshot(self):
        """토큰 갱신 중 시작된 작업은 유휴 검사에서 발견하고 로그인을 바꾸지 않는다."""
        active = [False]

        def tokens():
            active[0] = True
            return {'accessToken': 'fixture', 'chatgptAccountId': 'personal'}

        self.profiles['personal'].tokens.side_effect = tokens
        with patch('runtime.all_idle', side_effect=lambda *_args, **_kwargs: not active[0]):
            self.assertFalse(self.runtime.select('personal'))
        self.assertNotIn('account/login/start', [
            call.args[0] for call in self.runtime.client.request.call_args_list])

    def test_exhausted_or_unavailable_target_never_changes_login(self):
        """이전 조회에 여유가 있었어도 전환 직전 한도를 확인할 수 없으면 로그인하지 않는다."""
        for result in (usage(100, 9999, 1000), UsageUnavailable('offline')):
            with self.subTest(result=result):
                self.runtime.client.request.return_value = {'data': []}
                self.profiles['personal'].usage.side_effect = [result]
                with self.assertRaises(UsageUnavailable):
                    self.runtime.select('personal')
                self.assertEqual(self.runtime.active, 'company')
                self.assertNotIn('account/login/start', [
                    call.args[0] for call in self.runtime.client.request.call_args_list])

    def test_active_work_is_not_interrupted_or_reauthenticated(self):
        self.runtime.client.request.side_effect = [
            {"data": ["work"]}, {"thread": {"status": {"type": "active"}}},
        ]
        self.assertFalse(self.runtime.select("personal"))
        self.assertEqual(self.runtime.active, "company")
        methods = [call.args[0] for call in self.runtime.client.request.call_args_list]
        self.assertNotIn("account/login/start", methods)
        self.assertNotIn("turn/interrupt", methods)

    def test_idle_switch_is_verified(self):
        self.runtime.client.request.side_effect = [
            {"data": []}, {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}, {"data": []}, {"type": "chatgptAuthTokens"}, {"accountId": "personal", "rateLimits": {"primary": {"usedPercent": 10}}},
        ]
        self.assertTrue(self.runtime.select("personal"))
        self.assertEqual(self.runtime.active, "personal")

    def test_switch_without_an_account_id_in_usage_is_verified_by_account_read(self):
        """전환 뒤 사용량 응답에 accountId가 없으면 같은 연결의 account/read workspace로 확인한다."""
        self.runtime.client.request.side_effect = [
            {"data": []}, {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}},
            {"data": []},  # the loaded threads read again right before the login (S-042)
            {"type": "chatgptAuthTokens"}, {"accountId": None, "rateLimits": {"primary": {"usedPercent": 10}}},
            {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'personal'}},
        ]
        self.assertTrue(self.runtime.select("personal"))
        self.assertEqual(self.runtime.active, "personal")

    def test_reading_from_the_same_cycle_is_not_read_again_before_login(self):
        """감독이 방금 읽은 대상 계정 값이 있으면 로그인 전에 다시 조회하지 않고, 유휴를 기다리느라 늦어진 전환만 다시 읽는다."""
        for age, lookups in ((1, 0), (60, 1)):
            with self.subTest(age=age):
                self.profiles['personal'].usage.reset_mock()
                self.runtime.active, self.runtime.observed_account_id = 'company', None
                self.runtime.client.request.side_effect = [
                    {"data": []}, {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}},
                    {"data": []},  # 로그인 직전 유휴 재확인(is_still_idle)
                    {"type": "chatgptAuthTokens"}, {"accountId": "personal", "rateLimits": {"primary": {"usedPercent": 10}}},
                ]

                with patch('runtime.time.time', return_value=2000):
                    switched = self.runtime.select('personal', reading=usage(10, 9999, 2000 - age))

                self.assertEqual((switched, self.profiles['personal'].usage.call_count), (True, lookups))

    def test_activity_during_the_final_quota_check_postpones_login(self):
        self.runtime.client.request.return_value = {'data': []}
        def quota():
            self.runtime.activity('turn/started', {'threadId': 'new'})
            return usage(10, 9999, 1000)
        self.profiles['personal'].usage.side_effect = quota
        self.assertFalse(self.runtime.select('personal'))
        self.assertNotIn('account/login/start', [c.args[0] for c in self.runtime.client.request.call_args_list])

    def test_terminal_turn_started_during_the_target_quota_check_postpones_login(self):
        """감독이 구독하지 않는 터미널 대화에서 대상 계정 사용량 조회 중 턴이 시작되면 로그인 직전 재확인이 전환을 미룬다."""
        started = []
        def request(method, params=None, **kwargs):
            if method == 'thread/loaded/list':
                return {'data': ['terminal']}
            if method == 'thread/read':
                return {'thread': {'status': {'type': 'active' if started else 'idle'}}}
            if method == 'account/read':
                return {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}
            if method == 'account/rateLimits/read':
                return {'accountId': 'personal', 'rateLimits': {'primary': {'usedPercent': 10}}}
            return {}
        def quota():
            started.append('turn/started reached only the terminal connection')
            return usage(10, 9999, 1000)
        self.runtime.client.request.side_effect = request
        self.runtime.idle_ready = Mock(return_value=True)
        self.profiles['personal'].usage.side_effect = quota

        changed = self.runtime.select('personal')

        self.assertFalse(changed)
        self.assertEqual(self.runtime.active, 'company')
        self.assertNotIn('account/login/start', [call.args[0] for call in self.runtime.client.request.call_args_list])

    def test_terminals_hold_new_turns_from_the_final_idle_check_through_the_login(self):
        """감독은 마지막 유휴 확인부터 로그인과 그 확인까지 공유 소켓 옆에 전환 표시(자기 pid, 전환 전체를 덮는 만료)를
        두고 끝나면 지운다. 터미널 중계기는 그동안 새 턴을 붙잡는다."""
        gate = self.runtime.socket.with_name(SWITCH_GATE)
        seen = []
        def request(method, params=None, **kwargs):
            mark = json.loads(gate.read_text()) if gate.exists() else None
            seen.append((method, mark and (mark['pid'], 0 < mark['expires_at'] - time.time() <= SWITCH_HOLD_SECONDS)))
            if method == 'thread/loaded/list':
                return {'data': []}
            if method == 'account/read':
                return {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}
            if method == 'account/rateLimits/read':
                return {'accountId': 'personal', 'rateLimits': {'primary': {'usedPercent': 10}}}
            return {}
        self.runtime.client.request.side_effect = request

        changed = self.runtime.select('personal')

        held = (os.getpid(), True)
        self.assertTrue(changed)
        self.assertEqual(seen, [('thread/loaded/list', None), ('account/read', None), ('thread/loaded/list', held),
                                ('account/login/start', held), ('account/rateLimits/read', held)])
        self.assertFalse(gate.exists())

    def test_final_idle_check_rereads_every_loaded_thread_within_ten_seconds(self):
        """로그인 직전 재확인은 전환 표시로 터미널의 새 턴을 붙잡은 채 loaded 대화를 모두 다시 읽으므로 그 예산(10초)이
        새 턴이 기다리는 상한이다. 대화 19개를 하나에 0.2초씩(전체 4초) 읽는 서버도 모두 쉬면 전환하고(예산이 2초일 때는
        끝까지 쉬어도 전환하지 못했다), 다시 읽는 데 10초를 넘기는 서버(60개, 12초)는 로그인하지 않고 표시를 지운다."""
        gate = self.runtime.socket.with_name(SWITCH_GATE)
        for count, switched in ((19, True), (60, False)):
            with self.subTest(count=count):
                clock, logins = [1000.0], []
                def request(method, params=None, **kwargs):
                    clock[0] += .2
                    if method == 'thread/loaded/list':
                        return {'data': [f'idle-{index}' for index in range(count)]}
                    if method == 'thread/read':
                        return {'thread': {'status': {'type': 'idle'}}}
                    if method == 'account/read':
                        return {'account': {'type': 'chatgpt'},
                                'workspaceRouting': {'chatgptAccountId': logins[-1] if logins else 'company'}}
                    if method == 'account/login/start':
                        logins.append(params['chatgptAccountId'])
                    if method == 'account/rateLimits/read':
                        return {'accountId': 'personal', 'rateLimits': {'primary': {'usedPercent': 10}}}
                    return {}
                self.runtime.active, self.runtime.observed_account_id = 'company', None
                self.runtime.client.request.side_effect = request

                with patch('runtime.time.monotonic', side_effect=lambda: clock[0]), \
                        patch.object(self.runtime, 'worker_pool', return_value=SynchronousExecutor()):
                    changed = self.runtime.select('personal')

                self.assertEqual((changed, logins), (switched, ['personal'] if switched else []))
                self.assertFalse(gate.exists())

    def test_a_failed_login_removes_the_switch_mark(self):
        """로그인 요청이 실패해도 감독은 전환 표시를 지워 터미널 중계기가 붙잡은 턴을 바로 보내게 한다."""
        gate = self.runtime.socket.with_name(SWITCH_GATE)
        marked = []
        def request(method, params=None, **kwargs):
            if method == 'account/login/start':
                marked.append(gate.exists())
                raise RpcRejected('Codex account/login/start failed')
            if method == 'account/read':
                return {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}
            return {'data': []}
        self.runtime.client.request.side_effect = request

        with self.assertRaises(RpcRejected):
            self.runtime.select('personal')

        self.assertEqual(marked, [True])
        self.assertFalse(gate.exists())

    def test_rollback_does_not_cut_a_terminal_turn_started_during_a_slow_check(self):
        """로그인 뒤 확인이 전환 표시 시간(10초)을 넘기면 터미널 중계기는 붙잡은 턴을 보낸다. 그 뒤 확인이 실패해도
        되돌리는 로그인은 표시를 다시 두고 유휴를 확인하며, 그사이 시작된 터미널 턴이 있으면 보내지 않는다."""
        gate = self.runtime.socket.with_name(SWITCH_GATE)
        logins, checked = [], []
        def request(method, params=None, **kwargs):
            if method == 'thread/loaded/list':
                return {'data': ['terminal']}
            if method == 'thread/read':
                return {'thread': {'status': {'type': 'active' if checked else 'idle'}}}
            if method == 'account/read':
                return {'account': {'type': 'chatgpt'},
                        'workspaceRouting': {'chatgptAccountId': logins[-1][0] if logins else 'company'}}
            if method == 'account/login/start':
                logins.append((params['chatgptAccountId'], gate.exists()))
                return {}
            if method == 'account/rateLimits/read':
                checked.append('answered after the hold ended; a terminal turn started meanwhile')
                return {'accountId': 'personal', 'rateLimits': {'primary': {'usedPercent': 95}}}
            return {}
        self.runtime.client.request.side_effect = request
        self.runtime.idle_ready = Mock(return_value=True)

        with self.assertRaisesRegex(UsageUnavailable, 'rejected the target workspace capacity'):
            self.runtime.select('personal')

        self.assertEqual(logins, [('personal', True)])
        self.assertEqual(self.runtime.active, 'personal')
        self.assertFalse(gate.exists())

    def test_rollback_is_sent_while_terminals_hold_new_turns(self):
        """확인이 실패하고 터미널이 모두 쉬면 원래 계정으로 되돌리는 로그인은 다시 둔 전환 표시 안에서 나간다."""
        gate = self.runtime.socket.with_name(SWITCH_GATE)
        logins = []
        def request(method, params=None, **kwargs):
            if method == 'account/read':
                return {'account': {'type': 'chatgpt'},
                        'workspaceRouting': {'chatgptAccountId': logins[-1][0] if logins else 'company'}}
            if method == 'account/login/start':
                mark = json.loads(gate.read_text())
                logins.append((params['chatgptAccountId'], 0 < mark['expires_at'] - time.time() <= SWITCH_HOLD_SECONDS))
                return {}
            if method == 'account/rateLimits/read':
                return {'accountId': 'personal', 'rateLimits': {'primary': {'usedPercent': 95}}}
            return {'data': []}
        self.runtime.client.request.side_effect = request
        self.runtime.idle_ready = Mock(return_value=True)
        held_at = []
        hold = self.runtime.hold_new_turns
        def recorded_hold():
            held_at.append(len(logins))
            return hold()
        self.runtime.hold_new_turns = recorded_hold

        with self.assertRaises(UsageUnavailable):
            self.runtime.select('personal')

        self.assertEqual(logins, [('personal', True), ('company', True)])
        self.assertEqual(held_at, [0, 1])
        self.assertEqual(self.runtime.active, 'company')
        self.assertFalse(gate.exists())

    def test_manual_switch_reauthenticates_without_waiting_for_active_work(self):
        """수동 전환은 실행 중인 대화가 있어도 새 계정으로 로그인하고 검증한다."""
        def request(method, params=None):
            if method == "thread/loaded/list":
                return {"data": ["working"]}
            if method == "thread/read":
                return {"thread": {"status": {"type": "active"}}}
            if method == "account/read":
                return {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}
            if method == "account/login/start":
                return {"type": "chatgptAuthTokens"}
            if method == "account/rateLimits/read":
                return {"accountId": "personal", "rateLimits": {"primary": {"usedPercent": 10}}}
            raise AssertionError(method)
        self.runtime.client.request.side_effect = request

        changed = self.runtime.select("personal", force=True)

        self.assertTrue(changed)
        self.assertEqual(self.runtime.active, "personal")

    def test_the_configured_threshold_decides_the_last_check_before_login(self):
        """로그인 직전 마지막 사용량 확인도 설정한 기준을 쓴다: 92%는 기본 90에서 막고 기준 95에서는 바꾼다."""
        def request(method, params=None):
            if method == "account/read":
                return {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}
            if method == "account/login/start":
                return {"type": "chatgptAuthTokens"}
            if method == "account/rateLimits/read":
                return {"accountId": "personal", "rateLimits": {"primary": {"usedPercent": 10}}}
            return {"data": []}
        self.profiles["personal"].usage.return_value = usage(92, 9999, 1000)
        configured = Runtime(self.profiles, home=self.home, policy=StrictPriorityPolicy(95, 60))
        self.addCleanup(configured.close)
        configured.active, configured.client = "company", Mock(closed=False)
        configured.client.request.side_effect = request

        with self.assertRaisesRegex(UsageUnavailable, "no longer has available quota"):
            self.runtime.select("personal", force=True)
        changed = configured.select("personal", force=True)

        self.assertEqual((changed, configured.active), (True, "personal"))

    def test_failed_manual_switch_restores_the_previous_account(self):
        """수동 전환이 실패해도 서버 확인값이 이미 원래 계정이면 다시 로그인하지 않는다."""
        self.runtime.client.request.side_effect = [
            {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}, {}, {"accountId": "unexpected"},
            {"account": {"type": "chatgpt"}, "workspaceRouting": {"chatgptAccountId": "company"}},
        ]

        with self.assertRaises(UsageUnavailable):
            self.runtime.select("personal", force=True)

        self.assertEqual(self.runtime.active, "company")
        self.profiles['company'].tokens.assert_not_called()

    def test_closed_connection_is_replaced_without_logging_in_again(self):
        """감독 연결이 끊기면 같은 서버에 새로 붙는다. 계정이 그대로면 다시 로그인하지 않는다(로그인하면 모든 스레드의 MCP가 재시작된다)."""
        old = self.runtime.client
        old.closed = True
        with patch("runtime.Rpc") as rpc:
            rpc.return_value.request.return_value = {
                "account": {"type": "chatgpt"}, "workspaceRouting": {"chatgptAccountId": "company"}}

            changed = self.runtime.select("company")

        self.assertTrue(changed)
        self.assertEqual(self.runtime.client, rpc.return_value)
        old.close.assert_called_once_with()
        self.assertEqual([call.args[0] for call in rpc.return_value.request.call_args_list],
                         ["account/read"])

    def test_wrong_identity_rolls_back(self):
        account = lambda name: {"account": {"type": "chatgpt"}, "workspaceRouting": {"chatgptAccountId": name}}
        self.runtime.client.request.side_effect = [
            {"data": []}, account('company'), {"data": []}, {}, {"accountId": "unexpected"}, account('personal'),
            {"data": []},  # 되돌리기 직전 유휴 재확인
            account('personal'), {}, account('company'),
        ]
        with self.assertRaises(UsageUnavailable):
            self.runtime.select("personal")
        self.assertEqual(self.runtime.active, "company")
        self.profiles["company"].tokens.assert_called_once()

    def test_failed_rollback_does_not_claim_an_unverified_active_account(self):
        self.runtime.client.request.side_effect = [
            {"data": []}, {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}, {"data": []}, {}, {"accountId": "unexpected"}, UsageUnavailable("offline"),
        ]
        with self.assertRaises(UsageUnavailable):
            self.runtime.select("personal")
        self.assertIsNone(self.runtime.active)

    def test_logout_announced_by_the_server_is_read_before_trusting_the_cached_account(self):
        """다른 터미널의 /logout으로 서버 계정이 바뀌었다는 알림을 받으면 다음 선택에서 서버 계정을 다시 읽는다."""
        def request(method, params=None, **kwargs):
            if method == 'account/read':
                return {'account': None}
            if method == 'thread/loaded/list':
                return {'data': ['work']}
            return {'thread': {'status': {'type': 'active'}}}
        self.runtime.client.request.side_effect = request
        self.runtime.activity('account/updated', {'authMode': None})

        changed = self.runtime.select('company')

        self.assertFalse(changed)
        self.assertIsNone(self.runtime.active)
        self.assertIn('account/read', [call.args[0] for call in self.runtime.client.request.call_args_list])

    def test_token_refresh_cannot_select_an_unknown_workspace(self):
        with self.assertRaises(UsageUnavailable):
            self.runtime.refresh({"previousAccountId": "other"})
        for profile in self.profiles.values():
            profile.tokens.assert_not_called()

    def test_refresh_uses_original_profile_for_requested_identity(self):
        self.runtime.refresh({"previousAccountId": "company"})
        self.profiles["company"].tokens.assert_called_once_with(force=True)
        self.profiles["personal"].tokens.assert_not_called()


class MonitorTest(unittest.TestCase):
    def setUp(self):
        isolate_supervisor(self)

    def test_slow_lookup_does_not_hold_up_the_loop(self):
        """한 계정 조회가 응답하지 않아도 감독 루프는 2초 주기 일을 계속하고, 조회 결과는 도착하면 반영한다."""
        release, looped, applied = threading.Event(), threading.Event(), threading.Event()
        clock = [1000]
        stop = Mock()
        stop.is_set.side_effect = lambda: applied.is_set() or clock[0] > 100000

        def wait(_):
            clock[0] += 2
            if clock[0] >= 1010:
                looped.set()
            time.sleep(.001)

        stop.wait.side_effect = wait
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        runtime.select.side_effect = lambda *_, **__: applied.set() or True
        fresh = {'company': usage(10, 9999, 1000), 'personal': usage(10, 9999, 1000)}

        def collect(*_):
            release.wait(5)
            return fresh, {}

        with ThreadPoolExecutor(max_workers=3) as lookups, patch('supervisor.USAGE_LOOKUPS', lookups), \
             patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.collect', side_effect=collect), patch('supervisor.save'), \
             patch('supervisor.preference', return_value={}):
            loop = threading.Thread(target=monitor, args=(runtime, {}, stop, {}))
            loop.start()
            try:
                self.assertTrue(looped.wait(2))
                self.assertFalse(applied.is_set())
            finally:
                release.set()
                loop.join(5)

        self.assertTrue(applied.is_set())

    def test_request_during_a_lookup_is_answered_by_the_next_lookup(self):
        """조회 중에 들어온 exec의 즉시 조회 요청에는 진행 중이던 조회가 아니라 끝난 뒤 새로 시작한 조회로 답한다."""
        clock, started, acknowledged = [1000], [], []
        lookups = []
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > 1010

        def wait(_):
            clock[0] += 2
            if clock[0] in (1006, 1010):
                lookups[-1].set_result(({'company': usage(10, 9999, clock[0])}, {}))

        def submit(function, *args):
            started.append(clock[0])
            lookups.append(Future())
            return lookups[-1]

        def save(state):
            acknowledged.append((clock[0], state.get('usage_request_at', 0)))

        stop.wait.side_effect = wait
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        runtime.select.return_value = True
        request = Path('usage-request.json')
        with patch('supervisor.USAGE_LOOKUPS', Mock(submit=submit)), \
             patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.changed_file', side_effect=lambda path: (
                 {'requested_at': 1003} if path.name == request.name and clock[0] >= 1003 else {})), \
             patch('supervisor.save', side_effect=save), patch('supervisor.preference', return_value={}):
            monitor(runtime, {}, stop, {})

        self.assertEqual(started, [1000, 1008])
        self.assertEqual([at for at, request_at in acknowledged if request_at == 1003][0], 1010)

    def run_lookups(self, state, active, percents, until, requested_at=None):
        """state로 시작해 until까지 감독을 돌리고 (조회 시각, 읽은 계정)과 전환 대상을 돌려준다. requested_at부터는
        사용량 조회 요청(usage-request.json)이 들어와 있다."""
        clock, reads, selected = [1000], [], []
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > until
        stop.wait.side_effect = lambda _: clock.__setitem__(0, clock[0] + 2)
        runtime = Mock(active=active, policy=DEFAULT_POLICY)

        def select(name, **_):
            if name != runtime.active:
                selected.append(name)
            runtime.active = name
            return True

        def collect(_profiles, _runtime, names):
            reads.append((clock[0], sorted(names)))
            return {name: usage(percents(name, clock[0]), 9_999_999, clock[0]) for name in names}, {}

        def changed_file(path):
            requested = requested_at is not None and clock[0] >= requested_at
            return {'requested_at': requested_at} if requested and path.name == 'usage-request.json' else {}

        runtime.select.side_effect = select
        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.collect', side_effect=collect), \
             patch('supervisor.changed_file', side_effect=changed_file), \
             patch('supervisor.save'), patch('supervisor.preference', return_value={}):
            monitor(runtime, {'company': Mock(), 'personal': Mock()}, stop, state)
        return reads, selected

    def test_other_account_is_read_at_once_when_the_preferred_reaches_the_threshold(self):
        """기준 아래인 회사를 쓰는 동안 개인은 540초를 넘기기 전에만 읽다가, 회사가 기준에 닿으면 바로 개인까지 읽어 넘긴다."""
        both = ['company', 'personal']

        reads, switched = self.run_lookups({'preferred': 'company'}, 'company',
                                           lambda name, at: 10 if name == 'personal' else (85 if at < 1100 else 95),
                                           until=1130)

        self.assertEqual(reads, [(1000, both), (1120, ['company']), (1122, both)])
        self.assertEqual(switched, ['personal'])

    def test_reading_from_before_a_passed_reset_is_read_again_before_it_decides(self):
        """읽지 않은 개인의 마지막 값(95%)이 이미 지난 초기화 전 값이면, 회사가 기준에 닿았을 때 그 값으로 지금 계정을
        유지하지 않고 개인을 바로 다시 읽어 넘긴다."""
        state = {'preferred': 'company', 'accounts': {'company': usage(80, 9_999_999, 990),
                                                      'personal': usage(95, 990, 900)}}

        reads, switched = self.run_lookups(state, 'company', lambda name, _: 92 if name == 'company' else 0,
                                           until=1010)

        self.assertEqual(reads, [(1000, ['company']), (1002, ['company', 'personal'])])
        self.assertEqual(switched, ['personal'])

    def test_preferred_account_blocked_until_its_reset_is_not_read_but_still_decides(self):
        """창 사용률로 막힌 회사는 알려진 초기화 전이고 읽은 지 30분이 안 됐으면 다시 읽지 않고 마지막 값으로 판단한다(개인도
        기준 이상이면 지금 계정 유지)."""
        for personal in (10, 95):
            with self.subTest(personal=personal):
                state = {'preferred': 'company', 'accounts': {'company': usage(95, 9_999_999, 900),
                                                              'personal': usage(personal, 9_999_999, 900)}}

                reads, switched = self.run_lookups(state, 'personal', lambda name, _: personal, until=1010)

                self.assertEqual(reads, [(1000, ['personal'])])
                self.assertEqual((switched, state['desired'], state['status']), ([], 'personal', 'ready'))

    def test_blocked_account_is_read_again_after_30_minutes_and_an_early_reset_moves_to_it(self):
        """창 사용률로 막힌 개인은 알려진 초기화 전이라도 읽은 지 30분이 지나면 다시 읽는다. 예정보다 먼저 초기화돼
        0%가 되고 다음 초기화가 늦춰졌으면 100%인 회사에서 개인으로 옮긴다."""
        state = {'preferred': 'personal', 'accounts': {'company': usage(100, 9_999_999, 990),
                                                       'personal': usage(95, 500_000, 1000 - 1800)}}

        reads, switched = self.run_lookups(state, 'company', lambda name, _: 100 if name == 'company' else 0,
                                           until=1010)

        self.assertEqual(reads, [(1000, ['company', 'personal'])])
        self.assertEqual(switched, ['personal'])

    def test_usage_request_reads_every_account(self):
        """사용량 조회 요청에는 읽은 지 30분이 안 된 막힌 계정까지 모두 새로 읽어 답한다."""
        state = {'preferred': 'personal', 'accounts': {'company': usage(100, 9_999_999, 990),
                                                       'personal': usage(95, 9_999_999, 990)}}

        reads, switched = self.run_lookups(state, 'company', lambda name, _: 100 if name == 'company' else 0,
                                           until=1010, requested_at=1004)

        self.assertEqual(reads, [(1000, ['company']), (1004, ['company', 'personal'])])
        self.assertEqual(switched, ['personal'])

    def test_failed_candidate_check_backs_off_for_that_version(self):
        """새 버전 후보 확인이 계속 실패하면 그 버전은 15초에서 30분까지 간격을 늘려 다시 보고, 상태에 실패 이유를 남긴다."""
        clock, checked = [1000], []
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > 1300
        stop.wait.side_effect = lambda _: clock.__setitem__(0, clock[0] + 2)
        runtime = Mock(active='company', policy=DEFAULT_POLICY, upgrade_inspection=None, upgrade_staging=None)
        runtime.select.return_value = True

        def check_upgrade(*_):
            checked.append(clock[0])
            raise UsageUnavailable('The staged Codex server reported a different version')

        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.check_upgrade', side_effect=check_upgrade), \
             patch('supervisor.collect', return_value=({'company': usage(10, 9999, 1000)}, {})), \
             patch('supervisor.save'), patch('supervisor.preference', return_value={}):
            state = {'runtime_version': '0.169.0', 'upgrade_target': '0.170.0'}
            monitor(runtime, {}, stop, state)

        self.assertEqual(checked, [1000, 1016, 1046, 1106, 1226])
        self.assertEqual(state['upgrade_error'], 'UsageUnavailable: The staged Codex server reported a different version')

    def test_cleanup_error_stays_until_the_retried_thread_is_released(self):
        """구독 정리 재시도를 기다리기만 한 호출은 실패 표시를 지우지 않고, 재시도가 성공해야 지운다."""
        clock, shown = [1000], []
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > 1006

        def wait(_):
            shown.append((clock[0], state.get('release_error')))
            clock[0] += 2

        def release():
            if clock[0] == 1000:
                runtime.release_retries = {'thread': 5}
                raise RpcRejected('Codex thread/unsubscribe failed')
            if clock[0] == 1006:
                runtime.release_retries = {}
                return True
            return False

        stop.wait.side_effect = wait
        runtime = Mock(active='company', policy=DEFAULT_POLICY, release_ids=[], release_cursor=None,
                       release_retries={})
        runtime.select.return_value = True
        runtime.release_subscriptions.side_effect = release
        state = {}
        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.collect', return_value=({'company': usage(10, 9999, 1000)}, {})), \
             patch('supervisor.save'), patch('supervisor.preference', return_value={}):
            monitor(runtime, {}, stop, state)

        failed = 'RpcRejected'
        self.assertEqual(shown, [(1000, failed), (1002, failed), (1004, failed), (1006, None)])

    def test_slow_drain_checks_running_turns_less_and_less_often(self):
        """교체가 120초 안에 끝나지 않아 남은 턴을 끊는 동안에는 확인 간격을 15초에서 2분까지 늘린다."""
        clock, checked = [1000], []
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > 1300
        stop.wait.side_effect = lambda _: clock.__setitem__(0, clock[0] + 2)
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        runtime.select.return_value = True
        runtime.interrupt_running_turns.side_effect = lambda: checked.append(clock[0]) or []
        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.collect', return_value=({'company': usage(10, 9999, 1000)}, {})), \
             patch('supervisor.save'), patch('supervisor.preference', return_value={}):
            monitor(runtime, {}, stop, {'upgrade_status': 'drain_timeout', 'runtime_version': '0.169.0'})

        self.assertEqual(checked, [1000, 1016, 1046, 1106, 1226])

    def test_quiet_loop_sleeps_until_its_next_task(self):
        """할 일이 없으면 2초마다 깨지 않고 다음 할 일(조회, 구독 정리, 상태 저장) 시각까지, 길어도 15초까지 잔다.
        두 계정이 모두 기준 이상이라 이어하기를 미룬 동안에도 마찬가지다."""
        for percent in (10, 95):
            with self.subTest(percent=percent):
                clock, pauses = [1000], []
                stop = Mock()
                stop.is_set.side_effect = lambda: clock[0] > 1600

                def wait(seconds):
                    pauses.append(seconds)
                    clock[0] += seconds

                stop.wait.side_effect = wait
                runtime = Mock(active='company', policy=DEFAULT_POLICY, idle_pending=False)
                runtime.select.return_value = True
                runtime.continue_limited.return_value = True
                with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
                     patch('supervisor.collect', side_effect=lambda *_: ({name: usage(percent, 9999, clock[0])
                                                                         for name in ('company', 'personal')}, {})), \
                     patch('supervisor.save'), patch('supervisor.preference', return_value={}):
                    monitor(runtime, {}, stop, {})

                self.assertLessEqual(len(pauses), 60)
                self.assertEqual(max(pauses), 15)
                self.assertGreater(min(pauses[1:]), 2)

    def test_dark_wake_defers_lookups_and_switches_until_the_mac_fully_wakes(self):
        """다크 웨이크(그래픽 없는 잠깐 깸)에는 사용량 조회와 전환을 미루고 완전히 깨면 바로 한다."""
        clock, polled, switched = [1000], [], []
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > 1010
        stop.wait.side_effect = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        runtime.select.side_effect = lambda name, **_: switched.append((clock[0], name)) or True
        fresh = {'company': usage(95, 9999, 1000), 'personal': usage(10, 9999, 1000)}

        def collect(*_):
            polled.append(clock[0])
            return fresh, {}

        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.collect', side_effect=collect), patch('supervisor.save'), \
             patch('supervisor.preference', return_value={}), \
             patch('supervisor.system_awake', side_effect=lambda **_: clock[0] >= 1006) as awake:
            monitor(runtime, {}, stop, {})

        self.assertEqual(polled, [1006])
        self.assertEqual(switched[0], (1006, 'personal'))

    def test_unknown_power_state_defers_work_for_a_minute_and_leaves_the_reason(self):
        """pmset이 전원 상태를 계속 알려 주지 않으면 60초 동안은 다크 웨이크처럼 조회와 전환을 미루고, 그 뒤에는
        깨어 있다고 보고 조회하고 전환하며 상태 파일에 그 이유를 남긴다."""
        clock, polled, switched = [1000], [], []
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > 1070
        stop.wait.side_effect = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        runtime.select.side_effect = lambda name, **_: switched.append((clock[0], name)) or True
        state = {}

        def collect(*_):
            polled.append(clock[0])
            return {'company': usage(95, 9999, clock[0]), 'personal': usage(10, 9999, clock[0])}, {}

        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.time.monotonic', side_effect=lambda: clock[0]), \
             patch('supervisor.collect', side_effect=collect), patch('supervisor.save'), \
             patch('supervisor.preference', return_value={}), \
             patch('supervisor.system_awake', return_value=None):
            monitor(runtime, {}, stop, state)

        self.assertEqual(polled[0], 1060)
        self.assertEqual(switched[0], (1060, 'personal'))
        self.assertIn('pmset', state['power_state_error'])

    def test_unknown_power_state_is_counted_again_after_each_sleep(self):
        """pmset이 계속 모르면 잠자기 뒤에는 깬 시간으로 60초를 다시 센다. 그 안에 끝나는 다크 웨이크(2~45초)에는
        조회하지 않는다."""
        wall, monotonic, polled = [1000], [50], []
        stop, slept = Mock(), []
        def wait(seconds):
            wall[0] += seconds
            monotonic[0] += seconds
            if wall[0] >= 1100 and not slept:
                slept.append(wall[0])
                wall[0] += 3600
        stop.wait.side_effect = wait
        stop.is_set.side_effect = lambda: monotonic[0] > 50 + 100 + 45
        runtime = Mock(active='company', policy=DEFAULT_POLICY)

        def collect(*_):
            polled.append(monotonic[0])
            return {'company': usage(10, 99999, wall[0]), 'personal': usage(10, 99999, wall[0])}, {}

        with patch('supervisor.time.time', side_effect=lambda: wall[0]), \
             patch('supervisor.time.monotonic', side_effect=lambda: monotonic[0]), \
             patch('supervisor.collect', side_effect=collect), patch('supervisor.save'), \
             patch('supervisor.preference', return_value={}), patch('supervisor.poll_delay', return_value=1), \
             patch('supervisor.system_awake', return_value=None):
            monitor(runtime, {}, stop, {})

        self.assertEqual(min(polled), 50 + 60)
        self.assertEqual([at for at in polled if at > 50 + 100], [])

    def test_power_state_is_asked_again_only_after_a_sleep(self):
        """전환을 기다리며 2초마다 깨는 동안 pmset은 처음 한 번만 묻고, 그사이 잠들었다 깨면(벽시계만 앞섬) 다시 묻는다."""
        wall, monotonic = [1000], [50]
        stop, slept = Mock(), []
        def wait(seconds):
            wall[0] += seconds
            monotonic[0] += seconds
            if wall[0] >= 1600 and not slept:
                slept.append(wall[0])
                wall[0] += 3600
        stop.wait.side_effect = wait
        stop.is_set.side_effect = lambda: monotonic[0] > 50 + 1200
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        runtime.select.return_value = False
        fresh = {'company': usage(95, 99999, 1000), 'personal': usage(10, 99999, 1000)}

        with patch('supervisor.time.time', side_effect=lambda: wall[0]), \
             patch('supervisor.time.monotonic', side_effect=lambda: monotonic[0]), \
             patch('supervisor.collect', return_value=(fresh, {})), patch('supervisor.save'), \
             patch('supervisor.preference', return_value={}), \
             patch('supervisor.system_awake', return_value=True) as awake:
            monitor(runtime, {}, stop, {})

        self.assertGreater(runtime.select.call_count, 20)
        self.assertEqual(awake.call_count, 2)

    def test_immediate_request_survives_failure_and_is_consumed_on_success(self):
        """즉시 전환은 일시 오류 뒤 재시도까지 유지하고 성공 뒤에는 자동 규칙으로 돌아온다."""
        clock, forces = [1000], []
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] >= 1183
        stop.wait.side_effect = lambda _: clock.__setitem__(0, clock[0] + 61)

        def select(name, *, force=False, reading=None):
            forces.append(force)
            if len(forces) == 1:
                raise UsageUnavailable('transient fixture failure')
            runtime.active = name
            return True

        runtime.select.side_effect = select
        fresh = {name: usage(10, 9999, 1000) for name in ('company', 'personal')}
        state = {}
        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
                patch('supervisor.collect', return_value=(fresh, {})), patch('supervisor.save'), \
                patch('supervisor.preference', return_value={
                    'preferred': 'personal', 'immediate': True, 'requested_at': 999}):
            monitor(runtime, {}, stop, state)

        self.assertEqual(forces, [True, True, False])
        self.assertEqual(state['active'], 'personal')

    def test_busy_switch_checks_back_off_and_manual_request_runs_immediately(self):
        """유휴 확인 실패는 간격을 늘리고 새 수동 요청은 대기 간격을 초기화한다."""
        for manual in (False, True):
            with self.subTest(manual=manual):
                clock, selected = [1000], []
                stop = Mock()
                stop.is_set.side_effect = lambda: clock[0] > 1060
                stop.wait.side_effect = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
                runtime = Mock(active='company', policy=DEFAULT_POLICY)
                runtime.select.side_effect = lambda *args, **kwargs: selected.append(clock[0]) or False
                fresh = {'company': usage(95, 9999, 1000), 'personal': usage(10, 9999, 1000)}
                state = {}
                with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
                        patch('supervisor.collect', return_value=(fresh, {})), patch('supervisor.save'), \
                        patch('supervisor.preference', side_effect=lambda: (
                            {'preferred': 'personal', 'requested_at': 1010, 'immediate': True}
                            if manual and clock[0] >= 1010 else {})):
                    monitor(runtime, {}, stop, state)
                self.assertLessEqual(len(selected), 10)
                self.assertEqual(state['status'], 'waiting_for_idle')
                if manual:
                    self.assertIn(1010, selected)
                else:
                    self.assertEqual(selected, [1000, 1002, 1006, 1014, 1030, 1060])

    def test_account_observation_runs_only_with_usage_polling(self):
        """2초마다 도는 대기 루프에서는 조회하지 않고 사용량 조회 주기에 계정도 확인한다."""
        clock = [1000]
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > 1122
        stop.wait.side_effect = lambda _: clock.__setitem__(0, clock[0] + 2)
        runtime = Mock(active="company", policy=DEFAULT_POLICY)
        runtime.select.return_value = True
        observed_at, polled_at = [], []
        runtime.observe_account.side_effect = lambda: observed_at.append(clock[0])
        fresh = {"company": usage(80, 9999, 1000), "personal": usage(0, 9999, 1000)}

        def collect(*_):
            polled_at.append(clock[0])
            return fresh, {}

        with patch("supervisor.time.time", side_effect=lambda: clock[0]), \
             patch("supervisor.collect", side_effect=collect), patch("supervisor.save"), \
             patch("supervisor.preference", return_value={}):
            monitor(runtime, {}, stop, {})

        self.assertEqual(polled_at, [1000, 1120])
        self.assertEqual(observed_at, polled_at)

    def test_continuation_check_runs_only_after_a_switch_a_reset_or_a_limit_failure(self):
        """평상시 조회마다 loaded 대화 전체를 다시 읽지 않고, 시작 직후, 전환, 초기화 확인, 한도 실패 감지 때만 이어하기를 점검한다."""
        clock, checked = [1000], []
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > 1183
        stop.wait.side_effect = lambda _: clock.__setitem__(0, clock[0] + 61)
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        runtime.select.return_value = True
        runtime.continue_limited.side_effect = lambda: checked.append(clock[0]) or True
        runtime.take_limit_failure.side_effect = lambda: clock[0] == 1183
        batches = [({'company': usage(10, resets, observed)}, {})
                   for resets, observed in ((1100, 1000), (1100, 1061), (2000, 1122), (2000, 1183))]
        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.poll_delay', return_value=60), \
             patch('supervisor.collect', side_effect=batches), patch('supervisor.save'), \
             patch('supervisor.preference', return_value={}):
            monitor(runtime, {}, stop, {})

        self.assertEqual(checked, [1000, 1122, 1183])

    def test_dashboard_preference_changes_the_running_monitor(self):
        """대시보드의 개인 계정 선택은 사용량을 다시 확인하고 기존 전환 경로를 쓴다."""
        fresh = {"company": usage(20, 9999, 1000), "personal": usage(10, 9999, 1000)}
        selected, state = self.run_monitor([(fresh, {})],
            requested={"preferred": "personal", "requested_at": 999})
        self.assertEqual(selected, ["personal"])
        self.assertEqual(state["preference_at"], 999)

    def test_immediate_preference_bypasses_idle_only_for_the_requested_account(self):
        """수동 선택 계정에 여유가 있으면 즉시 전환하고, 한도 대체 계정에는 자동 규칙을 쓴다."""
        for percent, target, force in ((10, "personal", True), (95, "company", False)):
            with self.subTest(percent=percent):
                fresh = {"company": usage(20, 9999, 1000), "personal": usage(percent, 9999, 1000)}

                selected, state = self.run_monitor([(fresh, {})],
                    requested={"preferred": "personal", "requested_at": 999, "immediate": True})

                self.assertEqual(selected, [target])
                self.runtime.select.assert_called_once_with(target, force=force, reading=state['accounts'][target])
                self.assertEqual(state["active"], target)

    def observe_external_login(self, response, fresh, errors):
        runtime = Runtime({name: Mock(account_id=name) for name in ("company", "personal")})
        runtime.active = "company"
        runtime.client = Mock(closed=False)

        def request(method, params=None, **kwargs):
            if method == "account/read":
                if isinstance(response, Exception):
                    raise response
                return response
            if method == "thread/loaded/list":
                return {"data": []}
            raise AssertionError(method)

        runtime.client.request.side_effect = request
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        state = {"preferred": "company", "switch_count": 3}
        with patch.object(runtime, "running", return_value=True), \
             patch.object(runtime, "release_subscriptions"), \
             patch.object(runtime, "continue_limited") as continued, \
             patch("supervisor.collect", return_value=(fresh, errors)), \
             patch("supervisor.time.time", return_value=1000), patch("supervisor.save"), \
             patch("supervisor.preference", return_value={}):
            monitor(runtime, {}, stop, state)
        return state, runtime.client, continued

    def test_external_login_updates_state_without_redundant_login(self):
        """다른 연결에서 개인으로 바꿨으면 실제 계정을 기록하고 다시 로그인하지 않는다."""
        response = {"account": {"type": "chatgpt"}, "workspaceRouting": {"chatgptAccountId": "personal"}}
        fresh = {"company": usage(95, 9999, 1000), "personal": usage(0, 9999, 1000)}

        state, client, continued = self.observe_external_login(response, fresh, {})

        self.assertEqual(state["active"], "personal")
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["account_observed_at"], 1000)
        self.assertEqual(state["next_check_at"], 1540)
        self.assertEqual(state["last_external_change"],
                         {"from": "company", "to": "personal", "observed_at": 1000})
        self.assertEqual(state["switch_count"], 3)
        self.assertNotIn("account/login/start", [call.args[0] for call in client.request.call_args_list])
        continued.assert_called_once_with()

    def test_external_login_is_observed_even_when_usage_queries_fail(self):
        """사용량을 몰라 자동 전환을 못 해도 외부에서 바뀐 현재 계정은 기록한다."""
        response = {"account": {"type": "chatgpt"}, "workspaceRouting": {"chatgptAccountId": "personal"}}

        state, client, _ = self.observe_external_login(response, {}, {"company": "Timeout"})

        self.assertEqual(state["active"], "personal")
        self.assertEqual(state["account_observed_at"], 1000)
        self.assertEqual(state["status"], "degraded")
        self.assertEqual([call.args[0] for call in client.request.call_args_list], ["account/read"])

    def test_external_logout_clears_the_recorded_account(self):
        """로그아웃을 확인하면 사용량 조회 실패 중에도 이전 계정을 현재로 남기지 않는다."""
        state, client, _ = self.observe_external_login({"account": None}, {}, {"company": "Timeout"})

        self.assertIsNone(state["active"])
        self.assertEqual(state["account_observed_at"], 1000)
        self.assertEqual(state["last_external_change"]["to"], None)
        self.assertNotIn("account_error", state)
        self.assertEqual([call.args[0] for call in client.request.call_args_list], ["account/read"])

    def test_status_names_why_the_server_account_check_or_the_switch_failed(self):
        """감독이 공유 서버의 계정을 확인하지 못하거나 전환이 실패하면 상태 명령이 계정별 조회 실패처럼 그 원인을 보인다.
        「Some checks failed」 한 줄만으로는 다시 등록할 일인지 기다리면 되는 일인지 알 수 없었다."""
        cases = (('observe_account', 'Existing runtime account is outside the saved profiles',
                  'shared server account: UsageUnavailable: Existing runtime account is outside the saved profiles'),
                 ('select', 'Target account no longer has available quota',
                  'switcher: UsageUnavailable: Target account no longer has available quota'))
        for method, reason, line in cases:
            with self.subTest(method):
                runtime = Mock(active='company', policy=DEFAULT_POLICY)
                getattr(runtime, method).side_effect = UsageUnavailable(reason)
                stop = Mock()
                stop.is_set.side_effect = [False, True]
                fresh = {'company': usage(95, 9999, 1000), 'personal': usage(10, 9999, 1000)}
                state = {}
                with patch('supervisor.time.time', return_value=1000), \
                        patch('supervisor.collect', return_value=(fresh, {})), patch('supervisor.save'), \
                        patch('supervisor.preference', return_value={}):
                    monitor(runtime, {}, stop, state)
                output = StringIO()

                with patch('service.running', return_value=True), \
                        patch.object(account_launch, 'load', return_value=state), \
                        patch.object(account_launch, 'RUNTIME', supervisor.RUNTIME), \
                        patch('service.service_plist', return_value=supervisor.RUNTIME / 'local.codex-account-switcher.plist'), \
                        redirect_stdout(output):
                    account_launch.show_status()

                self.assertIn(line, output.getvalue().splitlines())

    def test_switcher_errors_are_logged_once_per_reason_and_when_they_clear(self):
        """전환 단계가 실패해 degraded가 되면 그 이유를 supervisor.log(stderr)에 한 번만 남기고, 풀리면 풀렸다고 남긴다.
        상태 파일의 runtime_error는 다음 성공에서 지워져, 지나간 실패를 나중에 로그로 확인할 수 없었다(12-07 17:23)."""
        reason = 'Some limited threads could not be continued (1): gone: RpcRejected: Codex thread/read failed'
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        fresh = {'company': usage(95, 9999, 1000), 'personal': usage(10, 9999, 1000)}
        state, log = {}, StringIO()
        for outcome in (UsageUnavailable(reason), UsageUnavailable(reason), None):
            runtime.select.side_effect = outcome
            stop = Mock()
            stop.is_set.side_effect = [False, True]
            with patch('supervisor.time.time', return_value=1000), \
                    patch('supervisor.collect', return_value=(fresh, {})), patch('supervisor.save'), \
                    patch('supervisor.preference', return_value={}), redirect_stderr(log):
                monitor(runtime, {}, stop, state)

        lines = [line.split(' ', 2)[2] for line in log.getvalue().splitlines() if 'Switcher check' in line]
        self.assertEqual(lines, [f'Switcher check failed: UsageUnavailable: {reason}',
                                 f'Switcher checks recovered after: UsageUnavailable: {reason}'])
        self.assertNotIn('runtime_error', state)

    def test_unregistered_external_account_is_not_overwritten(self):
        """등록되지 않은 계정이면 이전 계정으로 표시하거나 자동 로그인을 덮어쓰지 않는다."""
        response = {"account": {"type": "chatgpt"}, "workspaceRouting": {"chatgptAccountId": "other"}}
        fresh = {"company": usage(0, 9999, 1000), "personal": usage(0, 9999, 1000)}

        state, client, _ = self.observe_external_login(response, fresh, {})

        self.assertIsNone(state["active"])
        self.assertEqual(state["status"], "degraded")
        self.assertEqual(state["account_error"],
                         "UsageUnavailable: Existing runtime account is outside the saved profiles")
        self.assertEqual([call.args[0] for call in client.request.call_args_list], ["account/read"])

    def test_failed_identity_read_does_not_report_the_previous_account_as_current(self):
        """현재 계정 조회가 실패하면 캐시를 현재 계정으로 단정하지 않고 전환을 보류한다."""
        fresh = {"company": usage(0, 9999, 1000), "personal": usage(0, 9999, 1000)}

        state, client, _ = self.observe_external_login(UsageUnavailable("unavailable"), fresh, {})

        self.assertIsNone(state["active"])
        self.assertEqual(state["status"], "degraded")
        self.assertNotIn("account_observed_at", state)
        self.assertEqual([call.args[0] for call in client.request.call_args_list], ["account/read"])

    def test_observer_cleanup_runs_even_when_usage_is_unavailable(self):
        """계정을 고를 수 없어도 감독 구독의 정리는 계속한다."""
        self.run_monitor([({}, {"company": "Timeout"})])

        self.runtime.release_subscriptions.assert_called_once_with()
        self.runtime.select.assert_not_called()

    def test_unchanged_status_writes_heartbeat_but_preference_is_saved_immediately(self):
        """변화가 없으면 240초마다 저장하고(실행기는 300초까지 믿는다) 수동 선택은 그 파일이 저장돼 감독이 깨면 바로 기록한다."""
        clock = [1000]
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > 1260
        # 1010에 preference.json이 저장되면 watch_folder가 자던 루프를 깨운다.
        stop.wait.side_effect = lambda seconds: clock.__setitem__(
            0, min(clock[0] + seconds, 1010) if clock[0] < 1010 else clock[0] + seconds)
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        runtime.select.return_value = True
        fresh = {'company': usage(10, 9999, 1000), 'personal': usage(10, 9999, 1000)}
        written = []
        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.collect', return_value=(fresh, {})), \
             patch('supervisor.changed_file', return_value={}), \
             patch('supervisor.save', side_effect=lambda state: written.append(state['updated_at'])), \
             patch('supervisor.preference', side_effect=lambda: (
                 {'preferred': 'personal', 'requested_at': 1010} if clock[0] >= 1010 else {})):

            monitor(runtime, {}, stop, {})

        self.assertEqual(written, [1000, 1010, 1250])

    def test_state_is_saved_before_slow_work_when_the_mac_wakes_from_a_long_sleep(self):
        """5분 넘게 잠들었다 깨면 느린 조회보다 먼저 상태를 저장해 실행기가 감독을 멈춘 것으로 보지 않는다."""
        clock, events = [1000], []
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > 1610
        stop.wait.side_effect = lambda _: clock.__setitem__(0, clock[0] + (600 if clock[0] == 1000 else 2))
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        runtime.select.return_value = True
        fresh = {'company': usage(10, 9999, 1000), 'personal': usage(10, 9999, 1000)}

        def collect(*_):
            events.append(('collect', clock[0]))
            return fresh, {}

        with patch('supervisor.time.time', side_effect=lambda: clock[0]), \
             patch('supervisor.collect', side_effect=collect), patch('supervisor.changed_file', return_value={}), \
             patch('supervisor.save', side_effect=lambda state: events.append(('save', state['updated_at']))), \
             patch('supervisor.preference', return_value={}):
            monitor(runtime, {}, stop, {})

        self.assertEqual(events[:4], [('collect', 1000), ('save', 1000), ('save', 1600), ('collect', 1600)])

    def run_monitor(self, batches, preferred="company", requested=None, policy=DEFAULT_POLICY):
        clock = [1000]
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] >= 1000 + len(batches) * 61
        stop.wait.side_effect = lambda _: clock.__setitem__(0, clock[0] + 61)
        runtime = Mock(active=None, policy=policy)
        runtime.process.poll.return_value = None
        selected = []

        def select(name, *, force=False, reading=None):
            selected.append(name)
            runtime.active = name
            return True

        runtime.select.side_effect = select
        state = {"preferred": preferred}
        with patch("supervisor.time.time", side_effect=lambda: clock[0]), \
             patch('supervisor.poll_delay', return_value=60), \
             patch("supervisor.collect", side_effect=batches), patch("supervisor.save"), \
             patch("supervisor.preference", return_value=requested or {}):
            monitor(runtime, {}, stop, state)
        self.runtime = runtime
        return selected, state

    def test_personal_preference_is_used_by_the_running_monitor(self):
        """두 계정 모두 여유가 있으면 저장한 개인 우선 설정을 적용한다."""
        fresh = {"company": usage(76, 9999, 1000), "personal": usage(0, 9999, 1000)}

        selected, state = self.run_monitor([(fresh, {})], preferred="personal")

        self.assertEqual(selected, ["personal"])
        self.assertEqual(state["preferred"], "personal")

    def test_running_monitor_applies_fallback_and_both_high_policy(self):
        batches = [({"company": usage(company, 9999, 1000 + i * 61),
                     "personal": usage(personal, 9999, 1000 + i * 61)}, {})
                   for i, (company, personal) in enumerate(((5, 20), (95, 20), (95, 95), (0, 95)))]
        selected, state = self.run_monitor(batches)
        self.assertEqual(selected, ["company", "personal", "personal", "company"])
        self.assertEqual(state["active"], "company")

    def test_limit_stopped_work_continues_only_on_an_account_below_the_threshold(self):
        batches = [({"company": usage(company, 9999, 1000),
                     "personal": usage(personal, 9999, 1000)}, {})
                   for company, personal in ((95, 20), (95, 95))]
        selected, _ = self.run_monitor(batches)
        self.assertEqual(selected, ["personal", "personal"])
        self.runtime.continue_limited.assert_called_once_with()

    def test_first_poll_without_an_account_takes_the_preferred_one_when_both_are_high(self):
        """감독이 다시 떠 지금 계정이 없고 두 계정이 모두 기준 이상이면 우선 계정으로 로그인한다."""
        fresh = {"company": usage(95, 9999, 1000), "personal": usage(97, 9999, 1000)}

        selected, state = self.run_monitor([(fresh, {})])

        self.assertEqual((selected, state["status"]), (["company"], "ready"))

    def test_the_configured_threshold_keeps_an_account_the_default_would_leave(self):
        """기준을 95로 설정하면 92%인 회사 계정을 그대로 쓴다. 기본 90이면 개인 계정으로 넘어간다."""
        fresh = {"company": usage(92, 9999, 1000), "personal": usage(10, 9999, 1000)}

        default, _ = self.run_monitor([(fresh, {})])
        configured, _ = self.run_monitor([(fresh, {})], policy=StrictPriorityPolicy(95, 60))

        self.assertEqual((default, configured), (["personal"], ["company"]))

    def test_start_removes_every_save_temporary_of_an_ended_writer(self):
        """감독은 시작할 때 save()가 쓰다 남긴 임시 파일을 대상 이름과 관계없이 쓰던 프로세스가 끝났으면 지운다.
        pid가 없는 옛 이름은 하루가 지나야 지우고, 임시 파일 모양이 아닌 파일과 링크는 두지 않고 건드리지 않는다."""
        ended, alive = 99_999_999, os.getpid()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = {f'.profile-bindings.json-{ended}-ab12cd34': False,
                     f'.direct-usage-company.json-{ended}-x_1y2z3w': False,
                     f'.account-switcher.json-{alive}-ab12cd34': True,
                     '.usage-old12345': False, '.usage-new12345': True,
                     'account-switcher.json': True, '.hook-trust': True, f'.lock-{ended}-backup': True}
            for name in names:
                (root / name).write_text('{}')
            day_old = time.time() - 2 * 86400
            os.utime(root / '.usage-old12345', (day_old, day_old))
            (root / f'.continuation-receipts.json-{ended}-linked00').symlink_to(root / 'account-switcher.json')
            names[f'.continuation-receipts.json-{ended}-linked00'] = True

            supervisor.remove_orphan_temporaries(root)

            self.assertEqual({name: os.path.lexists(root / name) for name in names}, names)

    def test_unreadable_state_is_kept_aside_before_the_supervisor_starts_over(self):
        """상태 파일을 읽을 수 없으면 덮어쓰기 전에 .corrupt로 남기고 빈 상태로 시작한다."""
        broken = '{"registration_requests": {"company": 1'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'account-switcher.json').write_text(broken)
            saved = []
            with patch('supervisor.RUNTIME', root), patch('supervisor.STATE_FILE', root / 'account-switcher.json'), \
                    patch('supervisor.save', side_effect=lambda state, *_, **__: saved.append(dict(state))), \
                    patch('supervisor.load_settings', side_effect=UsageUnavailable('fixture settings error')):
                supervisor.main()

            self.assertEqual((root / 'account-switcher.json.corrupt').read_text(), broken)
        self.assertNotIn('registration_requests', saved[-1])

    def test_old_immediate_request_after_state_loss_waits_for_idle_work(self):
        """상태를 잃어 적용 기록이 없어도 오래된 대시보드 즉시 전환 요청은 실행 중인 턴을 끊지 않고 유휴를 기다린다."""
        runtime = Mock(active='company', policy=DEFAULT_POLICY)
        runtime.select.return_value = False
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        fresh = {'company': usage(20, 9999, 1000), 'personal': usage(10, 9999, 1000)}
        with patch('supervisor.time.time', return_value=1000), \
             patch('supervisor.collect', return_value=(fresh, {})), patch('supervisor.save'), \
             patch('supervisor.preference', return_value={'preferred': 'personal', 'requested_at': 1000 - 3600,
                                                         'immediate': True}):
            monitor(runtime, {}, stop, {})

        runtime.select.assert_called_once_with('personal', force=False, reading=fresh['personal'])

    def test_repeated_start_failure_is_recorded_and_restarted_less_and_less_often(self):
        """시작 단계 실패는 이유를 상태에 남기고 1로 끝나 launchd가 다시 띄우게 하며, 같은 이유가 거듭되면 다시 띄우는 간격을 10초에서 늘린다."""
        failure = UsageUnavailable('Cannot read checkpoint profile-bindings.json')
        stop = Mock()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch('supervisor.RUNTIME', root), patch('supervisor.STATE_FILE', root / 'account-switcher.json'), \
                    patch('supervisor.save', side_effect=lambda value, *_, **__: save(value, root / 'account-switcher.json')), \
                    patch('supervisor.load_settings', return_value=DEFAULT_SETTINGS), \
                    patch('supervisor.registered_accounts', side_effect=failure), \
                    patch('supervisor.Wakeup', return_value=stop), patch('supervisor.signal.signal'):
                codes = [supervisor.main() for _ in range(3)]
            state = load(root / 'account-switcher.json')

        self.assertEqual(codes, [1, 1, 1])
        self.assertEqual((state['status'], state['last_failure'], state['failure_count']),
                         ('failed', 'UsageUnavailable: Cannot read checkpoint profile-bindings.json', 3))
        self.assertEqual(state['runtime_error'], 'UsageUnavailable: Cannot read checkpoint profile-bindings.json')
        self.assertEqual([call.args[0] for call in stop.sleep.call_args_list if call.args[0] != 25], [0, 10, 30])

    def test_supervisor_records_the_code_it_runs(self):
        """감독은 시작할 때 자기가 불러온 전환기 코드 파일과 그 해시를 상태에 남겨, 저장소 코드가 바뀌었는지 비교할 수 있다.
        전환기 버전은 상태와 감독 로그(stderr)에 남아, 문제가 난 실행이 어느 버전이었는지 보인다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch('supervisor.RUNTIME', root), patch('supervisor.STATE_FILE', root / 'account-switcher.json'), \
                    patch('supervisor.save', side_effect=lambda value, *_, **__: save(value, root / 'account-switcher.json')), \
                    patch('supervisor.load_settings', return_value=DEFAULT_SETTINGS), \
                    patch('supervisor.registered_accounts', side_effect=UsageUnavailable('fixture stop')), \
                    patch('supervisor.Wakeup', return_value=Mock()), patch('supervisor.signal.signal'), \
                    redirect_stderr(StringIO()) as log:
                supervisor.main()
            state = load(root / 'account-switcher.json')

        self.assertLessEqual({'supervisor.py', 'runtime.py', 'state.py', 'switchcore/policy.py'}, set(state['source_files']))
        self.assertEqual(state['source_revision'], service.source_revision(state['source_files']))
        self.assertEqual(state['switcher_version'], SWITCHER_VERSION)
        self.assertIn(f'Supervisor {SWITCHER_VERSION} started', log.getvalue())

    def test_supervisor_log_is_trimmed_before_its_imports(self):
        """감독 코드가 import 단계에서 실패해 10초마다 다시 떠도 launchd가 덧붙이는 stderr 로그는 1MiB를 넘겨 쌓이지 않는다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copy(Path(__file__).with_name('supervisor.py'), root / 'supervisor.py')
            log = root / 'supervisor.log'
            log.write_bytes(b'x' * (2 << 20))

            with log.open('ab') as stderr:
                result = subprocess.run([sys.executable, '-I', str(root / 'supervisor.py')],
                                        stdin=subprocess.DEVNULL, stderr=stderr, timeout=20)

            self.assertNotEqual(result.returncode, 0)
            self.assertLess(log.stat().st_size, 1 << 20)
            self.assertIn(b'ModuleNotFoundError', log.read_bytes())

    def test_invalid_settings_stop_the_supervisor_with_the_reason_in_its_status(self):
        """launchd가 감독의 출력을 버리므로 설정 오류는 상태 파일에 남기고 서버를 띄우지 않는다. 그 기록에는 지난 실행이
        아니라 이번 실행의 전환기 버전이 남는다."""
        reason = "Invalid switcher setting: threshold (a number from 1 to 100)"
        saved = []
        with tempfile.TemporaryDirectory() as directory, \
                patch("supervisor.RUNTIME", Path(directory)), \
                patch("supervisor.recover_state", return_value={"switcher_version": "0.9.0"}), \
                patch("supervisor.save", side_effect=saved.append), \
                patch("supervisor.load_settings", side_effect=UsageUnavailable(reason)), \
                patch("supervisor.run_runtimes") as start:
            code = supervisor.main()

        self.assertEqual((code, saved[-1]["status"], saved[-1]["settings_error"]), (0, "failed", reason))
        self.assertEqual(saved[-1]["switcher_version"], SWITCHER_VERSION)
        start.assert_not_called()

    def test_fixed_settings_stop_showing_the_old_settings_error(self):
        """설정을 고친 뒤 다른 이유로 실패하면 실행기는 지난 설정 오류가 아니라 지금 실패 이유를 보인다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save({'status': 'failed', 'settings_error': 'Invalid switcher setting: threshold'},
                 root / 'account-switcher.json')
            with patch('supervisor.RUNTIME', root), patch('supervisor.STATE_FILE', root / 'account-switcher.json'), \
                    patch('supervisor.save', side_effect=lambda value, *_, **__: save(value, root / 'account-switcher.json')), \
                    patch('supervisor.load_settings', return_value=DEFAULT_SETTINGS), \
                    patch('supervisor.registered_accounts', side_effect=UsageUnavailable('fixture failure')), \
                    patch('supervisor.Wakeup', return_value=Mock()), patch('supervisor.signal.signal'):
                supervisor.main()
            state = load(root / 'account-switcher.json')

        self.assertNotIn('settings_error', state)
        self.assertIn('UsageUnavailable: fixture failure', service.unready_reason(state))

    def test_unready_reason_names_why_the_shared_account_is_unknown(self):
        """공유 서버 계정을 읽지 못해 degraded면 실행 메시지에 그 이유가 나온다(12-08에는 status degraded만 나왔다)."""
        error = 'RpcRejected: Codex account/read failed: invalid configuration at config.toml:13:1'

        reason = service.unready_reason({'status': 'degraded', 'active': None, 'account_error': error})

        self.assertEqual(reason, f'status degraded; {error}')

    def test_lookup_failure_keeps_current_account_and_old_reset_record(self):
        first = {"company": usage(5, 9999, 1000), "personal": usage(20, 9999, 1000)}
        selected, state = self.run_monitor([(first, {}), ({}, {"company": "Timeout"})])
        self.assertEqual(selected, ["company"])
        self.assertEqual(state["active"], "company")
        self.assertEqual(state["status"], "degraded")
        self.assertEqual(state["accounts"]["company"]["windows"]["primary"]["resets_at"], 9999)
        self.assertNotIn("reauthentication_required", state)

    def test_stale_direct_sample_does_not_confirm_the_last_reset_again(self):
        """감독이 멈춘 동안 exec가 남긴 오래된 직접 조회가 있어도 이미 확인한 초기화를 조회마다 다시 확인한 것으로 찍지 않는다."""
        week, reset = 7 * 86400, 1_000_000

        def sample(percent, resets, observed):
            return snapshot({"accountId": "company", "rateLimits": {"primary": {
                "usedPercent": percent, "resetsAt": resets, "windowDurationMins": 10080}}}, observed_at=observed)

        clock = [reset + 3600]
        stop = Mock()
        stop.is_set.side_effect = lambda: clock[0] > reset + 3780
        stop.wait.side_effect = lambda _: clock.__setitem__(0, clock[0] + 60)
        runtime = Mock(active="company", policy=DEFAULT_POLICY)
        runtime.select.return_value = True
        state = {"accounts": {"company": record(sample(50, reset - 1, reset - 60), sample(1, reset + week, reset + 5))}}
        with tempfile.TemporaryDirectory() as directory:
            save(sample(50, reset - 1, reset - week), Path(directory) / "direct-usage-company.json")
            with patch("supervisor.RUNTIME", Path(directory)), patch("supervisor.time.time", side_effect=lambda: clock[0]), \
                 patch("supervisor.collect", side_effect=lambda *_: ({"company": sample(10, reset + week, clock[0])}, {})), \
                 patch("supervisor.poll_delay", return_value=60), patch("supervisor.save"), \
                 patch("supervisor.preference", return_value={}):
                monitor(runtime, {}, stop, state)

        self.assertEqual(state["accounts"]["company"]["observed_at"], reset + 3780)
        self.assertEqual(state["accounts"]["company"]["windows"]["primary"]["last_reset_confirmed_at"], reset + 5)

    def test_unusable_preferred_login_moves_to_the_other_account_and_asks_for_sign_in(self):
        """우선 계정의 저장 로그인을 쓸 수 없으면(파일 없음, 갱신 뒤에도 만료, 갱신 거부) 다른 계정으로 넘기고 다시 로그인하라고 남긴다."""
        for error in ("LoginUnreadable", "LoginExpired"):
            with self.subTest(error=error):
                fresh = {"personal": usage(10, 9999, 1000)}

                selected, state = self.run_monitor([(fresh, {"company": error})])

                self.assertEqual(selected, ["personal"])
                self.assertEqual(state["reauthentication_required"], ["company"])


if __name__ == "__main__":
    unittest.main()
