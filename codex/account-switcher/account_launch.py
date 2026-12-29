"""Choose the account for a Codex launch and run the switcher's own commands."""

from contextlib import closing
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

from base import BINARY, SWITCH_GATE, is_switching_accounts, request_usage, usage_timestamp
from policy import UsageUnavailable, choose
from rpc import version_from_initialize
from profiles import DEFAULT_SETTINGS, RegistrationMismatch, credentials, load_settings, observe_plan, registered_accounts
from usage import read_snapshot
from state import (RUNTIME, STATE_FILE, changed_file, file_identity, load, lock_before, read_checkpoint, record,
                   save, usage_history, wait_for_save)
from unix_ws import UnixWebSocket


# Codex 0.172.0's top-level subcommands, from its Homebrew zsh completion (_codex). Codex reads any
# other first word as the prompt of an interactive session.
SUBCOMMANDS = {
    "agents", "tcp-tunnel", "exec", "e", "review", "login", "git-credential", "logout", "mcp", "plugin",
    "app-server", "remote-control", "app", "completion", "update", "doctor", "sandbox", "debug",
    "execpolicy", "apply", "a", "resume", "queue", "archive", "delete", "migrate-rollouts",
    "migrate-nfs-db", "unarchive", "fork", "cloud", "responses-api-proxy", "exec-server", "features", "help",
}
# Terminal subcommands that accept --remote, so they can use the shared server.
TERMINAL = {"resume", "fork", "agents"}
# Started on the account the usage rule selects; every other subcommand uses the company login.
SELECTED = {"exec", "e", "review", "app-server"}
# The shared server keeps the automatic sessions; these subcommands take their own --remote.
SESSION_STORE = {"queue", "archive", "delete", "unarchive"}
MANAGEMENT = SUBCOMMANDS - TERMINAL - SELECTED - SESSION_STORE
# Codex Cloud tasks belong to one workspace, so browsing and applying them share the company login.
CLOUD = {"cloud", "apply", "a"}
# Shell commands keep the interpreter, cloud account and cluster this terminal selected. The server's
# TRACE log records each command's environment, so names marking secrets are never passed.
CONTEXT_VARIABLES = ("PATH", "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV",
                     "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION", "KUBECONFIG")
SECRET_MARKS = ("TOKEN", "SECRET", "KEY", "PASSWORD", "CREDENTIAL")


def subscribed_state(state, homes):
    state = dict(state)
    for field in ('accounts', 'errors', 'registration_errors'):
        state[field] = {name: value for name, value in state.get(field, {}).items() if name in homes}
    if 'subscribed_profiles' in state:
        state['accounts'] = {name: value for name, value in state['accounts'].items()
                             if name in state['subscribed_profiles']}
    if state.get('registration_error'):
        state['registration_error'] = '; '.join(f'{name}: {reason}' for name, reason in state['registration_errors'].items())
    state['reauthentication_required'] = [name for name in state.get('reauthentication_required', []) if name in homes]
    for field in ('active', 'desired'):
        if state.get(field) not in homes:
            state[field] = None
    return state


