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
EVIDENCE = {"기능": "합의한 변경", "버그": "재현과 수정", "리팩터링": "동작 보존",
            "성능": "측정 차이", "도구": "도구 변경", "문서": "문서 범위"}
DESIGN = ("전체 탐색", "시스템 설계", "데이터 수명")
QUALITY = ("전체 검토", "시스템 검증", "데이터 검증", "리팩터링 판정")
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


def section(path: Path, heading: str, keys: tuple[str, ...], *, exclusive: bool = False) -> dict[str, str]:
    text = path.read_text()
    headers = list(re.finditer(r"^## " + re.escape(heading) + r"[ \t]*$", text, re.M))
    if len(headers) != 1:
        raise ValueError(f"{path}에 '## {heading}' 절을 하나만 두세요.")
    body = re.split(r"^#{1,2} ", text[headers[0].end():], maxsplit=1, flags=re.M)[0]
    if exclusive and set(re.findall(r"^- ([^:\n]+):", body, re.M)).difference(keys):
        raise ValueError(f"{heading}에 한 목적의 커밋 제목과 검증 근거만 적으세요.")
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
    if fields["작업 종류"] not in (*EVIDENCE, "정리"):
        raise ValueError("작업 종류를 기능, 버그, 성능, 리팩터링, 도구, 문서 중에서 정하세요.")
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


def install(separate: bool) -> None:
    hooks = Path(".git/hooks")
    if not CHECK.is_file() or not os.access(HERE, os.X_OK) or Path(git("rev-parse", "--git-path", "hooks")).resolve() != hooks.resolve():
        raise ValueError("프로젝트 검사 파일과 기존 Git hooksPath를 확인하세요.")
    settings = STATE / "project.json"
    config = project() if settings.exists() else {}
    separate = separate or config.get("separate_changes", False)
    names = HOOKS + ("commit-msg",) if separate else HOOKS
    for name in names:
        dest = hooks / name
        if os.path.lexists(dest) and dest.resolve() != HERE:
            raise ValueError(f"기존 훅을 보존했습니다. 먼저 {dest}을 확인하세요.")
    hooks.mkdir(exist_ok=True)
    STATE.mkdir(exist_ok=True)
    for folder in ("tasks", "proofs"):
        (STATE / folder).mkdir(exist_ok=True)
    if not config:
        branch = git("branch", "--show-current")
        if not branch:
            raise ValueError("작업 브랜치에서 설치하세요.")
        config = {"branch": branch, "initial": git("rev-parse", "HEAD"),
                  "origin": digest(git("remote", "get-url", "--push", "origin"))}
    if separate:
        config["separate_changes"] = True
    save(settings, config)
    for name in names:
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


def design(plan: Path, kind: str) -> str:
    if kind == "문서":
        return ""
    details = section(plan, "설계 점검", DESIGN)
    if len(set(details.values())) != len(details):
        raise ValueError("전체 탐색, 시스템 설계, 데이터 수명에 각 근거를 남기세요.")
    return digest(json.dumps(details))


def check_plan_kind(plan: Path, criteria: str, initial: str) -> None:
    # 등록을 해제해도 이전 커밋과 연결된 기준과 검토 기록을 덮어쓸 수 없다.
    for row in git("log", "--format=%P %T", initial + "..HEAD").splitlines():
        proof = STATE / "proofs" / (row.replace(" ", "-") + ".json")
        if not proof.is_file():
            continue
        previous = json.loads(proof.read_text())
        if previous["plan"] == str(plan):
            if previous["criteria"] != criteria:
                raise ValueError("이미 커밋한 계획의 작업 기준입니다. 다른 목적은 별도 폴더의 계획으로 분리하세요.")
            return


def inspection(task: dict, parent: str, paths: set[str]) -> str:
    if paths != set(task["paths"]):
        raise ValueError("한 커밋의 실제 변경 파일만 정확히 등록하세요. " + HELP)
    # --only 커밋에 들어가지 않는 다른 작업의 스테이징 내용은 제외한다.
    delta = git("diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z", parent, "--", *sorted(paths))
    return "커밋 점검 " + digest(parent + delta)


