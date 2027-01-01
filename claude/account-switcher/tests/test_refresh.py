from contextlib import nullcontext
from datetime import datetime, timezone
import itertools
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import Mock, patch

from launch_options import relaunch_command
import prompt_hook
from refresh import (CONTINUE_PROMPT, READY_TIMEOUT_SECONDS, REFRESH_WINDOW_SECONDS,
                     RESUME_GAP_SECONDS, RESUME_PROMPT, TASK_GRACE_SECONDS, SelfRestart,
                     ended_with_limit_error, input_ready, is_interruption, live_session, note_turn_end,
                     record_switch, shell_keys, stuck_sessions, switch_pending)
import refresh
from storage import State
from switchcore.cmux import CmuxTerminal
from switchcore.terminal import TerminalUnavailable

RULE = '─' * 40
SWITCHED_AT = 2_000_000_000.0
STARTED = 'Fri Nov 13 03:17:55 2026'
SURFACE = '60276FAD-6982-41D8-B120-828FA6E34BC8'
SESSION = 'aaaaaaaa-1111-2222-3333-444444444444'
CLAUDE = '/Users/me/.local/bin/claude'
# cmux's claude wrapper passes its hooks as inline JSON with spaces (2026-11-27).
HOOK_SETTINGS = ['--settings', '{"hooks": {"Stop": [{"command": "\\"${HOOK_BIN:-hook}\\" stop"}]}}']
OPTIONS = ['--model', 'opus', '--effort', 'max', '--permission-mode', 'auto']
# What Claude Code 2.1.337 runs as a command, which its prompt hook never sees: a slash and a command name
# (`m8e`), then any arguments.
COMMAND = re.compile(r'/[a-zA-Z0-9_][a-zA-Z0-9:_-]*(?: .*)?', re.S)


def screen(prompt_line='❯', footer='  ⏵⏵ auto mode on (shift+tab to cycle)'):
    return '\n'.join(['⏺ 작업을 마쳤습니다.', '', RULE, prompt_line, RULE, '  work', footer])


STOP_AND_WAIT = 'Stop and wait for limit to reset'
LIMIT_CHOICES = (STOP_AND_WAIT, 'Wait here, then continue automatically at Dec 13 at 8pm', 'Switch to usage credits')


def choice_lines(choices, focus, numbered=False, width=None):
    """A Claude Code question's choices, the focused one marked with ❯. width wraps each choice at a word end onto
    lines two columns further in, as a pane that narrow does (2.1.337 draws a choice's later lines in a box with
    paddingLeft 2)."""
    lines = []
    for i, choice in enumerate(choices):
        first, *rest = textwrap.wrap(choice, width) if width else [choice]
        lines += [('  ❯ ' if i == focus else '    ') + (f'{i + 1}. ' if numbered else '') + first,
                  *('      ' + part for part in rest)]
    return lines


def limit_menu(choices=LIMIT_CHOICES, focus=0):
    """What Claude Code 2.1.341 asks at a usage limit, its registration waiting on the dialog (2026-12-10 15:00: three
    sessions, two of them waiting for background agents one of which hit the limit)."""
    lines = ["  ⎿  You've hit your weekly limit · resets Dec 13 at 8pm (Asia/Seoul)", '▔' * 40,
             '  What do you want to do?', '']
    lines += choice_lines(choices, focus, numbered=True)
    return '\n'.join([*lines, '', '  enter to confirm · esc to cancel'])


RESUME_AS_IS = 'Resume full session as-is'
RESUME_CHOICES = ('Resume from summary (instant, recommended)', RESUME_AS_IS, "Don't ask again")
CONFIRM_HINT_LINES = ('', '  enter to confirm · esc to cancel')


def resume_question(choices=RESUME_CHOICES, focus=0, hint=()):
    """Claude Code 2.1.358이 `/restart` 뒤 긴 세션에서 띄운 창(2026-12-27 16:36, 사용자가 붙인 화면에는 안내 줄이 없다)."""
    lines = ['❯ /restart', '  ⎿  Session resumed', '─' * 40, '  This session is 2h 9m old and 352.4k tokens.', '',
             '  Resuming the full session uses a lot of your usage limits. Resuming from a summary uses less.', '']
    return '\n'.join([*lines, *choice_lines(choices, focus, numbered=True), *hint])


MODEL_CHOICES = ('Default (recommended)', 'Opus')


def model_picker_under_a_quoted_limit_menu(choices=MODEL_CHOICES, focus=0):
    """Claude Code's model picker over a session whose last reply quotes the usage-limit menu, as a session working on the
    switcher shows it: the picker shares the menu's footer and draws its own top border."""
    lines = ['⏺ 15:00에 멈춘 세션의 화면입니다.', '', '  What do you want to do?', '']
    lines += choice_lines(LIMIT_CHOICES, 0, numbered=True)
    lines += ['', '❯ /model', '▔' * 40, '  Select model', '']
    lines += choice_lines(choices, focus, numbered=True)
    return '\n'.join([*lines, '', '  enter to confirm · esc to exit'])


def stop_tasks_question(*items):
    """What Claude Code 2.1.332 shows on `/exit` while a background shell runs (2026-11-30 14:40);
    2.1.333 lists scheduled tasks after the work."""
    return '\n'.join(['▔' * 40, '  Background work is running', '  The following will stop when you exit:',
                      '', '  shell · Run the Android 14 emulator in the background', *items, '',
                      '  ❯ 1. Exit and stop tasks', '    2. Move to background and exit', '    3. Stay', '',
                      '  Enter to confirm · Esc to cancel'])


def local_note(text):
    """How Claude Code 2.1.333 records the output of a local command such as a refused `/restart`."""
    return {'type': 'system', 'subtype': 'local_command', 'content': f'<local-command-stdout>{text}</local-command-stdout>'}


UNKNOWN_COMMAND = {'type': 'system', 'subtype': 'informational', 'content': 'Unknown command: /restart'}
BACKGROUND_WORK = local_note("Can't restart while work is running in the background. Wait for it to finish "
                             'or stop it in /tasks, then try again.')
REMOTE_CONTROL = local_note("Can't restart while Remote Control is connected. To use the installed version, "
                            'exit and start Claude Code again, then run /resume.')


def iso(at):
    """A transcript `timestamp` as Claude Code writes it (2026-11-30: 「2026-11-30T05:17:22.328Z」)."""
    return datetime.fromtimestamp(at, timezone.utc).isoformat().replace('+00:00', 'Z')


def limit_error(text="You've hit your 5-hour limit · resets 7:30pm (Asia/Seoul)", at=SWITCHED_AT + 60):
    return {'type': 'assistant', 'isApiErrorMessage': True, 'timestamp': iso(at),
            'message': {'model': '<synthetic>', 'content': [{'type': 'text', 'text': text}]}}


def limit_notice(text='Usage limit reached · continuing automatically at 3pm · esc to cancel'):
    """The system note Claude Code 2.1.330 writes when a turn stops at a limit after a wrap-up answer."""
    return {'type': 'system', 'subtype': 'informational', 'isMeta': False, 'content': text,
            'timestamp': iso(SWITCHED_AT + 60)}


def interruption(kind='computer_slept', uuid='e0'):
    """The error Claude Code 2.1.330 writes when sleep or a lost connection cuts a response
    (2026-11-23 19:25)."""
    text = 'API Error: Your computer went to sleep mid-response.'
    return {'type': 'assistant', 'uuid': uuid, 'isApiErrorMessage': True, 'error': 'server_error',
            'apiError': kind, 'message': {'model': '<synthetic>', 'stop_reason': 'stop_sequence',
                                          'content': [{'type': 'text', 'text': text}]}}


def login_expired(uuid='e0'):
    """The error Claude Code 2.1.332 writes when its refresh token is rejected (2026-11-30 20:28)."""
    return {'type': 'assistant', 'uuid': uuid, 'isApiErrorMessage': True, 'error': 'authentication_failed',
            'message': {'model': '<synthetic>', 'stop_reason': 'stop_sequence',
                        'content': [{'type': 'text', 'text': 'Login expired · Please run /login'}]}}


def login_unsaved(uuid='e0'):
    """The error Claude Code 2.1.333 writes when the Keychain refuses its refreshed login."""
    text = "Failed to refresh OAuth token: can't save to the Keychain. If locked, run `security unlock-keychain`."
    return {'type': 'assistant', 'uuid': uuid, 'isApiErrorMessage': True, 'error': 'invalid_request',
            'apiError': 'oauth_refresh_store_refused', 'message': {
                'model': '<synthetic>', 'stop_reason': 'stop_sequence', 'content': [{'type': 'text', 'text': text}]}}


def timed_out(uuid='e0'):
    """A request timeout the connection layer reports: Claude Code 2.1.333 gives it no apiError."""
    return {'type': 'assistant', 'uuid': uuid, 'isApiErrorMessage': True, 'error': 'server_error',
            'message': {'model': '<synthetic>', 'stop_reason': 'stop_sequence',
                        'content': [{'type': 'text', 'text': 'Request timed out'}]}}


def owner_refused(uuid='e0', text='This session belongs to another account, so nothing was sent. Send a message to '
                                  'choose which account to use.'):
    """The error Claude Code 2.1.340 writes when it sends nothing for a session that started as another account than
    the stored login (2026-12-10 10:00:19: an answer to a question the session had asked before the 03:02 switch)."""
    return {'type': 'assistant', 'uuid': uuid, 'isApiErrorMessage': True, 'error': 'invalid_request',
            'apiError': 'stored_login_refused', 'message': {
                'model': '<synthetic>', 'stop_reason': 'stop_sequence', 'content': [{'type': 'text', 'text': text}]}}


STARTED_AS, LOGGED_IN_AS = 'alice@example.com', 'bob@example.com'
DONT_ASK_AGAIN_CHOICE = f"Continue, and don't ask again for {STARTED_AS} → {LOGGED_IN_AS}"
OWNER_CHOICES = ('Exit Claude Code', 'Change login', f'Copy to {LOGGED_IN_AS} and continue', DONT_ASK_AGAIN_CHOICE)
CONFIRM_CHOICES = ('Continue', 'Go Back')
# cmux send-key presses on the owner question (focus on its first choice) and then its confirmation (focus on Go Back).
OWNER_KEYS = ['down', 'down', 'down', 'enter', 'up', 'enter']


def owner_question(choices=OWNER_CHOICES, focus=0, width=None):
    """What Claude Code 2.1.341 shows over a session that started as another account than the stored login, as the
    process the helper's `/restart` started opened it (2026-12-10 10:00:52), under the notice of the turn it kept
    from sending. width wraps each choice at a word end onto lines two columns further in, as a pane that narrow
    does (2.1.337 draws a choice's later lines in a box with paddingLeft 2)."""
    lines = ['⏺ This session belongs to another account, so nothing was sent. Send a message to',
             '  choose which account to use.', '', '❯ /restart',
             '  ⎿  Successfully updated from 2.1.340 to version 2.1.341', '▔' * 40,
             '  This session belongs to another account', '', f'  Started as    {STARTED_AS}',
             f'  Logged in as  {LOGGED_IN_AS}', '']
    lines += choice_lines(choices, focus, width=width)
    return '\n'.join([*lines, '', '', '  enter to confirm · esc to exit'])


def owner_confirmation(choices=CONFIRM_CHOICES, focus=1):
    """What Claude Code 2.1.341 asks after 「Continue, and don't ask again」, focused on 「Go Back」 (2026-12-10, a session
    answered by hand)."""
    lines = ['▔' * 40,
             '  Continuing this conversation in a new account shares its history, including the files that',
             "  Claude read, with that account. You won't be asked again about sessions started as",
             f"  {STARTED_AS} while you're logged in as {LOGGED_IN_AS}.", '']
    lines += choice_lines(choices, focus)
    return '\n'.join([*lines, '', '  enter to confirm · esc to cancel'])


def question_above_another_dialog(printed):
    """A screen whose output above shows a copy of a question (its screen printed, without the hint under it) while
    another dialog waits below it for Enter."""
    return '\n'.join([printed.rsplit('\n', 1)[0], '▔' * 40, '  Session paused', '',
                      '  ❯ 1. Keep going on usage credits', '    2. Switch models', '', '  Enter to confirm · Esc to cancel'])


def stored_login(access_token):
    """`security find-generic-password -w` output for Claude's login item; 2.1.332 empties the
    tokens when it rejects a login."""
    return Mock(returncode=0, stdout=json.dumps({'claudeAiOauth': {
        'accessToken': access_token, 'refreshToken': access_token and 'refresh', 'expiresAt': 0}}).encode())


class FakeKeychain:
    """The default Keychain as the helper sees it with UI disabled, locked until a given time."""

    allow_interaction = False

    def __init__(self, clock, locked_until=0):
        self.clock, self.locked_until = clock, locked_until

    def locked(self):
        return self.clock() < self.locked_until


def tool_call(uuid='t0'):
    return {'type': 'assistant', 'uuid': uuid, 'message': {
        'role': 'assistant', 'stop_reason': 'tool_use',
        'content': [{'type': 'tool_use', 'name': 'Bash'}]}}


def assistant_text(text):
    return {'type': 'assistant', 'message': {'role': 'assistant', 'stop_reason': 'end_turn',
                                             'content': [{'type': 'text', 'text': text}]}}


def user_text(text):
    return {'type': 'user', 'message': {'role': 'user', 'content': text}}


def task_notification():
    text = '<task-notification>\n<status>failed</status>\n</task-notification>'
    return {'type': 'user', 'origin': {'kind': 'task-notification'}, 'promptSource': 'system',
            'message': {'role': 'user', 'content': text}}


def compaction(uuid='c0'):
    """What auto-compaction leaves at the end of an idle session's transcript: its boundary and the
    summary as a user entry (2026-11-28 15:15)."""
    text = 'This session is being continued from a previous conversation that ran out of context.'
    return [{'type': 'system', 'subtype': 'compact_boundary', 'content': 'Conversation compacted'},
            {'type': 'user', 'uuid': uuid, 'isCompactSummary': True, 'isVisibleInTranscriptOnly': True,
             'message': {'role': 'user', 'content': text}}]


def user_stop(text='[Request interrupted by user]'):
    """The note Claude Code writes when the user presses Esc during a turn."""
    return {'type': 'user', 'uuid': 's0', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': text}]}}


class Clock:
    def __init__(self, now):
        self.now = now
        self.scheduled = []

    def __call__(self):
        return self.now

    def at(self, when, action):
        """Run action once sleep() passes when, as the service records a switch meanwhile."""
        self.scheduled.append((when, action))

    def sleep(self, seconds):
        self.now += seconds
        while self.scheduled and self.scheduled[0][0] <= self.now:
            self.scheduled.pop(0)[1]()


class SessionFixture:
    """A Claude config home with one registered session, its transcript and a state dir."""

    def __init__(self, root, status='idle', started_at=SWITCHED_AT - 600):
        self.home = Path(root) / 'claude'
        (self.home / 'sessions').mkdir(parents=True)
        (self.home / 'projects' / '-Users-test').mkdir(parents=True)
        self.state = State(Path(root) / 'state')
        self.clock = Clock(SWITCHED_AT + 60)
        self.register(status, started_at)

    def register(self, status, started_at, pid=101, **waiting):
        (self.home / 'sessions' / f'{pid}.json').write_text(json.dumps({
            'pid': pid, 'sessionId': SESSION, 'kind': 'interactive', 'procStart': STARTED,
            'status': status, 'startedAt': int(started_at * 1000), **waiting}))

    def started_at(self, pid=101):
        return json.loads((self.home / 'sessions' / f'{pid}.json').read_text())['startedAt'] / 1000

    def transcript(self, *entries):
        path = self.home / 'projects' / '-Users-test' / f'{SESSION}.jsonl'
        path.write_text(''.join(json.dumps(entry) + '\n' for entry in entries))

    def note(self, entry):
        with (self.home / 'projects' / '-Users-test' / f'{SESSION}.jsonl').open('a') as stream:
            stream.write(json.dumps(entry) + '\n')

    def subagent(self, meta, written=None):
        """Subagent agent-abc's transcript and meta file, last written at written when given."""
        folder = self.home / 'projects' / '-Users-test' / SESSION / 'subagents'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'agent-abc.meta.json').write_text(json.dumps(meta))
        path = folder / 'agent-abc.jsonl'
        path.write_text(json.dumps(user_text('리뷰해 줘')) + '\n')
        if written is not None:
            os.utime(path, (written, written))

    def restart(self, runner):
        terminal = CmuxTerminal(runner=runner, path='/usr/local/bin/cmux')
        return SelfRestart(self.state, self.home, SESSION, SURFACE, terminal, runner,
                           sleep=self.clock.sleep, clock=self.clock)


def with_input(screen_text, keys):
    """screen_text with keys typed into its input box, as Claude Code draws them: a backspace deletes the
    character before it. Keys for a shell or a question (ESC, Enter) leave the box alone."""
    box = refresh.input_text(screen_text)
    if box is None or any(key in '\x1b\r' for key in keys):
        return screen_text
    for key in keys:
        box = box[:-1] if key == refresh.BACKSPACE else box + key
    lines = screen_text.splitlines()
    prompt = max(i for i, line in enumerate(lines) if line.strip().startswith('❯') and refresh.is_rule(lines[i - 1]))
    lines[prompt] = f'❯ {box}' if box else '❯'
    return '\n'.join(lines)


def typed_keys(argv):
    """The keys of a cmux `terminal.input` request, '' for any other call."""
    return json.loads(argv[3])['text'] if argv[1:3] == ['rpc', 'terminal.input'] else ''


class FakeRunner:
    """Answers ps and cmux like the real tools and records typed text. Keys typed into the input box show
    there, and Enter or a paste with its submit key sends the box (sent) past the prompt hook, which may block it
    (blocked); `/restart` re-registers the session with a new startedAt, as Claude Code's exec restart does."""

    def __init__(self, fixture, children='', restarts=True, ps_timeouts=0):
        self.fixture, self.children, self.restarts = fixture, children, restarts
        self.ps_timeouts = ps_timeouts
        self.screen_text = screen()
        self.typed, self.sent, self.blocked = [], [], []

    def __call__(self, argv, **kwargs):
        if argv[0] == '/usr/bin/pmset':
            return Mock(returncode=0, stdout='Current System Capabilities are: CPU Graphics Network')
        if argv[0] == '/bin/ps' and self.ps_timeouts:
            self.ps_timeouts -= 1
            raise subprocess.TimeoutExpired(argv, kwargs.get('timeout'))
        if argv[0] == '/bin/ps':
            return Mock(returncode=0, stdout=self.children if '-ax' in argv else f'{STARTED}\n')
        if argv[1:3] == ['rpc', 'terminal.input']:
            keys = json.loads(argv[3])['text']
            self.typed.append(keys)
            self.screen_text = with_input(self.screen_text, keys)
            return Mock(returncode=0, stdout=json.dumps({'queued': False, 'surface_id': SURFACE}))
        if argv[1:3] == ['rpc', 'terminal.paste']:
            params = json.loads(argv[3])
            self.typed.append(params['text'])
            self.screen_text = with_input(self.screen_text, params['text'])
            self.send()
            return Mock(returncode=0, stdout=json.dumps({'submitted': True, 'surface_id': SURFACE}))
        if argv[1:2] == ['send-key'] and argv[-1] == 'enter' and refresh.input_text(self.screen_text):
            self.send()
            return Mock(returncode=0, stdout='OK\n')
        return Mock(returncode=0, stdout=self.screen_text if argv[1] == 'read-screen' else '')

    def send(self):
        """Send what the input box holds and empty it. A prompt for the model goes past the prompt hook first."""
        text = refresh.input_text(self.screen_text)
        self.screen_text = with_input(self.screen_text, refresh.BACKSPACE * len(text))
        if not COMMAND.fullmatch(text) and prompt_hook.judge(self.fixture.state.root / prompt_hook.MARKS, SESSION, text):
            self.blocked.append(text)
            return
        self.sent.append(text)
        self.entered(text)

    def entered(self, text):
        """What Claude Code does with text sent from its input box."""
        if text == '/restart' and self.restarts:
            self.fixture.register('idle', self.fixture.clock() + 1)


class RedrawRunner(FakeRunner):
    def __init__(self, fixture, after, process='S+ /usr/local/bin/claude'):
        super().__init__(fixture)
        self.screen_text = screen(footer='partial frame')
        self.after = after
        self.process = process

    def __call__(self, argv, **kwargs):
        if 'stat=,comm=' in argv:
            return Mock(returncode=0, stdout=self.process)
        if typed_keys(argv) == '\x0c':
            self.typed.append('\x0c')
            self.screen_text = self.after
            return Mock(returncode=0, stdout='{"queued":false}')
        return super().__call__(argv, **kwargs)


class RefusingRunner(FakeRunner):
    """Claude Code 2.1.332 holding a session at a usage limit: it refuses `/restart` with a note in
    the transcript (2026-11-27), `/exit` gives the pane back to the shell the session runs from, and
    the command typed there starts the same session in process 102."""

    def __init__(self, fixture, shell='-zsh', note=UNKNOWN_COMMAND):
        super().__init__(fixture, restarts=False)
        self.shell, self.foreground, self.note = shell, False, note

    def __call__(self, argv, **kwargs):
        if argv[:3] == ['/bin/ps', '-o', 'ppid=']:
            return Mock(returncode=0, stdout='100\n')
        if argv[:3] == ['/bin/ps', '-o', 'stat=,comm=']:
            return Mock(returncode=0, stdout=f"{'Ss+' if self.foreground else 'Ss'} {self.shell}\n")
        result = super().__call__(argv, **kwargs)
        text = json.loads(argv[3])['text'] if argv[1:3] == ['rpc', 'terminal.input'] else None
        if text and ' --resume ' in text:
            self.fixture.register('idle', self.fixture.clock() + 1, pid=102)
        return result

    def entered(self, text):
        super().entered(text)
        if text == '/restart' and self.note:
            self.fixture.note(self.note)
        elif text == '/exit':
            self.exit()

    def exit(self):
        (self.fixture.home / 'sessions' / '101.json').unlink()
        self.foreground = True


class TaskStoppingRunner(RefusingRunner):
    """Claude Code with background work running: `/exit` first asks whether to stop it, and SIGTERM ends the
    session with the question open, keeping its scheduled tasks for `--resume` (2.1.358, 2026-12-28). Work ps
    cannot see (2.1.333 MCP tasks) asks without children. pressed records the keys the question got, and
    terminated the pids sent SIGTERM."""

    def __init__(self, fixture, children, question=stop_tasks_question(), note=UNKNOWN_COMMAND):
        super().__init__(fixture, note=note)
        self.children, self.question, self.pressed, self.terminated = children, question, [], []

    def __call__(self, argv, **kwargs):
        if argv[1:2] == ['send-key'] and not refresh.input_text(self.screen_text):
            self.pressed.append(argv[-1])
            return Mock(returncode=0, stdout='OK\n')
        if argv[:2] == ['/bin/kill', '-TERM']:
            self.terminated.append(argv[-1])
            self.children, self.screen_text = '', screen()
            self.exit()
            return Mock(returncode=0, stdout='')
        return super().__call__(argv, **kwargs)

    def entered(self, text):
        if text == '/exit':
            self.screen_text = self.question
            return
        super().entered(text)


class QuestionRunner(FakeRunner):
    """Claude Code asking questions in turn over a session, its registration waiting on the dialog: cmux's down and up
    keys move the focus a line (pressed), Enter takes the focused choice (chosen), and keys typed as text move nothing.
    pages are (draw(choices, focus), choices, first focus, the choice that leads on): that choice shows the next page,
    on the last page leaving the session idle with an empty input box. at_restart asks only once `/restart` started the
    process again."""

    def __init__(self, fixture, pages, at_restart=False):
        super().__init__(fixture)
        self.pages, self.at_restart, self.page, self.focus, self.chosen, self.pressed = pages, at_restart, None, 0, [], []
        if not at_restart:
            self.ask()

    def ask(self, page=0):
        self.page, self.focus = page, self.pages[page][2]
        self.fixture.register('waiting', self.fixture.started_at(), waitingFor='dialog open')
        self.draw()

    def draw(self):
        draw, choices = self.pages[self.page][:2]
        self.screen_text = draw(choices, self.focus)

    def __call__(self, argv, **kwargs):
        if self.page is None or not sends_key(argv):
            return super().__call__(argv, **kwargs)
        key, (_, choices, _, leads_on) = argv[-1], self.pages[self.page]
        self.pressed.append(key)
        if key in ('down', 'up'):
            self.focus = max(0, min(len(choices) - 1, self.focus + (1 if key == 'down' else -1)))
            self.draw()
        elif key == 'enter':
            chosen, page, self.page = choices[self.focus], self.page, None
            self.chosen.append(chosen)
            if chosen == leads_on and page + 1 < len(self.pages):
                self.ask(page + 1)
            elif chosen == leads_on:
                self.fixture.register('idle', self.fixture.started_at())
                self.screen_text = screen()
        return Mock(returncode=0, stdout='OK\n')

    def entered(self, text):
        super().entered(text)
        if text == '/restart' and self.at_restart:
            self.ask()