def show_status(settings=DEFAULT_SETTINGS):
    from datetime import datetime
    from base import read_record
    from plugin_hooks import LAST_HOOK_REPORT
    from service import LABEL, running, service_plist, source_revision
    state = load()
    is_running = running(state)
    homes = settings.subscribed_homes
    state = subscribed_state(state, homes)
    if not is_running:
        state["active"] = None
        state['errors'] = {}
        try:
            bindings, identities = profile_identities(homes, state, persist=False)
        except (UsageUnavailable, OSError) as error:
            bindings, identities = {}, {}
            state['errors'] = dict.fromkeys(homes, type(error).__name__)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            readings = {name: pool.submit(read_snapshot, BINARY, home) for name, home in homes.items()
                        if name not in state['errors']}
        for name, reading in readings.items():
            try:
                current = reading.result()
                if (not identities.get(name) or current.get('account_id') != identities[name]
                        or bindings.get(name) != identities[name]):
                    raise RegistrationMismatch('Saved login needs registration')
            except (UsageUnavailable, OSError) as error:
                if isinstance(error, RegistrationMismatch):
                    state.get('accounts', {}).pop(name, None)
                state['errors'][name] = type(error).__name__
                print(f'{name}: usage unavailable')
                continue
            state.setdefault("accounts", {})[name] = record(
                state.get("accounts", {}).get(name), current,
            )
            if current.get('plan_type'):
                observe_plan(name, homes[name], identities[name], current)
        state["updated_at"] = time.time()
        homes = settings.subscribed_homes
        state = subscribed_state(state, homes)
    for name, value in state.get("accounts", {}).items():
        reset_labels = []
        for window in value.get("windows", {}).values():
            if window.get("resets_at"):
                reset = datetime.fromtimestamp(window["resets_at"]).astimezone()
                reset_labels.append(reset.strftime("%Y-%m-%d %H:%M %Z"))
        reset_text = ", ".join(reset_labels) or "unknown"
        checked = datetime.fromtimestamp(value["observed_at"]).astimezone()
        print(f"{name}: {value['used_percent']:g}% used; resets {reset_text}; "
              f"checked {checked:%m-%d %H:%M:%S %Z}")
        confirmed = [window.get("last_reset_confirmed_at")
                     for window in value.get("windows", {}).values()
                     if window.get("last_reset_confirmed_at")]
        if confirmed:
            print("  last reset confirmed: " + datetime.fromtimestamp(max(confirmed)).astimezone().isoformat())
    selected = state.get("active") or "unknown"
    if not is_running:
        try:
            forecast = choose({name: value['used_percent'] for name, value in state.get('accounts', {}).items()
                               if name not in state['errors']}, preferred=state.get('preferred', 'company'),
                              policy=settings.policy)
        except UsageUnavailable:
            forecast = 'unknown'
        print(f'next selection: {forecast}')
    status = state.get('status', 'not started')
    if not is_running and status not in ('failed', 'not started'):
        status = 'stopped'
    print(f"selected: {selected}; service: {status}")
    if state.get('switcher_version'):
        print(f"switcher version: {state['switcher_version']}")
    try:
        registration = service_plist().with_suffix('.reload-pending').read_text().strip()
    except FileNotFoundError:
        pass
    else:
        # 재등록 감시가 남긴 마지막 거부 이유다. 비어 있으면 실행 중인 감독이 끝나기를 기다린다.
        print('service registration: ' + (f'refused ({registration}); the next codex run registers it again'
                                          if registration else 'waits for the running supervisor to exit'))
    if is_running and state.get('source_revision') not in (None, source_revision(state.get('source_files', []))):
        print('The supervisor runs code older than this checkout; the shared server keeps running if you restart it: '
              f'launchctl kickstart -k gui/{os.getuid()}/{LABEL}')
    if is_running and state.get("runtime_version"):
        print(f"shared server: {state['runtime_version']}")
        if state.get("upgrade_target"):
            print(f"update to {state['upgrade_target']}: {state.get('upgrade_error') or state.get('upgrade_status')}")
    if is_running and state.get("desired") and state["desired"] != state.get("active"):
        print(f"waiting for active work to finish: {state['desired']}")
    if state.get("errors") or state.get("runtime_error") or state.get("account_error"):
        print("Some checks failed; recorded usage may be stale.")
    for name, reason in state.get('errors', {}).items():
        print(f"{name}: {reason}")
    if state.get('account_error'):
        print(f"shared server account: {state['account_error']}")
    if state.get('runtime_error'):
        print(f"switcher: {state['runtime_error']}")
    if is_running:
        for name in state.get('reauthentication_required', []):
            print(f"{name}: sign in again with CODEX_ACCOUNT={name} codex login")
    if state.get('invalid_continuation_count'):
        print(f"Continuations with unreadable checkpoints: {state['invalid_continuation_count']}")
    if state.get('uncertain_continuation_count'):
        print(f"Continuations awaiting confirmation: {state['uncertain_continuation_count']}")
    if state.get('continuation_error'):
        print(f"Continuations suspended: {state['continuation_error']}")
    if state.get('restore_error'):
        print(f"Previous account recovery: {state['restore_error']}")
    if state.get('registration_error'):
        print(f"Profile registration: {state['registration_error']}")
    if state.get('release_error'):
        print(f"Subscription cleanup failed: {state['release_error']}")
    hook = read_record(RUNTIME / LAST_HOOK_REPORT)
    if hook.get('status') in ('missing', 'recovered'):
        try:
            observed = datetime.fromtimestamp(hook.get('observed_at')).astimezone().strftime('%m-%d %H:%M:%S %Z')
        except (OSError, OverflowError, TypeError, ValueError):
            observed = 'unknown time'
        print(f"Last PreToolUse observation: {hook.get('plugin')} {hook.get('version')} "
              f"{hook['status']} (thread {hook.get('thread_id')}, {observed})")
    if state.get('missing_methods'):
        print("Server no longer has these experimental methods; idle checks use thread status only: "
              + ", ".join(state['missing_methods']))
    warn_missing_shared_items(sys.stdout)
    if not homes:
        print('No subscribed Codex profiles')
    return int(all(name in state.get('errors', {}) for name in homes))