def inspect(plan: Path) -> None:
    task = next((item for item in tasks() if item["plan"] == str(plan)), None)
    if not task or "kind" not in task:
        raise ValueError("작업 분리 검사를 설치하고 변경 파일을 등록하세요. " + HELP)
    parent = git("rev-parse", "HEAD")
    paths = set(task["paths"])
    require_task(paths)
    staged = changed_files(parent, git("write-tree")).intersection(paths)
    heading = inspection(task, parent, staged)
    print(git("diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-renames", parent, "--", *sorted(paths)))
    if parent != git("rev-parse", "HEAD") or heading != inspection(task, parent, staged):
        raise ValueError("점검 중 변경이 생겼습니다. 다시 확인하세요.")
    kind = task["kind"]
    print(f"\n## {heading}\n- 커밋 제목: [{kind}] <한 목적만 기술>\n- {EVIDENCE[kind]}: <실제 차이와 검증 근거>")


def review_commit(task: dict, heading: str) -> dict:
    kind = task["kind"]
    path = Path(task["plan"]).with_name("review-log.md")
    if not path.is_file() or "## " + heading not in path.read_text():
        raise ValueError(f"gate.py inspect로 이번 차이를 확인하고 {path}에 '## {heading}' 점검을 남기세요.")
    fields = section(path, heading, ("커밋 제목", EVIDENCE[kind]), exclusive=True)
    title = fields["커밋 제목"]
    prefix = f"[{kind}] "
    if not title.startswith(prefix) or not title[len(prefix):].strip() or "<" in title or any(
            f"[{label}]" in title[len(prefix):] for label in EVIDENCE):
        raise ValueError(f"커밋 제목은 {prefix}로 시작하고 한 목적만 담으세요.")
    return {"heading": heading, "title": title, "evidence": digest(json.dumps(fields))}


def check_record(task: dict) -> None:
    if "kind" in task and review_commit(task, task["review"]["heading"]) != task["review"]:
        raise ValueError("커밋 점검 당시의 근거를 확인하세요.")


def check_title(task: dict, title: str) -> None:
    if "kind" in task and task["review"]["title"] != title:
        raise ValueError("확인한 커밋 제목과 다릅니다. 다른 목적의 변경은 별도 계획과 커밋으로 분리하세요.")


def check_snapshot(paths: set[str], kind: str, parent: str = "") -> None:
    with tempfile.TemporaryDirectory(prefix="app-develop-") as folder:
        root = Path(folder) / "source"
        env = os.environ.copy()
        if parent:
            env["GIT_INDEX_FILE"] = str(Path(folder) / "index")
            subprocess.run(["git", "read-tree", parent], env=env, check=True)
        subprocess.run(["git", "checkout-index", "--all", "--prefix=" + str(root) + "/"], env=env, check=True)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        clean["APP_DEVELOP_KIND"] = kind
        subprocess.run([sys.executable, "-I", "-B", str(CHECK), *sorted(paths)],
                       cwd=root, env=clean, check=True)


def register(plan: Path, files: list[str]) -> None:
    config = project()
    plan = plan.resolve(strict=True)
    if plan.is_relative_to(Path.cwd()) or not files:
        raise ValueError("저장소 밖의 계획과 변경할 파일을 지정하세요.")
    criteria = brief(plan)
    kind = criteria["작업 종류"]
    if kind == "정리":
        kind = "리팩터링"
    names = set()
    for name in files:
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or path.is_dir() or path.parts[0] == ".git" or not path.resolve().is_relative_to(Path.cwd()):
            raise ValueError("저장소 안의 개별 파일 경로가 필요합니다. " + name)
        names.add(str(path))
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for task in tasks():
            if task["plan"] == str(plan) and task.get("kind", kind) != kind:
                raise ValueError("진행 중인 작업의 종류를 바꿀 수 없습니다. 다른 목적은 별도 계획으로 분리하세요.")
            if task["plan"] != str(plan) and names.intersection(active_files(task)):
                raise ValueError("먼저 등록한 작업과 범위가 겹칩니다. " + task["plan"])
        key = digest(str(plan))
        record = dict(plan=str(plan), base=git("rev-parse", "HEAD"),
                      paths=sorted(names), criteria=digest(json.dumps(criteria)))
        if config.get("separate_changes"):
            check_plan_kind(plan, record["criteria"], config["initial"])
            record.update(kind=kind, design=design(plan, kind))
        save(STATE / "tasks" / (key + ".json"), record)
    print(f"작업 기준 등록 완료. {plan} ({len(names)}개 경로)")


