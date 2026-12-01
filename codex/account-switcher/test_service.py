from pathlib import Path
import plistlib
import tempfile
from types import SimpleNamespace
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
            self.assertTrue(configuration['KeepAlive'])
            self.assertTrue(configuration['AbandonProcessGroup'])
            self.assertEqual(sum(command[1] == 'bootstrap' for command in commands), 1)
            self.assertFalse(any(command[1] in ('bootout', 'kickstart') for command in commands))
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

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

            remaining = list(registration.parent.iterdir())
        self.assertEqual(drained, 4321)
        self.assertEqual([call.args[0] for call in launchctl.call_args_list], ['print', 'bootout'])
        self.assertEqual(remaining, [])

    def registered(self, home, arguments):
        destination = home / 'Library/LaunchAgents/local.codex-account-switcher.plist'
        destination.parent.mkdir(parents=True)
        configuration = plistlib.loads(plistlib.dumps({
            'Label': service.LABEL, 'ProgramArguments': arguments,
            'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 10,
            'AbandonProcessGroup': True, 'ProcessType': 'Background',
            'EnvironmentVariables': {'PATH': '/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
            'StandardOutPath': '/dev/null', 'StandardErrorPath': '/dev/null'}))
        destination.write_bytes(plistlib.dumps(configuration))
        listing = '\n'.join(f'\t\t{argument}' for argument in arguments)
        status = Mock(returncode=0, stdout=f'\tstate = running\n\tpid = 4321\n\targuments = {{\n{listing}\n\t}}\n'
                                           '\tproperties = keepalive | runatload\n')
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
            destination, commands, launchctl = self.registered(home, [str(installed), supervisor])
            before = destination.read_bytes()
            with patch('service.Path.home', return_value=home), \
                    patch('service.subprocess.run', side_effect=launchctl), \
                    patch('service.sys.executable', str(home / 'venv/bin/python3')), \
                    patch('service.sys.version_info', SimpleNamespace(major=3, minor=99)):
                service.install_service()

            self.assertEqual(commands, ['print'])
            self.assertEqual(destination.read_bytes(), before)

    def test_changed_supervisor_registration_waits_for_the_running_supervisor_to_exit(self):
        """등록 인자가 달라져도 실행 중인 감독을 bootout하지 않고 다음 정상 종료 뒤에 다시 등록한다."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            installed = home / 'python3.10'
            installed.touch()
            other = home / 'other-checkout/supervisor.py'
            other.parent.mkdir()
            other.touch()
            destination, commands, launchctl = self.registered(home, [str(installed), str(other)])
            with patch('service.Path.home', return_value=home), \
                    patch('service.subprocess.run', side_effect=launchctl), \
                    patch('service.subprocess.Popen') as watcher:
                service.install_service()

            self.assertEqual(commands, ['print'])
            self.assertTrue(destination.with_suffix('.reload-pending').exists())
            watcher.assert_called_once()
            self.assertNotEqual(plistlib.loads(destination.read_bytes())['ProgramArguments'][1], str(other))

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