def warn_missing_shared_items(stream, prefix=''):
    from runtime import missing_link_targets  # here: exec and status do not load the runtime module (P-071)
    missing = missing_link_targets()
    if missing:
        print(f"{prefix}Links in {RUNTIME} point to missing files, so automatic sessions run without: "
              + ", ".join(missing), file=stream)


VALUE_OPTIONS = {"-c", "--config", "-m", "--model", "-p", "--profile",
                     "-s", "--sandbox", "-a", "--ask-for-approval", "-C", "--cd",
                     "--add-dir", "-i", "--image", "--remote-auth-token-env",
                     "--local-provider", "--enable", "--disable"}


def command_position(arguments):
    skip = False
    for index, argument in enumerate(arguments):
        if skip:
            skip = False
        elif argument == "--":
            return None
        elif argument in VALUE_OPTIONS:
            skip = True
        elif not argument.startswith("-"):
            return index
    return None


def command_name(arguments):
    position = command_position(arguments)
    return None if position is None else arguments[position]


def has_directory_option(arguments):
    tokens = iter(arguments)
    for token in tokens:
        if token == '--':
            break
        if token == '--cd' or token.startswith(('--cd=', '-C')):
            return True
        if token in VALUE_OPTIONS:
            next(tokens, None)
    return False


def option_without_remote(options):
    # Codex 0.172.0 refuses these with --remote: "--add-dir is not supported with --remote" and
    # "sandbox_workspace_write.writable_roots overrides are not supported with --remote".
    options = iter(options)
    for option in options:
        if option == "--add-dir" or option.startswith("--add-dir="):
            return "--add-dir"
        if option in ("-c", "--config"):
            value = next(options, "")
        elif option.startswith("--config="):
            value = option[len("--config="):]
        elif option.startswith("-c") and len(option) > 2:
            value = option[2:].lstrip("=")
        else:
            if option in VALUE_OPTIONS:
                next(options, None)
            continue
        if value.partition("=")[0].strip() == "sandbox_workspace_write.writable_roots":
            return "sandbox_workspace_write.writable_roots"
    return None


def interactive(arguments):
    command = command_name(arguments)
    return command not in SUBCOMMANDS or command in TERMINAL


def server_version(socket_path):
    # 인증 갱신과 승인 요청은 기존 연결이 처리하므로 버전 조회는 initialize 응답만 읽는다.
    with closing(UnixWebSocket(socket_path, deadline=time.monotonic() + 2)) as connection:
        connection.send(b'{"id":1,"method":"initialize","params":'
                        b'{"clientInfo":{"name":"codex-version-check","version":"1"}}}')
        for raw in connection.messages():
            message = json.loads(raw)
            if not isinstance(message, dict) or message.get("id") != 1 or "method" in message:
                continue
            return version_from_initialize(message.get("result"))


