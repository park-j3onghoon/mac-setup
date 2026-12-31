import json
from pathlib import Path
import re
import shlex
import subprocess
import time

from macos import process_environment
from refresh import (CONTINUE_PROMPT, RECORD_DAYS, RESUME_ATTEMPTS, RESUME_GAP_SECONDS, RESUME_PROMPT, RESUME_TOTAL,
                     TASK_GRACE_SECONDS, UNKNOWN_POWER_SECONDS, SelfRestart, entry_time, is_interruption,
                     is_limit_error, last_entry, last_switch, limit_rejection, parent_shell, process_start, process_state,
                     prompt_counts, record_limit_rejections, session_key, session_transcript, shell_keys,
                     switch_pending, waits_for_login)
from switchcore.terminal import TerminalUnavailable

COMMAND_SECONDS = 60
CARRY_ON_TRIES = 3
EXIT_SECONDS = 30
REATTACH_SECONDS = 15
CARRIED_ON = ('background_continued', 'background_resumed', 'background_restarted')
NIGHT_WORK_NAME = 'night-'
RECORD_PREFIX = 'background-'
# Claude Code 2.1.358 runs the prompt in a new session when the resumed one is running or gets options.
STARTED_COPY = re.compile(r'started a copy as ([0-9a-f]{8})')


def record_name(session_id):
    return RECORD_PREFIX + session_key(session_id)


