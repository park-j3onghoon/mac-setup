"""상위 카드를 맡은 매니저 세션에 세션을 나눌지 추천할 때와 하위 카드끼리 저장소가 겹친 때를 알린다."""

from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys

FIRST_ADVICE = timedelta(hours=4)
IDLE = timedelta(minutes=15)
CARD = r"[A-Z][A-Z0-9]*-\d+"
ADVICE = re.compile(r"^## (\d{4}-\d{2}-\d{2}) \d{2}:\d{2} 추천[ \t]*$", re.MULTILINE)
RULES = "`~/.claude/lib/manager-session.md`를 Read하고"
WORKTREE_CHANGE = re.compile(r"""\bworktree["']?\s+["']?(?:add|move|remove|prune|repair)\b""")


def field(text, name):
    found = re.search(rf"^- {name}: *(.*)$", text, re.MULTILINE)
    return found[1].strip() if found else ""


@contextmanager
def cache(path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = path.open("a+")
    except OSError:
        yield {}
        return
    with stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        previous = stream.read()
        try:
            state = json.loads(previous)
        except ValueError:
            state = {}
        if not isinstance(state, dict):
            state = {}
        yield state
        encoded = json.dumps(state)
        if encoded != previous:
            try:
                stream.seek(0)
                stream.truncate()
                stream.write(encoded)
                stream.flush()
            except OSError:
                pass  # A lost cache repeats a notice or scan on the next event.


def repositories(folder, cards):
    """작업 트리마다 git이 적어 둔 저장소와 브랜치를 읽어 저장소별로 고치는 카드를 모은다."""
    found = defaultdict(set)
    for directory, children, files in os.walk(folder):
        if ".git" not in files and ".git" not in children:
            continue
        children.clear()
        link = Path(directory, ".git")
        try:
            metadata = link.parent / link.read_text().split("gitdir:", 1)[1].strip()
            metadata = metadata.resolve()
            branch = (metadata / "HEAD").read_text()
        except (IndexError, OSError):
            continue
        for card in set(re.findall(CARD, f"{branch} {link.parent.name}".upper())) & cards:
            found[metadata.parents[2].name].add(card)
    return found


def new_overlaps(text):
    folder = field(text, "작업 트리")
    if not folder:
        return []
    cards = set(re.findall(CARD, field(text, "하위 카드")))
    if len(cards) < 2:
        return []
    told = defaultdict(list)
    for repository, together in re.findall(rf"([\w.-]+)=({CARD}(?:\+{CARD})+)", field(text, "알린 겹침")):
        told[repository].append(set(together.split("+")))
    return [f"{repository}={'+'.join(sorted(together))}"
            for repository, together in sorted(repositories(Path(folder).expanduser(), cards).items())
            if len(together) > 1 and not any(together <= before for before in told[repository])]


def merged(spans):
    result = []
    for start, end in sorted(spans):
        if result and start - result[-1][1] < IDLE:
            result[-1] = (result[-1][0], max(result[-1][1], end))
        else:
            result.append((start, end))
    return result


def timestamp(line):
    try:
        row = json.loads(line)
        if isinstance(row, dict) and row.get("type") in ("user", "assistant") and row.get("timestamp"):
            return datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        pass
    return None


def boundary(log, offset):
    length = min(offset, 256)
    log.seek(offset - length)
    return sha256(log.read(length)).hexdigest()


def session_spans(path, previous):
    with path.open("rb") as log:
        stat = os.fstat(log.fileno())
        identity = [stat.st_dev, stat.st_ino]
        version = [stat.st_size, stat.st_mtime_ns]
        if previous.get("identity") == identity and previous.get("version") == version:
            return previous
        offset = previous.get("offset", 0)
        if (previous.get("identity") == identity and stat.st_size > previous["version"][0]
                and boundary(log, offset) == previous["boundary"]):
            spans = [(datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in previous["spans"]]
        else:
            offset, spans = 0, []
        log.seek(offset)
        tail = None
        while log.tell() < stat.st_size:
            line = log.readline(stat.st_size - log.tell())
            when = timestamp(line)
            if not line.endswith(b"\n"):
                tail = when.isoformat() if when else None
                break
            if when:
                spans.append((when, when))
            offset = log.tell()
        return {"identity": identity, "version": version, "offset": offset, "boundary": boundary(log, offset),
                "spans": [[a.isoformat(), b.isoformat()] for a, b in merged(spans)], "tail": tail}


def worked(projects, sessions, state=None):
    if state is None:
        state = {}
    spans = []
    for session in sessions:
        for path in projects.glob(f"*/{session}.jsonl"):
            key = str(path)
            entry = state[key] = session_spans(path, state.get(key, {}))
            spans.extend((datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in entry["spans"])
            if entry["tail"]:
                tail = datetime.fromisoformat(entry["tail"])
                spans.append((tail, tail))
    return sum((b - a for a, b in merged(spans)), timedelta())


def advice_due(text, projects, today, folder):
    days = ADVICE.findall(text)
    if days:
        return f"마지막 추천이 {max(days)}입니다." if max(days) < today.isoformat() else None
    with cache(folder / "work.json") as state:
        if worked(projects, field(text, "매니저 세션").replace(",", " ").split(), state) >= FIRST_ADVICE:
            return "작업한 시간이 4시간을 넘었습니다."
    return None


def notice(payload, plans, projects, today):
    session = payload["session_id"]
    for record in sorted(plans.glob("*/notes/manager.md")):
        text = record.read_text()
        if not re.match(rf"^# {CARD}(?:\s|$)", text):
            continue
        managers = field(text, "매니저 세션").replace(",", " ").split()
        is_manager = managers[-1:] == [session]
        children = re.findall(rf"(?:^|,\s*)({CARD})\s+([^,\s]+)(?=\s*(?:,|$))", field(text, "하위 세션"))
        roles = [card for card, child in children if child == session]
        if not is_manager and not roles:
            continue
        lines = []
        folder = projects.parent / "state/manager-session" / record.parents[1].name
        recipient = " ".join([session, "manager" if is_manager else "child", *sorted(roles)])
        with cache(folder / "pending.json") as pending:
            current = new_overlaps(text)
            for old in pending.keys() - current:
                del pending[old]
            overlaps = [item for item in current if recipient not in pending.get(item, [])]
            for item in overlaps:
                pending.setdefault(item, []).append(recipient)
        if overlaps:
            lines.append(f"하위 카드가 같은 저장소를 고치기 시작했습니다: {', '.join(overlaps)}. {RULES} 겹쳤을 때 절대로 하세요.")
        due = is_manager and payload["hook_event_name"] == "UserPromptSubmit" and advice_due(text, projects, today, folder)
        if due:
            lines.append(f"{due} 사용자의 이번 요청에 답한 뒤 {RULES} 추천 절대로 세션을 나눌지와 피드백을 알리세요.")
        if lines:
            return "\n".join([f"매니저 기록: {record}", *lines])
    return None


def handle(payload, plans, projects, today):
    if payload.get("agent_id"):
        return None
    if payload.get("tool_name") == "Bash" and not WORKTREE_CHANGE.search(payload["tool_input"].get("command", "")):
        return None
    text = notice(payload, plans, projects, today)
    return text and {"hookSpecificOutput": {"hookEventName": payload["hook_event_name"], "additionalContext": text}}


if __name__ == "__main__":
    result = handle(json.load(sys.stdin), Path.home() / "plans", Path.home() / ".claude/projects", date.today())
    if result:
        print(json.dumps(result, ensure_ascii=False))
