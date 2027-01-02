"""Deny Claude Code's rm, unlink, find -delete and mv outside the temp folders, side project plans and worktrees so that the user runs them with `!`."""

import json
import os
from pathlib import Path
import re
import sys
import tempfile

from permissions import ASSIGNMENT, SHELLS, command_positions, is_separator, shell_tokens, split_heredocs


CHANGERS = {"mv", "rm", "unlink"}
GUARDED = re.compile(r"\b(?:rm|unlink|mv|find)\b")
DIRECTORY_CHANGERS = {"cd", "popd", "pushd"}
DECLARERS = {"declare", "export", "local", "readonly", "typeset"}
FIND_ACTIONS = {"-exec", "-execdir", "-ok", "-okdir"}
FIND_OPTIONS = {"-E", "-H", "-L", "-P", "-X", "-d", "-s", "-x"}
FIND_GROUPS = {"!", "(", ")"}
REDIRECTION = re.compile(r"[&<>]*[<>][&<>|]*")
VARIABLE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
GLOB = re.compile(r"[*?\[]")
TEMP_ROOTS = {os.path.realpath(path) for path in ("/tmp", tempfile.gettempdir(), os.path.expanduser("~/plans/temp"))}
SIDE_PROJECTS = Path(__file__).resolve().parents[2] / "private/codex/hooks/side-projects"
WORKTREE_ENTRY = re.compile(r"(?P<worktree>[^/]+/\.worktrees/[^/]+)/(?P<entry>[^/]+)(?:/.*)?")
ENVIRONMENT = {name: os.environ[name] for name in ("HOME", "TMPDIR") if name in os.environ}
UNKNOWN = "(실행할 때 정해짐)"
REASON = (
    "막은 대상: {targets}. rm, unlink, find -delete, mv는 /tmp, $TMPDIR, 세션 scratchpad, ~/plans/temp, "
    "~/plans/{{사이드 프로젝트}}*, worktree 안만 됩니다. 실행 시 정해지는 경로(변수, $(...), xargs, cd 뒤 상대 경로)는 절대 경로 그대로 재시도하세요. "
    "worktree는 git worktree remove. 그 밖이면 경로와 이유를 알려 사용자가 `! <명령>`으로 직접 실행하게 하고 기다리지 말고 남은 일을 하세요."
)


def main():
    payload = json.load(sys.stdin)
    command = payload["tool_input"].get("command", "")
    if not GUARDED.search(command):
        return
    targets = blocked_targets(command, payload["cwd"])
    if targets:
        reason = REASON.format(targets=", ".join(targets))
        decision = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
        print(json.dumps({"hookSpecificOutput": decision}, ensure_ascii=False))


def blocked_targets(command, cwd, variables=ENVIRONMENT):
    """Return the words naming what rm, unlink, find -delete and mv would change outside a temp folder."""
    try:
        tokens = shell_tokens(command)
    except ValueError:
        tokens = command.split()
    bodies = split_heredocs(command)[1]
    blocked, scopes, segment, groups = [], [], [], 0
    for token in [*tokens, ";"]:
        if is_find_word(segment, token, groups):
            groups += {"(": 1, ")": -1}.get(token, 0)
            segment.append(token)
        elif is_separator(token):
            blocked += segment_targets(segment, cwd, variables, bodies)
            cwd, variables = after_segment(segment, cwd, variables)
            for mark in token:
                if mark == "(":
                    scopes.append((cwd, variables))
                elif mark == ")" and scopes:
                    cwd, variables = scopes.pop()
            segment, groups = [], 0
        else:
            segment.append(token)
    return blocked


def is_find_word(segment, token, groups):
    """Tell whether a token the shell lexer splits off belongs to the find expression being read."""
    if token not in ("(", ")", ";") or not runs_find(segment):
        return False
    if token == ";":
        starts = [index for index, word in enumerate(segment) if word in FIND_ACTIONS]
        ends = [index for index, word in enumerate(segment) if word in (";", "+")]
        return bool(starts) and (not ends or starts[-1] > ends[-1])
    return token == "(" or groups > 0


def runs_find(words):
    return any(Path(words[index]).name == "find" for index in command_positions(words))


def segment_targets(words, cwd, variables, bodies):
    words = words[:next((index for index, word in enumerate(words) if word.startswith("#")), len(words))]
    blocked = []
    for word in words:
        if "$(" in word or "`" in word:
            blocked += blocked_targets(word.replace("$(", "\n").replace("`", "\n"), cwd, variables)
    for index in command_positions(words):
        name, rest = Path(words[index]).name, words[index + 1:]
        if name in SHELLS:
            return blocked + nested_targets([*rest, *(bodies if "<<" in rest else [])], cwd)
        if name in CHANGERS and "xargs" in (Path(word).name for word in words[:index]):
            return blocked + [f"xargs {name}{UNKNOWN}"]
        if name in CHANGERS:
            return blocked + outside(operands(without_redirections(rest)), cwd, variables)
        if name == "find":
            return blocked + find_targets(without_redirections(rest), cwd, variables)
    return blocked


