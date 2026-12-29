"""Reopen the foreground Claude process on a committed local account switch."""

from datetime import datetime
from contextlib import closing
import json
import math
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time
from typing import NamedTuple
from uuid import NAMESPACE_URL, UUID, uuid5

from launch_options import resume_options
from refresh import (ALTERNATE_PROFILE_ENV, CONTINUE_PROMPT, LIMIT_WAIT_STEP_SECONDS, QUESTIONS, WAIT_STEP_SECONDS,
                     ChoiceMissing, SelfRestart, SessionEnded, background_work, completed, latest_message,
                     process_children, transcript_lines)
from refresh_hook import configured_terminal, state_dir
from switchcore.choices import TERMINALS, pick
from storage import State, SwitcherError, read_json, signal_handlers


def continuation_id(sid, since, generation=None):
    key = f'claude-account-switcher/{sid}/{float(since).hex()}'
    return str(uuid5(NAMESPACE_URL, key if generation is None else f'{key}/{generation}'))


def recovery_message(sid, since, generation=None):
    return f'{CONTINUE_PROMPT}\n[계정 전환 복구 ID {continuation_id(sid, since, generation)}]'


def receipt_in_history(projects, sid, since, generation=None):
    """A durable user message is the receipt. Missing/unreadable history is inconclusive."""
    expected = recovery_message(sid, since, generation)
    readable = False
    incomplete = False
    for path in projects.glob(f'*/{sid}.jsonl'):
        try:
            for raw in transcript_lines(path):
                try:
                    entry = json.loads(raw)
                except ValueError:
                    incomplete = True
                    continue
                if not isinstance(entry, dict) or not isinstance(entry.get('type'), str):
                    incomplete = True
                    continue
                if entry.get('isSidechain'):
                    continue
                if entry.get('type') in ('user', 'assistant'):
                    readable = True
                    # The recovery message goes in after the switch; reading backwards, the rest is older.
                    if written_before(entry, since):
                        break
                if entry.get('type') != 'user':
                    continue
                message = entry.get('message')
                if not isinstance(message, dict):
                    incomplete = True
                    continue
                content = message.get('content')
                if not isinstance(content, (str, list)) or isinstance(content, list) and any(
                        not isinstance(block, dict) or not isinstance(block.get('type'), str)
                        or block['type'] == 'text' and not isinstance(block.get('text'), str) for block in content):
                    incomplete = True
                if content == expected or isinstance(content, list) and any(
                        isinstance(block, dict) and block.get('type') == 'text' and block.get('text') == expected
                        for block in content):
                    return True
        except OSError:
            incomplete = True
    return False if readable and not incomplete else None


def written_before(entry, since):
    """True for a transcript record whose `timestamp` (「2026-11-30T05:17:22.328Z」) is earlier than since."""
    stamp = entry.get('timestamp')
    try:
        return isinstance(stamp, str) and datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp() < since
    except ValueError:
        return False


def notice(message):
    # OSC 9 is a terminal notification, so an active screen editor and its cursor
    # stay intact. Redirected stderr gets the same message as a normal log line.
    if sys.stderr.isatty():
        print(f'\033]9;[claude] {message}\007', end='', file=sys.stderr, flush=True)
    else:
        print(f'[claude] {message}', file=sys.stderr, flush=True)


def finish_receipt(state, sid, since, projects, *, clean_exit, generation=None):
    """Resolve only our saved claim; a newer switch may already own the state file."""
    def pending(record):
        return (record.get('since') == since and record.get('generation') == generation
                and sid in record.get('pending', []))

    if not pending(state.load('resume_prompts')):
        return
    received = receipt_in_history(projects, sid, since, generation)
    with state.lock('resume-prompts', blocking=True):
        record = state.load('resume_prompts')
        if not pending(record):
            return
        if received is not True and (not clean_exit or received is None):
            notice(f'복구 지시 접수 여부를 확인할 수 없습니다. 대화 {sid}의 마지막 입력을 확인해 주세요.')
            return
        record['pending'].remove(sid)
        if received:
            record.setdefault('sessions', []).append(sid)
        else:
            notice(f'대화 {sid}가 복구 지시를 기록하기 전에 종료했습니다. 같은 전환에서 다시 제출할 수 있습니다.')
        state.save('resume_prompts', record)


