"""Restart existing, unmanaged Claude sessions after an account change on their own terminal pane,
and continue turns that sleep, a lost connection, an ended login or a login other than the session's own cut.

The helper types `/restart` only into an empty input box and leaves a draft alone: the turn the
user ends by sending it runs the hook again. Keep the receipt until Claude publishes its new
startedAt, then continue if the original limit stop is still the last real conversation event.
A turn an interruption cut gets RESUME_PROMPT once the Mac is fully awake, after an ended login
also once a login is stored again; the tries are counted from the transcript itself, so a turn that
ends normally starts the count again.
"""

import contextlib
from datetime import datetime
import functools
import itertools
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import time

# The built-in SHA-256 names state files like hashlib does without loading OpenSSL, which cost about
# 3 ms at every turn end (2026-12-01, Python 3.10 and 3.14).
try:
    from _sha2 import sha256  # Python 3.12+
except ImportError:
    from _sha256 import sha256  # Python 3.10, 3.11

from launch_options import relaunch_command
from prompt_hook import typing_into
from storage import LockBusy, SESSION_RECORDS, SwitcherError, read_json
from transcript_usage import project
from switchcore.terminal import TerminalUnavailable
# Each turn-end hook imports this module, so macos (ctypes) is imported where a helper uses it.

DEFAULT_TERMINAL = 'cmux'
# Logins other than the default subscription; 2.1.333 adds its gateway, AWS, Google Cloud and Mantle
# providers, federation and tokens passed as file descriptors. The CLAUDE_CODE_USE_ prefix alone would
# also take switches such as CLAUDE_CODE_USE_POWERSHELL_TOOL.
ALTERNATE_PROFILE_ENV = ('CLAUDE_CONFIG_DIR', 'CLAUDE_SECURESTORAGE_CONFIG_DIR',
                         'CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN',
                         'ANTHROPIC_PROFILE', 'ANTHROPIC_BASE_URL', 'CLAUDE_CODE_USE_BEDROCK',
                         'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY', 'CLAUDE_CODE_USE_GATEWAY',
                         'CLAUDE_CODE_USE_ANTHROPIC_AWS', 'CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD',
                         'CLAUDE_CODE_USE_MANTLE', 'ANTHROPIC_FEDERATION_RULE_ID',
                         'CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR', 'CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR',
                         'CLAUDE_CODE_OAUTH_REFRESH_TOKEN')
# What to check before going on, after a restart or an interruption.
CONTINUE_STEPS = (
    '먼저 마지막 요청, 실행 중인 프로세스와 남은 결과를 '
    '확인해줘. 완료된 작업은 반복하지 말고, 아직 실행 중이면 그 결과를 기다려줘. 중단되거나 실패한 '
    '작업은 이어갈 수 있는 지점부터 계속하고, 이어갈 수 없으면 그 작업만 처음부터 다시 실행해줘. '
    '이미 반영됐을 수 있는 작업은 실제 반영 여부부터 확인하고, 사용자 승인이나 답변이 필요하면 다시 물어봐. '
    '직전 프롬프트가 부족하거나 이상하면 질문하고 이어서 해.'
)
CONTINUE_PROMPT = '계정 전환 전에 하던 작업을 이어서 해줘. ' + CONTINUE_STEPS
RESUME_PROMPT = '잠자기, 연결 끊김이나 로그인 만료로 응답이 중간에 끊겼어. 하던 작업을 이어서 해줘. ' + CONTINUE_STEPS
# API errors that cut a turn without anyone deciding to stop (transcripts of 2026-11-10~24:
# computer_slept 10, no_response 4, connection_failed 3, stream_idle_timeout 2). A usage limit
# waits for the account switch and model_requires_usage_credits needs the user.
INTERRUPTIONS = frozenset({'computer_slept', 'connection_failed', 'no_response', 'request_timeout',
                           'stream_idle_timeout'})
# Claude Code 2.1.333 gives a timeout the connection layer reports no apiError, only this text
# (`Vqt`); earlier versions wrote every timeout so (2026-11-10 2.1.322: continued by hand 10 hours later).
REQUEST_TIMED_OUT = 'Request timed out'
# Claude Code 2.1.332 empties the stored login when its refresh token is rejected and ends the turn
# with this error (「Login expired · Please run /login」); a resend works once any session signs in
# again (2026-11-30 20:28: three sessions stopped; 2026-12-01 10:21: a resend was answered).
LOGIN_ENDED = 'authentication_failed'
# Claude Code 2.1.333 ends a turn whose refreshed login the Keychain refused to store (「can't save
# to the Keychain. If locked, run `security unlock-keychain`」); a resend works once it can store.
LOGIN_UNSAVED = 'oauth_refresh_store_refused'
# Its StopFailure gives only error invalid_request, as for a request that fails again, and one of two
# texts that both hold this (「Could not refresh your login: can't save to the Keychain · …」).
LOGIN_UNSAVED_TEXT = "can't save to the Keychain"
# Claude Code 2.1.337~2.1.341 keeps a session with the account it started on (the transcript's `session-owner`
# record). While the stored login is another account it sends nothing and ends the turn with this apiError and a
# text that starts with OWNER_TEXT (StopFailure error invalid_request); the same apiError also ends turns that
# need the user, such as an unreadable Keychain. The session then asks which account to go on with, under the
# title OWNER_TEXT, its registration waiting on a dialog: 2026-12-10 10:00, a session that answered a question it
# had asked before the 03:02 switch stopped so, and its process `/restart` started asked at once.
OWNER_REFUSED = 'stored_login_refused'
OWNER_TEXT = 'This session belongs to another account'
OPEN_DIALOG = 'dialog open'
# The user's rule (2026-12-10): take only this choice, after which Claude Code asks no more for the same move of
# accounts. The account names follow 「… for」 and a narrow pane wraps the line before them, so the choice is found
# by this start. 2.1.341 then asks once more whether the conversation may go to that account, focused on 「Go Back」:
# its 「Continue」, the whole choice and not one that only starts so, is part of the same rule.
DONT_ASK_AGAIN = "Continue, and don't ask again"
OWNER_CONFIRM_TEXT = 'Continuing this conversation in a new account'
# The questions a helper answers: (title, pattern matching the start of the one choice it takes, the question's name
# in an outcome when the choice is missing, the starts of all its choices). Claude Code asks the last one at a usage
# limit (`rate_limit_options_menu`; seen in 2.1.325 on 2026-11-16 and 2.1.341 on 2026-12-10), 2.1.341 with its
# registration waiting on a dialog; the user's rule (2026-12-10): take only 「Stop and wait for limit to reset」, never
# usage credits, an upgrade or 「Wait here, then continue automatically」 (README의 한도 선택창 문단). A narrow pane
# wraps a choice onto lines under it, so each choice is found by its start.
OWNER_QUESTIONS = ((OWNER_TEXT, re.compile(re.escape(DONT_ASK_AGAIN)), 'session_owner',
                    ('Exit Claude Code', 'Change login', 'Copy to ', DONT_ASK_AGAIN)),
                   (OWNER_CONFIRM_TEXT, re.compile('Continue$'), 'session_owner', ('Continue', 'Go Back')))
# 「Stop and wait for limit to reset」 is found by its first words, which a narrow pane keeps on its first line.
LIMIT_QUESTION = ('What do you want to do?', re.compile('Stop and wait'), 'limit_options',
                  ('Stop and wait', 'Wait here', 'Switch to usage credits', 'Upgrade your plan'))
RESUME_QUESTION = ('Resuming the full session', re.compile('Resume full session'), 'resume_choice',
                   ('Resume from summary', 'Resume full session', "Don't ask again"))
QUESTIONS = (*OWNER_QUESTIONS, LIMIT_QUESTION, RESUME_QUESTION)
# Claude Code 2.1.358은 다시 뜬 지 1.9초 뒤에 이어하기 선택창을 띄웠다(2026-12-27 16:36).
STARTUP_QUESTION_SECONDS = 5
# The focus mark and the number in front of a choice (「❯ 1. Stop and wait for limit to reset」).
CHOICE_MARKS = re.compile(r'(?:❯\s*)?(?:\d+\.\s+)?')
# The user's rule (2026-11-24): 30 seconds after an error, at most 3 tries at one stuck point and
# 10 in all until a turn ends normally.
RESUME_GAP_SECONDS = 30
RESUME_ATTEMPTS = 3
RESUME_TOTAL = 10
# A turn a lost connection cut gets its resume only once Claude's API host takes a connection: a resume typed
# offline fails the same way after Claude Code's own retries, and three such tries used the stuck point up while the
# host did not resolve (2026-12-17 19:34~19:59, ENOTFOUND), so the session stayed cut once the network came back.
API_ADDRESS = ('api.anthropic.com', 443)
REACH_SECONDS = 5
STOP_PROMPTS = {'resume': RESUME_PROMPT, 'continue': CONTINUE_PROMPT}
# The sweep's prompt counts of stopped sessions by transcript size and mtime.
STOP_COUNTS = 'stop_counts'
LIMIT_REJECTIONS = 'limit_rejections'
# State files kept per session under session_key(): the once-per-stop record and its lock, the stop a
# helper gave up on, and the background work reported at the turn end.
RECORD_DAYS = 7
STATE = 'session_refresh'
# Access tokens last 8 hours (2026-11-16: refreshed at 04:50 and 08:27, expiring at 12:50 and
# 16:27); after that every session reads the live login on its next request.
REFRESH_WINDOW_SECONDS = 8 * 3600
# Longer than the longest usage lookup interval (switchcore.policy.LONGEST_POLL_SECONDS).
SWITCH_TIMEOUT_SECONDS = 900
READY_TIMEOUT_SECONDS = 600
RESTART_TIMEOUT_SECONDS = 120
# How often the helper types a session's command into its shell after `/exit`: again when the shell holds
# the pane once more, Claude Code not having started from it.
RELAUNCH_TRIES = 3
WAIT_STEP_SECONDS = 3
# How long a single look or keystroke is tried again after a slow or refused ps or cmux call: the 16
# helpers of the 2026-11-30 12:21 switch finished within 24 seconds, and one that gave up on a slow
# read-screen left its session on the old account for 2.6 hours.
RETRY_SECONDS = 30
# The default Keychain that holds Claude's login (`security default-keychain`).
KEYCHAIN_FILE = Path.home() / 'Library/Keychains/login.keychain-db'
# How long a registered process ps confirmed is taken for the same process without asking ps again. A
# process that exits drops its registry file, so only one that crashed is found this much later.
CONFIRM_SECONDS = 600
# A session stopped at a limit ends no later turn to retry from (Claude Code waits for the reset
# itself), so past READY_TIMEOUT_SECONDS its helper goes on looking for the restart window, less often.
LIMIT_WAIT_STEP_SECONDS = 30
# How long background work of a session stopped at a limit may run on before the helper stops it: an
# emulator or a dev server never ends (2026-11-30), and the session does nothing more on the old
# account. The user chose 10 minutes over waiting for the work (2026-11-30).
TASK_GRACE_SECONDS = 600
# zsh's push-line (ESC q in its default emacs keymap) sets aside a command line the user started at
# the prompt and gives it back once the command typed after it ends, so a relaunch neither sends nor
# loses that draft (2026-12-01 cmux 0.64.22 test pane: draft set aside, command ran, draft restored).
# bash and sh have no such key, so only a session started from zsh is relaunched.
RELAUNCH_SHELL = 'zsh'
KEEP_SHELL_DRAFT = '\x1bq'
# A pmset that keeps giving no usable answer (its output changed, or it fails) must not hold a resume for the
# whole window: once no answer has lasted this much awake time since the Mac last woke, it counts as awake.
# A lid-closed maintenance wake lasts 2 to 45 seconds, so it still waits.
UNKNOWN_POWER_SECONDS = 60
# How long a helper checks a long wait itself before it leaves the wait to the watcher in a parked- record and
# ends (12-01 P-010: each waiting helper ran ps and lsof every 30 seconds for hours, 14 MB apiece). Its checks
# at 0, 3, 9, 21, 45 and 75 seconds outlast UNKNOWN_POWER_SECONDS, so a helper the watcher woke can count that
# minute itself.
PARK_SECONDS = 90
PARKED = 'parked-'


def shell_keys(command):
    """The keys that start command from zsh: push-line first, and a leading space so zsh's
    hist_ignore_space keeps the command, with its `--mcp-config` value, out of the history file."""
    return KEEP_SHELL_DRAFT + ' ' + command + '\r'
# What cmux's claude wrapper exports before it execs Claude (cmux 0.64.22 Resources/bin/cmux-claude-wrapper):
# the hooks it adds run "${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}", cmux keeps how the agent was launched, and
# CMUX_CLAUDE_PID is the wrapper's own pid, which exec makes Claude's.
CMUX_WRAPPER_VARIABLES = ('CMUX_AGENT_LAUNCH_ARGV_B64', 'CMUX_AGENT_LAUNCH_CWD',
                          'CMUX_AGENT_LAUNCH_EXECUTABLE', 'CMUX_AGENT_LAUNCH_KIND', 'CMUX_CLAUDE_HOOK_CMUX_BIN')
