#!/usr/bin/env python3
"""규칙 파일의 표기, 절 포인터, 스킬 머리말을 검사한다. 위반이 있으면 exit 1. scripts/verify.sh가 부른다."""

import json
from pathlib import Path
import re
import sys

REPO = Path(__file__).resolve().parents[1]
ROOTS = ("claude/CLAUDE.md", "claude/lib", "claude/skills",
         "private/claude/lib", "private/claude/instructions", "private/claude/skills")
PINNED = REPO / "scripts/check-text-pinned.txt"
STACKS = ("python", "frontend", "proto")
KEYS = ("name", "description", "argument-hint", "allowed-tools", "model", "effort", "user-invocable")

# 코드 블록 안의 출력 틀까지 본다.
EVERYWHERE = (
    (r"—", "긴 대시를 쓰지 않는다", "문장을 나누거나 쉼표로 잇는다"),
    (r"[§「」★①-⑳ⓐ-ⓩ]", "장식 기호를 쓰지 않는다", "절은 이름으로 가리키고 순서는 번호 목록으로 쓴다"),
    (r"^\s*완료( 기준| 조건)?\s*[:=]", "완료 조건은 `→ 완료:`로 적는다", "줄 앞을 `→ 완료:`로 바꾼다"),
)
PROSE = (
    (r"\*{1,2}[^*\s][^*]*\*", "굵게와 기울임을 쓰지 않는다", "별표를 지운다"),
    (r"(?![✅⚠🔴🟡🟢])[☀-➿\U0001F000-\U0001FAFF]", "이모지는 정해진 출력 표기(✅ ⚠️ 🔴 🟡 🟢)만 쓴다", "이모지를 지운다"),
    (r"반드시|특히|IMPORTANT", "강조어를 쓰지 않는다", "강조어를 지우고 조건과 할 일만 남긴다"),
    (r"^\s*(-{3,}|\*{3,}|_{3,})\s*$", "프런트매터와 코드 블록 밖에 가로줄을 두지 않는다", "가로줄을 지우고 제목으로 나눈다"),
    (r"^#+ .*\(상세\)", "제목에 (상세)를 붙이지 않는다", "제목에서 (상세)를 지운다"),
    (r"\(\d{4}-\d\d-\d\d 사용자", "사용자 발언과 지시 날짜를 규칙에 적지 않는다", "괄호를 지우고 지킬 행동만 남긴다"),
)
# AIP 원문의 MUST를 `반드시`로 옮겨 권장(should)과 구분한다.
MUST_RULES = "claude/lib/api-aip/"

FRONTMATTER = re.compile(r"\A---\r?\n(.*?)^---[ \t]*\r?$", re.S | re.M)
FENCE = re.compile(r"^([ \t]*)(```|~~~).*?^\1\2", re.S | re.M)
SECTION = re.compile(r"`(~/\.claude/[^`{}*<>\s]+\.md)`의? ([^`.()]*?) 절(?![차반])")
COUNTED_SECTIONS = re.compile(r"다음 \S+")
FIELD = re.compile(r"^([\w-]+):[ \t]*(.*?)[ \t]*$", re.M)


def main():
    pins = read_pins()
    found = [*wording(), *section_pointers(), *frontmatter(), *stack_files()]
    used = {(path, text) for path, _, text, _, _ in found}
    problems = [(path, line, rule, fix) for path, line, text, rule, fix in found if (path, text) not in pins]
    problems += [(PINNED.relative_to(REPO), line, f"고정한 위반이 없어졌다: {pin[1]}", "이 줄을 지운다")
                 for pin, line in pins.items() if pin not in used]
    for path, line, rule, fix in problems:
        print(f"TEXT: {path}:{line} {rule}. 고치는 법: {fix}.")
    print(f"FAIL: 규칙 표기 위반 {len(problems)}건" if problems else f"OK: 새 규칙 표기 위반 없음, 고정한 위반 {len(pins)}개")
    return bool(problems)


def read_pins():
    lines = PINNED.read_text().splitlines() if PINNED.is_file() else []
    return {tuple(line.split(" ", 1)): number for number, line in enumerate(lines, 1)}


def wording():
    for path in rule_files(".md", ".html"):
        text = path.read_text()
        for line, content in enumerate(text.splitlines(), 1):
            yield from banned(EVERYWHERE, path, line, re.sub(r"`.`", "", content))
        if path.suffix == ".md":
            for line, content in enumerate(prose(text).splitlines(), 1):
                yield from banned(PROSE, path, line, re.sub(r"`[^`]*`", "", content))


def banned(rules, path, line, content):
    name = str(path.relative_to(REPO))
    for pattern, rule, fix in rules:
        match = re.search(pattern, content)
        if match and not (name.startswith(MUST_RULES) and match[0] == "반드시"):
            yield name, line, match[0], rule, fix


