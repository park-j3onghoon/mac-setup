"""Claude CLI launch options a new process of the same session keeps."""

import shlex

# Only reconstruct launch options whose meaning survives a new process. Other command
# lines go straight through to the native CLI, including auth, print and background agents.
VALUE_OPTIONS = {'--effort', '--model', '--agent', '--permission-mode', '--name', '-n',
                 '--fallback-model', '--setting-sources', '--system-prompt-snapshot',
                 '--append-system-prompt', '--system-prompt', '--system-prompt-file',
                 '--append-system-prompt-file', '--agents', '--autocompact', '--plugin-dir',
                 '--permission-prompts'}
LIST_OPTIONS = {'--add-dir', '--allowedTools', '--allowed-tools', '--disallowedTools',
                '--disallowed-tools', '--tools', '--mcp-config'}
FLAGS = {'--verbose', '--chrome', '--no-chrome', '--ide', '--strict-mcp-config', '--brief',
         '--restricted', '--ax-screen-reader', '--exclude-dynamic-system-prompt-sections',
         '--disable-slash-commands', '--allow-dangerously-skip-permissions',
         '--dangerously-skip-permissions'}
COMMANDS = {'agents', 'attach', 'auth', 'auto-mode', 'doctor', 'gateway', 'import', 'install',
            'logs', 'mcp', 'plugin', 'plugins', 'purge', 'respawn', 'rm', 'setup-token',
            'stop', 'kill', 'ultrareview', 'update', 'upgrade', 'help'}


def resume_options(args):
    """Return options to preserve; omit the original task and any old session selector."""
    keep = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == '--':
            break
        flag, equals, _ = arg.partition('=')
        if flag in VALUE_OPTIONS or flag == '--session-id':
            if not equals:
                if i == len(args) or args[i].startswith('-'):
                    return None
                i += 1
            if flag != '--session-id':
                keep.extend([arg] if equals else [arg, args[i - 1]])
        elif flag in LIST_OPTIONS:
            keep.append(arg)
            if not equals:
                start = i
                while i < len(args) and not args[i].startswith('-'):
                    i += 1
                if i == start:
                    return None
                keep.extend(args[start:i])
        elif arg in FLAGS:
            keep.append(arg)
        elif flag in ('-r', '--resume'):
            if not equals and i < len(args) and not args[i].startswith('-'):
                i += 1
        elif arg in ('-c', '--continue', '--fork-session'):
            continue
        elif arg.startswith('-') or arg in COMMANDS:
            return None
    return keep


def relaunch_command(arguments, session_id):
    """A shell command that starts the session again from the argv of its current process, or None.
    The inline --settings JSON cmux's claude wrapper adds goes back as it was, since the command
    runs the executable itself and not the wrapper."""
    settings, rest, i = [], [], 1
    while i < len(arguments):
        if arguments[i] == '--settings' and arguments[i + 1:i + 2] and arguments[i + 1].startswith('{'):
            settings += arguments[i:i + 2]
            i += 2
        else:
            rest.append(arguments[i])
            i += 1
    options = resume_options(rest)
    return None if options is None else shlex.join([arguments[0], '--resume', session_id, *settings, *options])
