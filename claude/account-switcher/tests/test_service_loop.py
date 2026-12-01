import contextlib
import io
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from helpers import make_app
from macos import KeychainError
from storage import SwitcherError
from switcher import tick_once


class ProblemReportTests(unittest.TestCase):
    """서비스가 halt나 blocked로 멈추면 대시보드가 원인을 보게 하고 macOS 알림을 한 번만 보낸다."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = make_app(temp.name)
        self.app.writer_daemon = True
        notify = patch('switcher.notify')
        self.notify = notify.start()
        self.addCleanup(notify.stop)
        awake = patch('switcher.system_awake', return_value=True)
        awake.start()
        self.addCleanup(awake.stop)
        self.output = io.StringIO()
        quiet = contextlib.redirect_stdout(self.output)
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.log = None

    def tick(self, error=None):
        with patch.object(self.app, 'tick', side_effect=error) if error else contextlib.nullcontext():
            _, _, self.log = tick_once(self.app, True, self.log)

    def lines(self):
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    def test_repeated_block_notifies_once_and_keeps_the_dashboard_online_with_its_reason(self):
        """같은 원인으로 막힌 주기가 이어져도 알림은 한 번이고, runtime.json의 observed_at과 blocked_reason은 주기마다 새로 쓴다."""
        problem = SwitcherError('Current Claude login is outside the configured account roster')
        for _ in range(3):
            self.tick(problem)

        runtime = self.app.state.load('runtime')
        self.assertEqual(self.notify.call_count, 1)
        self.assertIn(str(problem), self.notify.call_args.args[1])
        self.assertEqual(runtime['blocked_reason'], str(problem))
        self.assertGreaterEqual(runtime['observed_at'], runtime['blocked_since'])

    def test_new_cause_notifies_again_and_recovery_clears_the_reason(self):
        """원인이 바뀌면 다시 알리고, 다음 정상 주기는 runtime.json의 원인을 지우고 지속 시간을 로그에 남긴다."""
        self.tick(SwitcherError('first cause'))
        self.tick(SwitcherError('second cause'))

        self.tick()

        self.assertEqual(self.notify.call_count, 2)
        self.assertNotIn('blocked_reason', self.app.state.load('runtime'))
        resolved = [line for line in self.lines() if 'resolved' in line]
        self.assertEqual([line['resolved'] for line in resolved], ['second cause'])
        self.assertIsInstance(resolved[0]['lasted_seconds'], (int, float))

    def test_halt_notifies_once_even_after_a_service_restart(self):
        """halt는 생길 때 한 번 알리고, halt인 채 서비스가 다시 떠도 같은 원인이면 다시 알리지 않는다."""
        self.tick(KeychainError('Native Claude credential read timed out'))
        self.tick()
        self.log = None

        self.tick()

        self.assertEqual(self.notify.call_count, 1)
        self.assertEqual(self.app.state.load('runtime')['blocked_reason'],
                         'halted: Native Claude credential read timed out')

    def test_error_and_halt_lines_carry_their_time(self):
        """오류와 halt 로그 줄에 시각(observed_at)이 있다."""
        self.tick(KeychainError('Native Claude credential read timed out'))

        lines = self.lines()

        self.assertEqual([sorted(line) for line in lines],
                         [['error', 'message', 'observed_at'], ['halted', 'observed_at']])

    def test_manual_once_neither_notifies_nor_marks_the_dashboard(self):
        """서비스가 아닌 실행(once --apply 등)은 알림도 runtime.json 표시도 하지 않는다."""
        self.app.writer_daemon = False

        self.tick(SwitcherError('cause'))

        self.notify.assert_not_called()
        self.assertNotIn('blocked_reason', self.app.state.load('runtime'))


class HealthWriteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = make_app(temp.name)
        self.app.api.percent['token-personal'] = 20
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def test_unchanged_running_health_is_not_rewritten_each_poll(self):
        """정상 주기의 switcher_health.json은 상태가 같으면 다시 쓰지 않고, 바뀌거나 한 시간이 지나면 쓴다."""
        clock = [1000.0]
        with patch('switcher.time.time', side_effect=lambda: clock[0]):
            _, _, log = tick_once(self.app, True, None)
            for step in (60, 60):
                clock[0] += step
                _, _, log = tick_once(self.app, True, log)
            unchanged = self.app.state.load('switcher_health')['observed_at']
            self.app.api.percent['token-personal'] = 96
            clock[0] += 60
            _, _, log = tick_once(self.app, True, log)
            changed = self.app.state.load('switcher_health')
            clock[0] += 3600
            _, _, log = tick_once(self.app, True, log)
            refreshed = self.app.state.load('switcher_health')['observed_at']

        self.assertEqual(unchanged, 1000)
        self.assertEqual((changed['observed_at'], changed['reason']), (1180, 'fallback_available'))
        self.assertEqual(refreshed, 4780)


if __name__ == '__main__':
    unittest.main()
