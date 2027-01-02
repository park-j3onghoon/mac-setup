import contextlib
import json
import os
from pathlib import Path
import pty
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SCRIPT = Path(__file__).resolve().parent / 'restart.sh'
SURFACE = '11111111-2222-3333-4444-555555555555'
FAKE_PS = '''#!/bin/bash
pid=${!#}
case $* in
    *args=*|*command=*) echo "${PROCESS_NAME:-$AGENT} $AGENT" ;;
    *)
        if [[ $pid == 999998 ]]; then
            if [[ $CHANGE == hook && ! -f $HOME/hooked ]] && ! kill -0 "$SESSION_PID" 2>/dev/null; then
                touch "$HOME/hooked"
                SHELL_STATE=S
            fi
            echo "1 999998 ttys001 ${SHELL_STATE:-S+} Thu Jan  1 00:00:00 2026 -/bin/zsh"
        elif [[ $(/bin/ps -o stat= -p "$pid") == Z* ]]; then
            echo "999998 $pid ?? Z Thu Jan  1 00:00:00 2026 <defunct>"
        elif [[ $pid == "$SUBSHELL_PID" ]] && kill -0 "$pid" 2>/dev/null; then
            echo "999998 $pid ttys001 S+ Thu Jan  1 00:00:00 2026 -/bin/zsh"
        elif kill -0 "$pid" 2>/dev/null; then
            year=2026
            if [[ $CHANGE == pid && -f $HOME/listed && $(wc -c < "$HOME/listed") -gt 1 ]]; then year=2027; fi
            echo "${SUBSHELL_PID:-999998} ${SUBSHELL_PID:-$pid} ttys001 ${SESSION_STATE:-S+} Thu Jan  1 00:00:00 $year ${PROCESS_NAME:-$AGENT}"
        else
            exit 1
        fi ;;
esac
'''
FAKE_CMUX = r'''#!{python} -I
import json, os, signal, subprocess, sys, time
from pathlib import Path
command, text = sys.argv[1], sys.argv[-1]
home = Path.home()
surface = os.environ['CMUX_SURFACE_ID']
change = os.getenv('CHANGE')
def stall_once(name):
    marker = home/f'stalled-{name}'
    if change == 'stall' and not marker.exists():
        marker.touch()
        time.sleep(5)
def session_ended():
    return subprocess.run(['/bin/ps', '-p', os.environ['SESSION_PID'], '-o', 'pid='], stdout=subprocess.DEVNULL).returncode
if command == 'rpc':
    stall_once('rpc')
    assert sys.argv[2] == 'surface.send_text'
    assert json.loads(text) == dict(surface_id=surface, text='')
    detached = subprocess.check_output(['/bin/ps', '-p', str(os.getppid()), '-o', 'ppid=']).strip() == b'1'
    if change == 'hang':
        time.sleep(5)
    if change == 'deny' and detached or change == 'revoke' and (home/'probe').exists():
        sys.exit('Access denied')
    (home/'probe').touch()
    print(json.dumps(dict(surface_id=surface, queued=change == 'queued')))
    sys.exit()
if 'tree' in sys.argv:
    if session_ended():
        stall_once('tree')
    item = dict(id=surface, type='terminal', tty='ttys002' if change == 'tty' else 'ttys001')
    print(json.dumps(dict(windows=[dict(workspaces=[dict(panes=[dict(surfaces=[item])])])])))
    sys.exit()
if command == 'notify':
    (home/'notice').write_text(text)
    sys.exit(change == 'revoke')
if command == 'send':
    if change == 'deny':
        sys.exit('Access denied')
    typed = text.replace('\\n', '\n')
    if typed == '/goal clear\n':
        (home/'release').touch()
elif command == 'send-key':
    typed = '\n'
else:
    sys.exit(0)
with open(os.environ['TYPED'], 'a', encoding='utf-8') as out:
    out.write(typed)
if (home/'typed').read_text() == '/exit\n':
    os.kill(int(os.environ['SESSION_PID']), signal.SIGTERM)
sys.exit(command == 'send' and int(os.environ['SEND_EXIT']))
'''
FAKE_CLAUDE = r'''#!{python} -I
import json, os, sys, time
from pathlib import Path
home = Path.home()
change = os.getenv('CHANGE')
if sys.argv[1:] == ['agents', '--json']:
    listed = home / 'listed'
    count = len(listed.read_text()) if listed.exists() else 0
    with listed.open('a') as out:
        out.write('x')
    if count and change == 'transient' and count == 1:
        sys.exit(1)
    if count and change == 'slow':
        time.sleep(2)
    if change == 'missing' and count or change == 'restarting' and count == 1:
        print('[]')
        sys.exit()
    row = dict(kind=os.getenv('KIND', 'interactive'), id='a1', pid=int(os.environ['SESSION_PID']),
               sessionId='other' if count > 0 and change == 'session' else 'fixture', status='idle')
    if change == 'turn' and count >= 2 or change == 'busy' and not (home/'release').exists():
        row['status'] = 'busy'
    print(json.dumps([row]))
elif sys.argv[1] == '--bg':
    with (home/'bg').open('a') as out:
        out.write(json.dumps(sys.argv[1:]) + '\n')
    print('backgrounded · b2 · ok')
elif sys.argv[1] == '--version':
    print('2.0')
elif sys.argv[1] == 'stop':
    (home/'stopped').write_text(sys.argv[2])
else:
    with open(os.environ['STARTED'] + '.part', 'w', encoding='utf-8') as out:
        json.dump(sys.argv[1:], out)
    os.rename(os.environ['STARTED'] + '.part', os.environ['STARTED'])
'''