class OwnerQuestionRunner(QuestionRunner):
    """Claude Code 2.1.341 asking which account a session goes on with, and after 「Continue, and don't ask again」
    whether to share the conversation with that account; width wraps the first question's choices as a pane that
    narrow does."""

    def __init__(self, fixture, choices=OWNER_CHOICES, at_restart=False, width=None):
        super().__init__(fixture, [(lambda shown, focus: owner_question(shown, focus, width), choices, 0,
                                    DONT_ASK_AGAIN_CHOICE),
                                   (owner_confirmation, CONFIRM_CHOICES, 1, 'Continue')], at_restart)


class LimitMenuRunner(QuestionRunner):
    """Claude Code 2.1.341 asking what to do at a usage limit, focused on focus."""

    def __init__(self, fixture, choices=LIMIT_CHOICES, focus=0, at_restart=False):
        super().__init__(fixture, [(limit_menu, choices, focus, STOP_AND_WAIT)], at_restart)


class ResumeQuestionRunner(QuestionRunner):
    def __init__(self, fixture, choices=RESUME_CHOICES, hint=(), opens_after=0):
        self.opens_after = opens_after
        super().__init__(fixture, [(lambda shown, focus: resume_question(shown, focus, hint), choices, 0, RESUME_AS_IS)],
                         at_restart=True)

    def ask(self, page=0):
        if not self.opens_after:
            return super().ask(page)
        opens_at, self.opens_after = self.fixture.started_at() + self.opens_after, 0
        self.fixture.clock.at(opens_at, self.ask)


class RedrawnLimitMenuRunner(LimitMenuRunner):
    """The usage-limit menu focused on its second choice, which Claude Code draws again without 「Stop and wait for limit
    to reset」 as the first key arrives: the focus lands on the line that choice held."""

    def __init__(self, fixture):
        super().__init__(fixture, focus=1)
        self.redrawn = False

    def __call__(self, argv, **kwargs):
        if not self.redrawn and self.page is not None and sends_key(argv):
            self.redrawn = True
            self.pages = [(limit_menu, LIMIT_CHOICES[2:] + LIMIT_CHOICES[1:2], 1, STOP_AND_WAIT)]
        return super().__call__(argv, **kwargs)


class StuckFocusLimitMenuRunner(LimitMenuRunner):
    """The usage-limit menu focused on its last choice, whose focus no down or up key moves."""

    def __init__(self, fixture):
        super().__init__(fixture, focus=2)

    def __call__(self, argv, **kwargs):
        if self.page is not None and sends_key(argv) and argv[-1] in ('down', 'up'):
            self.pressed.append(argv[-1])
            return Mock(returncode=0, stdout='OK\n')
        return super().__call__(argv, **kwargs)


class LateDrawingLimitMenuRunner(LimitMenuRunner):
    """The usage-limit menu that Claude Code draws away, and whose dialog it unregisters, only late seconds after Enter took
    「Stop and wait for limit to reset」: looks until then find the same menu with the same focus, and keys sent meanwhile
    still reach the session (pressed)."""

    def __init__(self, fixture, late):
        super().__init__(fixture)
        self.late, self.drawn_at = late, None

    def __call__(self, argv, **kwargs):
        if self.drawn_at is not None and self.fixture.clock() >= self.drawn_at:
            self.drawn_at, self.screen_text = None, screen()
            self.fixture.register('idle', self.fixture.started_at())
        if self.drawn_at is not None and sends_key(argv):
            self.pressed.append(argv[-1])
            return Mock(returncode=0, stdout='OK\n')
        if self.page is not None and sends_key(argv) and argv[-1] == 'enter':
            menu, result = self.screen_text, super().__call__(argv, **kwargs)
            self.drawn_at, self.screen_text = self.fixture.clock() + self.late, menu
            self.fixture.register('waiting', self.fixture.started_at(), waitingFor='dialog open')
            return result
        return super().__call__(argv, **kwargs)


class LateDrawnKeys:
    """A question runner whose session takes each down, up or Enter key in order but shows what the key did, on its
    screen and in its registration, only late seconds after it: keys sent meanwhile wait for the ones before them, and
    one after the last answer reaches the input box under the question (pressed)."""

    def __init__(self, fixture, *args, late, **kwargs):
        super().__init__(fixture, *args, **kwargs)
        self.late, self.frames = late, []

    def __call__(self, argv, **kwargs):
        registration = self.fixture.home / 'sessions' / '101.json'
        while self.frames and self.frames[0][0] <= self.fixture.clock():
            _, self.screen_text, registered = self.frames.pop(0)
            registration.write_text(registered)
        if self.page is None and self.frames and sends_key(argv):
            self.pressed.append(argv[-1])
            return Mock(returncode=0, stdout='OK\n')
        if self.page is not None and sends_key(argv):
            shown, registered = self.screen_text, registration.read_text()
            result = super().__call__(argv, **kwargs)
            self.frames.append((self.fixture.clock() + self.late, self.screen_text, registration.read_text()))
            self.screen_text = shown
            registration.write_text(registered)
            return result
        return super().__call__(argv, **kwargs)


class LateDrawnKeysLimitMenuRunner(LateDrawnKeys, LimitMenuRunner):
    """The usage-limit menu, each key drawn late seconds after it."""


class LateDrawnKeysOwnerQuestionRunner(LateDrawnKeys, OwnerQuestionRunner):
    """The account question and its confirmation, each key drawn late seconds after it."""


class TimedOutEnterLimitMenuRunner(LimitMenuRunner):
    """The usage-limit menu whose first Enter cmux delivers, taken or not, without answering before its timeout."""

    def __init__(self, fixture, taken):
        super().__init__(fixture)
        self.taken, self.timed_out = taken, False

    def __call__(self, argv, **kwargs):
        if self.timed_out or self.page is None or not sends_key(argv) or argv[-1] != 'enter':
            return super().__call__(argv, **kwargs)
        self.timed_out = True
        if self.taken:
            super().__call__(argv, **kwargs)
        else:
            self.pressed.append('lost enter')
        raise subprocess.TimeoutExpired(argv, kwargs.get('timeout'))


class LimitMenuAskedAgainRunner(LimitMenuRunner):
    """The usage-limit menu asked once more right after Enter took 「Stop and wait for limit to reset」: one screen read
    finds it gone, the next the same menu with the same focus, which the next Enter on that choice closes."""

    def __init__(self, fixture):
        super().__init__(fixture)
        self.again = None

    def __call__(self, argv, **kwargs):
        result = super().__call__(argv, **kwargs)
        if self.again is None and self.chosen:
            self.again = True
        elif self.again and argv[1] == 'read-screen':
            self.again = False
            self.ask()
        return result


class OtherDialogRunner(FakeRunner):
    """A session whose registration waits on a dialog other than the questions a helper answers, under the screen
    text; it records the keys sent by name (pressed), Enter among them."""

    def __init__(self, fixture, text):
        super().__init__(fixture)
        self.screen_text, self.pressed = text, []
        fixture.register('waiting', fixture.started_at(), waitingFor='dialog open')

    def __call__(self, argv, **kwargs):
        if sends_key(argv):
            self.pressed.append(argv[-1])
            return Mock(returncode=0, stdout='OK\n')
        return super().__call__(argv, **kwargs)


class FakeTerminal:
    """A terminal other than cmux: shows Claude's input box and records what it types. Enter sends the box;
    `/restart` re-registers the session, as Claude Code's exec restart does."""

    def __init__(self, fixture):
        self.fixture, self.typed, self.shown = fixture, [], screen()

    def pane_in(self, environment):
        return environment.get('FAKE_PANE')

    def read_screen(self, pane, lines):
        return self.shown

    def submit(self, pane, text):
        self.typed.append((pane, text))

    def press_enter(self, pane):
        self.typed.append((pane, 'Enter'))
        if refresh.input_text(self.shown) == '/restart':
            self.fixture.register('idle', self.fixture.clock() + 1)
        self.shown = screen()

    def type_keys(self, pane, keys):
        self.typed.append((pane, keys))
        self.shown = with_input(self.shown, keys)


class DrawingTerminal:
    """Claude Code's input box behind a terminal as the review of 12-01 round 2 modelled it: keys change box at once,
    a look shows what render(terminal) draws (None: no input box), Enter is refused until refuse_until, and
    user_keys[n] are keys the user types right after the n-th look."""

    def __init__(self, clock, render=None, refuse_until=0, user_keys=None):
        self.clock, self.box, self.submitted, self.looks = clock, '', [], 0
        self.render = render or (lambda terminal: terminal.box)
        self.refuse_until, self.user_keys = refuse_until, dict(user_keys or {})
        self.changed_at = clock()

    def pane_in(self, environment):
        return None

    def read_screen(self, pane, lines):
        self.looks += 1
        shown = self.render(self)
        self.box += self.user_keys.pop(self.looks, '')
        if shown is None:
            return '⏺ 작업을 마쳤습니다.\n\n  /restart   Restart Claude Code and keep this session'
        return screen(f'❯ {shown}' if shown else '❯')

    def type_keys(self, pane, keys):
        for key in keys:
            self.box = self.box[:-1] if key == refresh.BACKSPACE else self.box + key
        self.changed_at = self.clock()

    def press_enter(self, pane):
        if self.clock() < self.refuse_until:
            raise TerminalUnavailable('cmux send-key failed: status=1')
        self.submitted.append(self.box)
        self.box = ''

    def submit(self, pane, text):
        raise AssertionError('a slash command is not pasted')


def typed_first(runner, keys, before):
    """runner, with the user typing keys into the input box right before a request that makes before(argv) true."""
    def run(argv, **kwargs):
        if before(argv):
            runner.screen_text = with_input(runner.screen_text, keys)
        return runner(argv, **kwargs)

    return run


def before_paste(argv):
    return argv[1:3] == ['rpc', 'terminal.paste']


def sends_key(argv):
    return argv[1:2] == ['send-key']


def deferred_continue_fixture(root):
    """A session restarted in SURFACE for the switch at SWITCHED_AT whose helper could not type the continue
    of the tool turn the restart cut (tool_call() 't0') within two minutes, as its receipt records it."""
    fixture = SessionFixture(root, started_at=SWITCHED_AT + 30)
    record_switch(fixture.state, SWITCHED_AT)
    fixture.transcript(user_text('작업해 줘'), tool_call())
    fixture.state.save(refresh.receipt_name(SESSION, SURFACE), {
        'phase': 'restarted_continuation_deferred', 'since': SWITCHED_AT, 'session_id': SESSION,
        'unfinished': 't0'})
    return fixture


def found_by_sweep(fixture):
    """What the watcher's 1-minute sweep finds at the fixture's time, every session running in SURFACE."""
    with patch('refresh.time.time', return_value=fixture.clock()), \
            patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE}):
        return stuck_sessions(fixture.home, fixture.state, CmuxTerminal(), Mock())


class UnattendedExitQuestionTests(unittest.TestCase):
    def close(self, asked_ago, shown=None, environment=None, held=None):
        """(sessions closed, keys typed) for a session whose dialog opened asked_ago seconds ago."""
        with tempfile.TemporaryDirectory() as tmp:
            fixture = SessionFixture(tmp)
            now = fixture.clock()
            fixture.register('waiting', SWITCHED_AT - 600, waitingFor='dialog open',
                             statusUpdatedAt=int((now - asked_ago) * 1000))
            terminal = Mock(pane_in=CmuxTerminal(path='cmux').pane_in,
                            read_screen=Mock(return_value=stop_tasks_question() if shown is None else shown))
            with patch('refresh.time.time', return_value=now), \
                    patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE, **(environment or {})}), \
                    (fixture.state.lock(refresh.helper_lock(held, SESSION, SURFACE)) if held else nullcontext()):
                closed = refresh.close_unattended_exit_questions(fixture.home, fixture.state, terminal)
            return closed, [call.args for call in terminal.type_keys.call_args_list]

    def test_an_exit_question_left_unanswered_is_closed(self):
        """2026-12-28 20:52: 매니저 세션이 이 창에 멈춰 22:00 보고와 받은 메시지가 막혔다."""
        self.assertEqual(self.close(refresh.UNATTENDED_QUESTION_SECONDS), ([SESSION], [(SURFACE, '\x1b')]))

    def test_a_question_someone_may_still_answer_or_another_dialog_is_left_alone(self):
        waited = refresh.UNATTENDED_QUESTION_SECONDS
        cases = {'just asked': {'asked_ago': waited - 1}, 'another dialog': {'asked_ago': waited, 'shown': screen()},
                 'inside tmux': {'asked_ago': waited, 'environment': {'TMUX': '/tmp/tmux'}},
                 'restart helper': {'asked_ago': waited, 'held': '--helper'},
                 'resume helper': {'asked_ago': waited, 'held': '--resume'}}
        for name, case in cases.items():
            with self.subTest(name):
                self.assertEqual(self.close(**case), ([], []))