# sh exports its own pid, then execs the command in its place.
OWN_PID_AS_CMUX_CLAUDE_PID = ['/bin/sh', '-c', 'export CMUX_CLAUDE_PID=$$; exec "$0" "$@"']
# Claude Code 2.1.333 marks every usage-limit stop with this apiError and `error` rate_limit (also the
# StopFailure hook's `error`), also when its words are not 「You've hit your … limit」 (「You're out
# of usage credits」, 「Your org is out of usage」); the words stay a fallback for records without it.
LIMIT_REACHED = 'usage_limit_reached'
LIMIT_FAILURE = 'rate_limit'
LIMIT_ERROR = re.compile(r'hit your .*limit|usage limit reached', re.I)
# Claude Code 2.1.331 offers /restart only while its process holds freshly fetched feature flags
# (`tengu_fancy_wand`, `hasFreshFeatures`), and sessions stopped at a usage limit had lost them:
# 30 refusals in 3 sessions on 2026-11-26~27.
RESTART_REFUSED = 'Unknown command: /restart'
# Claude Code 2.1.332 refuses `/restart` while background work runs and asks on `/exit` whether to
# stop it, this choice selected (2026-11-30). 2.1.333 counts work ps cannot see (MCP tasks, workflows,
# teammates, remote agents) and also refuses while Remote Control is connected, a newer version is on
# hold or the session is not saved; its refusals are local command output in the transcript.
BACKGROUND_REFUSAL = "Can't restart while work is running in the background"
REMOTE_CONTROL_REFUSAL = "Can't restart while Remote Control is connected"
OTHER_REFUSALS = ("Can't restart", "Couldn't save this session", "/restart isn't available")
# Question lines are compared casefolded: the hint under every question was 「Enter to confirm · Esc to cancel」 in
# 2.1.332 and is 「enter to confirm · esc to cancel」 in 2.1.351, and the `/exit` question went unrecognized until the
# helper gave up (2026-12-18 03:52~03:54), leaving the session on the old account at its limit.
CONFIRM_HINT = 'enter to confirm'
STOP_TASKS_OPTION = '1. exit and stop tasks'  # the question's first choice, whichever it focuses
# The `/exit` question lists the work that would stop as 「<kind> · …」. 「Exit and stop tasks」 ends the scheduled
# tasks (/loop, cron) for good, while SIGTERM, also with the question open, ends the session and its background
# shells and leaves the scheduled tasks to `--resume` (2.1.358, measured 2026-12-28). It lists as many items as
# the terminal has rows (rows − 13), the rest as one 「… +N items」 line (`Xw`), and Esc declines it like 「Stay」
# (`declineValue: "stay"`).
WORK_LIST = 'the following will stop when you exit:'  # the line above the list
SCHEDULED_TASK = 'scheduled task'
FSMONITOR_DAEMON = 'fsmonitor--daemon'  # the git subcommand of git_fsmonitor()
QUESTION_LINES = 60
DECLINE_KEY = '\x1b'
# An `/exit` question nobody answered this long is closed: the session's scheduled tasks and messages wait behind it
# (2026-12-28 20:52: a report due at 22:00 did).
UNATTENDED_QUESTION_SECONDS = 120
# User entries Claude Code writes itself. Background task notifications keep arriving after a
# limit stop (2026-11-16 11:08~11:09), so they do not mean the user asked to go on.
GENERATED_PREFIXES = ('<command-', '<local-command', '<task-notification>')
# The note Claude Code writes when the user stops a turn with Esc, also 「… for tool use]」.
USER_STOP = '[Request interrupted by user'
# Local commands (/model, /mcp, /login) and their output, which Claude Code records as user entries
# without isMeta or a prompt source (2.1.272~2.1.333 transcripts); the model answers none of them. A slash
# command that prompts the model starts with 「<command-message>」 and comes from the human.
LOCAL_COMMAND_PREFIXES = ('<command-name>', '<local-command-')
# Dimmed hints Claude Code 2.1.331 puts in an empty prompt after an API error (`Tlo`); read-screen
# returns them as plain text (2026-11-24: 「❯ Resend your message to try again」 after
# connection_failed, the hint for every error in INTERRUPTIONS). 2.1.352 changed two of them (2026-12-18: 「❯ Send a
# message to try again」 after ENOTFOUND on screen, 「Once fixed, send a message」 in its strings in place of the
# 2.1.351 one), and sessions still on earlier versions keep the old ones. Compared casefolded by is_prompt_hint().
PROMPT_HINTS = ('resend your message to try again', 'once fixed, resend your message', 'run /rewind to go back',
                'send a message to try again', 'once fixed, send a message')
RULE_MIN_DASHES = 10
# What a terminal sends for the Backspace key; Claude Code 2.1.333 reads each such byte as one backspace.
BACKSPACE = '\x7f'
REDRAW = '\x0c'
RESTART_WAITS = ('ready', 'window', 'limit')
REDRAW_REASONS = ('input_status', 'limit_notice')
# How long the helper looks for Claude Code to draw the keys it typed: a screen read right after typing may
# still show the input box as it was.
DRAW_SECONDS = 3
DRAW_STEP_SECONDS = 0.1
# How long a helper keeps the pane's keys (restart-input-<pane>) after it pressed one on a question, for Claude Code to
# draw what the key did, before it leaves the question to the user: as long as it tries a failing cmux call again.
UNDRAWN_SECONDS = RETRY_SECONDS
# How long the helper waits after its input for the prompt hook (prompt_hook.py) to pass or block it: Claude Code runs
# the hook as it takes the Enter, and its run took about 40 ms (2026-12-07). A slash command that went through as a
# command never reaches the hook, so after one the whole wait passes.
HOOK_SECONDS = 1
STRING_BODY = re.compile(br'[^"\\]*(?:\\.[^"\\]*)*', re.S)


def record_switch(state, switched_at, generation=None):
    previous = state.load_record(STATE)
    latest = previous.get('generation', 0)
    if generation is None:
        generation = latest + 1
    if generation > latest:
        state.save(STATE, {'since': switched_at, 'generation': generation, 'notify_sessions': True})


def receipt_name(session_id, pane):
    return 'handoff-' + sha256(f'{session_id}/{pane}'.encode()).hexdigest()[:32]


def helper_lock(mode, session_id, pane):
    return ('restart-resume-' if mode == '--resume' else 'restart-') + \
        receipt_name(session_id, pane).removeprefix('handoff-')


def helper_running(state, mode, session_id, pane):
    """True while a helper of this mode holds the session or left its wait to the watcher."""
    lock = helper_lock(mode, session_id, pane)
    return (state.root / f'{PARKED}{lock}.json').exists() or state.lock_held(lock)


def session_key(session_id):
    """The part of a session's state file names that stands for it, whichever pane it is in."""
    return sha256(session_id.encode()).hexdigest()[:32]


def note_turn_end(state, session_id, payload, now, started_at):
    """Keep for the session's helpers how much background work Claude Code 2.1.333 reported at its turn
    end: the Stop hook's `background_tasks` also counts MCP tasks, workflows, teammates and remote
    agents, which ps and lsof cannot see. StopFailure reports none, so after it the count is unknown. A
    turn end that reports what the record of this process (its registration's startedAt, None when unknown)
    already holds writes nothing: a write loads tempfile and syncs twice, 8~11 ms of every turn-end hook
    (12-01 review 4). The record counts for the process as reported_tasks() reads it."""
    name = 'tasks-' + session_key(session_id)
    tasks = payload.get('background_tasks')
    count = len(tasks) if isinstance(tasks, list) else None
    record = state.load_record(name)
    current = (type(record.get('at')) in (int, float) and type(started_at) is int
               and record['at'] * 1000 >= started_at)
    if current and record.get('tasks') == count:
        return
    state.save(name, {'at': now, 'tasks': count})


def last_switch(state):
    since = state.load_record(STATE).get('since')
    return since if isinstance(since, (int, float)) else None


def switch_pending(state, now):
    """The latest switch time while sessions may still need a restart, else None."""
    since = last_switch(state)
    return since if since is not None and 0 <= now - since <= REFRESH_WINDOW_SECONDS else None


def is_rule(line):
    """A border of the input box. A named session shows its name inside the top border
    (`──── my-session repo 947 ─`, 2026-11-13)."""
    text = line.strip()
    return text.startswith('─') and text.endswith('─') and text.count('─') >= RULE_MIN_DASHES


def is_prompt_hint(text):
    """True when the input box text is one of PROMPT_HINTS, whatever its case."""
    return text.casefold() in PROMPT_HINTS


def input_ready(screen):
    """True when Claude's input box (❯ between two rules) is empty or shows only a hint."""
    lines = screen.splitlines()
    prompts = [i for i, line in enumerate(lines) if line.strip().startswith('❯')]
    if not prompts:
        return False
    i = prompts[-1]
    typed = lines[i].strip().removeprefix('❯').strip()
    if typed and not is_prompt_hint(typed) or not 0 < i < len(lines) - 1:
        return False
    if not (is_rule(lines[i - 1]) and is_rule(lines[i + 1])):
        return False
    footer = [line.strip() for line in lines[i + 2:] if line.strip()]
    # The current input box ends the screen with its mode line, below notices such as a usage-limit
    # wait in varying words (2026-11-23) and the workspace name. A dialog below the mode line means
    # the input border belongs to an older screen. The default mode shows no mode but 「? for
    # shortcuts」 (2.1.333). Status items after the mode come and go with Claude Code versions
    # (2.1.332: 「PR #947」, 「1 shell」); only 「esc to interrupt」 means the session is still answering.
    return not footer or bool(re.fullmatch(
        r'(?:(?:⏵⏵ |⏸ )?(?:auto mode on|manual mode on|accept edits on|plan mode on|bypass permissions on)'
        r'(?: \(shift\+tab to cycle\))?|\? for shortcuts)(?: · (?!esc to interrupt)[^·]+)*', footer[-1], re.I))


def input_text(screen):
    """The text in Claude's input box (❯ between two rules) with its lines joined, '' when it shows only a hint,
    or None when the screen shows no input box. Unlike input_ready() it also reads a box with the slash command
    menu below it."""
    lines = screen.splitlines()
    for i in range(len(lines) - 1, 0, -1):
        if not (lines[i].strip().startswith('❯') and is_rule(lines[i - 1])):
            continue
        end = next((j for j in range(i + 1, len(lines)) if is_rule(lines[j])), None)
        if end is not None:
            text = ''.join(line.strip() for line in lines[i:end]).removeprefix('❯').strip()
            return '' if is_prompt_hint(text) else text
    return None


def redraw_available(config_home):
    try:
        config = read_json(config_home / 'keybindings.json')
        for group in config['bindings']:
            for chord in group['bindings'].keys():
                for stroke in chord.lower().split():
                    if {'ctrl', 'l'} <= set(stroke.replace('control', 'ctrl').split('+')):
                        return False
    except FileNotFoundError:
        return True
    except (OSError, KeyError, TypeError, AttributeError, ValueError, SwitcherError):
        return False
    return True


def before_command(box, command, drawn):
    """What deleting command's keys leaves of the input box: the keys in front of the command when the box ends with
    it, or nothing when, not drawn whole yet, it holds only its start. None when neither."""
    if box is None:
        return None
    if box.endswith(command):
        return box.removesuffix(command)
    return '' if not drawn and command.startswith(box) else None


def question_lines(screen):
    """The screen's non-blank lines, stripped and casefolded for the question checks."""
    return [line.strip().casefold() for line in screen.splitlines() if line.strip()]


def ends_with_question(lines):
    """True when the last of question_lines() is the hint every Claude Code question ends with."""
    return bool(lines) and lines[-1].startswith(CONFIRM_HINT)


def asks_about_background_work(screen):
    """True while the `/exit` question about background work ends the screen with its 「Enter to confirm」
    hint, whichever choice it focuses: after a refused move to the background it focuses 「Stay」. Its title
    may be above the lines read, so its first choice tells it."""
    lines = question_lines(screen)
    return ends_with_question(lines) and any(line.endswith(STOP_TASKS_OPTION) for line in lines)


def lists_only_scheduled_tasks(screen):
    """True when everything the `/exit` question lists is a scheduled task. A list whose top is off the screen or
    that hides items may hold other work."""
    lines = question_lines(screen)
    if WORK_LIST not in lines:
        return False
    start = len(lines) - lines[::-1].index(WORK_LIST)
    listed = list(itertools.takewhile(lambda line: not line.endswith(STOP_TASKS_OPTION), lines[start:]))
    return bool(listed) and all(line.startswith(SCHEDULED_TASK) for line in listed)


