from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import background_sessions
from background_sessions import BackgroundSessions
from refresh import CONTINUE_PROMPT, RECORD_DAYS, RESUME_PROMPT, TASK_GRACE_SECONDS, record_switch, shell_keys
from storage import State
from switchcore.cmux import CmuxTerminal
from switchcore.terminal import TerminalUnavailable

SWITCHED_AT = 2_000_000_000.0
NOW = SWITCHED_AT + 3600
SESSION = '9fe866e5-0000-4000-8000-000000000000'
SHORT_ID = '9fe866e5'
PID = 501
ATTACH, SHELL, PANE = 601, 600, 'S-9'


def written(entry, at):
    return dict(entry, uuid=f'entry-{at}', timestamp=datetime.fromtimestamp(at, timezone.utc).isoformat())


def asked(text, at=SWITCHED_AT - 900):
    return written({'type': 'user', 'message': {'role': 'user', 'content': text}}, at)


def answered(at=SWITCHED_AT - 600):
    return written({'type': 'assistant', 'message': {'stop_reason': 'end_turn', 'content': []}}, at)


def failed(kind, at):
    return written({'type': 'assistant', 'isApiErrorMessage': True, 'apiError': kind, 'message': {'content': []}}, at)


def limit_stop(at=SWITCHED_AT - 60):
    return failed('usage_limit_reached', at)


class FakeClaude:
    """claude agents, stop, respawn and --bg --resume over one session, as 2.1.358 answers them."""

    def __init__(self, home):
        self.home, self.calls, self.exiting, self.exit_seconds = home, [], 0, 2
        self.in_terminal = 'other'
        self.resume_error = None
        self.processes = {}
        self.entry = {'id': SHORT_ID, 'sessionId': SESSION, 'kind': 'background', 'cwd': '/Users/test', 'name': 'work',
                      'state': 'done', 'pid': PID}
        self.register()

    def register(self, **fields):
        self.registered = {'pid': PID, 'sessionId': SESSION, 'kind': 'bg', 'status': 'idle', 'unwatched': True,
                           'startedAt': int((SWITCHED_AT - 3600) * 1000), **fields}
        (self.home / 'sessions' / f'{PID}.json').write_text(json.dumps(self.registered))

    def sleep(self, seconds):
        self.exiting = max(0, self.exiting - seconds)

    def attach(self, target=SHORT_ID, stat='S+'):
        self.processes = {SHELL: {'ppid': 1, 'stat': 'S', 'args': '-/bin/zsh'},
                          ATTACH: {'ppid': SHELL, 'stat': stat, 'args': f'/bin/claude --settings {{}} attach {target}'}}

    def leave_attach(self):
        if self.processes.pop(ATTACH, None):
            self.processes[SHELL]['stat'] = 'S+'

    def ps(self, arguments):
        if '-ax' in arguments:
            return Mock(returncode=0, stdout=''.join(f"{pid} {process['stat']} {process['args']}\n"
                                                     for pid, process in self.processes.items()))
        process = self.processes.get(int(arguments[-1]))
        if process is None:
            return Mock(returncode=1, stdout='')
        return Mock(returncode=0, stdout=f"{process['ppid']}\n" if 'ppid=' in arguments
                    else f"{process['stat']} {process['args']}\n")

    def process_start(self, pid, runner):
        if pid in (ATTACH, SHELL):
            return self.processes[pid].get('started', 'Mon Dec 28 05:00:00 2026') if pid in self.processes else None
        running = self.exiting or (self.home / 'sessions' / f'{pid}.json').exists()
        return 'Mon Dec 28 05:23:02 2026' if running else None

    def end_process(self, state='done'):
        self.entry.update(pid=None, state=state)
        (self.home / 'sessions' / f'{PID}.json').unlink()

    def __call__(self, command, **options):
        arguments = command[1:]
        if command[0] == '/bin/ps':
            return self.ps(arguments)
        if arguments[0] == 'agents':
            return Mock(stdout=json.dumps([{'kind': 'interactive', 'sessionId': self.in_terminal, 'pid': 1}, self.entry]), stderr='')
        self.calls.append(arguments)
        if arguments[0] == 'stop' and arguments[1] == SHORT_ID:
            self.end_process('stopped')
            self.exiting = self.exit_seconds
            self.leave_attach()
        if arguments[0] == '--bg' and self.resume_error:
            raise self.resume_error
        copied = self.exiting and arguments[0] == '--bg'
        note = ('note: session 9fe866e5 is already running in the background, so this started a copy as db5eccb8.\n'
                if copied else '')
        return Mock(stdout=f'backgrounded · {SHORT_ID}\n', stderr=note)


class BackgroundSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name in ('awake', 'login_stored'):
            check = patch.object(background_sessions.SelfRestart, name, return_value=True)
            setattr(self, name, check.start())
            self.addCleanup(check.stop)
        reachable = patch('refresh.api_reachable', return_value=True)
        self.reachable = reachable.start()
        self.addCleanup(reachable.stop)
        self.reset()

    def reset(self):
        home = Path(tempfile.mkdtemp(dir=self.tmp.name))
        (home / 'sessions').mkdir()
        self.project = home / 'projects' / '-Users-test'
        self.project.mkdir(parents=True)
        self.state = State(home / 'state')
        record_switch(self.state, SWITCHED_AT)
        self.claude = FakeClaude(home)
        self.now = NOW
        exiting = patch.object(background_sessions, 'process_start', self.claude.process_start)
        exiting.start()
        self.addCleanup(exiting.stop)
        self.terminal = Mock(spec=CmuxTerminal)
        self.terminal.pane_in.side_effect = lambda environment: environment.get('CMUX_SURFACE_ID')
        environment = patch.object(background_sessions, 'process_environment', return_value={'CMUX_SURFACE_ID': PANE})
        environment.start()
        self.addCleanup(environment.stop)
        self.sessions = BackgroundSessions(self.state, home, '/opt/claude', self.claude, lambda: self.now,
                                           self.claude.sleep, self.terminal)

    def transcript(self, *entries):
        (self.project / f'{SESSION}.jsonl').write_text(''.join(json.dumps(entry) + '\n' for entry in entries))

    def assert_left_alone(self):
        self.assertEqual(self.sessions.due(), [])
        self.assertIsNone(self.sessions.carry_on(SESSION))
        self.assertEqual(self.claude.calls, [])

    def test_a_session_stopped_at_a_limit_before_the_switch_continues_under_its_own_id(self):
        self.transcript(asked('작업해 줘'), limit_stop())

        self.assertEqual(self.sessions.due(), [SESSION])
        outcome = self.sessions.carry_on(SESSION)

        self.assertEqual(outcome, 'background_continued')
        self.assertEqual(self.claude.calls, [['stop', SHORT_ID], ['--bg', '--resume', SESSION, CONTINUE_PROMPT]])

    def test_a_limit_stop_whose_process_the_supervisor_ended_continues_without_a_stop(self):
        self.transcript(asked('작업해 줘'), limit_stop())
        self.claude.end_process(state='blocked')

        self.assertEqual(self.sessions.due(), [SESSION])
        self.sessions.carry_on(SESSION)

        self.assertEqual(self.claude.calls, [['--bg', '--resume', SESSION, CONTINUE_PROMPT]])

    def test_a_limit_stop_after_the_switch_continues_only_while_its_process_holds_the_old_login(self):
        for started, due in ((SWITCHED_AT - 60, [SESSION]), (SWITCHED_AT + 60, [])):
            with self.subTest(started=started):
                self.reset()
                self.transcript(asked('작업해 줘'), limit_stop(SWITCHED_AT + 120))
                self.claude.register(startedAt=int(started * 1000))

                self.assertEqual(self.sessions.due(), due)

    def test_a_limit_stop_without_a_switch_waits(self):
        self.state.save('session_refresh', {})
        self.transcript(asked('작업해 줘'), limit_stop())

        self.assert_left_alone()

    def test_an_idle_session_started_before_the_switch_is_restarted_without_a_prompt(self):
        self.transcript(asked('작업해 줘'), answered())

        self.assertEqual(self.sessions.due(), [SESSION])
        outcome = self.sessions.carry_on(SESSION)

        self.assertEqual((outcome, self.claude.calls), ('background_restarted', [['respawn', SHORT_ID]]))

    def test_sessions_that_need_no_restart_or_would_lose_something_are_left_alone(self):
        cases = {'started after the switch': {'startedAt': int((SWITCHED_AT + 1) * 1000)},
                 'answering': {'status': 'busy'}, 'running a shell': {'status': 'shell'},
                 'asking the user': {'status': 'waiting'}, 'attached to a terminal': {'unwatched': None}}
        for name, fields in cases.items():
            with self.subTest(name):
                self.reset()
                self.transcript(asked('작업해 줘'), answered())
                self.claude.register(**fields)

                self.assert_left_alone()

    def test_an_idle_session_between_the_steps_of_a_loop_is_left_alone(self):
        self.transcript(asked('작업해 줘'), answered())
        self.claude.entry['state'] = 'working'

        self.assert_left_alone()

    def test_an_idle_session_without_a_process_is_left_alone(self):
        self.transcript(asked('작업해 줘'), answered())
        self.claude.end_process()

        self.assert_left_alone()

    def test_a_cut_turn_is_resumed_without_a_switch(self):
        self.state.save('session_refresh', {})
        self.transcript(asked('작업해 줘'), failed('computer_slept', NOW - 60))

        self.assertEqual(self.sessions.due(), [SESSION])
        outcome = self.sessions.carry_on(SESSION)

        self.assertEqual(outcome, 'background_resumed')
        self.assertEqual(self.claude.calls[-1], ['--bg', '--resume', SESSION, RESUME_PROMPT])

    def test_a_cut_turn_waits_until_a_resend_can_succeed(self):
        for kind, check in (('computer_slept', self.awake), ('connection_failed', self.reachable),
                            ('oauth_refresh_store_refused', self.login_stored)):
            with self.subTest(kind=kind):
                self.reset()
                self.transcript(asked('작업해 줘'), failed(kind, NOW - 60))
                check.return_value = False

                blocked = self.sessions.carry_on(SESSION)
                check.return_value = True

                self.assertIsNone(blocked)
                self.assertEqual(self.sessions.carry_on(SESSION), 'background_resumed')

    def test_a_cut_turn_is_given_up_after_three_resumes(self):
        entries = [asked('작업해 줘'), failed('computer_slept', NOW - 900)]
        for attempt in range(3):
            entries += [asked(RESUME_PROMPT, NOW - 800 + attempt), failed('computer_slept', NOW - 700 + attempt)]
        self.transcript(*entries)

        self.assert_left_alone()

    def test_a_stop_waits_ten_minutes_for_running_work_or_an_attached_terminal(self):
        for fields in ({'status': 'shell'}, {'status': 'busy'}, {'unwatched': None}):
            for waited, due in ((TASK_GRACE_SECONDS - 1, []), (TASK_GRACE_SECONDS, [SESSION])):
                with self.subTest(fields=fields, waited=waited):
                    self.reset()
                    self.transcript(asked('작업해 줘'), limit_stop())
                    self.claude.register(**fields)
                    self.now = SWITCHED_AT - 60 + waited

                    self.assertEqual(self.sessions.due(), due)

    def test_a_session_the_user_stopped_stays_stopped(self):
        self.transcript(asked('작업해 줘'), limit_stop())
        self.claude.end_process(state='stopped')

        self.assert_left_alone()

    def test_a_conversation_the_user_reopened_in_a_terminal_is_left_alone(self):
        self.transcript(asked('작업해 줘'), limit_stop())
        self.claude.end_process(state='blocked')
        self.claude.in_terminal = SESSION

        self.assert_left_alone()

    def test_a_stop_older_than_a_weekly_limit_is_left_to_the_user(self):
        self.transcript(asked('작업해 줘'), limit_stop(NOW - RECORD_DAYS * 86400 - 1))

        self.assert_left_alone()

    def test_a_night_work_session_is_left_to_its_own_device(self):
        self.transcript(asked('작업해 줘'), limit_stop())
        self.claude.entry['name'] = 'night-coordinator'

        self.assert_left_alone()

    def test_a_session_stopped_here_that_failed_to_come_back_is_tried_three_times(self):
        self.transcript(asked('작업해 줘'), limit_stop())

        outcomes = [self.sessions.carry_on(SESSION) for _ in range(4)]

        self.assertEqual(outcomes, ['background_continued'] * 3 + [None])
        self.assertEqual([call[0] for call in self.claude.calls], ['stop', '--bg', '--bg', '--bg'])

    def test_a_session_whose_process_does_not_end_gets_no_prompt_until_the_next_sweep(self):
        self.transcript(asked('작업해 줘'), limit_stop())
        self.claude.exit_seconds = 1000

        outcome = self.sessions.carry_on(SESSION)

        self.assertEqual((outcome, self.claude.calls), ('background_failed:still_running', [['stop', SHORT_ID]]))
        self.assertEqual(self.sessions.due(), [SESSION])

    def test_a_copy_started_instead_of_the_session_is_stopped(self):
        self.transcript(asked('작업해 줘'), limit_stop())
        self.claude.end_process(state='blocked')
        self.claude.exiting = 2

        outcome = self.sessions.carry_on(SESSION)

        self.assertEqual(outcome, 'background_failed:copied')
        self.assertEqual(self.claude.calls[-1], ['stop', 'db5eccb8'])

    def test_the_tab_that_showed_a_session_shows_it_again_once_it_continues(self):
        for target in (SHORT_ID, SESSION):
            with self.subTest(target=target):
                self.reset()
                self.transcript(asked('작업해 줘'), limit_stop())
                self.claude.attach(target)

                self.sessions.carry_on(SESSION)
                outcome = self.sessions.reattach(SESSION)

                self.assertEqual(outcome, 'background_reattached')
                self.terminal.type_keys.assert_called_once_with(PANE, shell_keys(f'/opt/claude attach {SESSION}'))

    def test_a_tab_that_did_not_show_the_session_gets_nothing(self):
        for name, attach in (('another session', {'target': 'aaaaaaaa'}), ('suspended', {'stat': 'T'})):
            with self.subTest(name):
                self.reset()
                self.transcript(asked('작업해 줘'), limit_stop())
                self.claude.attach(**attach)

                self.sessions.carry_on(SESSION)

                self.assertIsNone(self.sessions.reattach(SESSION))
                self.terminal.type_keys.assert_not_called()

    def test_a_process_with_bytes_outside_utf_8_does_not_hide_the_tabs(self):
        stranger = subprocess.Popen([b'/bin/sh', b'-c', b'read _', b'\xff'], stdin=subprocess.PIPE)
        self.addCleanup(stranger.communicate)
        sessions = BackgroundSessions(self.state, self.tmp.name, '/opt/claude', terminal=self.terminal)

        with patch.dict('os.environ', {'LC_ALL': 'en_US.UTF-8'}):
            self.assertEqual(sessions.attached_tabs({'id': SHORT_ID, 'sessionId': SESSION}), [])

    def test_a_tab_the_user_took_or_closed_meanwhile_is_left_alone(self):
        taken = {'ppid': 1, 'stat': 'S', 'args': '-/bin/zsh'}
        reused = {'ppid': 1, 'stat': 'S+', 'args': '-/bin/zsh', 'started': 'Mon Dec 28 06:00:00 2026'}
        for name, processes in (('running a command', {SHELL: taken}), ('closed', {}), ('pid reused', {SHELL: reused})):
            with self.subTest(name):
                self.reset()
                self.transcript(asked('작업해 줘'), limit_stop())
                self.claude.attach()
                self.sessions.carry_on(SESSION)
                self.claude.processes = processes

                self.assertEqual(self.sessions.reattach(SESSION), 'background_tab_left')
                self.terminal.type_keys.assert_not_called()

    def test_a_tab_is_reattached_when_only_a_later_try_brings_the_session_back(self):
        self.transcript(asked('작업해 줘'), limit_stop())
        self.claude.attach()
        self.claude.resume_error = subprocess.CalledProcessError(1, 'claude')
        with self.assertRaises(subprocess.CalledProcessError):
            self.sessions.carry_on(SESSION)
        self.claude.resume_error = None

        self.sessions.carry_on(SESSION)

        self.assertEqual(self.sessions.reattach(SESSION), 'background_reattached')

    def test_a_tab_waits_for_a_terminal_that_refuses_at_first(self):
        self.transcript(asked('작업해 줘'), limit_stop())
        self.claude.attach()
        self.terminal.type_keys.side_effect = [TerminalUnavailable('busy'), False]

        self.sessions.carry_on(SESSION)

        self.assertEqual(self.sessions.reattach(SESSION), 'background_reattached')

    def test_the_limit_an_error_names_is_recorded_for_the_service(self):
        limits = {'resetsAt': NOW + 9000, 'rateLimitType': 'seven_day'}
        self.transcript(asked('작업해 줘'), dict(limit_stop(), quotaLimits=limits))

        self.sessions.due()

        self.assertEqual(self.state.load('limit_rejections')['windows'],
                         [{'window': 'seven_day', 'resets_at': NOW + 9000, 'at': SWITCHED_AT - 60}])


if __name__ == '__main__':
    unittest.main()
