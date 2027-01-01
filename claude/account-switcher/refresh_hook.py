#!/usr/bin/env python3
"""Claude Code Stop/StopFailure hook: restart this session after an account switch, and continue
a turn that sleep, a lost connection or an ended login cut.

The hook itself only checks and returns, so a turn never waits on it. When the session
stopped at a usage limit or started before the latest switch, it launches a detached helper
(`--helper`) that waits for the switch and does the restart through the session's own terminal
pane (see refresh.py). When an interruption cut the turn, a `--resume` helper types the
continue prompt once the Mac is awake. A helper whose wait outlasts PARK_SECONDS leaves it to the
watcher (`--watch-switches`) in a parked- record and ends, while the watcher says it wakes parked waits; the
watcher makes the same check and starts a helper to go on from there once it is due. Set
ACCOUNT_SWITCHER_STATE_DIR to use another state directory (tests).
"""

from contextlib import ExitStack, contextmanager, suppress
import functools
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from refresh import (ALTERNATE_PROFILE_ENV, DEFAULT_TERMINAL, LIMIT_ERROR, LIMIT_FAILURE,  # noqa: E402
                     LIMIT_WAIT_STEP_SECONDS, LOGIN_ENDED, LOGIN_UNSAVED_TEXT, OWNER_TEXT, PARK_SECONDS, PARKED,
                     REFRESH_WINDOW_SECONDS, RESTART_WAITS, WAIT_STEP_SECONDS, Parked, SelfRestart, SessionEnded,
                     SessionUnavailable, close_unattended_exit_questions, helper_lock, helper_running, hook_ancestors,
                     is_interruption, is_limit_error, last_message, note_turn_end, process_children, stuck_sessions,
                     switch_pending)
from storage import LockBusy, State, SwitcherError, folder_changes, read_json  # noqa: E402
from switchcore.choices import TERMINALS, pick  # noqa: E402

DEFAULT_STATE = HERE.parents[1] / 'private/claude/account-switcher'
LOG = 'session-restarts.log'
# Only a process started inside cmux may read or type into a surface ("Access denied - only
# processes started inside cmux can connect", 2026-11-25), so a session's turn end starts the one
# watcher, and the helpers it starts inherit that access.
SWEEP_SECONDS = 60
LIMIT_CHECK_INTERVAL = 60
WATCH = 'switch_watch'
# The local dashboard's development cleanup asks the watcher here to reap the helpers it started.
REAP_SOCKET = 'reap-helpers.sock'
# A later turn end replaces a watcher this old or one whose code changed: the watcher started 2026-11-27
# 15:34 still ran on 12-01 the code from before three commits, with the cmux access of a pane closed since.
WATCH_REPLACE_SECONDS = 3600
# Longer than the watcher's longest step, a switch dispatch with its gaps between helpers.
WATCH_HANDOVER_SECONDS = 60
# A switch started a helper for each of 11~17 sessions within seconds, all running ps, lsof and cmux at
# once, and one timed out (2026-11-30 12:21: 16 helpers within 24 seconds, one TimeoutExpired).
DISPATCH_GAP_SECONDS = 2
RESTART_LOG_BYTES = 1 << 20
# What a helper's starter tells it about the session, and the mark of a helper the watcher started to take up
# the parked wait of its lock.
CONTEXT = ('CLAUDE_SWITCHER_ANCESTORS', 'CLAUDE_SWITCHER_TRANSCRIPT', 'CLAUDE_SWITCHER_REGISTRY_PID')
WOKEN = 'CLAUDE_SWITCHER_PARKED'
# Claude Code 2.1.333 StopFailure `error` values a resend can get past, and `unknown`: sleep or a lost
# connection is server_error. invalid_request (prompt_too_long, image_error), billing and model errors fail
# the same way again: 19 of 25 resume helpers of 2026-11-25~30 found no error entry to continue. Of
# invalid_request only a login the Keychain refused to store and a login other than the account the session
# started on are resumed (resumable_failure).
RESUMABLE_FAILURES = frozenset({'server_error', LOGIN_ENDED, 'unknown'})