def question(screen):
    """(question from QUESTIONS, focused choice, choice to take) of the question that ends the screen, counted among
    its choices, the last None when the question does not offer that choice; None while none shows. The title drawn
    last tells the question, and lines above it (a prompt the user sent, an earlier question) are not its choices. The
    one focus line under the title is one of its choices, each found by its start among the lines a narrow pane wrapped
    it onto: a copy of a question in the output above another dialog, whose own focus line is no choice, is not it
    (12-10 review)."""
    lines = [line.strip() for line in screen.splitlines() if line.strip()]
    hinted = ends_with_question([line.casefold() for line in lines])
    titles = [(i, kind) for i, line in enumerate(lines) for kind in QUESTIONS if line.startswith(kind[0])]
    if not titles:
        return None
    start, kind = titles[-1]
    body = lines[start + 1:-1] if hinted else lines[start + 1:]
    texts = [CHOICE_MARKS.sub('', line, count=1) for line in body]
    # Claude Code 2.1.358의 이어하기 선택창은 안내 줄 없이 선택지로 끝나기도 한다.
    if not hinted and not (kind is RESUME_QUESTION and texts and texts[-1].startswith(kind[3])):
        return None
    starts = [i for i, text in enumerate(texts) if text.startswith(kind[3])]
    focus = [i for i, line in enumerate(body) if line.startswith('❯')]
    if len(focus) != 1 or focus[0] not in starts:
        return None
    taken = next((n for n, i in enumerate(starts) if kind[1].match(texts[i])), None)
    return kind, starts.index(focus[0]), taken


def questions_at(site):
    """The questions the long wait at site answers. The usage-limit menu and the resume question stay with the user
    while a helper waits for a switch, a resume of a cut turn or a continue put off after the restart: none of them
    changes the account that hit the limit, and the restart helper of the switch under way, or of the next one, takes
    them. A session managed_session.py runs gets no restart helper; its handoff takes QUESTIONS after the switch
    instead."""
    return OWNER_QUESTIONS if site in ('switch', 'resume', 'deferred') else QUESTIONS


def message_text(entry):
    message = entry.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ''.join(block['text'] for block in content if isinstance(block, dict)
                       and block.get('type') == 'text' and isinstance(block.get('text'), str))
    return ''


def is_generated(entry):
    origin = entry.get('origin')
    system = (entry.get('promptSource') == 'system' or
              isinstance(origin, dict) and origin.get('kind') == 'task-notification')
    return bool(entry.get('isMeta') or system and message_text(entry).lstrip().startswith(GENERATED_PREFIXES))


def latest_message(projects_dir, session_id):
    """Newest real conversation entry; skip local commands and task notifications."""
    paths, vanished = [], False
    for path in Path(projects_dir).glob(f'*/{session_id}.jsonl'):
        try:
            paths.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            vanished = True
    for _, path in sorted(paths, reverse=True):
        try:
            entry = last_entry(path)
        except FileNotFoundError:
            vanished = True
            continue
        if entry is not None:
            return entry
    if vanished:
        raise SessionUnavailable('Session transcript is being replaced')
    return None


def last_entry(path):
    """The newest entry of the conversation. A compaction summary and a local command the user ran after the
    turn (2026-11-19~21: /login and /rate-limit-options after a limit stop) say nothing of how it ended."""
    for line in transcript_lines(path):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or is_transcript_only(entry) or is_local_command(entry):
            continue
        if (entry.get('type') == 'assistant' or entry.get('type') == 'user' and not is_generated(entry)
                or limit_notice(entry)):
            return entry
    return None


def unfinished_entry(path):
    """The newest entry of a turn that ended without an answer: an interruption, a tool call or a
    request. A turn the user stopped ended on purpose. The summary compaction writes into an idle
    session is no request, nor is a local command the user ran after a turn, so the entry before them
    decides (2026-11-28~30: 8 of 9 continued sessions had ended their turn before a summary)."""
    for line in transcript_lines(path):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or is_transcript_only(entry) or is_local_command(entry):
            continue
        if entry.get('type') == 'user' and not is_generated(entry):
            return None if message_text(entry).startswith(USER_STOP) else entry
        if entry.get('type') == 'assistant':
            cut = is_interruption(entry) or (entry.get('message') or {}).get('stop_reason') == 'tool_use'
            return entry if cut else None
        if limit_notice(entry):
            return None
    return None


def is_transcript_only(entry):
    """The summary Claude Code writes when it compacts the conversation: shown in the transcript, it is no
    message of the conversation."""
    return bool(entry.get('isCompactSummary') or entry.get('isVisibleInTranscriptOnly'))


def is_local_command(entry):
    origin = entry.get('origin')
    return (entry.get('type') == 'user' and not (isinstance(origin, dict) and origin.get('kind') == 'human')
            and message_text(entry).lstrip().startswith(LOCAL_COMMAND_PREFIXES))


def limit_notice(entry):
    """Claude Code 2.1.330 records a limit stop after a wrap-up answer only as a system note
    (2026-11-23: 「Usage limit reached · continuing automatically at 3pm · esc to cancel」)."""
    content = entry.get('content')
    return (entry.get('type') == 'system' and entry.get('subtype') == 'informational'
            and isinstance(content, str) and bool(LIMIT_ERROR.search(content)))


def entry_time(entry):
    """When Claude Code wrote a transcript entry, in seconds (「2026-11-30T05:17:22.328Z」)."""
    return datetime.fromisoformat(entry['timestamp'].replace('Z', '+00:00')).timestamp()


def completed(entry):
    return bool(entry and entry['type'] == 'assistant' and not entry.get('isApiErrorMessage')
                and (entry.get('message') or {}).get('stop_reason') in ('end_turn', 'stop_sequence'))


def last_message(projects_dir, session_id, transcript=None):
    if transcript is not None:
        return last_entry(transcript)
    return latest_message(projects_dir, session_id)


def ended_with_limit_error(projects_dir, session_id, transcript=None):
    return is_limit_error(last_message(projects_dir, session_id, transcript))


def is_api_error(entry):
    return bool(entry and entry['type'] == 'assistant' and entry.get('isApiErrorMessage'))


def is_interruption(entry):
    """Sleep, a lost connection (Claude Code 2.1.330 `apiError`, 2026-11-23), a timeout, a login
    that ended or could not be saved, or a login other than the account the session started on cut the turn."""
    return is_api_error(entry) and (
        entry.get('apiError') in INTERRUPTIONS or waits_for_login(entry)
        or entry.get('apiError') == OWNER_REFUSED and message_text(entry).startswith(OWNER_TEXT)
        or not entry.get('apiError') and message_text(entry).startswith(REQUEST_TIMED_OUT))


def waits_for_login(entry):
    return entry.get('error') == LOGIN_ENDED or entry.get('apiError') == LOGIN_UNSAVED


def prompt_counts(path, prompt):
    """How often `prompt` was typed since the model last answered, and since a turn last ended
    normally."""
    attempts = total = 0
    answered = False
    for line in transcript_lines(path):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or 'type' not in entry or is_transcript_only(entry):
            continue
        if completed(entry):
            break
        if entry['type'] == 'assistant' and not entry.get('isApiErrorMessage'):
            answered = True
        elif entry['type'] == 'user' and not is_generated(entry) and message_text(entry).strip() == prompt:
            total += 1
            attempts += not answered
    return attempts, total


def restart_refusals(path):
    """The reasons of Claude Code's refusals of `/restart` since the model last answered, newest first."""
    refusals = []
    for line in transcript_lines(path):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get('type') == 'assistant':
            break
        content = entry.get('content') if entry.get('type') == 'system' else None
        reason = refusal_reason(content) if isinstance(content, str) else None
        if reason:
            refusals.append(reason)
    return refusals


def refusal_reason(content):
    """Why a system note refuses `/restart`, else None."""
    if content == RESTART_REFUSED:
        return 'unknown_command'
    text = content.removeprefix('<local-command-stdout>')
    if text.startswith(BACKGROUND_REFUSAL):
        return 'background_work'
    if text.startswith(REMOTE_CONTROL_REFUSAL):
        return 'remote_control'
    return 'other' if text.startswith(OTHER_REFUSALS) else None


def is_limit_error(entry):
    if not entry:
        return False
    if limit_notice(entry):
        return True
    if not is_api_error(entry):
        return False
    if entry.get('apiError') == LIMIT_REACHED:
        return True
    content = (entry.get('message') or {}).get('content') or []
    text = ''.join(c.get('text', '') for c in content if isinstance(c, dict))
    return bool(LIMIT_ERROR.search(text))


def limit_rejection(entry):
    """The quota window a limit error names and when it resets, else None. Claude Code 2.1.333~2.1.358 copies
    them from the server's answer; the reset time also tells which account the refused request used."""
    limits = entry.get('quotaLimits') if is_api_error(entry) and entry.get('apiError') == LIMIT_REACHED else None
    if not isinstance(limits, dict) or type(limits.get('resetsAt')) not in (int, float):
        return None
    return {'window': limits.get('rateLimitType'), 'resets_at': limits['resetsAt'], 'at': entry_time(entry)}


def record_limit_rejections(state, found, now):
    """Keep the newest rejection of each window until it resets, and ask the service for a reading when one is
    new: the usage API may still report less than 100% for a window whose requests the server refuses."""
    saved = state.load_record(LIMIT_REJECTIONS).get('windows', [])
    newest = {}
    for rejection in sorted([*saved, *found], key=lambda item: item['at']):
        if rejection['resets_at'] > now:
            newest[rejection['window'], rejection['resets_at']] = rejection
    windows = list(newest.values())
    if windows == saved:
        return
    state.save(LIMIT_REJECTIONS, {'windows': windows})
    if any(rejection not in saved for rejection in windows):
        state.save('usage_request', {'requested_at': now})


def transcript_lines(path):
    """Locate record boundaries backwards without retaining the preceding transcript."""
    with path.open('rb') as stream:
        for start, end in transcript_ranges(stream):
            yield compact_record(stream, start, end)


def transcript_ranges(stream):
    end = offset = stream.seek(0, os.SEEK_END)
    while offset:
        size = min(offset, 32768)
        offset -= size
        stream.seek(offset)
        block = stream.read(size)
        cursor = len(block)
        while (boundary := block.rfind(b'\n', 0, cursor)) >= 0:
            start = offset + boundary + 1
            if end > start:
                yield start, end
            end = offset + boundary
            cursor = boundary
    if end:
        yield 0, end


def compact_record(stream, start, end):
    """Keep JSON structure and the prefix used to recognize synthetic user messages.

    Long string values contain tool output or message text. Stop retaining their
    bytes once their prefix is known, while continuing to honor escaped quotes.
    """
    stream.seek(start)
    if end - start <= 32768:
        return stream.read(end - start)
    # Only an API error record has the key; tokenizing every large record for it cost 1 s per MB.
    if contains(stream, start, end, (b'"isApiErrorMessage"',)):
        stream.seek(start)
        try:
            projected = project(stream, end - start, error_record=True)
            if projected.get('isApiErrorMessage') and projected.get('type') == 'assistant':
                return json.dumps(projected).encode()
        except (ValueError, UnicodeError):
            pass
    stream.seek(start)
    result = bytearray()
    inside = escaped = False
    literal = bytearray()
    truncated = False
    while stream.tell() < end:
        data = stream.read(min(32768, end - stream.tell()))
        if not data:
            break
        pos = 0
        while pos < len(data):
            if not inside:
                quote = data.find(b'"', pos)
                if quote < 0:
                    result.extend(data[pos:])
                    break
                result.extend(data[pos:quote + 1])
                inside, truncated = True, False
                literal.clear()
                pos = quote + 1
                continue
            if escaped:
                if len(literal) < 4096:
                    literal.extend(data[pos:pos + 1])
                else:
                    truncated = True
                pos += 1
                escaped = False
                continue
            # One C match skips the string body with its escapes up to the closing quote, the end of the
            # chunk, or a backslash that ends the chunk (a Python step per escape cost 22~42 ms per MB).
            stop = STRING_BODY.match(data, pos).end()
            room = 4096 - len(literal)
            literal.extend(data[pos:min(stop, pos + room)])
            truncated |= stop - pos > room
            if stop == len(data):
                break
            pos = stop + 1
            if data[stop] == 92:
                escaped = True
                if len(literal) < 4096:
                    literal.append(92)
                else:
                    truncated = True
            else:
                if truncated:
                    # Only ASCII prefixes identify generated commands. Re-encode
                    # the prefix so a cut through an escape/UTF-8 sequence is valid.
                    prefix = bytes(literal).split(b'\\', 1)[0].decode('utf-8', 'ignore')
                    result.extend(json.dumps(prefix)[1:-1].encode())
                else:
                    result.extend(literal)
                result.append(34)
                inside = False
    return result


def contains(stream, start, end, needles):
    """True when the bytes from start to end hold one of the markers, read 32 KB at a time."""
    stream.seek(start)
    carried = b''
    overlap = max(map(len, needles)) - 1
    while stream.tell() < end:
        data = stream.read(min(32768, end - stream.tell()))
        if not data:
            return False
        chunk = carried + data
        if any(needle in chunk for needle in needles):
            return True
        carried = chunk[-overlap:] if overlap else b''
    return False


