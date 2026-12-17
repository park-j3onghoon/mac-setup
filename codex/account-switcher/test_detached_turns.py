"""터미널 없는 턴: 어느 터미널도 붙잡지 않은 대화의 실행 중인 턴이 계정 전환을 10분 넘게 막으면 멈춘다(12-03 사용자 결정)."""
from contextlib import ExitStack, redirect_stderr
import io
import json
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from test_profiles import use_test_subscriptions as setUpModule
from unittest.mock import Mock, patch

from policy import DEFAULT_POLICY, UsageUnavailable
from runtime import Runtime
from supervisor import monitor
from test_runtime import isolate_supervisor, usage


class DetachedTurnTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.runtime = Runtime({'company': Mock()}, home=self.root)
        self.runtime.pid, self.runtime.pid_start = 321, 'original'
        self.runtime.client = Mock(closed=False)
        self.runtime.client.request.return_value = {}
        stack.enter_context(patch('runtime.peer_process', return_value=(321, 'original')))
        self.threads = stack.enter_context(patch('runtime.loaded_threads', return_value=[]))
        self.turns = {}
        stack.enter_context(patch('runtime.newest_turn', side_effect=lambda _, thread_id: self.turns.get(thread_id)))
        self.terminals = []
        stack.enter_context(patch('subprocess.run', side_effect=self.list_processes))

    def list_processes(self, command, **_):
        """pgrep -x codex와 ps -o pid=,tty=,stat=,command=를 흉내 낸다."""
        if command[0] == '/usr/bin/pgrep':
            pids = ''.join(f'{pid}\n' for pid, _ in self.terminals)
            return CompletedProcess(command, 0 if pids else 1, pids, '')
        rows = ''.join(f'{pid:>6} ttys{pid:03} S+ {line}\n' for pid, line in self.terminals)
        return CompletedProcess(command, 0, rows, '')

    def relay_terminal(self, pid, held):
        """pid 터미널과 그 중계기. held가 None이면 붙잡은 대화를 알리지 않는 옛 중계기다."""
        endpoint = self.root / f'codex-idle-{pid}' / 'tui.sock'
        endpoint.parent.mkdir(exist_ok=True)
        status = {'pid': pid + 1, 'owner_pid': pid, 'thread_id': 'last-opened'}
        if held is not None:
            status['held_threads'] = held
        endpoint.with_suffix('.json').write_text(json.dumps(status))
        self.terminals.append((pid, f'/opt/codex/bin/codex --remote unix://{endpoint} -C /work -c a=b'))
        return endpoint

    def load_threads(self, **threads):
        """대화 ID=(상태, 부모 대화 ID). 실행 중인 대화의 최신 턴은 '<대화 ID>-turn'이다."""
        self.threads.return_value = [
            (thread_id, {'id': thread_id, 'status': {'type': status}, 'parentThreadId': parent})
            for thread_id, (status, parent) in threads.items()]
        self.turns.update({thread_id: {'id': f'{thread_id}-turn', 'status': 'inProgress'}
                           for thread_id, (status, _) in threads.items() if status == 'active'})

    def interrupts(self):
        return [(call.args[1]['threadId'], call.args[1]['turnId'])
                for call in self.runtime.client.request.call_args_list if call.args[0] == 'turn/interrupt']

    def test_only_turns_of_conversations_no_terminal_holds_are_interrupted(self):
        """터미널을 닫은 뒤에도 도는 대화(closed)와 그 하위 대화(worker)의 턴만 멈춘다. 터미널이 붙잡은 대화(open)와
        그 하위 대화(helper, 중계기가 아직 목록에 넣지 않음)는 멈추지 않는다. 다른 서버에 붙은 터미널과 쉬는 대화는
        상관없다."""
        self.relay_terminal(10, ['open'])
        self.relay_terminal(20, [])
        self.terminals.append((30, '/opt/codex/bin/codex --remote unix:///elsewhere/server.sock -C /work'))
        self.load_threads(open=('active', None), helper=('active', 'open'), closed=('active', None),
                          worker=('active', 'closed'), resting=('idle', None))

        interrupted = self.runtime.interrupt_detached_turns()

        self.assertEqual(interrupted, [['closed', 'closed-turn'], ['worker', 'worker-turn']])
        self.assertEqual(self.interrupts(), [('closed', 'closed-turn'), ('worker', 'worker-turn')])
        self.assertEqual(self.runtime.detached_errors, {})

    def test_a_child_of_an_unloaded_conversation_follows_its_ancestors(self):
        """부모 대화가 서버에서 내려가도 하위 대화의 턴은 돌 수 있다. 터미널이 쉬게 둔 부모(parked)의 하위 대화는 멈추지
        않고, 아무도 붙잡지 않은 부모(gone)는 서버에서 한 번만 읽어 최상위까지 따라간 뒤 그 하위 대화들을 멈춘다."""
        self.relay_terminal(10, ['parked'])
        self.load_threads(kept=('active', 'parked'), dropped=('active', 'gone'), sibling=('active', 'gone'))
        self.runtime.client.request.side_effect = lambda method, params: (
            {'thread': {'id': 'gone', 'status': {'type': 'notLoaded'}, 'parentThreadId': None}}
            if method == 'thread/read' else {})

        interrupted = self.runtime.interrupt_detached_turns()

        reads = [call.args[1]['threadId'] for call in self.runtime.client.request.call_args_list
                 if call.args[0] == 'thread/read']
        self.assertEqual(interrupted, [['dropped', 'dropped-turn'], ['sibling', 'sibling-turn']])
        self.assertEqual(reads, ['gone'])

    def test_a_side_chat_follows_the_conversation_it_is_attached_to(self):
        """곁 대화(attachedToThreadId)는 붙은 대화를 터미널이 붙잡았으면 멈추지 않고, 붙은 대화가 터미널 없는 대화면 함께
        멈춘다."""
        self.relay_terminal(10, ['open'])
        self.load_threads(open=('active', None), closed=('active', None))
        for side, main in (('open-side', 'open'), ('closed-side', 'closed')):
            thread = {'id': side, 'status': {'type': 'active'}, 'parentThreadId': None, 'attachedToThreadId': main}
            self.threads.return_value.append((side, thread))
            self.turns[side] = {'id': f'{side}-turn', 'status': 'inProgress'}

        interrupted = self.runtime.interrupt_detached_turns()

        self.assertEqual(interrupted, [['closed', 'closed-turn'], ['closed-side', 'closed-side-turn']])

    def test_a_subagent_conversation_whose_parent_is_unknown_is_not_interrupted(self):
        """서버가 만드는 승인 검토 대화는 출처가 {"subagent": {"other": "guardian"}}이고 부모를 알려 주지 않을 수 있다.
        어느 터미널의 대화를 검토하는지 모르므로 멈추지 않는다. 출처만 사용자 대화로 다른 같은 모양의 대화는 멈춘다."""
        self.relay_terminal(10, ['open'])
        self.load_threads(open=('active', None), closed=('active', None))
        for thread_id, source in (('review', {'subagent': {'other': 'guardian'}}), ('user', 'vscode')):
            thread = {'id': thread_id, 'status': {'type': 'active'}, 'parentThreadId': None, 'source': source}
            self.threads.return_value.append((thread_id, thread))
            self.turns[thread_id] = {'id': f'{thread_id}-turn', 'status': 'inProgress'}

        interrupted = self.runtime.interrupt_detached_turns()

        self.assertEqual(interrupted, [['closed', 'closed-turn'], ['user', 'user-turn']])

    def test_nothing_is_interrupted_while_any_terminal_does_not_report_its_conversations(self):
        """배포 전에 연 터미널의 중계기(held_threads 없음), 상태 파일을 잃은 중계기, 중계기 없이 공유 서버에 바로 붙은
        터미널은 어느 대화를 붙잡았는지 모른다. 그런 터미널이 하나라도 살아 있으면 아무 턴도 멈추지 않고 이유를 낸다."""
        for case, pid in (('old relay', 20), ('lost status file', 21), ('no relay', 22)):
            with self.subTest(case=case):
                self.terminals.clear()
                self.relay_terminal(10, ['open'])
                if case == 'old relay':
                    self.relay_terminal(pid, None)
                elif case == 'lost status file':
                    self.relay_terminal(pid, []).with_suffix('.json').unlink()
                else:
                    self.terminals.append((pid, f'/opt/codex/bin/codex --remote unix://{self.runtime.socket} -C /w'))
                self.load_threads(closed=('active', None))

                with self.assertRaises(UsageUnavailable) as raised:
                    self.runtime.interrupt_detached_turns()

                self.assertIn(f'pid={pid}', str(raised.exception))
                self.assertEqual(self.interrupts(), [])

    def test_a_turn_is_interrupted_once_and_a_later_turn_of_that_conversation_again(self):
        """멈추라고 보낸 턴이 아직 끝나지 않았으면 다음 확인에서 다시 보내지 않는다. 그 대화가 새 턴을 시작하면 그 턴은
        다시 멈춘다."""
        self.relay_terminal(10, [])
        self.load_threads(closed=('active', None))

        results = [self.runtime.interrupt_detached_turns() for _ in range(2)]
        self.turns['closed'] = {'id': 'next-turn', 'status': 'inProgress'}
        results.append(self.runtime.interrupt_detached_turns())

        self.assertEqual(results, [[['closed', 'closed-turn']], [], [['closed', 'next-turn']]])
        self.assertEqual(self.interrupts(), [('closed', 'closed-turn'), ('closed', 'next-turn')])