def state_dir():
    return Path(os.environ.get('ACCOUNT_SWITCHER_STATE_DIR') or DEFAULT_STATE)


def transcript_hint(session_id, value):
    if isinstance(value, str):
        path = Path(value).resolve()
        if path.name == f'{session_id}.jsonl' and path.is_relative_to(Path.home() / '.claude/projects'):
            return path
    return None


def hook():
    """Never fail or block a turn: a problem only skips the helpers, and its name goes to the restart
    log."""
    state = session_id = None
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        session_id = payload.get('session_id')
        state = State(state_dir())
        start_helpers(payload, state)
    except (SessionEnded, SwitcherError, OSError, ValueError, subprocess.SubprocessError) as failure:
        if state is not None:
            with suppress(SwitcherError, OSError):
                record_outcome(state, session_id, f'hook_error:{type(failure).__name__}')
    return 0


def start_helpers(payload, state):
    """Start the helpers this turn end calls for: a restart after a switch or a limit stop, and a resume
    after an interruption."""
    terminal_name = configured_terminal(state)
    try:
        terminal = pick('terminal', terminal_name, TERMINALS)()
    except ValueError:
        record_outcome(state, payload.get('session_id'), 'config_error:terminal')
        return
    session_id, pane = payload.get('session_id'), terminal.pane_in(os.environ)
    if (not isinstance(session_id, str) or not session_id.replace('-', '').isalnum() or not pane
            or os.environ.get('TMUX') or os.environ.get('STY')
            or any(os.environ.get(key) for key in ALTERNATE_PROFILE_ENV)):
        return
    registration = parent_registration(session_id)
    if registration and registration['kind'] == 'bg':
        # Claude Code gives a background session the CMUX_SURFACE_ID of the terminal that started it.
        if payload.get('hook_event_name') == 'StopFailure' and payload.get('error') == LIMIT_FAILURE:
            request_limit_check(state, session_id)
        return
    try:
        start_watcher_if_due(state)
    except (SwitcherError, OSError, ValueError) as failure:
        record_outcome(state, session_id, f'hook_error:{type(failure).__name__}')
    try:
        # Claude Code lists the session's background tasks only in this payload (12-01 S-070).
        note_turn_end(state, session_id, payload, time.time(), (registration or {}).get('startedAt'))
    except (SwitcherError, OSError, ValueError) as failure:
        record_outcome(state, session_id, f'hook_error:{type(failure).__name__}')
    managed_session = session_id == os.environ.get('MAC_SETUP_MANAGED_CLAUDE_SESSION_ID')
    managed_pid = os.environ.get('MAC_SETUP_MANAGED_CLAUDE_PID', '')
    if managed_pid.isdecimal():
        try:
            managed = read_json(Path.home() / '.claude/sessions' / f'{managed_pid}.json')
        except (FileNotFoundError, ValueError):
            managed = {}
        managed_session |= managed.get('sessionId') == session_id
    config_home = Path.home() / '.claude'
    restart = SelfRestart(state, config_home, session_id, pane, terminal)
    hint = transcript_hint(session_id, payload.get('transcript_path'))
    if registration and hint and payload.get('prompt_id'):
        # The hook is invoked again on each turn, including in an already-open interactive session.
        from plugin_recovery import current_failure, schedule
        try:
            failure = current_failure(hint, payload['prompt_id'], registration, config_home)
            wanted, fresh = schedule(state, registration, pane, failure, config_home)
            if wanted:
                launch(['--reload-plugin', session_id, pane], os.environ.copy())
            if fresh:
                print(json.dumps({'systemMessage': f"[계정 자동변환기] {failure['plugin']} {failure['before']}의 "
                                  "PreToolUse 파일이 사라졌습니다. 입력창이 비면 /reload-plugins를 실행합니다."},
                                 ensure_ascii=False))
        except (OSError, ValueError, TypeError, AttributeError, KeyError, SwitcherError, subprocess.SubprocessError):
            pass  # The existing account-switch and interruption checks still run.
    # The transcript first: needed() runs ps, which timed out when many sessions stopped at a
    # limit at once (2026-11-16 11:08).
    # StopFailure runs before Claude Code writes the error entry (2026-11-24 11:17: the
    # transcript still ended with the prompt). Its own error field or text tells a limit stop, and any
    # other failure starts the resume helper, which reads the transcript later.
    failed = payload.get('hook_event_name') == 'StopFailure'
    error = payload.get('last_assistant_message') if failed else None
    try:
        limited = (failed and payload.get('error') == LIMIT_FAILURE
                   or isinstance(error, str) and bool(LIMIT_ERROR.search(error)))
        entry = None if limited else last_turn_entry(config_home / 'projects', session_id, hint)
        limited = limited or is_limit_error(entry)
        if limited:
            request_limit_check(state, session_id)
        interrupted = not limited and (resumable_failure(payload) if failed else is_interruption(entry))
        # The switch records come after the transcript: a torn one reads as no switch, and an
        # interruption is resumed all the same.
        switching = switch_pending(state, time.time())
        pending = restart.pending() if switching else {}
        if not (limited or interrupted or switching):
            return
        if registration:
            restart.last_session, restart.ancestors = registration, [registration['pid']]
        else:
            try:
                restart.ancestors = hook_ancestors()
            except (OSError, subprocess.SubprocessError) as failure:
                # Without the process chain a resume helper still finds the session by its id.
                record_outcome(state, session_id, f'hook_error:{type(failure).__name__}')
                restart.ancestors = None
        needed = limited or bool(pending) or restart.ancestors is not None and restart.needed()
        if managed_session:
            needed = False
            interrupted = interrupted and not pending and not restart.needed()
    except SessionUnavailable as unavailable:
        # A helper started without a readable registration waited 15 seconds and ended as session_ended
        # (2026-11-26~27: 55 times for one session); the watcher's sweep takes up a session that stays
        # stopped.
        record_outcome(state, session_id, f'hook_unavailable:{unavailable}')
        return
    # A resume helper always starts: the one running takes its ticket and looks again.
    needed = needed and not helper_running(state, '--helper', session_id, pane)
    modes = [mode for mode, wanted in (('--resume', interrupted), ('--helper', needed))
             if wanted]
    if not modes:
        return
    registered = restart.last_session if isinstance(restart.last_session, dict) else None
    context = {'CLAUDE_SWITCHER_ANCESTORS': None if restart.ancestors is None else ','.join(map(str, restart.ancestors)),
               'CLAUDE_SWITCHER_TRANSCRIPT': hint and str(hint),
               'CLAUDE_SWITCHER_REGISTRY_PID': registered and str(registered['pid'])}
    environment = helper_environment(state, terminal_name, context)
    for mode in modes:
        launch([mode, session_id, pane], environment)