def terminal_command(socket_path, version=None):
    """version is the one the supervisor recorded for the live server; without it, ask the server."""
    try:
        installed = BINARY.resolve(strict=True)
    except FileNotFoundError:
        version = version or server_version(socket_path)
        if isinstance(version, str) and Path(version).name == version:
            cached = RUNTIME / 'app-server-packages' / version / 'bin/codex'
            if cached.is_file() and os.access(cached, os.X_OK):
                return [str(cached), '-c', 'check_for_update_on_startup=false']
        raise
    from runtime import server_package_cache
    command = [str(installed)]
    cache = server_package_cache(installed, RUNTIME)
    if cache is None:
        return command
    try:
        version = version or server_version(socket_path)
    except (OSError, EOFError, ValueError):
        return command
    if version and version != installed.parent.parent.name:
        for packages in (cache, installed.parents[2]):
            cli = packages / version / "bin" / "codex"
            if cli.is_file() and os.access(cli, os.X_OK):
                # Homebrew로 업데이트해도 이 서버에 맞춰 고른 CLI의 버전은 바뀌지 않는다.
                return [str(cli), "-c", "check_for_update_on_startup=false"]
    return command


def start_proxy(socket_path, delay):
    from idle import start_proxy as start
    return start(socket_path, delay)


def launch_automatic(arguments, settings=DEFAULT_SETTINGS):
    from service import ensure
    from runtime import SOCKET
    try:
        idle_seconds = float(os.environ.get("CODEX_IDLE_SECONDS", "900"))
    except ValueError as error:
        raise UsageUnavailable("CODEX_IDLE_SECONDS must be a finite nonnegative number") from error
    if not math.isfinite(idle_seconds) or idle_seconds < 0:
        raise UsageUnavailable("CODEX_IDLE_SECONDS must be a finite nonnegative number")
    state = ensure(settings)
    print(f"[codex] {state['active']}; automatic switching enabled ({settings.threshold:g}%, idle turns)",
          file=sys.stderr)
    warn_missing_shared_items(sys.stderr, '[codex] ')
    withheld = sorted(name for name in os.environ if any(mark in name.upper() for mark in SECRET_MARKS))
    if withheld:
        print(f"[codex] Shell commands run on the shared server without {', '.join(withheld)}. "
              f"To use them: CODEX_ACCOUNT={state['active']} codex", file=sys.stderr)
    environment = dict(os.environ, CODEX_HOME=str(RUNTIME))
    # A remote terminal sends no directory unless told, and a new thread then runs in the server's own
    # directory (measured on 0.168.0, 2026-11-13). A resumed or forked thread keeps its recorded one.
    keeps_directory = has_directory_option(arguments) or command_name(arguments) in ("resume", "fork")
    directory = [] if keeps_directory else ["-C", os.getcwd()]
    command = terminal_command(SOCKET, state.get("runtime_version"))
    try:
        from quota_dialogs import start_watcher
        start_watcher()
    except OSError as error:
        print(f'[codex] Could not start quota dialog recovery: {error}', file=sys.stderr)
    endpoint = start_proxy(SOCKET, idle_seconds) if idle_seconds > 0 else SOCKET
    os.execve(command[0], [*command, "--remote", "unix://" + str(endpoint), *directory,
                           *shell_overrides(), *arguments], environment)


def launch_session_store(arguments, settings):
    from service import ensure
    from runtime import SOCKET
    state = ensure(settings)
    position = command_position(arguments)
    name = arguments[position]
    print(f"[codex] {name}: automatic sessions. For a saved account's sessions: "
          f"CODEX_ACCOUNT={state['active']} codex {name}", file=sys.stderr)
    # 이 명령은 터미널 중계기를 거치지 않고 공유 서버에 바로 가므로(queue는 턴을 시작한다), 감독이 계정을 바꾸는
    # 동안에는 중계기처럼 여기서 기다린다. 표시의 만료와 감독 pid 확인이 기다림을 끝낸다.
    gate = SOCKET.with_name(SWITCH_GATE)
    if is_switching_accounts(gate):
        print("[codex] Waiting for the account switch to finish", file=sys.stderr)
        while is_switching_accounts(gate):
            time.sleep(.05)
    command = terminal_command(SOCKET, state.get("runtime_version"))
    os.execve(command[0], [*command, *arguments[:position + 1], "--remote", "unix://" + str(SOCKET),
                           *arguments[position + 1:]], dict(os.environ, CODEX_HOME=str(RUNTIME)))


