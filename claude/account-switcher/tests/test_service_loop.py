import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from helpers import make_app
from macos import KeychainError
from storage import State, SwitcherError, write_json
from switcher import CHECK_SECONDS, PollLog, rotate_logs, run, run_state_command, tick_once


class Mac:
    """The two clocks the service reads; sleep moves only the wall clock, as mach_absolute_time stops."""

    def __init__(self):
        self.wall = self.monotonic = 1000.0
        self.awake = True

    def run(self, seconds):
        self.wall += seconds
        self.monotonic += seconds


class StateFolder:
    """A kqueue stand-in that plays scheduled events at monotonic times: `sleep` (only the wall clock moves,
    the wait goes on), `awake` (pmset's answer changes) and file writes, which end the wait."""

    def __init__(self, mac, events):
        self.mac, self.events = mac, sorted(events, key=lambda event: event[0])

    def wait(self, timeout, stopping):
        end = self.mac.monotonic + timeout
        while self.events and self.events[0][0] <= end:
            at, action = self.events.pop(0)
            self.mac.run(max(0, at - self.mac.monotonic))
            if action() == 'written':
                return True
        self.mac.run(max(0, end - self.mac.monotonic))
        return False


class ServiceLoopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = make_app(temp.name)
        self.mac = Mac()
        self.ticks = []

    def run_service(self, polls, events=(), delay=540, log=None):
        """Run the service until `polls` polls started; return their monotonic times."""
        stop = Mock()
        stop.is_set.side_effect = lambda: len(self.ticks) >= polls

        def tick(*_):
            self.ticks.append(self.mac.monotonic)
            return None, delay, log or PollLog()

        folder = StateFolder(self.mac, events)
        self.measure = Mock(return_value=delay)
        with patch('switcher.Event', return_value=stop), patch('switcher.signal.signal'), \
                patch('switcher.time.time', side_effect=lambda: self.mac.wall), \
                patch('switcher.time.monotonic', side_effect=lambda: self.mac.monotonic), \
                patch('switcher.system_awake', side_effect=lambda: self.mac.awake), \
                patch('switcher.StateChanges', return_value=contextlib.nullcontext(folder)), \
                patch('switcher.tick_once', side_effect=tick), patch('measurement.Measurement') as measurement, \
                patch('switcher.measure_and_review', self.measure):
            self.measurement = measurement.return_value
            run(self.app, True)
        return [at - 1000 for at in self.ticks]

    def write(self, name, value):
        def action():
            self.app.state.save(name, value)
            return 'written'
        return action

    def sleep(self, seconds):
        return lambda: setattr(self.mac, 'wall', self.mac.wall + seconds)

    def awake(self, value):
        return lambda: setattr(self.mac, 'awake', value)

    def test_wake_from_sleep_polls_once_the_mac_is_fully_awake(self):
        """540초 대기 중 맥이 잠들었다 깨면, 짧게 잤든 대기보다 길게 잤든 남은 대기(깨어 있던 시간 기준)를 채우지 않고 완전히 깬 뒤 바로 조회한다."""
        for slept in (120, 1800):
            with self.subTest(slept=slept):
                self.ticks.clear()
                self.mac = Mac()

                ticks = self.run_service(2, [(1060, self.sleep(slept))])

                self.assertEqual(ticks[0], 0)
                self.assertLessEqual(ticks[1], 60 + CHECK_SECONDS)

    def test_wake_into_a_dark_wake_waits_for_the_full_wake(self):
        """잠에서 깬 것이 다크 웨이크면 바로 조회하지 않고, 완전히 깬 뒤 조회한다."""
        def dark_wake():
            self.mac.wall += 120
            self.mac.awake = False

        ticks = self.run_service(2, [(1060, dark_wake), (1100, self.awake(True))])

        self.assertGreaterEqual(ticks[1], 100)
        self.assertLessEqual(ticks[1], 100 + CHECK_SECONDS)

    def test_dark_wake_defers_the_poll_until_the_mac_is_fully_awake(self):
        """조회할 때가 다크 웨이크(뚜껑 닫힘)면 대시보드 요청이 없는 한 미루고, 완전히 깨면 바로 조회한다."""
        self.mac.awake = False

        ticks = self.run_service(1, [(1025, self.awake(True))])

        self.assertGreaterEqual(ticks[0], 25)
        self.assertLessEqual(ticks[0], 25 + CHECK_SECONDS)

    def test_dashboard_request_polls_even_in_a_dark_wake(self):
        """대시보드의 지금 확인 요청은 다크 웨이크에서도 바로 조회한다."""
        self.mac.awake = False

        ticks = self.run_service(1, [(1005, self.write('usage_request', {'requested_at': 1005}))])

        self.assertEqual(ticks, [5])

    def test_waiting_reads_request_files_only_when_the_folder_changes(self):
        """조회 사이에는 상태 폴더가 바뀔 때만 preference.json과 usage_request.json을 읽고, ID 변경 요청은 그 자리에서 깨운다."""
        load = self.app.state.load
        names = []
        self.app.state.load = lambda name, *args: names.append(name) or load(name, *args)

        ticks = self.run_service(2, [(1100, self.write('preference', {'preferred': 'work@example.com'}))])

        self.assertEqual(ticks, [0, 100])
        self.assertLessEqual(names.count('preference') + names.count('usage_request'), 4)

    def test_resume_ends_the_halt_wait_at_once(self):
        """halt 중(300초 간격) resume이 halt.json을 비우면 남은 간격을 기다리지 않고 바로 다시 조회한다."""
        self.app.state.save('halt', {'reason': 'denied'})

        ticks = self.run_service(2, [(1030, self.write('halt', {}))], delay=300, log=PollLog(halted=True))

        self.assertEqual(ticks, [0, 30])

    def test_measurement_runs_only_while_a_monitoring_plan_is_active(self):
        """관측 계획이 없거나 끝났으면 주기마다 측정과 보고서 확인을 하지 않고 하루 한 번 오래된 기록만 지우며, 진행 중인 계획에서만 측정한다."""
        for plan, measured in (({}, False), ({'status': 'complete'}, False), ({'status': 'active'}, True)):
            with self.subTest(plan=plan):
                self.ticks.clear()
                self.app.state.save('monitoring', plan)

                self.run_service(3, delay=60)

                self.assertEqual(self.measure.called, measured)
                self.assertEqual(self.measurement.prune.called, not measured)

    def test_new_preference_wakes_polling_but_preserves_retry_after(self):
        """새 ID 요청은 대기를 깨우되 서버가 정한 재시도 시각까지 기다린다."""
        for retry_after, expected in ((0, [0, 2]), (1015, [0, 15])):
            with self.subTest(retry_after=retry_after):
                self.ticks.clear()
                self.mac = Mac()
                self.app.state.save('runtime', {'retry_after': retry_after})

                ticks = self.run_service(2, [(1002, self.write('preference', {'preferred': 'work@example.com',
                                                                               'requested_at': retry_after}))],
                                         delay=60)

                self.assertEqual(ticks, expected)

    def test_rejected_preference_wakes_polling_to_report_it(self):
        """설정에 없는 주소로 온 계정 고정 요청도 대기를 깨워, 다음 주기가 바로 preference_error를 남기게 한다(12-01 점검 S-073)."""
        self.ticks.clear()
        self.mac = Mac()

        ticks = self.run_service(2, [(1002, self.write('preference', {'preferred': 'other@example.com',
                                                                       'requested_at': 1002}))], delay=60)

        self.assertEqual(ticks, [0, 2])

    def test_usage_request_reads_once_soon_but_preserves_retry_after(self):
        """대시보드의 지금 확인 요청은 대기를 깨워 한도를 바로 읽되, 서버가 정한 재시도 시각을 지키고 같은 요청으로 두 번 읽지 않는다."""
        for retry_after, expected in ((0, [0, 2, 62]), (1010, [0, 10, 70])):
            with self.subTest(retry_after=retry_after):
                self.ticks.clear()
                self.mac = Mac()
                self.app.state.save('runtime', {'retry_after': retry_after})

                ticks = self.run_service(3, [(1002, self.write('usage_request', {'requested_at': 1002}))],
                                         delay=60)

                self.assertEqual(ticks, expected)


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


class DamagedStateFileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = make_app(temp.name)
        self.mac = Mac()

    def run_service(self, polls):
        """Run the real poll until `polls` polls started; return their reports (None for a failed one)."""
        reports = []

        def tick(*args):
            reports.append(None)
            reports[-1], delay, log = tick_once(*args)
            return reports[-1], delay, log

        stop = Mock()
        stop.is_set.side_effect = lambda: len(reports) >= polls
        with patch('switcher.Event', return_value=stop), patch('switcher.signal.signal'), \
                patch('switcher.time.monotonic', side_effect=lambda: self.mac.monotonic), \
                patch('switcher.system_awake', return_value=True), patch('switcher.notify'), \
                patch('switcher.StateChanges', return_value=contextlib.nullcontext(StateFolder(self.mac, []))), \
                patch('switcher.tick_once', side_effect=tick), patch('measurement.Measurement'), \
                patch('switcher.measure_and_review'), contextlib.redirect_stdout(io.StringIO()):
            run(self.app, True)
        return reports

    def test_damaged_state_file_is_set_aside_and_the_next_poll_switches(self):
        """서비스가 다시 만드는 runtime, api_backoff 파일이 비거나 깨져도 서비스가 끝나지 않고 그 파일을 .corrupt로 옮긴 뒤 다음 조회에서 계정을 넘긴다."""
        for name, damage in (('runtime', ''), ('api_backoff', '[]')):
            with self.subTest(name=name):
                self.setUp()
                (self.app.state.root / f'{name}.json').write_text(damage)

                reports = self.run_service(2)

                self.assertEqual((self.app.state.root / f'{name}.json.corrupt').read_text(), damage)
                self.assertTrue(reports[-1]['switched'])

    def test_damaged_halt_keeps_the_writer_halted_until_resume(self):
        """halt.json이 깨져도 멈춤은 풀리지 않는다. 파일을 그대로 두고 로그인 정보를 읽지 않다가, resume 뒤에 이어 간다."""
        (self.app.state.root / 'halt.json').write_text('{"reason": "Keychain read den')
        reads = []
        read_active = self.app.vault.read_active
        self.app.vault.read_active = lambda: (reads.append(1), read_active())[1]

        reports = self.run_service(2)

        self.assertEqual((reports, reads), ([None, None], []))
        self.assertEqual((self.app.state.root / 'halt.json').read_text(), '{"reason": "Keychain read den')
        self.assertEqual(self.app.state.load('switcher_health')['state'], 'halted')
        with contextlib.redirect_stdout(io.StringIO()):
            run_state_command(SimpleNamespace(command='resume'), self.app.state)
        self.assertTrue(self.run_service(1)[-1]['switched'])

    def test_damaged_roster_stays_and_blocks_the_polls_until_repaired(self):
        """roster.json이 깨지면 등록 기록을 버리지 않고 그대로 둔 채 그 파일 이름으로 막혀 있다가, 고치면 다음 조회에서 이어 간다."""
        roster = (self.app.state.root / 'roster.json').read_text()
        (self.app.state.root / 'roster.json').write_text('{')

        reports = self.run_service(2)

        self.assertEqual(reports, [None, None])
        self.assertEqual((self.app.state.root / 'roster.json').read_text(), '{')
        self.assertIn('roster.json', self.app.state.load('switcher_health')['reason'])
        (self.app.state.root / 'roster.json').write_text(roster)
        self.assertTrue(self.run_service(1)[-1]['switched'])


