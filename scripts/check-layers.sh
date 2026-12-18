#!/usr/bin/env bash
# 층위 규칙 검사: 하위 모듈(SKILL.md 가 아닌 .md)이 스킬을 호출하거나 소비자 목록을 갖지 않는지,
# 스킬 사이의 순환과 다른 스킬 디렉토리에 둔 하위 모듈 참조를 찾는다.
# 위반이 있으면 exit 1. lib/ 밖 최상위 모듈은 NOTICE로만 알린다.
exec python3 - "$0" "$@" <<'PY'
import re, sys
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

REPO = Path(sys.argv[1]).resolve().parents[1]
SKILL_ROOTS = [REPO/"claude/skills", REPO/"private/claude/skills"]
LIB_ROOTS   = [REPO/"claude/lib", REPO/"private/claude/lib"]

def frontmatter_name(p):
    try:
        head = p.read_text(encoding="utf-8").split("\n", 12)
    except Exception:
        return None
    for line in head[:12]:
        if line.startswith("name:"):
            return line.split(":", 1)[1].strip()
    return None

skills = {}
for root in SKILL_ROOTS:
    for f in list(root.glob("*/SKILL.md")) + list(root.glob("*/*/SKILL.md")):
        n = frontmatter_name(f)
        if n:
            skills[n] = f
if not skills:
    print("no skills found"); sys.exit(1)

FENCE = re.compile(r"```.*?```", re.S)
def unfence(text):
    # 펜스를 같은 줄 수의 빈 줄로 바꿔 보고되는 줄 번호가 원문과 맞게 한다
    return FENCE.sub(lambda m: "\n" * m.group(0).count("\n"), text)

names = "|".join(sorted(map(re.escape, skills), key=len, reverse=True))
# 슬래시+스킬명. 뒤에 / 나 글자가 오면 경로의 일부이므로 제외한다.
CALL = re.compile(r"(?<![\w/])/(?:%s)(?![\w/.-])" % names)
ENTRY = re.compile(r"~/\.claude/skills/([\w-]+)/SKILL\.md(?![A-Za-z0-9_/-]|\.\w)")
# 실행을 지시하는 포인터와 사용자에게 명령을 권하는 인계를 구분한다.
STEP = r"`?\s*(?:스킬|명령)?\s*[을를]?\s*(?:Read|읽[고어]|따른다|(?:실행|호출|수행)(?:한다|하고|해|하라))"
RUN_ENTRY = re.compile(ENTRY.pattern + STEP)
RUN_COMMAND = re.compile(r"(?<![\w/])`?/(%s)" % names + STEP)

violations = []
call_sites = {}

def scan(path, is_skill, self_name=None):
    text = path.read_text(encoding="utf-8")
    for no, line in enumerate(unfence(text).splitlines(), 1):
        if is_skill:
            for target in RUN_ENTRY.findall(line) + RUN_COMMAND.findall(line):
                call_sites[self_name, target] = path, no
            continue
        if path.name != "README.md" and ENTRY.search(line):
            violations.append(("하위 모듈이 스킬 진입 파일을 가리킴", path, no, line.strip()))
        if CALL.search(line):
            violations.append(("하위 모듈이 스킬을 호출/언급", path, no, line.strip()))
    if not is_skill:
        first = text.split("\n", 1)[0]
        if first.startswith("#"):
            paren = re.search(r"[(（]([^)）]*)[)）]", first)
            if paren and any(n in paren.group(1) for n in skills):
                violations.append(("하위 모듈 제목에 소비자 목록", path, 1, first.strip()))

for root in SKILL_ROOTS:
    for f in root.rglob("*.md"):
        if f.name == "SKILL.md":
            scan(f, True, frontmatter_name(f) or "")
        else:
            scan(f, False)
for root in LIB_ROOTS:
    for f in root.rglob("*.md"):
        scan(f, False)

calls = TopologicalSorter()
for caller, target in call_sites:
    calls.add(target, caller)
try:
    calls.prepare()
except CycleError as error:
    cycle = error.args[1]
    path, no = call_sites[cycle[0], cycle[1]]
    violations.append(("스킬 호출 순환", path, no, " → ".join(cycle)))

# 배치: 스킬 디렉토리 안의 모듈은 그 스킬만 읽는다. 다른 스킬이나 lib가 가리키면 lib/로 옮길 대상이다.
MODULE_PTR = re.compile(r"~/\.claude/skills/([\w-]+)/([\w./-]+\.md)")
# 권고: lib/ 밖 최상위 모듈(~/.claude/*.md)을 가리키면 lib/로 옮길 후보다. 실패로 치지 않는다.
TOP_PTR = re.compile(r"~/\.claude/([\w.-]+\.md)")

def owner_skill(path):
    for parent in path.parents:
        if (parent / "SKILL.md").exists():
            return parent.name
        if parent in SKILL_ROOTS or parent in LIB_ROOTS:
            return None
    return None

notices = {}
for root in SKILL_ROOTS + LIB_ROOTS:
    for f in root.rglob("*.md"):
        owner = owner_skill(f)
        for no, ln in enumerate(f.read_text(encoding="utf-8").split("\n"), 1):
            for m in MODULE_PTR.finditer(ln):
                if m.group(2) != "SKILL.md" and m.group(1) != owner:
                    violations.append(("다른 스킬 디렉토리의 모듈을 가리킴(lib/로 옮길 대상)", f, no, ln.strip()))
            for m in TOP_PTR.finditer(ln):
                if m.group(1) != "CLAUDE.md":
                    notices.setdefault(m.group(1), []).append(f"{f}:{no}")

for kind, path, no, line in violations:
    print(f"LAYER: {kind} — {path}:{no}")
    print(f"    {line[:160]}")
for name, refs in sorted(notices.items()):
    print(f"NOTICE: lib/ 밖 최상위 모듈 ~/.claude/{name}을 {len(refs)}곳이 가리킴(lib/로 옮길 후보)")
    for r in refs:
        print(f"    {r}")

if violations:
    print(f"FAIL: 층위 위반 {len(violations)} 건"); sys.exit(1)
print(f"OK: 스킬 {len(skills)}개, 층위 위반 없음")
PY
