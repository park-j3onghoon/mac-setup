from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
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
        with patch('service.RUNTIME', root), patch('service.SOCKET', socket_path), \
                patch('service.load', side_effect=lambda: next(states)), patch('service.running', return_value=True), \
                patch('service.matches_runtime', return_value=True), patch('service.socket.socket'), \
                patch('service.install_service') as install, patch('service.prepare_home') as prepare, \
                patch('service.time.sleep'):
            state = service.ensure(DEFAULT_SETTINGS)
        return state, install.call_count, prepare.call_count

    def test_ready_service_is_used_without_launchctl_or_home_setup(self):
        """감독이 준비돼 있으면 자동 실행은 launchctl 확인과 공유 홈 준비 없이 바로 붙는다."""
        ready = {'status': 'ready', 'active': 'company'}
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.ensure(Path(directory), [ready]), (ready, 0, 0))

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
        """준비되지 못한 감독을 기다리다 끝나면 상태와 계정별 조회 실패를 함께 알린다."""
        waiting = {'status': 'degraded', 'active': None, 'errors': {'company': 'Timeout', 'personal': 'Timeout'}}
        with tempfile.TemporaryDirectory() as directory, \
                patch('service.time.monotonic', side_effect=[0, 0, 100]), \
                self.assertRaisesRegex(service.UsageUnavailable, 'status degraded; company: Timeout; personal: Timeout'):
            self.ensure(Path(directory), [waiting] * 3)

    def test_commands_that_do_not_register_the_service_skip_plistlib(self):
        """서비스를 등록하지 않는 exec, 상태 명령, 감독 시작은 plist 모듈을 불러오지 않는다."""
        code = "import sys, launcher, service, supervisor; assert 'plistlib' not in sys.modules, 'plistlib'"
        subprocess.run([sys.executable, '-B', '-c', code], cwd=Path(__file__).parent, check=True)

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