def claim_continuation(state, sid, since, launch=None, *, projects=None, generation=None):
    # Save the claim before spawning. A crash across exec is uncertain until the
    # deterministic marker appears in the transcript; another terminal must not resend it.
    received = projects is not None and receipt_in_history(projects, sid, since, generation) is True
    with state.lock('resume-prompts', blocking=True):
        try:
            previous = state.load('resume_prompts')
        except ValueError:
            # A torn record cannot tell which recovery went in already: reopen without one and start the
            # record again.
            notice(f'복구 기록을 읽지 못해 대화 {sid}를 이어하기 지시 없이 다시 엽니다. 마지막 입력을 확인해 주세요.')
            state.save('resume_prompts', {'since': since, 'generation': generation, 'sessions': []})
            return launch(False) if launch else False
        marker = state.load_record('session_refresh')
        current = marker.get('since')
        if generation is not None and marker.get('generation') != generation:
            return launch(False) if launch else False
        if current is not None and current != since or current is None and previous.get('since', 0) > since:
            return launch(False) if launch else False
        record = (previous if previous.get('since') == since and previous.get('generation') == generation
                  else {'since': since, 'generation': generation, 'sessions': []})
        pending = record.setdefault('pending', [])
        if sid in record.get('sessions', []):
            return launch(False) if launch else False
        if received:
            if sid in pending:
                pending.remove(sid)
            record.setdefault('sessions', []).append(sid)
            try:
                state.save('resume_prompts', record)
            except (OSError, SwitcherError, ValueError):
                notice(f'대화 {sid}에서 복구 접수를 확인했으나 상태를 저장하지 못했습니다.')
            return launch(False) if launch else False
        if sid in pending:
            if launch:
                notice(f'대화 {sid}의 복구 지시는 접수 확인 중입니다. 기존 대화 기록을 확인해 주세요.')
            return launch(False) if launch else False
        pending.append(sid)
        try:
            state.save('resume_prompts', record)
        except (SwitcherError, OSError, ValueError):
            if not launch:
                raise
            notice(f'대화 {sid}의 복구 예약을 저장할 수 없어 입력 없이 다시 엽니다.')
            return launch(False)
        if not launch:
            return True
        try:
            return launch(True)
        except OSError:
            # Popen reports an exec failure before the CLI can accept this input.
            pending.remove(sid)
            state.save('resume_prompts', record)
            raise


class Handoff(NamedTuple):
    sid: str
    cwd: Path
    unfinished: bool
    last_id: str | None
    since: float
    background: bool
    pid: int
    started_at: int
    generation: int | None = None


def switch_target(pid, launched, since, config_home, session=None, *, advanced=False, generation=None):
    """Identify the owned child and committed switch before offering a handoff."""
    if (type(since) not in (int, float) or not math.isfinite(since)
            or not advanced and not launched < since <= time.time()):
        return None
    if session is None:
        session = read_json(config_home / 'sessions' / f'{pid}.json')
    if (session.get('pid') != pid or session.get('kind') != 'interactive'
            or session.get('startedAt', 0) < int(launched * 1000)
            or not advanced and session['startedAt'] >= since * 1000):
        return None
    sid = str(UUID(session['sessionId']))
    directory = Path(session['cwd'])
    if not directory.is_absolute() or not directory.is_dir():
        return None
    projects = config_home / 'projects'
    entry = latest_message(projects, sid)
    if not entry:
        return None  # Claude cannot --resume a session before its first persisted message.
    status = session.get('status')
    if not status:
        return None
    background = background_work(session, process_children(subprocess.run), projects,
                                 time.time(), check_completion=True)
    return Handoff(sid, directory, status != 'idle' or not completed(entry) or background,
                   entry.get('uuid'), since, background, pid, session['startedAt'], generation)


def wait_exit(child, timeout):
    """The child's exit code once it exits within timeout, else None. The kernel reports the exit:
    Popen.wait(timeout) polls waitpid about 22 times a second (CPython 3.14.7)."""
    try:
        with closing(select.kqueue()) as queue:
            if child.poll() is None:
                queue.control([select.kevent(child.pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                             select.KQ_NOTE_EXIT)], 1, timeout)
    except ProcessLookupError:
        pass  # it exited after the poll
    except OSError:
        try:
            return child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
    return child.poll()


