import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from managed_session import (Handoff, claim_continuation, finish_receipt, main, receipt_in_history, recovery_message,
                             run_session, resume_options, switch_target, wait_exit)
from refresh import ALTERNATE_PROFILE_ENV, LIMIT_WAIT_STEP_SECONDS, QUESTIONS, ChoiceMissing
from switchcore.cmux import CmuxTerminal
from storage import State, read_json
from test_refresh import STOP_AND_WAIT, LimitMenuRunner, OwnerQuestionRunner, SessionFixture, limit_error, user_text


def handoff_ui():
    """A SelfRestart stand-in for the handoff whose question look answers nothing and makes the look it wraps."""
    ui = Mock()
    ui.after_questions.side_effect = lambda check, kinds: check
    return ui


class ManagedSessionTests(unittest.TestCase):
    def test_the_wrapper_loads_no_network_or_service_modules(self):
        """zsh에서 claude를 열 때마다 도는 관리 실행기는 HTTP·TLS 모듈과 서비스 코드를 불러오지 않는다."""
        unused = ('http.client', 'ssl', 'service', 'switcher', 'api')
        script = f'import sys, managed_session; print(sorted(m for m in {unused!r} if m in sys.modules))'

        result = subprocess.run([sys.executable, '-B', '-c', script], capture_output=True, text=True,
                                cwd=Path(__file__).resolve().parents[1], check=True, timeout=30)

        self.assertEqual(result.stdout.strip(), '[]')

    def test_an_unusable_terminal_setting_runs_claude_unmanaged(self):
        """config.json의 terminal이 지원하지 않는 이름이거나 config.json을 읽지 못하면 관리하지 않고 원래 CLI를 그대로 띄운다."""
        environment = {key: value for key, value in os.environ.items() if key not in ALTERNATE_PROFILE_ENV}
        for config in ('{"terminal": "kitty"}', '{"terminal": '):
            with self.subTest(config=config), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / 'state'
                State(root)
                (root / 'config.json').write_text(config)
                with patch.dict(os.environ, environment, clear=True), \
                        patch('managed_session.state_dir', return_value=root), \
                        patch('managed_session.os.isatty', return_value=True), \
                        patch('managed_session.os.tcgetpgrp', return_value=os.getpgrp()), \
                        patch('managed_session.os.execv', side_effect=SystemExit('exec')) as execv:
                    with self.assertRaises(SystemExit):
                        main('/fixture/claude', ['--model', 'opus'])

                execv.assert_called_once_with('/fixture/claude', ['/fixture/claude', '--model', 'opus'])

    def test_another_profile_runs_claude_unmanaged(self):
        """API 키 같은 다른 프로필 설정이 있으면 관리하지 않고 원래 CLI를 그대로 띄운다."""
        with patch.dict(os.environ, ANTHROPIC_API_KEY='fixture-key'), \
                patch('managed_session.os.execv', side_effect=SystemExit('exec')) as execv, \
                patch('managed_session.run_session') as managed:
            with self.assertRaises(SystemExit):
                main('/fixture/claude', ['--model', 'opus'])

        execv.assert_called_once_with('/fixture/claude', ['/fixture/claude', '--model', 'opus'])
        managed.assert_not_called()

    def test_resuming_keeps_options_and_drops_initial_prompt_and_session_selectors(self):
        self.assertEqual(resume_options(['--model', 'opus', '--effort=max', '--fork-session',
                                         '-r', 'before', '--', 'old task']),
                         ['--model', 'opus', '--effort=max'])
        self.assertEqual(resume_options(['--allowedTools', 'Read', 'Edit', '--add-dir=../notes',
                                         '--', 'old task']),
                         ['--allowedTools', 'Read', 'Edit', '--add-dir=../notes'])
        for args in (['auth', 'login'], ['-p', 'request'], ['--bg'], ['--worktree', 'new'],
                     ['--unknown-option'], ['--settings', '/custom/settings.json']):
            with self.subTest(args=args):
                self.assertIsNone(resume_options(args))

    def test_shared_session_can_get_one_recovery_per_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            state = State(Path(directory) / 'state')
            gate = threading.Barrier(2)
            results = []
            def claim():
                gate.wait()
                results.append(claim_continuation(state, 'same', 10))
            threads = [threading.Thread(target=claim) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(sorted(results), [False, True])
            self.assertTrue(claim_continuation(state, 'same', 11))
            self.assertFalse(claim_continuation(state, 'late', 10))

    def test_a_torn_recovery_record_reopens_the_conversation_without_a_prompt_and_is_saved_again(self):
        """복구 기록 파일이 깨져 있으면 이어하기 지시 없이 대화를 다시 열고, 기록을 새로 저장해 다음 인계는 그대로 한다."""
        with tempfile.TemporaryDirectory() as directory, patch('managed_session.notice'):
            state = State(Path(directory) / 'state')
            (state.root / 'resume_prompts.json').write_text('')
            calls = []

            claim_continuation(state, 'same', 10, launch=calls.append)
            claim_continuation(state, 'other', 10, launch=calls.append)

            self.assertEqual(calls, [False, True])
            self.assertEqual(state.load('resume_prompts')['pending'], ['other'])

    def test_claim_is_durable_before_a_recovery_process_can_start(self):
        with tempfile.TemporaryDirectory() as directory:
            state = State(Path(directory) / 'state')
            calls = []
            with patch.object(state, 'save', side_effect=OSError('storage unavailable')), patch('managed_session.notice'):
                claim_continuation(state, 'example', 10, launch=calls.append)
            self.assertEqual(calls, [False])

    def test_receipt_is_confirmed_only_by_an_actual_user_message(self):
        with tempfile.TemporaryDirectory() as directory, patch('managed_session.notice'):
            root = Path(directory)
            state = State(root / 'state')
            projects = root / 'projects'
            project = projects / 'one'
            project.mkdir(parents=True)
            path = project / 'same.jsonl'
            expected = recovery_message('same', 10)
            path.write_text(json.dumps({'type': 'assistant', 'message': {'content': expected}}))
            calls = []
            claim_continuation(state, 'same', 10, launch=calls.append, projects=projects)
            claim_continuation(state, 'same', 10, launch=calls.append, projects=projects)
            self.assertEqual(calls, [True, False])
            finish_receipt(state, 'same', 10, projects, clean_exit=True)
            self.assertEqual(state.load('resume_prompts')['pending'], [])
            claim_continuation(state, 'same', 10, launch=calls.append, projects=projects)
            self.assertEqual(calls[-1], True)
            with path.open('a') as stream:
                stream.write('\n' + json.dumps({'type': 'user', 'message': {'content': [{'type': 'text', 'text': expected}]}}))
            finish_receipt(state, 'same', 10, projects, clean_exit=False)
            self.assertEqual(state.load('resume_prompts')['sessions'], ['same'])
            claim_continuation(state, 'same', 10, launch=calls.append, projects=projects)
            self.assertEqual(calls[-1], False)

    def test_ambiguous_abnormal_exit_keeps_claim_for_reconciliation(self):
        with tempfile.TemporaryDirectory() as directory, patch('managed_session.notice') as alert:
            root = Path(directory)
            state = State(root / 'state')
            calls = []
            claim_continuation(state, 'same', 10, launch=calls.append)
            finish_receipt(state, 'same', 10, root / 'absent', clean_exit=False)
            claim_continuation(state, 'same', 10, launch=calls.append)
            self.assertEqual(calls, [True, False])
            self.assertIn('same', state.load('resume_prompts')['pending'])
            self.assertTrue(alert.called)

    def test_malformed_older_entry_keeps_clean_exit_uncertain(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'projects' / 'one'
            project.mkdir(parents=True)
            (project / 'same.jsonl').write_text('{broken\n' + json.dumps({'type': 'user', 'message': {'content': 'hello'}}))
            self.assertIsNone(receipt_in_history(root / 'projects', 'same', 10))
            (project / 'same.jsonl').write_text(json.dumps({'type': 'user', 'message': {'content': 17}}))
            self.assertIsNone(receipt_in_history(root / 'projects', 'same', 10))

    def test_records_from_before_the_switch_are_not_searched_for_the_recovery_message(self):
        """복구 지시는 전환 뒤에만 들어가므로 그 앞 기록은 읽지 않아, 오래된 깨진 줄이 있어도 지시가 없다고 확정한다."""
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / 'projects' / 'one'
            project.mkdir(parents=True)
            old = {'type': 'user', 'timestamp': '2033-05-18T03:31:40.000Z', 'message': {'content': 'hello'}}
            new = {'type': 'assistant', 'timestamp': '2033-05-18T03:35:00.000Z', 'message': {'content': []}}
            (project / 'same.jsonl').write_text('{broken\n' + json.dumps(old) + '\n' + json.dumps(new) + '\n')

            found = receipt_in_history(Path(directory) / 'projects', 'same', 2_000_000_000.0)

            self.assertIs(found, False)

    def test_equal_wall_times_preserve_distinct_recovery_generations(self):
        with tempfile.TemporaryDirectory() as directory:
            state = State(Path(directory) / 'state')
            for generation in (1, 2):
                state.save('session_refresh', {'since': 10, 'generation': generation})
                self.assertTrue(claim_continuation(state, 'one', 10, generation=generation))
                self.assertFalse(claim_continuation(state, 'one', 10, generation=generation))
            self.assertNotEqual(recovery_message('one', 10, 1), recovery_message('one', 10, 2))
            self.assertFalse(claim_continuation(state, 'one', 10, generation=1))

    def test_receipt_search_does_not_hold_the_shared_claim_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            def search(*args):
                with state.lock('resume-prompts'):
                    return False
            with patch('managed_session.receipt_in_history', side_effect=search):
                self.assertTrue(claim_continuation(state, 'one', 10, projects=root))
                finish_receipt(state, 'one', 10, root, clean_exit=True)

    def test_explicit_exec_failure_releases_reservation_before_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            state = State(Path(directory) / 'state')
            with self.assertRaises(FileNotFoundError):
                claim_continuation(state, 'same', 10, launch=Mock(side_effect=FileNotFoundError()))
            self.assertFalse(state.load('resume_prompts')['pending'])
            launch = Mock()
            claim_continuation(state, 'same', 10, launch=launch)
            launch.assert_called_once_with(True)

    def test_new_event_after_clock_rollback_can_receive_a_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            state = State(Path(directory) / 'state')
            state.save('session_refresh', {'since': 300})
            self.assertTrue(claim_continuation(state, 'same', 300))
            state.save('session_refresh', {'since': 110})
            self.assertTrue(claim_continuation(state, 'same', 110))
            self.assertFalse(claim_continuation(state, 'same', 300))

    def test_fresh_launch_ignores_an_existing_event_when_clock_catches_up(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            state.save('session_refresh', {'since': 200})
            child = Mock()
            with patch('managed_session.subprocess.Popen', return_value=child) as launch, \
                 patch('managed_session.wait_exit', side_effect=[None, 0]), \
                 patch('managed_session.time.time', side_effect=[100, 201]), \
                 patch('managed_session.switch_target') as target:
                self.assertEqual(run_session('fixture', [], [], state, CmuxTerminal(), root, .1), 0)
            target.assert_not_called()
            launch.assert_called_once()

    def test_cmux_handoff_waits_for_input_then_reopens_the_same_session_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            child, resumed = Mock(pid=4242), Mock(pid=4224)
            child.poll.return_value = None
            steps = iter(['draft', 'ready', 'exiting', 'exit'])
            clock = [0.0]
            def exit_code(process, timeout):
                if process is resumed:
                    return 0
                clock[0] += LIMIT_WAIT_STEP_SECONDS  # past the next readiness check
                step = next(steps)
                if step == 'draft':
                    state.save('session_refresh', {'since': 120})
                return 0 if step == 'exit' else None
            handoff = Handoff('test-session', root, True, 'previous', 120, True, child.pid, 100_000)
            (root / 'sessions').mkdir()
            (root / 'sessions' / f'{child.pid}.json').write_text(json.dumps({'pid': child.pid, 'sessionId': 'test-session'}))
            ui = handoff_ui()
            ui.ready.side_effect = [None, True]
            with patch.dict(os.environ, CMUX_SURFACE_ID='test-pane'), \
                 patch('managed_session.wait_exit', side_effect=exit_code), \
                 patch('managed_session.time.monotonic', lambda: clock[0]), \
                 patch('managed_session.subprocess.Popen', side_effect=[child, resumed]) as launch, \
                 patch('managed_session.switch_target', return_value=handoff), \
                 patch('managed_session.latest_message', return_value={'type': 'assistant', 'uuid': 'done',
                       'message': {'stop_reason': 'end_turn'}}), \
                 patch('managed_session.process_children', return_value={}), \
                 patch('managed_session.background_work', return_value=False), \
                 patch('managed_session.SelfRestart', return_value=ui), \
                 patch('managed_session.os.tcgetpgrp', return_value=os.getpgrp()), patch('managed_session.notice'):
                self.assertEqual(run_session(sys.executable, [], [], state, CmuxTerminal(), root, .1), 0)
            ui.type.assert_called_once_with('/exit')
            self.assertEqual(launch.call_args.args[0], [sys.executable, '--resume', 'test-session'])

    def test_the_handoff_takes_the_one_allowed_choice_then_waits_for_the_input_box(self):
        """관리 세션은 도우미가 맡지 않으므로, 전환 뒤 인계 확인이 도우미와 같은 규칙으로 한도 선택창에서 「Stop and wait」만 고른다. 고른 확인은 `/exit`를 넣지 않고 다음 확인에 넘긴다."""
        with tempfile.TemporaryDirectory() as directory:
            fixture = SessionFixture(directory)
            fixture.transcript(user_text('작업해 줘'), limit_error())
            runner = LimitMenuRunner(fixture, focus=1)
            helper = fixture.restart(runner)

            ready = helper.after_questions(helper.ready, QUESTIONS)()

            self.assertEqual((ready, runner.pressed, runner.chosen, runner.typed),
                             (None, ['up', 'enter'], [STOP_AND_WAIT], []))

    def test_a_handoff_question_without_the_allowed_choice_is_left_to_the_user(self):
        """인계 확인이 고를 선택지가 없는 창을 만나면 관리 실행기는 끝나지 않고, 그 뒤로는 창을 고르지 않은 채 입력창이 빌 때 `/exit`를 넣는다. 확인은 키를 막는 foreground 검사를 켠 채 한다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            child, resumed = Mock(pid=4242), Mock(pid=4224)
            child.poll.return_value = None
            steps = iter(['draft', 'ready', 'exiting', 'exit'])
            clock = [0.0]
            def exit_code(process, timeout):
                if process is resumed:
                    return 0
                clock[0] += LIMIT_WAIT_STEP_SECONDS  # past the next readiness check
                step = next(steps)
                if step == 'draft':
                    state.save('session_refresh', {'since': 120})
                return 0 if step == 'exit' else None
            handoff = Handoff('test-session', root, True, 'previous', 120, True, child.pid, 100_000)
            (root / 'sessions').mkdir()
            (root / 'sessions' / f'{child.pid}.json').write_text(json.dumps({'pid': child.pid, 'sessionId': 'test-session'}))
            asked = []
            def after_questions(check, kinds):
                asked.append(kinds)
                if len(asked) > 1:
                    return check
                def missing():
                    raise ChoiceMissing('limit_options')
                return missing
            ui = Mock()
            ui.after_questions.side_effect = after_questions
            ui.ready.return_value = True
            with patch.dict(os.environ, CMUX_SURFACE_ID='test-pane'), \
                 patch('managed_session.wait_exit', side_effect=exit_code), \
                 patch('managed_session.time.monotonic', lambda: clock[0]), \
                 patch('managed_session.subprocess.Popen', side_effect=[child, resumed]) as launch, \
                 patch('managed_session.switch_target', return_value=handoff), \
                 patch('managed_session.latest_message', return_value={'type': 'assistant', 'uuid': 'done',
                       'message': {'stop_reason': 'end_turn'}}), \
                 patch('managed_session.process_children', return_value={}), \
                 patch('managed_session.background_work', return_value=False), \
                 patch('managed_session.SelfRestart', return_value=ui), \
                 patch('managed_session.os.tcgetpgrp', return_value=os.getpgrp()), patch('managed_session.notice'):
                self.assertEqual(run_session(sys.executable, [], [], state, CmuxTerminal(), root, .1), 0)
            self.assertEqual((asked, ui.require_foreground), ([QUESTIONS, ()], True))
            ui.type.assert_called_once_with('/exit')
            self.assertEqual(launch.call_args.args[0], [sys.executable, '--resume', 'test-session'])

    def test_the_readiness_look_before_the_handoff_presses_no_key_on_a_question(self):
        """SelfRestart.ready() 자체는 계정 창이나 한도 선택창이 떠 있으면 화면을 읽고 준비되지 않은 것으로 볼 뿐 화살표도 Enter도 넣지 않는다. 창을 고르는 것은 인계 확인이 감싼 after_questions뿐이다."""
        for name, ask in (('owner', OwnerQuestionRunner), ('limit', LimitMenuRunner)):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                fixture = SessionFixture(directory)
                fixture.transcript(user_text('작업해 줘'), limit_error())
                runner = ask(fixture)
                reads = []
                helper = fixture.restart(lambda argv, **kwargs: reads.append(argv[1]) or runner(argv, **kwargs))

                ready = helper.ready()

                self.assertEqual((ready, runner.pressed, runner.typed), (None, [], []))
                self.assertIn('read-screen', reads)

    def test_an_agent_cut_off_with_an_earlier_process_does_not_make_the_handoff_continue(self):
        """전환 뒤 /exit로 넘긴 대화는 이번 프로세스 전에 끊긴 하위 에이전트 기록이 남아도 끝난 대화로 보고 이어하기 지시 없이 다시 연다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            agents = root / 'projects' / 'project' / 'test-session' / 'subagents'
            agents.mkdir(parents=True)
            (agents / 'agent-old.jsonl').write_text('{}')
            (agents / 'agent-old.meta.json').write_text(json.dumps({'finished': False}))
            three_days_ago = time.time() - 3 * 86400
            os.utime(agents / 'agent-old.jsonl', (three_days_ago, three_days_ago))
            child, resumed = Mock(pid=4242), Mock(pid=4224)
            child.poll.return_value = None
            steps = iter(['switch', 'exit'])

            def exit_code(process, timeout):
                if process is resumed or next(steps) == 'exit':
                    return 0
                state.save('session_refresh', {'since': 120})
                return None
            handoff = Handoff('test-session', root, False, 'previous', 120, False, child.pid, int(time.time() * 1000))
            (root / 'sessions').mkdir()
            (root / 'sessions' / f'{child.pid}.json').write_text(json.dumps({'pid': child.pid, 'sessionId': 'test-session'}))
            ui = handoff_ui()
            ui.ready.return_value = True
            with patch.dict(os.environ, CMUX_SURFACE_ID='test-pane'), \
                 patch('managed_session.wait_exit', side_effect=exit_code), \
                 patch('managed_session.subprocess.Popen', side_effect=[child, resumed]) as launch, \
                 patch('managed_session.switch_target', return_value=handoff), \
                 patch('managed_session.latest_message', return_value={'type': 'assistant', 'uuid': 'done',
                       'message': {'stop_reason': 'end_turn'}}), \
                 patch('managed_session.process_children', return_value={}), \
                 patch('managed_session.SelfRestart', return_value=ui), \
                 patch('managed_session.os.tcgetpgrp', return_value=os.getpgrp()), patch('managed_session.notice'):
                self.assertEqual(run_session(sys.executable, [], [], state, CmuxTerminal(), root, .1), 0)

            self.assertEqual(launch.call_args.args[0], [sys.executable, '--resume', 'test-session'])

    def test_waiting_for_claude_returns_its_exit_code_or_none_after_the_timeout(self):
        """Claude가 끝나면 기다리던 중에도 바로 종료 코드를 받고, 아직 돌면 기다린 시간 뒤 None을 받는다."""
        running = subprocess.Popen(['/bin/sleep', '30'])
        self.addCleanup(running.wait)
        self.addCleanup(running.kill)
        ending = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(.2); raise SystemExit(3)'])
        started = time.monotonic()

        codes = [wait_exit(running, .2), wait_exit(ending, 20), wait_exit(ending, 20)]

        self.assertEqual(codes, [None, 3, 3])
        self.assertLess(time.monotonic() - started, 10)

    def run_handoff(self, root, state, steps, binary='fixture', **patches):
        """run_session over a child that runs for len(steps) waits of 2 seconds on a fake clock, each wait
        first calling its step, then exits. Only an executable binary is reopened after a switch."""
        clock = [0.0]
        child = Mock(pid=4242)
        child.poll.return_value = None
        waits = iter(steps)

        def exit_code(process, timeout):
            clock[0] += 2
            step = next(waits, None)
            if step is None:
                return 0
            step()
            return None
        with patch.dict(os.environ, CMUX_SURFACE_ID='test-pane'), \
             patch('managed_session.wait_exit', side_effect=exit_code), \
             patch('managed_session.time.monotonic', lambda: clock[0]), \
             patch('managed_session.subprocess.Popen', return_value=child) as launch, \
             patch('managed_session.os.tcgetpgrp', return_value=os.getpgrp()), patch('managed_session.notice'), \
             patch.multiple('managed_session', process_children=Mock(return_value={}), **patches):
            run_session(binary, [], [], state, CmuxTerminal(), root, 2)
        self.launches = [call.args[0] for call in launch.call_args_list]
        return child

    def register(self, root, **fields):
        (root / 'sessions').mkdir(exist_ok=True)
        (root / 'sessions' / '4242.json').write_text(json.dumps({'pid': 4242, 'sessionId': 'test-session', **fields}))

    def test_an_unchanged_switch_record_is_not_read_again(self):
        """전환 기록 파일이 그대로면 2초마다 다시 열지 않고, 바뀌면 그때 다시 읽는다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            state.save('session_refresh', {'since': 100})
            switch = lambda: state.save('session_refresh', {'since': 150})
            with patch.object(state, 'load', wraps=state.load) as load:
                self.run_handoff(root, state, [Mock(), Mock(), switch, Mock(), Mock()])

            reads = [call for call in load.call_args_list if call.args == ('session_refresh',)]
            self.assertEqual(len(reads), 4)  # at launch, first look, after the switch, at exit

    def test_an_unchanged_registration_is_not_read_again(self):
        """12-01 재시작 검토 5: 관리 실행기가 전환이 없어도 2초마다 세션 등록 파일을 열어 파싱했다. 파일이 그대로면 다시 읽지 않는다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            self.register(root, status='idle')
            busy = lambda: self.register(root, status='busy', note='changed')
            with patch('managed_session.read_json', wraps=read_json) as reads:
                self.run_handoff(root, state, [Mock(), Mock(), busy, Mock(), Mock()])

            registrations = [call for call in reads.call_args_list if Path(call.args[0]).name == '4242.json']
            self.assertEqual(len(registrations), 3)  # first look, after the change, at exit

    def test_a_session_without_its_first_message_is_looked_up_again_only_when_its_registration_changes(self):
        """첫 메시지가 없어 인계 대상이 아닌 세션은 2초마다 대상을 다시 찾지 않고, 등록이 바뀌면 그때 다시 찾는다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            self.register(root, status='idle')
            switch = lambda: state.save('session_refresh', {'since': time.time()})
            first_message = lambda: self.register(root, status='busy')
            target = Mock(return_value=None)

            self.run_handoff(root, state, [switch, Mock(), Mock(), first_message, Mock(), Mock()], switch_target=target)

            self.assertEqual(target.call_count, 2)

    def test_a_failed_exit_send_is_tried_again(self):
        """/exit 전송이 cmux 오류로 끝나거나, 사용자가 친 글자가 섞여 프롬프트 훅이 막아 들어가지 않았으면(12-03 사용자 결정: 입력 경합 훅) 다음 확인에서 다시 보내 그 전환의 인계를 마친다."""
        for case, first in (('error', OSError('cmux accepted the paste without confirming submission')),
                            ('blocked', False)):
            with self.subTest(case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                state = State(root / 'state')
                self.register(root, status='idle')
                since = time.time()
                switch = lambda: state.save('session_refresh', {'since': since})
                ui = handoff_ui()
                ui.ready.return_value = {'pid': 4242}
                ui.type.side_effect = [first, True]
                handoff = Handoff('test-session', root, False, 'previous', since, False, 4242, 100_000)

                self.run_handoff(root, state, [switch, Mock(), Mock(), Mock()], sys.executable,
                                 switch_target=Mock(return_value=handoff), SelfRestart=Mock(return_value=ui))

                self.assertEqual([call.args for call in ui.type.call_args_list], [('/exit',), ('/exit',)])

    def test_a_switch_record_torn_before_the_exit_still_reopens_the_conversation(self):
        """전환을 알아챈 뒤 /exit 전에 전환 기록 파일이 깨져도 인계한 대화를 다시 연다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            self.register(root, status='idle')
            since = time.time()
            switch = lambda: state.save('session_refresh', {'since': since})
            tear = lambda: (state.root / 'session_refresh.json').write_text('')
            ui = handoff_ui()
            ui.ready.return_value = {'pid': 4242}
            ui.type.return_value = True
            handoff = Handoff('test-session', root, False, 'previous', since, False, 4242, 100_000)
            with patch('managed_session.latest_message', return_value=None):
                self.run_handoff(root, state, [switch, tear], sys.executable,
                                 switch_target=Mock(return_value=handoff), SelfRestart=Mock(return_value=ui))

            self.assertEqual(self.launches[-1], [sys.executable, '--resume', 'test-session'])

    def test_a_session_not_ready_for_the_handoff_is_checked_less_often(self):
        """인계 준비가 안 된 세션(초안, 백그라운드 작업)은 확인 간격을 3초에서 30초까지 늘린다."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            self.register(root, status='idle')
            since = time.time()
            switch = lambda: state.save('session_refresh', {'since': since})
            ui = handoff_ui()
            ui.ready.return_value = None
            handoff = Handoff('test-session', root, False, 'previous', since, False, 4242, 100_000)

            self.run_handoff(root, state, [switch] + [Mock()] * 59, sys.executable,
                             switch_target=Mock(return_value=handoff), SelfRestart=Mock(return_value=ui))

            self.assertEqual(ui.ready.call_count, 7)  # at 2, 6, 12, 24, 48, 78 and 108 seconds of 120

    def test_slow_explicit_shutdown_reports_the_owned_pid_and_does_not_start_a_second_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = State(root / 'state')
            hooks = {}
            def set_signal(sig, handler):
                previous = hooks.get(sig)
                hooks[sig] = handler
                return previous
            child = Mock(pid=4242)
            child.poll.return_value = None
            steps = iter(['signal', 'wait', 'exit'])
            def exit_code(process, timeout):
                step = next(steps)
                if step == 'signal':
                    hooks[signal.SIGTERM](signal.SIGTERM, None)
                return -signal.SIGTERM if step == 'exit' else None
            with patch('managed_session.subprocess.Popen', return_value=child) as launch, \
                 patch('managed_session.wait_exit', side_effect=exit_code), \
                 patch('managed_session.signal.signal', side_effect=set_signal), \
                 patch('managed_session.time.monotonic', side_effect=[0, 0, 11]), \
                 patch('managed_session.notice') as notice:
                self.assertEqual(run_session('fixture', [], [], state, CmuxTerminal(), root, .1), 143)
            child.send_signal.assert_called_once_with(signal.SIGTERM)
            self.assertIn('4242', notice.call_args.args[0])
            launch.assert_called_once()

    def test_read_only_errors_unfinished_tools_and_recent_completed_agents(self):
        sid = 'a828b6ac-3183-4bc2-a662-ab93319eb565'
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / 'sessions').mkdir()
            project = home / 'projects' / 'project'
            agents = project / sid / 'subagents'
            agents.mkdir(parents=True)
            registry = home / 'sessions/4242.json'
            registry.write_text(json.dumps({'sessionId': sid, 'pid': 4242, 'startedAt': 10000,
                                            'kind': 'interactive', 'status': 'idle', 'cwd': directory}))
            log = project / (sid + '.jsonl')
            end = {'type': 'assistant', 'message': {'stop_reason': 'end_turn', 'content': []}}
            (agents / 'finished.jsonl').write_text(json.dumps(end))
            (agents / 'finished.meta.json').write_text(json.dumps({'finished': True}))
            with patch('managed_session.process_children', return_value={}):
                for entry, need in [(end, False), (dict(end, isApiErrorMessage=True), True),
                                    ({'type': 'assistant', 'message': {'stop_reason':'tool_use'}}, True),
                                    ({'type': 'user', 'message': {'content':'unfinished'}}, True)]:
                    log.write_text(json.dumps(entry))
                    self.assertEqual(switch_target(4242, 9, 11, home)[2], need)
                self.assertIsNone(switch_target(4242, 10.1, 11, home))
                self.assertIsNotNone(switch_target(4242, 9, 8, home, advanced=True))
                with patch('managed_session.time.time', return_value=11):
                    for event in [11.001, float('inf'), float('nan'), True, '11', 9]:
                        self.assertIsNone(switch_target(4242, 9, event, home))
                    self.assertIsNotNone(switch_target(4242, 9, 11, home))
                log.write_text('{"type":"system"}')
                self.assertIsNone(switch_target(4242, 9, 11, home))

    def test_a_turn_ended_before_an_idle_compaction_or_a_local_command_needs_no_recovery(self):
        """12-01 재시작 검토 6: 쉬는 동안 자동 압축된 대화는 마지막 항목이 압축 요약(isMeta 없는 user)이고, 끝난 턴 뒤에 `/mcp` 같은 로컬 명령을 돌린 대화는 그 명령과 출력이 마지막 user 항목이라 인계 뒤 복구 지시를 받았다. 그 앞의 끝난 턴으로 판단한다."""
        sid = 'a828b6ac-3183-4bc2-a662-ab93319eb565'
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / 'sessions').mkdir()
            project = home / 'projects' / 'project'
            project.mkdir(parents=True)
            (home / 'sessions/4242.json').write_text(json.dumps({'sessionId': sid, 'pid': 4242, 'startedAt': 10000,
                                                                 'kind': 'interactive', 'status': 'idle', 'cwd': directory}))
            end = {'type': 'assistant', 'uuid': 'a0', 'message': {'stop_reason': 'end_turn', 'content': []}}
            boundary = {'type': 'system', 'subtype': 'compact_boundary', 'content': 'Conversation compacted'}
            summary = {'type': 'user', 'uuid': 'c0', 'isCompactSummary': True, 'isVisibleInTranscriptOnly': True,
                       'message': {'role': 'user', 'content': 'This session is being continued from a previous conversation.'}}
            command = {'type': 'user', 'uuid': 'm0', 'message': {
                'role': 'user', 'content': '<command-name>/mcp</command-name>\n<command-message>mcp</command-message>'}}
            output = {'type': 'user', 'uuid': 'm1', 'message': {
                'role': 'user', 'content': '<local-command-stdout>Authentication successful</local-command-stdout>'}}
            for after in ((boundary, summary), (command, output)):
                with self.subTest(after=after[-1]['uuid']):
                    (project / (sid + '.jsonl')).write_text(''.join(json.dumps(entry) + '\n' for entry in (end, *after)))

                    with patch('managed_session.process_children', return_value={}):
                        target = switch_target(4242, 9, 11, home)

                    self.assertFalse(target.unfinished)

    def test_only_unfinished_work_gets_the_recovery_prompt(self):
        """background는 전환 때와 종료 뒤 판정에서 background_work가 본 작업이다. 새 메시지 없이 사용자가 직접 /exit한
        대화는 전환 때 본 작업으로 복구 지시를 보낸다. 종료 뒤에는 거둔 Claude 프로세스의 작업을 프로세스로 볼 수 없고,
        그사이 온 작업 알림은 아직 답하지 않은 결과이기 때문이다."""
        cases = [('busy', None, (False, False), True), ('idle', None, (False, False), False),
                 ('busy', 'end_turn', (False, False), False), ('idle', 'tool_use', (False, False), True),
                 ('busy', 'end_turn', (True, True), True), ('idle', None, (True, False), True)]
        for status, final_reason, background, recovery in cases:
            with self.subTest(status=status, final_reason=final_reason, background=background), \
                    tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                state = State(root / 'state')
                home = root / 'config'
                (home / 'sessions').mkdir(parents=True)
                project = home / 'projects' / 'project'
                project.mkdir(parents=True)
                sid = 'a828b6ac-3183-4bc2-a662-ab93319eb565'
                (project / (sid + '.jsonl')).write_text(json.dumps({
                    'uuid': 'original', 'type': 'assistant', 'message': {'content': [], 'stop_reason': 'end_turn'},
                }) + '\n')
                # The native CLI keeps its input and chooses when to exit after the handoff notice.
                fixture = root / 'claude'
                fixture.write_text(f'''#!{sys.executable}
import json, os, pathlib, signal, sys, time
root = pathlib.Path({directory!r})
with (root / "calls").open("a") as out:
    out.write(json.dumps([sys.argv[1:], os.environ.get("CLAUDE_CODE_RESUME_INTERRUPTED_TURN")]) + "\\n")
if "--resume" in sys.argv:
    if "--" in sys.argv:
        with (root / "config/projects/project" / ({sid!r} + ".jsonl")).open("a") as transcript:
            transcript.write(json.dumps({{"type": "user", "message": {{"content": sys.argv[-1]}}}}) + "\\n")
    sys.exit(0)
def exit_on_switch(*_):
    if {final_reason!r}:
        with (root / "config/projects/project" / ({sid!r} + ".jsonl")).open("a") as transcript:
            transcript.write(json.dumps({{"uuid":"final", "type":"assistant",
                                         "message":{{"stop_reason":{final_reason!r}}}}}) + "\\n")
    sys.exit(0)
signal.signal(signal.SIGTERM, lambda *_: (root / 'unexpected-termination').touch())
session = {{"pid": os.getpid(), "kind": "interactive", "sessionId": {sid!r}, "status": {status!r},
           "startedAt": time.time()*1000, "cwd": {directory!r}}}
(root / "config/sessions" / (str(os.getpid()) + ".json")).write_text(json.dumps(session))
# 시험 틀이 바쁘면 전환까지 몇 초가 걸린다. 신호가 오면 바로 끝나므로 기한만 넉넉히 둔다.
for _ in range(3000):
    if (root / 'voluntary-exit').exists():
        exit_on_switch()
    time.sleep(.01)
sys.exit(77)
''')
                fixture.chmod(0o700)

                def switch():
                    for _ in range(2000):  # 세션 파일이 생기면 바로 끝난다. 기계가 바쁠 때를 위해 30초까지 기다린다.
                        if list((home / 'sessions').glob('*.json')):
                            state.save('session_refresh', {'since': time.time()})
                            return
                        time.sleep(.015)

                change = threading.Thread(target=switch)
                change.start()
                try:
                    def on_notice(message):
                        if '/exit' in message:
                            (root / 'voluntary-exit').touch()
                    with patch('managed_session.background_work', side_effect=background), \
                         patch('managed_session.process_children', return_value={}), \
                         patch('managed_session.notice', side_effect=on_notice):
                        rc = run_session(str(fixture), ['--effort', 'max', 'old task'],
                                         ['--effort', 'max'], state, CmuxTerminal(), home, interval=.03)
                finally:
                    change.join(30)
                self.assertEqual(rc, 0)
                self.assertFalse((root / 'unexpected-termination').exists())
                first, resumed = [json.loads(line) for line in (root / 'calls').read_text().splitlines()]
                self.assertEqual(first[0], ['--effort', 'max', 'old task'])
                self.assertEqual(resumed[0], ['--effort', 'max', '--resume', sid]
                                 + (['--', recovery_message(sid, state.load('session_refresh')['since'])] if recovery else []))
                self.assertEqual(resumed[1], '0')
                if recovery:
                    self.assertEqual(state.load('resume_prompts')['sessions'], [sid])
