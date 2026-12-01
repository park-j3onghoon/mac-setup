from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import Mock, patch

import service
from service import running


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