def shell_overrides():
    # The server runs this terminal's shell commands, so they cannot inherit its environment the way a
    # local terminal's commands do. A remote terminal sends shell_environment_policy with thread/start
    # and resume (0.169.0). cmux refuses processes it did not start unless they carry the tab's socket
    # capability (measured 2026-11-16); execve keeps this pid for the terminal.
    values = {}
    if os.environ.get("CMUX_SURFACE_ID"):
        values = {name: os.environ[name] for name in ("CMUX_SURFACE_ID", "CMUX_SOCKET_CAPABILITY")
                  if name in os.environ}
        values["CMUX_CODEX_PID"] = str(os.getpid())
    values.update((name, os.environ[name]) for name in CONTEXT_VARIABLES if name in os.environ)
    return [part for name, value in values.items()
            for part in ("-c", f'shell_environment_policy.set.{name}={toml_string(value)}')]


def toml_string(value):
    """Codex reads a -c value as TOML. A TOML basic string escapes only the quote, the backslash and control
    characters. json.dumps writes a character outside the BMP as a surrogate pair, which TOML rejects; Codex
    0.172 then keeps the text between the outer quotes, so its escapes stay literal (config_override.rs)."""
    return '"' + ''.join('\\' + char if char in '"\\' else
                         f'\\u{ord(char):04x}' if char < ' ' or char == '\x7f' else char
                         for char in value) + '"'


def report_runtime_update(started_at=0):
    from service import running
    installed = BINARY.resolve().parent.parent.name
    deadline = time.monotonic() + 35
    while True:
        seen = file_identity(STATE_FILE)
        state = load()
        if (state.get("status") == "failed" and state.get("updated_at", 0) >= started_at
                or state.get("upgrade_error") and state.get("upgrade_checked_at", 0) >= started_at
                and running(state)):
            print("[codex] Shared server update failed. Check codex --account-status.", file=sys.stderr)
            return False
        if not running(state):
            from runtime import SOCKET
            if SOCKET.exists():
                try:
                    current = server_version(SOCKET)
                except (OSError, EOFError, ValueError):
                    current = None
                print(f'[codex] Shared server version: {current or "unconfirmed"}; installed: {installed}.')
                return current == installed
            print(f"[codex] Next automatic server will start from the installed release ({installed}).")
            return True
        if state.get("runtime_version") == installed and state.get("active"):
            print(f"[codex] Shared server is using {installed}.")
            return True
        if state.get("upgrade_target") == installed and state.get("upgrade_status") in ('draining', 'verifying_drain'):
            print(f"[codex] Update to {installed} is in progress ({state['upgrade_status']}).")
            return True
        if state.get("upgrade_target") == installed and state.get("upgrade_status") == "waiting_for_idle":
            print(f"[codex] Installed {installed}; the switcher will replace {state['runtime_version']} "
                  "when active work finishes. Check codex --account-status.")
            return True
        if time.monotonic() >= deadline:
            print("[codex] Server update is unconfirmed. Check codex --account-status.", file=sys.stderr)
            return False
        wait_for_save(STATE_FILE, seen, 1)


def update_clis():
    started_at = time.time()
    failed = False
    for binary in (BINARY, Path.home() / ".local/bin/claude"):
        try:
            result = subprocess.run([str(binary), "update"], timeout=600)
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"[update] {binary}: {error}", file=sys.stderr)
            failed = True
        else:
            if result.returncode:
                print(f"[update] {binary.name} update exited {result.returncode}", file=sys.stderr)
                failed = True
    confirmed = report_runtime_update(started_at)
    return int(failed or not confirmed)