def live_session(config_home, session_id, runner=subprocess.run, prior=None, ancestors=None, same_process=None):
    """This interactive session's registry entry while its pid still belongs to the same process.

    `ps -p` gets one pid: with all 15 registered pids it took 0.16 s of system time, with one
    under 0.01 s (2026-11-16)."""
    same_process = same_process or (lambda pid, started: process_start(pid, runner) == started)
    unreadable = False
    registry = Path(config_home) / 'sessions'
    pids = [prior['pid']] if prior else ancestors
    paths = (registry / f'{pid}.json' for pid in pids) if pids is not None else registry.glob('*.json')
    matches = []
    for path in paths:
        try:
            entry = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            unreadable = True
            continue
        if not isinstance(entry, dict):
            unreadable = True
            continue
        if (entry.get('sessionId') != session_id or entry.get('kind') != 'interactive'
                or not isinstance(entry.get('procStart'), str) or not entry['procStart']
                or type(entry.get('pid')) is not int or str(entry['pid']) != path.stem):
            continue
        if same_process(entry['pid'], entry.get('procStart')):
            if prior and prior.get('procStart', entry['procStart']) != entry['procStart']:
                continue
            if pids is not None and not unreadable:
                return entry
            matches.append(entry)
    if unreadable:
        raise SessionUnavailable("Session registry temporarily unreadable")
    if len(matches) > 1:
        raise SessionUnavailable('More than one process has this conversation open')
    return matches[0] if matches else None


def process_start(pid, runner):
    """A process's start time as Claude Code registers it (`ps -o lstart` in UTC), None once it exited."""
    result = runner(['/bin/ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True, timeout=5,
                    check=False, env={'LC_ALL': 'C', 'TZ': 'UTC'})
    if result.returncode:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            pass
        raise subprocess.CalledProcessError(result.returncode, '/bin/ps')
    return result.stdout.strip()


def stuck_sessions(config_home, state, terminal, runner=subprocess.run, *, switched_at=None):
    """(session id, terminal pane, pid, helper mode) of each live session a helper should handle and none
    holds: at a switch every interactive session started before it, else each one whose last turn stopped at a
    limit or an interruption that a helper can still continue, or whose handoff for the pending switch its
    helper left open: a restart it never recorded the end of (it failed or was killed), or a continue of the
    turn the restart cut that it put off. A turn end starts that helper; this finds
    a session that stayed stopped after its helper ended (2026-11-25: ai봇 stayed at its limit after the
    restart window passed in its sleep, and an idle session has no next turn). A session a helper holds is
    passed over before its cut turn is walked: the sweep walked it every minute only to drop it (12-01 P-014)."""
    from macos import process_environment
    config_home, now, found, registered = Path(config_home), time.time(), [], {}
    cache, counted, rejections = state.load_record(STOP_COUNTS) if switched_at is None else {}, {}, []
    switching = switch_pending(state, now) if switched_at is None else None
    for path in (config_home / 'sessions').glob('*.json'):
        try:
            entry = json.loads(path.read_text())
            session_id, pid = entry['sessionId'], entry['pid']
        except (OSError, ValueError, KeyError, TypeError):  # gone or being written
            continue
        if not isinstance(session_id, str) or type(pid) is not int:
            continue
        registered.setdefault(session_id, set()).add(pid)
        if entry.get('kind') != 'interactive' or path.stem != str(pid):
            continue
        try:
            if switched_at is None:
                transcript = session_transcript(config_home, entry)
                last = last_entry(transcript)
                rejection = limit_rejection(last)
                if rejection:
                    rejections.append(rejection)
                mode = stop_mode(state, session_id, last)
            else:
                # Only the start time tells which login a session holds: one without a transcript yet
                # (no message sent) holds the old one too.
                started = entry.get('startedAt')
                mode = '--helper' if type(started) in (int, float) and 0 < started < switched_at * 1000 else None
            if not (mode or switching):
                continue
            environment = process_environment(pid)
            if out_of_reach(environment):
                continue
            pane = terminal.pane_in(environment)
            receipt = state.load_record(receipt_name(session_id, pane)) if pane and not mode else {}
            if waits_for_restart(receipt, switching) or waits_to_continue(receipt, switching):
                # The handoff may be one the switch's dispatch took up: a switch helper waits through the
                # window and types only into the foreground, as that helper did.
                mode = '--switch-helper'
            # A session managed_session.py reopened hands itself over; a separate Claude started
            # from inside it only inherits the variables.
            managed = (environment.get('MAC_SETUP_MANAGED_CLAUDE_SESSION_ID') == session_id
                       or environment.get('MAC_SETUP_MANAGED_CLAUDE_PID') == str(pid))
            since = switching if managed and mode == '--resume' else None
            if managed and (mode != '--resume' or since and entry.get('startedAt', 0) < since * 1000):
                continue
            if pane and mode and helper_running(state, mode, session_id, pane):
                continue
            if pane and mode == '--resume':
                attempts, total = stop_counts(cache, counted, session_id, transcript, 'resume')
                mode = mode if attempts < RESUME_ATTEMPTS and total < RESUME_TOTAL else None
            elif pane and switched_at is None and switching is None:
                # Past the window a continue goes in once; after that only a new switch can help.
                mode = None if stop_counts(cache, counted, session_id, transcript, 'continue')[1] else mode
        except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
            continue
        if pane and mode:
            found.append((session_id, pane, pid, '--switch-helper' if switched_at else mode))
    if switched_at is not None:
        return found
    record_limit_rejections(state, rejections, now)
    if counted != cache:
        state.save(STOP_COUNTS, counted)
    prune_session_records(state, registered, now)
    return found + relaunches_due(state, registered, now, runner)


def out_of_reach(environment):
    """True for a session of another profile, or one inside tmux or screen, whose pane may show something else."""
    return bool(any(environment.get(key) for key in ALTERNATE_PROFILE_ENV)
                or environment.get('TMUX') or environment.get('STY'))


def close_unattended_exit_questions(config_home, state, terminal):
    """Close each `/exit` question about background work that nobody answered for UNATTENDED_QUESTION_SECONDS,
    which leaves the session and all its work running; returns the session ids. One whose helper is at work is
    left to that helper."""
    from macos import process_environment
    closed = []
    for path in (Path(config_home) / 'sessions').glob('*.json'):
        try:
            entry = json.loads(path.read_text())
            session_id, pid = entry['sessionId'], entry['pid']
            if (entry.get('kind') != 'interactive' or path.stem != str(pid) or entry.get('waitingFor') != OPEN_DIALOG
                    or time.time() - entry['statusUpdatedAt'] / 1000 < UNATTENDED_QUESTION_SECONDS):
                continue
            environment = process_environment(pid)
            pane = None if out_of_reach(environment) else terminal.pane_in(environment)
            if not pane or any(helper_running(state, mode, session_id, pane) for mode in ('--helper', '--resume')):
                continue
            if asks_about_background_work(terminal.read_screen(pane, QUESTION_LINES)):
                terminal.type_keys(pane, DECLINE_KEY)
                closed.append(session_id)
        except (OSError, KeyError, ValueError, TypeError, TerminalUnavailable, subprocess.SubprocessError):
            continue  # gone, being written or its pane out of reach: the next sweep looks again
    return closed


def prune_session_records(state, registered, now):
    """Remove the records of a session no longer registered once they stayed untouched for RECORD_DAYS,
    as storage.prune_handoffs does for receipts; nothing removed them (2026-12-01: 11 continue pairs)."""
    active = {session_key(session_id) for session_id in registered}
    for path in state.root.glob('*.json'):
        prefix = next((item for item in SESSION_RECORDS if path.name.startswith(item)), None)
        if prefix is None:
            continue
        try:
            if path.stem.removeprefix(prefix) in active or now - path.stat().st_mtime < RECORD_DAYS * 86400:
                continue
            if prefix == 'plugin-reload-' and session_key(state.load_record(path.stem).get('session_id', '')) in active:
                continue
            with state.lock(path.stem):
                if now - path.stat().st_mtime < RECORD_DAYS * 86400:
                    continue
                path.unlink()
                if prefix != 'background-':
                    path.with_suffix('.lock').unlink()
        except (OSError, LockBusy):
            continue


def session_transcript(config_home, entry):
    """The session's transcript: first in the project folder Claude Code names after its directory, else
    the newest one of the session in any project folder (51 on 2026-12-01)."""
    projects = Path(config_home) / 'projects'
    if isinstance(entry.get('cwd'), str):
        path = project_folder(projects, entry['cwd']) / f"{entry['sessionId']}.jsonl"
        if path.is_file():
            return path
    return max(projects.glob(f"*/{entry['sessionId']}.jsonl"), key=lambda item: item.stat().st_mtime_ns)


def project_folder(projects_dir, cwd):
    """The folder Claude Code keeps a directory's transcripts in: every character but letters and digits
    becomes a dash (/Users/me/repo → -Users-me-repo)."""
    return Path(projects_dir) / re.sub(r'[^A-Za-z0-9]', '-', cwd)


def stop_mode(state, session_id, last):
    """The helper for a turn an interruption cut (--resume) or a limit stop (--helper), unless a helper
    already waited on this very stop in vain and no switch came since."""
    if is_interruption(last):
        mode = '--resume'
    elif is_limit_error(last):
        mode = '--helper'
    else:
        return None
    gave_up = state.load_record('stop-' + session_key(session_id))
    if gave_up and gave_up['entry'] == last.get('uuid') and gave_up['since'] == last_switch(state):
        return None
    return mode


def waits_for_restart(receipt, since):
    """True for the receipt of a session whose helper took up its restart for the switch at since and has not
    recorded how it ended."""
    return receipt.get('phase') == 'waiting' and receipt.get('since') == since


def waits_to_continue(receipt, since):
    """True for the receipt of a session restarted for the switch at since whose helper put off the continue
    of the turn the restart cut."""
    return (receipt.get('phase') == 'restarted_continuation_deferred' and bool(receipt.get('unfinished'))
            and receipt.get('since') == since)


def stop_counts(cache, counted, session_id, transcript, prompt):
    """prompt_counts() of the resume or continue prompt, reused while the transcript keeps its size and
    mtime: the sweep walked a stuck session's cut turn every minute (one of 11.2 MB took 113 ms)."""
    info = transcript.stat()
    key = f'{session_id}/{prompt}'
    stamp = [info.st_ino, info.st_size, info.st_mtime_ns]
    hit = cache.get(key)
    if (not isinstance(hit, list) or len(hit) != 5 or hit[:3] != stamp
            or not all(type(value) is int and value >= 0 for value in hit[3:])):
        hit = [*stamp, *prompt_counts(transcript, STOP_PROMPTS[prompt])]
    counted[key] = hit
    return counted[key][3:]


def relaunches_due(state, registered, now, runner):
    """(session id, pane, shell pid, '--helper') of each session a helper exited and could not start
    again, while its shell holds the pane. While the process `/exit` went to still registers the session,
    the record waits for it to end (a sweep between the record and `/exit` dropped it, and the session
    stayed closed: 12-01 review 1). A record is dropped once another process registers the session, once
    the exited process outlives RESTART_TIMEOUT_SECONDS (the exit did not end it), or after
    REFRESH_WINDOW_SECONDS: a session the user exits later must stay closed."""
    found = []
    for path in state.root.glob('relaunch-*.json'):
        record = state.load_record(path.stem)
        sid, pid = record.get('session_id'), record.get('pid')
        pids = registered.get(sid, set()) if isinstance(sid, str) else set()
        exiting = type(pid) is int and pid in pids
        age = now - record['at'] if type(record.get('at')) in (int, float) else -1
        if any(other != pid for other in pids) or not 0 <= age <= (RESTART_TIMEOUT_SECONDS if exiting else REFRESH_WINDOW_SECONDS):
            path.unlink(missing_ok=True)
        elif (not exiting and isinstance(sid, str) and type(record.get('shell')) is int
              and isinstance(record.get('pane'), str)):
            try:
                if '+' in process_state(record['shell'], runner)[0]:
                    found.append((record['session_id'], record['pane'], record['shell'], '--helper'))
            except (OSError, subprocess.SubprocessError):
                continue
    return found


def with_cmux_wrapper(command, environment):
    """command run with what cmux's claude wrapper gave the session's process, which a command typed into
    the shell would lose (12-01 review 9); CMUX_CLAUDE_PID becomes the new process's own pid, as the wrapper
    sets it by exec."""
    given = [f'{name}={environment[name]}' for name in CMUX_WRAPPER_VARIABLES if name in environment]
    own_pid = OWN_PID_AS_CMUX_CLAUDE_PID if 'CMUX_CLAUDE_PID' in environment else []
    if not (given or own_pid):
        return command
    return shlex.join(['/usr/bin/env', *given, *own_pid]) + ' ' + command


def parent_shell(pid, runner):
    """The zsh a session runs from, else None."""
    result = runner(['/bin/ps', '-o', 'ppid=', '-p', str(pid)], capture_output=True, text=True,
                    timeout=5, check=False)
    parent = result.stdout.strip()
    if result.returncode or not parent.isdecimal() or process_state(int(parent), runner)[1] != RELAUNCH_SHELL:
        return None
    return int(parent)


def process_state(pid, runner):
    """(ps state, program name) of a process; ('', '') once it exited."""
    result = runner(['/bin/ps', '-o', 'stat=,comm=', '-p', str(pid)], capture_output=True, text=True,
                    timeout=5, check=False)
    if result.returncode:
        return '', ''
    state, _, command = result.stdout.strip().partition(' ')
    # A login shell's name starts with -.
    return state, Path(command.strip().lstrip('-')).name


def hook_ancestors():
    result = subprocess.run(['/bin/ps', '-ax', '-o', 'pid=,ppid='], capture_output=True,
                            text=True, timeout=3, check=True)
    parents = {}
    for line in result.stdout.splitlines():
        pair = line.split()
        if len(pair) == 2 and all(value.isdecimal() for value in pair):
            parents[int(pair[0])] = int(pair[1])
    chain = []
    pid = os.getppid()
    while pid > 1 and pid not in chain:
        chain.append(pid)
        pid = parents.get(pid, 0)
    return chain


def process_children(runner):
    result = runner(['/bin/ps', '-ax', '-o', 'pid=,ppid=,comm='], capture_output=True,
                    text=True, timeout=5, check=False)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, '/bin/ps')
    children = {}
    for line in result.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append((int(parts[0]), parts[2].rpartition('/')[2]))
    return children


