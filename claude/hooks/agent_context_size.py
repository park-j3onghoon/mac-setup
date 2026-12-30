"""대화가 32만 토큰을 넘는 순간 스킬 담당에게는 새 담당에게, 메인 대화에는 새 세션에 남은 일을 넘기라고 한 번 알린다."""

import json
from pathlib import Path
import re
import sys
import tempfile

LIMIT = 320_000  # 자동 압축 창 40만 토큰의 80%
TAIL_BYTES = 400_000
TOKENS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
AGENT_NOTICE = (
    "사용자 설정의 훅(agent_context_size.py)이 알립니다. 이 대화가 32만 토큰을 넘었습니다. 남은 일이 한 항목이면 끝까지 하세요. 더 남았으면 하던 항목까지 검증해 마치고 "
    "`~/.claude/lib/skill-agents.md` 단계마다 새 담당 절대로 남은 항목을 인계하세요."
)
MAIN_NOTICE = (
    "사용자 설정의 훅(agent_context_size.py)이 알립니다. 이 대화가 32만 토큰을 넘었습니다. 지금부터 오래 도는 명령과 담당을 새로 시작하지 말고 "
    "`~/.claude/lib/skill-agents.md` 새 세션으로 넘어갈 때 절을 따르세요. 재시작은 refresh-session 스킬이 합니다. "
    "대화 크기 기준을 따로 받은 세션이면 그 기준을 따르세요."
)


def last_request(transcript):
    """기록 끝에서 마지막 요청의 줄과 그 요청이 읽은 토큰 수를 찾는다."""
    with transcript.open("rb") as file:
        file.seek(max(0, transcript.stat().st_size - TAIL_BYTES))
        lines = file.read().decode(errors="ignore").splitlines()
    for line in reversed(lines):
        try:
            record = json.loads(line)
            usage = record["message"]["usage"]
        except (ValueError, KeyError, TypeError):
            continue
        return record, sum(usage.get(name) or 0 for name in TOKENS)
    return None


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
    found = last_request(transcript) if transcript.is_file() else None
    if found is None:
        return None
    record, size = found
    # claude -p와 백그라운드 세션은 띄운 쪽이 끝과 교체를 정한다. 훅의 환경 변수에는 세션 종류가 없어 기록에서 본다.
    if "agent_id" not in payload and (record.get("entrypoint") != "cli" or record.get("sessionKind") == "bg"):
        return None
    path = Path(folder, re.sub(r"\W", "_", name))
    try:
        before = int(path.read_text())
    except (FileNotFoundError, ValueError):
        before = None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(size))
    if before is None or not before < LIMIT <= size:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolBatch", "additionalContext": notice}}


if __name__ == "__main__":
    result = handle(json.load(sys.stdin), Path(tempfile.gettempdir(), "claude-agent-context-size"))
    if result:
        print(json.dumps(result, ensure_ascii=False))
