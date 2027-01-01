import errno
import io
import itertools
from contextlib import ExitStack, contextmanager, nullcontext, suppress
import json
import os
from pathlib import Path
import socket
import select
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import background_sessions
import refresh
import refresh_hook
from refresh import SessionEnded, SessionUnavailable, session_key
from storage import State, SwitcherError

# Before setUp replaces it, so the once-a-minute rule itself can be tested.
START_WATCHER_IF_DUE = refresh_hook.start_watcher_if_due


# The last transcript entries Claude Code 2.1.330 writes for a limit stop and for a response that sleep cut.
LIMIT_STOP = {'type': 'assistant', 'isApiErrorMessage': True,
              'message': {'content': [{'type': 'text', 'text': "You've hit your 5-hour limit · resets 7:30pm"}]}}
SLEPT = {'type': 'assistant', 'isApiErrorMessage': True, 'error': 'server_error', 'apiError': 'computer_slept',
         'message': {'content': []}}


def restart_stub(needed=False):
    """A SelfRestart class whose restart check answers as given; an exception given for needed is raised
    as a slow ps raises it."""
    checks = Mock(needed=Mock(side_effect=[needed]))
    checks.pending.return_value = {}
    checks.receipt = 'handoff-test'
    return Mock(return_value=checks)


def turn_ended_with(entry):
    return patch.object(refresh_hook, 'last_message', return_value=entry)