class InputReadyTests(unittest.TestCase):
    def state(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return State(Path(tmp.name) / 'state')

    def test_an_error_hint_in_the_prompt_is_not_a_draft(self):
        """API 오류 뒤 빈 입력창에 흐리게 뜨는 안내는 초안이 아니다. 실제 화면은 ❯ 뒤에 줄바꿈 없는 공백이 온다."""
        self.assertTrue(input_ready(screen('❯\u00a0Resend your message to try again')))
        self.assertFalse(input_ready(screen('❯\u00a0Resend your message')))

    def test_the_hint_of_2_1_352_is_not_a_draft_either(self):
        """12-18: 2.1.352는 ENOTFOUND 뒤 빈 입력창에 「Send a message to try again」을 흐리게 띄운다. 이것도 초안이 아니고, 대소문자가 달라도 같다."""
        for hint in ('Send a message to try again', 'Once fixed, send a message', 'send a message to try again'):
            with self.subTest(hint=hint):
                self.assertTrue(input_ready(screen(f'❯\u00a0{hint}')))
                self.assertEqual(refresh.input_text(screen(f'❯\u00a0{hint}')), '')
        self.assertFalse(input_ready(screen('❯\u00a0Send a message')))

    def test_a_sentence_is_pasted_and_submitted_in_one_rpc_without_a_timed_input_gap(self):
        """이어하기 지시 같은 문장은 문자 입력과 Enter 사이 대기 없이 한 번의 cmux 요청으로 제출한다. 프롬프트 훅이 바로 통과시키면 그 판정도 기다리지 않는다."""
        state = self.state()

        def claude_code(argv, **kwargs):
            if argv[1:3] == ['rpc', 'terminal.paste']:
                prompt_hook.judge(state.root / prompt_hook.MARKS, SESSION, json.loads(argv[3])['text'])
                return Mock(returncode=0, stdout='{"submitted":true}')
            return Mock(returncode=0, stdout=screen())

        runner = Mock(side_effect=claude_code)
        restart = SelfRestart(state, '/fixture', SESSION, SURFACE,
                              CmuxTerminal(runner=runner, path='/fixture/cmux'), runner=runner, sleep=Mock())

        typed = restart.type(CONTINUE_PROMPT)

        self.assertTrue(typed)
        restart.sleep.assert_not_called()
        mutation = runner.call_args_list[-1].args[0]
        self.assertEqual(mutation[1:3], ['rpc', 'terminal.paste'])
        self.assertEqual(json.loads(mutation[3]), {
            'surface_id': SURFACE, 'text': CONTINUE_PROMPT, 'submit_key': 'enter'})

    def test_partial_paste_does_not_retry_or_send_a_separate_enter(self):
        """붙여넣기만 수락되고 제출이 확인되지 않으면 문장이나 Enter를 다시 보내지 않는다."""
        runner = Mock(side_effect=[Mock(returncode=0, stdout=screen()),
                                  Mock(returncode=0, stdout='{"submitted":false}')])
        restart = SelfRestart(self.state(), '/fixture', SESSION, SURFACE, CmuxTerminal(runner=runner, path='/fixture'),
                              runner=runner)

        with self.assertRaises(OSError):
            restart.type(CONTINUE_PROMPT)

        self.assertEqual(runner.call_count, 2)

    def test_a_slash_command_gets_enter_only_once_the_input_box_shows_exactly_it(self):
        """`/restart` 같은 슬래시 명령은 Enter 없이 넣고, 입력창이 정확히 그 명령으로 그려지면 그때 Enter를 누른다(11-19 점검 9)."""
        runner = Mock(side_effect=[Mock(returncode=0, stdout=screen()),
                                  Mock(returncode=0, stdout='{"queued":false}'),
                                  Mock(returncode=0, stdout=screen()),
                                  Mock(returncode=0, stdout=screen('❯ /restart')),
                                  Mock(returncode=0, stdout='OK\n')])
        clock = Clock(SWITCHED_AT)
        restart = SelfRestart(self.state(), '/fixture', SESSION, SURFACE,
                              CmuxTerminal(runner=runner, path='/fixture/cmux'), runner=runner, sleep=clock.sleep,
                              clock=clock)

        typed = restart.type('/restart')

        calls = [call.args[0][1:] for call in runner.call_args_list]
        self.assertTrue(typed)
        self.assertEqual([call[0] for call in calls], ['read-screen', 'rpc', 'read-screen', 'read-screen', 'send-key'])
        self.assertEqual(json.loads(calls[1][2]), {'surface_id': SURFACE, 'text': '/restart'})
        self.assertEqual(calls[4], ['send-key', '--surface', SURFACE, 'enter'])

    def test_keys_the_user_types_while_the_helper_types_a_command_never_reach_the_model(self):
        """빈 입력창을 본 뒤 사용자가 친 글자는 모델로 가지 않는다. 명령 앞에 붙었으면(abc/restart) 명령만 지워 초안을 되돌리고, 명령 뒤에 붙었으면(/restartx) 그대로 둔다. 둘 다 Enter를 누르지 않고 결과에 남긴다(11-19 점검 9: /restartUSER_DRAFT가 제출됨)."""
        for before, after, outcome, left in (('abc', '', 'not_ready:input_changed', 'abc'),
                                             ('', 'x', 'not_ready:input_mixed', '/restartx')):
            with self.subTest(before=before, after=after), tempfile.TemporaryDirectory() as tmp:
                fixture = SessionFixture(tmp)
                record_switch(fixture.state, SWITCHED_AT)
                runner = FakeRunner(fixture)

                def user_types(argv, **kwargs):
                    command = '/restart' in (typed_keys(argv), json.loads(argv[3])['text'] if argv[1:2] == ['rpc'] else '')
                    if command:
                        runner.screen_text = with_input(runner.screen_text, before)
                    result = runner(argv, **kwargs)
                    if command:
                        runner.screen_text = with_input(runner.screen_text, after)
                    return result

                result = fixture.restart(user_types).run()

                self.assertEqual((result, refresh.input_text(runner.screen_text), runner.sent), (outcome, left, []))
                self.assertEqual(fixture.started_at(), SWITCHED_AT - 600)

    def typing(self, **options):
        """A helper and the DrawingTerminal of its session, sharing one clock."""
        clock = Clock(SWITCHED_AT)
        terminal = DrawingTerminal(clock, **options)
        restart = SelfRestart(self.state(), '/fixture', SESSION, SURFACE, terminal, runner=None, sleep=clock.sleep,
                              clock=clock)
        return restart, terminal

    def test_a_command_is_entered_once_claude_code_has_drawn_all_of_it(self):
        """명령을 넣은 뒤 첫 화면이 입력창 없이 그려지거나(S1) 명령 앞부분만 그려져도(S4) 다 그려질 때까지 다시 보고 Enter를 누른다(12-01 2회차 리뷰 S1, S4: 그 화면 한 번에 Enter 없이 끝나 /restart가 입력창에 남았다)."""
        for case, frame in (('S1', None), ('S4', '/res')):
            with self.subTest(case):
                first = []

                def render(terminal):
                    if terminal.box and not first:
                        first.append(frame)
                        return frame
                    return terminal.box

                restart, terminal = self.typing(render=render)

                typed = restart.type('/restart')

                self.assertEqual((typed, terminal.submitted, terminal.box), (True, ['/restart'], ''))

    def test_a_key_the_user_typed_right_before_the_command_stays_and_the_command_goes(self):
        """마지막 확인과 명령 키 사이에 사용자가 친 x가 먼저 그려지고 명령은 몇 번 읽은 뒤에야 그려지면, 명령이 다 그려질 때까지 다시 보고 명령만 지운다(12-07 3회차 리뷰 S6: x만 보고 끝나 뒤에 그려진 명령이 x/restart로 남았다)."""
        for lag in (1, 3):
            with self.subTest(lag=lag):
                stale = ['x'] * lag

                def render(terminal):
                    return stale.pop() if terminal.box == 'x/restart' and stale else terminal.box

                restart, terminal = self.typing(render=render, user_keys={1: 'x'})

                typed = restart.type('/restart')

                self.assertEqual((typed, restart.last_failure, terminal.box, terminal.submitted),
                                 (False, 'input_changed', 'x', []))

    def test_a_command_claude_code_draws_too_late_is_taken_back(self):
        """Claude Code가 DRAW_SECONDS(3초) 안에 명령을 그리지 못하면 Enter 없이 명령 길이만큼 지워, 늦게 그려질 명령까지 거둔다(12-01 2회차 리뷰 S2: 3.5초 뒤 그려진 /restart가 남았다)."""
        restart, terminal = self.typing(render=lambda t: t.box if t.clock() - t.changed_at >= 3.5 else '')

        typed = restart.type('/restart')

        self.assertEqual((typed, restart.last_failure, terminal.box, terminal.submitted), (False, 'input_slow', '', []))

    def test_a_command_whose_enter_the_terminal_keeps_refusing_is_taken_back(self):
        """cmux가 Enter를 RETRY_SECONDS(30초) 넘게 거절하면 명령을 지운 뒤 거절 오류를 낸다(12-01 2회차 리뷰 S3: 오류로 끝난 helper가 /restart를 남겼다)."""
        restart, terminal = self.typing(refuse_until=SWITCHED_AT + 40)

        with self.assertRaises(TerminalUnavailable):
            restart.type('/restart')

        self.assertEqual((terminal.box, terminal.submitted), ('', []))

    def test_enter_is_pressed_again_only_while_the_box_still_shows_exactly_the_command(self):
        """Enter가 거절된 사이 사용자가 명령 뒤에 글자를 치면 다시 누르지 않는다. /restartx는 모델로 가지 않는 모르는 명령이라 그대로 두고 결과에 남긴다."""
        restart, terminal = self.typing(refuse_until=SWITCHED_AT + 1, user_keys={2: 'x'})

        typed = restart.type('/restart')

        self.assertEqual((typed, restart.last_failure, terminal.box, terminal.submitted),
                         (False, 'input_mixed', '/restartx', []))

    def test_the_take_back_looks_again_right_before_deleting(self):
        """명령 앞에 사용자 글자(ab)가 붙으면 명령만 지우는데, 지우기 직전에 다시 본다. 그 사이 명령 뒤에 친 글자(c)가 보이면 지우지 않고, 다시 본 뒤에 친 글자는 지우기가 대신 지울 수 있어 결과에 input_touched로 남긴다(12-01 2회차 리뷰 S5: c를 지우고 ab/를 남겼다)."""
        for look, failure, left in ((2, 'input_mixed', 'ab/restartc'), (3, 'input_touched', 'ab/')):
            with self.subTest(look=look):
                def render(terminal):
                    if terminal.box == '/restart':
                        terminal.box = 'ab/restart'
                    return terminal.box

                restart, terminal = self.typing(render=render, user_keys={look: 'c'})

                typed = restart.type('/restart')

                self.assertEqual((typed, restart.last_failure, terminal.box), (False, failure, left))

    def test_keys_cmux_holds_for_a_terminal_not_started_yet_are_taken_back_behind_them(self):
        """cmux 0.64.22는 아직 시작하지 않은 터미널의 입력을 쌓아 두고(queued) 시작하면 순서대로 보낸다. 그 뒤에 같은 수의 지우기를 쌓아 명령을 거두고 Enter는 누르지 않는다."""
        runner = Mock(side_effect=[Mock(returncode=0, stdout=screen()),
                                  Mock(returncode=0, stdout='{"queued":true}'),
                                  Mock(returncode=0, stdout='{"queued":true}')])
        restart = SelfRestart(self.state(), '/fixture', SESSION, SURFACE,
                              CmuxTerminal(runner=runner, path='/fixture/cmux'), runner=runner, sleep=Mock())

        typed = restart.type('/restart')

        keys = [typed_keys(call.args[0]) for call in runner.call_args_list[1:]]
        self.assertEqual((typed, restart.last_failure, keys), (False, 'input_queued', ['/restart', refresh.BACKSPACE * 8]))

    def test_draft_typed_after_the_ready_check_is_left_alone(self):
        """준비 확인 뒤에 사용자가 초안을 쓰기 시작하면 마지막 화면 확인에서 멈추고 아무것도 넣지 않는다."""
        with tempfile.TemporaryDirectory() as tmp:
            fixture = SessionFixture(tmp)
            record_switch(fixture.state, SWITCHED_AT)
            runner = FakeRunner(fixture)
            def input_race(args, **kwargs):
                result = runner(args, **kwargs)
                if args[1] == 'read-screen':
                    runner.screen_text = screen(prompt_line='❯ my draft')
                return result

            outcome = fixture.restart(input_race).run()

            self.assertEqual((outcome, runner.typed), ('not_ready', []))
            self.assertIn('❯ my draft', runner.screen_text)

    def test_empty_input_box_is_ready(self):
        """입력창(❯)이 비어 있으면 명령을 넣어도 된다."""
        # when
        ready = input_ready(screen())
        # then
        self.assertTrue(ready)

    def test_draft_in_input_box_is_not_ready(self):
        """입력창에 쓰다 만 글이 있으면 명령이 그 뒤에 붙으므로 넣지 않는다."""
        # when
        ready = input_ready(screen(prompt_line='❯ 다음으로 api'))
        # then
        self.assertFalse(ready)

    def test_session_name_in_the_top_border_does_not_block(self):
        """이름을 붙인 세션은 입력창 위 테두리에 이름이 들어가도 빈 입력창으로 본다."""
        # given
        named = screen().replace(RULE, '─' * 30 + ' my-session repo 947 ─', 1)
        # when
        ready = input_ready(named)
        # then
        self.assertTrue(ready)

    def test_usage_limit_notice_under_the_input_box_does_not_block(self):
        """한도에 멈춘 세션은 입력창 아래에 한도 안내 두 줄이 더 붙어도 빈 입력창으로 본다(4723a670 화면)."""
        for wait in ('Continuing automatically at 3pm · Esc to cancel · /usage-credits to continue now',
                     'Set to continue automatically at 3pm · Esc or type to cancel'):
            limited = '\n'.join(['⏺ Usage limit reached · continuing automatically at 3pm · esc to cancel',
                                 RULE, '❯ ', RULE, '  ⚠ Usage limit reached · limit resets 3pm',
                                 f'    {wait}',
                                 '  project', '  ⏵⏵ auto mode on (shift+tab to cycle) · ← 2 agents'])

            ready = input_ready(limited)

            self.assertTrue(ready, wait)

    def test_status_items_after_the_mode_do_not_block(self):
        """모드 뒤에 붙는 상태 항목(에이전트 수, 브랜치 PR, 백그라운드 셸)은 입력창 판정에 쓰지 않는다(2026-11-27 PR 브랜치의 세션이 이 줄 때문에 멈춤)."""
        for footer in ('  ⏵⏵ auto mode on (shift+tab to cycle) · ← 2 agents',
                       '  ⏵⏵ auto mode on (shift+tab to cycle) · ← 1 agent · PR #947',
                       '  ⏵⏵ auto mode on · 1 shell · ← 2 agents · ↓ to manage'):
            ready = input_ready(screen(footer=footer))

            self.assertTrue(ready, footer)

    def test_the_default_mode_line_is_an_empty_input_box_too(self):
        """기본 모드(shift+tab으로 돌리거나 다른 --permission-mode로 띄운 세션)는 모드 기호 대신 「? for shortcuts」를 쓰고, 2.1.358은 「⏸ manual mode on」을 앞에 붙인다. 이 줄도 빈 입력창으로 보고, 응답 중 표시가 붙으면 보지 않는다."""
        for footer, ready in (('  ? for shortcuts', True), ('  ? for shortcuts · ← 2 agents', True),
                              ('  ? for shortcuts · esc to interrupt', False),
                              ('  ⏸ manual mode on · ? for shortcuts · ← 3 agents', True),
                              ('  ⏸ manual mode on · esc to interrupt · ← 2 agents', False)):
            with self.subTest(footer=footer):
                self.assertEqual(input_ready(screen(footer=footer)), ready)

    def test_a_session_still_answering_is_not_an_empty_input_box(self):
        """응답 중인 세션은 상태줄에 「esc to interrupt」가 붙으므로 입력창이 비어 있어도 넣지 않는다."""
        for footer in ('  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt · ← 2 agents',
                       '  ⏵⏵ auto mode on (shift+tab to cycle) · ← 1 agent · PR #947 · esc to interrupt'):
            ready = input_ready(screen(footer=footer))

            self.assertFalse(ready, footer)


class LimitErrorTests(unittest.TestCase):
    def test_limit_error_as_newest_entry_is_detected(self):
        """마지막 응답이 사용 한도 오류이면 한도에 걸려 멈춘 세션으로 본다."""
        with tempfile.TemporaryDirectory() as tmp:
            # given
            fixture = SessionFixture(tmp)
            fixture.transcript(user_text('작업해 줘'), limit_error())
            # when
            limited = ended_with_limit_error(fixture.home / 'projects', SESSION)
            # then
            self.assertTrue(limited)

    def test_a_usage_limit_error_in_any_words_is_a_limit_stop(self):
        """2.1.333은 크레딧이나 조직 사용량이 떨어져 멈춘 턴도 apiError usage_limit_reached로 남기지만 문구가 「hit your … limit」이 아니다. 문구와 관계없이 한도 멈춤으로 본다."""
        for text in ("You're out of usage credits · resets 5pm", 'Your org is out of usage · add funds to continue',
                     "You're out of extra usage · resets 5pm"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                fixture = SessionFixture(tmp)
                fixture.transcript(user_text('작업해 줘'), dict(limit_error(text), apiError='usage_limit_reached',
                                                              error='rate_limit'))

                limited = ended_with_limit_error(fixture.home / 'projects', SESSION)

                self.assertTrue(limited)

    def test_limit_notice_after_a_wrap_up_answer_is_a_limit_stop(self):
        """모델이 한도 유예 안에 정리 답을 끝내면 그 뒤의 「Usage limit reached」 시스템 안내로 한도에 걸려 멈춘 세션으로 본다."""
        with tempfile.TemporaryDirectory() as tmp:
            fixture = SessionFixture(tmp)
            fixture.transcript(user_text('작업해 줘'), assistant_text('사용량 한도에 도달해 여기서 멈춥니다.'),
                               limit_notice(), {'type': 'system', 'subtype': 'turn_duration'})

            limited = ended_with_limit_error(fixture.home / 'projects', SESSION)

            self.assertTrue(limited)

    def test_user_message_after_limit_error_is_not_a_limit_stop(self):
        """한도 오류 뒤에 사용자가 이미 다시 입력했으면 멈춘 세션으로 보지 않는다."""
        with tempfile.TemporaryDirectory() as tmp:
            # given
            fixture = SessionFixture(tmp)
            fixture.transcript(limit_error(), user_text('이어서 해줘'))
            # when
            limited = ended_with_limit_error(fixture.home / 'projects', SESSION)
            # then
            self.assertFalse(limited)

    def test_task_notifications_after_limit_error_keep_the_limit_stop(self):
        """한도 오류 뒤에 백그라운드 작업 알림만 쌓였으면 사용자가 입력한 것이 아니므로 한도에 멈춘 세션으로 본다."""
        with tempfile.TemporaryDirectory() as tmp:
            # given
            fixture = SessionFixture(tmp)
            fixture.transcript(user_text('작업해 줘'), limit_error(), task_notification())
            # when
            limited = ended_with_limit_error(fixture.home / 'projects', SESSION)
            # then
            self.assertTrue(limited)


class LiveSessionTests(unittest.TestCase):
    def test_reused_pid_is_not_a_live_session(self):
        """등록된 pid를 다른 프로세스가 재사용 중이면(시작 시각이 다르면) 세션으로 보지 않는다."""
        with tempfile.TemporaryDirectory() as tmp:
            # given
            fixture = SessionFixture(tmp)
            # ps가 같은 pid의 다른 시작 시각을 알린다. returncode를 비워 두면 Mock이 참이라 ps 실패 경로로 가서,
            # 이 Mac에서 pid 101이 살아 있는지에 따라 결과가 바뀌었다(12-07 Chrome 도우미가 101을 씀).
            runner = Mock(return_value=Mock(stdout='Sat Nov 14 01:00:00 2026\n', returncode=0))
            # when
            session = live_session(fixture.home, SESSION, runner)
            # then
            self.assertIsNone(session)


class SwitchRecordTests(unittest.TestCase):
    def test_recent_switch_is_pending(self):
        """기록된 전환이 재시작 기간 안이면 그 전환 시각을 돌려준다."""
        with tempfile.TemporaryDirectory() as tmp:
            # given
            state = State(Path(tmp) / 'state')
            record_switch(state, SWITCHED_AT)
            # when
            since = switch_pending(state, SWITCHED_AT + 60)
            # then
            self.assertEqual(since, SWITCHED_AT)

    def test_old_switch_is_not_pending(self):
        """재시작 기간이 지난 전환은 남은 세션을 토큰 만료 때 넘어오게 두고 무시한다."""
        with tempfile.TemporaryDirectory() as tmp:
            # given
            state = State(Path(tmp) / 'state')
            record_switch(state, SWITCHED_AT)
            # when
            since = switch_pending(state, SWITCHED_AT + REFRESH_WINDOW_SECONDS + 1)
            # then
            self.assertIsNone(since)

    def test_switch_stays_pending_while_old_access_tokens_live(self):
        """전환 직전에 받은 액세스 토큰은 8시간 유효해 세션이 그때까지 예전 계정을 쓰므로, 전환 7시간 뒤에 끝난 턴도 재시작 대상이다."""
        with tempfile.TemporaryDirectory() as tmp:
            # given
            state = State(Path(tmp) / 'state')
            record_switch(state, SWITCHED_AT)
            # when
            since = switch_pending(state, SWITCHED_AT + 7 * 3600)
            # then
            self.assertEqual(since, SWITCHED_AT)


class SelfRestartTests(unittest.TestCase):
    def test_initial_failed_ps_does_not_mean_the_session_exited(self):
        """첫 ps 실패도 살아 있는 세션의 종료로 판단하지 않고 다음 확인에서 재시도한다."""
        fixture = self.fixture()
        normal = FakeRunner(fixture)
        failed = [False]
        def runner(argv, **kwargs):
            if argv[0] == '/bin/ps' and not failed[0]:
                failed[0] = True
                return Mock(returncode=1, stdout='')
            return normal(argv, **kwargs)
        with patch('refresh.os.kill'):
            outcome = fixture.restart(runner).run()
        self.assertEqual(outcome, 'restarted')
        self.assertEqual(normal.typed, ['/restart'])

    def test_exited_session_stops_helper_without_waiting_eight_hours(self):
        """한도 오류 기록이 남아 있어도 세션 프로세스가 종료되면 도우미도 끝난다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        normal = FakeRunner(fixture, children='201 101 /bin/zsh\n')
        exited = [False]
        def exit_session():
            exited[0] = True
            (fixture.home / 'sessions' / '101.json').unlink()
        def runner(argv, **kwargs):
            if exited[0] and argv[0] == '/bin/ps':
                return Mock(returncode=1, stdout='')
            return normal(argv, **kwargs)
        started = fixture.clock()
        fixture.clock.at(started + 10, exit_session)

        with patch('os.kill', side_effect=ProcessLookupError):
            outcome = fixture.restart(runner).run()

        self.assertEqual(outcome, 'session_ended:gone')
        self.assertLess(fixture.clock() - started, 60)
        self.assertEqual(normal.typed, [])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # A child in a fake process table holds a task's output file, as a Bash task shell does.
        stdio = patch('macos.has_stream_stdio', return_value=False)
        stdio.start()
        self.addCleanup(stdio.stop)
        # The fixture's PID 101 can belong to a real cmux session on the test host.
        strings = patch('macos.process_strings', side_effect=ProcessLookupError)
        strings.start()
        self.addCleanup(strings.stop)

    def fixture(self, **kwargs):
        fixture = SessionFixture(self.tmp.name, **kwargs)
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('정리해 줘'))
        return fixture

    def test_session_started_before_the_switch_needs_a_restart(self):
        """전환 전에 시작된 세션은 옛 계정 토큰을 들고 있으므로 재시작 대상이다."""
        # given
        fixture = self.fixture()
        # when
        needed = fixture.restart(FakeRunner(fixture)).needed()
        # then
        self.assertTrue(needed)

    def test_session_started_after_the_switch_needs_no_restart(self):
        """전환 뒤에 시작됐거나 이미 다시 뜬 세션은 새 계정이므로 재시작하지 않는다."""
        # given
        fixture = self.fixture(started_at=SWITCHED_AT + 30)
        # when
        needed = fixture.restart(FakeRunner(fixture)).needed()
        # then
        self.assertFalse(needed)

    def test_idle_session_is_restarted_with_the_builtin_command(self):
        """쉬는 세션에는 자기 cmux 창의 빈 입력창으로 `/restart`와 Enter를 넣는다."""
        # given
        fixture = self.fixture()
        runner = FakeRunner(fixture)
        # when
        outcome = fixture.restart(runner).run()
        # then
        self.assertEqual((outcome, runner.typed), ('restarted', ['/restart']))

    def test_unfinished_tool_turn_continues_once_in_the_same_conversation(self):
        fixture = self.fixture()
        fixture.transcript({'uuid': 'last-tool', 'type': 'assistant', 'message': {'stop_reason': 'tool_use'}})
        runner = FakeRunner(fixture)
        self.assertEqual(fixture.restart(runner).run(), 'restarted_and_continued')
        self.assertEqual(runner.typed, ['/restart', CONTINUE_PROMPT])

    def test_a_cut_turn_or_a_waiting_request_continues_also_behind_a_compaction_summary(self):
        """연결이 끊긴 턴과 답을 받지 못한 요청은 재시작 뒤 이어서 하라고 넣는다. 그 뒤에 압축 요약이 붙어도 요약 앞의 항목으로 판단한다."""
        waiting = dict(user_text('작업해 줘'), uuid='u1')
        for entries in ([user_text('작업해 줘'), interruption('connection_failed')], [waiting],
                        [assistant_text('끝났습니다.'), waiting, *compaction()]):
            with self.subTest(entries=entries):
                fixture = SessionFixture(Path(self.tmp.name) / str(len(os.listdir(self.tmp.name))))
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(*entries)
                runner = FakeRunner(fixture)

                outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.typed), ('restarted_and_continued', ['/restart', CONTINUE_PROMPT]))

    def test_a_turn_that_ended_before_a_compaction_or_the_user_stopped_gets_no_continue(self):
        """11-28~30 전환에서 이어하기를 받은 9개 중 8개는 끝난 턴 뒤 쉬는 동안 압축된 대화였고, 하나는 사용자가 Esc로 멈춘 대화였다. 둘 다 `/restart`만 넣는다."""
        rejected = {'type': 'user', 'message': {'role': 'user', 'content': [
            {'type': 'tool_result', 'content': "The user doesn't want to proceed with this tool use."}]}}
        answering = {'type': 'assistant', 'message': {'role': 'assistant', 'stop_reason': None,
                                                      'content': [{'type': 'text', 'text': '확인하겠습니다.'}]}}
        for entries in ([user_text('작업해 줘'), assistant_text('끝났습니다.'), *compaction()],
                        [user_text('작업해 줘'), tool_call(), rejected, user_stop('[Request interrupted by user for tool use]')],
                        [user_text('작업해 줘'), answering, user_stop(), task_notification()]):
            with self.subTest(entries=entries):
                fixture = SessionFixture(Path(self.tmp.name) / str(len(os.listdir(self.tmp.name))))
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(*entries)
                runner = FakeRunner(fixture)

                outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.typed), ('restarted', ['/restart']))

    def test_a_restarted_session_asked_which_account_takes_dont_ask_again_and_then_the_continue(self):
        """12-10 10:00: 03:02 전환 전 계정으로 시작한 세션이 보내지 못한 턴 뒤 `/restart`로 다시 뜨자 Claude Code 2.1.341이 어느 계정으로 이어 갈지 묻는 창을 띄우고 멈췄다. 도우미는 그 창에서 「Continue, and don't ask again」만 골라 두고 보내지 못한 턴을 이어 가게 한다."""
        fixture = self.fixture()
        fixture.transcript(user_text('작업해 줘'), owner_refused())
        runner = OwnerQuestionRunner(fixture, at_restart=True)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('restarted_and_continued', [DONT_ASK_AGAIN_CHOICE, 'Continue'], OWNER_KEYS,
                          ['/restart', CONTINUE_PROMPT]))

    def test_a_restarted_session_whose_question_offers_no_dont_ask_again_is_left_to_the_user(self):
        """창에 「Continue, and don't ask again」이 없으면 다른 선택지를 고르지 않고 이유를 결과와 진행 기록에 남기며, 1분 점검도 그 세션에 도우미를 다시 띄우지 않는다."""
        fixture = self.fixture()
        fixture.transcript(user_text('작업해 줘'), owner_refused())
        runner = OwnerQuestionRunner(fixture, choices=OWNER_CHOICES[:3], at_restart=True)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('restart_refused:session_owner', [], [], ['/restart']))
        self.assertEqual(found_by_sweep(fixture), [])

    def test_a_restarted_session_asked_how_to_resume_takes_the_full_session(self):
        """12-27 16:36 전환이 다시 띄운 세션이 이어하기 선택창에서 22분 멈췄고, 도우미는 창이 뜨기 전에 끝났다."""
        turns = {'finished': ((user_text('작업해 줘'), assistant_text('끝')), 'restarted', []),
                 'cut': ((user_text('작업해 줘'), tool_call()), 'restarted_and_continued', [CONTINUE_PROMPT])}
        for (turn, (entries, expected, continued)), hint, opens_after in itertools.product(
                turns.items(), ((), CONFIRM_HINT_LINES), (0, 2)):
            with self.subTest(turn=turn, hint=bool(hint), opens_after=opens_after):
                fixture = SessionFixture(Path(self.tmp.name) / f'{turn}-{len(hint)}-{opens_after}')
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(*entries)
                runner = ResumeQuestionRunner(fixture, hint=hint, opens_after=opens_after)

                outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                                 (expected, [RESUME_AS_IS], ['down', 'enter'], ['/restart', *continued]))

    def test_a_resume_question_without_the_full_session_is_left_to_the_user(self):
        fixture = self.fixture()
        fixture.transcript(user_text('작업해 줘'), assistant_text('끝'))
        runner = ResumeQuestionRunner(fixture, choices=(RESUME_CHOICES[0], RESUME_CHOICES[2]))

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.pressed, runner.typed), ('restart_refused:resume_choice', [], ['/restart']))
        self.assertEqual(found_by_sweep(fixture), [])

    def test_a_restarted_session_left_at_an_unknown_dialog_is_logged_as_such(self):
        fixture = self.fixture()
        fixture.transcript(user_text('작업해 줘'), assistant_text('끝'))
        runner = QuestionRunner(fixture, [(lambda *_: question_above_another_dialog(resume_question(hint=('',))),
                                           RESUME_CHOICES, 0, None)], at_restart=True)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.pressed, runner.typed), ('restarted_dialog_open', [], ['/restart']))

    def test_interruption_and_account_handoff_share_one_submission_for_the_same_turn(self):
        from concurrent.futures import ThreadPoolExecutor
        fixture = self.fixture()
        runner = FakeRunner(fixture)
        def continue_turn(prompt):
            return fixture.restart(runner).type(prompt, once_for='interrupted-turn')
        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(continue_turn, (RESUME_PROMPT, CONTINUE_PROMPT)))
        self.assertCountEqual(outcomes, [True, False])
        self.assertEqual(len(runner.typed), 1)

    def test_a_terminal_other_than_cmux_restarts_the_session_the_same_way(self):
        """cmux가 아닌 터미널도 창 읽기와 한 번에 넣기를 구현하면 같은 흐름으로 세션을 다시 띄운다."""
        # given
        fixture = self.fixture()
        terminal = FakeTerminal(fixture)
        restart = SelfRestart(fixture.state, fixture.home, SESSION, 'pane-7', terminal, FakeRunner(fixture),
                              sleep=fixture.clock.sleep, clock=fixture.clock)
        # when
        outcome = restart.run()
        # then
        self.assertEqual((outcome, terminal.typed), ('restarted', [('pane-7', '/restart'), ('pane-7', 'Enter')]))

    def test_a_failed_screen_read_is_checked_again(self):
        """화면을 한 번 못 읽으면 아직 준비 안 된 것으로 보고 다시 본 뒤 `/restart`를 넣는다."""
        # given
        fixture = self.fixture()
        runner = FakeRunner(fixture)
        failures = [Mock(returncode=1, stdout='')]

        def flaky(argv, **kwargs):
            if argv[0] != '/bin/ps' and argv[1] == 'read-screen' and failures:
                return failures.pop()
            return runner(argv, **kwargs)
        # when
        outcome = fixture.restart(flaky).run()
        # then
        self.assertEqual((outcome, runner.typed, failures), ('restarted', ['/restart'], []))

    def test_busy_session_is_not_restarted(self):
        """작업 중인 세션은 기다리다가 시간이 지나도 끝나지 않으면 아무것도 넣지 않고 포기한다."""
        # given
        fixture = self.fixture(status='busy')
        runner = FakeRunner(fixture)
        # when
        outcome = fixture.restart(runner).run()
        # then
        self.assertEqual((outcome, runner.typed), ('not_ready', []))

    def test_session_with_a_background_shell_is_not_restarted(self):
        """자식 셸(백그라운드 Bash·Monitor)이 돌면 재시작이 그 작업을 끊으므로 넣지 않는다."""
        # given
        fixture = self.fixture()
        runner = FakeRunner(fixture, children='201 101 /bin/zsh\n')
        # when
        fixture.restart(runner).run()
        # then
        self.assertEqual(runner.typed, [])

    def test_an_exited_child_nobody_reaped_is_not_background_work(self):
        """끝났는데 거둬지지 않은 자식(<defunct>)은 일하지 않으므로 기다리지 않고 다시 띄운다(11-27 android 세션이 이것 때문에 12시간 멈춤)."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = FakeRunner(fixture, children='201 101 <defunct>\n')

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed), ('restarted_and_continued', ['/restart', CONTINUE_PROMPT]))

    def test_waiting_background_work_backs_off_process_snapshots(self):
        """오래 도는 작업은 전체 ps를 매 3초 반복하지 않고 점차 30초까지 늦춘다."""
        fixture = self.fixture()
        runner = Mock(wraps=FakeRunner(fixture, children='201 101 /bin/zsh\n'))

        outcome = fixture.restart(runner).run()

        self.assertEqual(outcome, 'not_ready')
        snapshots = [call for call in runner.call_args_list if '-ax' in call.args[0]]
        self.assertLessEqual(len(snapshots), 30)

    def test_a_waiting_helper_asks_ps_for_its_process_start_once_in_ten_minutes(self):
        """기다리는 도우미는 레지스트리가 같은 프로세스를 가리키는 동안 그 시작 시각을 30초마다 ps로 다시 묻지 않는다."""
        fixture = self.fixture()
        runner = Mock(wraps=FakeRunner(fixture, children='201 101 /bin/zsh\n'))

        outcome = fixture.restart(runner).run()

        self.assertEqual(outcome, 'not_ready')
        starts = [call for call in runner.call_args_list if call.args[0][:3] == ['/bin/ps', '-o', 'lstart=']]
        self.assertLessEqual(len(starts), 3)

    def test_a_limit_stop_with_a_draft_reads_the_screen_once_a_poll(self):
        """한도에 멈추고 10분이 지났는데 입력창에 초안이 있으면, 한 번의 확인에서 화면을 한 번만 읽는다(전에는 ready와 stalled가 같은 화면을 두 번 읽음)."""
        fixture = self.fixture()
        stopped_at = SWITCHED_AT + REFRESH_WINDOW_SECONDS + 60
        fixture.clock.now = stopped_at + TASK_GRACE_SECONDS + 1
        fixture.transcript(user_text('작업해 줘'), limit_error(at=stopped_at))
        runner = Mock(wraps=FakeRunner(fixture))
        runner._mock_wraps.screen_text = screen('❯ 아직 쓰는 중')

        outcome = fixture.restart(runner).run()

        reads = [call for call in runner.call_args_list if call.args[0][1:2] == ['read-screen']]
        polls = [call for call in runner.call_args_list if '-ax' in call.args[0]]
        self.assertEqual((outcome, len(reads)), ('continuation_deferred', len(polls)))

    def test_a_switch_or_a_turn_end_is_seen_within_seconds_while_the_helper_waits(self):
        """기다리는 도우미는 비싼 확인을 30초까지 늦춰도, 전환 기록과 세션 레지스트리 파일은 3초마다 보고 바뀌면 바로 확인한다(전에는 전환과 턴 끝을 최대 29초 늦게 봤다)."""
        for event in ('switch', 'turn_end'):
            with self.subTest(event=event):
                started = SWITCHED_AT + 30 if event == 'switch' else SWITCHED_AT - 600
                fixture = SessionFixture(Path(self.tmp.name) / event, status='busy', started_at=started)
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('작업해 줘'), limit_error() if event == 'switch' else user_text('정리해 줘'))
                happens = fixture.clock() + (25 if event == 'switch' else 8) * 60 + 7
                if event == 'switch':
                    fixture.register('waiting', started)
                    fixture.clock.at(happens, lambda: record_switch(fixture.state, happens))
                else:
                    fixture.clock.at(happens, lambda: fixture.register('idle', started))
                normal, typed_at = FakeRunner(fixture), []

                def runner(argv, **kwargs):
                    if argv[1:2] == ['send-key']:
                        typed_at.append(fixture.clock())
                    return normal(argv, **kwargs)

                fixture.restart(runner).run()

                self.assertEqual(normal.typed[0], '/restart')
                self.assertLessEqual(typed_at[0] - happens, 3)

    def test_limit_stopped_session_waits_for_background_work_that_ends_within_ten_minutes(self):
        """한도에 멈춘 뒤 10분 안에 끝나는 백그라운드 셸은 기다렸다가 `/restart`로 다시 띄우고 이어서 넣는다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error(at=fixture.clock()))
        runner = FakeRunner(fixture, children='201 101 /bin/zsh\n')
        shell_ends = fixture.clock() + 7 * 60
        fixture.clock.at(shell_ends, lambda: setattr(runner, 'children', ''))

        fixture.restart(runner).run()

        self.assertEqual(runner.typed, ['/restart', CONTINUE_PROMPT])
        self.assertGreater(fixture.started_at(), shell_ends)

    def test_a_limit_stopped_session_whose_children_talk_over_stdio_is_restarted_at_once(self):
        """12-01 22시: 이름에 mcp가 없는 플러그인 MCP 서버(`uv run …/example_broker.py`와 그 python)를 단 대화형 세션 11개가
        모두 작업 중으로 나왔다. 그러면 한도에 멈춘 세션은 10분 뒤 `/exit`로 나갔다 다시 뜬다. Claude Code와 fd 0과 1의
        소켓으로 이야기하는 자식은 작업이 아니므로 바로 `/restart`로 다시 띄우고 이어서 넣는다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error(at=fixture.clock()))
        runner = FakeRunner(fixture, children='202 101 uv\n203 202 python\n')

        with patch('macos.has_stream_stdio', side_effect=lambda pid: pid in (202, 203)):
            fixture.restart(runner).run()

        self.assertEqual(runner.typed, ['/restart', CONTINUE_PROMPT])

    def test_limit_stopped_session_with_endless_background_work_stops_it_and_resumes(self):
        """11-30 에뮬레이터 세션: 한도에 멈추고 10분이 지나도 백그라운드 셸이 돌면, 작업 중에는 거부되는 `/restart` 대신 `/exit`에서 그 작업을 멈추고 셸에서 같은 명령으로 다시 띄운 뒤 이어서 넣는다."""
        fixture = self.fixture(status='shell')
        stopped_at = fixture.clock()
        fixture.transcript(user_text('폰 써'), limit_error(at=stopped_at))
        runner = TaskStoppingRunner(fixture, children='201 101 /bin/zsh\n')

        with patch('macos.process_arguments', return_value=[CLAUDE, *HOOK_SETTINGS, '--resume', SESSION, *OPTIONS]):
            outcome = fixture.restart(runner).run()

        relaunch = shell_keys(shlex.join([CLAUDE, '--resume', SESSION, *HOOK_SETTINGS, *OPTIONS]))
        self.assertEqual((outcome, runner.typed, runner.pressed, runner.terminated),
                         ('restarted_and_continued', ['/exit', relaunch, CONTINUE_PROMPT], [], ['101']))
        self.assertGreaterEqual(fixture.started_at(pid=102), stopped_at + TASK_GRACE_SECONDS)
        self.assertLess(fixture.started_at(pid=102), stopped_at + 2 * TASK_GRACE_SECONDS)

    def test_the_exit_question_is_recognized_whatever_case_its_hint_has(self):
        """12-18 03:52 f80f69d1: 2.1.351은 `/exit` 질문 끝 안내를 「enter to confirm · esc to cancel」로 그린다. 대소문자와 관계없이 질문을 알아보고 작업을 멈춰 다시 띄운다."""
        question = stop_tasks_question().replace('Enter to confirm · Esc to cancel', 'enter to confirm · esc to cancel')
        fixture = self.fixture(status='shell')
        fixture.transcript(user_text('폰 써'), limit_error(at=fixture.clock()))
        runner = TaskStoppingRunner(fixture, children='201 101 /bin/zsh\n', question=question)

        with patch('macos.process_arguments', return_value=[CLAUDE, *HOOK_SETTINGS, '--resume', SESSION, *OPTIONS]):
            outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed[0], runner.terminated), ('restarted_and_continued', '/exit', ['101']))

    def test_receipt_of_a_limit_stopped_session_stops_endless_background_work_the_same_way(self):
        """앞선 도우미의 대기 기록을 이어받은 한도 멈춤 세션도 멈추고 10분이 지나도 백그라운드 셸이 돌면 그 작업을 멈추고 다시 띄워 이어서 넣는다."""
        fixture = self.fixture(status='shell')
        fixture.transcript(user_text('작업해 줘'), limit_error(at=fixture.clock()))
        runner = TaskStoppingRunner(fixture, children='201 101 /bin/zsh\n')
        restart = fixture.restart(runner)
        fixture.state.save(restart.receipt, {'phase': 'waiting', 'pid': 101, 'procStart': STARTED,
                                             'startedAt': int(fixture.started_at() * 1000),
                                             'since': SWITCHED_AT})

        with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]):
            outcome = restart.run()

        self.assertEqual((outcome, runner.typed[0], runner.terminated),
                         ('restarted_and_continued', '/exit', ['101']))

    def test_a_receipt_of_an_earlier_switch_does_not_hold_back_the_next_one(self):
        """11-30: 12:21 전환을 기다리던 도우미가 죽어 대기 기록에 옛 pid가 남아도, 15:00 전환의 도우미는 그 기록을 따르지 않고 지금 프로세스를 다시 띄운다."""
        fixture = self.fixture(started_at=SWITCHED_AT + 1800)
        restart = fixture.restart(FakeRunner(fixture))
        fixture.state.save(restart.receipt, {'phase': 'waiting', 'pid': 99, 'procStart': STARTED,
                                             'startedAt': int((SWITCHED_AT - 600) * 1000), 'since': SWITCHED_AT})
        record_switch(fixture.state, SWITCHED_AT + 3600)
        fixture.clock.now = SWITCHED_AT + 3600 + 60
        runner = FakeRunner(fixture)

        with patch('refresh.os.kill', side_effect=ProcessLookupError):
            outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed), ('restarted', ['/restart']))

    def test_a_receipt_whose_process_is_gone_hands_over_to_the_process_started_since(self):
        """11-27 7f8d991e: 앞선 도우미가 대기 기록(pid 101)을 남긴 채 끝나고 사용자가 세션을 새 프로세스(102)로 다시 띄우면, 다음 도우미는 끝난 101 대신 102를 보고 남은 한도 멈춤이나 끊긴 턴을 이어서 한다(전에는 턴마다 session_ended)."""
        tool = {'uuid': 'last-tool', 'type': 'assistant', 'message': {'stop_reason': 'tool_use'}}
        for entries, unfinished in (([user_text('작업해 줘'), limit_error()], None),
                                    ([user_text('작업해 줘'), tool], 'last-tool')):
            with self.subTest(unfinished=unfinished):
                fixture = SessionFixture(Path(self.tmp.name) / str(unfinished), status='waiting')
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(*entries)
                normal = FakeRunner(fixture)

                def runner(argv, **kwargs):
                    if argv[:3] == ['/bin/ps', '-o', 'lstart='] and argv[-1] == '101':
                        return Mock(returncode=1, stdout='')
                    return normal(argv, **kwargs)

                def kill(pid, signal):
                    if pid == 101:
                        raise ProcessLookupError(pid)

                restart = fixture.restart(runner)
                receipt = {'phase': 'waiting', 'pid': 101, 'procStart': STARTED, 'since': SWITCHED_AT,
                           'startedAt': int(fixture.started_at() * 1000), 'session_id': SESSION}
                fixture.state.save(restart.receipt, dict(receipt, unfinished=unfinished) if unfinished else receipt)
                (fixture.home / 'sessions' / '101.json').unlink()
                fixture.register('idle', SWITCHED_AT + 300, pid=102)
                fixture.clock.now = SWITCHED_AT + 400

                with patch('refresh.os.kill', side_effect=kill):
                    outcome = restart.run()

                self.assertEqual((outcome, normal.typed), ('restarted_and_continued', [CONTINUE_PROMPT]))

    def test_a_limit_stop_the_user_continues_while_waiting_ends_the_helper_and_says_so(self):
        """전환을 기다리던 한도 멈춤 세션에 사용자가 직접 이어서 입력하면 도우미는 끝나고, 결과에 그 이유(user_continued)를 남긴다."""
        fixture = self.fixture(status='waiting', started_at=SWITCHED_AT + 30)
        fixture.transcript(user_text('작업해 줘'), limit_error())
        fixture.clock.at(fixture.clock() + 60, lambda: fixture.note(user_text('계속해')))
        runner = FakeRunner(fixture)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed), ('session_ended:user_continued', []))

    def test_a_limit_stop_redraws_a_stale_status_and_checks_the_empty_box_again(self):
        fixture = self.fixture()
        fixture.transcript(user_text('계속'), limit_error(at=fixture.clock()))
        runner = RedrawRunner(fixture, screen())

        with patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE}):
            outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed), ('restarted_and_continued', ['\x0c', '/restart', CONTINUE_PROMPT]))
        self.assertLess(fixture.clock() - SWITCHED_AT, TASK_GRACE_SECONDS)

    def test_a_limit_notice_left_on_its_own_is_redrawn_before_continuing(self):
        fixture = self.fixture()
        fixture.clock.now = SWITCHED_AT + REFRESH_WINDOW_SECONDS + 1
        fixture.transcript(limit_error(at=fixture.clock() - 1000))
        runner = RedrawRunner(fixture, screen())
        runner.screen_text = "  ⎿  You've hit your weekly limit · resets Jan 6 at 6pm (Asia/Seoul)"

        with patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE}):
            result = fixture.restart(runner).run()

        self.assertEqual((result, runner.typed), ('continued_after_window', ['\x0c', CONTINUE_PROMPT]))

    def test_a_busy_session_gets_the_redraw_only_after_it_goes_idle(self):
        fixture = self.fixture(status='busy')
        fixture.transcript(limit_error(at=fixture.clock()))
        runner = RedrawRunner(fixture, screen())
        idle_at = fixture.clock() + 10
        fixture.clock.at(idle_at, lambda: fixture.register('idle', fixture.started_at()))

        with patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE}):
            result = fixture.restart(runner).run()

        self.assertEqual((result, runner.sent), ('restarted_and_continued', ['/restart', CONTINUE_PROMPT]))
        self.assertGreaterEqual(fixture.clock(), idle_at)

    def test_a_limit_redraw_never_submits_a_draft_or_repeats_on_a_bad_frame(self):
        for after in (screen('❯ 아직 작성 중'), screen(footer='partial frame')):
            with self.subTest(after=after), tempfile.TemporaryDirectory() as root:
                fixture = SessionFixture(root)
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(limit_error(at=fixture.clock()))
                runner = RedrawRunner(fixture, after)
                helper = fixture.restart(runner)
                helper.can_park = lambda waited: waited > refresh.PARK_SECONDS

                with patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE}), \
                        self.assertRaises(refresh.Parked):
                    helper.run()

                self.assertEqual((runner.typed, runner.sent), (['\x0c'], []))

    def test_no_redraw_over_user_input_another_process_or_a_custom_binding(self):
        for guard in ('draft', 'dialog', 'menu', 'blank', 'answer', 'busy', 'shell', 'background', 'other pane',
                      'binding', 'no limit'):
            with self.subTest(guard=guard), tempfile.TemporaryDirectory() as root:
                fixture = SessionFixture(root)
                record_switch(fixture.state, SWITCHED_AT)
                if guard == 'dialog':
                    fixture.register('idle', fixture.started_at(), waitingFor=refresh.OPEN_DIALOG)
                if guard == 'busy':
                    fixture.register('busy', fixture.started_at())
                if guard == 'binding':
                    (fixture.home / 'keybindings.json').write_text(json.dumps({
                        'bindings': [{'context': 'Chat', 'bindings': {'ctrl+l': 'command:help'}}]}))
                fixture.transcript(user_text('작업') if guard == 'no limit' else limit_error(at=fixture.clock()))
                runner = RedrawRunner(fixture, screen())
                if guard == 'draft':
                    runner.screen_text = screen('❯ draft')
                if guard == 'menu':
                    runner.screen_text = limit_menu()
                if guard == 'blank':
                    runner.screen_text = ''
                if guard == 'answer':
                    runner.screen_text = screen(footer='⏵⏵ auto mode on · esc to interrupt')
                if guard == 'shell':
                    runner.process = 'S+ /bin/zsh'
                if guard == 'background':
                    runner.process = 'S /usr/local/bin/claude'
                pane = 'another' if guard == 'other pane' else SURFACE
                helper = fixture.restart(runner)
                helper.can_park = lambda waited: waited > refresh.PARK_SECONDS

                with patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': pane}), \
                        self.assertRaises(refresh.Parked):
                    helper.run()

                self.assertEqual(runner.typed, [])

    def test_work_that_outlasts_the_window_ends_in_a_continue_without_a_restart(self):
        """재시작 기간이 끝나기 5분 전에 한도에 멈춘 세션은 기간이 지나도 백그라운드 셸이 돌면, 멈추고 10분 뒤 재시작 없이 이어하기만 넣는다.
        그때는 세션 토큰이 만료돼 다음 요청에서 바뀐 로그인을 읽고(11-25 ai봇), 넣은 글은 작업을 멈추지 않는다."""
        fixture = self.fixture()
        stopped_at = SWITCHED_AT + REFRESH_WINDOW_SECONDS - 300
        fixture.clock.now = stopped_at
        fixture.transcript(user_text('리뷰해 줘'), limit_error(at=stopped_at))
        runner = FakeRunner(fixture, children='201 101 /bin/zsh\n')

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed), ('continued_after_window', [CONTINUE_PROMPT]))
        self.assertGreaterEqual(fixture.clock(), stopped_at + TASK_GRACE_SECONDS)
        self.assertEqual(fixture.state.load_record(fixture.restart(runner).receipt)['phase'], outcome)

    def test_a_limit_stop_found_after_the_window_is_continued_once(self):
        """재시작 기간이 지난 뒤 한도 멈춤을 처음 보면 이어하기만 넣고, 그 뒤 또 멈춘 것에는 다시 넣지 않는다."""
        for entries, expected in (
                ([user_text('작업해 줘'), limit_error()],
                 ('continued_after_window', [CONTINUE_PROMPT])),
                ([user_text('작업해 줘'), limit_error(), user_text(CONTINUE_PROMPT), limit_error()],
                 ('continuation_already_tried', []))):
            with self.subTest(entries=len(entries)):
                fixture = SessionFixture(Path(self.tmp.name) / str(len(entries)))
                record_switch(fixture.state, SWITCHED_AT)
                fixture.clock.now = SWITCHED_AT + REFRESH_WINDOW_SECONDS + 60
                fixture.transcript(*entries)
                runner = FakeRunner(fixture)

                outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.typed), expected)

    def test_failed_process_snapshot_never_types_restart(self):
        """ps가 실패한 동안에는 작업 유무를 확정하지 않고 재시작을 보내지 않는다."""
        fixture = SessionFixture(self.tmp.name)
        record_switch(fixture.state, SWITCHED_AT)
        normal = FakeRunner(fixture)

        def runner(argv, **kwargs):
            if '-ax' in argv:
                return Mock(returncode=1, stdout='')
            return normal(argv, **kwargs)

        outcome = fixture.restart(runner).run()

        self.assertEqual(outcome, 'not_ready:CalledProcessError')
        self.assertEqual(normal.typed, [])

    def test_session_with_a_recently_written_subagent_is_not_restarted(self):
        """서브에이전트 기록이 계속 갱신되면 백그라운드 에이전트가 도는 것으로 보고 넣지 않는다."""
        # given
        fixture = self.fixture()
        fixture.subagent({}, written=SWITCHED_AT + 60 + READY_TIMEOUT_SECONDS)
        runner = FakeRunner(fixture)
        # when
        fixture.restart(runner).run()
        # then
        self.assertEqual(runner.typed, [])

    def test_limit_stopped_session_is_restarted_and_continued(self):
        """한도 오류로 멈춘 세션은 상태가 idle이 아니어도 다시 띄우고, 뜬 뒤 이어서 하라고 넣는다."""
        # given
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = FakeRunner(fixture)
        # when
        fixture.restart(runner).run()
        # then
        self.assertEqual(runner.typed, ['/restart', CONTINUE_PROMPT])

    def test_a_session_left_at_the_limit_menu_takes_stop_and_wait_and_is_restarted_and_continued(self):
        """12-10 15:00 전환 뒤 세 세션이 2.1.341 한도 선택창에 멈춰 다시 뜨지 않았다. 재시작을 기다리는 도우미는 그 창에서 「Stop and wait for limit to reset」만 골라 닫고, 다시 띄운 뒤 이어하기 지시를 넣는다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = LimitMenuRunner(fixture)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('restarted_and_continued', [STOP_AND_WAIT], ['enter'], ['/restart', CONTINUE_PROMPT]))

    def test_the_limit_menu_over_the_restarted_session_moves_up_to_stop_and_wait_and_then_continues(self):
        """다시 뜬 세션을 한도 선택창이 가리고 초점이 다른 선택지에 있으면 cmux의 위 키로 한 줄씩 옮겨 「Stop and wait for limit to reset」에서만 Enter를 누르고 이어하기 지시를 넣는다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = LimitMenuRunner(fixture, focus=2, at_restart=True)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('restarted_and_continued', [STOP_AND_WAIT], ['up', 'up', 'enter'], ['/restart', CONTINUE_PROMPT]))

    def test_a_limit_menu_without_stop_and_wait_is_left_to_the_user_and_logged_once(self):
        """한도 선택창에 「Stop and wait for limit to reset」이 없으면(사용 크레딧, 자동 이어 가기만 있음) 아무 키도 넣지 않고 이유를 결과에 남기며, 1분 점검도 그 세션에 도우미를 다시 띄우지 않는다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), dict(limit_error(), uuid='e0'))
        runner = LimitMenuRunner(fixture, choices=LIMIT_CHOICES[1:])

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed), ('restart_refused:limit_options', [], [], []))
        self.assertEqual(found_by_sweep(fixture), [])

    def test_another_question_under_a_quoted_limit_menu_gets_no_key(self):
        """대화에 한도 선택창을 옮겨 적은 세션이 다른 창(모델 선택)을 띄우면 그 창에는 아무 키도 넣지 않는다. 옮겨 적은 「❯ 1. Stop and wait for limit to reset」과 그 창의 초점 줄이 함께 보여 초점 줄이 하나가 아니다."""
        fixture = self.fixture(status='waiting')
        runner = QuestionRunner(fixture, [(model_picker_under_a_quoted_limit_menu, MODEL_CHOICES, 0, None)])

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed), ('not_ready', [], [], []))

    def test_a_limit_menu_drawn_again_without_stop_and_wait_after_a_key_gets_no_enter(self):
        """초점을 옮기는 사이 한도 선택창이 다시 그려져 「Stop and wait for limit to reset」이 사라지면, 초점이 그 자리로 왔어도 Enter를 누르지 않는다. 그 자리는 이제 「Switch to usage credits」다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), dict(limit_error(), uuid='e0'))
        runner = RedrawnLimitMenuRunner(fixture)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed), ('restart_refused:limit_options', [], ['up']))

    def test_a_limit_menu_drawn_away_late_after_enter_gets_no_second_enter(self):
        """Enter 뒤 Claude Code가 창을 7초 늦게 지우면 그사이의 다음 확인도 같은 창, 같은 초점을 읽는다. 그 화면에 Enter를 다시 누르면 창이 닫힌 뒤 입력창의 초안을 보낼 수 있어, 같은 화면에는 다시 누르지 않고 창이 사라진 뒤 다시 띄운다(12-10 리뷰 실험: 7초 지연에서 두 번째 Enter가 초안을 보냄)."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = LateDrawingLimitMenuRunner(fixture, late=7)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('restarted_and_continued', [STOP_AND_WAIT], ['enter'], ['/restart', CONTINUE_PROMPT]))

    def test_a_question_whose_focus_a_key_does_not_move_gets_no_second_key_and_is_left_to_the_user(self):
        """화살표를 눌러도 창의 초점이 30초 안에 옮겨지지 않으면 키를 다시 누르지 않고 그 창을 사용자에게 둔 뒤 이유를 남긴다. 1분 점검도 그 멈춤에 도우미를 다시 띄우지 않는다. 상한이 없던 1.3.7은 가짜 cmux에서 전환 뒤 16시간(재시작 기다림과 이어 가기 기다림) 동안 키를 1744번 눌렀다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), dict(limit_error(), uuid='e0'))
        runner = StuckFocusLimitMenuRunner(fixture)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('restart_refused:limit_options:focus_unmoved', [], ['up'], []))
        self.assertEqual(found_by_sweep(fixture), [])

    def test_keys_drawn_late_get_no_second_key_that_would_pass_stop_and_wait(self):
        """Claude Code가 키를 순서대로 받되 늦게 그려도, 도우미는 키가 그려질 때까지 그 창에 다음 키를 누르지 않아 「Stop and wait for limit to reset」만 고른다. 옮기기 전 화면에 위 키를 또 누르면 그 위의 선택지(「Switch to usage credits」)가 초점을 받고 Enter가 그것을 골랐다(12-10 Codex 교차 검증 재현: 7초). 25초 늦게 그려도 30초 안이라 창을 사용자에게 넘기지 않는다."""
        for late in (7, 25):
            with self.subTest(late=late):
                fixture = SessionFixture(Path(self.tmp.name) / str(late), status='waiting')
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('정리해 줘'))
                fixture.transcript(user_text('작업해 줘'), limit_error())
                runner = LateDrawnKeysLimitMenuRunner(
                    fixture, choices=(LIMIT_CHOICES[2], STOP_AND_WAIT, LIMIT_CHOICES[1]), focus=2, late=late)

                outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                                 ('restarted_and_continued', [STOP_AND_WAIT], ['up', 'enter'],
                                  ['/restart', CONTINUE_PROMPT]))

    def test_another_helper_of_the_pane_presses_no_key_on_a_question_before_the_first_helpers_key_is_drawn(self):
        """같은 창의 두 도우미(재시작과 이어하기 등)는 창의 키 잠금으로 차례를 지킨다. 앞 도우미는 자기 키가 그려질 때까지 잠금을 쥐어, 뒤 도우미가 아직 그려지지 않은 화면에 키를 누르지 않는다. 1.3.5~1.3.9는 앞 도우미가 3초 뒤 잠금을 놓아, 계정 창의 Enter가 7초 늦게 그려지면 뒤 도우미가 옛 계정 창에 Enter를 눌러 확인 창의 「Go Back」을 골랐고, 한도 선택창이면 닫힌 창 아래 입력창에 Enter를 넣었다(12-10 관점 리뷰 재현)."""
        cases = (('owner', LateDrawnKeysOwnerQuestionRunner, OWNER_KEYS, [DONT_ASK_AGAIN_CHOICE, 'Continue']),
                 ('limit', LateDrawnKeysLimitMenuRunner, ['enter'], [STOP_AND_WAIT]))
        for name, make, keys, chosen in cases:
            with self.subTest(question=name):
                fixture = SessionFixture(Path(self.tmp.name) / name)
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('정리해 줘'))
                runner = make(fixture, late=7)
                first, second = fixture.restart(runner), fixture.restart(runner)
                looks, sleep = [], first.sleep

                def first_sleeps(seconds):
                    sleep(seconds)
                    if not fixture.state.lock_held('restart-input-' + refresh.session_key(SURFACE)):
                        looks.append(second.answered_question(refresh.QUESTIONS))

                first.sleep = first_sleeps

                first.run()

                self.assertEqual((runner.pressed, runner.chosen), (keys, chosen))
                self.assertNotIn(True, looks)

    def test_a_limit_menu_asked_again_after_the_first_one_closed_takes_stop_and_wait_again(self):
        """Enter 뒤 한도 선택창이 사라진 화면을 본 뒤 같은 모양의 창이 다시 뜨면 그것은 새 창이라 「Stop and wait for limit to reset」을 다시 고르고 재시작과 이어하기를 이어 간다. 1.3.5~1.3.9는 사라진 화면을 보고도 앞 창을 기억해 새 창을 건너뛰었다(12-10 Codex 교차 검증 재현)."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = LimitMenuAskedAgainRunner(fixture)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('restarted_and_continued', [STOP_AND_WAIT] * 2, ['enter'] * 2, ['/restart', CONTINUE_PROMPT]))

    def test_an_enter_drawn_late_is_waited_for_before_the_wait_can_be_left_to_the_watcher(self):
        """Enter가 20초 늦게 그려져도 도우미는 그 사이 기다림을 감시에 맡기지 않고 창이 사라질 때까지 기다린 뒤 재시작하고 이어하기를 넣는다. 맡겼다면 감시가 띄운 새 도우미가 그 Enter를 모른 채 아직 지워지지 않은 창에 Enter를 다시 눌러 입력창의 초안을 보낼 수 있었다(12-10 리뷰)."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = LateDrawingLimitMenuRunner(fixture, late=20)
        helper, undrawn_at_park = fixture.restart(runner), []
        helper.can_park = lambda waited: undrawn_at_park.append(runner.drawn_at is not None)

        outcome = helper.run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('restarted_and_continued', [STOP_AND_WAIT], ['enter'], ['/restart', CONTINUE_PROMPT]))
        self.assertNotIn(True, undrawn_at_park)

    def test_an_enter_not_drawn_within_thirty_seconds_gets_no_second_enter_and_is_left_to_the_user(self):
        """Enter 뒤 30초가 지나도 창이 그대로면 Enter를 다시 누르지 않고 그 창을 사용자에게 둔 뒤 이유를 남긴다. 다시 누르면 늦게 그려질 창이 닫힌 뒤 그 Enter가 입력창의 초안을 보낼 수 있다. 1분 점검도 그 멈춤에 도우미를 다시 띄우지 않는다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), dict(limit_error(), uuid='e0'))
        runner = LateDrawingLimitMenuRunner(fixture, late=refresh.PARK_SECONDS + 60)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('restart_refused:limit_options:enter_undrawn', [STOP_AND_WAIT], ['enter'], []))
        self.assertEqual(found_by_sweep(fixture), [])

    def test_an_enter_cmux_did_not_confirm_counts_as_pressed(self):
        """cmux가 Enter에 제때 답하지 않으면 그 Enter는 들어갔을 수 있다. 도우미는 그 Enter를 누른 것으로 보고 화면이 그릴 때까지 기다린다. 들어갔으면 재시작과 이어하기를 이어 가고, 30초 안에 화면이 그대로면 그 창을 사용자에게 둔다. 1.3.9까지는 도우미가 error:OSError로 끝나 1분 점검이 띄운 새 도우미가 아직 그려지지 않은 창에 Enter를 다시 누를 수 있었다(12-10 관점 리뷰 재현: 확인 창의 「Go Back」)."""
        for taken, expected in ((True, ('restarted_and_continued', [STOP_AND_WAIT], ['enter'],
                                        ['/restart', CONTINUE_PROMPT])),
                                (False, ('restart_refused:limit_options:enter_undrawn', [], ['lost enter'], []))):
            with self.subTest(taken=taken):
                fixture = SessionFixture(Path(self.tmp.name) / str(taken), status='waiting')
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('정리해 줘'))
                fixture.transcript(user_text('작업해 줘'), dict(limit_error(), uuid='e0'))
                runner = TimedOutEnterLimitMenuRunner(fixture, taken)

                outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed), expected)
                if not taken:
                    self.assertEqual(found_by_sweep(fixture), [])

    def test_a_switch_helper_answers_a_question_only_while_the_session_holds_the_foreground(self):
        """감시가 띄운 전환 도우미는 세션 프로세스가 터미널의 앞에 있을 때만 창에 키를 넣는다. Claude Code가 멈춰(Ctrl-Z) 셸이 앞에 있으면 아래 키와 Enter가 셸 기록의 명령을 실행할 수 있어 아무 키도 넣지 않는다."""
        for state, expected in (('T', ('not_ready', [], [])), ('S+', ('restarted', OWNER_KEYS, ['/restart']))):
            with self.subTest(state=state):
                fixture = SessionFixture(Path(self.tmp.name) / state)
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('정리해 줘'))
                runner = OwnerQuestionRunner(fixture)

                def run(argv, **kwargs):
                    if argv[:3] == ['/bin/ps', '-o', 'stat=,comm=']:
                        return Mock(returncode=0, stdout=f'{state} claude\n')
                    return runner(argv, **kwargs)

                helper = fixture.restart(run)
                helper.require_foreground = True

                outcome = helper.run()

                self.assertEqual((outcome, runner.pressed, runner.typed), expected)

    def test_a_limit_menu_a_narrow_pane_wraps_still_takes_stop_and_wait(self):
        """좁은 창이 「Stop and wait for limit to reset」을 접어 그려도 첫 줄로 그 선택지를 찾는다."""
        screen = '\n'.join(['▔' * 40, '  What do you want to do?', '',
                            *choice_lines(LIMIT_CHOICES, 1, numbered=True, width=20), '', '  enter to confirm · esc to cancel'])

        self.assertEqual(refresh.question(screen)[1:], (1, 0))

    def test_the_limit_menu_stays_with_the_user_until_a_switch_comes(self):
        """전환보다 먼저 한도에 멈춰 선택창이 뜬 세션은 전환을 기다리는 동안 선택창을 사용자에게 두고, 전환이 온 뒤에야 「Stop and wait for limit to reset」을 골라 다시 띄운다."""
        fixture = self.fixture(status='waiting', started_at=SWITCHED_AT + 30)
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = LimitMenuRunner(fixture)
        next_switch = fixture.clock() + 9 * 60
        keys_before_the_switch = []
        fixture.clock.at(next_switch - 1, lambda: keys_before_the_switch.extend(runner.pressed))
        fixture.clock.at(next_switch, lambda: record_switch(fixture.state, next_switch))

        outcome = fixture.restart(runner).run()

        self.assertEqual((keys_before_the_switch, outcome, runner.pressed, runner.typed),
                         ([], 'restarted_and_continued', ['enter'], ['/restart', CONTINUE_PROMPT]))

    def test_a_limit_menu_over_a_cut_turn_or_a_put_off_continue_stays_with_the_user(self):
        """끊긴 턴의 이어하기 도우미와 재시작 뒤 미룬 이어하기를 기다리는 도우미는 전환 없이 기다리므로 한도 선택창을 사용자에게 둔다. 고르고 닫아도 한도에 걸린 계정 그대로라 이어 갈 수 없고, 그 창은 다음 전환의 재시작 도우미가 고른다."""
        for case, expected in (('resume', 'resume_not_ready'), ('deferred', 'continuation_deferred')):
            with self.subTest(case):
                if case == 'resume':
                    fixture = SessionFixture(Path(self.tmp.name) / case)
                    fixture.transcript(user_text('작업해 줘'), interruption())
                else:
                    fixture = deferred_continue_fixture(Path(self.tmp.name) / case)
                runner = LimitMenuRunner(fixture)
                helper = fixture.restart(runner)

                outcome = helper.resume() if case == 'resume' else helper.run()

                self.assertEqual((outcome, runner.pressed, runner.typed), (expected, [], []))

    def test_session_stopped_at_a_limit_before_the_switch_waits_for_it(self):
        """다음 전환보다 먼저 한도에 멈춘 세션은 전환기가 다음 조회(최대 9분 뒤)에서 계정을 바꿀 때까지 기다렸다가 다시 띄우고 이어서 넣는다."""
        # given
        fixture = self.fixture(status='waiting', started_at=SWITCHED_AT + 30)
        fixture.transcript(user_text('작업해 줘'), limit_error())
        next_switch = fixture.clock() + 9 * 60
        fixture.clock.at(next_switch, lambda: record_switch(fixture.state, next_switch))
        runner = FakeRunner(fixture)
        # when
        fixture.restart(runner).run()
        # then
        self.assertEqual(runner.typed, ['/restart', CONTINUE_PROMPT])
        self.assertGreater(fixture.started_at(), next_switch)

    def test_a_limit_stop_from_before_the_process_started_after_the_switch_is_continued_now(self):
        """전환 뒤 새 계정으로 다시 뜬 세션(재시작 뒤 이어하기가 미뤄졌거나, 사용자나 cmux가 다시 띄움)의 대화 기록이 그 전 프로세스의 한도 오류로 끝나 있으면, 새 전환을 기다리지 않고 이어하기를 한 번 넣는다. 2.1.333은 재시작 때 한도 해제 뒤 자체 이어하기도 취소한다."""
        for refused in (False, True):
            with self.subTest(refused=refused):
                fixture = SessionFixture(Path(self.tmp.name) / str(refused), status='waiting',
                                         started_at=SWITCHED_AT + 300)
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('작업해 줘'), limit_error(at=SWITCHED_AT - 100))
                fixture.clock.now = SWITCHED_AT + 400
                runner = FakeRunner(fixture)
                restart = fixture.restart(runner)
                if refused:  # the helper before could not restart the old process; the user did
                    fixture.state.save(restart.receipt, {'phase': 'restart_refused', 'since': SWITCHED_AT,
                                                         'session_id': SESSION})

                outcome = restart.run()

                self.assertEqual((outcome, runner.typed), ('continued_after_restart', [CONTINUE_PROMPT]))

    def test_a_switch_while_a_limit_stop_waits_for_its_continue_restarts_the_session_for_it_first(self):
        """한도 멈춤의 이어하기를 재시작 없이 넣으려고 기다리는 동안(전환 뒤 다시 뜬 세션, 기간이 지난 세션) 새 전환이 오면, 그 세션을 맡은 이 도우미 때문에 새 전환의 분배가 세션을 건너뛴다. 도우미는 기다림을 끝내고 새 전환으로 다시 띄운 뒤 이어서 넣어, 이어간 턴이 새 계정으로 돈다."""
        stopped_at = SWITCHED_AT + REFRESH_WINDOW_SECONDS - 300
        for case, started_at, stop, now in (
                ('restarted', SWITCHED_AT + 300, SWITCHED_AT - 100, SWITCHED_AT + 400),
                ('window', SWITCHED_AT - 600, stopped_at, stopped_at)):
            with self.subTest(case=case):
                fixture = SessionFixture(Path(self.tmp.name) / case, status='waiting', started_at=started_at)
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('작업해 줘'), limit_error(at=stop))
                fixture.clock.now = now
                runner = FakeRunner(fixture, children='201 101 /bin/zsh\n' if case == 'window' else '')
                runner.screen_text = screen('❯ 잠깐') if case == 'restarted' else screen()
                next_switch = now + 450

                def switch_and_free_the_session():
                    record_switch(fixture.state, next_switch)
                    runner.children, runner.screen_text = '', screen()

                fixture.clock.at(next_switch, switch_and_free_the_session)

                outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.typed),
                                 ('restarted_and_continued', ['/restart', CONTINUE_PROMPT]))
                self.assertGreater(fixture.started_at(), next_switch)

    def test_limit_stopped_session_without_a_switch_is_left_alone(self):
        """한도에 멈췄어도 전환이 끝내 오지 않으면(두 계정 모두 한도 등) 다시 띄워도 같은 계정이므로 아무것도 넣지 않는다."""
        # given
        fixture = self.fixture(status='waiting', started_at=SWITCHED_AT + 30)
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = FakeRunner(fixture)
        # when
        outcome = fixture.restart(runner).run()
        # then
        self.assertEqual((outcome, runner.typed), ('no_switch', []))

    def test_a_task_under_caffeinate_or_one_its_shell_execs_is_running_work(self):
        """caffeinate 밑의 작업 셸과, 작업 셸이 exec해 작업 출력 파일을 그대로 쥔 명령은 실행 중인 작업이다."""
        fixture = self.fixture()
        from refresh import background_work
        for tree in ({101: [(202, 'caffeinate')], 202: [(203, 'sh')]}, {101: [(202, 'convert')]}):
            self.assertTrue(background_work({'pid': 101, 'sessionId': SESSION}, tree,
                                           fixture.home / 'projects', fixture.clock()))

    def test_the_git_fsmonitor_claude_code_keeps_is_not_running_work(self):
        """12-18 00:57 전환 뒤 82458391: Claude Code가 세션 내내 두는 `git fsmonitor--daemon run` 셸은 작업이 아니다. 그것만 남은 세션은 조용하고, Bash 작업 셸이 함께 돌면 여전히 작업이 있다."""
        fixture = self.fixture()
        from refresh import background_work
        fsmonitor = ['/bin/sh', '-c', 'exec 3<&0; "$@" & watcher=$!; (read -r _ <&3; kill 0) & stopper=$!; '
                     'wait $watcher; kill $stopper', 'sh', '/opt/homebrew/bin/git', '-c', 'core.fsmonitor=',
                     'fsmonitor--daemon', 'run']
        task = ['/bin/zsh', '-c', 'source snapshot.sh && eval "adb logcat" < /dev/null']
        arguments = {202: fsmonitor, 203: task}

        with patch('macos.process_arguments', side_effect=lambda pid: arguments[pid]):
            for children, working in (([(202, 'sh')], False), ([(202, 'sh'), (203, 'zsh')], True)):
                with self.subTest(children=children):
                    self.assertEqual(background_work({'pid': 101, 'sessionId': SESSION}, {101: children},
                                                     fixture.home / 'projects', fixture.clock()), working)

    def test_a_refused_restart_exits_and_resumes_the_session_with_its_own_command(self):
        """한도에 멈춘 세션이 `/restart`를 모르는 명령으로 거부하면, `/exit`로 나간 뒤 그 zsh에 쓰던 줄을 push-line(ESC q)으로 비켜 두고 세션이 처음 받은 명령 그대로 다시 띄운 뒤 이어서 넣는다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = RefusingRunner(fixture)

        with patch('macos.process_arguments', return_value=[CLAUDE, *HOOK_SETTINGS, '--resume', SESSION, *OPTIONS]):
            outcome = fixture.restart(runner).run()

        relaunch = shell_keys(shlex.join([CLAUDE, '--resume', SESSION, *HOOK_SETTINGS, *OPTIONS]))
        self.assertTrue(relaunch.startswith('\x1bq ' + CLAUDE))  # zsh hist_ignore_space keeps it out of the history
        self.assertEqual((outcome, runner.typed),
                         ('restarted_and_continued', ['/restart', '/exit', relaunch, CONTINUE_PROMPT]))

    def test_a_refused_restart_the_helper_cannot_relaunch_is_left_to_the_user(self):
        """zsh에서 뜬 세션이 아니거나(bash는 쓰던 줄을 비켜 둘 키가 없다) 새 프로세스로 옮길 수 없는 옵션이 있으면 `/exit`를 넣지 않고 거부로 남기며, 같은 전환에서는 `/restart`를 다시 넣지 않는다."""
        for shell, arguments in (('cmux', [CLAUDE, '--resume', SESSION, *OPTIONS]),
                                 ('-bash', [CLAUDE, '--resume', SESSION, *OPTIONS]),
                                 ('-zsh', [CLAUDE, '--settings', '/custom/settings.json', *OPTIONS])):
            with self.subTest(shell=shell, arguments=arguments):
                fixture = SessionFixture(Path(self.tmp.name) / shell)
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('작업해 줘'), limit_error())
                runner = RefusingRunner(fixture, shell=shell)

                with patch('macos.process_arguments', return_value=arguments):
                    outcomes = [fixture.restart(runner).run() for _ in range(2)]

                self.assertEqual((outcomes, runner.typed), (['restart_refused:not_relaunchable'] * 2, ['/restart']))

    def test_a_restart_claude_code_refuses_or_ignores_ends_by_its_reason(self):
        """2.1.333이 `/restart`를 거부한 이유대로 처리한다. 모르는 명령이거나 2분 동안 아무 답이 없으면 셸에서 다시 띄우고, 보이지 않는 작업이 돌면 그 작업처럼 기다리며, Remote Control 연결은 사용자에게 둔다."""
        relaunch = shell_keys(shlex.join([CLAUDE, '--resume', SESSION, *OPTIONS]))
        for note, expected in ((UNKNOWN_COMMAND, ('restarted', ['/restart', '/exit', relaunch])),
                               (None, ('restarted', ['/restart', '/exit', relaunch])),
                               (BACKGROUND_WORK, ('not_ready:background_work', ['/restart'])),
                               (REMOTE_CONTROL, ('restart_refused:remote_control', ['/restart']))):
            with self.subTest(note=note):
                fixture = SessionFixture(Path(self.tmp.name) / str(len(os.listdir(self.tmp.name))))
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('정리해 줘'))
                runner = RefusingRunner(fixture, note=note)

                with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]):
                    outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.typed), expected)

    def test_a_refusal_for_running_work_holds_back_the_next_restart_until_the_model_answers(self):
        """보이지 않는 작업 때문에 거부되면 그 거부 기록이 남은 동안 다음 도우미도 `/restart`를 다시 넣지 않는다(전에는 턴마다 다시 넣고 거부됐다)."""
        fixture = self.fixture()
        runner = RefusingRunner(fixture, note=BACKGROUND_WORK)
        fixture.restart(runner).run()

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed), ('not_ready', ['/restart']))

    def test_reported_background_work_holds_the_restart_back_and_none_skips_the_process_checks(self):
        """턴 끝(Stop 훅)에 Claude Code가 알린 백그라운드 작업 수를 기준으로 삼는다. 작업이 있으면 ps가 못 보는 작업(MCP 작업 등)이어도 넣지 않고, 없으면 ps 없이 바로 `/restart`를 넣는다."""
        for tasks, expected in (([{'type': 'mcp_task'}], ('not_ready', [])), ([], ('restarted', ['/restart']))):
            with self.subTest(tasks=tasks):
                fixture = SessionFixture(Path(self.tmp.name) / str(len(tasks)))
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('정리해 줘'))
                note_turn_end(fixture.state, SESSION, {'background_tasks': tasks}, fixture.started_at() + 5,
                              int(fixture.started_at() * 1000))
                runner = Mock(wraps=FakeRunner(fixture))

                outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner._mock_wraps.typed), expected)
                checks = [call for call in runner.call_args_list if '-ax' in call.args[0]]
                self.assertEqual(checks, [])

    def test_a_stalled_session_is_terminated_whatever_the_exit_question_lists(self):
        """한도에 멈추고 10분이 지난 세션은 `/exit` 질문에 예약 작업이 있든, 목록이 줄었든, 제목이 화면 밖이든, 초점이 「Stay」든 SIGTERM으로 끝내고 다시 띄운다. 「Exit and stop tasks」는 예약 작업을 영구히 끝내므로 고르지 않는다(12-28 2.1.358 측정)."""
        focused_on_stay = (stop_tasks_question().replace('  ❯ 1. Exit and stop tasks', '    1. Exit and stop tasks')
                           .replace('    3. Stay', '  ❯ 3. Stay'))
        tall = '\n'.join(stop_tasks_question(*(f'  shell · job {n}' for n in range(70))).splitlines()[-60:])
        questions = {'scheduled': stop_tasks_question('  scheduled task · wakes in 5m · 배포 상태 확인'),
                     'shortened': stop_tasks_question('  … +1 item'), 'stay': focused_on_stay, 'tall': tall}
        for name, question in questions.items():
            with self.subTest(name):
                fixture = SessionFixture(Path(self.tmp.name) / name, status='shell')
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('폰 써'), limit_error(at=fixture.clock()))
                runner = TaskStoppingRunner(fixture, children='201 101 /bin/zsh\n', question=question)

                with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]):
                    outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.typed[0], runner.pressed, runner.terminated),
                                 ('restarted_and_continued', '/exit', [], ['101']))

    def test_a_session_whose_exit_question_lists_only_scheduled_tasks_is_restarted(self):
        """12-28 20:52: 예약 작업만 있는 세션은 `/exit` 질문 앞에 멈췄다. 예약은 SIGTERM 뒤 `--resume`에서 돌아오므로, 한도에 멈추지 않은 세션도 끝내고 다시 띄운다."""
        fixture = self.fixture()
        question = stop_tasks_question('  scheduled task · every day at 8:50 PM · 보고 준비',
                                       '  scheduled task · every day at 7:50 AM · 보고 준비')
        question = question.replace('  shell · Run the Android 14 emulator in the background\n', '')
        runner = TaskStoppingRunner(fixture, children='', question=question, note=None)

        with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]):
            outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed[:2], runner.pressed, runner.terminated),
                         ('restarted', ['/restart', '/exit'], [], ['101']))

    def test_the_exit_question_of_a_session_not_stalled_at_a_limit_is_declined(self):
        """한도에 멈추지 않은 세션은 `/restart`에 답이 없어 다시 띄우려다 `/exit` 질문이 뜨면(ps가 못 본 작업), 예약 작업 말고 다른 작업이 있거나 목록이 가려진 동안은 멈추지 않고 질문을 닫아 기다린다."""
        only_scheduled = stop_tasks_question('  scheduled task · wakes in 5m · 확인', '  … +1 item').replace(
            '  shell · Run the Android 14 emulator in the background\n', '')
        tall = '\n'.join(stop_tasks_question(*(f'  scheduled task · job {n}' for n in range(70))).splitlines()[-60:])
        questions = {'shell': stop_tasks_question(), 'shell_and_scheduled': stop_tasks_question('  scheduled task · wakes in 5m · 확인'),
                     'shortened': only_scheduled, 'tall': tall}
        for name, question in questions.items():
            with self.subTest(name):
                fixture = SessionFixture(Path(self.tmp.name) / name)
                record_switch(fixture.state, SWITCHED_AT)
                runner = TaskStoppingRunner(fixture, children='', question=question, note=None)

                with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]):
                    outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.typed, runner.pressed, runner.terminated),
                                 ('not_ready:background_work', ['/restart', '/exit', '\x1b'], [], []))

    def test_a_command_that_did_not_start_the_session_from_its_shell_is_typed_again(self):
        """`/exit` 뒤 셸에 넣은 명령을 cmux가 거부하거나(아무것도 안 들어감) Claude Code가 뜨지 않고 셸이 다시 창을 잡으면, 같은 명령을 다시 넣어 세션을 띄운다."""
        relaunch = shell_keys(shlex.join([CLAUDE, '--resume', SESSION, *OPTIONS]))
        for failure in ('refused', 'not_started'):
            with self.subTest(failure=failure):
                fixture = SessionFixture(Path(self.tmp.name) / failure, status='waiting')
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('작업해 줘'), limit_error())
                runner = RefusingRunner(fixture)
                commands = []

                def flaky(argv, **kwargs):
                    if ' --resume ' in typed_keys(argv):
                        commands.append(argv)
                        if len(commands) == 1 and failure == 'refused':
                            return Mock(returncode=1, stdout='')
                        if len(commands) == 1:  # Claude Code exits again at once and the shell holds the pane
                            runner.typed.append(json.loads(argv[3])['text'])
                            return Mock(returncode=0, stdout='{}')
                    return runner(argv, **kwargs)

                with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]):
                    outcome = fixture.restart(flaky).run()

                typed = ['/restart', '/exit', relaunch, CONTINUE_PROMPT]
                if failure == 'not_started':
                    typed.insert(2, relaunch)
                self.assertEqual((outcome, runner.typed), ('restarted_and_continued', typed))

    def test_a_session_a_helper_exited_and_could_not_start_again_is_started_by_the_next_sweep(self):
        """`/exit` 뒤 명령을 넣다가 도우미가 끝나면(cmux가 제출을 확인하지 않음) 대화가 꺼진 채 남았다. 넣을 명령을 기록해 두고, 다음 sweep이 셸이 창을 잡은 그 세션에 도우미를 띄워 다시 띄운 뒤 이어서 넣는다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = RefusingRunner(fixture)

        def unconfirmed(argv, **kwargs):
            if ' --resume ' in typed_keys(argv):
                raise subprocess.TimeoutExpired(argv, kwargs.get('timeout'))
            return runner(argv, **kwargs)

        with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]):
            with self.assertRaises(OSError):
                fixture.restart(unconfirmed).run()
        with patch('refresh.time.time', return_value=fixture.clock()):
            due = stuck_sessions(fixture.home, fixture.state, CmuxTerminal(), runner)

        outcome = fixture.restart(runner).run()

        self.assertEqual(due, [(SESSION, SURFACE, 100, '--helper')])
        relaunch = shell_keys(shlex.join([CLAUDE, '--resume', SESSION, *OPTIONS]))
        self.assertEqual((outcome, runner.typed), ('restarted_and_continued', ['/restart', '/exit', relaunch, CONTINUE_PROMPT]))

    def test_a_recorded_relaunch_of_a_session_that_runs_again_is_dropped(self):
        """사용자가 직접 다시 띄운 세션의 다시 띄우기 기록은 지워, 나중에 사용자가 그 세션을 끝내도 다시 띄우지 않는다."""
        fixture = self.fixture()
        restart = fixture.restart(FakeRunner(fixture))
        fixture.state.save(restart.relaunching, {'session_id': SESSION, 'pane': SURFACE, 'command': 'claude',
                                                 'shell': 100, 'since': SWITCHED_AT, 'unfinished': None,
                                                 'at': fixture.clock(), 'tries': 1})

        with patch('refresh.time.time', return_value=fixture.clock()):
            due = stuck_sessions(fixture.home, fixture.state, CmuxTerminal(), RefusingRunner(fixture))

        self.assertEqual((due, fixture.state.load(restart.relaunching)), ([], {}))

    def test_a_sweep_while_the_session_exits_leaves_its_relaunch_record(self):
        """12-01 재시작 검토 1: `/exit`를 넣는 사이 1분 점검이 돌면 옛 프로세스가 아직 등록돼 있어 다시 띄우기 기록을 지웠고, 도우미는 명령을 넣지 못해 세션이 꺼진 채 남았다. 기록은 그 세션을 다른 프로세스가 등록했을 때 지운다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = RefusingRunner(fixture)

        def sweep_during_exit(argv, **kwargs):
            if argv[1:3] == ['rpc', 'terminal.paste'] and json.loads(argv[3])['text'] == '/exit':
                with patch('refresh.time.time', return_value=fixture.clock()), \
                        patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE}):
                    stuck_sessions(fixture.home, fixture.state, CmuxTerminal(), runner)
            return runner(argv, **kwargs)

        with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]):
            outcome = fixture.restart(sweep_during_exit).run()

        relaunch = shell_keys(shlex.join([CLAUDE, '--resume', SESSION, *OPTIONS]))
        self.assertEqual((outcome, runner.typed),
                         ('restarted_and_continued', ['/restart', '/exit', relaunch, CONTINUE_PROMPT]))

    def test_the_old_process_of_a_recorded_relaunch_is_not_taken_for_the_new_one(self):
        """12-01 재시작 검토 3: `/exit`가 세션을 끝내지 못한 채 다시 띄우기 기록이 남으면, 다음 도우미가 아직 도는 옛 프로세스를 새로 뜬 프로세스로 보고 옛 계정 세션에 이어하기를 넣었다. 기록의 옛 프로세스가 아직 돌면 2분까지는 끝나기를 기다리고(아무것도 넣지 않음), 그 뒤에는 기록을 버리고 재시작부터 한다."""
        cases = ((30, True, ('not_ready:exiting', []), True),
                 (300, True, ('restarted_and_continued', ['/restart', CONTINUE_PROMPT]), False),
                 (30, False, ('not_ready:exiting', []), True))  # a record from before 12-01 names no process
        for age, names_process, expected, kept in cases:
            with self.subTest(age=age, names_process=names_process):
                fixture = SessionFixture(Path(self.tmp.name) / f'{age}-{names_process}', status='waiting')
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('작업해 줘'), limit_error())
                runner = FakeRunner(fixture)
                restart = fixture.restart(runner)
                exited = {'pid': 101, 'procStart': STARTED, 'startedAt': int(fixture.started_at() * 1000)}
                fixture.state.save(restart.relaunching, {
                    'session_id': SESSION, 'pane': SURFACE, 'command': 'claude --resume x', 'shell': 100,
                    **(exited if names_process else {}), 'since': SWITCHED_AT, 'unfinished': None,
                    'at': fixture.clock() - age, 'tries': 0})

                outcome = restart.run()

                self.assertEqual((outcome, runner.typed), expected)
                self.assertEqual(bool(fixture.state.load_record(restart.relaunching)), kept)

    def test_a_shell_that_shows_itself_in_front_while_claude_still_exits_waits_for_the_process_to_end(self):
        """12-01 재시작 검토 3: job control 없이 claude를 띄운 zsh는 claude가 끝나는 중에도 전면(+)으로 보여, 도우미가 아직 끝나지 않은 옛 프로세스를 다시 뜬 세션으로 받아들이고 명령을 넣지 않았다. 옛 프로세스가 사라진 뒤 명령을 넣고 새 프로세스를 기다린다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = RefusingRunner(fixture)
        runner.foreground = True

        def exit_after_two_seconds(argv, **kwargs):
            if argv[1:3] == ['rpc', 'terminal.paste'] and json.loads(argv[3])['text'] == '/exit':
                runner.typed.append('/exit')
                fixture.clock.at(fixture.clock() + 2, (fixture.home / 'sessions' / '101.json').unlink)
                return Mock(returncode=0, stdout=json.dumps({'submitted': True}))
            return runner(argv, **kwargs)

        with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]):
            outcome = fixture.restart(exit_after_two_seconds).run()

        relaunch = shell_keys(shlex.join([CLAUDE, '--resume', SESSION, *OPTIONS]))
        self.assertEqual((outcome, runner.typed),
                         ('restarted_and_continued', ['/restart', '/exit', relaunch, CONTINUE_PROMPT]))

    def test_an_exit_that_does_not_end_the_process_is_tried_again_from_the_start(self):
        """12-01 재시작 검토 3: `/exit` 뒤 2분이 지나도 옛 프로세스가 돌면 다시 띄우기 기록을 버린다(사용자가 나중에 끝낸 세션을 되살리지 않고, 다음 도우미가 옛 프로세스를 새 세션으로 받지 않게). 거절로 남기지 않아 다음 도우미가 예전처럼 재시작부터 다시 한다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = RefusingRunner(fixture)
        runner.exit = lambda: None  # the exit does not end the process
        runner.foreground = True  # a zsh without job control

        with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]):
            outcomes = [fixture.restart(runner).run(), fixture.restart(runner).run()]

        self.assertEqual((outcomes, runner.typed),
                         (['relaunch_failed:still_running'] * 2, ['/restart', '/exit', '/restart', '/exit']))
        self.assertEqual(list(fixture.state.root.glob('relaunch-*.json')), [])

    def test_a_relaunched_session_keeps_what_the_cmux_wrapper_gave_its_process(self):
        """12-01 재시작 검토 9: cmux의 claude 래퍼는 훅이 부르는 cmux 경로, 다시 띄울 실행 정보, 자기 pid(exec로 Claude의 pid)를 환경으로 넘긴다. 다시 띄우는 명령은 옛 프로세스의 이 값을 넘기고, CMUX_CLAUDE_PID는 새 프로세스의 pid가 되게 한다. 쓰던 기록은 0600 파일에만 남는다."""
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = RefusingRunner(fixture)
        wrapper = {'CMUX_CLAUDE_PID': '101', 'CMUX_CLAUDE_HOOK_CMUX_BIN': '/Applications/cmux.app/bin/cmux',
                   'CMUX_AGENT_LAUNCH_KIND': 'claude', 'CMUX_AGENT_LAUNCH_EXECUTABLE': CLAUDE,
                   'CMUX_AGENT_LAUNCH_ARGV_B64': 'LS1lZmZvcnQAbWF4AA==', 'CMUX_AGENT_LAUNCH_CWD': '/Users/me/repo',
                   'CMUX_SURFACE_ID': SURFACE, 'TERM': 'xterm-ghostty'}
        modes = []

        def record_mode(argv, **kwargs):
            if ' --resume ' in typed_keys(argv):
                modes.extend(oct(path.stat().st_mode & 0o777) for path in fixture.state.root.glob('relaunch-*.json'))
            return runner(argv, **kwargs)

        with patch('macos.process_arguments', return_value=[CLAUDE, '--resume', SESSION, *OPTIONS]), \
                patch('macos.process_environment', return_value=wrapper):
            outcome = fixture.restart(record_mode).run()

        command = ['/usr/bin/env', 'CMUX_AGENT_LAUNCH_ARGV_B64=LS1lZmZvcnQAbWF4AA==', 'CMUX_AGENT_LAUNCH_CWD=/Users/me/repo',
                   f'CMUX_AGENT_LAUNCH_EXECUTABLE={CLAUDE}', 'CMUX_AGENT_LAUNCH_KIND=claude',
                   'CMUX_CLAUDE_HOOK_CMUX_BIN=/Applications/cmux.app/bin/cmux',
                   '/bin/sh', '-c', 'export CMUX_CLAUDE_PID=$$; exec "$0" "$@"', CLAUDE, '--resume', SESSION, *OPTIONS]
        self.assertEqual((outcome, runner.typed[2], modes),
                         ('restarted_and_continued', shell_keys(shlex.join(command)), ['0o600']))

    def test_local_command_output_after_a_finished_turn_gets_no_continue(self):
        """12-01 재시작 검토 6: 끝난 턴 뒤에 사용자가 `/mcp` 같은 로컬 명령을 돌리면 Claude Code는 그 명령과 출력을 isMeta 없는 user 항목으로 남긴다. 모델이 답하지 않는 항목이라 끊긴 요청으로 보지 않고 `/restart`만 넣는다."""
        fixture = self.fixture()
        command = '<command-name>/mcp</command-name>\n<command-message>mcp</command-message>\n<command-args></command-args>'
        fixture.transcript(user_text('작업해 줘'), assistant_text('끝났습니다.'), dict(user_text(command), uuid='m0'),
                           dict(user_text('<local-command-stdout>Authentication successful</local-command-stdout>'), uuid='m1'))
        runner = FakeRunner(fixture)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed), ('restarted', ['/restart']))

    def test_a_limit_stop_the_user_ran_local_commands_after_is_still_continued(self):
        """12-01 재시작 검토 6: 한도에 멈춘 뒤 사용자가 `/login`, `/rate-limit-options` 같은 로컬 명령을 돌린 세션(2026-11-19~21 대화 기록 4개)도 한도 멈춤으로 보고, 재시작한 뒤 이어하기를 넣는다. 로컬 명령은 끊긴 요청도 아니고 한도 멈춤을 가리지도 않는다."""
        for name, output in (('/login', 'Login successful'),
                             ('/rate-limit-options', 'Claude Code will continue automatically at 3am.')):
            with self.subTest(command=name):
                fixture = SessionFixture(Path(self.tmp.name) / name.strip('/'))
                record_switch(fixture.state, SWITCHED_AT)
                command = f'<command-name>{name}</command-name>\n<command-message>{name[1:]}</command-message>'
                fixture.transcript(user_text('작업해 줘'), limit_error(), dict(user_text(command), uuid='m0'),
                                   dict(user_text(f'<local-command-stdout>{output}</local-command-stdout>'), uuid='m1'))
                runner = FakeRunner(fixture)

                outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.typed), ('restarted_and_continued', ['/restart', CONTINUE_PROMPT]))

    def test_a_continue_put_off_after_the_restart_is_typed_once_by_the_helper_of_the_next_sweep(self):
        """12-01 점검 S-032: 재시작 뒤 2분 동안 입력창이 비지 않아(사용자가 초안을 쓰다 지움) 끊긴 도구 턴의 이어하기를 미룬 세션은 다시 시도하는 쪽이 없었다. 1분 점검이 그 세션을 찾아 도우미를 띄우고, 도우미는 세션이 쉬고 입력창이 비면 이어하기를 한 번 넣는다. 넣은 뒤에는 점검이 다시 찾지 않는다."""
        fixture = self.fixture()
        fixture.transcript(user_text('작업해 줘'), tool_call())
        runner = FakeRunner(fixture)

        def draft_after_restart(argv, **kwargs):
            result = runner(argv, **kwargs)
            if argv[1:2] == ['send-key'] and '/restart' in runner.typed:
                runner.screen_text = screen('❯ 잠깐')
            return result

        first = fixture.restart(draft_after_restart).run()
        runner.screen_text = screen()

        due = found_by_sweep(fixture)
        outcome = fixture.restart(runner).run()

        self.assertEqual((first, due, outcome),
                         ('restarted_continuation_deferred', [(SESSION, SURFACE, 101, '--switch-helper')],
                          'continued_after_restart'))
        self.assertEqual((runner.typed, found_by_sweep(fixture)), (['/restart', CONTINUE_PROMPT], []))

    def test_a_restart_the_prompt_hook_blocks_waits_for_the_next_helper_without_a_relaunch(self):
        """도우미가 /restart를 확인하고 Enter를 누르기 직전에 사용자가 한글을 치면 Claude Code는 /restart가를 모델에 보낼 프롬프트로 보는데, 프롬프트 훅이 막는다. 도우미는 사용자가 치는 중으로 보고(not_ready:input_blocked) /exit로 다시 띄우지 않으며, 다음 도우미가 재시작한다(12-03 사용자 결정: 입력 경합 훅)."""
        fixture = self.fixture()
        runner = FakeRunner(fixture)

        first = fixture.restart(typed_first(runner, '가', sends_key)).run()
        runner.screen_text = screen()
        then = fixture.restart(runner).run()

        self.assertEqual((first, runner.blocked, then), ('not_ready:input_blocked', ['/restart가'], 'restarted'))
        self.assertEqual((runner.sent, list((fixture.state.root / prompt_hook.MARKS).iterdir())), (['/restart'], []))

    def test_a_continue_the_prompt_hook_blocks_is_typed_by_the_helper_of_the_next_sweep(self):
        """이어하기 문구 앞에 사용자가 친 글자가 붙어 프롬프트 훅이 막으면 넣지 못한 것으로 남는다. 재시작 직후의 이어하기든 미뤄 둔 이어하기든 1분 점검이 띄운 다음 도우미가 문구를 넣는다(12-03 사용자 결정: 입력 경합 훅)."""
        for case in ('after_the_restart', 'put_off'):
            with self.subTest(case):
                if case == 'after_the_restart':
                    fixture = SessionFixture(Path(self.tmp.name) / case)
                    record_switch(fixture.state, SWITCHED_AT)
                    fixture.transcript(user_text('작업해 줘'), tool_call())
                else:
                    fixture = deferred_continue_fixture(Path(self.tmp.name) / case)
                runner = FakeRunner(fixture)

                first = fixture.restart(typed_first(runner, 'x', before_paste)).run()
                due = found_by_sweep(fixture)
                then = fixture.restart(runner).run()

                self.assertEqual((runner.blocked, due, then),
                                 (['x' + CONTINUE_PROMPT], [(SESSION, SURFACE, 101, '--switch-helper')],
                                  'continued_after_restart'))
                self.assertEqual((runner.sent[-1], found_by_sweep(fixture)), (CONTINUE_PROMPT, []))

    def test_a_limit_stop_continue_the_prompt_hook_blocks_is_typed_by_the_helper_of_the_next_sweep(self):
        """재시작 기간이 지난 한도 멈춤의 이어하기도 프롬프트 훅이 막으면 대화 기록에 남지 않아 넣은 횟수에 들지 않는다. 1분 점검이 띄운 다음 도우미가 문구를 넣는다(12-03 사용자 결정: 입력 경합 훅)."""
        fixture = SessionFixture(self.tmp.name)
        record_switch(fixture.state, SWITCHED_AT)
        fixture.clock.now = SWITCHED_AT + REFRESH_WINDOW_SECONDS + 60
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = FakeRunner(fixture)

        first = fixture.restart(typed_first(runner, 'x', before_paste)).run()
        due = found_by_sweep(fixture)
        then = fixture.restart(runner).run()

        self.assertEqual((first, due, then, runner.sent),
                         ('continuation_deferred', [(SESSION, SURFACE, 101, '--helper')], 'continued_after_window',
                          [CONTINUE_PROMPT]))

    def test_a_restart_a_helper_left_waiting_when_it_failed_is_taken_up_by_the_next_sweep(self):
        """도우미가 대기 기록(waiting)을 남긴 채 오류로 끝나면(cmux가 `/restart` 붙여 넣기에 제때 답하지 않음) 다음 턴이 없는 세션은 옛 계정으로 남았다. 1분 점검이 그 세션을 찾아 전환 도우미를 다시 띄우고, 도우미가 세션을 다시 띄운다. 그 뒤에는 점검이 다시 찾지 않는다."""
        fixture = self.fixture()
        runner = FakeRunner(fixture)

        def unanswered(argv, **kwargs):
            if argv[1:3] == ['rpc', 'terminal.input']:
                raise subprocess.TimeoutExpired(argv, kwargs.get('timeout'))
            return runner(argv, **kwargs)

        with self.assertRaises(OSError):
            fixture.restart(unanswered).run()

        due = found_by_sweep(fixture)
        outcome = fixture.restart(runner).run()

        self.assertEqual((due, outcome), ([(SESSION, SURFACE, 101, '--switch-helper')], 'restarted'))
        self.assertEqual((runner.typed, found_by_sweep(fixture)), (['/restart'], []))

    def test_a_put_off_continue_is_dropped_once_it_went_in_or_the_turn_moved_on(self):
        """미룬 이어하기는 그 턴에 이미 넣었거나(이어하기 1회 기록) 사용자가 다른 메시지를 보내 대화 끝이 바뀌었으면, 세션이 쉬고 입력창이 비어도 넣지 않고 영수증을 정리해 1분 점검이 다시 찾지 않는다."""
        for case, expected in (('typed', 'continuation_already_tried'),
                               ('moved_on', 'continuation_superseded')):
            with self.subTest(case=case):
                fixture = deferred_continue_fixture(Path(self.tmp.name) / case)
                if case == 'typed':
                    fixture.state.save('continue-' + refresh.session_key(SESSION), {'entry': 't0'})
                else:
                    fixture.note(dict(user_text('다른 것부터 해 줘'), uuid='u1'))
                runner = FakeRunner(fixture)

                outcome = fixture.restart(runner).run()

                self.assertEqual((outcome, runner.typed, found_by_sweep(fixture)), (expected, [], []))

    def test_a_switch_while_a_put_off_continue_waits_restarts_the_session_before_the_continue(self):
        """미룬 이어하기를 기다리는 도우미(입력창 초안)가 세션을 맡고 있으면 새 전환의 분배가 그 세션을 건너뛴다. 도우미가 새 전환의 재시작을 먼저 하고 이어하기를 넣어, 이어간 턴이 새 계정으로 돈다."""
        fixture = deferred_continue_fixture(self.tmp.name)
        runner = FakeRunner(fixture)
        runner.screen_text = screen('❯ 잠깐')
        next_switch = fixture.clock() + 20 * 60

        def switch_and_clear_the_draft():
            record_switch(fixture.state, next_switch)
            runner.screen_text = screen()

        fixture.clock.at(next_switch, switch_and_clear_the_draft)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed), ('restarted_and_continued', ['/restart', CONTINUE_PROMPT]))
        self.assertGreater(fixture.started_at(), next_switch)

    def test_a_put_off_continue_not_typed_by_the_end_of_the_window_is_dropped(self):
        """세션이 전환 기간(8시간)이 끝날 때까지 바쁘면 미룬 이어하기를 넣지 않고 continuation_deferred로 끝낸다."""
        fixture = deferred_continue_fixture(self.tmp.name)
        fixture.register('busy', SWITCHED_AT + 30)
        runner = FakeRunner(fixture)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed), ('continuation_deferred', []))
        self.assertGreater(fixture.clock(), SWITCHED_AT + REFRESH_WINDOW_SECONDS)

    def test_options_new_in_claude_code_2_1_333_survive_a_relaunch(self):
        """2.1.333의 새 실행 옵션 하나 때문에 다시 띄우기를 통째로 포기하지 않는다. 2.1.333 자신의 재시작처럼 값 옵션과 플래그는 그대로 넘기고, 디버그 출력과 시작할 세션을 고르는 옵션은 --resume이 대신하므로 뺀다."""
        arguments = [CLAUDE, '--plugin-url', 'https://plugins.example/a.zip', '--betas', 'beta-a', 'beta-b',
                     '--file', 'file_1:doc.txt', '-d', 'hooks', '--debug-file', '/tmp/debug.log',
                     '--remote-control', 'phone', '--teleport', 'web-1', '--bare', '--', 'old task']

        command = relaunch_command(arguments, SESSION)

        self.assertEqual(command, shlex.join([CLAUDE, '--resume', SESSION, '--plugin-url', 'https://plugins.example/a.zip',
                                              '--betas', 'beta-a', 'beta-b', '--file', 'file_1:doc.txt',
                                              '--debug-file', '/tmp/debug.log', '--remote-control', 'phone', '--bare']))

    def test_tool_rules_each_restart_appended_again_are_relaunched_once(self):
        """2.1.333의 `/restart`는 세션의 --allowed-tools 규칙을 재시작마다 argv에 다시 붙인다(12-01: 같은 규칙 24개가 192개까지). 다시 띄울 명령에는 같은 옵션과 값을 한 번만 넣는다."""
        rules = ['mcp__computer-use__click', 'mcp__computer-use__type']
        arguments = [CLAUDE, '--allowed-tools', *rules, '--model', 'opus']
        for _ in range(3):
            arguments += [part for rule in rules for part in ('--allowed-tools', rule)]

        command = relaunch_command(arguments, SESSION)

        self.assertEqual(command, shlex.join([CLAUDE, '--resume', SESSION, '--allowed-tools', *rules, '--model', 'opus']))

    def test_refused_restart_leaves_the_terminal_input_untouched(self):
        fixture = self.fixture(status='waiting')
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = RefusingRunner(fixture)
        for _ in range(2):
            self.assertEqual(fixture.restart(runner).run(), 'restart_refused:not_relaunchable')
        self.assertEqual(runner.typed, ['/restart'])

    def test_restart_that_never_happens_is_reported(self):
        """`/restart`를 넣고 2분이 지나도 등록 시작 시각이 그대로면 거부로 보고, 셸에서 다시 띄울 수 없는 세션이면 거부로 남기고 더 넣지 않는다."""
        fixture = self.fixture()
        runner = FakeRunner(fixture, restarts=False)

        outcome = fixture.restart(runner).run()

        self.assertEqual((outcome, runner.typed), ('restart_refused:not_relaunchable', ['/restart']))

    def test_slow_process_list_is_retried(self):
        """여러 세션이 한도에 함께 멈춰 ps가 시간 안에 끝나지 않아도 포기하지 않고 다음 확인에서 다시 띄운다."""
        # given
        fixture = self.fixture()
        runner = FakeRunner(fixture, ps_timeouts=2)
        # when
        outcome = fixture.restart(runner).run()
        # then
        self.assertEqual((outcome, runner.typed), ('restarted', ['/restart']))

    def test_a_slow_look_outside_the_waits_is_tried_again(self):
        """11-30 12:21 전환에서 도우미 16개가 함께 돌 때 입력 직전 마지막 화면 읽기나 대기 기록 확인의 ps가 시간 초과되면 도우미가 오류로 끝났다. 한 번 느린 확인은 다시 보고 `/restart`를 넣는다."""
        for slow in ('read-screen', 'ps'):
            with self.subTest(slow=slow):
                fixture = SessionFixture(Path(self.tmp.name) / slow)
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('정리해 줘'))
                normal = FakeRunner(fixture)
                calls = {'read-screen': 0, 'ps': 0}

                def runner(argv, **kwargs):
                    called = 'ps' if argv[0] == '/bin/ps' else argv[1]
                    calls[called] = calls.get(called, 0) + 1
                    # The first ps checks the receipt; the second screen read is the last look before typing.
                    if (slow, calls[slow]) in (('ps', 1), ('read-screen', 2)) and called == slow:
                        raise subprocess.TimeoutExpired(argv, kwargs.get('timeout'))
                    return normal(argv, **kwargs)

                restart = fixture.restart(runner)
                if slow == 'ps':
                    fixture.state.save(restart.receipt, {'phase': 'waiting', 'pid': 101, 'procStart': STARTED,
                                                         'startedAt': int(fixture.started_at() * 1000),
                                                         'since': SWITCHED_AT})

                outcome = restart.run()

                self.assertEqual((outcome, normal.typed), ('restarted', ['/restart']))

    def test_a_resume_the_prompt_hook_blocks_is_typed_by_the_next_helper(self):
        """이어하기 문구 앞에 사용자가 친 글자가 붙어 프롬프트 훅이 막으면 한 번만 넣는 기록을 되돌려, 같은 끊김에 다음 도우미가 문구를 넣는다(12-03 사용자 결정: 입력 경합 훅)."""
        fixture = self.fixture()
        runner = FakeRunner(fixture)

        helper = fixture.restart(typed_first(runner, 'x', before_paste))
        typed = helper.type(RESUME_PROMPT, once_for='entry-uuid-1')
        runner.screen_text = screen()
        again = fixture.restart(runner).type(RESUME_PROMPT, once_for='entry-uuid-1')

        self.assertEqual((typed, helper.last_failure, runner.blocked, again, runner.sent),
                         (False, 'input_blocked', ['x' + RESUME_PROMPT], True, [RESUME_PROMPT]))

    def test_a_continue_the_terminal_refused_is_typed_by_the_next_helper(self):
        """cmux가 입력 요청을 거부하면(비정상 종료) 아무것도 들어가지 않았으므로 한 번만 넣는 기록을 남기지 않아, 다음 도우미가 같은 끊김에 이어하기 문구를 넣는다. 제출만 확인하지 못했으면 들어갔을 수 있어 기록을 남긴다."""
        fixture = self.fixture()
        refusing = FakeRunner(fixture)

        def refused(argv, **kwargs):
            if argv[1:3] == ['rpc', 'terminal.paste']:
                return Mock(returncode=1, stdout='')
            return refusing(argv, **kwargs)

        with self.assertRaises(OSError):
            fixture.restart(refused).type(RESUME_PROMPT, once_for='entry-uuid-1')
        normal = FakeRunner(fixture)
        typed = fixture.restart(normal).type(RESUME_PROMPT, once_for='entry-uuid-1')

        self.assertEqual((typed, normal.typed), (True, [RESUME_PROMPT]))
        unconfirmed = Mock(side_effect=lambda argv, **kwargs: (
            Mock(returncode=0, stdout='{"submitted":false}') if argv[1:3] == ['rpc', 'terminal.paste']
            else normal(argv, **kwargs)))
        with self.assertRaises(OSError):
            fixture.restart(unconfirmed).type(RESUME_PROMPT, once_for='entry-uuid-2')
        self.assertFalse(fixture.restart(normal).type(RESUME_PROMPT, once_for='entry-uuid-2'))

    def test_a_cmux_outside_the_usual_places_is_used_and_a_missing_one_is_logged(self):
        """cmux 앱이 다른 위치에 있으면 cmux가 터미널에 넣어 주는 CLI 경로(CMUX_BUNDLED_CLI_PATH)를 쓰고, CLI를 끝내 못 찾으면 도우미가 TypeError로 죽지 않고 원인을 남겨 끝낸다."""
        cli = Path(self.tmp.name) / 'cmux'
        cli.write_text('')
        with patch('switchcore.cmux.CMUX_PATHS', ()), patch.dict(os.environ, CMUX_BUNDLED_CLI_PATH=str(cli)):
            self.assertEqual(CmuxTerminal().path, str(cli))
        fixture = self.fixture()
        runner = FakeRunner(fixture)
        with patch('switchcore.cmux.CMUX_PATHS', ()), patch.dict(os.environ, CMUX_BUNDLED_CLI_PATH=''):
            restart = SelfRestart(fixture.state, fixture.home, SESSION, SURFACE, CmuxTerminal(runner=runner),
                                  runner, sleep=fixture.clock.sleep, clock=fixture.clock)

        outcome = restart.run()

        self.assertEqual((outcome, runner.typed), ('not_ready:TerminalUnavailable', []))


class ResumeTests(unittest.TestCase):
    """응답이 잠자기, 연결 끊김이나 로그인 만료로 끊긴 세션에 이어하기 문구를 넣는 도우미."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.count = 0
        # Tests do not depend on the test host's network; the one about it patches its own answers.
        reachable = patch('refresh.api_reachable', return_value=True)
        reachable.start()
        self.addCleanup(reachable.stop)

    def fixture(self, *entries):
        self.count += 1
        fixture = SessionFixture(Path(self.tmp.name) / str(self.count))
        fixture.transcript(*entries)
        return fixture

    def test_only_interruptions_are_resumed_and_limits_or_credits_are_left_to_the_user(self):
        """잠자기, 연결 실패, 무응답, 요청 시간 초과, 스트림 멈춤, 로그인 만료, 로그인 저장 실패, 세션을 시작한 계정과 로그인이 달라 보내지 않은 턴만 이어서 하고 한도나 크레딧 오류, 같은 오류 값의 다른 거절은 사람에게 둔다."""
        for kind in ('computer_slept', 'connection_failed', 'no_response', 'request_timeout', 'stream_idle_timeout'):
            self.assertTrue(is_interruption(interruption(kind)), kind)
        for entry in (timed_out(), login_expired(), login_unsaved(), owner_refused()):
            self.assertTrue(is_interruption(entry), entry)
        for kind in ('usage_limit_reached', 'model_requires_usage_credits'):
            self.assertFalse(is_interruption(interruption(kind)), kind)
        self.assertFalse(is_interruption(tool_call()))
        self.assertFalse(is_interruption(owner_refused(text="Nothing was sent: can't read the Mac keychain. Run "
                                                           'security unlock-keychain in another terminal, then send again.')))

    def test_a_turn_the_owner_check_kept_from_sending_takes_dont_ask_again_and_is_continued(self):
        """2.1.340은 세션을 시작한 계정과 저장된 로그인이 다르면 아무것도 보내지 않고 턴을 끝낸다. 그 세션이 어느 계정으로 이어 갈지 묻는 창에 멈춰 있으면 1분 점검이 찾은 도우미가 「Continue, and don't ask again」만 골라 두고 이어하기 문구를 넣는다."""
        fixture = self.fixture(user_text('작업해 줘'), owner_refused())
        runner = OwnerQuestionRunner(fixture)
        found = found_by_sweep(fixture)

        outcome = fixture.restart(runner).resume()

        self.assertEqual(found, [(SESSION, SURFACE, 101, '--resume')])
        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('resumed', [DONT_ASK_AGAIN_CHOICE, 'Continue'], OWNER_KEYS, [RESUME_PROMPT]))

    def test_a_question_a_narrow_pane_wraps_still_takes_dont_ask_again(self):
        """좁은 창이 선택지를 단어 끝에서 접어(「… don't ask again for」 뒤, 그 앞) 그리면 접힌 줄을 앞 선택지의 이어진 글자로 읽어 「Continue, and don't ask again」을 찾고, 창 폭이 바뀌어도 몇 번째 선택지인지는 같다."""
        for width in (30, 40):
            with self.subTest(width=width):
                fixture = self.fixture(user_text('작업해 줘'), owner_refused())
                runner = OwnerQuestionRunner(fixture, width=width)

                outcome = fixture.restart(runner).resume()

                self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                                 ('resumed', [DONT_ASK_AGAIN_CHOICE, 'Continue'], OWNER_KEYS, [RESUME_PROMPT]))
                self.assertEqual(refresh.question(owner_question(focus=3, width=width))[1:], (3, 3))

    def test_the_confirmation_takes_only_the_choice_that_is_exactly_continue(self):
        """확인 창에서는 「Continue」 전체와 같은 선택지만 고른다. 「Continue」로 시작하는 다른 선택지(대화 기록 없이 이어 가기 같은)가 앞에 있어도 그것은 고르지 않는다."""
        choices = ('Continue without its history', 'Continue', 'Go Back')
        fixture = self.fixture(user_text('작업해 줘'), owner_refused())
        runner = QuestionRunner(fixture, [(owner_question, OWNER_CHOICES, 0, DONT_ASK_AGAIN_CHOICE),
                                          (owner_confirmation, choices, 2, 'Continue')])

        outcome = fixture.restart(runner).resume()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('resumed', [DONT_ASK_AGAIN_CHOICE, 'Continue'], OWNER_KEYS, [RESUME_PROMPT]))

    def test_a_copy_of_the_question_printed_above_another_dialog_gets_no_keys(self):
        """세션 출력에 도우미가 고르는 창(계정 창, 그 뒤 확인 창, 한도 선택창)의 글자가 찍혀 있고 그 아래에서 다른 창이 Enter를 기다리면, 도우미는 그 출력을 그 창으로 읽지 않아 다른 창에 화살표도 Enter도 넣지 않는다."""
        printed = {'owner': lambda focus: owner_question(focus=focus),
                   'confirmation': lambda focus: owner_confirmation(focus=focus),
                   'limit': lambda focus: limit_menu(focus=focus)}
        for (name, draw), focus in ((item, focus) for item in printed.items() for focus in (0, 1, None)):
            with self.subTest(question=name, focus=focus):
                fixture = self.fixture(user_text('작업해 줘'), owner_refused())
                runner = OtherDialogRunner(fixture, question_above_another_dialog(draw(focus)))

                fixture.restart(runner).resume()

                self.assertEqual((runner.typed, runner.pressed), ([], []))

    def test_a_question_without_dont_ask_again_is_left_to_the_user_and_logged_once(self):
        """「Continue, and don't ask again」이 없는 창(Claude Code가 그 선택을 기억할 수 없을 때)에서는 아무것도 고르지 않고 이유를 결과에 남기며, 1분 점검도 그 멈춤에 도우미를 다시 띄우지 않는다."""
        fixture = self.fixture(user_text('작업해 줘'), owner_refused())
        runner = OwnerQuestionRunner(fixture, choices=OWNER_CHOICES[:3])

        outcome = fixture.restart(runner).resume()

        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed), ('resume_skipped:session_owner', [], [], []))
        self.assertEqual(found_by_sweep(fixture), [])

    def test_a_turn_whose_login_the_keychain_refused_to_save_is_continued_once_it_can_save(self):
        """2.1.333은 갱신한 로그인을 키체인이 저장하지 못하면(잠김) 턴을 끝낸다. 도우미는 키체인이 풀려 저장된 로그인을 읽을 수 있을 때까지 기다렸다가 이어하기 문구를 넣는다."""
        fixture = self.fixture(user_text('작업해 줘'), login_unsaved())
        normal, typed_at = FakeRunner(fixture), []
        unlocked_at = fixture.clock() + 3600

        def runner(argv, **kwargs):
            if argv[0] == '/usr/bin/security':
                return stored_login('old-access')
            if argv[1:3] == ['rpc', 'terminal.paste']:
                typed_at.append(fixture.clock())
            return normal(argv, **kwargs)

        restart = fixture.restart(runner)
        restart.keychain = FakeKeychain(fixture.clock, locked_until=unlocked_at)
        outcome = restart.resume()

        self.assertEqual((outcome, normal.typed), ('resumed', [RESUME_PROMPT]))
        self.assertGreaterEqual(typed_at[0], unlocked_at)

    def test_an_error_the_helper_does_not_continue_is_logged_with_its_kind(self):
        """이어하지 않는 API 오류로 끝난 턴은 그 오류 종류를 결과에 남겨, 정상 종료와 구별되게 한다."""
        for entry, outcome in ((interruption('model_requires_usage_credits'), 'resume_skipped:model_requires_usage_credits'),
                               (dict(interruption(), error='invalid_request', apiError=None), 'resume_skipped:invalid_request'),
                               (user_text('계속해'), 'resume_superseded')):
            with self.subTest(outcome=outcome):
                fixture = self.fixture(user_text('작업해 줘'), entry)
                runner = FakeRunner(fixture)

                result = fixture.restart(runner).resume()

                self.assertEqual((result, runner.typed), (outcome, []))

    def test_a_turn_cut_by_an_ended_login_is_continued_once_a_login_is_stored_again(self):
        """로그인 만료로 끊긴 턴은 Claude Code가 비운 로그인이 다시 저장될 때(어느 세션에서든 /login)까지 기다렸다가 이어하기 문구를 한 번 넣는다."""
        fixture = self.fixture(user_text('작업해 줘'), tool_call(), login_expired())
        normal, typed_at = FakeRunner(fixture), []
        normal.screen_text = screen('❯ Once fixed, resend your message')
        signed_in_at = fixture.clock() + 3600

        def runner(argv, **kwargs):
            if argv[0] == '/usr/bin/security':
                return stored_login('new-access' if fixture.clock() >= signed_in_at else '')
            if argv[1:3] == ['rpc', 'terminal.paste']:
                typed_at.append(fixture.clock())
            return normal(argv, **kwargs)

        restart = fixture.restart(runner)
        restart.keychain = FakeKeychain(fixture.clock)
        outcome = restart.resume()

        self.assertEqual((outcome, normal.typed), ('resumed', [RESUME_PROMPT]))
        self.assertGreaterEqual(typed_at[0], signed_in_at)

    def test_a_helper_waiting_for_a_login_reads_the_keychain_item_only_after_the_keychain_changed(self):
        """로그인을 기다리는 동안 저장된 로그인을 30초마다 통째로 읽지 않고, 키체인 파일이 바뀌었을 때(어느 세션의 /login)와 10분마다만 읽는다."""
        fixture = self.fixture(user_text('작업해 줘'), login_expired())
        keychain_file = Path(self.tmp.name) / 'login.keychain-db'
        keychain_file.write_text('')
        os.utime(keychain_file, ns=(1, 1))
        normal, reads, typed_at = FakeRunner(fixture), [], []
        signed_in_at = fixture.clock() + 3600
        fixture.clock.at(signed_in_at, lambda: os.utime(keychain_file, ns=(2, 2)))

        def runner(argv, **kwargs):
            if argv[0] == '/usr/bin/security':
                reads.append(fixture.clock())
                return stored_login('new-access' if fixture.clock() >= signed_in_at else '')
            if argv[1:3] == ['rpc', 'terminal.paste']:
                typed_at.append(fixture.clock())
            return normal(argv, **kwargs)

        restart = fixture.restart(runner)
        restart.keychain = FakeKeychain(fixture.clock)
        with patch('refresh.KEYCHAIN_FILE', keychain_file):
            outcome = restart.resume()

        self.assertEqual((outcome, normal.typed), ('resumed', [RESUME_PROMPT]))
        self.assertLessEqual(len(reads), 8)
        self.assertLessEqual(typed_at[0] - signed_in_at, 30)

    def test_a_resume_helper_walks_the_cut_turn_once_while_the_transcript_stays(self):
        """이어하기 도우미는 기다리는 동안 대화 기록이 그대로면 잘린 턴을 확인마다 다시 거꾸로 읽지 않는다."""
        fixture = self.fixture(user_text('작업해 줘'), interruption())
        drafting = FakeRunner(fixture)
        drafting.screen_text = screen('❯ 아직 쓰는 중')

        with patch('refresh.prompt_counts', wraps=refresh.prompt_counts) as walks:
            outcome = fixture.restart(drafting).resume()

        self.assertEqual((outcome, walks.call_count), ('resume_not_ready', 1))

    def test_a_locked_keychain_is_not_read_until_it_unlocks(self):
        """키체인이 잠긴 동안에는 저장된 로그인을 읽지 않고(읽으면 security가 잠금 해제 창을 띄운다) 기다리다가, 풀리면 이어하기 문구를 넣는다."""
        fixture = self.fixture(user_text('작업해 줘'), login_expired())
        normal, reads = FakeRunner(fixture), []
        unlocked_at = fixture.clock() + 3600

        def runner(argv, **kwargs):
            if argv[0] == '/usr/bin/security':
                reads.append(fixture.clock())
                return stored_login('new-access')
            return normal(argv, **kwargs)

        restart = fixture.restart(runner)
        restart.keychain = FakeKeychain(fixture.clock, locked_until=unlocked_at)
        outcome = restart.resume()

        self.assertEqual((outcome, normal.typed), ('resumed', [RESUME_PROMPT]))
        self.assertGreaterEqual(min(reads), unlocked_at)

    def test_a_session_closed_while_waiting_for_a_login_ends_the_helper(self):
        """로그인을 기다리는 동안 사용자가 그 세션을 닫으면 8시간을 기다리지 않고 바로 끝낸다."""
        fixture = self.fixture(user_text('작업해 줘'), login_expired())
        reads = []

        def runner(argv, **kwargs):
            if argv[0] == '/usr/bin/security':
                reads.append(fixture.clock())
                return stored_login('')
            return FakeRunner(fixture)(argv, **kwargs)

        fixture.clock.at(fixture.clock() + 1, (fixture.home / 'sessions' / '101.json').unlink)
        started = fixture.clock()
        restart = fixture.restart(runner)
        restart.keychain = FakeKeychain(fixture.clock)
        outcome = restart.resume()

        self.assertEqual((outcome, reads), ('session_ended:unregistered', []))
        self.assertLess(fixture.clock() - started, 60)

    def test_a_turn_cut_by_sleep_is_continued_once_the_lid_opens(self):
        """뚜껑을 닫은 채 잠깐 깬 동안(그래픽 없음)에는 넣지 않고, 완전히 깨어나 입력창이 비면 이어하기 문구를 한 번 넣는다."""
        fixture = self.fixture(user_text('작업해 줘'), tool_call(), interruption())
        normal = FakeRunner(fixture)
        normal.screen_text = screen('❯\u00a0Resend your message to try again')
        opened = fixture.clock() + 3600

        def runner(argv, **kwargs):
            if argv[0] == '/usr/bin/pmset':
                graphics = 'Graphics ' if fixture.clock() >= opened else ''
                capabilities = f'Current System Capabilities are: CPU {graphics}Network\n'
                return Mock(returncode=0, stdout=capabilities)
            return normal(argv, **kwargs)

        outcome = fixture.restart(runner).resume()

        self.assertEqual((outcome, normal.typed), ('resumed', [RESUME_PROMPT]))
        self.assertGreaterEqual(fixture.clock(), opened)

    def test_a_pmset_that_answers_nothing_holds_the_resume_only_a_minute_of_awake_time(self):
        """pmset 출력이 바뀌거나 계속 실패해 깨어 있는지 알 수 없어도 이어하기를 끝까지 막지 않는다. 깨어 있는 시간으로 1분이 지나면 넣고, 그사이 잠들었다 깨면 다시 센다."""
        fixture = self.fixture(user_text('작업해 줘'), tool_call(), interruption())
        normal = FakeRunner(fixture)
        normal.screen_text = screen('❯\u00a0Resend your message to try again')
        started = fixture.clock()
        # 55 awake seconds of unknown answers, then a 10-minute sleep: wall time runs, awake time does not.
        slept_at = started + RESUME_GAP_SECONDS + 55
        typed_at = []

        def runner(argv, **kwargs):
            if argv[0] == '/usr/bin/pmset':
                return Mock(returncode=0, stdout='Power state: a format this code does not read\n')
            if argv[1:3] == ['rpc', 'terminal.paste']:
                typed_at.append(fixture.clock())
            return normal(argv, **kwargs)

        def awake_time(wall=None):
            wall = fixture.clock() if wall is None else wall
            return wall if wall < slept_at else max(slept_at, wall - 600)

        terminal = CmuxTerminal(runner=runner, path='/usr/local/bin/cmux')
        restart = SelfRestart(fixture.state, fixture.home, SESSION, SURFACE, terminal, runner,
                              sleep=fixture.clock.sleep, clock=fixture.clock, monotonic=awake_time)
        outcome = restart.resume()

        self.assertEqual((outcome, normal.typed), ('resumed', [RESUME_PROMPT]))
        self.assertGreaterEqual(awake_time(typed_at[0]) - awake_time(slept_at + 600), refresh.UNKNOWN_POWER_SECONDS)

    def test_the_try_comes_30_seconds_after_the_error(self):
        """오류가 난 뒤 30초가 지나야 넣는다."""
        fixture = self.fixture(user_text('작업해 줘'), interruption('connection_failed'))
        normal, typed_at = FakeRunner(fixture), []

        def runner(argv, **kwargs):
            if argv[1:3] == ['rpc', 'terminal.paste']:
                typed_at.append(fixture.clock())
            return normal(argv, **kwargs)

        started = fixture.clock()
        fixture.restart(runner).resume()

        self.assertEqual(normal.typed, [RESUME_PROMPT])
        self.assertGreaterEqual(typed_at[0] - started, RESUME_GAP_SECONDS)

    def test_a_lost_connection_is_resumed_only_once_the_api_answers(self):
        """12-17 19:34~19:59 82458391: ENOTFOUND로 끊긴 턴에 네트워크가 없는 동안 세 번을 다 넣고 포기했다. 연결이 끊긴 턴은 API에 닿은 뒤에 넣고, 잠자기로 끊긴 턴은 API를 보지 않고 넣는다."""
        for kind, waits in (('connection_failed', True), ('computer_slept', False)):
            with self.subTest(kind=kind):
                fixture = self.fixture(user_text('작업해 줘'), interruption(kind))
                normal, typed_at = FakeRunner(fixture), []

                def runner(argv, **kwargs):
                    if argv[1:3] == ['rpc', 'terminal.paste']:
                        typed_at.append(fixture.clock())
                    return normal(argv, **kwargs)

                back_at = fixture.clock() + 3600
                with patch('refresh.api_reachable', side_effect=lambda: fixture.clock() >= back_at):
                    outcome = fixture.restart(runner).resume()

                self.assertEqual((outcome, normal.typed), ('resumed', [RESUME_PROMPT]))
                self.assertEqual(typed_at[0] >= back_at, waits)

    def test_three_tries_at_one_stuck_point_or_ten_until_a_turn_ends_are_the_limit(self):
        """진행 없이 한 자리에서 3번, 정상으로 끝난 턴 뒤로 모두 10번을 넣었으면 더 넣지 않는다."""
        stuck = [user_text('작업해 줘'), interruption('connection_failed')]
        for i in range(3):
            stuck += [user_text(RESUME_PROMPT), interruption('connection_failed', f'e{i + 1}')]
        progressing = [assistant_text('끝났습니다.'), user_text('작업해 줘'), interruption()]
        for i in range(10):
            progressing += [user_text(RESUME_PROMPT), tool_call(f't{i}'),
                            interruption(uuid=f'e{i + 1}')]
        for entries in (stuck, progressing):
            with self.subTest(entries=len(entries)):
                fixture = self.fixture(*entries)
                runner = FakeRunner(fixture)

                outcome = fixture.restart(runner).resume()

                self.assertEqual((outcome, runner.typed), ('resume_gave_up', []))

    def test_a_normal_turn_end_or_progress_starts_the_count_again(self):
        """정상으로 끝난 턴 앞의 시도는 세지 않고, 이어서 일을 진행한 뒤 다시 멈추면 새 자리로 센다."""
        tries = [user_text(RESUME_PROMPT), interruption('connection_failed', 'r1'),
                 user_text(RESUME_PROMPT), interruption('connection_failed', 'r2'),
                 user_text(RESUME_PROMPT)]
        after_end = [user_text('작업해 줘'), interruption()] + tries + [
            assistant_text('끝났습니다.'), user_text('다음 작업'), interruption(uuid='last')]
        after_progress = [user_text('작업해 줘'), interruption()] + tries + [
            tool_call(), interruption(uuid='last')]
        for entries in (after_end, after_progress):
            with self.subTest(entries=len(entries)):
                fixture = self.fixture(*entries)
                runner = FakeRunner(fixture)

                outcome = fixture.restart(runner).resume()

                self.assertEqual((outcome, runner.typed), ('resumed', [RESUME_PROMPT]))

    def test_the_error_entry_written_after_the_hook_is_still_resumed(self):
        """실패 훅은 Claude Code가 오류 항목을 쓰기 전에 돌므로, 도우미는 30초 뒤 기록을 보고 판단한다."""
        fixture = self.fixture(user_text('작업해 줘'))
        runner = FakeRunner(fixture)
        fixture.clock.at(fixture.clock() + 1, lambda: fixture.transcript(
            user_text('작업해 줘'), interruption('connection_failed')))

        outcome = fixture.restart(runner).resume()

        self.assertEqual((outcome, runner.typed), ('resumed', [RESUME_PROMPT]))

    def test_a_session_continued_meanwhile_is_left_alone(self):
        """기다리는 동안 사용자가 직접 이어서 입력했으면 넣지 않는다."""
        fixture = self.fixture(user_text('작업해 줘'), interruption())
        runner = FakeRunner(fixture)
        fixture.clock.at(fixture.clock() + 10, lambda: fixture.transcript(
            user_text('작업해 줘'), interruption(), user_text('계속해')))

        outcome = fixture.restart(runner).resume()

        self.assertEqual((outcome, runner.typed), ('resume_superseded', []))

    def test_a_draft_holds_the_resume_without_asking_pmset_whether_the_mac_is_awake(self):
        """입력창에 초안이 있는 동안에는 이어하기를 넣지 못하므로 Mac이 깨어 있는지(pmset)부터 묻지 않는다."""
        fixture = self.fixture(user_text('작업해 줘'), interruption())
        drafting = Mock(wraps=FakeRunner(fixture))
        drafting._mock_wraps.screen_text = screen('❯ 아직 쓰는 중')

        outcome = fixture.restart(drafting).resume()

        self.assertEqual(outcome, 'resume_not_ready')
        self.assertFalse([call for call in drafting.call_args_list if call.args[0][0] == '/usr/bin/pmset'])

    def test_background_work_does_not_hold_back_the_resume_but_an_answer_or_a_draft_does(self):
        """이어하기는 재시작과 달리 백그라운드 작업을 끊지 않아 기다리지 않지만, 응답 중이거나 입력창에 초안이 있으면 넣지 않는다."""
        fixture = self.fixture(user_text('작업해 줘'), interruption())
        busy_shell = FakeRunner(fixture, children='201 101 /bin/zsh\n')
        self.assertEqual(fixture.restart(busy_shell).resume(), 'resumed')

        fixture = self.fixture(user_text('작업해 줘'), interruption())
        drafting = FakeRunner(fixture)
        drafting.screen_text = screen('❯ 아직 쓰는 중')
        outcome = fixture.restart(drafting).resume()
        self.assertEqual((outcome, drafting.typed), ('resume_not_ready', []))

        fixture = self.fixture(user_text('작업해 줘'), interruption())
        fixture.register('busy', fixture.started_at())
        answering = FakeRunner(fixture)
        outcome = fixture.restart(answering).resume()
        self.assertEqual((outcome, answering.typed), ('resume_not_ready', []))