def request_limit_check(state, session_id):
    """Coalesce simultaneous limit stops into one dashboard-style usage request."""
    try:
        with state.lock('usage-request'):
            now = time.time()
            last = state.load_record('usage_request').get('requested_at')
            if type(last) in (int, float) and 0 <= now - last < LIMIT_CHECK_INTERVAL:
                return
            state.save('usage_request', {'requested_at': now})
    except LockBusy:
        return
    except (OSError, SwitcherError, ValueError) as error:
        with suppress(OSError, SwitcherError):
            record_outcome(state, session_id, f'usage_request_error:{type(error).__name__}')


def last_turn_entry(projects, session_id, hint):
    """The transcript's last real entry, read once for both the limit and the interruption judgment."""
    try:
        return last_message(projects, session_id, hint if hint is not None and hint.is_file() else None)
    except FileNotFoundError:
        raise SessionUnavailable('Session transcript is being replaced') from None


def resumable_failure(payload):
    """True when the StopFailure is one a resend gets past. 2.1.333 reports a refreshed login the Keychain
    refused to store as invalid_request (12-01 review 7), which the sweep took up only a minute later, and
    2.1.340 so a turn it kept from sending for a login other than the account the session started on."""
    error, text = payload.get('error', 'unknown'), payload.get('last_assistant_message')
    resendable = (error == 'invalid_request' and isinstance(text, str)
                  and (LOGIN_UNSAVED_TEXT in text or text.startswith(OWNER_TEXT)))
    return error in RESUMABLE_FAILURES or resendable