class HookTests(unittest.TestCase):
    def test_a_cleanup_request_gets_the_reaped_helpers_without_stopping_the_watcher(self):
        """대시보드 개발환경 정리가 감시자 소켓에 붙으면 감시자가 끝난 도우미를 회수하고 그 pid를 한 줄로 돌려준다."""
        finished = Mock(pid=123)
        finished.poll.return_value = 1
        with tempfile.TemporaryDirectory(dir='/tmp') as directory, \
                refresh_hook.reap_listener(Path(directory)) as listener, \
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(Path(directory) / refresh_hook.REAP_SOCKET))

            running = refresh_hook.reap_helpers([finished], listener)

            with client.makefile('rb') as stream:
                self.assertEqual(json.loads(stream.readline()), [123])
        self.assertEqual(running, [])

    def test_a_cleanup_request_wakes_the_waiting_watcher(self):
        """감시자가 상태 폴더 변화를 기다리는 동안 정리 요청이 붙으면 1분 점검을 기다리지 않고 바로 깬다."""
        with tempfile.TemporaryDirectory(dir='/tmp') as directory, \
                refresh_hook.reap_listener(Path(directory)) as listener, \
                refresh_hook.folder_changes(Path(directory), listener) as wait, \
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(Path(directory) / refresh_hook.REAP_SOCKET))
            started = time.monotonic()

            events = wait(5)

        self.assertTrue(events)
        self.assertLess(time.monotonic() - started, 2)

    def test_without_the_cleanup_socket_the_watcher_still_reaps(self):
        """소켓을 만들거나 받지 못해도 감시자는 끝난 도우미를 회수하고 도는 도우미는 그대로 둔다."""
        finished, running = Mock(), Mock()
        finished.poll.return_value = 7
        running.poll.return_value = None
        listener = Mock()
        listener.accept.side_effect = OSError('socket unavailable')

        self.assertEqual(refresh_hook.reap_helpers([finished, running], listener), [running])
        running.terminate.assert_not_called()
        with patch('socket.socket', side_effect=OSError('socket unavailable')), \
                refresh_hook.reap_listener(Path('/unused')) as unavailable:
            self.assertIsNone(unavailable)

    def test_the_hook_loads_no_network_or_service_modules(self):
        """훅은 모든 세션의 매 턴 끝에 돌므로 HTTP·TLS 모듈과 서비스 코드, 저장과 키체인에서만 쓰는 모듈, OpenSSL을 싣는 hashlib, 인터페이스 선언에만 쓰는 typing을 불러오지 않는다."""
        unused = ('http.client', 'ssl', 'service', 'tempfile', 'ctypes', 'macos', '_hashlib', 'typing')
        script = f'import sys, refresh_hook; print(sorted(m for m in {unused!r} if m in sys.modules))'

        result = subprocess.run([sys.executable, '-B', '-c', script], capture_output=True, text=True,
                                cwd=Path(__file__).resolve().parents[1], check=True, timeout=30)

        self.assertEqual(result.stdout.strip(), '[]')

    def test_ended_session_is_a_successful_noop_for_the_stop_hook(self):
        """등록이 이미 사라진 세션은 Stop 훅 오류를 만들지 않는다."""
        with patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=SessionEnded())), \
                patch('subprocess.Popen') as popen:
            self.assertEqual(refresh_hook.hook(), 0)
        popen.assert_not_called()

    def test_finishing_helper_does_not_break_the_next_helpers_lock(self):
        """다음 도우미가 잠금을 얻은 직후 이전 도우미가 끝나도 세 번째 도우미는 진입하지 못한다."""
        original = State.lock
        holders = []

        @contextmanager
        def first_lock(state, name, **options):
            with original(state, name):
                yield
            if name == refresh_hook.helper_lock('--helper', 'fixture', 'surface'):
                second = original(state, name)
                second.__enter__()
                holders.append(second)

        try:
            with patch.object(State, 'lock', first_lock), patch.object(refresh_hook, 'SelfRestart') as restart:
                restart.return_value.run.return_value = 'restarted'
                refresh_hook.helper('fixture', 'surface')

            with self.assertRaises(SwitcherError):
                with original(State(self.state_dir), refresh_hook.helper_lock('--helper', 'fixture', 'surface')):
                    pass
        finally:
            for holder in holders:
                holder.__exit__(None, None, None)

    def setUp(self):
        stubs = [('hook_ancestors', [11]), ('switch_pending', 123), ('start_watcher_if_due', None), ('last_message', None)]
        for name, value in stubs:
            mocked = patch.object(refresh_hook, name, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name) / 'state'
        env = {'ACCOUNT_SWITCHER_STATE_DIR': str(self.state_dir), 'CMUX_SURFACE_ID': 'S-1'}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        stdin = patch('sys.stdin', io.StringIO(json.dumps({'session_id': 'abc-123'})))
        stdin.start()
        self.addCleanup(stdin.stop)

    def test_managed_marker_only_suppresses_its_own_session(self):
        for owner, calls in [('abc-123', 0), ('different-session', 1)]:
            with self.subTest(owner=owner), patch.dict(os.environ, MAC_SETUP_MANAGED_CLAUDE_PID='123'), \
                    patch.object(refresh_hook, 'read_json', return_value={'sessionId': owner}), \
                    patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=True)), \
                    patch('subprocess.Popen') as popen, \
                    patch('sys.stdin', io.StringIO('{"session_id":"abc-123"}')):
                refresh_hook.hook()
                self.assertEqual(popen.call_count, calls)

    def test_hook_starts_a_detached_helper_when_a_restart_is_needed(self):
        """전환 뒤 아직 재시작 안 한 세션이면 훅은 분리된 도우미를 띄우고 바로 끝낸다."""
        # given
        with patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=True)), \
                patch('subprocess.Popen') as popen:
            # when
            refresh_hook.hook()
        # then
        self.assertEqual(popen.call_args.args[0][-3:], ['--helper', 'abc-123', 'S-1'])

    def test_hook_starts_a_helper_for_a_limit_stop_before_the_switch(self):
        """한도에 멈춘 세션은 전환 판정(ps)을 거치지 않고 도우미를 띄워, 전환이 아직 없거나 ps가 느려도 도우미가 다음 전환을 기다리게 한다."""
        # given
        restart = restart_stub(needed=subprocess.TimeoutExpired('/bin/ps', 5))
        with patch.object(refresh_hook, 'SelfRestart', restart), turn_ended_with(LIMIT_STOP), \
                patch('subprocess.Popen') as popen:
            # when
            refresh_hook.hook()
        # then
        self.assertEqual(popen.call_args.args[0][-3:], ['--helper', 'abc-123', 'S-1'])

    def test_limit_stops_request_one_fresh_read_even_before_the_transcript_arrives(self):
        """여러 세션에서 동시에 한도에 걸리면 전환기에는 한 번만 지금 확인을 요청한다."""
        state = State(self.state_dir)
        with patch('refresh_hook.time.time', side_effect=lambda: now), patch('refresh_hook.launch'), \
                patch.object(refresh_hook, 'SelfRestart', restart_stub()):
            for now, error, expected in ((1000, 'server_error', None), (1001, 'rate_limit', 1001),
                                         (1002, 'rate_limit', 1001), (1061, 'rate_limit', 1061)):
                payload = {'session_id': f'abc-{now}', 'hook_event_name': 'StopFailure', 'error': error}
                if error == 'rate_limit':
                    refresh_hook.last_message.side_effect = FileNotFoundError
                refresh_hook.start_helpers(payload, state)
                self.assertEqual(state.load('usage_request').get('requested_at'), expected)

    def test_limit_in_transcript_wakes_usage_check_without_changing_a_halt_or_pin(self):
        """한도 오류는 조회만 요청하고 이미 정한 계정이나 키체인 보호 정지를 바꾸지 않는다."""
        state = State(self.state_dir)
        state.save('halt', {'reason': 'denied'})
        state.save('preference', {'preferred': 'work@example.com'})
        with turn_ended_with(LIMIT_STOP), patch('refresh_hook.launch'):
            refresh_hook.start_helpers({'session_id': 'abc-123'}, state)

        self.assertGreater(state.load('usage_request')['requested_at'], 0)
        self.assertEqual(state.halt(), {'reason': 'denied'})
        self.assertEqual(state.load('preference'), {'preferred': 'work@example.com'})

    def test_a_failed_read_request_does_not_prevent_the_limit_helper(self):
        """사용량 재조회 요청을 저장하지 못해도 기존 재시작 도우미가 전환을 기다린다."""
        state = State(self.state_dir)
        (state.root / 'usage_request.json').mkdir()
        with turn_ended_with(LIMIT_STOP), patch('refresh_hook.launch') as launch:
            refresh_hook.start_helpers({'session_id': 'abc-123'}, state)
        self.assertEqual(launch.call_args.args[0][0], '--helper')

    def test_hook_starts_a_resume_helper_for_a_turn_an_interruption_cut(self):
        """잠자기나 연결 끊김으로 끊긴 턴이면 이어하기 도우미를 띄우고, 전환 뒤 재시작도 필요하면 재시작 도우미도 띄운다."""
        resume, restart = ['--resume', 'abc-123', 'S-1'], ['--helper', 'abc-123', 'S-1']
        for needed, modes in ((False, [resume]), (True, [resume, restart])):
            stub = restart_stub(needed=needed)
            with self.subTest(needed=needed), patch.object(refresh_hook, 'SelfRestart', stub), turn_ended_with(SLEPT), \
                    patch('subprocess.Popen') as popen, \
                    patch('sys.stdin', io.StringIO('{"session_id":"abc-123"}')):
                refresh_hook.hook()
                self.assertEqual([call.args[0][-3:] for call in popen.call_args_list], modes)

    def test_a_turn_end_starts_no_restart_helper_while_one_holds_the_session(self):
        """도우미가 이미 이 세션을 맡고 있으면 턴 끝은 잠금에 막혀 끝날 재시작 도우미를 띄우지 않고, 이어하기 도우미는 띄운다."""
        state = State(self.state_dir)
        with state.lock(refresh_hook.helper_lock('--helper', 'abc-123', 'S-1')), \
                patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=True)), turn_ended_with(SLEPT), \
                patch('subprocess.Popen') as popen:
            refresh_hook.hook()

        self.assertEqual([call.args[0][-3:] for call in popen.call_args_list], [['--resume', 'abc-123', 'S-1']])

    def test_a_helper_that_parks_its_wait_logs_nothing_and_its_session_stays_held(self):
        """기다림을 감시에 맡긴 도우미는 결과를 남기지 않고 잠금을 놓는다. 맡긴 기록에는 기다리던 자리와 기한, 다시 띄울 모드와 문맥이 남고, 그 기록이 있는 동안 턴 끝과 1분 점검은 그 세션에 재시작 도우미를 새로 띄우지 않는다(12-01 P-010)."""
        state = State(self.state_dir)
        with patch.object(refresh_hook, 'SelfRestart') as restart, \
                patch.dict(os.environ, CLAUDE_SWITCHER_REGISTRY_PID='4242'):
            restart.return_value.run.side_effect = refresh.Parked('window', {'pending': {'since': 95}}, 1234.5)
            restart.return_value.last_session, restart.return_value.last_resumed = {'pid': 4242}, None
            restart.return_value.redraw_checked = 99
            refresh_hook.helper('abc-123', 'S-1')
        with patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=True)), patch('subprocess.Popen') as popen, \
                patch.object(refresh_hook, 'stuck_sessions', return_value=[('abc-123', 'S-1', 4242, '--switch-helper')]):
            refresh_hook.hook()
            refresh_hook.sweep(state)

        key = refresh_hook.helper_lock('--helper', 'abc-123', 'S-1')
        record = state.load_record(refresh.PARKED + key)
        self.assertEqual({name: record[name] for name in ('site', 'args', 'deadline', 'mode', 'session_id', 'pane',
                                                          'terminal', 'last_session')},
                         {'site': 'window', 'args': {'pending': {'since': 95}}, 'deadline': 1234.5, 'mode': '--helper',
                          'session_id': 'abc-123', 'pane': 'S-1', 'terminal': 'cmux', 'last_session': {'pid': 4242}})
        self.assertEqual(record['context']['CLAUDE_SWITCHER_REGISTRY_PID'], '4242')
        self.assertEqual(record['redraw_checked'], 99)
        self.assertFalse((self.state_dir / refresh_hook.LOG).exists())
        self.assertFalse(state.lock_held(key))
        popen.assert_not_called()

    def test_a_woken_helper_takes_up_the_parked_wait_and_a_newer_cut_looks_again_from_the_start(self):
        """감시가 깨운 도우미는 맡긴 기록(기다리던 자리와 기한, 세션 프로세스)을 받아 이어 간다. 새로 끊긴 턴에 훅이 띄운 이어하기 도우미는 맡긴 기다림을 받지 않고 처음부터 본다. 어느 쪽이든 기록은 지운다."""
        state = State(self.state_dir)
        for mode, environment, takes_up in (('--helper', {refresh_hook.WOKEN: '1'}, True), ('--resume', {}, False)):
            with self.subTest(mode=mode):
                key = refresh_hook.helper_lock(mode, 'abc-123', 'S-1')
                record = {'site': 'resume' if mode == '--resume' else 'window', 'args': {}, 'deadline': 1.0,
                          'at': time.time(), 'mode': mode, 'session_id': 'abc-123', 'pane': 'S-1', 'terminal': 'cmux',
                          'context': {}, 'last_session': {'pid': 7}, 'last_resumed': None}
                state.save(refresh.PARKED + key, record)
                with patch.object(refresh_hook, 'SelfRestart') as restart, patch.dict(os.environ, environment):
                    restart.return_value.run.return_value = 'restarted'
                    restart.return_value.resume.return_value = 'resumed'
                    refresh_hook.helper('abc-123', 'S-1', mode)

                taken = restart.return_value.parked == record and restart.return_value.last_session == {'pid': 7}
                self.assertEqual((taken, (state.root / f'{refresh.PARKED}{key}.json').exists()), (takes_up, False))

    def test_a_failed_turn_is_judged_before_its_error_is_written(self):
        """실패 훅이 오류 항목보다 먼저 와도, 한도 문장이면 재시작 도우미를, 다른 실패면 이어하기 도우미를 띄운다."""
        limit = "You've hit your 5-hour limit · resets 7:30pm (Asia/Seoul)"
        credits = "You're out of usage credits · resets 5pm"
        for message, error, modes in ((limit, 'server_error', ['--helper']), (credits, 'rate_limit', ['--helper']),
                                      ('API Error: Connection refused', 'server_error', ['--resume'])):
            payload = {'session_id': 'abc-123', 'hook_event_name': 'StopFailure',
                       'error': error, 'last_assistant_message': message}
            stdin = io.StringIO(json.dumps(payload))
            with self.subTest(modes=modes), patch.object(refresh_hook, 'SelfRestart', restart_stub()), \
                    patch('subprocess.Popen') as popen, patch('sys.stdin', stdin):
                refresh_hook.hook()
                self.assertEqual([call.args[0][-3] for call in popen.call_args_list], modes)

    def test_only_a_failure_a_resend_can_get_past_starts_the_resume_helper(self):
        """실패한 턴은 연결 끊김, 잠자기, 로그인 만료, 분류 안 된 오류일 때만 이어하기 도우미를 띄우고, 다시 보내도 같은 요청 오류에는 띄우지 않는다."""
        for error, modes in (('server_error', ['--resume']), ('authentication_failed', ['--resume']),
                             ('unknown', ['--resume']), (None, ['--resume']), ('invalid_request', []),
                             ('billing_error', []), ('max_output_tokens', [])):
            payload = {'session_id': 'abc-123', 'hook_event_name': 'StopFailure', 'error': error,
                       'last_assistant_message': 'API Error: 400 prompt is too long'}
            if error is None:
                del payload['error']
            with self.subTest(error=error), patch.object(refresh_hook, 'SelfRestart', restart_stub()), \
                    patch('subprocess.Popen') as popen, patch('sys.stdin', io.StringIO(json.dumps(payload))):
                refresh_hook.hook()

                self.assertEqual([call.args[0][-3] for call in popen.call_args_list], modes)

    def test_a_helper_started_without_a_transcript_path_finds_it_once(self):
        """sweep이 띄운 도우미는 대화 기록 경로를 받지 않아도 시작할 때 한 번 찾아 두고, 확인마다 projects 아래를 다시 찾지 않는다."""
        home = Path(self.tmp.name).resolve() / 'home'
        transcript = home / '.claude/projects/p/fixture.jsonl'
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({'type': 'assistant', 'message': {'stop_reason': 'end_turn'}}) + '\n')
        seen = []

        def run(restart):
            seen.append(restart.transcript)
            return 'no_switch'
        with patch('refresh_hook.Path.home', return_value=home), \
                patch.object(refresh.SelfRestart, 'run', autospec=True, side_effect=run):
            refresh_hook.helper('fixture', 'surface')

        self.assertEqual(seen, [transcript])

    def test_each_turn_end_keeps_the_background_work_claude_code_reported(self):
        """Stop 훅이 받은 background_tasks 수를 세션별로 남겨 도우미가 ps로 못 보는 작업도 알게 하고, 그것을 알리지 않는 StopFailure 뒤에는 모름으로 둔다."""
        state = State(self.state_dir)
        for payload, tasks in (({'hook_event_name': 'Stop', 'background_tasks': [{'type': 'mcp_task'}]}, 1),
                               ({'hook_event_name': 'StopFailure', 'error': 'server_error'}, None)):
            stdin = io.StringIO(json.dumps(dict(payload, session_id='abc-123')))
            with self.subTest(tasks=tasks), patch.object(refresh_hook, 'SelfRestart', restart_stub()), \
                    patch('subprocess.Popen'), patch('sys.stdin', stdin):
                refresh_hook.hook()

                self.assertEqual(state.load('tasks-' + session_key('abc-123'))['tasks'], tasks)

    def test_a_turn_end_writes_the_reported_work_only_when_it_changed(self):
        """12-01 재시작 검토 4: 턴 끝마다 작업 수 기록을 다시 써서 훅이 tempfile을 불러오고 fsync를 두 번 했다. 같은 프로세스에서 값이 그대로면 쓰지 않고, 값이 바뀌었거나 프로세스가 다시 떴으면 쓴다."""
        state = State(self.state_dir)
        turns = (([], 100.0, 50_000), ([], 200.0, 50_000), ([{'type': 'mcp_task'}], 300.0, 50_000),
                 ([{'type': 'mcp_task'}], 400.0, 350_000), ([{'type': 'mcp_task'}], 500.0, None))
        with patch.object(state, 'save', wraps=state.save) as save:
            for tasks, now, started_at in turns:
                refresh.note_turn_end(state, 'abc-123', {'background_tasks': tasks}, now, started_at)

        self.assertEqual([call.args[1] for call in save.call_args_list],
                         [{'at': 100.0, 'tasks': 0}, {'at': 300.0, 'tasks': 1}, {'at': 400.0, 'tasks': 1},
                          {'at': 500.0, 'tasks': 1}])  # a process the hook could not find always writes

    def test_a_turn_the_keychain_or_the_session_owner_kept_from_sending_starts_the_resume_helper(self):
        """12-01 재시작 검토 7: 2.1.333은 갱신한 로그인을 키체인이 저장하지 못한 턴을 error invalid_request로 끝내, 훅이 이어하기 도우미를 띄우지 않았다(1분 점검이 대신 잡아 늦어짐). 2.1.340이 세션을 시작한 계정과 로그인이 달라 보내지 않은 턴도 같은 error다. 그 문구면 띄우고, 다른 invalid_request에는 띄우지 않는다."""
        unsaved = ("Could not refresh your login: can't save to the Keychain · If locked, run security "
                   'unlock-keychain · In a sandbox, run claude outside it · Otherwise, retry, then /login')
        owner = ('This session belongs to another account, so nothing was sent. Send a message to choose which '
                 'account to use.')
        for message, modes in ((unsaved, ['--resume']), (owner, ['--resume']), ('API Error: 400 prompt is too long', [])):
            payload = {'session_id': 'abc-123', 'hook_event_name': 'StopFailure', 'error': 'invalid_request',
                       'last_assistant_message': message}
            with self.subTest(modes=modes), patch.object(refresh_hook, 'SelfRestart', restart_stub()), \
                    patch('subprocess.Popen') as popen, patch('sys.stdin', io.StringIO(json.dumps(payload))):
                refresh_hook.hook()

                self.assertEqual([call.args[0][-3] for call in popen.call_args_list], modes)

    def test_resume_helper_acquires_without_waiting_and_logs_result(self):
        """이어하기 도우미는 세션 잠금을 비차단으로 얻어 처리 결과를 기록한다."""
        with patch.object(refresh_hook, 'SelfRestart') as restart, \
                patch.object(State, 'lock', wraps=State(self.state_dir).lock) as lock:
            restart.return_value.receipt = 'handoff-0123'
            restart.return_value.resume.return_value = 'resumed'
            refresh_hook.helper('fixture', 'surface', '--resume')
        lock.assert_any_call(refresh_hook.helper_lock('--resume', 'fixture', 'surface'))
        restart.return_value.run.assert_not_called()
        log = (self.state_dir / refresh_hook.LOG).read_text()
        self.assertEqual(json.loads(log)['outcome'], 'resumed')

    def test_a_background_session_starts_nothing_in_the_terminal_it_inherited(self):
        for payload, asked in (({'hook_event_name': 'Stop'}, False),
                               ({'hook_event_name': 'StopFailure', 'error': 'rate_limit'}, True),
                               ({'hook_event_name': 'StopFailure', 'error': 'server_error'}, False)):
            state = State(self.state_dir)
            state.save('usage_request', {})
            registered = {'pid': os.getppid(), 'sessionId': 'abc-123', 'kind': 'bg', 'startedAt': 1}
            with self.subTest(payload=payload), patch.object(refresh_hook, 'read_json', return_value=registered), \
                    patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=True)), \
                    patch.object(refresh_hook, 'start_watcher_if_due') as watcher, patch('subprocess.Popen') as popen, \
                    patch('sys.stdin', io.StringIO(json.dumps(dict(payload, session_id='abc-123')))):
                refresh_hook.hook()

                popen.assert_not_called()
                watcher.assert_not_called()
                self.assertEqual(bool(state.load('usage_request')), asked)

    def test_the_sweep_starts_a_background_helper_only_for_a_session_none_holds(self):
        state = State(self.state_dir)
        state.save('config', {'claude_executable': '/bin/claude'})
        with patch('background_sessions.BackgroundSessions.due', return_value=['held', 'free']), \
                patch('subprocess.Popen') as popen, state.lock(background_sessions.record_name('held')):
            refresh_hook.sweep_background(state)

        self.assertEqual([call.args[0][-2:] for call in popen.call_args_list], [['--background', 'free']])
        self.assertEqual(popen.call_args.kwargs['env']['ACCOUNT_SWITCHER_STATE_DIR'], str(state.root))

    def test_a_background_helper_logs_the_outcome_and_a_failed_command(self):
        State(self.state_dir).save('config', {'claude_executable': '/bin/claude'})
        for result, logged in (({'return_value': 'background_continued'}, 'background_continued'),
                               ({'side_effect': subprocess.TimeoutExpired('claude', 60)},
                                'background_error:TimeoutExpired')):
            with self.subTest(logged=logged), \
                    patch('background_sessions.BackgroundSessions.carry_on', **result):
                refresh_hook.background_helper('fixture')

                log = (self.state_dir / refresh_hook.LOG).read_text().splitlines()
                self.assertEqual(json.loads(log[-1])['outcome'], logged)

    def test_a_tab_that_cannot_be_reattached_keeps_the_outcome_of_the_session(self):
        State(self.state_dir).save('config', {'claude_executable': '/bin/claude'})
        with patch('background_sessions.BackgroundSessions.carry_on', return_value='background_resumed'), \
                patch('background_sessions.BackgroundSessions.reattach', side_effect=OSError):
            refresh_hook.background_helper('fixture')

        log = (self.state_dir / refresh_hook.LOG).read_text().splitlines()
        self.assertEqual([json.loads(line)['outcome'] for line in log[-2:]],
                         ['background_resumed', 'background_error:OSError'])

    def test_sweep_starts_a_helper_only_for_a_stopped_session_no_helper_holds(self):
        """멈춘 세션마다 도우미를 띄우되, 이미 그 세션을 맡은 도우미가 있으면 띄우지 않는다."""
        state = State(self.state_dir)
        stuck = [('fixture', 'S-9', 4242, '--helper')]
        with patch.object(refresh_hook, 'stuck_sessions', return_value=stuck), \
                patch('subprocess.Popen') as popen:
            refresh_hook.sweep(state)
            with state.lock(refresh_hook.helper_lock('--helper', 'fixture', 'S-9')):
                refresh_hook.sweep(state)
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(popen.call_args.args[0][-3:], ['--helper', 'fixture', 'S-9'])
        environment = popen.call_args.kwargs['env']
        self.assertEqual((environment['CLAUDE_SWITCHER_REGISTRY_PID'],
                          environment['ACCOUNT_SWITCHER_STATE_DIR']), ('4242', str(state.root)))

    def test_the_sweep_starts_no_switch_helper_for_a_session_a_helper_holds(self):
        """1분 점검이 남은 인계로 찾아 전환 도우미를 띄울 세션도, 턴 끝 도우미가 그 세션을 맡아 잠금을 쥐고 있으면 띄우지 않는다."""
        state = State(self.state_dir)
        stuck = [('fixture', 'S-9', 4242, '--switch-helper')]
        held = refresh_hook.helper_lock('--helper', 'fixture', 'S-9')
        with patch.object(refresh_hook, 'stuck_sessions', return_value=stuck), \
                patch('subprocess.Popen') as popen, state.lock(held):
            refresh_hook.sweep(state)

        popen.assert_not_called()

    def test_a_switch_starts_its_helpers_one_after_another(self):
        """전환 분배는 세션마다 도우미를 한꺼번에 띄우지 않고 DISPATCH_GAP_SECONDS 간격으로 차례로 띄운다."""
        stuck = [(f'session-{n}', f'S-{n}', 4240 + n, '--switch-helper') for n in range(3)]
        steps = Mock()
        with patch.object(refresh_hook, 'stuck_sessions', return_value=stuck), \
                patch('subprocess.Popen', steps.launch), patch.object(refresh_hook.time, 'sleep', steps.sleep):
            refresh_hook.sweep(State(self.state_dir), switched_at=95)

        self.assertEqual([name for name, *_ in steps.mock_calls], ['launch', 'sleep', 'launch', 'sleep', 'launch'])
        self.assertEqual(steps.sleep.call_args.args, (refresh_hook.DISPATCH_GAP_SECONDS,))

    def test_only_a_new_committed_switch_dispatches_sessions_once(self):
        state = State(self.state_dir)
        with patch.object(refresh_hook.time, 'time', return_value=100), patch.object(refresh_hook, 'sweep') as scan:
            state.save('session_refresh', {'since': 50})
            refresh_hook.dispatch_switch(state)
            scan.assert_not_called()
            state.save('session_refresh', {'since': 95, 'notify_sessions': True})
            refresh_hook.dispatch_switch(state)
            refresh_hook.dispatch_switch(state)
            scan.assert_called_once_with(state, switched_at=95)

    def test_a_torn_or_odd_sweep_record_still_starts_the_watcher(self):
        """sweep.json이 비거나 잘렸거나 at이 숫자가 아니거나 미래면 기한이 지난 것으로 보고 감시를 띄운 뒤 기록을 고쳐 쓴다."""
        state = State(self.state_dir)
        for raw in ('', '{"at": 17', '{"at": "x"}', json.dumps({'at': time.time() + 3600})):
            with self.subTest(raw=raw), patch('subprocess.Popen') as popen:
                (state.root / 'sweep.json').write_text(raw)

                START_WATCHER_IF_DUE(state)

                self.assertEqual(popen.call_args.args[0][2:], ['--sweep'])
                self.assertLessEqual(state.load('sweep')['at'], time.time())

    def test_a_watcher_start_failure_does_not_stop_the_helpers(self):
        """감시를 띄우다 실패해도 그 턴 끝의 재시작 도우미는 띄우고, 실패는 기록에 남긴다."""
        with patch.object(refresh_hook, 'start_watcher_if_due', side_effect=OSError('fork failed')), \
                patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=True)), \
                patch('subprocess.Popen') as popen:
            refresh_hook.hook()

        self.assertEqual(popen.call_args.args[0][-3:], ['--helper', 'abc-123', 'S-1'])
        log = (self.state_dir / refresh_hook.LOG).read_text()
        self.assertEqual(json.loads(log)['outcome'], 'hook_error:OSError')

    def test_a_torn_scan_record_does_not_stop_dispatching_a_switch(self):
        """session_scan.json이 비어도 새 전환을 분배하고, 분배한 전환을 기록해 다시 분배하지 않는다."""
        state = State(self.state_dir)
        state.save('session_refresh', {'since': 95, 'notify_sessions': True})
        (state.root / 'session_scan.json').write_text('')
        with patch.object(refresh_hook.time, 'time', return_value=100), \
                patch.object(refresh_hook, 'sweep', return_value=[]) as scan:
            refresh_hook.dispatch_switch(state)
            refresh_hook.dispatch_switch(state)

        scan.assert_called_once_with(state, switched_at=95)
        self.assertEqual(state.load('session_scan'), {'since': 95})

    def test_failed_spawn_does_not_consume_sweep_interval(self):
        state = State(self.state_dir)
        with patch('subprocess.Popen', side_effect=[OSError('temporarily unavailable'), Mock()]) as spawn:
            with self.assertRaises(OSError):
                START_WATCHER_IF_DUE(state)
            self.assertFalse(state.load('sweep'))
            START_WATCHER_IF_DUE(state)
            self.assertEqual(spawn.call_count, 2)
            self.assertTrue(state.load('sweep'))

    def test_repeated_failure_signals_one_owner_and_returns_immediately(self):
        calls = []
        def retry():
            calls.append(True)
            if len(calls) == 1:
                for _ in range(3):
                    refresh_hook.helper('fixture', 'surface', '--resume')
            return 'resumed'
        with patch.object(refresh_hook, 'SelfRestart') as worker:
            worker.return_value.resume.side_effect = retry
            refresh_hook.helper('fixture', 'surface', '--resume')
        self.assertEqual(len(calls), 2)
        self.assertFalse(list(self.state_dir.glob('*-pending.json')))

    def test_cleanup_preserves_live_sessions_and_active_helpers(self):
        state = State(self.state_dir)
        registry = state.root / 'sessions'
        registry.mkdir()
        (registry / '1.json').write_text(json.dumps({'sessionId': 'live', 'pid': 1}))
        keys = [c * 32 for c in 'abc']
        paths = [state.root / ('handoff-' + key + '.json') for key in keys]
        for path, sid in zip(paths, ('live', 'gone', 'working')):
            path.write_text(json.dumps({'session_id': sid}))
            os.utime(path, (1, 1))
        with state.lock('restart-' + keys[2]):
            state.prune_handoffs(registry)
        self.assertEqual([path.exists() for path in paths], [True, False, True])

    def test_cleanup_makes_and_removes_no_file_for_the_old_receipt_of_a_live_session(self):
        """7일 넘은 인계 영수증이라도 그 세션이 아직 등록돼 있으면, 정리는 도우미 잠금을 잡지 않고 넘어가 상태 폴더에 파일을 만들거나 지우지 않는다. 감시와 서비스는 이 폴더가 바뀌면 깨므로, 전에는 1분 점검마다, 분배가 계속 실패하는 동안은 라운드마다 둘을 깨웠다(12-07 3회차 리뷰 W6)."""
        state = State(self.state_dir)
        registry = state.root / 'sessions'
        registry.mkdir()
        (registry / '1.json').write_text(json.dumps({'sessionId': 'live', 'pid': 1}))
        receipt = state.root / ('handoff-' + 'a' * 32 + '.json')
        receipt.write_text(json.dumps({'session_id': 'live'}))
        os.utime(receipt, (1, 1))

        with refresh_hook.folder_changes(state.root) as changed:
            state.prune_handoffs(registry)
            touched = changed(0)

        self.assertEqual((touched, receipt.exists()), ([], True))

    def test_log_rotation_retains_one_previous_file(self):
        state = State(self.state_dir)
        with patch.object(refresh_hook, 'RESTART_LOG_BYTES', 1):
            for value in ('first', 'second', 'third'):
                refresh_hook.record_outcome(state, 'fixture', value)
        self.assertEqual(json.loads((state.root / refresh_hook.LOG).read_text())['outcome'], 'third')
        self.assertEqual(json.loads((state.root / (refresh_hook.LOG + '.1')).read_text())['outcome'], 'second')

    def test_turn_ends_start_a_watcher_at_most_once_a_minute(self):
        """감시 프로세스가 없으면 어느 세션이든 턴이 끝날 때 감시를 띄우되 1분에 한 번만 띄운다."""
        state = State(self.state_dir)
        with patch('subprocess.Popen') as popen, \
                patch.object(refresh_hook.time, 'time', side_effect=[100, 130, 161]):
            for _ in range(3):
                START_WATCHER_IF_DUE(state)
        self.assertEqual([call.args[0][2:] for call in popen.call_args_list],
                         [['--sweep'], ['--sweep']])

    def test_an_unknown_terminal_setting_is_logged_and_starts_nothing(self):
        """설정의 터미널 이름이 repo에 없으면 훅은 아무것도 띄우지 않고 재시작 기록에 설정 오류를 남긴다."""
        # given
        State(self.state_dir).save('config', {'terminal': 'tmux'})
        with patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=True)), \
                patch('subprocess.Popen') as popen:
            # when
            result = refresh_hook.hook()
        # then
        popen.assert_not_called()
        log = (self.state_dir / refresh_hook.LOG).read_text()
        self.assertEqual((result, json.loads(log)['outcome']), (0, 'config_error:terminal'))

    def test_an_unreadable_settings_file_is_not_logged_as_a_terminal_error(self):
        """설정 파일을 못 읽으면 다른 훅 오류처럼 예외 이름을 남기고, 터미널 이름 오류로 기록하지 않는다."""
        state = State(self.state_dir)
        (state.root / 'config.json').write_text('{"terminal": ')
        with patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=True)), \
                patch('subprocess.Popen') as popen:
            result = refresh_hook.hook()

        popen.assert_not_called()
        log = (state.root / refresh_hook.LOG).read_text()
        self.assertEqual((result, json.loads(log)['outcome']), (0, 'hook_error:UnreadableStateFile'))

    def test_a_turn_end_after_a_switch_reads_its_own_registration_without_listing_processes(self):
        """전환 뒤 8시간 동안의 턴 끝은 ps -ax 없이 훅을 띄운 프로세스의 등록 하나로 재시작 여부를 정한다."""
        home = Path(self.tmp.name) / 'home'
        (home / '.claude/sessions').mkdir(parents=True)
        parent = os.getppid()
        started = subprocess.run(['/bin/ps', '-o', 'lstart=', '-p', str(parent)], capture_output=True, text=True,
                                 check=True, env={'LC_ALL': 'C', 'TZ': 'UTC'}).stdout.strip()
        since = time.time() - 60
        State(self.state_dir).save('session_refresh', {'since': since, 'generation': 1, 'notify_sessions': True})
        for started_at, launched in ((since - 600, [['--helper', 'abc-123', 'S-1']]), (since + 10, [])):
            (home / '.claude/sessions' / f'{parent}.json').write_text(json.dumps({
                'pid': parent, 'sessionId': 'abc-123', 'kind': 'interactive', 'procStart': started,
                'startedAt': int(started_at * 1000)}))
            with self.subTest(started_at=started_at), patch.object(refresh_hook, 'hook_ancestors') as ancestors, \
                    patch('refresh_hook.Path.home', return_value=home), patch.object(refresh_hook, 'launch') as start, \
                    patch('sys.stdin', io.StringIO('{"session_id":"abc-123"}')):
                refresh_hook.hook()

                ancestors.assert_not_called()
                self.assertEqual([call.args[0] for call in start.call_args_list], launched)
                if launched:
                    self.assertEqual(start.call_args.args[1]['CLAUDE_SWITCHER_REGISTRY_PID'], str(parent))

    def test_a_turn_end_reads_the_transcript_once(self):
        """턴 끝 훅은 한도 멈춤과 끊김을 대화 기록 끝을 한 번 거꾸로 읽어 함께 판단한다."""
        home = Path(self.tmp.name).resolve() / 'home'
        transcript = home / '.claude/projects/p/abc-123.jsonl'
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({'type': 'assistant', 'message': {'stop_reason': 'end_turn'}}) + '\n')
        payload = {'session_id': 'abc-123', 'hook_event_name': 'Stop', 'transcript_path': str(transcript)}
        with patch.object(refresh_hook, 'last_message', refresh.last_message), \
                patch.object(refresh, 'transcript_lines', wraps=refresh.transcript_lines) as reads, \
                patch('refresh_hook.Path.home', return_value=home), patch('sys.stdin', io.StringIO(json.dumps(payload))), \
                patch.object(refresh_hook, 'SelfRestart', restart_stub()), patch('subprocess.Popen'):
            refresh_hook.hook()

        self.assertEqual(reads.call_count, 1)

    def test_torn_switch_records_do_not_stop_resuming_an_interrupted_turn(self):
        """전환 기록이나 이 세션의 영수증이 비거나 잘려도 잠자기로 끊긴 턴의 이어하기 도우미는 띄운다."""
        home = Path(self.tmp.name) / 'home'
        (home / '.claude/projects/p').mkdir(parents=True)
        (home / '.claude/sessions').mkdir(parents=True)
        transcript = home / '.claude/projects/p/abc-123.jsonl'
        transcript.write_text(json.dumps({'type': 'assistant', 'isApiErrorMessage': True, 'error': 'server_error',
                                          'apiError': 'computer_slept', 'message': {'content': []}}) + '\n')
        parent = os.getppid()
        started = subprocess.run(['/bin/ps', '-o', 'lstart=', '-p', str(parent)], capture_output=True, text=True,
                                 check=True, env={'LC_ALL': 'C', 'TZ': 'UTC'}).stdout.strip()
        (home / '.claude/sessions' / f'{parent}.json').write_text(json.dumps({
            'pid': parent, 'sessionId': 'abc-123', 'kind': 'interactive', 'procStart': started,
            'startedAt': int(time.time() * 1000)}))
        state = State(self.state_dir)
        receipt = state.root / (refresh.receipt_name('abc-123', 'S-1') + '.json')
        switch = json.dumps({'since': time.time() - 60, 'generation': 1, 'notify_sessions': True})
        for switch_record, receipt_record in (('', '{}'), (switch, '{')):
            (state.root / 'session_refresh.json').write_text(switch_record)
            receipt.write_text(receipt_record)
            payload = {'session_id': 'abc-123', 'transcript_path': str(transcript)}
            with self.subTest(switch_record=switch_record, receipt_record=receipt_record), \
                    patch.object(refresh_hook, 'switch_pending', refresh.switch_pending), \
                    patch.object(refresh_hook, 'last_message', refresh.last_message), \
                    patch('refresh_hook.Path.home', return_value=home), patch.object(refresh_hook, 'launch') as start, \
                    patch('sys.stdin', io.StringIO(json.dumps(payload))):
                refresh_hook.hook()

                self.assertEqual([call.args[0] for call in start.call_args_list], [['--resume', 'abc-123', 'S-1']])

    def test_an_unavailable_registration_starts_no_helper_and_is_logged(self):
        """훅이 등록에서 자기 세션을 확인하지 못하면 15초 뒤 session_ended로 끝날 도우미를 띄우지 않고 이유를 남긴다."""
        unavailable = SessionUnavailable('Waiting for the source process registration')
        with patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=unavailable)), turn_ended_with(SLEPT), \
                patch('subprocess.Popen') as popen:
            refresh_hook.hook()

        popen.assert_not_called()
        log = (self.state_dir / refresh_hook.LOG).read_text()
        self.assertEqual(json.loads(log)['outcome'], 'hook_unavailable:Waiting for the source process registration')

    def test_a_failed_process_list_still_starts_the_resume_helper(self):
        """ps -ax가 실패해도 끊긴 턴의 이어하기 도우미는 프로세스 줄 없이 띄우고, 실패를 남긴다."""
        with patch.object(refresh_hook, 'hook_ancestors', side_effect=subprocess.TimeoutExpired('/bin/ps', 3)), \
                patch.object(refresh_hook, 'SelfRestart', restart_stub()), turn_ended_with(SLEPT), \
                patch('subprocess.Popen') as popen:
            refresh_hook.hook()

        self.assertEqual([call.args[0][-3] for call in popen.call_args_list], ['--resume'])
        self.assertNotIn('CLAUDE_SWITCHER_ANCESTORS', popen.call_args.kwargs['env'])
        log = (self.state_dir / refresh_hook.LOG).read_text()
        self.assertEqual(json.loads(log)['outcome'], 'hook_error:TimeoutExpired')

    def test_a_hook_error_is_logged_by_its_name(self):
        """훅이 상태 파일을 못 읽는 등 다른 이유로 도우미를 못 띄우면 그 예외 이름을 남기고 턴은 그대로 끝낸다."""
        stub = restart_stub(needed=True)
        stub.return_value.pending.side_effect = OSError('Resource temporarily unavailable')
        with patch.object(refresh_hook, 'SelfRestart', stub), patch('subprocess.Popen') as popen:
            result = refresh_hook.hook()

        popen.assert_not_called()
        log = (self.state_dir / refresh_hook.LOG).read_text()
        self.assertEqual((result, json.loads(log)['outcome']), (0, 'hook_error:OSError'))

    def test_the_helper_gets_the_terminal_the_hook_chose(self):
        """훅이 고른 터미널 이름을 도우미에 넘겨, 그 사이 설정이 바뀌어도 둘이 같은 터미널을 쓴다."""
        # given
        State(self.state_dir).save('config', {'terminal': 'cmux'})
        with patch.object(refresh_hook, 'SelfRestart', restart_stub(needed=True)), \
                patch('subprocess.Popen') as popen:
            # when
            refresh_hook.hook()
        # then
        self.assertEqual(popen.call_args.kwargs['env']['CLAUDE_SWITCHER_TERMINAL'], 'cmux')

    def test_hook_does_nothing_without_a_restart_or_a_limit_stop(self):
        """재시작 대상도 아니고 한도에 멈추지도 않았으면 도우미를 띄우지 않고 바로 끝낸다."""
        # given
        with patch.object(refresh_hook, 'SelfRestart', restart_stub()), \
                patch('subprocess.Popen') as popen:
            # when
            refresh_hook.hook()
        # then
        popen.assert_not_called()


class WatcherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = State(Path(tmp.name) / 'state')
        self.clock = 0.0
        monotonic = patch.object(refresh_hook.time, 'monotonic', lambda: self.clock)
        monotonic.start()
        self.addCleanup(monotonic.stop)
        # The sessions of this Mac are not the tests' to type into.
        questions = patch.object(refresh_hook, 'close_unattended_exit_questions', return_value=[])
        self.closes = questions.start()
        self.addCleanup(questions.stop)

    def watch(self, wakes, *, on_wake=None):
        """watch_switches on a fake clock for the given number of waits, each running out its timeout;
        another process claims the watch at the last one. Returns the timeouts."""
        waits = []

        def wait(timeout):
            self.clock += timeout
            if on_wake:
                on_wake()
            waits.append(timeout)
            if len(waits) == wakes:
                self.state.save(refresh_hook.WATCH, {'pid': os.getpid() + 1})
        with patch.object(refresh_hook, 'folder_changes', lambda folder, listener=None: nullcontext(wait)):
            refresh_hook.watch_switches(self.state)
        return waits

    def hold_watch(self, record):
        """A running watcher: its lock and the record it wrote."""
        if record is not None:
            self.state.save(refresh_hook.WATCH, record)
        watch = self.state.lock('switch-watch')
        watch.__enter__()
        self.addCleanup(watch.__exit__, None, None, None)

    def test_the_watcher_starts_helpers_for_stopped_sessions_every_minute(self):
        """모든 세션이 쉬어 턴 끝이 없어도 감시 프로세스가 1분마다 멈춘 세션을 찾아 도우미를 띄운다."""
        stuck = [('fixture', 'S-9', 4242, '--resume')]
        with patch.object(refresh_hook, 'stuck_sessions', return_value=stuck), \
                patch('subprocess.Popen') as popen:
            self.watch(3)

        self.assertEqual([call.args[0][-3:] for call in popen.call_args_list],
                         [['--resume', 'fixture', 'S-9']] * 3)
        self.assertEqual(self.clock, 3 * refresh_hook.SWEEP_SECONDS)

    def test_a_watcher_lets_go_once_a_newer_one_claims_the_watch(self):
        """새 감시 프로세스가 자리를 청하면 지금 감시 프로세스는 감시를 놓고 끝난다."""
        with patch.object(refresh_hook, 'stuck_sessions', return_value=[]):
            self.watch(1)

        with self.state.lock('switch-watch'):
            pass

    def test_a_turn_end_replaces_a_watcher_that_is_old_or_runs_older_code(self):
        """턴 끝은 감시 프로세스가 없거나, 1시간 넘게 돌았거나, 그 뒤 코드가 바뀌었을 때만 새 감시를 띄운다."""
        now = time.time()
        fresh = {'pid': 1, 'started': now - 60, 'code': refresh_hook.code_version()}
        cases = [(fresh, 0), (dict(fresh, started=now - refresh_hook.WATCH_REPLACE_SECONDS - 1), 1),
                 (dict(fresh, code=0), 1), (None, 1)]
        for record, launched in cases:
            with self.subTest(record=record), patch('subprocess.Popen') as popen:
                (self.state.root / 'sweep.json').unlink(missing_ok=True)
                (self.state.root / (refresh_hook.WATCH + '.json')).unlink(missing_ok=True)
                with self.state.lock('switch-watch'):
                    if record is not None:
                        self.state.save(refresh_hook.WATCH, record)

                    refresh_hook.start_watcher_if_due(self.state)

                self.assertEqual([call.args[0][2:] for call in popen.call_args_list], [['--sweep']] * launched)

    def test_a_helper_leaves_its_wait_only_to_a_watcher_that_says_it_wakes_parked_waits(self):
        """도우미는 감시를 쥔 프로세스가 맡긴 기다림을 깨운다고 알릴 때만 PARK_SECONDS 넘게 기다린 기다림을 맡긴다. 맡긴 기다림을 모르는 옛 감시(배포 뒤 다음 턴 끝이 바꿀 때까지 남는다)나, 감시가 끝나 기록만 남았을 때는 전처럼 스스로 기다린다(12-01 2회차 리뷰 W5)."""
        home = self.state.root.parent / 'home'

        def parks(waited):
            with patch('refresh_hook.Path.home', return_value=home):
                restart = refresh_hook.helper_restart(self.state, 'abc-123', 'S-1', '--helper', Mock(), {})
            return restart.can_park(waited)
        past = refresh.PARK_SECONDS + 1
        with ExitStack() as watch:
            refresh_hook.take_watch(self.state, watch)
            under_new = (parks(refresh.PARK_SECONDS), parks(past))
        after_it_ended = parks(past)
        self.hold_watch({'pid': 1, 'started': time.time(), 'code': 0})
        under_old = parks(past)

        self.assertEqual((under_new, after_it_ended, under_old), ((False, True), False, False))

    def test_a_sweep_sweeps_once_when_the_watcher_keeps_the_watch(self):
        """자리를 청해도 놓지 않는 이전 코드의 감시 프로세스가 있으면 한 번 찾고 끝나며, 다음 턴 끝이 다시 청하게 한다."""
        self.hold_watch(None)
        stuck = [('fixture', 'S-9', 4242, '--helper')]
        with patch.object(refresh_hook, 'WATCH_HANDOVER_SECONDS', 0), \
                patch.object(refresh_hook, 'state_dir', return_value=self.state.root), \
                patch.object(refresh_hook, 'stuck_sessions', return_value=stuck), patch('subprocess.Popen') as popen:
            refresh_hook.run_sweep()

            refresh_hook.start_watcher_if_due(self.state)

        self.assertEqual([call.args[0][2:] for call in popen.call_args_list],
                         [['--helper', 'fixture', 'S-9'], ['--sweep']])

    def test_a_failed_watch_step_is_logged_once_and_tried_again(self):
        """감시 단계가 실패하면 기록을 남기고 다음 주기에 다시 하며, 같은 실패가 이어져도 한 번만 남긴다."""
        sweeps = Mock(side_effect=[OSError('cmux timed out'), OSError('cmux timed out'), []])
        with patch.object(refresh_hook, 'sweep', sweeps):
            self.watch(3)

        log = [json.loads(line)['outcome'] for line in (self.state.root / refresh_hook.LOG).read_text().splitlines()]
        self.assertEqual((log, sweeps.call_count), (['watch_error:OSError'], 3))

    def test_the_watcher_reaps_helpers_that_ended(self):
        """끝난 도우미는 감시 프로세스가 거둬 <defunct>로 남지 않는다."""
        helpers = []

        def start(arguments, environment):
            helpers.append(subprocess.Popen(['/usr/bin/true']))
            return helpers[-1]

        def ended():
            if helpers[0].returncode is None:
                queue = select.kqueue()
                with suppress(ProcessLookupError):  # ended already
                    queue.control([select.kevent(helpers[0].pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD,
                                                 select.KQ_NOTE_EXIT)], 1, 5)
                queue.close()
        stuck = iter([[('fixture', 'S-9', 4242, '--resume')], []])
        with patch.object(refresh_hook, 'stuck_sessions', side_effect=lambda *args, **kwargs: next(stuck)), \
                patch.object(refresh_hook, 'launch', side_effect=start):
            self.watch(2, on_wake=ended)

        self.assertEqual(helpers[0].returncode, 0)

    def park(self, session, **fields):
        """A wait the helper of session left to the watcher."""
        key = refresh_hook.helper_lock('--switch-helper', session, f'S-{session}')
        record = dict({'site': 'window', 'args': {}, 'deadline': 10 ** 9, 'at': time.time(), 'mode': '--switch-helper',
                       'session_id': session, 'pane': f'S-{session}', 'terminal': 'cmux',
                       'context': {'CLAUDE_SWITCHER_REGISTRY_PID': '42'}, 'last_session': None, 'last_resumed': None},
                      **fields)
        self.state.save(refresh.PARKED + key, record)
        return key

    def test_the_watcher_logs_only_changes_in_what_blocks_a_restart(self):
        self.park('abc-123')
        restart = Mock(signals=Mock(return_value=[1]), parked_due=Mock(return_value=False))
        waits, failures = {}, set()
        with patch.object(refresh_hook, 'parked_restart', return_value=restart):
            for reason in ('busy', 'input_draft', 'input_draft', 'input_status', 'TerminalUnavailable'):
                restart.wait_reason = reason
                self.clock += refresh.LIMIT_WAIT_STEP_SECONDS
                refresh_hook.wake_parked(self.state, waits, failures)

        self.assertFalse(failures)
        log = (self.state.root / refresh_hook.LOG).read_text().splitlines()
        self.assertEqual([json.loads(line)['outcome'] for line in log],
                         ['waiting:input_draft', 'waiting:input_status', 'waiting:TerminalUnavailable'])

    def test_the_watcher_wakes_a_parked_wait_once_its_check_settles_sharing_one_snapshot_a_round(self):
        """감시는 맡긴 기다림마다 그 도우미가 하던 확인을 맡은 지 30초 뒤부터 30초마다, 세션 등록이나 전환 기록이 바뀌면 바로 하고, 확인이 끝난 기다림에만 같은 모드의 도우미를 그 문맥으로 띄운다. 한 번에 보는 기다림은 ps 스냅샷 하나를 나눠 쓴다(12-01 P-010)."""
        class StandIn:
            wait_reason = None

            def __init__(self, due):
                self.due, self.checks, self.changes = due, 0, 0

            def signals(self):
                return [self.changes]

            def parked_due(self, record):
                self.children()
                self.checks += 1
                return self.due
        stand_ins = {'a': StandIn(True), 'b': StandIn(False)}
        for session in stand_ins:
            self.park(session)
        waits, seen = {}, []
        with patch.object(refresh_hook, 'parked_restart', lambda state, record: stand_ins[record['session_id']]), \
                patch.object(refresh_hook, 'process_children', return_value={}) as snapshots, \
                patch.object(refresh_hook, 'launch') as launch:
            for at in (0, 10, 30, 60):
                self.clock = at
                stand_ins['b'].changes += at == 10  # its session's registration changed
                refresh_hook.wake_parked(self.state, waits, set())
                seen.append((snapshots.call_count, stand_ins['a'].checks, stand_ins['b'].checks, launch.call_count))

        self.assertEqual(seen, [(0, 0, 0, 0), (1, 0, 1, 0), (2, 1, 1, 1), (3, 2, 2, 2)])
        self.assertEqual([call.args[0] for call in launch.call_args_list], [['--switch-helper', 'a', 'S-a']] * 2)
        environment = launch.call_args.args[1]
        self.assertEqual((environment[refresh_hook.WOKEN], environment['CLAUDE_SWITCHER_REGISTRY_PID']), ('1', '42'))

    def test_the_watcher_starts_no_helper_for_a_wait_its_helper_takes_up_and_drops_one_from_before_the_boot(self):
        """확인이 끝난 기다림이라도 도우미가 그 잠금을 쥐고 있으면(맡긴 기다림을 받는 중) 새 도우미를 띄우지 않고, 이 부팅 전에 맡긴 기다림(그 도우미와 세션은 재부팅으로 끝났다)은 결과 없이 지운다."""
        held = self.park('held')
        self.park('stale', at=1.0)
        waits = {}
        stand_in = Mock(signals=Mock(return_value=[1]), parked_due=Mock(return_value=True))
        with patch.object(refresh_hook, 'parked_restart', return_value=stand_in), \
                patch.object(refresh_hook, 'launch') as launch, self.state.lock(held):
            refresh_hook.wake_parked(self.state, waits, set())
            self.clock = refresh.LIMIT_WAIT_STEP_SECONDS
            refresh_hook.wake_parked(self.state, waits, set())

        self.assertEqual((stand_in.parked_due.call_count, launch.call_count), (1, 0))
        self.assertEqual(sorted(path.stem for path in self.state.root.glob(f'{refresh.PARKED}*.json')),
                         [refresh.PARKED + held])

    def test_a_parked_wait_whose_check_fails_holds_up_nothing_else_and_never_ends_the_watcher(self):
        """맡긴 기다림 하나의 확인이 실패하면 그 기다림만 건너뛴다. 같은 라운드의 다른 기다림, 전환 분배와 1분 점검은 그대로 하고, 처음 보는 형의 오류에도 감시는 끝나지 않는다(끝나면 맡긴 기다림이 다음 턴 끝까지 멈춘다). 오류는 이어지는 동안 이름마다 한 번 남기고, 실패가 있던 라운드 뒤에는 WAIT_STEP_SECONDS를 쉰다(12-01 2회차 리뷰 W2, 12-07 3회차 리뷰 W6)."""
        self.park('a')
        self.park('b')
        failing = Mock(signals=Mock(side_effect=itertools.count()),
                       parked_due=Mock(side_effect=[FileNotFoundError(2, 'replaced'), KeyError('site'), KeyError('site')]))
        due = Mock(signals=Mock(side_effect=itertools.count()), parked_due=Mock(return_value=True))
        stand_ins = {'a': failing, 'b': due}
        with patch.object(refresh_hook, 'parked_restart', lambda state, record: stand_ins[record['session_id']]), \
                patch.object(refresh_hook, 'SWEEP_SECONDS', refresh.WAIT_STEP_SECONDS), \
                patch.object(refresh_hook, 'dispatch_switch', return_value=[]) as dispatch, \
                patch.object(refresh_hook, 'stuck_sessions', return_value=[]) as sweeps, \
                patch.object(refresh_hook, 'launch') as launch, patch.object(refresh_hook.time, 'sleep') as rests:
            self.watch(4)

        log = [json.loads(line)['outcome'] for line in (self.state.root / refresh_hook.LOG).read_text().splitlines()]
        self.assertEqual(log, ['watch_error:FileNotFoundError', 'watch_error:KeyError'])
        self.assertEqual((dispatch.call_count, sweeps.call_count), (4, 4))
        self.assertEqual([call.args[0] for call in launch.call_args_list], [['--switch-helper', 'b', 'S-b']] * 3)
        self.assertEqual([call.args for call in rests.call_args_list], [(refresh.WAIT_STEP_SECONDS,)] * 3)

    def test_a_dispatch_that_keeps_failing_holds_up_neither_the_sweep_every_minute_nor_the_watchers_rest(self):
        """전환 분배가 처음 보는 형의 오류로 계속 실패해도 1분 점검은 1분마다 따로 돌고, 감시는 실패한 라운드 뒤 WAIT_STEP_SECONDS를 쉬고 나서 다음 점검 때까지 잔다. 오류는 한 번만 남긴다(12-07 3회차 리뷰 W6: 다음 점검 시각이 분배 뒤에만 옮겨져 0초 대기를 되풀이했고 점검은 한 번도 돌지 않았다)."""
        def rest(seconds):
            self.clock += seconds
        with patch.object(refresh_hook, 'dispatch_switch', side_effect=KeyError('since')), \
                patch.object(refresh_hook, 'stuck_sessions', return_value=[]) as sweeps, \
                patch.object(refresh_hook.time, 'sleep', side_effect=rest) as rests:
            waits = self.watch(3)

        log = [json.loads(line)['outcome'] for line in (self.state.root / refresh_hook.LOG).read_text().splitlines()]
        rested = refresh.WAIT_STEP_SECONDS
        self.assertEqual((sweeps.call_count, rests.call_count, log), (3, 3, ['watch_error:KeyError']))
        self.assertEqual(waits, [refresh_hook.SWEEP_SECONDS - rested] * 3)

    def test_exit_questions_are_closed_every_minute_and_logged(self):
        self.closes.return_value = ['abc-123']
        with patch.object(refresh_hook, 'stuck_sessions', return_value=[]), \
                patch.object(refresh_hook, 'sweep_background', return_value=[]):
            self.watch(2)

        log = [json.loads(line)['outcome'] for line in (self.state.root / refresh_hook.LOG).read_text().splitlines()]
        self.assertEqual((self.closes.call_count, log), (2, ['exit_question_closed'] * 2))

    def test_background_sessions_are_swept_every_minute_and_their_failure_holds_up_no_other_step(self):
        with patch.object(refresh_hook, 'sweep_background', side_effect=subprocess.TimeoutExpired('claude', 60)) as sweeps, \
                patch.object(refresh_hook, 'stuck_sessions', return_value=[]) as interactive, \
                patch.object(refresh_hook.time, 'sleep'):
            self.watch(3)

        log = [json.loads(line)['outcome'] for line in (self.state.root / refresh_hook.LOG).read_text().splitlines()]
        self.assertEqual((sweeps.call_count, interactive.call_count, log), (3, 3, ['watch_error:TimeoutExpired']))

    def test_a_dispatch_that_keeps_failing_lets_the_watcher_rest_on_its_real_folder_wait(self):
        """전환 분배가 실패할 때마다 상태 폴더를 건드려도(디스크가 차서 session_scan 저장이 임시 파일만 만들고 지운다) 감시는 그 변화로 곧바로 다시 돌지 않고 실패한 라운드 뒤 WAIT_STEP_SECONDS를 쉬며, 1분 점검은 분배와 따로 돈다. 실제 폴더 대기(kqueue)로 돈다(12-07 3회차 리뷰 W6: 5초에 15600라운드를 돌았고 1분 점검은 한 번도 돌지 않았다)."""
        rounds = []

        def full_disk(state):
            rounds.append(state)
            descriptor, temporary = tempfile.mkstemp(dir=state.root)
            os.close(descriptor)
            os.unlink(temporary)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        with patch.object(refresh_hook, 'dispatch_switch', full_disk), \
                patch.object(refresh_hook, 'stuck_sessions', return_value=[]) as sweeps, \
                patch.object(refresh_hook, 'WAIT_STEP_SECONDS', 0.25):
            watcher = threading.Thread(target=refresh_hook.watch_switches, args=(self.state,))
            watcher.start()
            time.sleep(1)
            seen = len(rounds)
            self.state.save(refresh_hook.WATCH, {'pid': os.getpid() + 1})
            watcher.join(5)

        log = [json.loads(line)['outcome'] for line in (self.state.root / refresh_hook.LOG).read_text().splitlines()]
        self.assertFalse(watcher.is_alive())
        self.assertLessEqual(seen, 5)  # the first round, then at most one every 0.25 s
        self.assertEqual((sweeps.call_count, log), (1, ['watch_error:OSError']))

    def test_waits_due_together_get_helpers_two_seconds_apart_before_a_switch_is_dispatched(self):
        """한꺼번에 깰 기다림은 전환 분배처럼 2초 간격으로 띄우고, 새 전환이 오면 분배보다 먼저 띄운다. 한도에 멈춰 전환을 기다리던 세션은 전에도 그 도우미가 몇 초 안에 이어 갔다."""
        for session in ('a', 'b'):
            self.park(session)
        steps = Mock()
        steps.dispatch_switch.return_value = []
        # The switch record changes after the watcher first saw the waits.
        stand_in = Mock(signals=Mock(side_effect=itertools.count()), parked_due=Mock(return_value=True))
        with patch.object(refresh_hook, 'parked_restart', return_value=stand_in), \
                patch.object(refresh_hook, 'launch', steps.launch), patch.object(refresh_hook.time, 'sleep', steps.sleep), \
                patch.object(refresh_hook, 'dispatch_switch', steps.dispatch_switch), \
                patch.object(refresh_hook, 'stuck_sessions', return_value=[]):
            self.watch(2)

        self.assertEqual([name for name, *_ in steps.mock_calls][:5],
                         ['dispatch_switch', 'launch', 'sleep', 'launch', 'dispatch_switch'])
        self.assertEqual(steps.sleep.call_args.args, (refresh_hook.DISPATCH_GAP_SECONDS,))

    def test_while_a_wait_is_parked_the_watcher_looks_every_three_seconds(self):
        """맡긴 기다림이 있는 동안 감시는 3초마다 깨어 세션 등록과 전환 기록이 바뀌었는지 본다. 없으면 1분 점검까지 잔다."""
        self.park('a')
        with patch.object(refresh_hook, 'stuck_sessions', return_value=[]), \
                patch.object(refresh_hook, 'parked_restart', return_value=Mock(signals=Mock(return_value=[1]),
                                                                               parked_due=Mock(return_value=False))):
            self.watch(2, on_wake=None)

        self.assertEqual(self.clock, 2 * refresh.WAIT_STEP_SECONDS)

    def test_a_parked_wait_lets_the_watcher_sleep_on_its_real_folder_wait(self):
        """맡긴 기다림이 있어도 감시는 라운드마다 상태 폴더에 파일을 만들거나 지우지 않아, 실제 폴더 대기(kqueue)에서 다음 확인 때까지 잔다. 같은 폴더를 기다리는 서비스도 그래서 깨지 않는다(12-01 2회차 리뷰 W1: 잠금 확인이 restart-*.lock을 만들고 지워 5초에 2만 라운드를 돌았다)."""
        self.park('a')
        rounds, fourth = [], threading.Event()

        def counted(state):
            rounds.append(state)
            if len(rounds) == 4:
                fourth.set()
            return []
        stand_in = Mock(signals=Mock(return_value=[1]), parked_due=Mock(return_value=False))
        with patch.object(refresh_hook, 'parked_restart', return_value=stand_in), \
                patch.object(refresh_hook, 'stuck_sessions', return_value=[]), \
                patch.object(refresh_hook, 'dispatch_switch', counted):
            watcher = threading.Thread(target=refresh_hook.watch_switches, args=(self.state,))
            watcher.start()
            spun = fourth.wait(1)
            self.state.save(refresh_hook.WATCH, {'pid': os.getpid() + 1})
            watcher.join(5)

        self.assertFalse(spun)
        self.assertFalse(watcher.is_alive())

    def test_a_saved_state_file_wakes_the_watcher_at_once(self):
        """상태 파일이 저장되면 감시 프로세스가 기다리는 시간과 관계없이 바로 깨어난다."""
        saved = threading.Timer(.05, self.state.save, ('session_refresh', {'since': 1}))
        with refresh_hook.folder_changes(self.state.root) as wait:
            started = time.monotonic_ns()
            saved.start()
            wait(5)
            waited = (time.monotonic_ns() - started) / 1e9
        saved.join()

        self.assertLess(waited, 2)


if __name__ == '__main__':
    unittest.main()