class DetachedTurnSupervisorTest(unittest.TestCase):
    """company 사용률이 기준을 넘어 personal로 바꿔야 하는데 공유 서버의 대화가 쉬지 않아 전환이 계속 미뤄진다."""

    def setUp(self):
        isolate_supervisor(self)
        self.clock = [1000]
        self.stop = Mock()
        self.stop.wait.side_effect = lambda seconds: self.clock.__setitem__(0, self.clock[0] + seconds)
        self.runtime = Mock(active='company', policy=DEFAULT_POLICY, idle_pending=False, detached_errors={})
        self.runtime.select.return_value = False
        self.checked = []
        self.log = io.StringIO()

    def run_until(self, end, state, company_percent=95):
        self.stop.is_set.side_effect = lambda: self.clock[0] > end

        def collect(*_):
            return {'company': usage(company_percent, 99999, self.clock[0]),
                    'personal': usage(10, 99999, self.clock[0])}, {}

        with patch('supervisor.time.time', side_effect=lambda: self.clock[0]), \
             patch('supervisor.time.monotonic', side_effect=lambda: self.clock[0]), \
             patch('supervisor.collect', side_effect=collect), patch('supervisor.save'), \
             patch('supervisor.preference', return_value={}), redirect_stderr(self.log):
            monitor(self.runtime, {}, self.stop, state)

    def test_turns_are_interrupted_only_after_the_switch_waited_ten_minutes(self):
        """전환을 처음 미룬 1000초부터 10분이 지난 뒤의 첫 재시도에서 터미널 없는 턴을 멈추고, 멈춘 턴과 시각을 상태와
        감독 로그에 남긴다. 그 전에는 확인하지 않는다."""
        self.runtime.interrupt_detached_turns.side_effect = lambda: (
            self.checked.append(self.clock[0]) or ([['closed', 'closed-turn']] if len(self.checked) == 1 else []))
        state = {}

        self.run_until(1700, state)

        self.assertGreaterEqual(self.checked[0], 1600)
        self.assertLessEqual(self.checked[0], 1630)
        self.assertEqual(state['last_detached_interrupt'],
                         {'at': self.checked[0], 'turns': [['closed', 'closed-turn']]})
        self.assertEqual(state['status'], 'waiting_for_idle')
        self.assertEqual(self.log.getvalue().count('closed/closed-turn'), 1)

    def test_nothing_is_interrupted_when_no_switch_is_needed(self):
        """지금 계정(company)을 그대로 쓰면 대화가 얼마나 오래 돌아도 확인하지 않는다."""
        self.runtime.select.return_value = True

        self.run_until(2000, {}, company_percent=10)

        self.runtime.interrupt_detached_turns.assert_not_called()

    def test_a_reason_not_to_interrupt_is_kept_until_the_switch_and_logged_once(self):
        """옛 중계기처럼 터미널 없는 턴을 가릴 수 없으면 그 이유를 상태에 남기고 감독 로그에는 한 번만 적는다. 전환이
        끝나면 이유를 지운다."""
        reason = 'A terminal relay does not report its conversations: pid=20'
        seen = []

        def unknown():
            seen.append(state.get('detached_interrupt_error'))
            raise UsageUnavailable(reason)

        def select(name, **_):
            if self.clock[0] < 1700:
                return False
            self.runtime.active = name
            return True

        self.runtime.interrupt_detached_turns.side_effect = unknown
        self.runtime.select.side_effect = select
        state = {}

        self.run_until(1800, state)

        self.assertGreater(len(seen), 1)
        self.assertEqual(seen[1:], [f'UsageUnavailable: {reason}'] * (len(seen) - 1))
        self.assertEqual(self.log.getvalue().count(reason), 1)
        self.assertNotIn('detached_interrupt_error', state)
        self.assertEqual(state['active'], 'personal')


if __name__ == '__main__':
    unittest.main()
