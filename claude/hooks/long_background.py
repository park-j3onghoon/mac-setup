"""이 세션이 띄운 명령이 한 시간 넘게 돌고 있으면 턴을 마칠 때 한 번 알려, 끄거나 기다리는 까닭을 밝히게 한다."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

LIMIT_SECONDS = 3600
SAME_START_SECONDS = 60
COMMAND = re.compile(r" eval '?(.+?)'?(?: < /dev/null)? && pwd -P")
REASON = (
    "한 시간 넘게 도는 백그라운드 명령이 있습니다. 결과가 이미 나왔거나 더 기다릴 것이 없으면 TaskStop으로 끄세요"
    "(docker run이면 docker stop까지, 컨테이너가 쓴 CPU는 아래 값에 없습니다). 아직 필요하면 무엇을 언제까지 기다리는지 한 줄로 알리고 마치세요. "
    "같은 명령은 다시 알리지 않습니다.\n"
)


def seconds(clock):
    """ps의 [[일-]시:]분:초를 초로 바꾼다."""
    days, _, rest = clock.rpartition("-")
    total = 0.0
    for part in rest.split(":"):
        total = total * 60 + float(part)
    return total + int(days or 0) * 86400


def process(line):
    """ps 한 줄을 pid와 나머지로 가른다. 막 끝난 프로세스처럼 시간이 없는 줄은 뺀다."""
    try:
        pid, parent, elapsed, cpu, command = line.split(None, 4)
        return int(pid), (int(parent), seconds(elapsed), seconds(cpu), command)
    except ValueError:
        return None


def hours_and_minutes(duration):
    hours, minutes = divmod(int(duration) // 60, 60)
    return f"{hours}시간 {minutes}분"


def check(payload, hook, folder):
    if payload.get("stop_hook_active"):
        return None
    listing = subprocess.run(["ps", "-axo", "pid=,ppid=,etime=,time=,ucomm="],
                             capture_output=True, text=True, errors="replace", timeout=4)
    return handle(payload, listing.stdout, hook, folder, time.time(), commands)


def commands(candidates):
    listing = subprocess.run(["ps", "-ww", "-p", ",".join(map(str, candidates)),
                              "-o", "pid=,ppid=,etime=,time=,command="],
                             capture_output=True, text=True, errors="replace", timeout=4)
    return dict(filter(None, map(process, listing.stdout.splitlines())))


def handle(payload, processes, hook, folder, now, details=None):
    if payload.get("stop_hook_active"):
        return None
    rows = dict(filter(None, map(process, processes.splitlines())))
    session = hook
    while session in rows and Path(rows[session][3].split()[0]).name != "claude":
        session = rows[session][0]
    if session not in rows:
        return None
    if details:
        candidates = {pid for pid, row in rows.items() if row[0] == session and row[1] >= LIMIT_SECONDS}
        if not candidates:
            return None
        for pid, row in details(candidates).items():
            if pid in candidates and row[0] == session and row[1] >= rows[pid][1]:
                rows[pid] = row
    long = {pid: row for pid, row in rows.items() if row[0] == session and session in rows
            and ".claude/shell-snapshots/" in row[3] and row[1] >= LIMIT_SECONDS}
    if not long:
        return None
    told_path = Path(folder, re.sub(r"\W", "_", payload["session_id"]) + ".json")
    try:
        told = json.loads(told_path.read_text())
    except (FileNotFoundError, ValueError):
        told = {}
    new = {pid: row for pid, row in long.items()
           if abs(told.get(str(pid), 0) - (now - row[1])) > SAME_START_SECONDS}
    if not new:
        return None
    told_path.parent.mkdir(parents=True, exist_ok=True)
    told_path.write_text(json.dumps({pid: now - row[1] for pid, row in long.items()}))
    return {"decision": "block", "reason": REASON + "\n".join(describe(pid, rows) for pid in sorted(new))}


def describe(pid, rows):
    family, found = {pid}, {pid}
    while found:
        found = {child for child, row in rows.items() if row[0] in found} - family
        family |= found
    _, elapsed, _, command = rows[pid]
    shown = COMMAND.search(command)
    text = " ".join((shown[1] if shown else command).replace("\\012", " ").split())
    return f"- pid {pid}, {hours_and_minutes(elapsed)}째, CPU {int(sum(rows[one][2] for one in family)) // 60}분: {text[:160]}"


if __name__ == "__main__":
    result = check(json.load(sys.stdin), os.getpid(), Path(tempfile.gettempdir(), "claude-long-background"))
    if result:
        print(json.dumps(result, ensure_ascii=False))