class ParkingTests(unittest.TestCase):
    """12-01 P-010: 오래 기다리는 도우미는 PARK_SECONDS 뒤 기다림을 감시 프로세스에 맡기고 끝난다. 감시는 그 도우미가 하던
    확인으로 깨울 때를 정하고, 깨운 도우미는 맡긴 자리에서 같은 기한으로 이어 가 기다리던 도우미와 같은 결과를 남긴다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def park(self, restart, run):
        """What helper() keeps of the wait restart leaves to the watcher while run() goes on."""
        restart.can_park = lambda waited: waited > refresh.PARK_SECONDS
        with self.assertRaises(refresh.Parked) as left:
            run()
        wait = left.exception
        return json.loads(json.dumps({'site': wait.site, 'args': wait.site_args, 'deadline': wait.deadline,
                                      'redraw_checked': restart.redraw_checked,
                                      'last_session': restart.last_session, 'last_resumed': restart.last_resumed}))

    def take_up(self, fixture, runner, record):
        """A helper the watcher woke for record, or the watcher's stand-in that checks it."""
        restart = fixture.restart(runner)
        restart.can_park = lambda waited: waited > refresh.PARK_SECONDS
        restart.parked, restart.last_session, restart.last_resumed = record, record['last_session'], record['last_resumed']
        return restart

    def test_a_restart_wait_is_left_to_the_watcher_and_taken_up_where_it_was(self):
        """응답 중인 세션을 기다리는 도우미는 0, 3, 9, 21, 45, 75초에 보고 기다림을 맡긴다. 감시의 확인은 세션이 바쁜 동안은 깨우지 않고 쉬면 깨우며, 깨운 도우미는 그 기다림에서 이어 `/restart`를 넣는다."""
        fixture = SessionFixture(self.tmp.name, status='busy')
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업해 줘'))
        runner = FakeRunner(fixture)
        started = fixture.clock()
        helper = fixture.restart(runner)

        record = self.park(helper, helper.run)
        left_after = fixture.clock() - started
        watcher = self.take_up(fixture, runner, record)
        while_busy = watcher.parked_due(record)
        fixture.register('idle', SWITCHED_AT - 600)
        once_idle = watcher.parked_due(record)
        outcome = self.take_up(fixture, runner, record).run()

        self.assertEqual((record['site'], left_after, while_busy, once_idle), ('ready', 75, False, True))
        self.assertEqual(record['deadline'], started + READY_TIMEOUT_SECONDS)
        self.assertEqual((outcome, runner.typed), ('restarted', ['/restart']))

    def test_the_watcher_wakes_the_helper_for_the_account_question_and_leaves_the_answer_to_it(self):
        """맡긴 기다림 중에 어느 계정으로 이어 갈지 묻는 창이 뜨면 감시는 키를 넣지 않고 도우미를 깨우고, 깨운 도우미가 「Continue, and don't ask again」을 고른 뒤 이어하기 문구를 넣는다."""
        fixture = SessionFixture(self.tmp.name)
        fixture.transcript(user_text('작업해 줘'), owner_refused())
        runner = OwnerQuestionRunner(fixture, at_restart=True)
        runner.screen_text = screen('❯ 아직 쓰는 중')
        helper = fixture.restart(runner)

        record = self.park(helper, helper.resume)
        runner.ask()
        due = self.take_up(fixture, runner, record).parked_due(record)
        keys_from_the_watcher = runner.typed + runner.pressed
        outcome = self.take_up(fixture, runner, record).resume()

        self.assertEqual((record['site'], due, keys_from_the_watcher), ('resume', True, []))
        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('resumed', [DONT_ASK_AGAIN_CHOICE, 'Continue'], OWNER_KEYS, [RESUME_PROMPT]))

    def test_the_watcher_wakes_a_restart_wait_for_the_limit_menu_and_leaves_the_answer_to_the_helper(self):
        """재시작을 맡긴 기다림 중에 한도 선택창이 뜨면 감시는 키를 넣지 않고 도우미를 깨우고, 깨운 도우미가 「Stop and wait for limit to reset」을 고른 뒤 `/restart`를 넣는다."""
        fixture = SessionFixture(self.tmp.name, status='busy')
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업해 줘'))
        runner = LimitMenuRunner(fixture, at_restart=True)
        helper = fixture.restart(runner)

        record = self.park(helper, helper.run)
        runner.at_restart = False
        runner.ask()
        due = self.take_up(fixture, runner, record).parked_due(record)
        keys_from_the_watcher = runner.typed + runner.pressed
        outcome = self.take_up(fixture, runner, record).run()

        self.assertEqual((record['site'], due, keys_from_the_watcher), ('ready', True, []))
        self.assertEqual((outcome, runner.chosen, runner.pressed, runner.typed),
                         ('restarted', [STOP_AND_WAIT], ['enter'], ['/restart']))

    def test_a_new_limit_wakes_a_parked_restart_even_if_the_prompt_has_not_redrawn(self):
        fixture = SessionFixture(self.tmp.name, status='shell')
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업'))
        runner = RedrawRunner(fixture, screen())
        helper = fixture.restart(runner)
        record = self.park(helper, helper.run)
        fixture.clock.now += 120
        fixture.register('idle', fixture.started_at())
        fixture.note(dict(limit_error(at=fixture.clock()), apiError='usage_limit_reached'))

        due = self.take_up(fixture, runner, record).parked_due(record)
        self.assertEqual((due, runner.typed), (True, []))
        with patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE}):
            outcome = self.take_up(fixture, runner, record).run()

        self.assertEqual((outcome, runner.sent), ('restarted_and_continued', ['/restart', CONTINUE_PROMPT]))

    def test_a_limit_before_parking_can_redraw_once_when_background_work_ends_later(self):
        fixture = SessionFixture(self.tmp.name, status='idle')
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업'), limit_error(at=fixture.clock()))
        runner = RedrawRunner(fixture, screen(footer='partial frame'))
        runner.children = '201 101 /bin/zsh\n'
        helper = fixture.restart(runner)
        record = self.park(helper, helper.run)
        watcher = self.take_up(fixture, runner, record)
        self.assertFalse(watcher.parked_due(record))
        runner.children = ''
        self.assertTrue(watcher.parked_due(record))
        woken = self.take_up(fixture, runner, record)
        with patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE}):
            again = self.park(woken, woken.run)
        self.assertEqual(runner.typed, ['\x0c'])
        self.assertFalse(self.take_up(fixture, runner, again).parked_due(again))

    def test_the_watcher_leaves_a_wait_for_the_switch_parked_under_the_limit_menu(self):
        """전환을 기다리며 맡긴 기다림은 한도 선택창이 떠도 깨우지 않는다. 전환 전의 선택창은 사용자에게 둔다."""
        fixture = SessionFixture(self.tmp.name, status='waiting', started_at=SWITCHED_AT + 30)
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업해 줘'), limit_error())
        runner = LimitMenuRunner(fixture)
        helper = fixture.restart(runner)

        record = self.park(helper, helper.run)
        due = self.take_up(fixture, runner, record).parked_due(record)

        self.assertEqual((record['site'], due, runner.pressed), ('switch', False, []))

    def test_a_wait_the_watcher_cannot_take_goes_on_here_until_it_can(self):
        """감시가 맡긴 기다림을 받지 못하는 동안(옛 감시이거나 감시가 없다) 도우미는 PARK_SECONDS를 넘겨도 스스로 30초마다 보며 기다리고, 받을 수 있게 된 뒤 다음 확인을 마치고 같은 기한으로 맡긴다(12-01 2회차 리뷰 W5)."""
        fixture = SessionFixture(self.tmp.name, status='busy')
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업해 줘'))
        runner = FakeRunner(fixture)
        started = fixture.clock()
        helper = fixture.restart(runner)
        helper.can_park = lambda waited: waited > refresh.PARK_SECONDS and fixture.clock() - started >= 200

        with self.assertRaises(refresh.Parked) as left:
            helper.run()

        self.assertEqual((left.exception.site, fixture.clock() - started, left.exception.deadline),
                         ('ready', 225, started + READY_TIMEOUT_SECONDS))

    def test_a_parked_wait_ends_with_the_outcome_its_helper_would_have_logged(self):
        """맡긴 기다림도 끝나는 때와 결과는 그대로다. 전환을 기다리던 한도 멈춤은 사용자가 이어 가면 session_ended:user_continued, 기한(8시간)이 지나면 no_switch로 끝나고, 감시는 그 둘에서 깨운다."""
        for event, expected in (('user_continued', 'session_ended:user_continued'), ('deadline', 'no_switch')):
            with self.subTest(event=event):
                fixture = SessionFixture(Path(self.tmp.name) / event)
                fixture.transcript(user_text('작업해 줘'), limit_error())
                runner = FakeRunner(fixture)
                helper = fixture.restart(runner)
                record = self.park(helper, helper.run)
                watcher = self.take_up(fixture, runner, record)
                waiting = watcher.parked_due(record)
                if event == 'user_continued':
                    fixture.note(user_text('계속해 줘'))
                    fixture.note(assistant_text('계속합니다.'))
                else:
                    fixture.clock.sleep(REFRESH_WINDOW_SECONDS)

                due = watcher.parked_due(record)
                outcome = self.take_up(fixture, runner, record).run()

                self.assertEqual((record['site'], record['args'], waiting, due, outcome),
                                 ('switch', {'was_limited': True}, False, True, expected))

    def test_a_parked_resume_is_taken_up_without_the_gap_after_the_error(self):
        """이어하기 도우미도 입력창 초안이 남아 있으면 기다림을 맡긴다. 감시가 깨운 도우미는 오류 뒤 30초를 다시 기다리지 않고 바로 이어하기 문구를 넣는다."""
        fixture = SessionFixture(self.tmp.name)
        fixture.transcript(user_text('작업해 줘'), interruption())
        runner = FakeRunner(fixture)
        runner.screen_text = screen('❯ 아직 쓰는 중')
        helper = fixture.restart(runner)
        record = self.park(helper, helper.resume)
        runner.screen_text = screen()
        woke_at = fixture.clock()

        outcome = self.take_up(fixture, runner, record).resume()

        self.assertEqual((record['site'], outcome, runner.typed, fixture.clock()), ('resume', 'resumed', [RESUME_PROMPT], woke_at))