def parent_registration(session_id):
    """This session's registration found through the process that runs the hook, else None. Claude Code
    runs the hook command through `/bin/sh -c`, which execs it, so that process is the session itself; one
    file read spares ps -ax (20 ms with 1,100 processes, 2026-12-01) on the turn ends of the 8 hours after a
    switch."""
    pid = os.getppid()
    try:
        entry = read_json(Path.home() / '.claude/sessions' / f'{pid}.json')
    except (FileNotFoundError, ValueError, SwitcherError):
        return None
    owned = (entry.get('pid'), entry.get('sessionId')) == (pid, session_id)
    return entry if owned and entry.get('kind') in ('interactive', 'bg') else None


def configured_terminal(state):
    """The terminal name config.json gives, read here because a turn end must not import
    service.py (its HTTP and TLS modules)."""
    return state.load('config').get('terminal', DEFAULT_TERMINAL)


def record_outcome(state, session_id, outcome):
    path = state.root / LOG
    with state.lock('session-restart-log', blocking=True):
        if path.exists() and path.stat().st_size >= RESTART_LOG_BYTES:
            path.replace(path.with_suffix('.log.1'))
        with open(path, 'a', opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW, 0o600)) as stream:
            stream.write(json.dumps({'at': time.time(), 'session': str(session_id)[:8],
                                     'outcome': outcome}) + '\n')


def launch(arguments, environment):
    return subprocess.Popen([sys.executable, __file__, *arguments],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True, env=environment)


def start_watcher_if_due(state):
    """Start the watcher from this turn end, at most once a SWEEP_SECONDS, while none runs or the
    running one is due for replacement."""
    if watcher_current(state):
        return
    now = time.time()
    try:
        with state.lock('sweep-launch'):
            at = state.load_record('sweep').get('at')
            if type(at) in (int, float) and 0 <= now - at < SWEEP_SECONDS:
                return
            launch(['--sweep'], os.environ.copy())
            state.save('sweep', {'at': now})
    except LockBusy:
        return


def watcher_current(state):
    """True while a watcher holds the watch that started less than WATCH_REPLACE_SECONDS ago on the code
    here."""
    try:
        with state.lock('switch-watch'):
            return False
    except LockBusy:
        record = state.load_record(WATCH)
        started = record.get('started')
        return (type(started) in (int, float) and 0 <= time.time() - started < WATCH_REPLACE_SECONDS
                and record.get('code') == code_version())


def code_version():
    """When the watcher's code last changed. A change in another module takes effect with the next
    replacement by age."""
    return max(os.stat(HERE / name).st_mtime_ns for name in ('refresh_hook.py', 'refresh.py', 'background_sessions.py'))


def run_sweep():
    """Become the watcher, or sweep once while a watcher keeps the watch past the handover, as one of the
    code before 2026-12-01 does."""
    state = State(state_dir())
    try:
        try:
            watch_switches(state)
        except LockBusy:
            with state.lock('sweep'):
                sweep(state)
    except LockBusy:
        pass  # another sweep runs now
    except (SwitcherError, OSError, ValueError, subprocess.SubprocessError) as error:
        record_outcome(state, 'watch', f'watch_error:{type(error).__name__}')
    return 0