class DuplicateWorkspace(UsageUnavailable):
    pass


def profile_identities(homes, state, *, deadline=None, persist=True):
    bindings = registered_accounts(homes, RUNTIME, state, deadline=deadline, persist=persist)
    current = {}
    for name, home in homes.items():
        try:
            current[name] = credentials(home)['chatgptAccountId']
        except UsageUnavailable:
            continue
    if len(set(current.values())) != len(current):
        raise DuplicateWorkspace('Saved workspaces are duplicated')
    return bindings, current


def direct_usages(state, settings, *, observed_ids=None, unusable=None):
    homes = settings.subscribed_homes
    deadline = time.monotonic() + 40
    bindings, current = profile_identities(homes, state, deadline=deadline)
    usages = {}
    for name in homes:
        if name not in current:
            if unusable is not None:
                unusable.append(name)
            continue
        if bindings.get(name) != current[name]:
            raise UsageUnavailable(f'The saved {name} workspace needs registration')
        path = RUNTIME / f'direct-usage-{name}.json'
        with path.with_suffix('.lock').open('a') as lock:
            lock_before(lock, deadline)
            saved = usage_history(current[name], state.get('accounts', {}).get(name), read_checkpoint(path))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UsageUnavailable('Direct quota lookup timed out')
            sample = read_snapshot(BINARY, homes[name], timeout=min(20, remaining))
            if credentials(homes[name])['chatgptAccountId'] != current[name]:
                raise UsageUnavailable('Workspace changed during direct quota lookup')
            fresh = record(saved, sample)
            save(dict(fresh, account_id=current[name]), path)
            if fresh.get('plan_type'):
                observe_plan(name, homes[name], current[name], fresh)
        usages[name] = fresh['used_percent']
        if observed_ids is not None:
            observed_ids[name] = current[name]
        try:
            choose(usages, policy=settings.policy)
        except UsageUnavailable:
            continue  # the rule needs the next account's reading
        break
    return usages


def wait_for_fresh_usage(state):
    """Ask the running supervisor for a new reading: the latest state, and whether it answered."""
    from service import running
    deadline = time.monotonic() + 150
    requested = request_usage(RUNTIME, state.get('usage_request_at', 0), deadline)
    # A request can arrive during an existing poll. Budget for both polls.
    next_health_check = time.monotonic() + 1
    seen = file_identity(STATE_FILE)
    if state.get('status') not in ('stopped', 'failed') and state.get('upgrade_status') not in ('verifying_drain', 'draining'):
        state = load() or state
    while usage_timestamp(state.get('usage_request_at')) < requested:
        if state.get('status') in ('stopped', 'failed') or state.get('upgrade_status') in ('verifying_drain', 'draining'):
            break
        if time.monotonic() >= next_health_check:
            if not running(state):
                break
            next_health_check = time.monotonic() + 1
        if time.monotonic() >= deadline:
            if running(state):
                raise UsageUnavailable('Timed out waiting for fresh profile usage')
            break
        wait_for_save(STATE_FILE, seen, min(1, max(0, deadline - time.monotonic())))
        seen = file_identity(STATE_FILE)
        state = load()
    return state, usage_timestamp(state.get('usage_request_at')) >= requested


def register_profile(name):
    homes = load_settings().subscribed_homes
    if name not in homes:
        raise UsageUnavailable(f"The {name} profile is not subscribed")
    binding = {'profile': name, 'requested_at': time.time(),
               'account_id': credentials(homes[name])['chatgptAccountId']}
    save(binding, RUNTIME / f'profile-registration-{name}.json')
    # A previously started supervisor still consumes the single-file protocol.
    save(binding, RUNTIME / 'profile-registration.json')
    from service import running
    if not running(load()):
        # Only the supervisor consumes the request files; a direct launch reads the bindings.
        registered_accounts(homes, RUNTIME, registration=(name, binding['account_id']))
    return 0