def background_work(session, children, projects_dir, now, *, check_completion=False):
    """Treat children without stdio streams on fds 0 and 1, and running subagents, as active work."""
    from macos import has_stream_stdio
    stack = [session['pid']]
    while stack:
        for child, name in children.get(stack.pop(), []):
            # ps shows a child that exited but was never reaped as <defunct>: `/restart` execs in
            # place, and a child of the image before it stayed so for a day (2026-11-27).
            if name == '<defunct>':
                continue
            if name == 'caffeinate':
                stack.append(child)
                continue
            # Claude Code runs Bash and Monitor tasks in a shell that holds the task output file on fd 1, which a
            # command the shell execs keeps, and talks over sockets on fds 0 and 1 to the MCP servers and hooks it
            # starts, whose own children are not tasks (2.1.333: Bash and Monitor 2026-11-23; Bash, `uv run …`
            # servers and a hook 2026-12-02).
            if not has_stream_stdio(child) and not git_fsmonitor(child):
                return True
    # Agents run inside the Claude process, so one last written before this process started died
    # with an earlier process (2026-11-23: 22c0f27e kept agents killed on 11-13).
    started = session.get('startedAt', 0) / 1000
    return any(path.stat().st_mtime >= started and not finished_agent(path)
               for path in subagent_transcripts(projects_dir, session))


def git_fsmonitor(pid):
    """True for the shell running `git … fsmonitor--daemon run` that Claude Code keeps under itself for as long as
    the session runs, with fd 1 on /dev/null like no task holds it: no task, and counted as one it held sessions back
    from every restart (2026-12-18: two sessions not_ready for the whole 8 hours after the 00:57 switch). A child
    whose arguments cannot be read stays work."""
    from macos import process_arguments
    try:
        return FSMONITOR_DAEMON in process_arguments(pid)
    except OSError:
        return False


def api_reachable():
    """True once a TCP connection to API_ADDRESS opens; it sends nothing and closes at once."""
    try:
        socket.create_connection(API_ADDRESS, timeout=REACH_SECONDS).close()
    except OSError:
        return False
    return True


def subagent_transcripts(projects_dir, session):
    """The transcripts of the session's subagents: beside its transcript in the project folder of its
    directory, else in any project folder."""
    if isinstance(session.get('cwd'), str):
        folder = project_folder(projects_dir, session['cwd'])
        if (folder / f"{session['sessionId']}.jsonl").is_file():
            return (folder / session['sessionId'] / 'subagents').glob('*.jsonl')
    return Path(projects_dir).glob(f"*/{session['sessionId']}/subagents/*.jsonl")


def finished_agent(path):
    """Claude Code marks an agent that ended, failed or was stopped `finished` in its meta file and
    drops the mark when SendMessage resumes it (2026-11-23: 1,016 of 1,036 agents of two weeks; the
    other 20 were 7 resumed after a completion notice and 13 cut off with their process)."""
    meta = path.with_suffix('.meta.json')
    try:
        info = meta.stat()
        return marked_finished(meta, info.st_ino, info.st_mtime_ns)
    except (FileNotFoundError, ValueError):
        return False


@functools.lru_cache(maxsize=4096)
def marked_finished(meta, inode, mtime_ns):
    """The meta file's `finished` mark; mtime_ns keys the cache, so a waiting helper reads a meta file
    again only after Claude Code rewrote it."""
    data = json.loads(meta.read_text())
    return isinstance(data, dict) and data.get('finished') is True


class SessionUnavailable(OSError):
    pass


# Failures a later look may not have: a slow or failed ps, a registry or transcript being rewritten,
# and a terminal that could not read the pane or refused to type into it.
TRANSIENT = (subprocess.TimeoutExpired, subprocess.CalledProcessError, SessionUnavailable, TerminalUnavailable)


class SessionEnded(Exception):
    """Nothing is left to do for the session; the reason tells why: its process is 'gone', no process
    registers it ('unregistered'), or the user went on from its limit stop ('user_continued')."""


class ChoiceMissing(Exception):
    """Claude Code asks a question from QUESTIONS that lacks the one choice the user's rules let a helper take, or does
    not draw a key of the helper on it in time (answered_question()); every other choice is the user's. Its message is
    the question's name for the outcome, with 「:focus_unmoved」 or 「:enter_undrawn」 for the latter."""


class WindowPassed(Exception):
    """REFRESH_WINDOW_SECONDS passed since the switch: the session's own token has expired."""


class Parked(Exception):
    """The helper leaves its long wait to the watcher: the wait at site with site_args, until deadline
    (monotonic)."""

    def __init__(self, site, site_args, deadline):
        super().__init__(site)
        self.site, self.site_args, self.deadline = site, site_args, deadline