def watch_switches(state):
    """Dispatch each new switch, sweep stopped sessions every SWEEP_SECONDS and wake the helpers of parked
    waits, also while every session idles and no turn ends, until a newer watcher claims the watch. A failed
    step or parked wait is logged once while it keeps failing and tried again on the next wake; it holds up none
    of the others, and no error ends the watcher, without which parked waits wait for the next turn end (12-01
    round-2 review W2). After a round where one failed, the watcher rests WAIT_STEP_SECONDS before the next."""
    with ExitStack() as watch:
        take_watch(state, watch)
        listener = watch.enter_context(reap_listener(state.root))
        wait = watch.enter_context(folder_changes(state.root, listener))
        helpers, due, logged, waits = [], 0.0, set(), {}
        while state.load_record(WATCH).get('pid', os.getpid()) == os.getpid():
            # Popen only reaps finished children when it starts another: 15 helpers stayed <defunct> for
            # a day (2026-12-01).
            helpers = reap_helpers(helpers, listener)
            failed = set()
            # Parked waits first: a session stopped at a limit waits for a switch there, and its helper
            # noticed the switch within seconds while the dispatch of the others takes 2 seconds a session.
            helpers += wake_parked(state, waits, failed)
            # The minute's sweep and the time of the next do not hang on the dispatch: while a dispatch kept
            # failing, due stayed past, the wait below returned at once and no sweep ran (12-07 round-3
            # review W6: 15600 rounds in 5 s).
            sweeping = time.monotonic() >= due
            if sweeping:
                due = time.monotonic() + SWEEP_SECONDS
            try:
                helpers += dispatch_switch(state)
            except Exception as error:
                failed.add(type(error).__name__)
            if sweeping:
                try:
                    with state.lock('sweep'):
                        helpers += sweep(state)
                except LockBusy:
                    pass  # a sweep that could not take the watch runs now
                except Exception as error:
                    failed.add(type(error).__name__)
                try:
                    helpers += sweep_background(state)
                except Exception as error:
                    failed.add(type(error).__name__)
                try:
                    close_exit_questions(state)
                except Exception as error:
                    failed.add(type(error).__name__)
            for name in sorted(failed - logged):
                with suppress(OSError):
                    record_outcome(state, 'watch', f'watch_error:{name}')
            logged = failed
            if failed:
                # Here even when the folder changed: a failed save makes and removes its temporary file in it,
                # which alone would start the next round, and the step that failed, at once.
                time.sleep(WAIT_STEP_SECONDS)
            wake = min(due, time.monotonic() + WAIT_STEP_SECONDS) if waits else due
            wait(max(0, wake - time.monotonic()))


def wake_parked(state, waits, failed):
    """Start the helper of each parked wait whose check finds what it waits for or why it ends, whose session
    ended or whose deadline passed, DISPATCH_GAP_SECONDS apart as a switch's dispatch does; returns them. Like
    the helper that parked it, a wait is checked every LIMIT_WAIT_STEP_SECONDS, by its deadline, and at once
    when the switch record or its session's registration changed (waits keeps its SelfRestart, with the
    caches, and when to look again); all checks of a round share one process snapshot. A record parked before
    the Mac started is dropped: its helper and session ended with that boot. Its lock is looked at only before
    its helper would start: a helper that takes a wait up removes its record under that lock. A wait whose look
    fails is passed over until it is due again, its error's name added to failed."""
    boot = time.time() - time.clock_gettime(time.CLOCK_MONOTONIC)
    snapshot = functools.cache(lambda: process_children(subprocess.run))
    helpers, parked = [], set()
    for path in sorted(state.root.glob(f'{PARKED}*.json')):
        try:
            record = state.load_record(path.stem)
            if not record or record['at'] < boot:
                path.unlink(missing_ok=True)
                continue
            parked.add(path.stem)
            watched = waits.get(path.stem)
            if not watched or watched['at'] != record['at']:
                # Its helper checked it last just before it parked the wait.
                restart = parked_restart(state, record)
                waits[path.stem] = {'at': record['at'], 'restart': restart, 'signals': restart.signals(),
                                    'next': min(time.monotonic() + LIMIT_WAIT_STEP_SECONDS, record['deadline'])}
                continue
            restart = watched['restart']
            helper = watched.get('helper')
            if helper is not None and helper.poll() is None:
                continue
            signals = restart.signals()
            if time.monotonic() < watched['next'] and signals == watched['signals']:
                continue
            watched.update(next=min(time.monotonic() + LIMIT_WAIT_STEP_SECONDS, record['deadline']), signals=signals)
            restart.children = snapshot
            if not restart.parked_due(record):
                reason = restart.wait_reason
                if record.get('site') in RESTART_WAITS and reason and reason != watched.get('reason'):
                    record_outcome(state, record['session_id'], f'waiting:{reason}')
                    watched['reason'] = reason
                continue
            if helpers:
                time.sleep(DISPATCH_GAP_SECONDS)
            if state.lock_held(path.stem.removeprefix(PARKED)):
                continue  # its helper or a resume helper a newer cut started is taking it up
            environment = dict(helper_environment(state, record['terminal'], record['context']), **{WOKEN: '1'})
            watched['helper'] = launch([record['mode'], record['session_id'], record['pane']], environment)
            helpers.append(watched['helper'])
        except Exception as error:
            failed.add(type(error).__name__)
    snapshot.cache_clear()
    for name in waits.keys() - parked:
        del waits[name]
    return helpers


