"""스킬 단계를 맡은 담당의 대화가 20만 토큰을 넘는 순간 남은 항목을 새 담당에게 넘기라고 한 번 알린다."""

import json
from pathlib import Path
import re
import sys
import tempfile

LIMIT = 200_000
TAIL_BYTES = 400_000
TOKENS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
NOTICE = (
    "사용자 설정의 훅(agent_context_size.py)이 알립니다. 이 대화가 20만 토큰을 넘었습니다. 남은 일이 한 항목이면 끝까지 하세요. 더 남았으면 하던 항목까지 검증해 마치고 "
    "`~/.claude/lib/skill-agents.md` 단계마다 새 담당 절대로 남은 항목을 인계하세요."
)


def context_size(transcript):
    """기록 끝에서 마지막 요청이 읽은 토큰 수를 찾는다."""
    with transcript.open("rb") as file:
        file.seek(max(0, transcript.stat().st_size - TAIL_BYTES))
        lines = file.read().decode(errors="ignore").splitlines()
    for line in reversed(lines):
        try:
            usage = json.loads(line)["message"]["usage"]
        except (ValueError, KeyError, TypeError):
            continue
        return sum(usage.get(name) or 0 for name in TOKENS)
    return None


def handle(payload, folder):
    # 다른 담당(code-review의 리뷰어 등)은 중간에 돌아오면 덜 끝난 결과가 끝난 것으로 세어질 수 있어 알리지 않는다.
    if "agent_id" not in payload or not payload.get("agent_type", "").startswith("skill-"):
        return None
    agent = payload["agent_id"]
    transcript = Path(payload["transcript_path"]).with_suffix("") / "subagents" / f"agent-{agent}.jsonl"
    size = context_size(transcript) if transcript.is_file() else None
    if size is None:
        return None
    path = Path(folder, re.sub(r"\W", "_", agent))
    try:
        before = int(path.read_text())
    except (FileNotFoundError, ValueError):
        before = None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(size))
    if before is None or not before < LIMIT <= size:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolBatch", "additionalContext": NOTICE}}


if __name__ == "__main__":
    result = handle(json.load(sys.stdin), Path(tempfile.gettempdir(), "claude-agent-context-size"))
    if result:
        print(json.dumps(result, ensure_ascii=False))