def require_task(names: set[str]) -> dict:
    config = project()
    for task in tasks():
        if names and names.issubset(task["paths"]) and names.issubset(active_files(task)):
            criteria = brief(Path(task["plan"]))
            if task["criteria"] != digest(json.dumps(criteria)):
                raise ValueError("등록 후 작업 기준이 변경됐습니다. " + HELP)
            if config.get("separate_changes"):
                if "kind" not in task or design(Path(task["plan"]), task["kind"]) != task["design"]:
                    raise ValueError("설계 점검을 보완하고 다시 등록하세요. " + HELP)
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
    proof = task.copy()
    kind = task.get("kind", "")
    if kind:
        if (Path(".git/hooks") / "commit-msg").resolve() != HERE:
            raise ValueError("commit-msg 훅을 확인하고 분리 검사를 다시 설치하세요.")
        heading = inspection(task, parent, paths)
        proof["review"] = review_commit(task, heading)
    if kind == "리팩터링":
        print("리팩터링 전 검사", parent[:12], flush=True)
        check_snapshot(paths, kind, parent)
    check_snapshot(paths, kind)
    if parent != git("rev-parse", "HEAD") or tree != git("write-tree") or task != require_task(paths):
        raise ValueError("검사 중 커밋 대상이 바뀌었습니다. 다시 검사하세요.")
    check_record(proof)
    save(STATE / "proofs" / f"{parent}-{tree}.json", proof)
    print("커밋 검사 통과", tree[:12])


def verified_change(commit: str) -> tuple[str, dict]:
    parents = git("show", "-s", "--format=%P %T", commit).split()
    if len(parents) != 2:
        raise ValueError("검증하지 않은 이력이나 병합 커밋이 포함됐습니다.")
    parent, tree = parents
    proof = STATE / "proofs" / f"{parent}-{tree}.json"
    if not proof.is_file():
        raise ValueError("검증 기록이 없는 커밋이 포함됐습니다. " + commit[:12])
    task = json.loads(proof.read_text())
    if "kind" in task:
        check_title(task, git("show", "-s", "--format=%s", commit))
    return parent, task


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
    required = REVIEW
    if "kind" in task:
        if design(plan, task["kind"]) != task["design"]:
            raise ValueError("커밋에서 확인한 시스템 설계와 데이터 수명을 대조하세요.")
        check_record(task)
        if task["kind"] != "문서":
            required += QUALITY
    report = section(plan.with_name("review-log.md"), "최종 판정", required)
    if "전체 검토" in report:
        if len(set(report[k] for k in QUALITY)) != len(QUALITY):
            raise ValueError("전체 검토와 설계, 데이터, 리팩터링 근거를 각각 남기세요.")
        verdict, _, reason = report["리팩터링 판정"].partition(" ")
        allowed = ("완료",) if task["kind"] == "리팩터링" else ("유지", "분리")
        if verdict not in allowed or not reason.strip():
            raise ValueError(f"이 작업의 리팩터링 판정은 {' 또는 '.join(allowed)}와 근거를 적으세요.")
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
            check_record(task)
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
                           "채우고 사용자 결정만 하나씩 묻는다. 기능, 버그, 리팩터링은 별도 단계로 다룬다. "
                           "편집 전 gate.py start로 파일을 등록한다. 분리 검사는 gates.md의 inspect와 전후 점검을 따른다. "
                           "조회와 설계는 그대로 진행한다.")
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
    if hook == "commit-msg":
        path = STATE / "proofs" / f"{git('rev-parse', 'HEAD')}-{git('write-tree')}.json"
        check_title(json.loads(path.read_text()), Path(sys.argv[1]).read_text().partition("\n")[0])
        return
    if hook == "pre-push":
        check_push(*sys.argv[1:])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("install").add_argument("--separate-changes", action="store_true")
    for name in ("assistant", "status"):
        actions.add_parser(name)
    for name in ("finish", "release", "inspect"):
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
        install(args.separate_changes)
    elif args.action == "inspect":
        inspect(args.plan.resolve(strict=True))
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
        config = project()
        print("브랜치", config["branch"])
        if config.get("separate_changes"):
            print("작업 분리 검사 적용. 등록 → 변경 후 git add → gate.py inspect → 커밋 → gate.py finish")
        for task in tasks():
            print(task["plan"], task["base"][:12], task.get("kind", "기존 등록"), *sorted(active_files(task)), sep="\n  ")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"작업 검사 실패. {error}")