def parked_restart(state, record):
    """The SelfRestart whose checks stand for those of the helper that parked record."""
    terminal = pick('terminal', record['terminal'], TERMINALS)()
    restart = helper_restart(state, record['session_id'], record['pane'], record['mode'], terminal, record['context'])
    restart.last_session, restart.last_resumed = record['last_session'], record['last_resumed']
    return restart


@contextmanager
def reap_listener(directory):
    """The private socket the local dashboard's development cleanup connects to so that the watcher, which
    alone can wait for its helpers, reaps them (main 59fb01c); None when it cannot be bound. Only the watcher
    holding switch-watch.lock binds or replaces it."""
    import socket
    path = directory / REAP_SOCKET
    try:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError:
        yield None
        return
    with listener:
        try:
            if path.is_socket() and not path.is_symlink():
                path.unlink()
            listener.bind(str(path))
        except OSError:
            listener.close()
            yield None
            return
        try:
            path.chmod(0o600)
            listener.listen(1)
            listener.setblocking(False)
        except OSError:
            listener.close()
            path.unlink(missing_ok=True)
            yield None
            return
        try:
            yield listener
        finally:
            path.unlink(missing_ok=True)


def reap_helpers(helpers, listener=None):
    """The helpers still running; the finished ones are reaped, and a waiting cleanup request gets their pids
    as one JSON line. Only helpers this watcher started are polled, so other processes keep their exit status."""
    running, reaped = [], []
    for helper in helpers:
        if helper.poll() is None:
            running.append(helper)
        else:
            reaped.append(helper.pid)
    if listener is not None:
        try:
            client, _ = listener.accept()
        except OSError:
            return running  # no request waits
        with client:
            try:
                client.settimeout(0.5)
                client.sendall(json.dumps(reaped).encode() + b'\n')
            except OSError:
                pass  # A caller that timed out still checks the process table.
    return running


def take_watch(state, watch):
    """Claim the watch, then hold its lock once the watcher before this one sees the claim and lets go;
    LockBusy when it keeps the watch past WATCH_HANDOVER_SECONDS. The claim tells helpers that this watcher wakes
    parked waits."""
    claim = {'pid': os.getpid(), 'started': time.time(), 'code': code_version(), 'wakes_parked': True}
    with state.lock('watch-claim', blocking=True):
        state.save(WATCH, claim)
    deadline = time.monotonic() + WATCH_HANDOVER_SECONDS
    while True:
        try:
            watch.enter_context(state.lock('switch-watch'))
            return
        except LockBusy:
            if time.monotonic() >= deadline:
                # The next turn end tries again.
                with state.lock('watch-claim', blocking=True):
                    if state.load_record(WATCH) == claim:
                        state.save(WATCH, {'pid': os.getpid(), 'started': 0, 'code': None})
                raise
            time.sleep(0.5)


def dispatch_switch(state):
    """Start a helper for each session started before a switch not dispatched yet; returns them."""
    change = state.load_record('session_refresh')
    since = change.get('since')
    if (not change.get('notify_sessions') or type(since) not in (int, float)
            or not 0 <= time.time() - since <= REFRESH_WINDOW_SECONDS
            or state.load_record('session_scan').get('since') == since):
        return []
    helpers = sweep(state, switched_at=since)
    state.save('session_scan', {'since': since})
    return helpers


