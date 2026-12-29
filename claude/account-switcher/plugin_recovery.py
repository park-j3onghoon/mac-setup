"""Recover the missing version of a marketplace PreToolUse hook in its own Claude session."""

import json
from pathlib import Path
import re
import sys
import time

from refresh import compact_record, contains, receipt_name, SessionEnded, switch_pending, transcript_ranges
from storage import LockBusy, read_json, SwitcherError, write_json
from transcript_usage import CONTAINER_PRESENT, project


PART = r'[A-Za-z0-9_][A-Za-z0-9_.+-]{0,127}'
MISSING_ROOT = re.compile(rf'Failed to run: Plugin directory does not exist: (/.+) \(({PART}@{PART}) — run /plugin to reinstall\)')
MISSING_SCRIPT = re.compile(
    r'Failed to spawn: [`\'"]?(?P<uv>/[^\r\n]+?)[`\'"]?\r?\n[^\r\n]*No such file or directory'
    r"""|can't open file ['"](?P<python>/[^\r\n]+?)['"]: \[Errno 2\] No such file or directory"""
    r'|^(?:/[^:\r\n]+|sh|bash): (?P<shell>/[^\r\n]+): No such file or directory', re.MULTILINE)
PLUGIN_FOOTER = re.compile(rf'\nThis hook comes from the ({PART}@{PART}) plugin\.\s*$')
KEYS = (b'"turnPromptId"', b'"hook_non_blocking_error"', b'"hook:PreToolUse"')
ACTION = 'command:reload-plugins'
COMMAND_CHORD = 'ctrl+q'
COMMAND_KEYS = '\x11'
REPORT = 'last_plugin_hook'


def records(path):
    """Search large tool outputs in-place. Only decode a Claude prompt marker or an actual hook diagnostic."""
    with path.open('rb') as stream:
        for start, end in transcript_ranges(stream):
            if contains(stream, start, end, KEYS):
                try:
                    entry = json.loads(compact_record(stream, start, end))
                except (ValueError, RecursionError):
                    continue
                if isinstance(entry, dict):
                    yield entry


def diagnostic(entry):
    if entry.get('type') == 'attachment':
        item = entry.get('attachment')
        if isinstance(item, dict) and item.get('type') == 'hook_non_blocking_error' and item.get('hookEvent') == 'PreToolUse':
            error = item.get('stderr')
            match = MISSING_ROOT.fullmatch(error.strip()) if isinstance(error, str) else None
            if match:
                return Path(match[1]), match[2], True
            command = item.get('command')
            if isinstance(error, str) and isinstance(command, str) and 'CLAUDE_PLUGIN_ROOT' in command:
                script = MISSING_SCRIPT.search(error)
                if script:
                    return Path(script[script.lastgroup]), None, False
    elif entry.get('type') == 'user':
        decision = entry.get('permissionDecision')
        if not isinstance(decision, dict) or (decision.get('source'), decision.get('decision'), decision.get('reasonCode')) != (
            'hook', 'reject', 'hook:PreToolUse'
        ):
            return None
        result = entry.get('toolUseResult')
        if isinstance(result, str) and result.startswith('Error: PreToolUse:'):
            match, plugin = MISSING_SCRIPT.search(result), PLUGIN_FOOTER.search(result)
            if match and plugin:
                return Path(match[match.lastgroup]), plugin[1], False
    return None


def replacement(problem, config_home, cwd):
    target, plugin, directory = problem
    cache = (config_home / 'plugins/cache').resolve()
    target = target.resolve()
    if not target.is_relative_to(cache) or target.exists():
        return None
    parts = target.relative_to(cache).parts
    if len(parts) < 3 or directory != (len(parts) == 3):
        return None
    identity = f'{parts[1]}@{parts[0]}'
    if (plugin is not None and plugin != identity) or not all(re.fullmatch(PART, part) for part in parts[:3]):
        return None
    try:
        entries = read_json(config_home / 'plugins/installed_plugins.json')['plugins'][identity]
    except (FileNotFoundError, KeyError):
        return None
    available = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('installPath'), str):
            continue
        if entry.get('scope') in ('project', 'local'):
            project = entry.get('projectPath')
            if not isinstance(project, str) or not cwd or not Path(cwd).is_relative_to(project):
                continue
        current = Path(entry['installPath']).resolve()
        if (current.parent == cache.joinpath(*parts[:2]) and current.name != parts[2] and re.fullmatch(PART, current.name)
                and current.is_dir() and (directory or current.joinpath(*parts[3:]).is_file())):
            available.add(current.name)
    if len(available) != 1:
        return None
    return {'plugin': identity, 'before': parts[2], 'after': available.pop(), 'relative_file': '/'.join(parts[3:])}