def file_stamp(path):
    """What changes when a state file is saved again, or None while it does not exist."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def run_session(binary, args, options, state, terminal, config_home, interval=2):
    child = None
    stopping = None
    projects = config_home / 'projects'

    def shutdown(signum, _frame):
        nonlocal stopping
        stopping = signum
        if child is not None and child.poll() is None:
            child.send_signal(signum)

    def terminal_interrupt(_signum, _frame):
        # The child belongs to this same foreground process group and receives the key itself.
        pass

    handlers = ((signal.SIGHUP, shutdown), (signal.SIGTERM, shutdown),
                (signal.SIGINT, terminal_interrupt), (signal.SIGQUIT, terminal_interrupt))
    env = os.environ.copy()
    cwd = None
    sid = None
    continuation = None
    handled_switch = None
    pane = terminal.pane_in(env) if not (env.get('TMUX') or env.get('STY')) else None
    with signal_handlers(handlers):
        while stopping is None:
            # A fresh process already reads the current login, even if the wall clock
            # moved backwards relative to the switch recorded before this launch.
            try:
                initial_marker = state.load('session_refresh')
                initial_switch = initial_marker.get('since')
                initial_generation = initial_marker.get('generation', 0)
            except (OSError, ValueError, SwitcherError):
                initial_switch, initial_generation = None, 0
            launched = time.time()
            receipt = None

            def launch(continue_turn):
                nonlocal receipt
                command = [binary, *args]
                if continue_turn:
                    command.extend(['--', recovery_message(*continuation)])
                if cwd is not None:
                    process = subprocess.Popen(command, cwd=cwd,
                        env=dict(env, MAC_SETUP_MANAGED_CLAUDE_SESSION_ID=sid))
                else:
                    process = subprocess.Popen(['/bin/sh', '-c',
                        'export MAC_SETUP_MANAGED_CLAUDE_PID=$$; exec "$@"',
                        'managed-claude', *command], env=env)
                if continue_turn:
                    receipt = continuation
                return process

            if continuation:
                child = claim_continuation(state, *continuation[:2], generation=continuation[2], launch=launch, projects=projects)
                continuation = None
            else:
                child = launch(False)
            if stopping is not None:
                child.send_signal(stopping)
            restart = handoff = None
            exit_requested = False
            registry = registry_stamp = None
            marker, marker_stamp, missed = {}, None, None
            check_at, step = 0.0, WAIT_STEP_SECONDS
            shutdown_deadline = None
            warned_shutdown = False
            while True:
                code = wait_exit(child, interval)
                if code is not None:
                    break
                if stopping is not None:
                    if shutdown_deadline is None:
                        shutdown_deadline = time.monotonic() + 10
                    if not warned_shutdown and time.monotonic() >= shutdown_deadline:
                        notice(f'Claude PID {child.pid}가 종료 신호에 응답하지 않습니다. 현재 프로세스를 확인해 주세요.')
                        warned_shutdown = True
                    continue
                try:
                    # The switch record changes a few times a day; reading it every 2 seconds took 43,200
                    # opens a day for each session.
                    stamp = file_stamp(state.root / 'session_refresh.json')
                    if stamp != marker_stamp:
                        marker, marker_stamp = state.load_record('session_refresh'), stamp
                    since, generation = marker.get('since'), marker.get('generation')
                    advanced = marker.get('generation', 0) > initial_generation
                    # The registration changes with the session's status; parsing it every 2 seconds
                    # undid the record cache above (12-01 review 5).
                    registration = config_home / 'sessions' / f'{child.pid}.json'
                    stamp = file_stamp(registration)
                    if stamp is None:
                        continue
                    if stamp != registry_stamp:
                        registry, registry_stamp = read_json(registration), stamp
                    if restart and registry.get('sessionId') != restart.sid:
                        restart = handoff = None
                    if since is None or (not advanced and since in (initial_switch, handled_switch)):
                        continue
                    if restart is None or (since, generation) != (restart.since, restart.generation):
                        # A session without its first message is no target until it sends one, which
                        # changes its registration.
                        if (since, generation, registry) == missed:
                            continue
                        target = switch_target(child.pid, launched, since, config_home, registry,
                                               advanced=advanced, generation=generation)
                        if not target:
                            missed = (since, generation, registry)
                            continue
                        if not os.access(binary, os.X_OK) or child.poll() is not None:
                            continue
                        restart, check_at, step = target, 0.0, WAIT_STEP_SECONDS
                        if pane:
                            handoff = SelfRestart(state, config_home, restart.sid, pane, terminal)
                            handoff.registry_hint = {'pid': child.pid}
                            handoff.require_foreground, questions = True, QUESTIONS
                        notice('계정이 바뀌었습니다. 작업과 초안을 마치면 같은 대화를 이어갑니다. '
                               '직접 준비를 마쳤다면 /exit 해도 됩니다.')
                    # ps, lsof and a screen read: back off as the helpers do while work or a draft remains.
                    if handoff and not exit_requested and time.monotonic() >= check_at:
                        check_at, step = time.monotonic() + step, min(step * 2, LIMIT_WAIT_STEP_SECONDS)
                        # The dialogs the helpers answer stop this session too: the managed sessions are no helper's,
                        # so the handoff takes the same one choice before it looks for an empty input box (12-11).
                        try:
                            ready = handoff.after_questions(handoff.ready, questions)()
                        except ChoiceMissing:
                            questions, ready = (), None  # left to the user, as a helper leaves it
                        if ready and child.poll() is None and os.tcgetpgrp(0) == os.getpgrp():
                            # A send cmux did not confirm is tried again: the next check types only into an
                            # empty input box, which a /exit still there or being run does not leave.
                            exit_requested = handoff.type('/exit')
                except (OSError, KeyError, TypeError, ValueError, SessionEnded, SwitcherError, subprocess.SubprocessError):
                    # The registry and first transcript may still be publishing.
                    continue
            if stopping is None and code == 0:
                try:
                    marker = state.load_record('session_refresh')
                    since = marker.get('since')
                    advanced = marker.get('generation', 0) > initial_generation
                    try:
                        registry = read_json(config_home / 'sessions' / f'{child.pid}.json')
                    except FileNotFoundError:
                        pass
                    if restart and (not registry or registry.get('sessionId') != restart.sid):
                        restart = None
                    if (registry and since is not None and (advanced or since not in (initial_switch, handled_switch))
                            and (restart is None or (since, marker.get('generation')) != (restart.since, restart.generation)) and os.access(binary, os.X_OK)):
                        restart = switch_target(child.pid, launched, since, config_home, registry, advanced=advanced, generation=marker.get('generation'))
                except (OSError, KeyError, TypeError, ValueError, SwitcherError, subprocess.SubprocessError):
                    restart = None
            child = None
            if receipt:
                try:
                    finish_receipt(state, *receipt[:2], projects, clean_exit=code == 0, generation=receipt[2])
                except (OSError, ValueError, SwitcherError):
                    notice(f'대화 {sid}의 복구 접수를 확인하지 못했습니다. 마지막 입력을 확인해 주세요.')
            if stopping is not None or restart is None or code != 0:
                return 128 - code if code < 0 else code
            # The native CLI owns its editor. Only its deliberate, clean exit hands
            # off the terminal; reading an idle registry cannot prove a draft is empty.
            sid, cwd, unfinished = restart.sid, restart.cwd, restart.unfinished
            handled_switch = restart.since
            try:
                last = latest_message(projects, sid)
                if last and last.get('uuid') and (exit_requested or last['uuid'] != restart.last_id):
                    # Agents cut off with an earlier process of this conversation are not work.
                    session = {'pid': restart.pid, 'sessionId': sid, 'startedAt': restart.started_at}
                    remaining = background_work(session, process_children(subprocess.run), projects,
                                                time.time(), check_completion=True)
                    unfinished = not completed(last) or remaining
            except (OSError, KeyError, ValueError, SwitcherError, subprocess.SubprocessError):
                unfinished = True
            args = [*options, '--resume', sid]
            continuation = (sid, handled_switch, restart.generation) if unfinished else None
            env['CLAUDE_CODE_RESUME_INTERRUPTED_TURN'] = '0'
        return 128 + stopping


def main(binary, args):
    options = resume_options(args)
    root = state_dir()
    try:
        # Not switcher.check_environment: switcher imports the service and its HTTP and TLS modules.
        manage = (options is not None and not any(os.environ.get(name) for name in ALTERNATE_PROFILE_ENV)
                  and os.isatty(0) and os.isatty(1) and os.tcgetpgrp(0) == os.getpgrp()
                  and (root / 'config.json').is_file())
        if manage:
            state = State(root)
            terminal = pick('terminal', configured_terminal(state), TERMINALS)()
    except (OSError, ValueError, SwitcherError):
        # An unreadable setting must not keep Claude from starting: it runs unmanaged.
        manage = False
    if not manage:
        os.execv(binary, [binary, *args])
    return run_session(binary, args, options, state, terminal, Path.home() / '.claude')


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], sys.argv[2:]))
