"""Claude CLI launch options a new process of the same session keeps."""

import shlex

# Only reconstruct launch options whose meaning survives a new process. Other command lines go straight
# through to the native CLI, including auth, print and background agents. The kept options follow the ones
# Claude Code 2.1.333 keeps across its own restart (value, variadic and flag sets in its binary), less
# --settings files and --managed-settings, which can carry another login.
VALUE_OPTIONS = {'--effort', '--model', '-m', '--agent', '--permission-mode', '--name', '-n',
                 '--fallback-model', '--setting-sources', '--system-prompt-snapshot',
                 '--append-system-prompt', '--system-prompt', '--system-prompt-file',
                 '--append-system-prompt-file', '--agents', '--autocompact', '--plugin-dir',
                 '--permission-prompts', '--inherit-permission-mode', '--launch-model-request',
                 '--proactivity', '--routine', '--fast-mode', '--client-data-url',
                 '--append-subagent-system-prompt', '--append-subagent-system-prompt-file', '--advisor',
                 '--watch-artifact', '--watch-artifact-no-autoreact', '--permission-prompt-tool',
                 '--debug-file', '--max-budget-usd', '--max-thinking-tokens', '--max-turns', '--task-budget',
                 '--plan-mode-instructions', '--plugin-dir-no-mcp', '--plugin-url', '--rewind-files',
                 '--thinking', '--thinking-display', '--remote-control-session-name-prefix', '--json-schema'}
LIST_OPTIONS = {'--add-dir', '--allowedTools', '--allowed-tools', '--disallowedTools',
                '--disallowed-tools', '--tools', '--mcp-config', '--betas', '--file', '--channels'}
FLAGS = {'--verbose', '--chrome', '--no-chrome', '--ide', '--strict-mcp-config', '--brief',
         '--restricted', '--ax-screen-reader', '--exclude-dynamic-system-prompt-sections',
         '--disable-slash-commands', '--allow-dangerously-skip-permissions',
         '--dangerously-skip-permissions', '--dangerously-allow-browser-network-access',
         '--include-unsupported-models', '--reply-on-resume', '--bare', '--safe-mode'}
# Flags with an optional value that a new process keeps with that value.
OPTIONAL_VALUE_FLAGS = {'--remote-control', '--rc'}
# Options with an optional value that Claude Code 2.1.333 drops on its own restart: debug output and the
# selectors of the session to start, which --resume replaces.
DROPPED = {'-d', '--debug', '-r', '--resume', '--from-pr', '--teleport', '--prompt-suggestions'}
COMMANDS = {'agents', 'attach', 'auth', 'auto-mode', 'doctor', 'gateway', 'import', 'install',
            'logs', 'mcp', 'plugin', 'plugins', 'purge', 'respawn', 'rm', 'setup-token',
            'stop', 'kill', 'ultrareview', 'update', 'upgrade', 'help'}


def resume_options(args):
    """Return options to preserve; omit the original task and any old session selector. A variadic
    option's value given again is kept once: Claude Code 2.1.333's `/restart` appends the session's
    --allowed-tools rules to its argv on every restart (2026-12-01: up to 192 of the same 24 rules)."""
    keep, listed = [], set()
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == '--':
            break
        flag, equals, value = arg.partition('=')
        valued = not equals and i < len(args) and not args[i].startswith('-')
        if flag in VALUE_OPTIONS or flag == '--session-id':
            if not equals:
                if not valued:
                    return None
                i += 1
            if flag != '--session-id':
                keep.extend([arg] if equals else [arg, args[i - 1]])
        elif flag in LIST_OPTIONS:
            start = i
            while not equals and i < len(args) and not args[i].startswith('-'):
                i += 1
            if not equals and i == start:
                return None
            new = []
            for item in [value] if equals else args[start:i]:
                if (flag, item) not in listed:
                    listed.add((flag, item))
                    new.append(item)
            if new:
                keep.extend([arg] if equals else [arg, *new])
        elif arg in FLAGS:
            keep.append(arg)
        elif flag in OPTIONAL_VALUE_FLAGS or flag in DROPPED:
            if flag in OPTIONAL_VALUE_FLAGS:
                keep.extend(args[i - 1:i + 1] if valued else [arg])
            if valued:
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
        if arguments[i] == '--':
            break
        if arguments[i] == '--settings' and arguments[i + 1:i + 2] and arguments[i + 1].startswith('{'):
            settings += arguments[i:i + 2]
            i += 2
        else:
            rest.append(arguments[i])
            i += 1
    options = resume_options(rest)
    return None if options is None else shlex.join([arguments[0], '--resume', session_id, *settings, *options])