def current_failure(history, prompt_id, session, config_home):
    if not history or not isinstance(prompt_id, str) or not prompt_id:
        return None
    found = None
    for entry in records(history):
        if entry.get('sessionId') != session['sessionId'] or entry.get('isSidechain'):
            continue
        if entry.get('type') == 'user' and entry.get('turnPromptId'):
            return found if entry['turnPromptId'] == prompt_id else None
        if found is None:
            failure = diagnostic(entry)
            if failure:
                found = replacement(failure, config_home, session.get('cwd'))
    return None


def binding(config_home, *, install=False):
    """Use the command only in Chat; preserve bindings that already use this chord or its prefix."""
    path = config_home / 'keybindings.json'
    try:
        try:
            config = read_json(path)
        except FileNotFoundError:
            config = {'bindings': []}
        groups = config['bindings']
        uses = []
        for group in groups:
            for chord, action in group['bindings'].items():
                strokes = [set('ctrl' if part == 'control' else part for part in stroke.split('+'))
                           for stroke in chord.lower().split()]
                if any({'ctrl', 'q'} <= stroke for stroke in strokes):
                    uses.append((group['context'], strokes, action))
        if uses:
            return uses == [('Chat', [{'ctrl', 'q'}], ACTION)]
        if install:
            groups.append({'context': 'Chat', 'bindings': {COMMAND_CHORD: ACTION}})
            write_json(path, config)
            return True
    except (OSError, KeyError, TypeError, AttributeError, ValueError, SwitcherError):
        pass
    return False


def install_binding(config_home):
    return binding(config_home, install=True)


def record_name(sid, pane):
    return receipt_name(sid, pane).replace('handoff-', 'plugin-reload-', 1)


def save_status(state, name, record, status):
    record = dict(record, status=status, observed_at=time.time())
    state.save(name, record)
    try:
        state.save(REPORT, {k: record[k] for k in ('session_id', 'plugin', 'before', 'after', 'status', 'observed_at')})
    except (OSError, SwitcherError):
        pass  # Failure to publish the optional status summary must not prevent the session's recovery.
    return record


def schedule(state, session, pane, failure, config_home=None):
    name = record_name(session['sessionId'], pane)
    if not failure and not (state.root / (name + '.json')).is_file():
        return False, False
    owner = dict(session_id=session['sessionId'], pid=session['pid'], proc_start=session['procStart'])
    target = dict(failure or {}, **owner)
    with state.lock(name, blocking=True):
        previous = state.load_record(name)
        same_process = all(previous.get(k) == value for k, value in owner.items())
        versions = [target.get(k) for k in ('plugin', 'before', 'after')]
        same_versions = versions == [previous.get(k) for k in ('plugin', 'before', 'after')]
        attempts = previous.get('attempts', []) if same_process else []
        if same_process and (not failure or same_versions):
            if (failure and previous.get('status') in ('pending', 'superseded')
                    and (previous.get('relative_file') != failure['relative_file'] or previous['status'] == 'superseded')):
                save_status(state, name, dict(target, attempts=attempts), 'pending')
                return True, False
            if previous.get('status') == 'binding_unavailable' and config_home and binding(config_home):
                previous = save_status(state, name, previous, 'pending')
            if previous.get('status') in ('pending', 'submitted'):
                try:
                    with state.lock('restart-' + name):
                        return True, False
                except LockBusy:
                    pass
            return False, False
        if not failure or versions in attempts:
            return False, False
        save_status(state, name, dict(target, attempts=attempts), 'pending')
        return True, True


