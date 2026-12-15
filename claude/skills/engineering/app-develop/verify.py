"""커밋한 입력과 조건이 같은 로컬 검사만 재사용한다. 명령과 조건의 원문은 저장하지 않는다."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "reuse"))
    parser.add_argument("record", type=Path)
    parser.add_argument("conditions")
    parser.add_argument("paths", nargs="+")
    if "--" not in sys.argv:
        parser.error("Specify -- followed by the command and its arguments")
    separator = sys.argv.index("--")
    args = parser.parse_args(sys.argv[1:separator])
    command = sys.argv[separator + 1:]
    if not command or not args.conditions.strip():
        parser.error("Provide conditions and a command")
    if git("rev-parse", "--show-prefix") or args.record.resolve().is_relative_to(Path.cwd()) or args.record.is_symlink():
        raise ValueError("Run at repository root and keep the verification record outside the repository")
    mode = "r" if args.action == "reuse" else "a+"
    with args.record.open(mode) as report:
        fcntl.flock(report, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report.seek(0)
        raw = report.read()
        previous = json.loads(raw) if raw else {}
        if raw and (not isinstance(previous, dict) or previous.get("tool") != "app-develop/verify"):
            raise ValueError("Choose a new verification record")
        if args.action == "reuse":
            if previous.get("status") != "passed" or previous.get("exit_code") != 0:
                raise ValueError("No successful verification")
            commit, inputs = fingerprint(args.paths, args.conditions, command)
            if previous.get("inputs") != inputs:
                raise ValueError("Verification inputs changed")
            print("Reused", previous["commit"], "for", commit)
            return 0

        # 중단되거나 다시 실행해 실패하면 이전 결과도 재사용할 수 없다.
        report.truncate(0)
        report.flush()
        start = time.monotonic()
        commit, inputs = fingerprint(args.paths, args.conditions, command)
        code = subprocess.run(command).returncode
        _, final_inputs = fingerprint(args.paths, args.conditions, command)
        stable = inputs == final_inputs
        passed = code == 0 and stable
        json.dump(dict(tool="app-develop/verify", status="passed" if passed else "failed",
                       commit=commit, inputs=inputs, exit_code=code,
                       finished=datetime.now().astimezone().isoformat(timespec="seconds"),
                       seconds=round(time.monotonic() - start, 2)), report)
        if not stable:
            raise ValueError("Inputs changed during verification")
        print("Passed" if passed else f"Failed (exit {code})", commit)
        return 0 if passed else 1


def git(*args: str) -> str:
    return subprocess.run(["git", "--literal-pathspecs", *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def fingerprint(paths: list[str], conditions: str, command: list[str]) -> tuple[str, str]:
    digest = hashlib.sha256()
    commit = git("rev-parse", "HEAD")
    branch = git("branch", "--show-current")
    context = [str(Path.cwd()), branch, conditions, command, paths]
    digest.update(json.dumps(context).encode())
    has_tracked_input = False
    for path in paths:
        entry = git("ls-tree", "-z", commit, "--", path)
        if entry:
            has_tracked_input = True
            digest.update(entry.encode())
            continue
        # Git에서 제외한 설정 파일은 내용 대신 존재 여부와 해시만 반영한다.
        local = Path(path)
        if not local.resolve().is_relative_to(Path.cwd()) or local.is_dir():
            raise ValueError(f"Invalid local file: {path}")
        subprocess.run(["git", "check-ignore", "-q", "--", path], check=True)
        digest.update(hashlib.sha256(local.read_bytes()).digest() if local.exists() else b"absent")
    if not has_tracked_input:
        raise ValueError("Include the tracked project inputs for this verification")
    if git("status", "--porcelain", "--untracked-files=all", "--", *paths):
        raise ValueError("Uncommitted verification inputs. Check git status or test the commit in isolation")
    if commit != git("rev-parse", "HEAD") or branch != git("branch", "--show-current"):
        raise ValueError("Git changed while reading verification inputs")
    return commit, digest.hexdigest()


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Verification unavailable: {error}", file=sys.stderr)
        sys.exit(1)
