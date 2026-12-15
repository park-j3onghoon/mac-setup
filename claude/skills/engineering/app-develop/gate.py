#!/usr/bin/env python3
"""등록한 저장소에서 작업 기준과 실제로 커밋할 내용을 대조한다."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve()
STATE = Path(".git/app-develop")
CHECK = Path("tools/check-change.py")
HOOKS = ("pre-commit", "pre-push")
BRIEF = ("작업 종류", "실기기 확인", "목적", "현재 상황", "기대 동작", "예외와 유지 조건", "검증 방법", "완료 범위", "결정 대기")
REVIEW = ("대상 커밋", "리뷰", "비교 근거", "실기기")
HELP = ("app-develop의 작업 기준과 변경 경로를 확인하세요. 저장소 루트에서 "
        "python3 -I -B ~/.claude/skills/app-develop/gate.py start <plan.md> <변경 파일...>로 등록하세요.")


def git(*args: str) -> str:
    return subprocess.run(["git", "--literal-pathspecs", *args], check=True,
                          stdout=subprocess.PIPE, text=True).stdout.rstrip("\n")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def save(path: Path, value: dict) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as output:
        json.dump(value, output, ensure_ascii=False)
    os.replace(output.name, path)


def section(path: Path, heading: str, keys: tuple[str, ...]) -> dict[str, str]:
    text = path.read_text()
    headers = list(re.finditer(r"^## " + re.escape(heading) + r"[ \t]*$", text, re.M))
    if len(headers) != 1:
        raise ValueError(f"{path}에 '## {heading}' 절을 하나만 두세요.")
    body = re.split(r"^#{1,2} ", text[headers[0].end():], maxsplit=1, flags=re.M)[0]
    fields = {}
    for key in keys:
        values = re.findall(r"^- " + re.escape(key) + r":[ \t]*(.*)$", body, re.M)
        if len(values) != 1 or not values[0].strip():
            raise ValueError(f"{heading}의 '{key}' 항목을 한 줄로 채우세요.")
        value = values[0].strip()
        if re.fullmatch(r"(?i)todo.*|tbd.*|n/a|미정|미확인|추후|보류|해당 없음|없음|[-.?!…]+|<.*>|\{.*\}", value):
            if (key, value) not in (("결정 대기", "없음"), ("실기기", "해당 없음"), ("실기기 확인", "해당 없음")):
                raise ValueError(f"'{key}'에 실제 내용이 필요합니다.")
        fields[key] = value
    return fields


def brief(plan: Path) -> dict[str, str]:
    fields = section(plan, "작업 기준", BRIEF)
    if fields["완료 범위"] not in ("로컬 커밋", "push") or fields["결정 대기"] != "없음":
        raise ValueError("요청 범위와 이번 변경에 필요한 사용자 결정을 먼저 확인하세요.")
    if fields["작업 종류"] not in ("기능", "버그", "성능", "정리", "도구", "문서"):
        raise ValueError("작업 종류를 기능, 버그, 성능, 정리, 도구, 문서 중에서 정하세요.")
    if fields["실기기 확인"] not in ("필요", "해당 없음"):
        raise ValueError("실기기 확인이 필요한지 구분하세요.")
    evidence = {"버그": "bug-verify.md", "성능": "perf-compare.md"}.get(fields["작업 종류"])
    if evidence:
        path = plan.with_name(evidence)
        if not path.is_file() or not path.read_text().strip():
            raise ValueError(f"수정 전 재현이나 측정 결과를 {path}에 남기세요.")
    if len(set(fields.values())) != len(fields):
        raise ValueError("작업 기준의 각 항목을 구체적으로 구분하세요.")
    return fields


def install() -> None:
    hooks = Path(".git/hooks")
    if not CHECK.is_file() or not os.access(HERE, os.X_OK) or Path(git("rev-parse", "--git-path", "hooks")).resolve() != hooks.resolve():
        raise ValueError("프로젝트 검사 파일과 기존 Git hooksPath를 확인하세요.")
    for name in HOOKS:
        dest = hooks / name
        if os.path.lexists(dest) and dest.resolve() != HERE:
            raise ValueError(f"기존 훅을 보존했습니다. 먼저 {dest}을 확인하세요.")
    hooks.mkdir(exist_ok=True)
    STATE.mkdir(exist_ok=True)
    for folder in ("tasks", "proofs"):
        (STATE / folder).mkdir(exist_ok=True)
    settings = STATE / "project.json"
    if settings.exists():
        project()
    else:
        branch = git("branch", "--show-current")
        if not branch:
            raise ValueError("작업 브랜치에서 설치하세요.")
        save(settings, {"branch": branch, "initial": git("rev-parse", "HEAD"),
                        "origin": digest(git("remote", "get-url", "--push", "origin"))})
    for name in HOOKS:
        if not (hooks / name).is_symlink():
            (hooks / name).symlink_to(HERE)
    print("설치됨", Path.cwd())


def project() -> dict:
    config = json.loads((STATE / "project.json").read_text())
    if config["branch"] != git("branch", "--show-current"):
        raise ValueError("등록한 브랜치에서 진행하세요. " + config["branch"])
    return config


def tasks() -> list[dict]:
    return [json.loads(path.read_text()) for path in (STATE / "tasks").glob("*.json")]


def active_files(task: dict) -> set[str]:
    names = set(task["paths"])
    if git("rev-parse", "HEAD") == task["base"]:
        return names
    changed = git("log", "--format=", "--no-renames", "--name-only", "-z", task["base"] + "..HEAD",
                  "--", *sorted(names))
    return names.difference(changed.split("\0"))


def register(plan: Path, files: list[str]) -> None:
    project()
    plan = plan.resolve(strict=True)
    if plan.is_relative_to(Path.cwd()) or not files:
        raise ValueError("저장소 밖의 계획과 변경할 파일을 지정하세요.")
    criteria = brief(plan)
    names = set()
    for name in files:
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or path.is_dir() or path.parts[0] == ".git" or not path.resolve().is_relative_to(Path.cwd()):
            raise ValueError("저장소 안의 개별 파일 경로가 필요합니다. " + name)
        names.add(str(path))
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for task in tasks():
            if task["plan"] != str(plan) and names.intersection(active_files(task)):
                raise ValueError("먼저 등록한 작업과 범위가 겹칩니다. " + task["plan"])
        key = digest(str(plan))
        save(STATE / "tasks" / (key + ".json"), dict(plan=str(plan), base=git("rev-parse", "HEAD"),
             paths=sorted(names), criteria=digest(json.dumps(criteria))))
    print(f"작업 기준 등록 완료. {plan} ({len(names)}개 경로)")


def require_task(names: set[str]) -> dict:
    project()
    for task in tasks():
        if names and names.issubset(task["paths"]) and names.issubset(active_files(task)):
            criteria = brief(Path(task["plan"]))
            if task["criteria"] != digest(json.dumps(criteria)):
                raise ValueError("등록 후 작업 기준이 변경됐습니다. " + HELP)
            return task
    raise ValueError(HELP + " 대상 " + ", ".join(sorted(names)[:5]))


def changed_files(parent: str, tree: str) -> set[str]:
    return set(git("diff", "--no-renames", "--name-only", "-z", parent, tree, "--").split("\0")) - {""}


def check_commit() -> None:
    parent = git("rev-parse", "HEAD")
    tree = git("write-tree")
    paths = changed_files(parent, tree)
    task = require_task(paths)
    subprocess.run(["git", "diff", "--check", parent, tree], check=True)
    # --only 커밋의 임시 인덱스에도 적용한다. 작업 트리의 다른 변경은 검사에 넣지 않는다.
    with tempfile.TemporaryDirectory(prefix="app-develop-") as folder:
        git("checkout-index", "--all", "--prefix=" + folder + "/")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run([sys.executable, "-I", "-B", str(CHECK), *sorted(paths)],
                       cwd=folder, env=env, check=True)
    if parent != git("rev-parse", "HEAD") or tree != git("write-tree") or task != require_task(paths):
        raise ValueError("검사 중 커밋 대상이 바뀌었습니다. 다시 검사하세요.")
    save(STATE / "proofs" / f"{parent}-{tree}.json", task)
    print("커밋 검사 통과", tree[:12])


def verified_change(commit: str) -> tuple[str, dict]:
    parents = git("show", "-s", "--format=%P %T", commit).split()
    if len(parents) != 2:
        raise ValueError("검증하지 않은 이력이나 병합 커밋이 포함됐습니다.")
    parent, tree = parents
    proof = STATE / "proofs" / f"{parent}-{tree}.json"
    if not proof.is_file():
        raise ValueError("검증 기록이 없는 커밋이 포함됐습니다. " + commit[:12])
    return parent, json.loads(proof.read_text())


def latest_commit(plan: Path) -> str:
    initial = project()["initial"]
    current = git("rev-parse", "HEAD")
    later = set()
    tip = None
    while current != initial:
        parent, task = verified_change(current)
        if task["plan"] == str(plan):
            tip = tip or current
            if not later:
                return tip
            if later.intersection(changed_files(parent, current)):
                raise ValueError("이후 다른 작업이 같은 파일을 바꿨습니다. 다시 검증하고 리뷰하세요.")
        elif not tip:
            later.update(changed_files(parent, current))
        current = parent
    if not tip:
        raise ValueError("이 작업에서 검사한 커밋이 없습니다.")
    return tip


def finish(plan: Path, head: str) -> None:
    _, task = verified_change(head)
    fields = brief(plan)
    if task["plan"] != str(plan) or task["criteria"] != digest(json.dumps(fields)):
        raise ValueError("이 커밋에서 검증한 작업과 기준을 확인하세요.")
    report = section(plan.with_name("review-log.md"), "최종 판정", REVIEW)
    expected = "통과" if fields["실기기 확인"] == "필요" else "해당 없음"
    if report["대상 커밋"] != head or report["리뷰"] != "통과" or report["실기기"] != expected:
        raise ValueError("이번 커밋의 리뷰와 비교, 실기기 확인 결과를 대조하세요.")


def check_push(remote: str, url: str) -> None:
    config = project()
    ref = "refs/heads/" + config["branch"]
    if remote != "origin" or digest(url) != config["origin"]:
        raise ValueError("등록한 origin으로만 push할 수 있습니다.")
    for row in sys.stdin:
        local_ref, head, target, base = row.split()
        if local_ref != ref or target != ref or head != git("rev-parse", "HEAD") or not base.strip("0"):
            raise ValueError("현재 브랜치와 원격 대상 및 기준 커밋을 확인하세요.")
        current = head
        tips = {}
        needs_approval = False
        while current != base:
            if current == config["initial"]:
                subprocess.run(["git", "merge-base", "--is-ancestor", base, current], check=True)
                needs_approval = True
                break
            parent, task = verified_change(current)
            plan = Path(task["plan"])
            tips.setdefault(plan, current)
            fields = brief(plan)
            if digest(json.dumps(fields)) != task["criteria"]:
                raise ValueError("커밋 후 작업 기준이 바뀌었습니다. " + current[:12])
            if fields["완료 범위"] != "push":
                needs_approval = True
            current = parent
        if not tips:
            raise ValueError("이번 작업의 검증된 커밋이 없습니다.")
        if needs_approval or len(tips) > 1:
            report = next(iter(tips)).with_name("review-log.md")
            if not report.is_file() or "## 추가 전송 승인" not in report.read_text():
                raise ValueError(f"완료 범위 밖의 이력입니다. {base}..{head}의 변경 목록을 보여 주고 사용자 승인을 확인하세요.")
            approval = section(report, "추가 전송 승인", ("전송 범위", "사용자 승인 근거", "검토 근거"))
            if approval["전송 범위"] != f"{base}..{head}":
                raise ValueError("승인된 커밋 범위와 다릅니다.")
        for plan, tip in tips.items():
            finish(plan, tip)


def remember_edits(session: str, task: dict, paths: set[str]) -> None:
    marker = STATE / session
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        edits = json.loads(marker.read_text()) if marker.exists() else {}
        record = edits.setdefault(task["plan"], {"base": git("rev-parse", "HEAD"), "files": []})
        record["files"] = sorted(paths.union(record["files"]))
        save(marker, edits)


def check_stop(cwd: Path, session: str, retry: bool) -> None:
    markers = [root / STATE / session for root in (cwd, *cwd.parents)]
    if not any(path.is_file() for path in markers):
        markers = list(cwd.glob(f"*/{STATE}/{session}"))
    pending = False
    for marker in markers:
        if not marker.is_file() or marker.is_symlink():
            continue
        root = marker.parents[2]
        if (root / ".git/hooks/pre-commit").resolve() != HERE:
            continue
        os.chdir(root)
        edits = json.loads(marker.read_text())
        marker.unlink()
        if retry:
            continue
        for plan, record in edits.items():
            if git("status", "--porcelain", "--", *record["files"]):
                pending = True
            elif git("log", "-1", "--format=%H", record["base"] + "..HEAD", "--", *record["files"]):
                try:
                    finish(Path(plan), latest_commit(Path(plan)))
                except (OSError, ValueError, subprocess.CalledProcessError):
                    pending = True
    if pending:
        reason = ("이번 편집의 미커밋 변경 또는 최종 판정 누락이 있습니다. 요청 범위 안에서 변경 파일과 "
                  "검사, 리뷰를 대조하고 gate.py finish로 확인하세요. 사용자 결정이나 기기 확인이 남으면 "
                  "미확인으로 보고하세요. 이 알림은 커밋, 외부 전송, 기기 사용이나 배포 승인이 아닙니다.")
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
    else:
        print("{}")


def assistant(data: dict) -> None:
    cwd = Path(data["cwd"]).resolve()
    event = data["hook_event_name"]
    session = "session-" + digest(data["session_id"]) if data.get("session_id") else None
    if event == "Stop":
        if session:
            check_stop(cwd, session, data.get("stop_hook_active", False))
        else:
            print("{}")
        return
    if event == "UserPromptSubmit":
        projects = [cwd, *cwd.parents]
        if not any((root / ".git").exists() for root in projects):
            prompt = data.get("prompt", "").casefold()
            projects.extend(p.parent for p in cwd.glob("*/.git")
                            if re.search(r"(?<![a-z0-9_-])" + re.escape(p.parent.name.casefold()) + r"(?![a-z0-9_-])", prompt))
        for root in projects:
            if (root / STATE / "project.json").is_file():
                message = ("구현 요청은 app-develop 절차로 처리한다. 사용자의 짧은 요청과 기존 계획에서 작업 기준을 "
                           "채우고 사용자 결정만 하나씩 묻는다. 편집 전 gate.py start로 파일을 등록한다. 조회와 설계는 그대로 진행한다.")
                print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": message}},
                                 ensure_ascii=False))
                return
        return
    if event != "PreToolUse":
        return
    tool = data["tool_name"]
    args = data["tool_input"]
    if tool == "apply_patch":
        files = re.findall(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", args["command"], re.M)
    elif tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        files = [args.get("file_path") or args.get("notebook_path")]
    else:
        return
    groups = {}
    for name in files:
        path = (cwd / name).resolve()
        for root in path.parents:
            if (root / STATE / "project.json").is_file():
                groups.setdefault(root, set()).add(str(path.relative_to(root)))
                break
    for root, paths in groups.items():
        os.chdir(root)
        try:
            task = require_task(paths)
            if session:
                remember_edits(session, task, paths)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny",
                              "permissionDecisionReason": str(error)}}, ensure_ascii=False))
            return


def main() -> None:
    os.umask(0o077)
    hook = Path(sys.argv[0]).name
    if hook == "pre-commit":
        check_commit()
        return
    if hook == "pre-push":
        check_push(*sys.argv[1:])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("install", "assistant", "status"):
        actions.add_parser(name)
    for name in ("finish", "release"):
        actions.add_parser(name).add_argument("plan", type=Path)
    start = actions.add_parser("start")
    start.add_argument("plan", type=Path)
    start.add_argument("files", nargs="+")
    args = parser.parse_args()
    if args.action == "assistant":
        assistant(json.load(sys.stdin))
        return
    if not Path(".git").is_dir() or git("rev-parse", "--show-prefix"):
        raise ValueError("저장소 루트에서 실행하세요.")
    if args.action == "install":
        install()
    elif args.action == "start":
        register(args.plan, args.files)
    elif args.action == "finish":
        plan = args.plan.resolve(strict=True)
        head = latest_commit(plan)
        finish(plan, head)
        print("완료 기록 확인", head[:12])
    elif args.action == "release":
        project()
        with (STATE / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            (STATE / "tasks" / (digest(str(args.plan.resolve())) + ".json")).unlink()
    else:
        print("브랜치", project()["branch"])
        for task in tasks():
            print(task["plan"], task["base"][:12], *sorted(active_files(task)), sep="\n  ")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"작업 검사 실패. {error}")