def version_paths(config_home, incident):
    plugin, market = incident['plugin'].split('@')
    package = config_home / 'plugins/cache' / market / plugin
    return package / incident['before'], package / incident['after']


INVOCATION = '<command-name>/reload-plugins</command-name>'
RELOADED = '<local-command-stdout>Reloaded:'
RELOAD_PROBLEMS = ('installed but not applied', 'during load', 'could not be reached', 'not loaded',
                   '/reload-plugins --force')
COMMAND_FIELDS = {**dict.fromkeys(('sessionId', 'isSidechain', 'type', 'subtype', 'content', 'uuid',
                                   'parentUuid', 'level')), 'message': {'content': None},
                  'commandRun': {'command': None, 'args': CONTAINER_PRESENT}, 'commandOutcome': {'kind': None}}


def command_body(stream, bounds):
    """Reduce a large JSON string to its command prefix and any failure anywhere in the decoded output."""
    start, end = bounds
    stream.seek(start)
    pending = b''
    prefix = tail = ''
    while stream.tell() < end:
        block = pending + stream.read(min(32768, end - stream.tell()))
        if block == pending:
            raise ValueError('Incomplete command output')
        # A read can split a UTF-8 character or a six-byte JSON Unicode escape.
        for cut in range(min(6, len(block)) + 1):
            stop = len(block) - cut
            try:
                part = json.loads(b'"' + block[:stop] + b'"')
            except ValueError:
                continue
            pending = block[stop:]
            break
        else:
            raise ValueError('Invalid command output')
        prefix = (prefix + part[:len(INVOCATION)])[:len(INVOCATION)]
        sample = tail + part
        if any(reason in sample for reason in RELOAD_PROBLEMS):
            return prefix + RELOAD_PROBLEMS[0]
        tail = sample[-max(map(len, RELOAD_PROBLEMS)):]
    if pending:
        raise ValueError('Incomplete command output')
    return prefix


def command_entries(stream):
    marker = b'reload-plugins'
    while True:
        start = stream.tell()
        block = stream.readline(32768)
        if not block:
            return
        matched = marker in block
        while block and not block.endswith(b'\n'):
            tail = block[1 - len(marker):]
            block = stream.readline(32768)
            matched = matched or marker in tail + block
        if matched:
            end = stream.tell()
            stream.seek(start)
            try:
                if end - start <= 32768:
                    entry = json.loads(stream.read(end - start))
                else:
                    entry = project(stream, end - start, schema=COMMAND_FIELDS, text_ranges=True)
                    body = entry if entry.get('type') == 'system' else entry.get('message')
                    if isinstance(body, dict) and isinstance(body.get('content'), tuple):
                        if entry.get('type') not in ('user', 'system'):
                            continue
                        body['content'] = command_body(stream, body['content'])
            except (ValueError, RecursionError):
                continue
            finally:
                stream.seek(end)
            yield entry


def command_result(history, offset):
    """Claude's local command receipt, paired to its invocation after the key was sent."""
    invocations = set()
    with history.open('rb') as stream:
        stream.seek(offset)
        for entry in command_entries(stream):
            if not isinstance(entry, dict) or entry.get('isSidechain') or entry.get('sessionId') != history.stem:
                continue
            local = entry.get('type') == 'system' and entry.get('subtype') == 'local_command'
            message = entry.get('message')
            body = entry.get('content') if local else message.get('content') if isinstance(message, dict) else None
            if not isinstance(body, str):
                continue
            if ((local or entry.get('type') == 'user') and isinstance(entry.get('uuid'), str)
                    and body.startswith(INVOCATION)):
                invocations.add(entry['uuid'])
            run = entry.get('commandRun') or {}
            if not (local and isinstance(run, dict) and run.get('command') == 'reload-plugins'
                    and not run.get('args')
                    and entry.get('parentUuid') in invocations):
                continue
            if (entry.get('level') != 'error' and (entry.get('commandOutcome') or {}).get('kind') != 'failed'
                    and body.startswith(RELOADED) and not any(s in body for s in RELOAD_PROBLEMS)):
                return 'reloaded'
            return 'unconfirmed'
    return None