def section_pointers():
    for path in rule_files(".md"):
        for line, content in enumerate(prose(path.read_text()).splitlines(), 1):
            for pointer, section in SECTION.findall(content):
                target = pointer_target(pointer)
                if target.is_file() and not section.endswith(headings(target)) and not COUNTED_SECTIONS.fullmatch(section):
                    yield (str(path.relative_to(REPO)), line, pointer,
                           f"{pointer}에 그 이름의 절이 없다: {section} 절", "그 파일의 지금 절 제목으로 고친다")


def pointer_target(pointer):
    """검사하는 저장소 안 파일을 먼저 찾는다. `~/.claude/skills`는 live 저장소를 가리켜 사본 검사가 live와 대조하게 된다."""
    relative = pointer.replace("~/.", "", 1)
    skill = relative[len("claude/skills/"):] if relative.startswith("claude/skills/") else None
    inside = [REPO / relative] + (sorted(REPO.glob(f"claude/skills/*/{skill}")) if skill else [])
    return next((path for path in inside if path.is_file()), Path(pointer).expanduser())


def headings(path):
    titles = re.findall(r"^#+ +(.*?)\s*$", prose(path.read_text()), re.M)
    return tuple(re.sub(r"^\d+\. *", "", title).replace("`", "") for title in titles)


def frontmatter():
    for manifest in rule_files("SKILL.md"):
        name = str(manifest.relative_to(REPO))
        text = manifest.read_text()
        header = FRONTMATTER.match(text)
        fields = dict(FIELD.findall(header[1])) if header else {}
        for key in ("name", "description"):
            if key not in fields:
                yield name, 1, key, f"머리말에 {key} 항목이 없다", f"{key} 항목을 쓴다"
        for key in sorted(fields.keys() - set(KEYS)):
            yield name, 1, key, f"머리말에 쓰지 않는 항목이다: {key}", f"지우거나 쓸 수 있는 항목({', '.join(KEYS)})으로 바꾼다"
        if fields.get("user-invocable", "false") not in ("true", "false"):
            yield name, 1, "user-invocable", "user-invocable은 true나 false다", "AI만 부르는 스킬이면 false로 쓰고 아니면 지운다"
        if not fields.get("argument-hint", '"').startswith('"'):
            yield name, 1, "argument-hint", "argument-hint 값에 큰따옴표가 없다", "값을 큰따옴표로 감싼다"
        yield from repeated_permissions(name, text)
        yield from role_settings(name, fields, prose(text))


def repeated_permissions(name, text):
    listed = re.search(r"^allowed-tools:.*\n((?:[ \t]+.*\n?)*)", text, re.M)
    if not listed:
        return
    settings = REPO / name.partition("claude/")[0] / "claude/settings.json"
    allowed = json.loads(settings.read_text())["permissions"]["allow"]
    for tool in re.findall(r"^\s*-\s*(\S+)", listed[1], re.M):
        if tool in allowed:
            yield name, 1, tool, f"allowed-tools가 전역 허용과 겹친다: {tool}", "allowed-tools에서 지운다"


def role_settings(name, fields, body):
    role = re.search(r"`(skill-\w+)`", body)
    if not role or "model" not in fields:
        return
    expected = dict(FIELD.findall((REPO / f"claude/agents/{role[1]}.md").read_text()))
    if (fields["model"], fields.get("effort")) != (expected["model"], expected["effort"]):
        yield (name, 1, role[1], f"model과 effort가 담당 역할 {role[1]}과 다르다",
               f"model: {expected['model']}, effort: {expected['effort']}로 맞추거나 담당 역할을 바꾼다")


def stack_files():
    folder = REPO / "claude/lib/coding"
    for path in sorted(file for stack in STACKS for file in folder.glob(f"*-{stack}.md")):
        topic = path.with_name(path.name.rpartition("-")[0] + ".md")
        pointer = f"`~/.claude/lib/coding/{path.name}`"
        if not topic.is_file() or pointer not in topic.read_text().split("\n", 1)[0]:
            yield (str(path.relative_to(REPO)), 1, topic.name, f"분야 파일 {topic.name} 첫 줄이 이 스택 파일을 가리키지 않는다",
                   f"{topic.name} 첫 줄에 그 언어일 때 {pointer}를 Read하라고 쓴다")


def prose(text):
    """Blank frontmatter and code blocks while keeping line numbers."""
    return FENCE.sub(blank, FRONTMATTER.sub(blank, text))


def blank(match):
    return "\n" * match[0].count("\n")


def rule_files(*endings):
    for root in ROOTS:
        path = REPO / root
        files = [path] if path.is_file() else sorted(path.rglob("*"))
        yield from (file for file in files if file.name.endswith(endings))


if __name__ == "__main__":
    sys.exit(main())
