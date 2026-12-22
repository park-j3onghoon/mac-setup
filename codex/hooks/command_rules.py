"""Deny Bash commands that the rules forbid: rewriting commits, restarting the adb server
and dry-running a gitploy deployment."""

import json
import os
from pathlib import Path
import re
import sys

from permissions import SHELLS, command_positions, is_separator, shell_tokens, split_heredocs


GUARDED = re.compile(r"\b(?:rebase|reset|squash|kill-server|start-server|gitploy)\b")
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--config-env", "--git-dir", "--namespace", "--work-tree"}
REBASE_EXITS = {"--abort", "--quit", "--show-current-patch"}
NEW_COMMITS_ONLY = (
    "이미 만든 커밋을 다시 쓰는 명령입니다({command}). 커밋은 새 커밋으로 쌓습니다. "
    "고칠 것은 새 커밋으로 남기고, 원격 기본 브랜치는 git merge로 받으세요. 스테이징만 내리려면 "
    "git reset -- <파일>을 쓰세요. 꼭 필요하면 사용자가 `! <명령>`으로 직접 실행합니다."
)
ADB_WAIT_ONLY = (
    "adb server를 직접 내리거나 띄우지 않습니다({command}). 다른 세션이 쓰는 연결까지 끊깁니다"
    "(~/.claude/skills/phone-test/SKILL.md). python3 -I -B ~/.claude/skills/phone-test/adb_wait.py --sdk <SDK> "
    "--timeout <초>로 기다리면 필요할 때 이 도구가 server를 다시 띄웁니다."
)

NO_DRY_RUN = (
    "gitploy에는 시험 배포가 없습니다({command}). --dry-run을 무시하고 실제로 배포한 버전이 있습니다. "
    "배포 전 확인은 gitploy config <owner>/<repo>로 환경 설정을 읽고, 실제 배포는 --dry-run 없이 승인받은 대상에만 하세요."
)


def main():
    payload = json.load(sys.stdin)
    reason = denied_reason(payload["tool_input"].get("command", ""), payload["cwd"])
    if reason:
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
        print(json.dumps({"hookSpecificOutput": decision}, ensure_ascii=False))


def denied_reason(command, cwd):
    """Return why the command line is denied, checking each command it runs separately."""
    if not GUARDED.search(command):
        return None
    try:
        tokens = shell_tokens(command)
    except ValueError:
        tokens = command.split()
    bodies = split_heredocs(command)[1]
    segment = []
    for token in [*tokens, "\n"]:
        if not is_separator(token):
            segment.append(token)
            continue
        reason = segment_reason(segment, bodies, cwd)
        if reason:
            return reason
        segment = []
    return None


def segment_reason(words, bodies, cwd):
    for word in words:
        if "$(" in word or "`" in word:
            reason = denied_reason(word.replace("$(", "\n").replace("`", "\n"), cwd)
            if reason:
                return reason
    for index in command_positions(words):
        name, args = Path(words[index]).name, words[index + 1:]
        if name in SHELLS:
            nested = (denied_reason(text, cwd) for text in [*args, *(bodies if "<<" in args else [])])
            return next(filter(None, nested), None)
        if name == "adb" and {"kill-server", "start-server"} & set(args):
            return ADB_WAIT_ONLY.format(command=" ".join(words[index:]))
        if name == "gitploy" and any(word.split("=")[0] == "--dry-run" for word in args):
            return NO_DRY_RUN.format(command=" ".join(words[index:]))
        if name == "git" and rewrites_commits(args, cwd):
            return NEW_COMMITS_ONLY.format(command=" ".join(words[index:]))
    return None


def rewrites_commits(args, cwd):
    args = list(args)
    while args and args[0].startswith("-"):
        if args.pop(0) in GIT_OPTIONS_WITH_VALUE:
            args = args[1:]
    subcommand, options = (args[0], args[1:]) if args else ("", [])
    if subcommand == "rebase":
        return not REBASE_EXITS & set(options)
    if subcommand == "merge":
        return "--squash" in options
    return subcommand == "reset" and moves_branch(options, cwd)


def moves_branch(options, cwd):
    """Tell a reset to another commit from one that only takes files out of the index."""
    if "--" in options[:-1]:
        return False
    operands = [word for word in options if not word.startswith("-")]
    if len(operands) != 1 or operands[0] in ("HEAD", "@"):
        return False
    return not os.path.lexists(os.path.join(cwd, operands[0]))


if __name__ == "__main__":
    main()