class LogRotationTests(unittest.TestCase):
    def test_small_logs_are_only_measured(self):
        """서비스 로그가 한도(1MB) 아래면 루프마다 열지 않고 크기만 본다."""
        with tempfile.TemporaryDirectory() as folder:
            state = make_app(folder).state
            for name in ('service.log', 'service-error.log'):
                (state.root / name).write_text('line\n')

            with patch('switcher.os.open', wraps=os.open) as opened:
                rotate_logs(state)

            opened.assert_not_called()


class ClaudeLockPriorityTests(unittest.TestCase):
    PROCESS, BACKGROUND = 4, 0x1000  # PRIO_DARWIN_PROCESS, PRIO_DARWIN_BG in <sys/resource.h>

    def test_claude_locks_are_held_at_normal_priority_by_a_background_service(self):
        """Background로 도는 서비스는 Claude Code 잠금을 쥔 동안만 일반 우선순위로 돌고 놓으면 Background로 돌아간다."""
        os.setpriority(self.PROCESS, 0, self.BACKGROUND)
        self.addCleanup(os.setpriority, self.PROCESS, 0, 0)
        with tempfile.TemporaryDirectory() as folder:
            live = make_app(folder).live

            with live.locked():
                inside = os.getpriority(self.PROCESS, 0)

            self.assertEqual((inside, os.getpriority(self.PROCESS, 0)), (0, 1))


class PollReadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_state_files_no_one_changed_are_not_read_again_in_the_next_poll(self):
        """주기가 여러 번 확인하는 halt.json, preference.json, api_backoff.json, roster.json은 아무도 바꾸지 않았으면 다음 주기에 다시 열지 않는다."""
        app = make_app(self.root)
        app.api.percent['token-personal'] = 20
        app.state.save('halt', {})
        app.state.save('preference', {'preferred': None, 'requested_at': 1.0})
        app.state.save('api_backoff', {})
        with contextlib.redirect_stdout(io.StringIO()):
            tick_once(app, True, None)
            for name in ('halt', 'preference', 'api_backoff', 'roster'):
                (app.state.root / f'{name}.json').chmod(0)

            report, _, _ = tick_once(app, True, None)

        self.assertEqual(report['reason'], 'primary_available')

    def test_a_state_file_another_process_replaced_is_read_again(self):
        """대시보드처럼 다른 프로세스가 같은 크기의 다른 값으로 바꿔 쓴 상태 파일은 다음 읽기에 바로 보인다."""
        state = State(self.root / 'state')
        state.save('preference', {'preferred': 'a@example.com'})
        state.load('preference')
        write_json(state.root / 'preference.json', {'preferred': 'b@example.com'})

        loaded = state.load('preference')

        self.assertEqual(loaded, {'preferred': 'b@example.com'})

    def test_a_loaded_value_changed_by_its_caller_does_not_change_the_next_load(self):
        """돌려받은 값을 호출한 쪽이 고쳐도(runtime.update 등) 다음 읽기는 파일의 값을 돌려준다."""
        state = State(self.root / 'state')
        state.save('runtime', {'usage': {}})
        state.load('runtime')['usage']['a@example.com'] = {'stale': True}

        loaded = state.load('runtime')

        self.assertEqual(loaded, {'usage': {}})