class SelfRestart:
    """Restart one terminal's session after an account switch and continue a limit stop."""

    def __init__(self, state, config_home, session_id, pane, terminal, runner=subprocess.run,
                 sleep=time.sleep, clock=time.time, monotonic=None):
        self.state, self.config_home = state, Path(config_home)
        self.session_id, self.pane, self.terminal = session_id, pane, terminal
        self.runner, self.sleep, self.clock = runner, sleep, clock
        self.projects = self.config_home / 'projects'
        self.monotonic = monotonic or (time.monotonic if clock is time.time else clock)
        self.transcript = None
        self.keychain = None
        self.last_session = None
        self.registry_hint = None
        self.ancestors = None
        self.first_lookup = self.monotonic()
        self.unknown_power = None  # (awake time of the first unknown answer since the last wake, last wall, last awake)
        self.last_resumed = None
        self.last_failure = None
        self.wait_reason = None
        self.redraw_checked = None
        self.confirmed = {}
        self.no_login_seen = None
        self.receipt = receipt_name(session_id, pane)
        self.relaunching = 'relaunch-' + self.receipt.removeprefix('handoff-')
        # The process table background_work() reads; the watcher gives all its waits one snapshot a round.
        self.children = functools.partial(process_children, runner)
        self.cut_read = {}  # the cut turn's last entry and resume counts, by transcript stamp
        self.can_park = lambda waited: False  # whether a long wait that went on here so many seconds raises Parked
        self.parked = None  # the parked wait this helper takes up
        # Type only while the session's process holds its terminal's foreground: a switch helper, which the watcher
        # starts for a session that did not end a turn, and a plugin reload.
        self.require_foreground = False

    def session(self):
        session = live_session(self.config_home, self.session_id, self.runner,
                               self.last_session or self.registry_hint, self.ancestors, self.same_process)
        if session is None and self.last_session is None and self.ancestors is not None:
            session = self.session_in_pane()
        if session:
            self.last_session = session
        else:
            if self.last_session is None:
                if self.ancestors is not None and self.monotonic() - self.first_lookup < 15:
                    raise SessionUnavailable('Waiting for the source process registration')
                raise SessionEnded('unregistered')
            if process_start(self.last_session['pid'], self.runner) != self.last_session['procStart']:
                raise SessionEnded('gone')
        return session

    def session_in_pane(self):
        """The conversation's one live registration while its process runs in this pane, though the hook's
        process chain missed it (2026-11-26~27: 55 helpers of one session ended 21 seconds after its turn
        ends)."""
        from macos import process_environment
        session = live_session(self.config_home, self.session_id, self.runner)
        if session and self.terminal.pane_in(process_environment(session['pid'])) == self.pane:
            return session
        return None

    def same_process(self, pid, proc_start):
        """True while pid is the process that registered with proc_start. While the registry keeps the
        pair, ps confirms it once per CONFIRM_SECONDS (a waiting helper asked every 30 seconds, 3.5 ms
        each, twice in some polls)."""
        now = self.monotonic()
        if now - self.confirmed.get((pid, proc_start), now - CONFIRM_SECONDS) < CONFIRM_SECONDS:
            return True
        same = process_start(pid, self.runner) == proc_start
        if same:
            self.confirmed[(pid, proc_start)] = now
        return same

    def limited(self, *, retry_replacement=True):
        def check():
            if self.transcript is not None and not self.transcript.is_file():
                self.transcript = None
                if retry_replacement:
                    raise SessionUnavailable('Session transcript is being replaced')
            return (ended_with_limit_error(self.projects, self.session_id, self.transcript),)

        try:
            return check()[0]
        except (FileNotFoundError, SessionUnavailable):
            self.transcript = None
            if not retry_replacement:
                raise SessionUnavailable('Session transcript is being replaced') from None
            # A replacement may not have been published yet. Retry until evidence returns
            # or the short replacement window closes, without treating a draft as a limit.
            def replacement():
                entry = latest_message(self.projects, self.session_id)
                return (is_limit_error(entry),) if entry is not None else None

            result = self.wait(replacement, 10)
            return bool(result and result[0])

    def interrupted(self):
        return is_interruption(last_message(self.projects, self.session_id, self.transcript))

    def pending(self):
        """This pane's receipt while it waits for the latest switch. A helper that dies while waiting
        leaves its receipt behind, and its gone process ended every helper of the next switch
        (2026-11-30 15:00)."""
        since = switch_pending(self.state, self.clock())
        receipt = self.state.load_record(self.receipt) if since is not None else {}
        return receipt if waits_for_restart(receipt, since) else {}

    def needed(self):
        """True when the latest switch happened after this session's process started."""
        return self.predates(switch_pending(self.state, self.clock()))

    def predates(self, since):
        session = self.session() if since else None
        return bool(session and session.get('startedAt', 0) / 1000 < since)

    def run(self):
        """Wait for the switch and a quiet moment, restart, and continue after a limit stop. A wait to continue
        without a restart ends when a newer switch comes (None), and the helper starts over for that switch:
        holding the session, it made the switch's dispatch pass the session by."""
        try:
            while True:
                outcome = self._run()
                self.parked = None
                if outcome:
                    return outcome
        except SessionEnded as ended:
            return f'session_ended:{ended}'
        except ChoiceMissing as missing:
            # A receipt still waiting ends too, or the sweep would start a helper for it every minute.
            outcome, since = f'restart_refused:{missing}', switch_pending(self.state, self.clock())
            receipt = self.state.load_record(self.receipt)
            if waits_for_restart(receipt, since) or waits_to_continue(receipt, since):
                self.finish(receipt, outcome)
            return self.gave_up(outcome)

    def _run(self):
        relaunching = self.state.load_record(self.relaunching)
        if relaunching and self.retry(lambda: self.left(relaunching)):
            return self.start_recorded(relaunching)
        if relaunching and self.clock() - relaunching.get('at', 0) <= RESTART_TIMEOUT_SECONDS:
            return 'not_ready:exiting'  # the exit a helper typed may still be ending the process
        if relaunching:  # the exit did not end the session: restart it from the start
            self.drop_relaunch()
        if self.parked:
            return self.resume_parked()
        pending = self.pending()
        if pending:
            return self.confirm(pending)
        saved = self.state.load_record(self.receipt)
        # The refusal holds for the process that refused, not for one the user started since.
        if (str(saved.get('phase')).startswith('restart_refused') and saved.get('since') == last_switch(self.state)
                and self.predates(saved['since'])):
            return saved['phase']
        was_limited = self.limited()
        if (was_limited and switch_pending(self.state, self.clock()) is None
                and self.predates(last_switch(self.state))):
            return self.continue_limit_stop('continued_after_window', last_switch(self.state))
        if was_limited and self.started_after_stop():
            return self.continue_limit_stop('continued_after_restart', last_switch(self.state))
        if not was_limited and waits_to_continue(saved, switch_pending(self.state, self.clock())):
            return self.continue_deferred(saved)
        return self.await_switch(was_limited)

    def resume_parked(self):
        """Go on with the parked wait this helper took up, where the helper that parked it left it."""
        site, args = self.parked['site'], self.parked['args']
        if site == 'switch':
            return self.await_switch(args['was_limited'])
        if site in ('ready', 'window'):
            return self.confirm(args['pending'])
        if site == 'deferred':
            return self.continue_deferred(args['receipt'])
        if site == 'limit':
            return self.continue_limit_stop(args['outcome'], args['since'])
        raise ValueError(f'unreachable: parked wait {site}')

    def await_switch(self, was_limited):
        """Wait for a switch after this session's process started, then restart the session for it."""
        since = None
        if self.wait_or_park('switch', {'was_limited': was_limited},
                             REFRESH_WINDOW_SECONDS if was_limited else SWITCH_TIMEOUT_SECONDS):
            since = switch_pending(self.state, self.clock())
        if since is None:
            return self.gave_up('no_switch') if was_limited else 'no_switch'
        pending = {key: self.last_session[key] for key in ('pid', 'procStart', 'startedAt')}
        pending.update(phase='waiting', since=since, session_id=self.session_id)
        self.state.save(self.receipt, pending)
        return self.confirm(pending)

    def switch_awaited(self, was_limited):
        """True once a switch came after this session's process started; a limit stop the user went on from
        ends the wait."""
        if self.needed():
            return True
        if was_limited:
            self.session()
            if not self.limited():
                raise SessionEnded('user_continued')
        return False

    def confirm(self, pending):
        """Type `/restart` once the session is quiet with an empty input box, then continue a
        limit stop in the restarted session. A receipt whose process is gone was left by a helper that
        ended first; the session's process found now decides (2026-11-27 11:39: the process the user
        started again got session_ended on six turn ends)."""
        if self.retry(lambda: process_start(pending['pid'], self.runner)) == pending['procStart']:
            self.last_session = {key: pending[key] for key in ('pid', 'procStart', 'startedAt')}

        def restarted():
            current = self.session()
            return (current and current['startedAt'] > pending['startedAt']
                    and current['startedAt'] >= pending['since'] * 1000)

        if not self.retry(restarted):
            session = self.ready_before(pending)
            if not session:
                # 2026-11-25 02:46: subagents kept the session busy until the window passed in
                # a lid-closed wake, and the session stayed stopped at its limit until the user
                # came back.
                if self.limited():
                    return self.continue_limit_stop('continued_after_window', last_switch(self.state))
                return self.finish(pending, self.unready('not_ready'))
            refusals = self.refusals()
            unfinished = self.unfinished_id()
            if unfinished:
                pending['unfinished'] = unfinished
                self.state.save(self.receipt, pending)

            def answered():
                return restarted() or len(self.refusals()) > len(refusals)

            if not session.get('stop_tasks'):
                # The user may restart meanwhile or start a draft after the last look.
                if not self.type('/restart', only_if=lambda: not restarted()):
                    return self.finish(pending, self.unready('not_ready'))
                self.wait(answered, RESTART_TIMEOUT_SECONDS)
                outcome = None if self.retry(restarted) else self.refused(refusals)
                if outcome:
                    return self.finish(pending, outcome)
            if not self.retry(restarted):
                outcome = self.relaunch(pending, stop_tasks=bool(session.get('stop_tasks')))
                if outcome:
                    return self.finish(pending, outcome)
        return self.continue_restarted(pending)

    def continue_restarted(self, pending):
        """Answer what the restarted session asks at its start, then continue a limit stop or an unfinished turn."""
        def needs_continuation():
            return self.limited() or bool(pending.get('unfinished') and self.unfinished_id() == pending['unfinished'])

        if not needs_continuation():
            opened = self.wait(self.after_questions(self.opened, QUESTIONS), RESTART_TIMEOUT_SECONDS)
            outcome = 'restarted_dialog_open' if not opened and self.waits_on_dialog() else 'restarted'
        elif (self.wait(self.after_questions(lambda: self.opened() and self.ready(), QUESTIONS), RESTART_TIMEOUT_SECONDS)
              and self.type(CONTINUE_PROMPT, only_if=needs_continuation, once_for=pending.get('unfinished'))):
            outcome = 'restarted_and_continued'
        else:
            outcome = 'restarted_continuation_deferred'
        return self.finish(pending, outcome)

    def opened(self):
        session = self.session()
        return (bool(session) and self.clock() - session['startedAt'] / 1000 >= STARTUP_QUESTION_SECONDS
                and self.read_input() is not None)

    def continue_deferred(self, receipt):
        """Type the continue a helper put off after restarting the session for the pending switch, once the
        session is quiet with an empty input box, while the turn the restart cut is still the last one and no
        continue went in for it. None when a newer switch comes first: the restart for it continues the
        turn."""
        unfinished = receipt['unfinished']
        if self.state.load_record('continue-' + session_key(self.session_id)).get('entry') == unfinished:
            return self.finish(receipt, 'continuation_already_tried')
        result = self.wait_or_park('deferred', {'receipt': receipt}, REFRESH_WINDOW_SECONDS, LIMIT_WAIT_STEP_SECONDS)
        if result == 'switched':
            return None
        if isinstance(result, str):
            return self.finish(receipt, result)
        if result and self.type(CONTINUE_PROMPT, only_if=lambda: self.unfinished_id() == unfinished,
                                once_for=unfinished):
            return self.finish(receipt, 'continued_after_restart')
        if self.last_failure == 'input_blocked':
            return self.unready('continuation_deferred')  # the receipt still waits: the next sweep tries again
        return self.finish(receipt, self.unready('continuation_deferred'))

    def deferred_continue_due(self, receipt):
        """The session once ready for the continue put off after the restart for receipt's switch, or why that
        continue is no longer due: a newer switch, the switch's window passed, or the cut turn is no longer the
        last one."""
        since = switch_pending(self.state, self.clock())
        if since != receipt['since']:
            return 'switched' if since else 'continuation_deferred'
        return self.ready() if self.unfinished_id() == receipt['unfinished'] else 'continuation_superseded'

    def gave_up(self, outcome):
        """Keep the stop this helper waited on in vain, so the sweep starts no helper for it again until
        the transcript ends otherwise or a switch comes (a helper waits up to 8 hours and polls every 30
        seconds); return outcome."""
        try:
            entry = last_entry(self.transcript_path()) or {}
        except (SessionUnavailable, FileNotFoundError):
            return outcome
        if entry.get('uuid'):
            self.state.save('stop-' + session_key(self.session_id),
                            {'entry': entry['uuid'], 'since': last_switch(self.state), 'outcome': outcome})
        return outcome

    def finish(self, pending, outcome):
        """Record how the wait for this switch ended, so no later helper takes it for a wait still on, with
        the turn the restart cut for a continue the sweep tries again (waits_to_continue)."""
        self.state.save(self.receipt, {'phase': outcome, 'since': pending['since'],
                                       'session_id': self.session_id, 'unfinished': pending.get('unfinished')})
        return outcome

    def unfinished_id(self):
        try:
            entry = unfinished_entry(self.transcript_path())
        except (SessionUnavailable, FileNotFoundError):  # no transcript yet, or being replaced
            self.transcript = None
            return None
        return entry and entry.get('uuid')

    def refusals(self):
        """Why Claude Code refused `/restart` since the model last answered, newest first; nothing before
        the session has a transcript."""
        try:
            return restart_refusals(self.transcript_path())
        except SessionUnavailable:
            return []

    def refused(self, before):
        """The outcome for a `/restart` that did not restart the session within RESTART_TIMEOUT_SECONDS
        when another restart cannot help, else None to relaunch it: 2.1.331 forgot the command, or 2.1.333
        left no note at all. Work the helper could not see waits like other work; Remote Control or a
        version on hold are the user's."""
        refusals = self.refusals()
        reason = refusals[0] if len(refusals) > len(before) else 'unconfirmed'
        if reason == 'background_work':
            return 'not_ready:background_work'
        return None if reason in ('unknown_command', 'unconfirmed') else f'restart_refused:{reason}'

    def relaunch(self, pending, *, stop_tasks):
        """Exit the session and start it again from its shell with the command line of its process; None
        once the new process registers, else the outcome. When `/exit` asks about background
        work, SIGTERM ends the session if stop_tasks (a session stalled at a limit, the user's rule of
        2026-11-30) or if only scheduled tasks are listed, which come back with the session;
        otherwise the helper declines the question and the session stays. The command is recorded before `/exit`
        until the session runs again, so the next sweep starts it from its shell when this helper cannot
        (2026-11-29 22:06: cmux did not confirm a paste and the helper ended with an error)."""
        from macos import process_arguments, process_environment
        pid = self.last_session['pid']
        try:
            command = relaunch_command(process_arguments(pid), self.session_id)
        except OSError:  # the process ended meanwhile
            return 'restart_refused:not_relaunchable'
        try:
            environment = process_environment(pid)
        except OSError:  # the process ended meanwhile; the exit below finds out
            environment = {}
        shell = self.retry(lambda: parent_shell(pid, self.runner))
        if not (command and shell):
            return 'restart_refused:not_relaunchable'
        command = with_cmux_wrapper(command, environment)
        record = {'session_id': self.session_id, 'pane': self.pane, 'command': command, 'shell': shell,
                  'pid': pid, 'procStart': self.last_session['procStart'], 'startedAt': self.last_session['startedAt'],
                  'since': pending['since'], 'unfinished': pending.get('unfinished'), 'at': self.clock(), 'tries': 0}
        self.state.save(self.relaunching, record)
        if not self.type('/exit'):
            self.drop_relaunch()
            return self.unready('not_ready')
        terminated = False

        def exited():
            """True once the shell holds the pane and the process left, the outcome once the helper declined the
            question. A zsh without job control shows itself in front while Claude still exits."""
            nonlocal terminated
            if '+' in process_state(shell, self.runner)[0] and self.left(record):
                return True
            screen = self.terminal.read_screen(self.pane, QUESTION_LINES)
            if terminated or not asks_about_background_work(screen):
                return None
            if stop_tasks or lists_only_scheduled_tasks(screen):
                if not self.left(record):
                    self.runner(['/bin/kill', '-TERM', str(pid)], capture_output=True, timeout=5, check=True)
                    terminated = True
                return None
            self.terminal.type_keys(self.pane, DECLINE_KEY)
            return 'not_ready:background_work'

        result = self.wait(exited, RESTART_TIMEOUT_SECONDS)
        if result is True:
            return self.start_again(record)
        if result:  # the helper declined the question and the session stays
            self.drop_relaunch()
            return result
        if not self.retry(lambda: self.left(record)):
            # The session goes on in the process /exit went to: a later helper starts over, as before 12-01.
            self.drop_relaunch()
            return 'relaunch_failed:still_running'
        return 'relaunch_failed:not_exited'

    def left(self, record):
        """True once the process `/exit` went to is gone: its registration removed, or its pid now another
        process. A record from before 12-01 names none: then no live process may hold the session."""
        if record.get('pid') is None:
            return live_session(self.config_home, self.session_id, self.runner) is None
        try:
            entry = json.loads((self.config_home / 'sessions' / f"{record['pid']}.json").read_text())
        except FileNotFoundError:
            return True
        except ValueError:
            raise SessionUnavailable('Session registry temporarily unreadable') from None
        return (entry.get('sessionId') != self.session_id
                or process_start(record['pid'], self.runner) != record['procStart'])

    def start_again(self, exit_record):
        """Type the recorded command into the session's shell whenever the shell holds the pane and the process
        `/exit` went to is gone, at most RELAUNCH_TRIES times in all; None once another process registers the
        session, else the outcome. The exited process still registered is not the session started again
        (12-01 review 3)."""
        def started():
            session = live_session(self.config_home, self.session_id, self.runner)
            if session and (session['pid'], session['startedAt']) != (exit_record.get('pid'), exit_record.get('startedAt')):
                return session
            record = self.state.load_record(self.relaunching)
            if (record.get('tries', RELAUNCH_TRIES) < RELAUNCH_TRIES and '+' in process_state(record['shell'], self.runner)[0]
                    and self.left(record)):
                self.terminal.type_keys(self.pane, shell_keys(record['command']))
                self.state.save(self.relaunching, dict(record, tries=record['tries'] + 1))
            return None

        session = self.wait(started, RESTART_TIMEOUT_SECONDS * RELAUNCH_TRIES)
        if session is None and self.state.load_record(self.relaunching).get('tries', RELAUNCH_TRIES) < RELAUNCH_TRIES:
            return 'relaunch_failed:not_registered'  # the next sweep tries again while the shell waits
        self.drop_relaunch()
        if session is None:
            return 'relaunch_failed'
        self.last_session = session
        return None

    def start_recorded(self, record):
        """Start the session a helper exited and could not start again, then continue it."""
        outcome = self.start_again(record)
        if outcome:
            return outcome
        return self.continue_restarted({'since': record['since'], 'unfinished': record['unfinished']})

    def drop_relaunch(self):
        (self.state.root / f'{self.relaunching}.json').unlink(missing_ok=True)

    def resume(self):
        """Type RESUME_PROMPT into the empty input box of a turn an interruption cut,
        RESUME_GAP_SECONDS after the failure and once the Mac is fully awake (a lid-closed
        maintenance wake wrote the 2026-11-23 19:25 sleep error two seconds before sleeping again)."""
        try:
            return self._resume()
        except SessionEnded as ended:
            return f'session_ended:{ended}'
        except ChoiceMissing as missing:
            return self.gave_up(f'resume_skipped:{missing}')

    def _resume(self):
        # The hook starts this helper as the turn fails, before Claude Code writes the error
        # entry (2026-11-24 11:17: the transcript still ended with the prompt), so look later.
        if not self.resuming(('resume', {})):
            self.sleep(RESUME_GAP_SECONDS)
        # Waiting time counts only while the Mac is awake: time.monotonic stops in sleep
        # (2026-11-24: 95 hours behind the wall clock since the 11-18 boot).
        result = self.wait_or_park('resume', {}, REFRESH_WINDOW_SECONDS)
        if result is None:
            return self.gave_up(self.unready('resume_not_ready'))
        if isinstance(result, str):
            return result

        def still_cut():
            # The user may continue meanwhile or start a draft after the last look.
            return last_message(self.projects, self.session_id, self.transcript_path()) == result

        if self.type(RESUME_PROMPT, only_if=still_cut, once_for=result.get('uuid')):
            self.last_resumed = result
            return 'resumed'
        return 'resume_not_ready'

    def resume_due(self):
        """The entry of the cut turn once the resume can go in, the outcome once it never will, else None."""
        path = self.transcript_path()
        try:
            # A long cut turn is walked again only once the transcript grew or changed.
            info = path.stat()
            stamp = (path, info.st_size, info.st_mtime_ns)
            if self.cut_read.get('stamp') != stamp:
                self.cut_read = {'stamp': stamp, 'entry': last_entry(path)}
        except FileNotFoundError:
            self.transcript = None
            raise SessionUnavailable('Session transcript is being replaced') from None
        entry = self.cut_read['entry']
        if is_api_error(entry) and not is_interruption(entry):
            return f"resume_skipped:{entry.get('apiError') or entry.get('error')}"
        if not is_interruption(entry) or entry == self.last_resumed:
            return 'resume_superseded'
        if 'counts' not in self.cut_read:
            try:
                self.cut_read['counts'] = prompt_counts(path, RESUME_PROMPT)
            except FileNotFoundError:
                self.transcript = None
                raise SessionUnavailable('Session transcript is being replaced') from None
        attempts, total = self.cut_read['counts']
        if attempts >= RESUME_ATTEMPTS or total >= RESUME_TOTAL:
            return 'resume_gave_up'
        if waits_for_login(entry) and not (self.session() and self.login_stored()):
            return None
        # pmset only once the session waits with an empty prompt (a draft can stay for hours).
        return entry if self.answerable() and self.awake() and self.reaches_api(entry) else None

    @staticmethod
    def reaches_api(entry):
        """Whether the resume can reach Claude's API, asked only of a turn a lost connection cut (API_ADDRESS)."""
        return entry.get('apiError') != 'connection_failed' or api_reachable()

    def awake(self):
        """Whether the Mac is fully awake for a resume; an unknown pmset answer counts as asleep until it has
        lasted UNKNOWN_POWER_SECONDS of awake time since the Mac last woke."""
        from macos import system_awake
        state = system_awake(self.runner, unknown=None)
        if state is not None:
            self.unknown_power = None
            return state
        wall, awake = self.clock(), self.monotonic()
        first, last_wall, last_awake = self.unknown_power or (awake, wall, awake)
        # time.monotonic stops in sleep, so wall time running ahead of it means the Mac slept since the last look.
        if (wall - last_wall) - (awake - last_awake) > WAIT_STEP_SECONDS:
            first = awake
        self.unknown_power = (first, wall, awake)
        return awake - first >= UNKNOWN_POWER_SECONDS

    def transcript_path(self):
        """The hook's transcript, else the newest one of this session."""
        if self.transcript is not None and self.transcript.is_file():
            return self.transcript
        try:
            self.transcript = max(self.projects.glob(f'*/{self.session_id}.jsonl'),
                                  key=lambda path: path.stat().st_mtime_ns)
        except (ValueError, FileNotFoundError):  # none yet, or one vanished while comparing
            raise SessionUnavailable('Session transcript is being replaced') from None
        return self.transcript

    def login_stored(self):
        """True while Claude's stored login holds an access token. A locked Keychain counts as none:
        `security` would ask for its password. After a read finds none, the item is read again once the
        Keychain file changed (a login stores it there) or CONFIRM_SECONDS passed: a helper read the
        whole item every 3 to 30 seconds for up to 8 hours."""
        import getpass
        from macos import Keychain, KeychainError, NativeKeychain
        try:
            stamp = (KEYCHAIN_FILE.stat().st_mtime_ns, int(self.monotonic() // CONFIRM_SECONDS))
        except FileNotFoundError:  # another default Keychain: read every time
            stamp = None
        if stamp is not None and stamp == self.no_login_seen:
            return False
        try:
            if self.keychain is None:
                self.keychain = Keychain(False)
            login = NativeKeychain(self.keychain, getpass.getuser(), self.runner).read().get('claudeAiOauth')
        except KeychainError:
            return False
        stored = isinstance(login, dict) and bool(login.get('accessToken'))
        self.no_login_seen = None if stored else stamp
        return stored

    def answerable(self):
        """The session not answering, with an empty prompt; a dialog such as a permission prompt
        replaces the prompt. Unlike `/restart`, a prompt does not stop background tasks."""
        session = self.session()
        if not session or session.get('status') == 'busy':
            return None
        return session if self.input_empty() else None

    def ready_before(self, pending):
        """The session ready or stalled while the switch pending waits for is pending, else None. Past
        READY_TIMEOUT_SECONDS only a switch helper or a session at a limit goes on waiting, to the window's end."""
        expires = pending['since'] + REFRESH_WINDOW_SECONDS
        args = {'pending': pending}
        try:
            if not self.resuming(('window', args)):
                session = self.wait_or_park('ready', args, min(READY_TIMEOUT_SECONDS, max(0, expires - self.clock())))
                if session or not (self.require_foreground or self.limited()):
                    return session
            return self.wait_or_park('window', args, max(0, expires - self.clock()), LIMIT_WAIT_STEP_SECONDS)
        except WindowPassed:
            return None

    def ready_while_pending(self):
        """ready_or_stalled() while a switch is pending; WindowPassed once none is."""
        if switch_pending(self.state, self.clock()) is None:
            raise WindowPassed
        return self.ready_or_stalled()

    def started_after_stop(self):
        """True when this session's process started after the latest switch and after its limit stop, so
        it already holds the new account: a restart whose continue was put off, or a process the user or
        cmux started again. Claude Code 2.1.333 also cancels its own continue at the reset when it
        relaunches (「Automatic continue cancelled · Claude Code relaunched during the wait」)."""
        since = last_switch(self.state)
        session = self.session() if since is not None else None
        if not session or session['startedAt'] < since * 1000:
            return False
        entry = last_entry(self.transcript_path())
        return is_limit_error(entry) and entry_time(entry) * 1000 < session['startedAt']

    def continue_limit_stop(self, outcome, since):
        """Continue a limit stop without a restart, returning outcome once typed: past the window the
        session's own token has expired, and Claude Code 2.1.331 renews it from the credential store,
        taking the stored login when it differs from the one it held
        (`tengu_oauth_token_refresh_race_resolved`); a process started after the switch holds the new
        login already. Once per stop, so a stop on the live account too cannot loop through the hook. None
        when a switch newer than since comes first: the session may hold an older login, and the restart for
        that switch continues the stop."""
        if prompt_counts(self.transcript_path(), CONTINUE_PROMPT)[1]:
            return 'continuation_already_tried'
        result = self.wait_or_park('limit', {'outcome': outcome, 'since': since}, REFRESH_WINDOW_SECONDS,
                                   LIMIT_WAIT_STEP_SECONDS)
        if result == 'switched':
            return None
        if not result:
            return self.gave_up(self.unready('continuation_deferred'))
        if self.type(CONTINUE_PROMPT, only_if=self.limited):
            receipt = self.state.load_record(self.receipt)
            if waits_for_restart(receipt, since):
                return self.finish(receipt, outcome)
            return outcome
        return 'continuation_deferred'

    def limit_continue_due(self, since):
        """'switched' once a switch newer than since came, else ready_or_stalled()."""
        return 'switched' if last_switch(self.state) != since else self.ready_or_stalled()

    def type(self, text, only_if=None, *, once_for=None):
        """Type text and Enter when a last look finds the input box empty: a slash command as
        enter_command() does, other text with Enter in one request. Look and type again after a slow look
        or a terminal that refused the request. False when nothing went in; last_failure then tells when the
        input box changed under the helper."""
        self.last_failure = None
        key = 'continue-' + session_key(self.session_id) if once_for else None

        def due():
            return not (key and self.state.load_record(key).get('entry') == once_for) and (not only_if or only_if())

        with self.state.lock(key, blocking=True) if key else contextlib.nullcontext():
            return self.retry(lambda: self.send_when_ready(due, lambda: self.type_now(text, key, once_for)))

    def send_when_ready(self, due, send):
        """send()'s result when, while this helper holds the pane's input lock, due() still holds, the session's process
        holds its terminal's foreground when require_foreground, and a last look finds the input box empty; else False.
        Every input a helper makes into a session's input box goes through this look; keys on a question go through
        answered_question() under the same lock and foreground rule."""
        with self.state.lock('restart-input-' + session_key(self.pane), blocking=True):
            if not due() or not self.foreground_allows_input():
                return False
            return self.input_empty() and send()

    def foreground_allows_input(self):
        """False when require_foreground and the session's process does not hold its terminal's foreground: keys
        would go to the shell in front, such as after Ctrl-Z."""
        if not self.require_foreground:
            return True
        session = self.session()
        return bool(session) and '+' in process_state(session['pid'], self.runner)[0]

    def type_now(self, text, key, once_for):
        """Type text with a mark for the prompt hook: a slash command as enter_command() does, other text with Enter
        in one request. False when it did not go in, or when the hook kept it from the model with keys the user typed
        meanwhile (input_blocked); the once-per-stop record key then holds what it held before."""
        typed = self.state.load_record(key) if key else {}
        with typing_into(self.state.root, session_key(self.session_id), self.session_id, text) as verdict:
            if text.startswith('/'):
                sent = self.enter_command(text)
            else:
                if key:
                    # A terminal submission may succeed before its reply or transcript is visible.
                    self.state.save(key, {'entry': once_for})
                try:
                    self.terminal.submit(self.pane, text)
                except TerminalUnavailable:
                    if key:
                        self.state.save(key, typed)
                    raise
                sent = True
            blocked = sent and self.blocked(verdict)
        if not blocked:
            return sent
        if key:
            self.state.save(key, typed)
        self.last_failure = 'input_blocked'
        return False

    def blocked(self, verdict):
        """True once the prompt hook blocks the input verdict() tells of, which it gets HOOK_SECONDS to pass or block."""
        deadline = self.monotonic() + HOOK_SECONDS
        while (seen := verdict()) is None and self.monotonic() < deadline:
            self.sleep(DRAW_STEP_SECONDS)
        return seen == 'blocked'

    def enter_command(self, command):
        """Type a slash command without Enter, then press Enter only when the input box shows exactly the
        command (11-19 check 9: a draft typed after the last look went to the model with the command in
        one paste). While Claude Code draws no input box or only the start of the command, look again for up to
        DRAW_SECONDS. Every way out without Enter takes the command back (take_back()). A key typed after the
        last look still joins the command, but Claude Code 2.1.333-2.1.337 keeps an unknown command away from the
        model when its name matches `^[a-zA-Z0-9_][a-zA-Z0-9:_-]*$` (2.1.337 `m8e`), and a space only adds
        arguments."""
        try:
            queued = self.terminal.type_keys(self.pane, command)
        except TerminalUnavailable:
            raise  # typed nothing: type() tries again
        except OSError as error:
            unconfirmed, queued = error, False  # the screen tells whether the keys went in
        else:
            unconfirmed = None
        if queued:
            # The terminal sends held keys in order once its pane starts, so backspaces held behind them cancel them.
            self.terminal.type_keys(self.pane, BACKSPACE * len(command))
            self.last_failure = 'input_queued'
            return False
        shown = self.drawn(self.read_input, lambda text: text is not None and command in text)
        if shown != command:
            self.take_back(command, shown, drawn=False)
            if unconfirmed and not shown:
                raise unconfirmed
            return False
        try:
            shown = self.press_enter_on(command)
        except OSError:
            self.take_back(command, command, drawn=True)
            raise
        if shown is None:
            return True
        self.take_back(command, shown, drawn=True)
        return False

    def press_enter_on(self, command):
        """Press Enter on command, which the input box was just seen to show exactly; after a refusal press again, for
        RETRY_SECONDS, once a new look finds the box still showing exactly command. None once a press went through,
        else the box that look found."""
        first = True

        def press():
            nonlocal first
            shown = command if first else self.read_input()
            first = False
            if shown != command:
                return shown
            self.terminal.press_enter(self.pane)
            return None

        return self.retry(press)

    def take_back(self, command, shown, *, drawn):
        """Delete command's keys when one more look right before leaves the same keys in front of it as shown, the box
        at the last look: a box that changed between the two has a key the user is typing, and stays as it is like a
        box with keys after the command or no box. last_failure tells what is left: the keys from before the command
        (input_changed), nothing after a draw too late (input_slow), the box as it was (input_mixed, input_hidden),
        or less than the keys from before, a key typed after that look deleted in the command's place
        (input_touched)."""
        kept = before_command(shown, command, drawn)
        if kept is None or before_command(self.retry(self.read_input), command, drawn) != kept:
            self.last_failure = 'input_hidden' if shown is None else 'input_mixed'
            return
        self.terminal.type_keys(self.pane, BACKSPACE * len(command))
        # A frame on the way still shows the keys in front with the start of the command.
        left = self.drawn(self.read_input, lambda text: text is not None and (text == kept or not (
            text.startswith(kept) and command.startswith(text[len(kept):]))))
        if left != kept:
            self.last_failure = 'input_touched'
        elif kept:
            self.last_failure = 'input_changed'
        elif not drawn:
            self.last_failure = 'input_slow'

    def drawn(self, read, done, seconds=DRAW_SECONDS):
        """read()'s look at the screen once done(look) holds, or as it stands after seconds. Claude Code draws keys a
        frame or more after they arrive, keys the user typed just before them first (12-07 round-3 review S6)."""
        deadline = self.monotonic() + seconds
        while True:
            shown = self.retry(read)
            if done(shown) or self.monotonic() >= deadline:
                return shown
            self.sleep(DRAW_STEP_SECONDS)

    def read_input(self):
        """The input box's text, None when no input box shows."""
        return input_text(self.terminal.read_screen(self.pane, QUESTION_LINES))

    def read_question(self, kinds):
        """The question question() reads on the screen when it is one of kinds, else None."""
        shown = question(self.terminal.read_screen(self.pane, QUESTION_LINES))
        return shown if shown and shown[0] in kinds else None

    def retry(self, call):
        """call() again for RETRY_SECONDS while it fails in a way a later try may not."""
        deadline = self.monotonic() + RETRY_SECONDS
        while True:
            try:
                return call()
            except TRANSIENT:
                if self.monotonic() >= deadline:
                    raise
            self.sleep(WAIT_STEP_SECONDS)

    def wait(self, check, timeout, step=WAIT_STEP_SECONDS, *, park=None):
        """Check immediately, then back off to 30 seconds; every check reads fresh state. In between, look
        every WAIT_STEP_SECONDS at the files a switch or the session's turn end rewrites and check at once
        when one changed: a helper saw them up to 29 seconds late (a median 14). A long wait named by park
        (site, args) keeps the deadline of the parked wait this helper took up there, and raises Parked
        rather than check here once can_park allows it for the time waited."""
        started = self.monotonic()
        deadline = started + timeout
        if park and self.resuming(park):
            self.redraw_checked = self.parked.get('redraw_checked')
            deadline, self.parked = self.parked['deadline'], None
        previous_reason = None
        while True:
            self.last_failure = None
            self.wait_reason = None
            seen = self.signals()
            try:
                result = check()
                if result:
                    return result
                if park and park[0] in RESTART_WAITS and previous_reason == self.wait_reason:
                    self.redraw_limit_prompt()
            except TRANSIENT as error:
                # 2026-11-16 11:08: many sessions stopped at a limit at once and five helpers gave
                # up on one slow ps; a slow check only means "not ready yet".
                self.last_failure = type(error).__name__
            previous_reason = self.wait_reason
            if self.monotonic() >= deadline:
                return None
            due = min(self.monotonic() + step, deadline)
            if park and self.can_park(due - started):
                raise Parked(*park, deadline)
            while (remaining := due - self.monotonic()) > 0:
                self.sleep(min(WAIT_STEP_SECONDS, remaining))
                if self.signals() != seen:
                    break
            step = min(step * 2, LIMIT_WAIT_STEP_SECONDS)

    def wait_or_park(self, site, args, timeout, step=WAIT_STEP_SECONDS):
        """wait() for the check of the long wait at site with args, which this helper may leave to the
        watcher."""
        return self.wait(self.after_questions(self.parked_check(site, args), questions_at(site)), timeout, step,
                         park=(site, args))

    def resuming(self, park):
        """True when this helper took up the parked wait park (site, args) and has not reached it yet."""
        return self.parked is not None and (self.parked['site'], self.parked['args']) == park

    def parked_check(self, site, args):
        """The check of the long wait at site with args: the helper's own wait and the watcher both make it."""
        if site == 'switch':
            return lambda: self.switch_awaited(args['was_limited'])
        if site in ('ready', 'window'):
            return self.ready_while_pending
        if site == 'deferred':
            return lambda: self.deferred_continue_due(args['receipt'])
        if site == 'limit':
            return lambda: self.limit_continue_due(args['since'])
        if site == 'resume':
            return self.resume_due
        raise ValueError(f'unreachable: wait site {site}')

    def parked_due(self, record):
        """True once the helper of the parked wait record should take it up: its check found what it waits for
        or why it ends, its session ended, or its deadline passed."""
        self.wait_reason = None
        if self.monotonic() >= record['deadline']:
            return True
        try:
            if self.parked_check(record['site'], record['args'])() or self.asking(questions_at(record['site'])):
                return True
            if record['site'] in RESTART_WAITS and self.wait_reason in REDRAW_REASONS:
                session = self.last_session or {}
                if session.get('status') == 'idle' and not session.get('waitingFor'):
                    stopped = self.limit_stop_time()
                    return stopped is not None and stopped != record.get('redraw_checked')
            return False
        except (SessionEnded, WindowPassed):
            return True
        except TRANSIENT as error:
            self.wait_reason = type(error).__name__
            return False

    def signals(self):
        """When the switch record and this session's registry file last changed: the service rewrites
        the one on a switch, Claude Code the other when the session's status changes."""
        pid = (self.last_session or self.registry_hint or {}).get('pid')
        stamps = []
        for path in (self.state.root / f'{STATE}.json', self.config_home / 'sessions' / f'{pid}.json'):
            try:
                stamps.append(path.stat().st_mtime_ns)
            except FileNotFoundError:
                stamps.append(None)
        return stamps

    def unready(self, outcome):
        """outcome, with the error of the last look when that look failed rather than found the session
        busy (2026-12-01: 61 not_ready outcomes and none told why)."""
        return f'{outcome}:{self.last_failure}' if self.last_failure else outcome

    def ready(self):
        """The quiet session when its own current prompt is visible and empty, else None."""
        session = self.quiet_session()
        return session if session and self.input_empty() else None

    def ready_or_stalled(self):
        """ready() or stalled() with one look at the screen: both need an empty input box."""
        session = self.quiet_session()
        if session:
            return session if self.input_empty() else None
        return self.stalled()

    def stalled(self):
        """The session marked `stop_tasks` once it has stood at a limit for TASK_GRACE_SECONDS with
        an empty input box, whatever background work still runs, else None."""
        stopped = self.limit_stop_time()
        if stopped is None or self.clock() - stopped < TASK_GRACE_SECONDS:
            return None
        session = self.session()
        return dict(session, stop_tasks=True) if session and self.input_empty() else None

    def limit_stop_time(self):
        try:
            entry = last_entry(self.transcript_path())
        except FileNotFoundError:
            self.transcript = None
            raise SessionUnavailable('Session transcript is being replaced') from None
        return entry_time(entry) if is_limit_error(entry) else None

    def input_empty(self):
        screen = self.screen()
        if input_ready(screen):
            self.wait_reason = None
            return True
        text = input_text(screen)
        if text:
            self.wait_reason = 'input_draft'
        elif 'esc to interrupt' in screen.casefold():
            self.wait_reason = 'busy'
        elif ends_with_question(question_lines(screen)):
            self.wait_reason = 'dialog'
        elif text is None:
            last = screen.rstrip().rpartition('\n')[2].strip()
            self.wait_reason = 'limit_notice' if last.startswith('⎿') and LIMIT_ERROR.search(last) else 'input_hidden'
        else:
            self.wait_reason = 'input_status'
        return False

    def redraw_limit_prompt(self):
        if self.wait_reason not in REDRAW_REASONS:
            return
        stopped = self.limit_stop_time()
        if stopped is None or self.redraw_checked == stopped:
            return
        from macos import process_environment
        with self.state.lock('restart-input-' + session_key(self.pane), blocking=True):
            session = self.session()
            if not session or session.get('status') != 'idle' or session.get('waitingFor'):
                return
            self.redraw_checked = stopped
            pid = session['pid']
            state, command = process_state(pid, self.runner)
            if '+' not in state or command != 'claude' or not redraw_available(self.config_home):
                return
            try:
                pane = self.terminal.pane_in(process_environment(pid))
            except OSError:
                return
            if pane != self.pane or self.limit_stop_time() != stopped:
                return
            if self.input_empty() or self.wait_reason not in REDRAW_REASONS:
                return
            self.terminal.type_keys(self.pane, REDRAW)

    def screen(self):
        return self.terminal.read_screen(self.pane, 12)

    def quiet_session(self):
        """The session when it answers nothing and runs no background work. The work Claude Code reported
        at the latest turn end of this process decides, and a refusal of `/restart` for running work
        stands until the model answers again; without a report the session's processes tell."""
        session = self.session()
        if not session:
            self.wait_reason = 'unregistered'
            return None
        if session.get('status') != 'idle' and not self.limited():
            self.wait_reason = 'busy'
            return None
        tasks = self.reported_tasks(session)
        if tasks or self.refusals()[:1] == ['background_work']:
            self.wait_reason = 'background_work'
            return None
        if tasks is None and background_work(session, self.children(), self.projects, self.clock()):
            self.wait_reason = 'background_work'
            return None
        return session

    def after_questions(self, check, kinds):
        """check, made once the helper answered a question of kinds Claude Code asks over the session
        (answered_question()) when one shows; a look that answered one leaves the session to the next look."""
        return lambda: None if self.answered_question(kinds) else check()

    def asking(self, kinds):
        """True while the session waits on a question of kinds; only a helper answers it, so the watcher wakes the
        helper of a parked wait for it."""
        session = self.session()
        return bool(session and session.get('waitingFor') == OPEN_DIALOG
                    and self.retry(functools.partial(self.read_question, kinds)))

    def answered_question(self, kinds):
        """True once the helper took the one choice the user's rules allow on a question of kinds, and on the question
        that answer brought up, pressing Enter only on that choice once the screen draws the focus there; only a session
        waiting on a dialog shows one. After each key the helper keeps the pane's keys until the screen draws what the
        key did: Claude Code takes keys in order but may draw them seconds late, and a second key, of this helper or
        another one of the pane, on the screen as it was reaches what the first one brought up: the choice past the one
        an arrow reaches, 「Go Back」 under the account question, or a draft in the input box under the last question
        (12-10 review). ChoiceMissing when a question does not offer that choice, or when the screen did not draw a key
        within UNDRAWN_SECONDS: 「:focus_unmoved」 after an arrow, 「:enter_undrawn」 after Enter."""
        if not self.waits_on_dialog():
            return False
        read = functools.partial(self.read_question, kinds)
        with self.state.lock('restart-input-' + session_key(self.pane), blocking=True):
            # The helper that held the pane's keys until its key was drawn may have closed the dialog meanwhile.
            if not self.waits_on_dialog() or not self.foreground_allows_input():
                return False
            shown, answered = self.retry(read), False
            while shown:
                kind, focused, taken = shown
                if taken is None:
                    raise ChoiceMissing(kind[2])
                step, key = (1, 'down') if focused < taken else (-1, 'up')
                while focused != taken:
                    self.press(key)
                    moved = self.drawn(read, lambda look: look != shown, UNDRAWN_SECONDS)
                    if moved == shown:
                        raise ChoiceMissing(f'{kind[2]}:focus_unmoved')
                    if moved != (kind, focused + step, taken):
                        return answered  # answered or drawn again meanwhile, or the key did not move the focus a choice
                    focused, shown = focused + step, moved
                self.press('enter')
                answered = True
                shown = self.drawn(read, lambda look: look != (kind, taken, taken), UNDRAWN_SECONDS)
                if shown == (kind, taken, taken):
                    raise ChoiceMissing(f'{kind[2]}:enter_undrawn')
            return answered

    def press(self, key):
        """Press key, a cmux key name, on a question. A key cmux did not confirm in time may still have gone in
        (CmuxTerminal._send), so the helper looks for the screen to draw it as after one it confirmed, rather than end
        and leave the screen as it was to a later helper's key (12-10 review); one cmux refused typed nothing."""
        try:
            if key == 'enter':
                self.terminal.press_enter(self.pane)
            else:
                self.terminal.press_key(self.pane, key)
        except TerminalUnavailable:
            raise
        except OSError:
            pass

    def waits_on_dialog(self):
        """True while the session's registration waits on a dialog; a session that ended or cannot be read is left to
        the check, which tells what that means for its wait."""
        try:
            session = self.session()
        except (SessionEnded, SessionUnavailable):
            return False
        return bool(session) and session.get('waitingFor') == OPEN_DIALOG

    def reported_tasks(self, session):
        record = self.state.load_record('tasks-' + session_key(self.session_id))
        return record.get('tasks') if record.get('at', 0) * 1000 >= session['startedAt'] else None