def sweep(state, *, switched_at=None):
    """Start a helper for each stopped session that none handles now, DISPATCH_GAP_SECONDS apart; returns
    them. The helpers inherit this process's terminal access and type into the stopped session's own pane."""
    terminal_name = configured_terminal(state)
    terminal = pick('terminal', terminal_name, TERMINALS)()
    state.prune_handoffs(Path.home() / '.claude/sessions')
    helpers = []
    for session_id, pane, pid, mode in stuck_sessions(Path.home() / '.claude', state, terminal, switched_at=switched_at):
        if helpers:
            time.sleep(DISPATCH_GAP_SECONDS)
        # A turn end may have started a helper for the session during the gaps before it.
        if helper_running(state, mode, session_id, pane):
            continue
        environment = helper_environment(state, terminal_name, {'CLAUDE_SWITCHER_REGISTRY_PID': str(pid)})
        helpers.append(launch([mode, session_id, pane], environment))
    return helpers


def close_exit_questions(state):
    """Close the `/exit` questions left unanswered and log each."""
    terminal = pick('terminal', configured_terminal(state), TERMINALS)()
    for session_id in close_unattended_exit_questions(Path.home() / '.claude', state, terminal):
        record_outcome(state, session_id, 'exit_question_closed')


def open_background_sessions(state):
    from background_sessions import BackgroundSessions
    return BackgroundSessions(state, Path.home() / '.claude', state.load('config')['claude_executable'],
                              terminal=pick('terminal', configured_terminal(state), TERMINALS)())


def sweep_background(state):
    """Start a helper for each background session due for one that none handles now; returns them."""
    if not state.load('config'):
        return []
    from background_sessions import record_name
    helpers = []
    for session_id in open_background_sessions(state).due():
        if state.lock_held(record_name(session_id)):
            continue
        if helpers:
            time.sleep(DISPATCH_GAP_SECONDS)
        environment = dict(os.environ, ACCOUNT_SWITCHER_STATE_DIR=str(state.root))
        helpers.append(launch(['--background', session_id], environment))
    return helpers


def background_helper(session_id):
    from background_sessions import CARRIED_ON, record_name
    state = State(state_dir())
    try:
        with state.lock(record_name(session_id)):
            sessions = open_background_sessions(state)
            outcome = sessions.carry_on(session_id)
            if outcome in CARRIED_ON:
                record_outcome(state, session_id, outcome)
                outcome = sessions.reattach(session_id)
    except LockBusy:
        return 0
    except (SwitcherError, OSError, ValueError, subprocess.SubprocessError) as error:
        outcome = f'background_error:{type(error).__name__}'
    if outcome is not None:
        record_outcome(state, session_id, outcome)
    return 0


def helper(session_id, pane, mode='--helper'):
    """Handle the session in pane as mode says and log the outcome. A long wait goes on in the watcher once it
    outlasts PARK_SECONDS here while the watcher wakes parked waits (a parked- record, no outcome yet); a helper
    the watcher starts for that record takes it up where it was left."""
    state = State(state_dir())
    resume = mode == '--resume'
    try:
        name = os.environ.get('CLAUDE_SWITCHER_TERMINAL', DEFAULT_TERMINAL)
        terminal = pick('terminal', name, TERMINALS)()
        key = helper_lock(mode, session_id, pane)
        ticket_name = key + '-pending'
        ticket = state.root / (ticket_name + '.json')
        parked_path = state.root / f'{PARKED}{key}.json'
        context = {key: os.environ.get(key) for key in CONTEXT}
        with ExitStack() as owner:
            with state.lock(key + '-schedule', blocking=True):
                try:
                    owner.enter_context(state.lock(key))
                except LockBusy:
                    if resume:
                        state.save(ticket_name, context)
                    return 0
                ticket.unlink(missing_ok=True)
                # Any other helper, a resume one a newer cut started, looks again from the start instead.
                parked = state.load_record(parked_path.stem) if os.environ.get(WOKEN) else {}
                parked_path.unlink(missing_ok=True)
            last_resumed = None
            while True:
                restart = helper_restart(state, session_id, pane, mode, terminal, context)
                restart.last_resumed = last_resumed
                if parked:
                    restart.parked, restart.last_session = parked, parked['last_session']
                    restart.last_resumed, parked = parked['last_resumed'], {}
                try:
                    outcome = restart.resume() if resume else restart.run()
                except Parked as wait:
                    state.save(parked_path.stem, {
                        'site': wait.site, 'args': wait.site_args, 'deadline': wait.deadline, 'at': time.time(),
                        'mode': mode, 'session_id': session_id, 'pane': pane, 'terminal': name, 'context': context,
                        'redraw_checked': restart.redraw_checked,
                        'last_session': restart.last_session, 'last_resumed': restart.last_resumed})
                    outcome = None
                last_resumed = restart.last_resumed
                with state.lock(key + '-schedule', blocking=True):
                    if resume and ticket.exists():
                        parked_path.unlink(missing_ok=True)  # the ticket's look replaces the wait parked here
                        context = state.load(ticket_name)
                        ticket.unlink()
                        continue
                    owner.close()
                    break
    except LockBusy:
        return 0  # Another helper already handles this session.
    except (SwitcherError, OSError, ValueError, subprocess.SubprocessError) as exc:
        outcome = f'error:{type(exc).__name__}'
    if outcome is not None:
        record_outcome(state, session_id, outcome)
    return 0


