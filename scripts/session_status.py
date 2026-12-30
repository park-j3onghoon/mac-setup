import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import sys
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "claude/hooks"))
from transcript_tail import reverse_entries


def main():
    parser = argparse.ArgumentParser(description="명부 또는 전체 ID에 해당하는 마지막 대화 턴의 상태를 JSONL로 표시합니다.")
    parser.add_argument("ids", metavar="UUID", nargs="*", type=session_id)
    parser.add_argument("--roster", type=Path, action="append", default=[],
                        help="AI 전체 매니저의 manager.md 또는 개인 매니저의 ops.json (여러 번 지정 가능)")
    parser.add_argument("--previous", type=Path, help="직전 전체 기준 파일. 이 파일과 다른 ID만 표시합니다.")
    parser.add_argument("--snapshot", type=Path, help="다음 --previous에 쓸 전체 기준을 새 파일에 저장합니다.")
    parser.add_argument("--schedules", action="store_true",
                        help="Claude 기록에서 예약별로 마지막에 성공한 도구와 시각도 확인합니다. 현재 실행 여부는 별도입니다.")
    args = parser.parse_args()
    if not args.ids and not args.roster:
        parser.error("전체 세션 UUID 또는 --roster를 지정하세요.")
    try:
        ids = set(args.ids)
        for file in args.roster:
            ids.update(read_roster(file))
        previous = read_previous(args.previous, args.schedules)
        paths = find_transcripts(Path.home(), ids)
        snapshot = []
        for sid in sorted(ids):
            row = inspect_session(sid, paths[sid], previous, args.schedules)
            if row:
                print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
            if args.snapshot:
                marker = dict(id=sid, version=row["version"] if row else previous[sid])
                if args.schedules:
                    marker["schedules"] = True
                snapshot.append(json.dumps(marker))
        if args.snapshot:
            with args.snapshot.open("x") as stream:
                for line in snapshot:
                    print(line, file=stream)
    except (OSError, ValueError, KeyError, argparse.ArgumentTypeError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")


def session_id(value):
    try:
        canonical = str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        canonical = None
    if canonical is None or canonical != value:
        raise argparse.ArgumentTypeError("세션의 전체 소문자 UUID를 지정하세요.")
    return canonical


def read_roster(path):
    if path.suffix == ".json":
        people = json.loads(path.read_text())["people"]
        if not isinstance(people, dict):
            raise ValueError("ops.json의 people 개체를 확인하세요.")
        return {session_id(sid) for sid in people}
    ids = set()
    table = False
    recognized = False
    for line in path.read_text().splitlines():
        if not line.startswith("|"):
            table = False
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if "ID" in cells:
            table = cells in (["세션", "ID", "종류", "폴더"], ["탭", "ID", "상태"])
            recognized |= table
        elif table and len(cells) >= 2 and not re.fullmatch("[: -]+", cells[1]):
            ids.add(session_id(cells[1]))
    if not recognized:
        raise ValueError("manager.md의 세션·ID·종류·폴더 또는 탭·ID·상태 표를 확인하세요.")
    return ids


def read_previous(path, schedules):
    previous = {}
    if path:
        with path.open() as stream:
            for line in stream:
                row = json.loads(line)
                if ("schedules" in row) == schedules:
                    previous[row["id"]] = row["version"]
    return previous


def find_transcripts(home, ids):
    paths = defaultdict(set)
    for project in (home / ".claude/projects").glob("*"):
        for sid in ids:
            path = project / (sid + ".jsonl")
            if path.is_file():
                paths[sid].add(("claude", path.resolve()))
    for profile in home.glob(".codex*"):
        for folder in [profile / "archived_sessions", *(profile / "sessions").glob("*/*/*")]:
            for path in folder.glob("rollout-*.jsonl"):
                sid = path.stem[-36:]
                if sid in ids and path.name.endswith(f"-{sid}.jsonl"):
                    paths[sid].add(("codex", path.resolve()))
    return paths


def inspect_session(sid, paths, previous, schedules):
    row = {"id": sid, "status": "unknown"}
    if schedules:
        row["schedules"] = []
    if len(paths) != 1:
        reason = "ambiguous" if paths else "missing"
        row.update(reason=reason, version=reason)
        return row if previous.get(sid) != row["version"] else None
    provider, path = next(iter(paths))
    try:
        version = file_version(path)
        if previous.get(sid) == version:
            return None
        row["version"] = version
        event = codex_event if provider == "codex" else claude_event
        for entry in reverse_entries(path):
            if not valid_entry(entry, sid):
                continue
            status = event(entry)
            if status:
                row.update(status=status, at=entry["timestamp"])
                break
        if schedules and provider == "claude":
            row["schedules"] = read_schedules(path, sid)
        if file_version(path) != version:
            return unavailable(sid, "changed_during_read", schedules)
    except OSError:
        return unavailable(sid, "unreadable", schedules)
    return row


def unavailable(sid, reason, schedules):
    row = dict(id=sid, status="unknown", reason=reason, version=None)
    if schedules:
        row["schedules"] = []
    return row


def file_version(path):
    stat = path.stat()
    return f"{stat.st_dev}.{stat.st_ino}.{stat.st_size}.{stat.st_mtime_ns}"


def valid_entry(entry, sid):
    return (isinstance(entry.get("timestamp"), str) and 0 < len(entry["timestamp"]) <= 40
            and entry.get("sessionId", sid) == sid and not entry.get("isSidechain"))


def codex_event(entry):
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return None
    if entry.get("type") == "event_msg":
        return {"task_complete": "completed", "task_started": "in_progress", "user_message": "in_progress",
                "turn_aborted": "unknown"}.get(payload.get("type"))
    if entry.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
        return "in_progress"
    return None


def claude_event(entry):
    message = entry.get("message")
    if not isinstance(message, dict) or (entry.get("isMeta") and entry.get("turnOrigin") != "peer"):
        return None
    if entry.get("type") == "assistant":
        reason = message.get("stop_reason")
        return {"end_turn": "completed", "tool_use": "in_progress"}.get(reason, "unknown" if reason else None)
    if entry.get("type") == "user":
        content = message.get("content")
        if isinstance(content, str) or (isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") in ("text", "image", "document") for block in content)):
            return "in_progress"
    return None


def read_schedules(path, sid):
    pending = {}
    latest = {}
    with path.open("rb") as stream:
        for line in stream:
            if not any(marker in line for marker in (b"CronCreate", b"CronDelete", b"ScheduleWakeup", b"tool_result")):
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or not valid_entry(entry, sid):
                continue
            message = entry.get("message")
            blocks = message.get("content") if isinstance(message, dict) else None
            if not isinstance(blocks, list):
                continue
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if entry.get("type") == "assistant" and block.get("type") == "tool_use":
                    if block.get("name") in ("CronCreate", "CronDelete", "ScheduleWakeup"):
                        pending[block["id"]] = block["name"]
                elif entry.get("type") == "user" and block.get("type") == "tool_result":
                    name = pending.pop(block.get("tool_use_id"), None)
                    result = entry.get("toolUseResult")
                    if name and not block.get("is_error"):
                        job = result.get("id") if isinstance(result, dict) else None
                        if name == "ScheduleWakeup" and block.get("content"):
                            job = "wakeup"
                        if job == "wakeup" or (isinstance(job, str) and re.fullmatch("[0-9a-f]{8}", job)):
                            latest[job] = dict(id=job, event=name, at=entry["timestamp"])
    return list(latest.values())


if __name__ == "__main__":
    main()