def wait_until(done, seconds=10):
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def read_screen(master):
    with contextlib.suppress(OSError):
        while os.read(master, 4096):
            pass


class RestartInTab(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.typed, self.started = self.home / 'typed', self.home / 'started'
        self.log = self.home / '.claude/state/refresh-session/restart.log'
        tools = self.home / 'bin'
        tools.mkdir()
        for name, body in (('cmux', FAKE_CMUX), ('claude', FAKE_CLAUDE), ('ps', FAKE_PS),
                           ('pbcopy', '#!/bin/bash\ncat > "$HOME/copied"'),
                           ('osascript', '#!/bin/bash\necho "$@" > "$HOME/alert"')):
            (tools / name).write_text(body.replace('{python}', sys.executable), encoding='utf-8')
            (tools / name).chmod(0o755)
        self.env = {'HOME': str(self.home), 'PATH': f'{tools}:/usr/bin:/bin', 'LANG': 'en_US.UTF-8', 'CMUX_SURFACE_ID': SURFACE,
                    'TYPED': str(self.typed), 'STARTED': str(self.started), 'SEND_EXIT': '0'}

        self.script = SCRIPT
        self.session = subprocess.Popen(['claude', '60'], executable='/bin/sleep')
        self.addCleanup(self.session.wait, 5)
        self.addCleanup(self.session.kill)
        self.env.update(SESSION_PID=str(self.session.pid), AGENT='claude', CMUX_CODEX_PID=str(self.session.pid))

    def invoke(self, prompt, mode='restart'):
        args = [mode, self.home, self.env['SESSION_PID'], 'claude --model opus', prompt]
        if self.env['AGENT'] == 'codex':
            args = ['codex-restart', self.home, prompt]
        return subprocess.run(['/bin/bash', self.script, *args], env=self.env, text=True,
                              capture_output=True, timeout=15)

    def restart(self, prompt):
        result = self.invoke(prompt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.session.wait(timeout=15)
        self.assertTrue(wait_until(lambda: self.typed.exists() and self.log.exists() and self.log.stat().st_size))

    def open_shell_after_typing(self):
        """셸이 프롬프트를 띄우기 전에 글자가 먼저 들어온 탭을 만든다. 이때 터미널은 한 줄에 1024바이트까지만 받는다."""
        master, slave = pty.openpty()
        screen = threading.Thread(target=read_screen, args=(master,), daemon=True)
        screen.start()
        os.write(master, self.typed.read_bytes())
        shell = subprocess.Popen(['/bin/bash', '--noprofile', '--norc'], stdin=slave, stdout=slave, stderr=slave,
                                 env=self.env, start_new_session=True)
        os.close(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(screen.join, 5)
        self.addCleanup(shell.wait, 5)
        self.addCleanup(shell.kill)

    def assert_started_with(self, prompt):
        self.assertTrue(wait_until(self.started.exists), '탭의 셸이 claude를 띄우지 않았다')
        self.assertEqual(json.loads(self.started.read_text(encoding='utf-8')), ['--model', 'opus', '--', prompt])

    def register_session(self, **fields):
        folder = self.home / '.claude/sessions'
        folder.mkdir(parents=True)
        record = dict(pid=self.session.pid, sessionId='fixture', procStart='Thu Jan  1 00:00:00 2026',
                      kind='interactive', status='busy')
        record.update(fields)
        path = folder / f'{self.session.pid}.json'
        path.write_text(json.dumps(record))
        return path

    def test_background_busy_avoids_repeated_agent_lists(self):
        self.env.update(KIND='background', CHANGE='busy')
        self.register_session(kind='bg', jobId='a1')
        self.shorten_deadline()

        result = self.invoke('/go')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(wait_until((self.home / 'notice').exists))
        self.assertFalse((self.home / 'stopped').exists())
        self.assertLessEqual((self.home / 'listed').stat().st_size, 1)

    def test_shell_status_avoids_repeated_agent_lists(self):
        self.env['CHANGE'] = 'busy'
        self.register_session(status='shell')
        self.shorten_deadline()

        result = self.invoke('task')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(wait_until((self.home / 'notice').exists))
        self.assertIsNone(self.session.poll())
        self.assertLessEqual((self.home / 'listed').stat().st_size, 1)

    def test_old_process_registration_does_not_delay_idle(self):
        self.register_session(procStart='Wed Dec 31 00:00:00 2025')

        self.restart('next')

        self.assertTrue(self.typed.exists())

    def test_previous_job_registration_does_not_block_stop(self):
        self.env['KIND'] = 'background'
        self.register_session(kind='bg', jobId='other')

        result = self.invoke('next')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(wait_until((self.home / 'stopped').exists))

    def test_idle_file_alone_cannot_stop_a_busy_job(self):
        self.env.update(KIND='background', CHANGE='busy')
        self.register_session(kind='bg', jobId='a1', status='idle')
        self.shorten_deadline()

        self.invoke('/go')

        self.assertTrue(wait_until((self.home / 'notice').exists))
        self.assertFalse((self.home / 'stopped').exists())

    def test_codex_in_arguments_is_not_a_codex_process(self):
        self.env.update(AGENT='codex', PROCESS_NAME='vim')

        result = self.invoke('task')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.typed.exists())
        self.assertIsNone(self.session.poll())
        self.assertIn("codex -- 'task'", (self.home / 'copied').read_text())

    def test_missing_directory_does_not_end_the_session(self):
        result = subprocess.run(['/bin/bash', self.script, 'restart', self.home / 'gone', str(self.session.pid),
                                 'claude', 'task'], env=self.env, text=True, capture_output=True, timeout=10)

        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())

    def test_clipboard_failure_still_prints_the_command(self):
        (self.home / 'bin/pbcopy').write_text('#!/bin/bash\nexit 1\n')

        result = subprocess.run(['/bin/bash', self.script, 'codex-tab', self.home, 'go'], env=self.env,
                                text=True, capture_output=True, timeout=10)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("codex -- 'go'", result.stderr)
        self.assertEqual(result.stdout, '')

    def test_tab_copies_quoted_arguments(self):
        result = subprocess.run(['/bin/bash', self.script, 'tab', self.home, 'claude --model opus[1m]', "a'b"],
                                env=self.env, text=True, capture_output=True, timeout=10)

        self.assertEqual(result.returncode, 0, result.stderr)
        command = (self.home / 'copied').read_text()
        self.assertEqual(result.stdout, command + '\n')
        self.assertEqual(command, f"cd '{self.home}' && claude --model 'opus[1m]' -- 'a'\\''b'")

    def test_detached_access_denied_keeps_session_and_gives_command(self):
        self.env['CHANGE'] = 'deny'

        result = self.invoke('keep me')

        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Access denied', result.stderr)
        self.assertIn('붙여', result.stderr)
        self.assertIn('claude --model opus', result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())

    def test_codex_denial_sends_no_exit(self):
        self.env.update(CHANGE='deny', AGENT='codex')

        result = self.invoke('keep')

        self.assertNotEqual(result.returncode, 0)
        self.assertIn('codex --', result.stderr)
        self.assertFalse(self.typed.exists())
        self.assertIsNone(self.session.poll())

    def test_codex_waits_for_exit_and_sends_once(self):
        self.env['AGENT'] = 'codex'

        result = self.invoke('next')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.session.wait(timeout=10)
        self.assertTrue(wait_until(lambda: self.typed.exists() and 'codex --' in self.typed.read_text()))
        self.assertEqual(len(self.typed.read_text().splitlines()), 2)
        self.assertTrue(self.typed.read_text().startswith('/exit\n'))

    def test_queued_probe_keeps_session(self):
        self.env['CHANGE'] = 'queued'

        result = self.invoke('task')

        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(self.session.poll())

    def test_different_terminal_keeps_session(self):
        self.env['CHANGE'] = 'tty'

        result = self.invoke('task')

        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(self.session.poll())

    def test_revoked_access_alerts_outside_cmux(self):
        self.env['CHANGE'] = 'revoke'

        self.invoke('task')

        self.assertTrue(wait_until((self.home/'alert').exists))
        self.assertIn('claude --', (self.home/'alert').read_text())
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())

    def test_replaced_session_is_not_killed(self):
        self.env['CHANGE'] = 'session'

        self.invoke('task')

        self.assertTrue(wait_until(lambda: self.session.poll() is not None or (self.home/'notice').exists()))
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())

    def test_reused_pid_is_not_killed(self):
        self.env['CHANGE'] = 'pid'

        self.invoke('task')

        self.assertTrue(wait_until(lambda: self.session.poll() is not None or (self.home/'notice').exists()))
        self.assertIsNone(self.session.poll())

    def test_new_turn_after_idle_is_not_interrupted(self):
        self.env['CHANGE'] = 'turn'
        self.shorten_deadline()

        self.invoke('task')

        self.assertTrue(wait_until(lambda: self.session.poll() is not None or (self.home/'notice').exists()))
        self.assertIsNone(self.session.poll())

    def test_foreground_switched_after_exit(self):
        self.env['SHELL_STATE'] = 'S'
        self.shorten_deadline('PROMPT_LIMIT')

        self.invoke('task')
        self.session.wait(timeout=10)

        self.assertTrue(wait_until(lambda: self.typed.exists() or (self.home/'notice').exists()))
        self.assertFalse(self.typed.exists())

    def test_waits_while_prompt_hook_holds_the_foreground(self):
        self.env['CHANGE'] = 'hook'

        self.restart('next')
        self.open_shell_after_typing()

        self.assertTrue((self.home/'hooked').exists())
        self.assert_started_with('next')

    def test_session_started_in_subshell_restarts(self):
        subshell = subprocess.Popen(['/bin/bash', '-c', '/bin/sleep 60 & echo $!; wait'], stdout=subprocess.PIPE, text=True)
        self.addCleanup(subshell.stdout.close)
        self.addCleanup(subshell.wait, 5)
        self.addCleanup(subshell.kill)
        self.session.kill()
        self.session = subshell
        self.env.update(SESSION_PID=subshell.stdout.readline().strip(), SUBSHELL_PID=str(subshell.pid))

        self.restart('again')
        self.open_shell_after_typing()

        self.assert_started_with('again')

    def test_ends_session_that_restarted_through_the_first_signal(self):
        self.session.kill()
        self.session.wait(5)
        self.session = subprocess.Popen(['/bin/bash', '-c', 'trap "trap - TERM" TERM; touch "$HOME/ready"; '
                                         'while :; do /bin/sleep 0.1; done'], env=self.env)
        self.addCleanup(self.session.wait, 5)
        self.addCleanup(self.session.kill)
        self.env['SESSION_PID'] = str(self.session.pid)
        self.assertTrue(wait_until((self.home/'ready').exists))
        self.shorten_deadline('SIGNAL_INTERVAL')

        self.restart('next')
        self.open_shell_after_typing()

        self.assert_started_with('next')

    def test_waits_while_session_is_restarting(self):
        self.env['CHANGE'] = 'restarting'

        self.restart('next')
        self.open_shell_after_typing()

        self.assert_started_with('next')

    def test_clears_active_goal_that_keeps_the_session_working(self):
        self.env['CHANGE'] = 'busy'
        self.record_goal(dict(met=False, sentinel=True), dict(met=False, reason='남음'))

        self.restart('/goal 배포한다')
        self.open_shell_after_typing()

        self.assertEqual(self.typed.read_text().count('/goal clear\n'), 1)
        self.assert_started_with('/goal 배포한다')

    def append_record(self, **record):
        path = self.home / '.claude/projects/work/fixture.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as stream:
            print(json.dumps(dict(sessionId='fixture', entrypoint='cli', **record)), file=stream)

    def record_usage(self, tokens):
        self.append_record(type='assistant', message={'usage': {'input_tokens': tokens}})

    def test_size_restart_keeps_compacted_session_and_goal(self):
        self.record_goal(dict(met=False))
        self.record_usage(330_000)
        self.record_usage(319_999)

        result = self.invoke('/goal continue', 'restart-for-size')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('319,999', result.stdout)
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())
        self.assertFalse(list(self.log.parent.glob('prompt-*')))

    def test_size_restart_keeps_session_without_post_compaction_usage(self):
        self.record_usage(350_000)
        self.append_record(type='system', subtype='compact_boundary')

        result = self.invoke('next', 'restart-for-size')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())

    def test_size_restart_keeps_session_without_a_transcript(self):
        result = self.invoke('next', 'restart-for-size')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())
        self.assertFalse((self.home/'copied').exists())

    def test_size_restart_keeps_pending_user_input(self):
        self.record_usage(350_000)
        self.append_record(type='queue-operation', operation='enqueue', content='another task')

        result = self.invoke('next', 'restart-for-size')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())

    def test_size_restart_uses_current_boundary_after_regrowth(self):
        for tokens in [340_000, 110_000, 320_000]:
            self.record_usage(tokens)
        self.append_record(type='assistant', isApiErrorMessage=True, message={'usage': {'input_tokens': 1}})
        self.append_record(type='user', message={'content': [{'type': 'tool_result', 'content': 'ok'}]})

        result = self.invoke('next', 'restart-for-size')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.session.wait(timeout=10)
        self.assertTrue(wait_until(self.typed.exists))
        self.open_shell_after_typing()
        self.assert_started_with('next')

    def test_size_restart_rechecks_compaction_after_waiting_for_idle(self):
        self.env['CHANGE'] = 'busy'
        self.record_goal(dict(met=False))
        self.record_usage(350_000)
        result = self.invoke('next', 'restart-for-size')
        self.assertEqual(result.returncode, 0, result.stderr)

        self.record_usage(250_000)
        (self.home/'release').touch()

        self.assertTrue(wait_until((self.home/'notice').exists))
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())
        self.assertFalse(list(self.log.parent.glob('prompt-*')))

    def test_size_restart_preserves_user_input_received_while_waiting(self):
        self.env['CHANGE'] = 'busy'
        self.record_usage(350_000)
        result = self.invoke('next', 'restart-for-size')
        self.assertEqual(result.returncode, 0, result.stderr)

        self.append_record(type='user', message={'content': 'changed task'})
        self.record_usage(350_001)
        (self.home/'release').touch()

        self.assertTrue(wait_until((self.home/'notice').exists))
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())

    def test_size_restart_cancels_when_session_identity_changes(self):
        self.env['CHANGE'] = 'session'
        self.record_usage(350_000)

        result = self.invoke('next', 'restart-for-size')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(wait_until((self.home/'notice').exists))
        self.assertIsNone(self.session.poll())
        self.assertFalse(self.typed.exists())
        self.assertEqual(self.told(), '')

    def test_finished_goal_is_not_cleared(self):
        self.record_goal(dict(met=False, sentinel=True), dict(met=True, reason='끝남'))

        self.restart('next')

        self.assertNotIn('/goal', self.typed.read_text())

    def record_goal(self, *states):
        folder = self.home / '.claude/projects/work'
        folder.mkdir(parents=True)
        records = [dict(type='attachment', attachment=dict(type='goal_status', condition='배포한다', **state)) for state in states]
        (folder / 'fixture.jsonl').write_text(''.join(json.dumps(record) + '\n' for record in records))

    def test_tells_the_session_once_that_its_restart_failed(self):
        self.env['CHANGE'] = 'busy'
        self.shorten_deadline()
        self.invoke('task')
        self.assertTrue(wait_until((self.home/'notice').exists))

        helper, told, again = self.told(agent_id='a1'), self.told(), self.told()

        self.assertEqual((helper, again), ('', ''))
        output = json.loads(told)['hookSpecificOutput']
        self.assertEqual(output['hookEventName'], 'UserPromptSubmit')
        self.assertIn('1초 안에 재시작 조건이 충족되지 않았습니다.', output['additionalContext'])

    def test_restart_drops_the_notice_of_an_earlier_failure(self):
        self.log.parent.mkdir(parents=True)
        (self.log.parent / 'failed-fixture.txt').write_text('앞 실패')

        self.restart('next')

        self.assertTrue(wait_until(lambda: self.told() == ''))

    def test_settings_connect_the_failure_notice(self):
        hooks = json.loads((SCRIPT.parents[3] / 'settings.json').read_text())['hooks']

        for event in ('UserPromptSubmit', 'PostToolBatch'):
            commands = [hook['command'] for group in hooks[event] for hook in group['hooks']]
            self.assertEqual(sum('refresh-session/restart.py" notice' in command for command in commands), 1, event)

    def told(self, **fields):
        payload = dict(session_id='fixture', hook_event_name='UserPromptSubmit', **fields)
        result = subprocess.run(['/usr/bin/python3', '-I', '-B', SCRIPT.with_suffix('.py'), 'notice'], env=self.env,
                                input=json.dumps(payload), text=True, capture_output=True, timeout=10)
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        return result.stdout

    def test_waits_until_exited_session_is_reaped(self):
        self.invoke('task')

        self.assertFalse(wait_until((self.home/'notice').exists, 3))
        self.assertFalse(self.typed.exists())
        self.session.wait(timeout=5)
        self.assertTrue(wait_until(self.typed.exists))

    def test_duplicate_restart_keeps_original_prompt(self):
        self.env['CHANGE'] = 'busy'
        first = self.invoke('original')

        second = self.invoke('second')
        (self.home/'release').touch()

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertNotEqual(second.returncode, 0)
        self.session.wait(timeout=12)
        self.assertTrue(wait_until(self.typed.exists))
        self.open_shell_after_typing()
        self.assert_started_with('original')

    def test_prompt_is_private_and_removed_after_reading(self):
        self.restart('private')
        paths = list(self.log.parent.glob('prompt-*'))

        self.assertEqual([path.stat().st_mode & 0o777 for path in paths], [0o600])
        self.open_shell_after_typing()
        self.assert_started_with('private')
        self.assertFalse(paths[0].exists())

    def test_prompt_cleanup_ignores_interactive_rm(self):
        remove = self.home / 'bin/rm'
        remove.write_text('#!/bin/bash\nexit 1\n')
        remove.chmod(0o755)

        self.restart('resume')
        self.open_shell_after_typing()

        self.assert_started_with('resume')
        self.assertFalse(list(self.log.parent.glob('prompt-*')))

    def test_trailing_newlines_survive(self):
        self.restart('end\n\n')
        self.open_shell_after_typing()

        self.assert_started_with('end\n\n')

    def test_previous_log_is_bounded(self):
        self.log.parent.mkdir(parents=True)
        self.log.write_bytes(b'x' * 1_100_000)

        self.restart('task')

        self.assertTrue(wait_until(lambda: self.typed.exists() and self.log.stat().st_size < 1_100_000))
        self.assertLess(self.log.stat().st_size, 1_100_000)

    def test_background_recovers_from_one_lookup_failure(self):
        self.env.update(CHANGE='transient', KIND='background', SESSION_STATE='S')

        result = self.invoke('/go hello')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(wait_until(lambda: (self.home/'stopped').exists() or (self.home/'notice').exists()))
        self.assertTrue((self.home/'stopped').exists())
        self.assertEqual((self.home/'stopped').read_text(), 'a1')
        self.assertEqual(json.loads((self.home/'bg').read_text()), ['--bg', '-n', 'go', '--model', 'opus', '--', '/go hello'])

    def test_missing_job_is_not_stopped(self):
        self.env.update(CHANGE='missing', KIND='background')

        self.invoke('/go')

        self.assertTrue(wait_until((self.home/'notice').exists))
        self.assertFalse((self.home/'stopped').exists())

    def test_slow_lookup_cannot_kill_after_deadline(self):
        self.env['CHANGE'] = 'slow'
        self.shorten_deadline()

        self.invoke('task')

        self.assertTrue(wait_until(lambda: self.session.poll() is not None or (self.home/'notice').exists()))
        self.assertIsNone(self.session.poll())

    def test_hung_cmux_is_bounded(self):
        self.env['CHANGE'] = 'hang'
        self.shorten_deadline('READ_LIMIT', 'CALL_TIMEOUT')

        result = self.invoke('task')

        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(self.session.poll())
        self.assertIn('붙여', result.stderr)

    def test_restarts_when_cmux_answers_late(self):
        self.env['CHANGE'] = 'stall'
        self.shorten_deadline('CALL_TIMEOUT')

        self.restart('next')
        self.open_shell_after_typing()

        self.assertTrue((self.home/'stalled-rpc').exists() and (self.home/'stalled-tree').exists())
        self.assert_started_with('next')

    def shorten_deadline(self, *limits):
        self.script = self.home/'restart.sh'
        self.script.write_text(SCRIPT.read_text())
        names = '|'.join(limits or ['WAIT_LIMIT'])
        text = SCRIPT.with_suffix('.py').read_text()
        self.script.with_suffix('.py').write_text(re.sub(rf'^({names}) = \d+$', r'\1 = 1', text, flags=re.MULTILINE))

    def test_long_prompt_typed_before_shell_is_ready_starts_whole(self):
        prompt = '''manager.md를 읽고 이어받아줘. "시작할 때 할 일" 1~3, 'env' $HOME `date` 그대로. ''' + '가' * 300 + '끝'

        self.restart(prompt)
        self.open_shell_after_typing()

        self.assert_started_with(prompt)

    def test_backslash_n_in_prompt_stays_text(self):
        self.restart(r'로그의 \n 표기를 확인해줘')
        self.open_shell_after_typing()

        self.assert_started_with(r'로그의 \n 표기를 확인해줘')

    def test_starts_when_cmux_times_out_after_typing(self):
        self.env['SEND_EXIT'] = '1'

        self.restart('이어서 해줘')
        self.open_shell_after_typing()

        self.assert_started_with('이어서 해줘')


if __name__ == '__main__':
    unittest.main()
