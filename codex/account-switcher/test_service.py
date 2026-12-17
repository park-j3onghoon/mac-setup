from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from test_profiles import use_test_subscriptions as setUpModule
from unittest.mock import Mock, patch

import service
from profiles import DEFAULT_SETTINGS
from service import running
from state import load


class ServiceTest(unittest.TestCase):
    def test_supervisor_is_registered_once_with_automatic_restart(self):
        """첫 실행이 감독 복구를 등록하고 다음 실행은 살아 있는 작업을 재시작하지 않는다."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            loaded = [False]
            commands = []

            def launchctl(arguments, **kwargs):
                commands.append(arguments)
                if arguments[1] == 'bootstrap':
                    loaded[0] = True
                    return Mock(returncode=0)
                return Mock(returncode=0 if loaded[0] else 113)

            with patch('service.Path.home', return_value=home), \
                    patch('service.subprocess.run', side_effect=launchctl):
                service.install_service()
                service.install_service()

            destination = home / 'Library/LaunchAgents/local.codex-account-switcher.plist'
            configuration = plistlib.loads(destination.read_bytes())
            self.assertEqual(configuration['KeepAlive'], {'SuccessfulExit': False})
            self.assertEqual(configuration['StandardErrorPath'], str(service.RUNTIME / 'supervisor.log'))
            self.assertTrue(configuration['AbandonProcessGroup'])
            self.assertEqual(sum(command[1] == 'bootstrap' for command in commands), 1)
            self.assertFalse(any(command[1] in ('bootout', 'kickstart') for command in commands))
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def registered(self, home, output):
        """launchctl print가 output을 돌려주는 등록된 감독에 install_service()를 부르고 launchctl 하위 명령을 돌려준다."""
        commands = []

        def launchctl(arguments, **kwargs):
            commands.append(arguments[1])
            return Mock(returncode=0, stdout=output if arguments[1] == 'print' else '', stderr='')

        with patch('service.Path.home', return_value=home), patch('service.subprocess.run', side_effect=launchctl), \
                patch('service.start_reload_watcher'):
            service.install_service()
        return commands

    def test_supervisor_stopped_after_a_settings_error_is_started_by_the_next_launch(self):
        """설정 오류로 스스로 멈춘 감독(launchd가 다시 띄우지 않음)은 다음 codex 실행이 다시 시작한다."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with patch('service.Path.home', return_value=home), \
                    patch('service.subprocess.run', side_effect=lambda arguments, **_: Mock(
                        returncode=0 if arguments[1] == 'bootstrap' else 113, stdout='', stderr='')):
                service.install_service()
            stopped = ('state = not running\nproperties = runatload | inferred program\n'
                       '\tsemaphores = {\n\t\tsuccessful exit => 0\n\t}\n')
            arguments = plistlib.loads((home / 'Library/LaunchAgents/local.codex-account-switcher.plist')
                                       .read_bytes())['ProgramArguments']
            stopped += 'arguments = {\n' + ''.join(f'\t{argument}\n' for argument in arguments) + '}\n'

            commands = self.registered(home, stopped)

        self.assertEqual(commands, ['print', 'kickstart'])

    def test_supervisor_loaded_before_the_restart_rule_changed_is_registered_again(self):
        """KeepAlive가 true였던 예전 등록은 실행 중이면 끝난 뒤 새 등록(성공 종료만 멈춤)으로 바꾸도록 표시한다."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with patch('service.Path.home', return_value=home), \
                    patch('service.subprocess.run', side_effect=lambda arguments, **_: Mock(
                        returncode=0 if arguments[1] == 'bootstrap' else 113, stdout='', stderr='')):
                service.install_service()
            destination = home / 'Library/LaunchAgents/local.codex-account-switcher.plist'
            arguments = plistlib.loads(destination.read_bytes())['ProgramArguments']
            running = ('state = running\npid = 4321\nproperties = keepalive | runatload | inferred program\n'
                       'arguments = {\n' + ''.join(f'\t{argument}\n' for argument in arguments) + '}\n')

            commands = self.registered(home, running)

            self.assertTrue(destination.with_suffix('.reload-pending').exists())
        self.assertEqual(commands, ['print'])

    def ensure(self, root, states):
        """감독 상태가 states 차례로 바뀌는 동안 ensure()를 부르고 (돌려준 상태, launchctl 확인, 홈 준비)를 돌려준다."""
        socket_path = root / 'auto.sock'
        socket_path.touch()
        states = iter(states)
        with patch('service.RUNTIME', root), patch('service.STATE_FILE', root / 'account-switcher.json'), \
                patch('service.SOCKET', socket_path), \
                patch('service.load', side_effect=lambda: next(states)), patch('service.running', return_value=True), \
                patch('service.matches_runtime', return_value=True), patch('service.socket.socket'), \
                patch('service.install_service') as install, patch('service.prepare_home') as prepare, \
                patch('service.wait_for_save'):
            state = service.ensure(DEFAULT_SETTINGS)
        return state, install.call_count, prepare.call_count

    def test_ready_service_is_used_without_launchctl_or_home_setup(self):
        """감독이 준비돼 있고 저장소와 같은 코드로 돌면 자동 실행은 launchctl 확인과 공유 홈 준비 없이 바로 붙는다.
        코드가 바뀌었으면 등록(plist)도 바뀌었을 수 있어 등록을 확인한다."""
        files = ['service.py']
        current = {'status': 'ready', 'active': 'company', 'source_files': files,
                   'source_revision': service.source_revision(files)}
        older = dict(current, source_revision='older')
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.ensure(Path(directory), [current]), (current, 0, 0))
            self.assertEqual(self.ensure(Path(directory), [older, older]), (older, 1, 1))

    def test_launch_waiting_for_a_logged_out_server_asks_for_a_lookup_at_once(self):
        """첫 조회가 실패해 로그인 전인 감독을 기다리는 실행은 다음 정기 조회(60초)를 기다리지 않고 바로 조회를 요청한다."""
        waiting = {'status': 'degraded', 'active': None, 'usage_request_at': 5}
        ready = {'status': 'ready', 'active': 'company'}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            result = self.ensure(root, [waiting, waiting, ready])

            self.assertEqual(result, (ready, 1, 1))
            self.assertGreater(load(root / 'usage-request.json')['requested_at'], 5)

    def test_service_that_cannot_serve_names_the_reason(self):
        """준비되지 못한 감독을 기다리다 끝나면 상태와 계정별 조회 실패를 함께 알린다. 지난 실패는 지금 이유가 아니다."""
        waiting = {'status': 'degraded', 'active': None, 'errors': {'company': 'Timeout', 'personal': 'Timeout'},
                   'last_failure': 'OSError: an earlier start'}
        with tempfile.TemporaryDirectory() as directory, \
                patch('service.time.monotonic', side_effect=[0, 0, 100]), \
                self.assertRaisesRegex(service.UsageUnavailable, r'\(status degraded; company: Timeout; personal: Timeout\)'):
            self.ensure(Path(directory), [waiting] * 3)

    def test_service_waiting_for_an_unknown_power_state_says_so(self):
        """전원 상태를 몰라 조회를 미루는 감독을 기다리다 끝나면 그 이유도 알린다."""
        waiting = {'status': 'starting', 'active': None,
                   'power_state_error': 'pmset -g systemstate did not report the power state'}
        with tempfile.TemporaryDirectory() as directory, \
                patch('service.time.monotonic', side_effect=[0, 0, 100]), \
                self.assertRaisesRegex(service.UsageUnavailable, r'\(status starting; pmset -g systemstate did not'):
            self.ensure(Path(directory), [waiting] * 3)

    def test_commands_that_do_not_register_the_service_skip_plistlib(self):
        """서비스를 등록하지 않는 exec, 상태 명령, 감독 시작은 plist 모듈을 불러오지 않는다."""
        code = "import sys, launcher, account_launch, service, supervisor; assert 'plistlib' not in sys.modules, 'plistlib'"
        subprocess.run([sys.executable, '-B', '-c', code], cwd=Path(__file__).parent, check=True)

    def installed(self, home):
        """감독을 처음 등록해 plist를 쓰고 그 등록을 보이는 launchctl print 출력을 돌려준다."""
        with patch('service.Path.home', return_value=home), \
                patch('service.subprocess.run', side_effect=lambda arguments, **_: Mock(
                    returncode=0 if arguments[1] == 'bootstrap' else 113, stdout='', stderr='')):
            service.install_service()
        arguments = plistlib.loads((home / 'Library/LaunchAgents/local.codex-account-switcher.plist')
                                   .read_bytes())['ProgramArguments']
        return ('properties = runatload | inferred program\n\tsemaphores = {\n\t\tsuccessful exit => 0\n\t}\n'
                'arguments = {\n' + ''.join(f'\t{argument}\n' for argument in arguments) + '}\n')

    def watch_reload(self, home, launchctl):
        """재등록 감시를 돌리고 (launchctl 하위 명령, 기다린 초, 끝났는지, 남은 대기 표시 내용)을 돌려준다.
        5초 안에 안 끝나면 대기 표시를 지워 멈춘다."""
        commands, waits = [], []
        pending = home / 'Library/LaunchAgents/local.codex-account-switcher.reload-pending'
        pending.touch()

        def run(arguments, **kwargs):
            commands.append(arguments[1])
            return launchctl(arguments[1])

        with patch('service.Path.home', return_value=home), patch('service.subprocess.run', side_effect=run), \
                patch('service.time.sleep', side_effect=waits.append):
            watcher = threading.Thread(target=service.finish_pending_reload, daemon=True)
            watcher.start()
            watcher.join(5)
            finished = not watcher.is_alive()
            left = pending.read_text() if pending.exists() else None
            pending.unlink(missing_ok=True)
            watcher.join(5)
        return commands, waits, finished, left

    def test_reload_after_launchd_restarted_the_supervisor_with_the_old_settings(self):
        """기다리던 감독이 끝나자 launchd가 옛 구성으로 곧바로 다시 띄웠으면, 그 새 PID를 또 기다리지 않고 지금 다시 등록한다."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            registration = self.installed(home)
            first = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(.3)'])
            self.addCleanup(first.wait)
            loaded = [True]

            def launchctl(command):
                if command == 'print':
                    pid = first.pid if first.poll() is None else 99_999_999
                    output = f'state = running\npid = {pid}\n{registration}'
                    return Mock(returncode=0 if loaded[0] else 113, stdout=output if loaded[0] else '', stderr='')
                loaded[0] = command == 'bootstrap'
                return Mock(returncode=0, stdout='', stderr='')

            commands, _, finished, left = self.watch_reload(home, launchctl)

        self.assertEqual((finished, left), (True, None))
        self.assertEqual(commands[-3:], ['bootout', 'print', 'bootstrap'])

    def test_refused_reload_backs_off_records_the_reason_and_gives_up(self):
        """launchd가 등록을 계속 거부하면 감시는 간격을 늘리고 거부 이유를 대기 표시에 남기며, 정한 횟수 뒤 끝난다."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.installed(home)
            refused = 'Bootstrap failed: 5: Input/output error'

            def launchctl(command):
                return Mock(returncode={'print': 113, 'bootstrap': 5}.get(command, 0), stdout='',
                            stderr=refused if command == 'bootstrap' else '')

            with patch('service.RELOAD_ATTEMPTS', 4):
                commands, waits, finished, left = self.watch_reload(home, launchctl)

        self.assertTrue(finished)
        self.assertEqual(waits, [2, 4, 8])
        self.assertIn(refused, left)
        self.assertEqual(commands.count('bootstrap'), 4)

    def test_refused_registration_shows_launchd_reason_and_the_login_items_switch(self):
        """launchd가 감독 등록을 거부하면 launchctl이 준 이유와, 로그인 항목에서 꺼져 있으면 그 안내를 보인다."""
        refused = 'Bootstrap failed: 5: Input/output error'
        outputs = {'print': Mock(returncode=113, stdout='', stderr=''),
                   'bootstrap': Mock(returncode=5, stdout='', stderr=refused + '\n'),
                   'print-disabled': Mock(returncode=0, stderr='',
                                          stdout='\tdisabled services = {\n\t\t"local.codex-account-switcher" => disabled\n\t}\n')}
        with tempfile.TemporaryDirectory() as directory, \
                patch('service.Path.home', return_value=Path(directory)), \
                patch('service.subprocess.run', side_effect=lambda arguments, **_: outputs[arguments[1]]), \
                self.assertRaises(service.UsageUnavailable) as raised:
            service.install_service()

        self.assertIn(refused, str(raised.exception))
        self.assertIn('Login Items', str(raised.exception))
    def test_stop_boots_out_the_supervisor_drains_the_server_and_removes_the_registration(self):
        """정지 명령은 감독을 내리고 공유 서버에 drain을 요청하며 다음 로그인 때 다시 뜨지 않게 등록 파일을 지운다."""
        with tempfile.TemporaryDirectory() as directory, patch('service.Path.home', return_value=Path(directory)):
            registration = service.service_plist()
            registration.parent.mkdir(parents=True)
            registration.write_bytes(b'fixture')
            registration.with_suffix('.reload-pending').touch()
            with patch('service.launchctl', return_value=Mock(returncode=0)) as launchctl, \
                    patch('service.drain_shared_server', return_value=4321):

                drained = service.stop_service()

            remaining = sorted(path.name for path in registration.parent.iterdir())
        self.assertEqual(drained, 4321)
        self.assertEqual([call.args[0] for call in launchctl.call_args_list], ['print', 'bootout'])
        # 등록을 바꾸는 쪽이 함께 쓰는 잠금 파일만 남는다. 기다리는 쪽이 있을 수 있어 지우지 않는다.
        self.assertEqual(remaining, ['local.codex-account-switcher.install-lock'])

    def test_stop_is_not_undone_by_a_reload_watcher_waiting_for_the_supervisor(self):
        """재등록 감시가 감독 종료를 기다리는 동안 정지 명령을 내리면, 감독이 끝나 깨어난 감시는 다시 등록하지
        않는다. launchd가 작업을 지우기 전에 종료가 보이는 순서도 같다."""
        for job_outlives_process in (False, True):
            with self.subTest(job_outlives_process=job_outlives_process), tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                registration = self.installed(home)
                supervisor = subprocess.Popen(['/bin/sleep', '30'])
                self.addCleanup(supervisor.wait)
                self.addCleanup(supervisor.kill)
                loaded, commands, waiting = [True], [], threading.Event()

                def run(arguments, **kwargs):
                    command = arguments[1]
                    commands.append(command)
                    if command == 'print':
                        waiting.set() if commands.count('print') >= 2 else None
                        alive = f'state = running\npid = {supervisor.pid}\n' if supervisor.poll() is None else 'state = not running\n'
                        return Mock(returncode=0 if loaded[0] else 113, stdout=alive + registration if loaded[0] else '',
                                    stderr='')
                    if command == 'bootout':
                        supervisor.terminate()
                        supervisor.wait()
                        if job_outlives_process:
                            waiting.wait(1)
                            threading.Event().wait(.2)
                        loaded[0] = False
                    if command == 'bootstrap':
                        loaded[0] = True
                    return Mock(returncode=0, stdout='', stderr='')

                pending = home / 'Library/LaunchAgents/local.codex-account-switcher.reload-pending'
                pending.touch()
                with patch('service.Path.home', return_value=home), patch('service.subprocess.run', side_effect=run), \
                        patch('service.drain_shared_server', return_value=None), patch('service.time.sleep'):
                    watcher = threading.Thread(target=service.finish_pending_reload, daemon=True)
                    watcher.start()
                    self.assertTrue(waiting.wait(5))

                    service.stop_service()
                    watcher.join(5)

                    self.assertFalse(watcher.is_alive())
                self.assertEqual([command for command in commands if command != 'print'], ['bootout'])
                self.assertFalse(loaded[0])
                self.assertEqual(list((home / 'Library/LaunchAgents').glob('*.plist')), [])

    def running_registration(self, home, arguments):
        """arguments로 등록돼 실행 중인 감독(지금 구성의 plist와 그 등록을 보이는 launchctl print)을 만든다."""
        destination = home / 'Library/LaunchAgents/local.codex-account-switcher.plist'
        destination.parent.mkdir(parents=True)
        configuration = plistlib.loads(plistlib.dumps({
            'Label': service.LABEL, 'ProgramArguments': arguments,
            'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 10,
            'AbandonProcessGroup': True, 'ProcessType': 'Background',
            'EnvironmentVariables': {'PATH': '/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
            'StandardOutPath': '/dev/null', 'StandardErrorPath': str(service.RUNTIME / 'supervisor.log')}))
        destination.write_bytes(plistlib.dumps(configuration))
        listing = '\n'.join(f'\t\t{argument}' for argument in arguments)
        status = Mock(returncode=0, stdout=f'\tstate = running\n\tpid = 4321\n\targuments = {{\n{listing}\n\t}}\n'
                                           '\tproperties = runatload | inferred program\n'
                                           '\tsemaphores = {\n\t\tsuccessful exit => 0\n\t}\n')
        commands = []
        def launchctl(command, **kwargs):
            commands.append(command[1])
            return status
        return destination, commands, launchctl

    def test_launcher_on_another_python_keeps_the_registered_supervisor_running(self):
        """다른 python(가상환경 등)으로 실행기를 불러도 처음 등록한 인터프리터를 유지해 감독을 내리지 않는다."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            installed = home / 'python3.10'
            installed.touch()
            supervisor = str(Path(service.__file__).with_name('supervisor.py').resolve())
            destination, commands, launchctl = self.running_registration(home, [str(installed), supervisor])
            before = destination.read_bytes()
            with patch('service.Path.home', return_value=home), \
                    patch('service.subprocess.run', side_effect=launchctl), \
                    patch('service.subprocess.Popen') as watcher, \
                    patch('service.sys.executable', str(home / 'venv/bin/python3')), \
                    patch('service.sys.version_info', SimpleNamespace(major=3, minor=99)):
                service.install_service()

            self.assertEqual(commands, ['print'])
            self.assertEqual(destination.read_bytes(), before)
            watcher.assert_not_called()

    def test_changed_supervisor_registration_waits_for_the_running_supervisor_to_exit(self):
        """등록한 감독 파일이 사라져 등록 인자가 달라져도 실행 중인 감독을 bootout하지 않고 다음 정상 종료 뒤에 다시 등록한다."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            installed = home / 'python3.10'
            installed.touch()
            removed = home / 'removed-checkout/supervisor.py'
            destination, commands, launchctl = self.running_registration(home, [str(installed), str(removed)])
            with patch('service.Path.home', return_value=home), \
                    patch('service.subprocess.run', side_effect=launchctl), \
                    patch('service.subprocess.Popen') as watcher:
                service.install_service()

            self.assertEqual(commands, ['print'])
            self.assertTrue(destination.with_suffix('.reload-pending').exists())
            watcher.assert_called_once()
            self.assertEqual(plistlib.loads(destination.read_bytes())['ProgramArguments'][1],
                             str(Path(service.__file__).with_name('supervisor.py').resolve()))

    def test_launcher_of_another_checkout_keeps_the_registered_supervisor(self):
        """다른 체크아웃(작업 트리)의 실행기로 codex를 불러도 등록한 감독 파일이 있으면 그 등록을 바꾸지 않는다."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            installed = home / 'python3.10'
            installed.touch()
            registered = home / 'main-checkout/supervisor.py'
            registered.parent.mkdir()
            registered.touch()
            destination, commands, launchctl = self.running_registration(home, [str(installed), str(registered)])
            before = destination.read_bytes()
            with patch('service.Path.home', return_value=home), \
                    patch('service.subprocess.run', side_effect=launchctl), \
                    patch('service.subprocess.Popen') as watcher:
                service.install_service()

            self.assertEqual(commands, ['print'])
            self.assertEqual(destination.read_bytes(), before)
            self.assertFalse(destination.with_suffix('.reload-pending').exists())
            watcher.assert_not_called()

    def test_reused_pid_and_stale_heartbeat_are_not_healthy(self):
        """PID가 살아 있어도 시작 시각과 최근 heartbeat가 모두 일치해야 준비 상태다."""
        state = {'pid': 4321, 'pid_start': 'original', 'updated_at': 1000, 'status': 'ready'}
        with patch('service.time.time', return_value=1001), \
                patch('service.process_start', return_value='original'):
            self.assertTrue(running(state))
            self.assertFalse(running({**state, 'updated_at': 800}))
            self.assertFalse(running({**state, 'pid_start': 'reused'}))
            self.assertFalse(running({**state, 'pid_start': None}))
            self.assertFalse(running({**state, 'status': 'failed'}))


if __name__ == '__main__':
    unittest.main()
