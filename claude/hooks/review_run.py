"""Claude Code의 고정 diff 리뷰를 인계할 때 같은 실행을 이어 쓴다."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

PREFIX = "max review-scope:"
COMMAND = 'python3 -I -B ~/git/mac-setup/claude/hooks/review_run.py'
LEGACY = re.compile(
    r"^max\s+(\S+\.diff)\s+기준 커밋 ([\da-f]{7,40}),?\s+대상 커밋 ([\da-f]{7,40})\b"
    r".*?작업 디렉토리(?:\([^)]*\))?:?\s+(\S+)", re.S
)


def main():
    if len(sys.argv) > 1:
        update_review()
        return
    payload = json.load(sys.stdin)
    tool = payload["tool_input"]
    if tool.get("skill") != "code-review":
        return
    event = payload["hook_event_name"]
    try:
        scope = parse_scope(tool.get("args") or "")
        if scope is None:
            return
        if event == "PreToolUse":
            key = review_key(scope)
            with closing(connect()) as db, db:
                result = reserve(db, key, payload)
            print(json.dumps({"hookSpecificOutput": result}, ensure_ascii=False))
        else:
            with closing(connect()) as db, db:
                record_launch(db, payload)
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        message = f"리뷰 등록 확인 실패. 범위와 기존 실행을 확인하세요. {error}"
        if event != "PreToolUse":
            sys.exit(message)
        print(json.dumps({"hookSpecificOutput": dict(hookEventName=event, permissionDecision="deny",
                                                     permissionDecisionReason=message)}, ensure_ascii=False))


def parse_scope(args):
    if args.startswith(PREFIX):
        scope = json.loads(args[len(PREFIX):].split("\n", 1)[0])
        fields = ("repo", "base", "head", "purpose", "criteria", "approval")
        if not isinstance(scope, dict) or any(
            not isinstance(scope.get(field), str) or not scope[field].strip() for field in fields
        ):
            raise ValueError("Review scope requires " + ", ".join(fields))
        paths = scope.get("diff")
        if not isinstance(paths, list) or not paths or not all(isinstance(path, str) for path in paths):
            raise ValueError("Review scope requires diff paths")
        return scope
    match = LEGACY.match(args)
    if match:
        diff, base, head, repo = match.groups()
        return dict(repo=repo, base=base, head=head, diff=[diff], purpose="implementation",
                    criteria="standard", approval="default")
    return None


def review_key(scope):
    for field in ("base", "head"):
        if not re.fullmatch("[0-9a-f]{7,40}", scope[field]):
            raise ValueError(f"Invalid {field} commit")
    # 경로가 달라도 같은 클론의 worktree와 복사한 diff는 한 번만 검토한다.
    command = ["git", "-C", str(Path(scope["repo"]).expanduser()), "rev-parse", "--path-format=absolute",
               "--git-common-dir", scope["base"] + "^{commit}", scope["head"] + "^{commit}"]
    repo, base, head = subprocess.check_output(command, text=True, timeout=2).splitlines()
    patches = sorted(file_digest(Path(name).expanduser()) for name in scope["diff"])
    identity = [str(Path(repo).resolve()), base, head, patches, scope["purpose"], scope["criteria"], scope["approval"]]
    return sha256(json.dumps(identity).encode()).hexdigest()


def file_digest(path):
    if not path.is_file() or not path.stat().st_size:
        raise ValueError(f"Missing or empty review file: {path}")
    return sha256(path.read_bytes()).hexdigest()


def connect():
    folder = Path.home() / ".claude/state/review-runs"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "runs.sqlite3", timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS reviews (
        scope TEXT PRIMARY KEY, id TEXT UNIQUE, session TEXT, owner TEXT,
        launch TEXT, result TEXT, digest TEXT, failure TEXT)""")
    return db


def reserve(db, key, payload):
    db.execute("BEGIN IMMEDIATE")
    previous = db.execute("SELECT * FROM reviews WHERE scope=?", (key,)).fetchone()
    if previous and not previous["failure"]:
        if not previous["result"] or has_result(previous):
            return dict(hookEventName="PreToolUse", permissionDecision="deny",
                        permissionDecisionReason=describe(previous))
    run = payload["tool_use_id"]
    db.execute("""INSERT INTO reviews(scope,id,session,owner,launch) VALUES(?,?,?,?,?)
                  ON CONFLICT(scope) DO UPDATE SET id=excluded.id, session=excluded.session,
                  owner=excluded.owner, launch=excluded.launch, result=NULL, digest=NULL, failure=NULL""",
               (key, run, payload["session_id"], payload.get("agent_id", "main"), "실행 확인 전"))
    return dict(hookEventName="PreToolUse", additionalContext=(
        f"리뷰 호출 ID {run}. 인계에 이 ID를 남기세요. 결과를 별도 파일에 저장하고 "
        f"{COMMAND} complete {run} 결과파일 로 등록하세요. 시작 알림은 완료가 아닙니다."))


def has_result(row):
    try:
        return file_digest(Path(row["result"])) == row["digest"]
    except (ValueError, FileNotFoundError):
        return False


def describe(row):
    owner = f"리뷰 호출 {row['id']}, 세션 {row['session']}, 담당 {row['owner']}"
    if row["failure"]:
        return f"{owner}. 실패 또는 중단 확인. 다시 시작할 수 있습니다."
    if row["result"]:
        if has_result(row):
            return f"{owner}. 완료된 결과를 사용하세요. {row['result']}"
        return f"{owner}. 결과 파일이 바뀌었거나 없습니다. 다시 검토하세요."
    return (f"{owner}, {row['launch']}. 원래 실행 상태를 확인하고 결과를 기다리세요. "
            f"실패나 중단을 확인한 경우만 {COMMAND} failed {row['id']} '근거' 로 재시도를 여세요.")


def record_launch(db, payload):
    if payload["hook_event_name"] == "PostToolUseFailure":
        launch = "호출 오류, 실제 시작 여부 확인 필요"
    else:
        name = re.search(r"@code-review(?:-\d+)?\b", str(payload.get("tool_response", "")))
        launch = name[0] if name else "호출 반환, 결과 미확인"
    db.execute("UPDATE reviews SET launch=? WHERE id=?", (launch, payload["tool_use_id"]))


def update_review():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("status", "complete", "failed"))
    parser.add_argument("run")
    parser.add_argument("evidence", nargs="?")
    args = parser.parse_args()
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM reviews WHERE id=?", (args.run,)).fetchone()
        if not row:
            parser.error("Unknown or superseded review ID")
        if args.action == "status":
            print(describe(row))
            return
        if row["result"] or row["failure"] or not (args.evidence or "").strip():
            parser.error("An open review and evidence are required")
        if args.action == "failed":
            db.execute("UPDATE reviews SET failure=? WHERE id=?", (args.evidence, args.run))
        else:
            path = Path(args.evidence).expanduser().resolve()
            digest = file_digest(path)
            db.execute("UPDATE reviews SET result=?,digest=? WHERE id=?", (str(path), digest, args.run))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (ValueError, OSError, sqlite3.Error) as error:
        sys.exit(str(error))