def helper_restart(state, session_id, pane, mode, terminal, context):
    """The SelfRestart a helper of mode runs for the session with the context its starter passed."""
    restart = SelfRestart(state, Path.home() / '.claude', session_id, pane, terminal)
    restart.require_foreground = mode == '--switch-helper'
    restart.can_park = lambda waited: waited > PARK_SECONDS and parked_waits_woken(state)
    chain = context.get('CLAUDE_SWITCHER_ANCESTORS')
    if chain is not None:
        restart.ancestors = [int(pid) for pid in chain.split(',') if pid.isdecimal()]
    restart.transcript = transcript_hint(session_id, context.get('CLAUDE_SWITCHER_TRANSCRIPT'))
    if restart.transcript is None:
        # A sweep passes no path; found once, the checks of hours of waiting read it directly
        # instead of searching every project folder.
        with suppress(SessionUnavailable):  # none yet: each check looks again
            restart.transcript = restart.transcript_path()
    pid = context.get('CLAUDE_SWITCHER_REGISTRY_PID') or ''
    if pid.isdecimal():
        restart.registry_hint = {'pid': int(pid)}
    return restart


def parked_waits_woken(state):
    """True while the watcher holding the watch says in its claim that it wakes parked waits. One on the code
    before 2026-12-03 knows none, and stays after an update until a turn end replaces it: a wait parked under it
    waited for nobody, and its sweep started a helper for the session every minute (12-01 round-2 review W5)."""
    return state.lock_held('switch-watch') and state.load_record(WATCH).get('wakes_parked') is True


def helper_environment(state, terminal_name, context):
    """The environment of a helper started for a session: this process's, with that session's context."""
    environment = os.environ.copy()
    for key in (*CONTEXT, WOKEN):
        environment.pop(key, None)
    environment.update({key: value for key, value in context.items() if value is not None})
    environment.update(ACCOUNT_SWITCHER_STATE_DIR=str(state.root), CLAUDE_SWITCHER_TERMINAL=terminal_name)
    return environment


if __name__ == '__main__':
    if sys.argv[1:] in (['--sweep'], ['--watch-switches']):
        sys.exit(run_sweep())
    if len(sys.argv) == 4 and sys.argv[1] in ('--helper', '--switch-helper', '--resume'):
        sys.exit(helper(sys.argv[2], sys.argv[3], sys.argv[1]))
    if len(sys.argv) == 3 and sys.argv[1] == '--background':
        sys.exit(background_helper(sys.argv[2]))
    if len(sys.argv) == 4 and sys.argv[1] == '--reload-plugin':
        from plugin_recovery import reload_session
        state = State(state_dir())
        terminal = pick('terminal', configured_terminal(state), TERMINALS)()
        reload_session(SelfRestart(state, Path.home() / '.claude', sys.argv[2], sys.argv[3], terminal))
        sys.exit(0)
    sys.exit(hook())