def nested_targets(texts, cwd):
    blocked = []
    for text in texts:
        blocked += blocked_targets(text, cwd)
    return blocked


def find_targets(args, cwd, variables):
    start = next((index for index, word in enumerate(args) if word not in FIND_OPTIONS), len(args))
    roots = []
    for word in args[start:]:
        if word.startswith("-") or word in FIND_GROUPS:
            break
        roots.append(word)
    expression = args[start + len(roots):]
    blocked, changes = [], "-delete" in expression
    for index, word in enumerate(expression):
        if word not in FIND_ACTIONS:
            continue
        action = expression[index + 1:]
        ends = [position for position, part in enumerate(action) if part in (";", "+")]
        action = action[:ends[0]] if ends else action
        name = Path(action[0]).name if action else ""
        if name in CHANGERS:
            changes = True
            blocked += outside([operand for operand in operands(action[1:]) if operand != "{}"], cwd, variables)
        elif name in SHELLS:
            blocked += nested_targets(action[1:], cwd)
    return blocked + (outside(roots or ["."], cwd, variables) if changes else [])


def operands(args):
    words, options = [], True
    for word in args:
        if options and word == "--":
            options = False
        elif options and word.startswith("--target-directory="):
            words.append(word.partition("=")[2])
        elif not (options and word.startswith("-") and word != "-"):
            words.append(word)
    return words


def outside(words, cwd, variables):
    blocked = []
    for word in words:
        path = target_path(word, cwd, variables)
        if path is None:
            blocked.append(word + UNKNOWN)
        elif not (is_inside_temp(path) or is_side_project_plan(path) or is_inside_worktree(path)):
            blocked.append(word)
    return blocked


def is_inside_temp(path):
    return any(path.startswith(root + os.sep) for root in TEMP_ROOTS)


def is_side_project_plan(path):
    """Tell whether the path is in a ~/plans folder whose name starts with a name listed in SIDE_PROJECTS."""
    projects = SIDE_PROJECTS.read_text().split() if SIDE_PROJECTS.is_file() else []
    plans = os.path.realpath(os.path.expanduser("~/plans"))
    return os.path.relpath(path, plans).startswith(tuple(projects))


def is_inside_worktree(path):
    """Tell whether the path is below a linked worktree in ~/*/.worktrees and cannot be its .git file."""
    home = os.path.realpath(os.path.expanduser("~"))
    match = WORKTREE_ENTRY.fullmatch(os.path.relpath(path, home))
    if match is None or not os.path.isfile(os.path.join(home, match["worktree"], ".git")):
        return False
    entry = match["entry"].casefold()  # The Mac file system ignores case, so .GIT is the same file.
    return entry != ".git" and not (entry.startswith(".") and GLOB.search(entry))


def target_path(word, cwd, variables):
    """Return the real path the word names, or None when the shell decides it while running."""
    text = expanded(word, variables)
    if text is None or "{" in text:
        return None
    if text.startswith("~"):
        if text != "~" and not text.startswith("~/"):
            return None
        text = os.path.expanduser(text)
    if not os.path.isabs(text):
        if cwd is None:
            return None
        text = os.path.join(cwd, text)
    head, name = os.path.split(text)
    if GLOB.search(head):
        return None
    if name in ("", ".", ".."):
        return os.path.realpath(text)
    # rm and mv act on a symbolic link itself, so only the folders above it are resolved.
    return os.path.join(os.path.realpath(head), name)


def expanded(word, variables):
    names = [match[1] or match[2] for match in VARIABLE.finditer(word)]
    if "`" in word or any(variables.get(name) is None for name in names):
        return None
    text = VARIABLE.sub(lambda match: variables[match[1] or match[2]], word)
    return None if "$" in text else text


def without_redirections(words):
    kept, target = [], False
    for index, word in enumerate(words):
        if target:
            target = False
        elif REDIRECTION.fullmatch(word):
            target = True
        elif not (word.isdigit() and index + 1 < len(words) and REDIRECTION.fullmatch(words[index + 1])):
            kept.append(word)
    return kept


def after_segment(words, cwd, variables):
    """Return the working folder and variables the shell keeps after running the words."""
    if any(Path(words[index]).name in DIRECTORY_CHANGERS for index in command_positions(words)):
        cwd = None
    names = words[1:] if words and words[0] in DECLARERS else words
    if not names or not all(ASSIGNMENT.match(word) for word in names):
        return cwd, variables
    assigned = dict(variables)
    for word in names:
        name, _, value = word.partition("=")
        assigned[name] = expanded(value, assigned)
    return cwd, assigned


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError) as error:
        print("rm and mv targets could not be checked: " + str(error), file=sys.stderr)
        sys.exit(2)