class BackgroundSessions:
    """Carries on the sessions Claude Code runs without a terminal, through its own commands."""

    def __init__(self, state, config_home, claude, runner=subprocess.run, clock=time.time, sleep=time.sleep,
                 terminal=None):
        self.state, self.config_home, self.claude = state, Path(config_home), claude
        self.runner, self.clock, self.sleep, self.terminal = runner, clock, sleep, terminal

    def due(self):
        found, rejections = [], []
        for session in self.listed():
            last = self.last_entry(session)
            rejections += filter(None, [limit_rejection(last)])
            try:
                if self.next_step(session, last):
                    found.append(session['sessionId'])
            except FileNotFoundError:
                continue
        record_limit_rejections(self.state, rejections, self.clock())
        return found

    def carry_on(self, session_id):
        """The outcome of the step the session needs now, None when it needs none or cannot take it yet."""
        session = next((session for session in self.listed() if session['sessionId'] == session_id), None)
        last = self.last_entry(session) if session else None
        step = self.next_step(session, last) if session else None
        if step is None or step == 'resume' and not self.can_resend(session_id, last):
            return None
        self.count_try(session, self.occasion(last, step))
        if step == 'restart':
            self.command(session, 'respawn', session['id'])
            return 'background_restarted'
        if session.get('pid') and not self.end_process(session):
            return 'background_failed:still_running'
        prompt = {'continue': CONTINUE_PROMPT, 'resume': RESUME_PROMPT}[step]
        copy = STARTED_COPY.search(self.command(session, '--bg', '--resume', session_id, prompt))
        if copy:
            self.command(session, 'stop', copy.group(1))
            return 'background_failed:copied'
        return f'background_{step}d'

    def reattach(self, session_id):
        """The outcome for the tabs that showed the session before carry_on ended it, None when none did."""
        waiting = self.state.load_record(record_name(session_id)).get('tabs')
        if not waiting:
            return None
        command = shlex.join([self.claude, 'attach', session_id])
        for _ in range(REATTACH_SECONDS):
            waiting = [tab for tab in waiting if not (self.at_prompt(tab) and self.typed(tab, command))]
            if not waiting:
                return 'background_reattached'
            self.sleep(1)
        return 'background_tab_left'

    def at_prompt(self, tab):
        return (process_start(tab['attach'], self.runner) != tab['attach_started']
                and process_start(tab['shell'], self.runner) == tab['shell_started']
                and '+' in process_state(tab['shell'], self.runner)[0])

    def typed(self, tab, command):
        try:
            self.terminal.type_keys(tab['pane'], shell_keys(command))
        except TerminalUnavailable:
            return False
        return True

    def attached_tabs(self, session):
        listing = self.runner(['/bin/ps', '-ax', '-ww', '-o', 'pid=,stat=,args='], capture_output=True, text=True,
                              errors='replace', timeout=5, check=True).stdout
        targets = (f" attach {session['id']}", f" attach {session['sessionId']}")
        tabs = []
        for line in listing.splitlines():
            if not line.endswith(targets):
                continue
            pid, stat = line.split(None, 2)[:2]
            tab = self.tab_of(int(pid)) if '+' in stat else None
            if tab:
                tabs.append(tab)
        return tabs

    def tab_of(self, attach):
        shell = parent_shell(attach, self.runner)
        try:
            pane = self.terminal.pane_in(process_environment(attach))
        except OSError:
            return None
        if shell is None or pane is None:
            return None
        return {'pane': pane, 'attach': attach, 'attach_started': process_start(attach, self.runner),
                'shell': shell, 'shell_started': process_start(shell, self.runner)}

    def end_process(self, session):
        """Stop the session; True once its process is gone."""
        started = process_start(session['pid'], self.runner)
        if started is None:
            return False
        self.command(session, 'stop', session['id'])
        for _ in range(EXIT_SECONDS):
            # Claude Code 2.1.358 drops a stopped session from its list about 2 seconds before the process ends
            # and starts a copy when the session is resumed in between.
            self.sleep(1)
            if process_start(session['pid'], self.runner) != started:
                self.sleep(1)
                return True
        return False

    def listed(self):
        result = self.runner([self.claude, 'agents', '--json', '--all'], capture_output=True, text=True,
                             timeout=COMMAND_SECONDS, check=True)
        sessions = json.loads(result.stdout)
        in_terminals = {session.get('sessionId') for session in sessions if session.get('kind') == 'interactive'}
        found = {}
        for session in sessions:
            sid = session.get('sessionId')
            name = session.get('name') or ''
            if (session.get('kind') == 'background' and isinstance(sid, str) and sid and sid not in in_terminals
                    and isinstance(name, str) and not name.startswith(NIGHT_WORK_NAME)):
                found.setdefault(sid, session)
        return list(found.values())

    def command(self, session, *arguments):
        result = self.runner([self.claude, *arguments], capture_output=True, text=True, timeout=COMMAND_SECONDS,
                             check=True, cwd=session['cwd'], stdin=subprocess.DEVNULL)
        return result.stdout + result.stderr

    def last_entry(self, session):
        try:
            return last_entry(session_transcript(self.config_home, session))
        except (OSError, ValueError):
            return None

    def registration(self, session):
        try:
            entry = json.loads((self.config_home / 'sessions' / f"{session.get('pid')}.json").read_text())
        except (OSError, ValueError):
            return None
        return entry if entry.get('sessionId') == session['sessionId'] else None

    def next_step(self, session, last):
        """'continue' for a limit stop on the earlier login, 'resume' for a cut turn, 'restart' for an idle process
        that started before the switch, else None."""
        if not last:
            return None
        process = self.registration(session)
        if is_limit_error(last):
            step = 'continue' if self.stopped_on_earlier_login(process, last) else None
        elif is_interruption(last):
            step = 'resume' if self.resume_left(session, last) else None
        else:
            step = 'restart' if last and self.idles_on_earlier_login(session, process) else None
        if step is None:
            return None
        tries = self.tries(session['sessionId'], self.occasion(last, step))
        if tries >= CARRY_ON_TRIES or step != 'restart' and not self.may_stop(session, process, last, tries):
            return None
        return step

    def stopped_on_earlier_login(self, process, last):
        since = last_switch(self.state)
        return since is not None and (entry_time(last) < since
                                      or process is not None and process['startedAt'] < since * 1000)

    def resume_left(self, session, last):
        if not RESUME_GAP_SECONDS <= self.clock() - entry_time(last) <= RECORD_DAYS * 86400:
            return False
        attempts, total = prompt_counts(session_transcript(self.config_home, session), RESUME_PROMPT)
        return attempts < RESUME_ATTEMPTS and total < RESUME_TOTAL

    def idles_on_earlier_login(self, session, process):
        since = switch_pending(self.state, self.clock())
        return bool(since and process and process['startedAt'] < since * 1000 and process.get('status') == 'idle'
                    and process.get('unwatched') and session.get('state') != 'working')

    def may_stop(self, session, process, last, tries):
        stopped_for = self.clock() - entry_time(last)
        if stopped_for > RECORD_DAYS * 86400:
            return False
        if process is None:
            stopped_by_user = session.get('state') == 'stopped' and not tries
            return not stopped_by_user
        occupied = process.get('status') in ('busy', 'shell') or not process.get('unwatched')
        return not occupied or stopped_for >= TASK_GRACE_SECONDS

    def can_resend(self, session_id, last):
        checks = SelfRestart(self.state, self.config_home, session_id, None, None)
        if waits_for_login(last) and not checks.login_stored():
            return False
        awake = checks.awake() or checks.unknown_power and checks.wait(checks.awake, 2 * UNKNOWN_POWER_SECONDS)
        return bool(awake) and checks.reaches_api(last)

    def occasion(self, last, step):
        return f'switch-{last_switch(self.state)}' if step == 'restart' else last.get('uuid')

    def tries(self, session_id, occasion):
        return self.record(session_id, occasion).get('tries', 0)

    def count_try(self, session, occasion):
        before = self.record(session['sessionId'], occasion)
        self.state.save(record_name(session['sessionId']),
                        {'occasion': occasion, 'tries': before.get('tries', 0) + 1,
                         'tabs': self.attached_tabs(session) or before.get('tabs', [])})

    def record(self, session_id, occasion):
        record = self.state.load_record(record_name(session_id))
        return record if record.get('occasion') == occasion else {}