def launch(arguments, options, local_provider):
    """options는 arguments 가운데 '--' 앞의 옵션이고 local_provider는 그 안에 로컬 모델 옵션이 있는지다."""
    settings = load_settings()
    homes = settings.subscribed_homes
    if not homes:
        # A first install may have no supervisor yet to discover an upgraded saved login.
        previous = load().get('accounts', {})
        bindings = changed_file(RUNTIME / 'profile-bindings.json')
        for name, home in settings.homes.items():
            observe_plan(name, home, bindings.get(name), previous.get(name, {}),
                         changed_file(RUNTIME / f'direct-usage-{name}.json'))
        homes = settings.subscribed_homes
        if not homes:
            raise UsageUnavailable("No subscribed Codex profiles")
    explicit = os.environ.get("CODEX_ACCOUNT", "auto")
    if explicit != "auto" and explicit not in homes:
        raise UsageUnavailable(f"The {explicit} profile is not subscribed")
    command = command_name(arguments)
    if command in MANAGEMENT and explicit == "auto":
        explicit = next(iter(homes))
        if command in CLOUD:
            print(f"[codex] Codex Cloud tasks use the {explicit} workspace.", file=sys.stderr)
    if explicit == "auto" and command in SESSION_STORE:
        return launch_session_store(arguments, settings)
    if explicit == "auto" and interactive(arguments):
        unsupported = "--no-daemon" if "--no-daemon" in options else option_without_remote(options)
        if not unsupported:
            return launch_automatic(arguments, settings)
        if command in ("resume", "fork"):
            # Automatic sessions are kept only by the shared server; a selected account's home has none of them.
            raise UsageUnavailable(f"Automatic sessions live on the shared server, which cannot {command} them "
                                   f"with {unsupported}; run it without that option")
        if unsupported != "--no-daemon":
            print(f"[codex] The shared server does not accept {unsupported}; this session runs on the account "
                  "selected below and is saved with that account's sessions, not the automatic ones.",
                  file=sys.stderr)
    if explicit != "auto":
        selected = explicit
    else:
        usages, observed_ids, unusable = {}, {}, []
        from service import running
        state = load()
        if state.get('upgrade_status') not in ('verifying_drain', 'draining') and running(state):
            # The supervisor checks again within the policy's interval, so a reading before that is current.
            state = subscribed_state(state, homes)
            current = (time.time() < state.get('next_check_at', 0) and not state.get('errors')
                       and set(homes).issubset(state.get('subscribed_profiles', homes)))
            if not current:
                state, current = wait_for_fresh_usage(state)
                state = subscribed_state(state, homes)
            if current:
                for name, info in state.get('accounts', {}).items():
                    if name not in state.get('errors', {}) and info.get('account_id'):
                        usages[name] = info['used_percent']
                        observed_ids[name] = info['account_id']
                unusable = list(state.get('reauthentication_required', []))
                if not usages and state.get('errors'):
                    raise UsageUnavailable('Fresh profile usage is unavailable')
        if not usages:
            usages = direct_usages(state, settings, observed_ids=observed_ids, unusable=unusable)
        homes = settings.subscribed_homes
        summary = ", ".join([*(f"{name} {used:g}% used" for name, used in usages.items() if name in homes),
                             *(f"{name} needs sign-in" for name in unusable if name in homes)])
        selected = choose(usages, policy=settings.policy, unusable=unusable)
    home = settings.subscribed_homes.get(selected)
    if home is None:
        raise UsageUnavailable(f"The {selected} profile is not subscribed")
    if explicit == "auto":
        if observed_ids.get(selected) != credentials(home)['chatgptAccountId']:
            raise UsageUnavailable('Workspace changed after the usage check')
        print(f"[codex] {summary}; selected {selected}", file=sys.stderr)
    needs_login = command in SELECTED or interactive(arguments)
    if not local_provider and needs_login and not (home / "auth.json").is_file():
        raise UsageUnavailable(f"Saved {selected} login is missing")
    environment = dict(os.environ, CODEX_HOME=str(home))
    os.execve(str(BINARY), [str(BINARY), *arguments], environment)