def pin_stamp(marker):
    try:
        stat = marker.stat()
        return stat.st_ino, stat.st_mtime_ns
    except FileNotFoundError:
        return None


def reload_session(restart):
    state, sid = restart.state, restart.session_id
    restart.require_foreground = True
    name = record_name(sid, restart.pane)
    try:
        with state.lock('restart-' + name, blocking=True):
            incident = state.load_record(name)
            if incident.get('status') not in ('pending', 'submitted'):
                return
            # Pin this recovery to the process that actually reported the error.
            restart.registry_hint = {'pid': incident['pid']}
            old, new = version_paths(restart.config_home, incident)
            missing = old / incident['relative_file']
            marker = new / '.in_use' / str(incident['pid'])

            def status(value, **updates):
                with state.lock(name, blocking=True):
                    latest = state.load_record(name)
                    if latest == incident:
                        return save_status(state, name, dict(incident, **updates), value)
                raise SessionEnded('replacement changed')

            def same_owner():
                session = restart.session()
                if not session or (session.get('pid'), session.get('procStart')) != (incident['pid'], incident['proc_start']):
                    raise SessionEnded('session changed')
                if state.load_record(name) != incident:
                    raise SessionEnded('replacement changed')
                return session

            def confirm():
                history = restart.transcript_path()
                def receipt():
                    same_owner()
                    result = command_result(history, incident['offset'])
                    if result == 'reloaded':
                        pin = pin_stamp(marker)
                        if pin is None or list(pin) == incident.get('previous_pin'):
                            return None
                    return result
                remaining = max(0, 45 - (time.time() - incident['observed_at']))
                status(restart.wait(receipt, remaining) or 'unconfirmed')

            if incident['status'] == 'submitted':
                confirm()  # A new helper may observe a receipt, but must never repeat the key.
                return

            def submit():
                nonlocal incident, new, marker
                session = same_owner()
                current = replacement((missing, incident['plugin'], not incident['relative_file']), restart.config_home,
                                      session.get('cwd'))
                if not current:
                    status('superseded')
                    return True
                if current['after'] != incident['after']:
                    incident = status('pending', after=current['after'])
                    _, new = version_paths(restart.config_home, incident)
                    marker = new / '.in_use' / str(incident['pid'])
                if session.get('status') != 'idle' or not restart.ready():
                    return False
                if not binding(restart.config_home):
                    status('binding_unavailable')
                    return True
                # An open Claude 2.1.336 polls new keybindings every 2 s, then waits for a stable file.
                changed = (restart.config_home / 'keybindings.json').stat().st_mtime
                if changed * 1000 >= session['startedAt'] and time.time() - changed < 5:
                    return False
                def due():
                    session = same_owner()
                    switching = switch_pending(state, time.time())
                    if switching is not None and session['startedAt'] < switching * 1000:
                        return False
                    return session.get('status') == 'idle'

                def send():
                    nonlocal incident
                    history = restart.transcript_path()
                    offset = history.stat().st_size
                    before_pin = pin_stamp(marker)
                    versions = [incident[k] for k in ('plugin', 'before', 'after')]
                    if versions in incident.get('attempts', []):
                        status('unconfirmed')
                        return 'unconfirmed'
                    incident = status('submitted', offset=offset, previous_pin=list(before_pin) if before_pin else None,
                                      attempts=[*incident.get('attempts', []), versions])
                    try:
                        restart.terminal.type_keys(restart.pane, COMMAND_KEYS)
                    except OSError:
                        pass  # cmux may have delivered the key before losing its reply. Only observe the receipt.
                    return 'submitted'

                sent = restart.send_when_ready(due, send)
                if sent == 'submitted':
                    confirm()
                return bool(sent)

            restart.wait(submit, float('inf'))
    except (LockBusy, SessionEnded):
        return


if __name__ == '__main__' and sys.argv[1:] == ['--install-keybinding']:
    sys.exit(0 if install_binding(Path.home() / '.claude') else 1)
