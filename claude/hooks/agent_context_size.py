"""대화가 20만 토큰을 넘는 순간 스킬 담당에게는 새 담당에게, 메인 대화에는 새 세션에 남은 일을 넘기라고 한 번 알린다."""

import fcntl
import json
from pathlib import Path
import re
import sys
import tempfile

# 설정의 python3 -I는 스크립트 디렉터리도 import 경로에서 제외한다.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from transcript_tail import reverse_entries

LIMIT = 200_000
TOKENS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
AGENT_NOTICE = (
    "사용자 설정의 훅(agent_context_size.py)이 알립니다. 이 대화가 20만 토큰을 넘었습니다. 남은 일이 한 항목이면 끝까지 하세요. 더 남았으면 하던 항목까지 검증해 마치고 "
    "`~/.claude/lib/skill-agents.md` 단계마다 새 담당 절대로 남은 항목을 인계하세요."
)
MAIN_NOTICE = (
    "사용자 설정의 훅(agent_context_size.py)이 알립니다. 이 대화가 20만 토큰을 넘었습니다. 지금부터 오래 도는 명령과 담당을 새로 시작하지 말고 "
    "`~/.claude/lib/skill-agents.md` 새 세션으로 넘어갈 때 절을 따르세요. 재시작은 refresh-session 스킬이 합니다. "
    "대화 크기 기준을 따로 받은 세션이면 그 기준을 따르세요."
)


def last_request(transcript, end=None):
    """최근 압축 이후 마지막 유효 요청과 그 요청이 읽은 토큰 수를 찾는다."""
    for entry in reverse_entries(transcript, end):
        if entry.get("type") == "system" and entry.get("subtype") == "compact_boundary":
            break
        if entry.get("type") != "assistant" or not isinstance(entry.get("message"), dict):
            continue
        usage = entry["message"].get("usage")
        if isinstance(usage, dict):
            values = [usage[name] for name in TOKENS if usage.get(name) is not None]
            if values and all(type(value) is int and value >= 0 for value in values):
                return entry, sum(values)
    return None


def complete_offset(path, end):
    with open(path, "rb") as log:
        while end:
            size = min(end, 65536)
            end -= size
            log.seek(end)
            newline = log.read(size).rfind(b"\n")
            if newline >= 0:
                return end + newline + 1
    return 0


def compacted_since_notice(transcript, cursor, end, high):
    try:
        start = int(cursor.read_text()) if high else end
    except (FileNotFoundError, ValueError):
        start = end
    found = False
    if 0 <= start < end:
        with transcript.open("rb") as stream:
            stream.seek(start)
            for line in stream:
                if stream.tell() > end:
                    break
                if b"compact_boundary" not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("type") == "system" and row.get("subtype") == "compact_boundary":
                    found = True
                    break
    if not high or found or start > end or end - start >= 512 * 1024 or not cursor.exists():
        cursor.write_text(str(complete_offset(transcript, end)))
    return found


def handle(payload, folder):
    transcript = Path(payload["transcript_path"])
    if "agent_id" in payload:
        # 다른 담당(code-review의 리뷰어 등)은 중간에 돌아오면 덜 끝난 결과가 끝난 것으로 세어질 수 있어 알리지 않는다.
        if not payload["agent_type"].startswith("skill-"):
            return None
        name, notice = payload["agent_id"], AGENT_NOTICE
        transcript = transcript.with_suffix("") / "subagents" / f"agent-{name}.jsonl"
    else:
        name, notice = payload["session_id"], MAIN_NOTICE
    if not transcript.is_file():
        return None
    path = Path(folder, re.sub(r"\W", "_", name))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return check_limit(transcript, path, notice, "agent_id" in payload)


def check_limit(transcript, path, notice, is_agent):
    end = transcript.stat().st_size
    found = last_request(transcript, end)
    if found is None:
        return None
    record, size = found
    # 훅 환경에는 세션 종류가 없어 사용량과 같은 요청에서 확인한다.
    if not is_agent and (record.get("entrypoint") != "cli" or record.get("sessionKind") == "bg"):
        return None
    try:
        before = int(path.read_text())
    except (FileNotFoundError, ValueError):
        before = None
    compacted = size >= LIMIT and compacted_since_notice(
        transcript, path.with_suffix(".cursor"), end, before is not None and before >= LIMIT)
    if before != size:
        path.write_text(str(size))
    if not compacted and (before is None or not before < LIMIT <= size):
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolBatch", "additionalContext": notice}}


if __name__ == "__main__":
    result = handle(json.load(sys.stdin), Path(tempfile.gettempdir(), "claude-agent-context-size"))
    if result:
        print(json.dumps(result, ensure_ascii=False))