class StuckSessionTests(unittest.TestCase):
    """훅이 다시 오지 않는 멈춘 세션을 찾는다(11-25 ai봇)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.count = 0

    def found(self, *entries, environment=f'CMUX_SURFACE_ID={SURFACE} TERM=xterm', window_open=True,
              ended=False, fixture=None):
        if fixture is None:
            self.count += 1
            fixture = SessionFixture(Path(self.tmp.name) / str(self.count))
            record_switch(fixture.state, SWITCHED_AT)
            fixture.transcript(*entries)
        variables = dict(word.split('=', 1) for word in environment.split())
        reader = Mock(side_effect=OSError(3, 'No such process')) if ended else Mock(return_value=variables)
        now = SWITCHED_AT + (60 if window_open else REFRESH_WINDOW_SECONDS + 60)
        with patch('refresh.time.time', return_value=now), patch('macos.process_environment', reader):
            return stuck_sessions(fixture.home, fixture.state, CmuxTerminal(), Mock())

    def test_the_sweep_records_the_limit_an_error_names_and_asks_for_one_reading(self):
        """한도 오류가 알려 준 한도와 초기화 시각을, 도우미가 맡지 않는 관리 실행기 세션이라도 기록하고 사용량 조회를 요청한다.
        같은 오류를 다시 보면 요청을 되풀이하지 않고, 이미 초기화된 한도의 오류는 기록하지 않는다."""
        error = {**limit_error(at=SWITCHED_AT), 'apiError': 'usage_limit_reached', 'quotaLimits': {
            'status': 'rejected', 'resetsAt': SWITCHED_AT + 9000, 'rateLimitType': 'seven_day'}}
        past = {**error, 'quotaLimits': {**error['quotaLimits'], 'resetsAt': SWITCHED_AT + 1}}
        managed = f'CMUX_SURFACE_ID={SURFACE} MAC_SETUP_MANAGED_CLAUDE_SESSION_ID={SESSION}'
        fixture = SessionFixture(self.tmp.name)
        fixture.transcript(user_text('작업해 줘'), error)

        self.assertEqual(self.found(environment=managed, fixture=fixture), [])

        self.assertEqual(fixture.state.load('limit_rejections'), {'windows': [
            {'window': 'seven_day', 'resets_at': SWITCHED_AT + 9000, 'at': SWITCHED_AT}]})
        self.assertEqual(fixture.state.load('usage_request'), {'requested_at': SWITCHED_AT + 60})
        fixture.state.save('usage_request', {})
        self.found(environment=managed, fixture=fixture)
        self.assertEqual(fixture.state.load('usage_request'), {})
        expired = SessionFixture(Path(self.tmp.name) / 'expired')
        expired.transcript(user_text('작업해 줘'), past)
        self.found(environment=managed, fixture=expired)
        self.assertEqual(expired.state.load('limit_rejections'), {})

    def test_switch_scans_every_old_interactive_session_on_its_own_surface(self):
        fixture = SessionFixture(self.tmp.name)
        fixture.transcript(user_text('running'))
        sessions = fixture.home / 'sessions'
        project = fixture.home / 'projects' / '-Users-test'
        original = json.loads((sessions / '101.json').read_text())
        for pid, name, kind, started in [(102, 'second', 'interactive', SWITCHED_AT - 1),
                                         (103, 'new', 'interactive', SWITCHED_AT + 1),
                                         (104, 'shell', 'bg', SWITCHED_AT - 1),
                                         (105, 'other-profile', 'interactive', SWITCHED_AT - 1)]:
            (sessions / f'{pid}.json').write_text(json.dumps(dict(original, pid=pid, sessionId=name,
                                                        kind=kind, startedAt=started * 1000)))
            (project / f'{name}.jsonl').write_text(json.dumps(user_text('work')))
        def environment(pid):
            return dict({'CMUX_SURFACE_ID': f'pane-{pid}'}, **({'CLAUDE_CONFIG_DIR': '/custom'} if pid == 105 else {}))
        with patch('macos.process_environment', side_effect=environment):
            results = stuck_sessions(fixture.home, fixture.state, CmuxTerminal(), Mock(), switched_at=SWITCHED_AT)
        self.assertCountEqual(results, [(SESSION, 'pane-101', 101, '--switch-helper'),
                                        ('second', 'pane-102', 102, '--switch-helper')])

    def test_a_limit_stop_or_a_cut_turn_in_a_cmux_surface_is_found(self):
        self.assertEqual(self.found(user_text('작업해 줘'), limit_error()),
                         [(SESSION, SURFACE, 101, '--helper')])
        self.assertEqual(self.found(user_text('작업해 줘'), interruption()),
                         [(SESSION, SURFACE, 101, '--resume')])
        self.assertEqual(self.found(user_text('작업해 줘'), login_expired()),
                         [(SESSION, SURFACE, 101, '--resume')])

    def test_sessions_a_helper_cannot_continue_are_left_out(self):
        """끝난 턴, cmux 밖이나 관리 실행기 세션, 이어하기를 다 쓴 끊김, 기간이 지나 한 번 넣은 한도 멈춤은 뺀다."""
        cut = [user_text('작업해 줘'), interruption()]
        for i in range(3):
            cut += [user_text(RESUME_PROMPT), interruption(uuid=f'e{i + 1}')]
        retried = [user_text('작업해 줘'), limit_error(), user_text(CONTINUE_PROMPT), limit_error()]
        self.assertEqual(self.found(user_text('작업해 줘'), assistant_text('끝났습니다.')), [])
        outside = 'TERM=xterm'
        self.assertEqual(self.found(user_text('작업해 줘'), limit_error(), environment=outside), [])
        managed = f'CMUX_SURFACE_ID={SURFACE} MAC_SETUP_MANAGED_CLAUDE_PID=101'
        self.assertEqual(self.found(user_text('작업해 줘'), limit_error(), environment=managed), [])
        inherited = managed.replace('PID=101', 'PID=7')
        self.assertEqual(self.found(user_text('작업해 줘'), limit_error(), environment=inherited),
                         [(SESSION, SURFACE, 101, '--helper')])
        self.assertEqual(self.found(*cut), [])
        self.assertEqual(self.found(*retried, window_open=False), [])
        # Within the window a restart can still move it to the new account.
        self.assertEqual(self.found(*retried), [(SESSION, SURFACE, 101, '--helper')])

    def test_a_session_whose_process_ended_is_left_out(self):
        """등록 파일이 남아 있어도 프로세스가 끝나 그 환경을 읽지 못하면 뺀다."""
        self.assertEqual(self.found(user_text('작업해 줘'), limit_error(), ended=True), [])

    def test_the_records_of_a_session_gone_for_a_week_are_removed(self):
        """세션별 기록(이어하기 1회 기록과 잠금, 포기한 멈춤, 턴 끝 작업 수)은 그 세션이 등록에서 사라지고 일주일 동안 그대로면 지운다. 살아 있는 세션과 최근 기록은 남긴다."""
        fixture = SessionFixture(self.tmp.name)
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업해 줘'), assistant_text('끝났습니다.'))
        week_ago = SWITCHED_AT - 8 * 86400
        names = {('continue-', 'gone-old'): week_ago, ('stop-', 'gone-old'): week_ago, ('tasks-', 'gone-new'): SWITCHED_AT,
                 ('continue-', SESSION): week_ago}
        for (prefix, session_id), at in names.items():
            path = fixture.state.root / f'{prefix}{refresh.session_key(session_id)}.json'
            path.write_text('{}')
            os.utime(path, (at, at))
            if prefix == 'continue-':
                path.with_suffix('.lock').write_text('')

        self.found(fixture=fixture)

        left = sorted(path.name.split('-')[0] + ('-live' if refresh.session_key(SESSION) in path.name else '')
                      + path.suffix for path in fixture.state.root.glob('*-*.*') if path.name.startswith(('continue', 'stop', 'tasks')))
        self.assertEqual(left, ['continue-live.json', 'continue-live.lock', 'tasks.json'])

    def test_a_session_on_a_provider_or_gateway_of_claude_code_2_1_333_is_left_out(self):
        """2.1.333의 새 인증 경로(게이트웨이, AWS·Google Cloud·Mantle 공급자, federation, 파일 기술자 토큰)로 띄운 세션은 기본 구독 로그인을 쓰지 않으므로 다른 프로필처럼 뺀다."""
        for variable in ('CLAUDE_CODE_USE_GATEWAY', 'CLAUDE_CODE_USE_ANTHROPIC_AWS', 'CLAUDE_CODE_USE_MANTLE',
                         'CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD', 'ANTHROPIC_FEDERATION_RULE_ID',
                         'CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR', 'CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR'):
            with self.subTest(variable=variable):
                environment = f'CMUX_SURFACE_ID={SURFACE} {variable}=1'

                self.assertEqual(self.found(user_text('작업해 줘'), limit_error(), environment=environment), [])

    def test_a_session_in_tmux_is_left_out_also_outside_a_switch(self):
        """cmux 창 안의 tmux에서 도는 세션은 창에 다른 tmux 창이 보일 수 있으므로, 전환 분배처럼 1분 점검에서도 뺀다."""
        environment = f'CMUX_SURFACE_ID={SURFACE} TMUX=/private/tmp/tmux-501/default,1,0'

        self.assertEqual(self.found(user_text('작업해 줘'), limit_error(), environment=environment), [])

    def test_a_switch_reaches_a_session_that_has_no_transcript_yet(self):
        """전환 직전에 열고 아직 첫 메시지를 보내지 않은 세션(대화 기록 없음)도 이전 계정을 들고 있으므로 전환 분배에 넣는다."""
        fixture = SessionFixture(self.tmp.name)

        with patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE}):
            results = stuck_sessions(fixture.home, fixture.state, CmuxTerminal(), Mock(), switched_at=SWITCHED_AT)

        self.assertEqual(results, [(SESSION, SURFACE, 101, '--switch-helper')])

    def test_the_transcript_in_the_project_folder_of_the_session_directory_decides(self):
        """레지스트리의 작업 폴더로 만든 프로젝트 폴더의 대화 기록을 먼저 본다. 다른 프로젝트 폴더를 모두 훑지 않는다."""
        fixture = SessionFixture(self.tmp.name)
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업해 줘'), limit_error())
        registry = fixture.home / 'sessions' / '101.json'
        registry.write_text(json.dumps(dict(json.loads(registry.read_text()), cwd='/Users/test')))
        other = fixture.home / 'projects' / '-Users-old'
        other.mkdir()
        (other / f'{SESSION}.jsonl').write_text(json.dumps(assistant_text('끝났습니다.')) + '\n')

        self.assertEqual(self.found(fixture=fixture), [(SESSION, SURFACE, 101, '--helper')])

    def test_a_cut_turn_is_walked_once_while_its_transcript_stays_the_same(self):
        """멈춘 세션의 잘린 턴은 대화 기록이 그대로인 동안 1분 점검마다 다시 거꾸로 읽지 않는다."""
        fixture = SessionFixture(self.tmp.name)
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업해 줘'), interruption())

        with patch('refresh.prompt_counts', wraps=refresh.prompt_counts) as walks:
            results = [self.found(fixture=fixture) for _ in range(2)]
            fixture.note(user_text(RESUME_PROMPT))
            fixture.note(interruption(uuid='e1'))
            results.append(self.found(fixture=fixture))

        self.assertEqual(results, [[(SESSION, SURFACE, 101, '--resume')]] * 3)
        self.assertEqual(walks.call_count, 2)

    def test_a_session_a_helper_holds_is_passed_over_before_its_cut_turn_is_walked(self):
        """도우미가 잡고 있는 세션은 1분 점검과 전환 분배가 그 창의 도우미 잠금을 먼저 보고 거른다. 잘린 턴을 걷지 않는다(12-01 P-014, P-052)."""
        fixture = SessionFixture(self.tmp.name)
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업해 줘'), interruption())

        with fixture.state.lock(refresh.helper_lock('--resume', SESSION, SURFACE)), \
                patch('refresh.prompt_counts', wraps=refresh.prompt_counts) as walks:
            held = self.found(fixture=fixture)
        with fixture.state.lock(refresh.helper_lock('--switch-helper', SESSION, SURFACE)), \
                patch('macos.process_environment', return_value={'CMUX_SURFACE_ID': SURFACE}):
            dispatched = stuck_sessions(fixture.home, fixture.state, CmuxTerminal(), Mock(), switched_at=SWITCHED_AT)

        self.assertEqual((held, walks.call_count, dispatched), ([], 0, []))

    def test_a_helper_that_waited_in_vain_leaves_its_stop_to_the_user(self):
        """창이 지난 한도 멈춤과 끊긴 턴의 도우미가 입력창 초안 때문에 8시간 동안 아무것도 넣지 못하고 끝나면, 1분 점검이 같은 멈춤에 도우미를 다시 띄우지 않는다(전에는 8시간 폴링이 끝없이 되풀이됐다)."""
        for stop in (dict(limit_error(), uuid='l0'), interruption()):
            with self.subTest(stop=stop['uuid']):
                fixture = SessionFixture(Path(self.tmp.name) / stop['uuid'])
                record_switch(fixture.state, SWITCHED_AT)
                fixture.transcript(user_text('작업해 줘'), stop)
                fixture.clock.now = SWITCHED_AT + REFRESH_WINDOW_SECONDS + 60
                runner = FakeRunner(fixture)
                runner.screen_text = screen('❯ 아직 쓰는 중')
                restart = fixture.restart(runner)

                outcome = restart.resume() if stop['uuid'] == 'e0' else restart.run()

                self.assertIn(outcome, ('continuation_deferred', 'resume_not_ready'))
                self.assertEqual(self.found(fixture=fixture, window_open=False), [])

    def test_a_stop_a_helper_waited_on_in_vain_gets_no_helper_until_it_or_the_switch_changes(self):
        """창이 지난 한도 멈춤이나 이어하기를 못 넣은 끊김을 8시간 기다리다 끝난 도우미가 있으면, 대화 기록 끝이나 전환이 바뀔 때까지 1분 점검이 같은 멈춤에 도우미를 다시 띄우지 않는다."""
        fixture = SessionFixture(self.tmp.name)
        record_switch(fixture.state, SWITCHED_AT)
        fixture.transcript(user_text('작업해 줘'), dict(limit_error(), uuid='l0'))
        fixture.state.save('stop-' + refresh.session_key(SESSION),
                           {'entry': 'l0', 'since': SWITCHED_AT, 'outcome': 'continuation_deferred'})

        skipped = self.found(fixture=fixture, window_open=False)
        record_switch(fixture.state, SWITCHED_AT + REFRESH_WINDOW_SECONDS)
        found = self.found(fixture=fixture, window_open=False)

        self.assertEqual((skipped, found), ([], [(SESSION, SURFACE, 101, '--helper')]))

    def test_a_handoff_its_helper_left_is_found_in_its_own_pane_while_its_switch_is_pending(self):
        """도우미가 끝내지 못한 인계(재시작을 기다리던 대기 기록, 재시작 뒤 미룬 이어하기)가 남은 세션은 영수증을 남긴 창에서, 그 전환 기간 안에, 프로세스가 살아 있을 때만 찾아 전환 도우미를 띄운다. 대기 기록이 가리키는 프로세스가 끝났어도 그 대화를 지금 연 프로세스를 찾는다(S-021). 관리 실행기, tmux, 다른 프로필 세션은 한도 멈춤처럼 뺀다."""
        waiting = {'phase': 'waiting', 'pid': 99, 'procStart': STARTED, 'since': SWITCHED_AT,
                   'startedAt': int((SWITCHED_AT - 600) * 1000), 'session_id': SESSION}
        surface = f'CMUX_SURFACE_ID={SURFACE}'
        for kind in ('deferred', 'waiting'):
            fixture = deferred_continue_fixture(Path(self.tmp.name) / kind)
            if kind == 'waiting':
                fixture.state.save(refresh.receipt_name(SESSION, SURFACE), waiting)
            for options, expected in (
                    ({}, [(SESSION, SURFACE, 101, '--switch-helper')]),
                    ({'window_open': False}, []),
                    ({'ended': True}, []),
                    ({'environment': 'CMUX_SURFACE_ID=ANOTHER-PANE'}, []),
                    ({'environment': f'{surface} MAC_SETUP_MANAGED_CLAUDE_PID=101'}, []),
                    ({'environment': f'{surface} TMUX=/private/tmp/tmux-501/default,1,0'}, []),
                    ({'environment': f'{surface} CLAUDE_CONFIG_DIR=/custom'}, [])):
                with self.subTest(kind=kind, **options):
                    found = self.found(fixture=fixture, **options)

                    self.assertEqual(found, expected)

if __name__ == '__main__':
    unittest.main()
