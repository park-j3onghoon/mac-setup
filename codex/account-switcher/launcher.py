#!/usr/bin/env python3
"""Launch Codex with company-first account selection at the usage threshold in the local settings.

바로 실행하는 경로(명시한 CODEX_HOME, --version 등)는 계정을 고르는 모듈(account_launch)을 불러오기 전에 끝낸다.
그 import가 이 경로에도 CPU 약 15ms를 더했다(12-01 점검 P-071 측정).
"""

import fcntl
import os
from pathlib import Path
import shlex
import sys

from base import BINARY, RUNTIME, UsageUnavailable
from filelimit import raise_file_limit


def main(arguments):
    raise_file_limit()
    own = without_cmux_hooks(arguments)
    arguments = [*with_permission_filter(arguments[:len(arguments) - len(own)]), *own]
    if own == ["update"]:
        from account_launch import update_clis
        RUNTIME.mkdir(mode=0o700, exist_ok=True)
        with (RUNTIME / "cli-update.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("[update] Another CLI update is running.", file=sys.stderr)
                return 1
            return update_clis()
    if own == ["--account-status"]:
        from account_launch import load_settings, show_status
        return show_status(load_settings())
    if own == ["--account-stop"]:
        from service import stop_service
        pid = stop_service()
        print("[codex] Automatic switching stopped; running `codex` starts it again. "
              + (f"The shared server (pid {pid}) exits after its running turns finish." if pid else
                 "No shared server was running."))
        return 0
    if len(own) == 2 and own[0] == '--account-register':
        from account_launch import register_profile
        return register_profile(own[1])
    # An explicit CODEX_HOME wins. Automatic sessions' shells inherit the shared server's home, which
    # holds no login, so codex run there chooses an account like any other.
    if os.environ.get("CODEX_HOME") and Path(os.environ["CODEX_HOME"]) != RUNTIME:
        os.execv(str(BINARY), [str(BINARY), *arguments])
    options = arguments[:arguments.index("--")] if "--" in arguments else arguments
    local_provider = any(arg in ('--oss', '--local-provider') or arg.startswith('--local-provider=') for arg in options)
    if (local_provider and os.environ.get('CODEX_ACCOUNT', 'auto') == 'auto'
            or any(arg in ("--help", "-h", "--version", "-V", "--remote") or arg.startswith("--remote=")
                   for arg in options)):
        # These run without choosing an account, so they must not keep the shared server's home that an
        # automatic session's shell inherited; they use the home a plain terminal would.
        environment = {name: value for name, value in os.environ.items() if name != "CODEX_HOME"}
        os.execve(str(BINARY), [str(BINARY), *arguments], environment)
    from account_launch import launch
    return launch(arguments, options, local_provider)


def without_cmux_hooks(arguments):
    # cmux 0.64.22's codex wrapper (cmux-codex-wrapper) takes a first argument it does not know as a
    # session start and prepends these hook options to it.
    rest = list(arguments)
    while rest:
        if rest[0] == "--dangerously-bypass-hook-trust":
            del rest[0]
        elif rest[:2] == ["--enable", "hooks"]:
            del rest[:2]
        elif rest[0] == "-c" and len(rest) > 1 and rest[1].startswith("hooks."):
            del rest[:2]
        else:
            break
    return rest


def with_permission_filter(cmux_options):
    # cmux 0.64.22는 PermissionRequest 훅을 받으면 자동 검토(auto_review)가 판단할 요청도 "Codex needs input"으로 띄우므로
    # 그 훅 명령을 검토자 필터 뒤로 옮긴다. cmux는 훅 명령을 TOML 리터럴 문자열 command='''<스크립트 경로>'''로 쓴다.
    # 실행 중인 세션은 시작할 때의 필터 경로를 계속 쓴다. 그 파일을 열 수 없으면 Python이 종료 코드 2를 내고 Codex 0.174.0은
    # 그것을 승인 거절로 읽으므로, 그때는 cmux 훅을 바로 부른다.
    permission_filter = Path(__file__).resolve().parents[2] / "cmux" / "codex-permission-filter.py"
    command = ("command='''sh -c '[ -r \"$0\" ] && exec /usr/bin/python3 \"$0\" \"$@\"; exec \"$@\"' "
               f"{shlex.quote(str(permission_filter))} ")
    return [option.replace("command='''", command, 1) if option.startswith("hooks.PermissionRequest=") else option
            for option in cmux_options]


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (UsageUnavailable, OSError) as error:
        print(f"[codex] {error}", file=sys.stderr)
        print("[codex] No automatic launch. To choose explicitly: "
              "CODEX_ACCOUNT=company codex or CODEX_ACCOUNT=personal codex", file=sys.stderr)
        raise SystemExit(2)
