#!/usr/bin/env python3
"""등록한 저장소에서 작업 기준과 실제로 커밋할 내용을 대조한다."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve()
STATE = Path(".git/app-develop")
CHECK = Path("tools/check-change.py")
HOOKS = ("pre-commit", "pre-push")
BRIEF = ("작업 종류", "실기기 확인", "목적", "현재 상황", "기대 동작", "예외와 유지 조건", "검증 방법", "완료 범위", "결정 대기")
REVIEW = ("대상 커밋", "리뷰", "비교 근거", "실기기")
HANDOVER = ("이어받은 계획", "이어받은 커밋", "이어받은 근거")
RECHECK = {"재검증 커밋": "이 작업 뒤 같은 파일을 마지막으로 바꾼 커밋의 전체 해시",
           "재실행 시험": "그 커밋에서 다시 돌린 시험과 출력 위치",
           "실기기 근거": "그 커밋 판의 폰 확인 근거(실기기 확인이 해당 없음인 계획만 해당 없음)",
           "겹친 변경 리뷰": "같은 파일을 바꾼 변경을 이 작업의 동작으로 본 리뷰 기록"}
CLOSE_BY_TESTS = {"대상 커밋": "이 마감을 확인한 커밋의 전체 해시(최종 판정의 대상 커밋과 같은 값)",
                  "재현 시도": "실기기에서 이전 판으로 증상을 내 보려 한 절차와 결과",
                  "수정 전 실패 시험": "이 계획의 커밋이 더하거나 고친 시험의 '저장소 안 경로::시험 이름'",
                  "실패 출력": "수정 전 커밋에서 그 시험이 실패한 출력을 담은 계획 폴더 안 파일 이름",
                  "실기기 회귀 확인": "수정 판을 실기기에서 돌려 다른 동작이 나빠지지 않았음을 본 절차와 결과"}
PLACEHOLDER_WORDS = r"n/a|미정|미확인|추후|보류|해당 없음|없음"
VERDICT_LINES = ("남긴 대가", "대상 커밋")
STRUCTURE = "구조 결정"
DECISION_ITEMS = ("검증 방법", "완료 범위", "실기기 확인", STRUCTURE, "다른 작업")
DECISION_FORM = "'- {이름}: {계획 항목}. {계획 때 이 결정을 놓친 까닭}'"
DECISION_LINE = re.compile(r"^- ([^:\n]*[^:\s])[ \t]*:[ \t]*(\S[^\n]*?)\. +\S", re.M)
# 512MiB 파일을 읽으면 7초가 걸려 훅 시간 제한 5초를 넘는다.
FAILURE_OUTPUT_LIMIT = 4 * 1024 * 1024
# 설정의 두 절에서 '- '가 아닌 목록 표시, 줄 머리 빈칸 한 칸이나 표시 뒤 반각이 아닌 빈칸으로 적은 '이름: 값' 줄.
# 이 줄은 entries가 읽지 않아 그 이름이 조용히 빠진다.
WRONG_MARK = re.compile(r"^(?: [-*+]| ?[*+]| ?\d{1,3}[.)])[^\S\n]+[^:：\s][^:：\n]*[:：].*$|^-(?=[^ -])[^:：\n]*[:：].*$",
                        re.M)
# 설정 두 절과 그 앞에 둘 수 없는 줄: 코드 블록 표시, 주석이 든 줄, HTML로 시작하는 줄. 화면이 실제로 가리는지는
# 따지지 않는다. 역따옴표 표시는 뒤에 역따옴표가 없을 때만 본다(줄 머리 인라인 코드는 받는다).
BOUNDARY = re.compile(r"^(?:[ \t]*(?:`{3,}[^`\n]*|~{3,}.*)|.*<!--.*| {0,3}<[A-Za-z/!?].*)$", re.M)
# CommonMark 자동 링크. 자리가 아니라 꺾쇠를 뺀 글로 본다.
AUTOLINK = re.compile(r"<([A-Za-z][A-Za-z0-9+.\-]{1,31}:[^\s<>]*)>")
# JSON 파일을 읽다 나는 오류. 깊게 중첩된 글은 RecursionError를 낸다.
UNREADABLE = (OSError, ValueError, RecursionError)
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
WIDE_COLON = " 쌍점은 전각 '：' 대신 반각 ':'을 쓰세요."
NOTE = " 이름과 값이 아닌 메모는 들여 쓰거나 '- ' 없이 적으세요."
URL = r"https?://[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+[A-Za-z0-9\-._~:/?#\[\]@!$&'*+,;=%]*"
EVIDENCE = {"기능": "합의한 변경", "버그": "재현과 수정", "리팩터링": "동작 보존",
            "성능": "측정 차이", "도구": "도구 변경", "문서": "문서 범위"}
DESIGN = ("전체 탐색", "시스템 설계", "데이터 수명")
SITUATIONS = {"주된 흐름": "이 변경을 쓰는 대표 흐름에서 사용자가 보는 결과",
              "처음 값과 기존 값": "처음 쓰는 사람의 값과 이미 저장된 값의 처리",
              "떠났다 돌아옴": "화면이나 앱을 떠났다 돌아오거나 다시 시작한 뒤의 상태",
              "실패와 중단": "권한 거부, 오류, 시간 초과나 도중에 끊겼을 때 남는 것",
              "동시와 순서": "입력이 겹치거나 순서가 바뀌거나 빠르게 반복될 때의 결과",
              "경계 입력": "비었거나 아주 길거나 아주 많거나 범위 끝인 입력의 결과",
              "환경 차이": "기기, 화면 크기와 방향, 글자 크기, 운영체제나 브라우저 판이 다를 때 보이는 모습과 동작",
              "권한과 동의": "새로 필요한 권한, 동의와 밖으로 나가는 자료",
              "끄기와 되돌리기": "사용자가 끄거나 되돌렸을 때 남는 것",
              "기존 기능과 겹침": "같은 화면과 값을 쓰는 기존 기능과 설정 조합에서 달라지는 것",
              "보이는 글": "사용자에게 보이는 글과 이름",
              "비용": "CPU, 메모리, 배터리, 응답 시간과 돈이 늘어도 되는 한도"}
CONFIRM = re.compile(r" 확인 (시험|실기기) ")
QUALITY = ("전체 검토", "시스템 검증", "데이터 검증", "리팩터링 판정")
CHANGED = "경고: 커밋한 계획의 작업 기준이 커밋 때와 다릅니다. 이 계획은 고치지 말고 바뀐 목적은 새 계획 폴더에서 다루세요."
# Bash는 고친 파일을 알 수 없어 도구 실행 시작보다 이 초만큼 앞선 때부터 바뀐 등록 계획을 본다.
RECENT = 5
# 설정의 종료 훅 시간 제한(5초)보다 1초 짧다. 제한을 넘긴 훅의 출력은 버려지므로 그 전에 검사를 끊고 알린다.
STOP_SECONDS = 4
PENDING = ("이번 편집의 미커밋 변경 또는 최종 판정 누락이 있습니다. 요청 범위 안에서 변경 파일과 "
           "검사, 리뷰를 대조하고 gate.py finish로 확인하세요. 사용자 결정이나 기기 확인이 남으면 "
           "미확인으로 보고하세요. 이 알림은 커밋, 외부 전송, 기기 사용이나 배포 승인이 아닙니다.")
HELP = ("app-develop의 작업 기준과 변경 경로를 확인하세요. 저장소 루트에서 "
        "python3 -I -B ~/.claude/skills/app-develop/gate.py start <plan.md> <변경 파일...>로 등록하세요.")


def git(*args: str) -> str:
    return subprocess.run(["git", "--literal-pathspecs", *args], check=True,
                          stdout=subprocess.PIPE, text=True).stdout.rstrip("\n")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def save(path: Path, value: dict) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as output:
        json.dump(value, output, ensure_ascii=False)
    os.replace(output.name, path)


def section(path: Path, heading: str, keys: tuple[str, ...], *, exclusive: bool = False) -> dict[str, str]:
    text = path.read_text()
    headers = list(re.finditer(r"^## " + re.escape(heading) + r"[ \t]*$", text, re.M))
    if len(headers) != 1:
        raise ValueError(f"{path}에 '## {heading}' 절을 하나만 두세요.")
    body = re.split(r"^#{1,2} ", text[headers[0].end():], maxsplit=1, flags=re.M)[0]
    if exclusive and set(re.findall(r"^- ([^:\n]+):", body, re.M)).difference(keys):
        raise ValueError(f"{heading}에 한 목적의 커밋 제목과 검증 근거만 적으세요.")
    fields = {}
    for key in keys:
        values = re.findall(r"^- " + re.escape(key) + r":[ \t]*(.*)$", body, re.M)
        if len(values) != 1 or not values[0].strip():
            raise ValueError(f"{heading}의 '{key}' 항목을 한 줄로 채우세요.")
        value = values[0].strip()
        if re.fullmatch(r"(?i)todo.*|tbd.*|<.*>|\{.*\}|[-.?!…]+|" + PLACEHOLDER_WORDS, value):
            if (key, value) not in (("결정 대기", "없음"), ("실기기", "해당 없음"), ("실기기 확인", "해당 없음"),
                                    ("실기기 근거", "해당 없음")):
                raise ValueError(f"'{key}'에 실제 내용이 필요합니다.")
        fields[key] = value
    return fields


def placeholder(reason: str) -> bool:
    """근거 글 전체가 자리표시인지. 자동 링크는 꺾쇠만 벗기고, 안에 같은 괄호가 없는 <…>와 {…}는 자리로 보고 네 겹까지
    지운다. 남은 글이 todo나 tbd와 바로 뒤 쌍점으로 시작하거나, 자리표시 낱말을 지우면 빈칸과 문장부호만 남으면
    자리표시다. 근거는 문장이라 todo와 tbd 뒤에 다른 글이 이어지면 받는다."""
    text = AUTOLINK.sub(r"\1", reason)
    # 겹친 깊이만큼 되풀이하면 긴 글에서 시간이 제곱으로 는다.
    for _ in range(4):
        text = re.sub(r"<[^<>]*>|\{[^{}]*\}", " ", text)
    if re.match(r"(?i)\s*(?:todo|tbd)[:：]", text):
        return True
    return re.fullmatch(r"[\s\-.!?…。,]*", re.sub(r"(?i)todo|tbd|" + PLACEHOLDER_WORDS, " ", text)) is not None


def entries(text: str, heading: str, where: str, *, marks: bool = False) -> dict[str, str]:
    """'## heading' 절의 '- 이름: 값' 줄. marks면 글의 처음부터 절 끝까지의 경계 줄(BOUNDARY)과 절 안에서 다른 목록
    표시로 적은 '이름: 값' 줄도 막는다."""
    headers = list(re.finditer(r"^## " + re.escape(heading) + r"[ \t]*$", text, re.M))
    if len(headers) > 1:
        raise ValueError(f"{where}에 '## {heading}' 절을 하나만 두세요.")
    if not headers:
        return {}
    body = re.split(r"^#+ ", text[headers[0].end():], maxsplit=1, flags=re.M)[0]
    if marks:
        check_marks(text[:headers[0].end() + len(body)], body, f"{where}의 '## {heading}'")
    found = {}
    for line in re.findall(r"^- .*$", body, re.M):
        name, colon, value = (part.strip() for part in line[2:].partition(":"))
        if not colon or not name or "：" in name:
            wide = WIDE_COLON if "：" in line else ""
            raise ValueError(f"{where}의 '## {heading}'에서 '{line}' 줄을 '- 이름: 값' 꼴로 고치세요.{wide}{NOTE}")
        if name in found or not value:
            raise ValueError(f"{where}의 '## {heading}'에 '{name}' 줄을 하나만 두고 값을 채우세요.")
        found[name] = value
    return found


def check_marks(scanned: str, body: str, where: str) -> None:
    """설정 글의 처음부터 절 끝까지인 scanned에 경계 줄이 있거나 절 body에 '- '가 아닌 목록 표시의 '이름: 값' 줄이
    있으면 그 줄을 짚어 막는다."""
    boundary = BOUNDARY.search(scanned)
    if boundary:
        line = scanned.count("\n", 0, boundary.start()) + 1
        raise ValueError(f"{where}: {line}줄에 코드 블록 표시, '<!--'나 '<'로 시작하는 HTML 줄이 있습니다. "
                         "'## 핵심 기능'과 '## 계획 때 답할 상황'은 파일에서 그런 줄보다 앞에 두고 두 절 안에는 그런 줄을 "
                         "두지 마세요. 절을 끄려면 절을 지우고, 예시와 주석은 두 절 뒤에 적으세요.")
    wrong = WRONG_MARK.search(body)
    if wrong:
        hints = WIDE_COLON if "：" in wrong[0] else ""
        if re.match(r" ?(?:[-*+]|\d{1,3}[.)])(?! )\s", wrong[0]):
            hints += " 표시 뒤에는 반각 빈칸 하나를 쓰세요."
        if wrong[0].startswith(" "):
            hints += " 줄 머리 빈칸을 지우세요. 하위 메모면 두 칸 이상 들여 쓰세요."
        raise ValueError(f"{where}에 '{wrong[0]}' 줄이 있습니다. 줄 머리를 '- '로 쓰세요.{hints}{NOTE}")


def revision_text(spec: str) -> str | None:
    r"""'리비전:경로'의 내용. 리비전이 빈 값이면 스테이징한 내용이다. 줄끝은 \n으로 바꾸고 맨 앞 BOM은 떼며
    UTF-8이 아닌 바이트는 치환 문자로 읽는다. `git cat-file blob`이 실패하면(그 리비전에 그 경로가 없거나
    디렉터리나 서브모듈이면) None."""
    shown = subprocess.run(["git", "cat-file", "blob", spec], capture_output=True, encoding="utf-8-sig",
                           errors="replace")
    return None if shown.returncode else shown.stdout


def committed_config(rev: str) -> dict[str, dict[str, str]]:
    """rev가 빈 값이면 스테이징한 PROJECT-CONFIG.md를 읽는다."""
    where = rev + ":PROJECT-CONFIG.md"
    text = revision_text(where) or ""
    try:
        core = entries(text, "핵심 기능", where, marks=True)
        reserved = [name for name in VERDICT_LINES if name in core]
        if reserved:
            raise ValueError(f"{where}의 '## 핵심 기능'에 {', '.join(reserved)}은 판정 절의 다른 줄 이름이라 쓸 수 없습니다. "
                             "다른 이름으로 바꾸세요.")
        return {"core": core, "situations": entries(text, "계획 때 답할 상황", where, marks=True) if core else {}}
    except ValueError as error:
        if not rev:
            raise
        raise ValueError(f"{error} 문서 계획을 등록해 PROJECT-CONFIG.md를 고쳐 커밋하세요.") from error


def project_config(config: dict) -> dict[str, dict[str, str]]:
    """설치 설정 config에 따른 프로젝트 설정. 작업 분리 검사로 설치한 저장소면 HEAD 설정이고 아니면 빈 설정이다.
    켠 프로젝트는 여기서 읽은 핵심 기능이 있는 프로젝트다."""
    return committed_config("HEAD") if config.get("separate_changes") else {"core": {}, "situations": {}}


def answers(plan: Path, names, known=()) -> dict[str, str]:
    """계획의 상황 점검에서 names의 값. known을 주면 names와 known에 없는 줄도 막는다."""
    found = entries(plan.read_text(), "상황 점검", str(plan))
    missing = [name for name in names if name not in found]
    if missing:
        raise ValueError(f"{plan}의 '## 상황 점검'에 {', '.join(missing)} 줄을 채우세요. "
                         "저장소 루트에서 gate.py situations로 목록을 뽑아 붙여 넣으세요.")
    unknown = sorted(set(found).difference(names, known)) if known else []
    if unknown:
        raise ValueError(f"{plan}의 '## 상황 점검'에 목록에 없는 상황이 있습니다. {', '.join(unknown)}. "
                         "gate.py situations의 이름으로 고치세요.")
    return {name: found[name] for name in names}


def split_checks(value: str) -> tuple[str, list[tuple[str, str]]]:
    """상황 값의 앞 글과 확인 조각(시험이나 실기기, 앞뒤 빈칸을 뗀 내용)."""
    lead, *rest = CONFIRM.split(value)
    return lead, list(zip(rest[::2], (detail.strip() for detail in rest[1::2])))


def confirmations(name: str, value: str) -> tuple[list[tuple[str, str]], bool]:
    """상황 값의 확인 시험(경로, 시험 이름) 목록과 확인 실기기가 있는지."""
    lead, checks = split_checks(value)
    impact = not checks and re.fullmatch(r"영향 없음\. (\S.*)", lead)
    decided = checks and not any(placeholder(detail) for _, detail in checks) and re.fullmatch(r"정함\. (\S.*)", lead)
    if not impact and not decided or placeholder((impact or decided)[1]):
        raise ValueError(f"상황 '{name}'의 값은 '영향 없음. <근거>'나 '정함. <동작과 출처> 확인 시험 <경로>::<시험 이름>'으로 "
                         "자리표시 없이 적으세요. 확인은 ' 확인 실기기 <절차>'를 포함해 여러 개 이어 쓸 수 있습니다.")
    try:
        tests = [test_reference(detail) for kind, detail in checks if kind == "시험"]
    except ValueError as error:
        raise ValueError(f"상황 '{name}'의 확인 시험 {error}") from error
    return tests, any(kind == "실기기" for kind, _ in checks)


def check_answers(values: dict[str, str], device: str) -> None:
    found = {name: confirmations(name, value) for name, value in values.items()}
    if len(set(values.values())) != len(values):
        raise ValueError("상황 점검의 각 상황에 그 상황의 근거나 동작을 따로 적으세요.")
    if not any(tests or on_device for tests, on_device in found.values()):
        raise ValueError("상황 점검에 정한 동작과 확인 방법을 하나 이상 적으세요.")
    if device != "필요" and any(on_device for _, on_device in found.values()):
        raise ValueError("확인 실기기를 적은 계획은 작업 기준의 실기기 확인을 필요로 두세요.")


def inside(path: str) -> bool:
    """기준 폴더 안을 가리키는 상대 경로인지."""
    return not Path(path).is_absolute() and ".." not in Path(path).parts


def test_reference(value: str) -> tuple[str, str]:
    """'저장소 안 경로::시험 이름' 값의 경로와 이름."""
    path, _, name = (part.strip() for part in value.partition("::"))
    if (not path or not inside(path) or str(PurePosixPath(path)) != path or path == "."
            or ".git" in (part.casefold() for part in PurePosixPath(path).parts)
            or "`" in value or "::" in name or not re.search(r"[^\W_]", name.rstrip("."))):
        raise ValueError(f"'{value}'은 '저장소 안 상대 경로::시험 이름'으로 적으세요. 경로는 절대 경로, '..', './', '//', "
                         "'.git' 없이 파일까지 쓰고, 시험 이름은 파일에 그대로 있는 이름 하나를 역따옴표 없이 적습니다.")
    return path, name


def mentions(text: str, name: str) -> bool:
    """앞뒤가 글자, 숫자, 밑줄이 아닌 자리에 시험 이름이 있는지. 이름 끝의 마침표는 문장 끝으로 본다."""
    return bool(re.search(r"(?<!\w)" + re.escape(name.rstrip(".")) + r"(?!\w)", text))


def has_test(commit: str, path: str, name: str) -> bool:
    text = revision_text(f"{commit}:{path}")
    return text is not None and mentions(text, name)


def check_situation_tests(situations: dict[str, str], commit: str) -> None:
    """커밋 기록의 상황 값에 적힌 확인 시험이 commit에 있는지. 값의 꼴은 등록 때 본 것이라 다시 보지 않는다."""
    for name, value in situations.items():
        for kind, detail in split_checks(value)[1]:
            path, _, test = (part.strip() for part in detail.partition("::"))
            if kind == "시험" and not (path and test and has_test(commit, path, test)):
                raise ValueError(f"상황 '{name}'의 확인 시험 {path}::{test}이 {commit[:12]} 커밋에 없습니다. "
                                 "계획에 적은 경로와 이름으로 시험을 커밋하세요.")


def check_situations(plan: Path, task: dict, commit: str) -> None:
    if answers(plan, task["situations"]) != task["situations"]:
        raise ValueError(f"{plan}의 상황 점검이 커밋 때와 다릅니다. 정한 동작이나 시험 이름을 바꿨으면 "
                         "다시 등록하고 시험을 계획에 맞춰 고쳐 커밋하세요.")
    check_situation_tests(task["situations"], commit)


def brief(plan: Path) -> dict[str, str]:
    fields = section(plan, "작업 기준", BRIEF)
    if fields["완료 범위"] not in ("로컬 커밋", "push") or fields["결정 대기"] != "없음":
        raise ValueError("요청 범위와 이번 변경에 필요한 사용자 결정을 먼저 확인하세요.")
    if fields["작업 종류"] not in (*EVIDENCE, "정리"):
        raise ValueError("작업 종류를 기능, 버그, 성능, 리팩터링, 도구, 문서 중에서 정하세요.")
    if fields["실기기 확인"] not in ("필요", "해당 없음"):
        raise ValueError("실기기 확인이 필요한지 구분하세요.")
    evidence = {"버그": "bug-verify.md", "성능": "perf-compare.md"}.get(fields["작업 종류"])
    if evidence:
        path = plan.with_name(evidence)
        if not path.is_file() or not path.read_text().strip():
            raise ValueError(f"수정 전 재현이나 측정 결과를 {path}에 남기세요.")
    if len(set(fields.values())) != len(fields):
        raise ValueError("작업 기준의 각 항목을 구체적으로 구분하세요.")
    return fields


def install(separate: bool) -> None:
    hooks = Path(".git/hooks")
    if not CHECK.is_file() or not os.access(HERE, os.X_OK) or Path(git("rev-parse", "--git-path", "hooks")).resolve() != hooks.resolve():
        raise ValueError("프로젝트 검사 파일과 기존 Git hooksPath를 확인하세요.")
    settings = STATE / "project.json"
    config = project() if settings.exists() else {}
    separate = separate or config.get("separate_changes", False)
    names = HOOKS + ("commit-msg",) if separate else HOOKS
    for name in names:
        dest = hooks / name
        if os.path.lexists(dest) and dest.resolve() != HERE:
            raise ValueError(f"기존 훅을 보존했습니다. 먼저 {dest}을 확인하세요.")
    hooks.mkdir(exist_ok=True)
    STATE.mkdir(exist_ok=True)
    for folder in ("tasks", "proofs"):
        (STATE / folder).mkdir(exist_ok=True)
    if not config:
        branch = git("branch", "--show-current")
        if not branch:
            raise ValueError("작업 브랜치에서 설치하세요.")
        config = {"branch": branch, "initial": git("rev-parse", "HEAD"),
                  "origin": digest(git("remote", "get-url", "--push", "origin"))}
    if separate:
        config["separate_changes"] = True
    save(settings, config)
    for name in names:
        if not (hooks / name).is_symlink():
            (hooks / name).symlink_to(HERE)
    print("설치됨", Path.cwd())


def project() -> dict:
    config = json.loads((STATE / "project.json").read_text())
    if config["branch"] != git("branch", "--show-current"):
        raise ValueError("등록한 브랜치에서 진행하세요. " + config["branch"])
    return config


def task_state() -> Path:
    if Path(".git").is_file():
        return Path(git("rev-parse", "--absolute-git-dir")) / STATE.name
    return STATE


def settings() -> dict:
    # 설치된 개인 프로젝트의 Git 검사를 일반 작업 경로로 대체하지 않는다.
    if (STATE / "project.json").exists() or Path(".git/hooks/pre-commit").resolve() == HERE:
        return project()
    return {}


def criteria_for(plan: Path, config: dict) -> dict[str, str]:
    if config:
        return brief(plan)
    fields = section(plan, "작업 기준", ("작업 종류", "목적"))
    if fields["작업 종류"] not in (*EVIDENCE, "정리"):
        raise ValueError("한 작업에 한 종류만 등록하세요. " + ", ".join(EVIDENCE))
    return fields


def head() -> str:
    result = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"],
                            capture_output=True, text=True)
    if result.returncode == 0:
        return result.stdout.strip()
    # 최초 커밋은 빈 트리와 비교한다. 저장소가 사용하는 해시 형식을 그대로 따른다.
    return subprocess.run(["git", "hash-object", "-w", "-t", "tree", "--stdin"], input="",
                          text=True, capture_output=True, check=True).stdout.strip()


def whole_project(config: dict) -> bool:
    return bool(config) or Path("PROJECT-CONFIG.md").is_file()


def tasks() -> list[dict]:
    return [json.loads(path.read_text()) for path in (task_state() / "tasks").glob("*.json")]


def active_files(task: dict) -> set[str]:
    names = set(task["paths"])
    if "branch" in task and task["branch"] != git("branch", "--show-current"):
        return set()
    if head() == task["base"]:
        return names
    history = "HEAD" if git("cat-file", "-t", task["base"]) == "tree" else task["base"] + "..HEAD"
    changed = git("log", "--no-show-signature", "--format=", "--no-renames", "--name-only", "-z", history,
                  "--", *sorted(names))
    return names.difference(changed.split("\0"))


def structure(plan: Path) -> str:
    """계획의 구조 결정 값."""
    value = section(plan, "설계 점검", (STRUCTURE,))[STRUCTURE]
    decided = re.fullmatch(r"(?:영향 없음|승인)\. +(\S.*)", value)
    if not decided or placeholder(decided[1]):
        raise ValueError(f"설계 점검의 '{STRUCTURE}'은 '영향 없음. <근거>'나 '승인. <정한 것과 그 근거나 사용자 답의 출처>'로 적으세요. "
                         "상태를 갖는 곳, 저장하는 값과 뜻, 모듈 경계와 port, 새 의존성, 외부 연동과 권한 가운데 바뀌는 것이 "
                         "있으면 ~/.claude/lib/gates.md 작업 분리 절대로 정하거나 사용자에게 먼저 물으세요.")
    return value


def design(plan: Path, kind: str, structured: bool) -> str:
    """설계 점검의 지문. structured는 등록 기록에 구조 결정이 있는지다."""
    if kind == "문서":
        return ""
    details = section(plan, "설계 점검", DESIGN + ((STRUCTURE,) if structured else ()))
    if len(set(details.values())) != len(details):
        raise ValueError("전체 탐색, 시스템 설계, 데이터 수명에 각 근거를 남기세요.")
    return digest(json.dumps(details))


def signals(rev: str) -> dict[str, tuple[re.Pattern, re.Pattern]]:
    """rev의 PROJECT-CONFIG.md가 정한 구조 신호의 이름별 경로 정규식과 줄 정규식. rev가 빈 값이면 스테이징한 파일을 읽는다."""
    where = rev + ":PROJECT-CONFIG.md"
    rules = {}
    for name, value in entries(revision_text(where) or "", "구조 신호", where).items():
        path, _, line = (part.strip() for part in value.partition(" :: "))
        try:
            if not path or not line:
                raise ValueError("' :: ' 앞뒤를 채우세요.")
            rules[name] = re.compile(path), re.compile(line)
        except (ValueError, re.error) as error:
            raise ValueError(f"{where}의 '## 구조 신호'에서 '{name}' 값을 '<경로 정규식> :: <줄 정규식>'으로 고치세요. "
                             f"{error}") from error
    return rules


def signalled(rules: dict[str, tuple[re.Pattern, re.Pattern]], *revisions: str) -> str:
    """git diff revisions에서 새로 생긴 이름을 신호마다 모은 글. 같은 변경에서 지운 이름은 옮긴 것으로 보고 뺀다."""
    # 파일이 symlink로 바뀌면 이름 하나에 diff가 둘 나온다. 더하고 지우고 고친 파일만 읽어 이름과 diff의 순서를 맞춘다.
    options = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--submodule=short", "--diff-filter=ADM")
    names = raw_git(*options, "--name-only", "-z", *revisions).split("\0")
    patch = raw_git(*options, "-U0", *revisions)
    added, removed = ({name: set() for name in rules} for _ in range(2))
    # 변경 줄은 +, -, @, \로 시작하므로 줄 머리의 'diff --git'은 늘 다음 파일의 시작이다.
    for path, body in zip(names, re.split(r"^diff --git ", patch, flags=re.M)[1:]):
        lines = body.partition("\n@@")[2].split("\n")
        for name, (where, what) in rules.items():
            for line in lines if where.fullmatch(path) else ():
                match = what.search(line[1:]) if line[:1] in ("+", "-") else None
                if match:
                    label = next(filter(None, match.groups()), match[0].strip())
                    (added if line[0] == "+" else removed)[name].add(label)
    found = {name: sorted(added[name] - removed[name]) for name in rules}
    shown = "; ".join(f"{name} {', '.join(labels)}" for name, labels in found.items() if labels)
    return shown.encode(errors="replace").decode()


def list_signals(since: str) -> None:
    """since 뒤의 커밋 가운데 구조 신호가 있는 것과 그 커밋을 만든 계획의 구조 결정을 옛것부터 보인다."""
    rules = signals("HEAD")
    if not rules:
        raise ValueError("HEAD의 PROJECT-CONFIG.md에 '## 구조 신호' 절이 없습니다.")
    for commit, parents, tree, title, _ in reversed(history(git("rev-parse", "--verify", since + "^{commit}"))):
        found = signalled(rules, parents[0], commit) if len(parents) == 1 else ""
        if found:
            proof = STATE / "proofs" / f"{parents[0]}-{tree}.json"
            decided = json.loads(proof.read_text()).get(STRUCTURE) if proof.is_file() else None
            print(f"{commit[:12]} {title}\n  구조 신호: {found}\n  계획의 {STRUCTURE}: {decided or '기록 없음'}")


def raw_git(*args: str) -> str:
    """UTF-8이 아닌 제목과 파일 이름도 같은 이름끼리 같게 비교되도록 surrogateescape로 읽는다."""
    return subprocess.run(["git", "--literal-pathspecs", *args], check=True,
                          stdout=subprocess.PIPE).stdout.decode(errors="surrogateescape")


def history(initial: str) -> list[tuple[str, list[str], str, str, set[str]]]:
    """initial 뒤부터 HEAD까지 커밋마다 해시, 부모들, 트리, 제목, 바뀐 파일을 git log 순서(최신부터)로."""
    output = raw_git("log", "--no-show-signature", "--no-renames", "--name-only", "-z",
                     "--format=%x1e%H%x00%P%x00%T%x00%s%x00", initial + "..HEAD")
    # 제목과 파일 이름에는 NUL이 없으므로 구분 문자 뒤에 해시와 NUL이 오는 자리만 레코드의 시작이다.
    # 이름 칸은 파일이 없으면 "\0", 있으면 "\0\n"으로 시작한다. 빈 이름은 없으므로 꾸민 레코드는 이 꼴이 될 수 없다.
    lead, *records = re.split(rf"\x1e(?=[0-9a-f]{{{len(initial)}}}\0)", output)
    if lead:
        raise ValueError(f"{initial}..HEAD 이력을 읽지 못했습니다. 첫 커밋 앞에 '{lead[:80]}' 글이 있습니다. "
                         "git log 출력에 글을 더하는 git 설정(log.showSignature 같은)을 확인하세요.")
    rows = [record.split("\0", 4) for record in records]
    broken = next((row[0] for row in rows if len(row) != 5 or not (row[4] == "\0" or row[4].startswith("\0\n"))), None)
    if broken:
        raise ValueError(f"{initial}..HEAD 이력을 읽지 못했습니다. {broken[:12]} 커밋의 제목이나 파일 이름에 구분 문자 0x1E와 "
                         "해시 꼴의 글이 이어졌는지 확인하고, 그렇다면 그 커밋을 다른 제목과 이름으로 다시 만드세요.")
    return [(commit, parents.split(), tree, subject,
             set(names.removeprefix("\0").removeprefix("\n").split("\0")) - {""})
            for commit, parents, tree, subject, names in rows]


def last_proofs(initial: str) -> dict[str, dict]:
    """계획마다 마지막 커밋의 검사 기록."""
    found = {}
    for _, parents, tree, _, _ in history(initial):
        proof = STATE / "proofs" / f"{'-'.join(parents)}-{tree}.json"
        if proof.is_file():
            previous = json.loads(proof.read_text())
            found.setdefault(previous["plan"], previous)
    return found


def committed_criteria(initial: str) -> dict[str, str]:
    """계획마다 마지막 커밋에서 검사한 작업 기준의 지문."""
    return {plan: proof["criteria"] for plan, proof in last_proofs(initial).items()}


def check_plan_kind(criteria: str, committed: dict) -> None:
    # 등록을 해제해도 이전 커밋과 연결된 기준과 검토 기록을 덮어쓸 수 없다.
    if committed.get("criteria", criteria) != criteria:
        raise ValueError("이미 커밋한 계획의 작업 기준입니다. 다른 목적은 별도 폴더의 계획으로 분리하세요.")


def new_rules(plan: Path, kind: str, device: str, previous: dict, installed: dict) -> dict:
    """계획 기록에 더할 키. previous는 같은 계획의 등록 기록이나 커밋 기록이고 installed는 설치 설정이다."""
    if kind in ("문서", "도구") or (previous and "core" not in previous):
        return {}
    config = project_config(installed)
    if not config["core"]:
        return {}
    rules = {"core": sorted(config["core"])}
    if kind in ("기능", "버그"):
        listing = {**SITUATIONS, **config["situations"]}
        rules["situations"] = answers(plan, previous.get("situations", listing), listing)
        check_answers(rules["situations"], device)
    return rules


def changed_after_commit(config: dict) -> list[str]:
    # 커밋 뒤 작업 기준을 고치면 finish와 push에서야 드러나므로 등록한 계획을 status에서 미리 대조한다.
    committed = committed_criteria(config["initial"])
    changed = []
    for task in tasks():
        plan = Path(task["plan"])
        if task["plan"] not in committed or handover(plan):
            continue
        try:
            criteria = digest(json.dumps(criteria_for(plan, config)))
        except (OSError, ValueError):
            criteria = ""
        if criteria != committed[task["plan"]]:
            changed.append(task["plan"])
    return changed


def inspection(task: dict, parent: str, paths: set[str]) -> str:
    if paths != set(task["paths"]):
        raise ValueError("한 커밋의 실제 변경 파일만 정확히 등록하세요. " + HELP)
    # --only 커밋에 들어가지 않는 다른 작업의 스테이징 내용은 제외한다.
    delta = git("diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z", parent, "--", *sorted(paths))
    return "커밋 점검 " + digest(parent + delta)


def registered(plan: Path) -> dict:
    task = next((item for item in tasks() if item["plan"] == str(plan)), None)
    if not task or "kind" not in task:
        raise ValueError(HELP)
    if require_task(set(task["paths"])) != task:
        raise ValueError(HELP)
    return task


def inspect(plan: Path) -> None:
    task = registered(plan)
    parent = head()
    paths = set(task["paths"])
    staged = changed_files(parent, git("write-tree")).intersection(paths)
    heading = inspection(task, parent, staged)
    print(git("diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-renames", parent, "--", *sorted(paths)))
    if parent != head() or heading != inspection(task, parent, staged):
        raise ValueError("점검 중 변경이 생겼습니다. 다시 확인하세요.")
    kind = task["kind"]
    if STRUCTURE in task:
        try:
            found = signalled(signals("HEAD"), "--cached", parent, "--", *sorted(paths))
        except ValueError as error:
            found = ""
            print(f"\n구조 신호를 읽지 못했습니다. 커밋은 막지 않습니다. {error}")
        if found:
            print(f"\n구조 신호: {found}\n계획의 {STRUCTURE}: {task[STRUCTURE]}\n"
                  "사용자가 정하지 않은 구조 변경이면 커밋하지 말고 먼저 물으세요. 이름만 걸리고 구조가 그대로면 그 까닭을 "
                  "커밋 점검의 근거에 적고 커밋하세요.")
    print(f"\n## {heading}\n- 커밋 제목: [{kind}] <한 목적만 기술>\n- {EVIDENCE[kind]}: <실제 차이와 검증 근거>")


def review_commit(task: dict, heading: str) -> dict:
    kind = task["kind"]
    path = Path(task["plan"]).with_name("review-log.md")
    if not path.is_file() or "## " + heading not in path.read_text():
        raise ValueError(f"gate.py inspect로 이번 차이를 확인하고 {path}에 '## {heading}' 점검을 남기세요.")
    fields = section(path, heading, ("커밋 제목", EVIDENCE[kind]), exclusive=True)
    title = fields["커밋 제목"]
    prefix = f"[{kind}] "
    if not title.startswith(prefix) or not title[len(prefix):].strip() or "<" in title or any(
            f"[{label}]" in title[len(prefix):] for label in EVIDENCE):
        raise ValueError(f"커밋 제목은 {prefix}로 시작하고 한 목적만 담으세요.")
    return {"heading": heading, "title": title, "evidence": digest(json.dumps(fields))}


def check_record(task: dict) -> None:
    if "kind" in task and review_commit(task, task["review"]["heading"]) != task["review"]:
        raise ValueError("커밋 점검 당시의 근거를 확인하세요.")


def check_title(task: dict, title: str) -> None:
    if "kind" in task and task["review"]["title"] != title:
        raise ValueError("확인한 커밋 제목과 다릅니다. 다른 목적의 변경은 별도 계획과 커밋으로 분리하세요.")


def check_snapshot(paths: set[str], kind: str, tree: str) -> None:
    with tempfile.TemporaryDirectory(prefix="app-develop-") as folder:
        root = Path(folder) / "source"
        env = os.environ | {"GIT_INDEX_FILE": str(Path(folder) / "index")}
        subprocess.run(["git", "read-tree", tree], env=env, check=True)
        subprocess.run(["git", "checkout-index", "--all", "--prefix=" + str(root) + "/"], env=env, check=True)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        # 사본에는 .git이 없다. 검사가 앞선 이력을 봐야 하면 이 둘로 원래 저장소에서 읽는다.
        clean.update(APP_DEVELOP_KIND=kind, APP_DEVELOP_REPO=str(Path.cwd()), APP_DEVELOP_TREE=tree)
        subprocess.run([sys.executable, "-I", "-B", str(CHECK), *sorted(paths)],
                       cwd=root, env=clean, check=True)


def quality(report: dict, kind: str) -> None:
    if len(set(report[k] for k in QUALITY)) != len(QUALITY):
        raise ValueError("전체 검토와 설계, 데이터, 리팩터링 근거를 각각 남기세요.")
    verdict, _, reason = report["리팩터링 판정"].partition(" ")
    allowed = ("완료",) if kind == "리팩터링" else ("유지", "분리")
    if verdict not in allowed or not reason.strip():
        raise ValueError(f"이 작업의 리팩터링 판정은 {' 또는 '.join(allowed)}와 근거를 적으세요.")


def merge_head_file() -> Path:
    return Path(git("rev-parse", "--git-path", "MERGE_HEAD"))


def commit(plan: Path, message: Path | None = None) -> None:
    if merge_head_file().is_file():
        raise ValueError("머지 중에는 gate.py commit을 쓰지 않습니다. 원격 기본 브랜치를 머지했으면 충돌을 풀고 git add한 뒤 "
                         "gate.py merge-commit을 실행하세요.")
    task = registered(plan)
    paths = set(task["paths"])
    parent = head()
    staged = changed_files(parent, git("write-tree"))
    if message is not None and staged != paths:
        raise ValueError("실제 커밋에 다른 목적의 파일이 섞였습니다.")
    review = review_commit(task, inspection(task, parent, staged.intersection(paths)))
    config = settings()
    if not config and whole_project(config) and task["kind"] != "문서":
        quality(section(plan.with_name("review-log.md"), "전체 검토", QUALITY), task["kind"])
    if message is not None:
        check_title(dict(task, review=review), message.read_text().partition("\n")[0])
        return
    args = ["git"]
    if not config:
        # 이 커밋에만 검사를 추가한다. 기존 Git 훅과 사용자가 직접 하는 커밋은 그대로 둔다.
        command = shlex.join([sys.executable, "-I", "-B", str(HERE), "check-message", str(plan)])
        args += ["-c", "hook.ai-change-review.event=commit-msg", "-c", "hook.ai-change-review.command=" + command]
    args += ["--literal-pathspecs", "commit", "-m", review["title"]]
    if staged != paths:
        if git("diff", "--name-only", "-z", "--", *sorted(paths)):
            raise ValueError("다른 작업의 스테이징과 같은 파일의 미등록 변경이 함께 있습니다. 검토한 변경을 분리하세요.")
        args += ["--only", "--", *sorted(paths)]
    subprocess.run(args, check=True)


def commit_default_branch_merge() -> None:
    merging = merge_head_file()
    if not merging.is_file():
        raise ValueError("진행 중인 머지가 없습니다. gate.py merge-commit은 원격 기본 브랜치를 git merge로 받다 충돌을 푼 뒤에만 "
                         "씁니다. 다른 변경은 gate.py start, inspect, commit으로 커밋하세요.")
    found = subprocess.run(["git", "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], capture_output=True, text=True)
    if found.returncode:
        raise ValueError("origin/HEAD가 없어 원격 기본 브랜치를 알 수 없습니다. git remote set-head origin --auto로 기록한 뒤 "
                         "다시 실행하세요.")
    default = found.stdout.strip()
    name = default.removeprefix("refs/remotes/")
    parent = head()
    merged = set()
    for incoming in merging.read_text().split():
        if subprocess.run(["git", "merge-base", "--is-ancestor", incoming, default]).returncode:
            raise ValueError(f"머지하는 커밋 {incoming[:12]}이 {name}에 없습니다. gate.py merge-commit은 원격 기본 브랜치의 "
                             f"커밋을 머지할 때만 씁니다. git fetch origin 뒤 {name}을 머지했는지 확인하세요. 다른 브랜치의 "
                             "머지는 git merge --abort로 취소하고 사용자에게 확인받으세요.")
        merged |= changed_files(git("merge-base", parent, incoming), incoming)
    unresolved = set(git("diff", "--name-only", "--diff-filter=U", "-z").split("\0")) - {""}
    if unresolved:
        raise ValueError(f"충돌을 풀지 않은 파일이 있습니다. {', '.join(sorted(unresolved))}. 풀고 git add한 뒤 다시 실행하세요.")
    extra = changed_files(parent, git("write-tree")) - merged
    if extra:
        raise ValueError(f"{name}이 바꾸지 않은 파일이 스테이징돼 있습니다. {', '.join(sorted(extra))}. "
                         "git restore --staged -- <경로>로 빼고 머지 커밋 뒤 gate.py start, inspect, commit으로 따로 커밋하세요.")
    subprocess.run(["git", "commit", "--no-edit"], check=True)


def tracked_file(path: Path) -> bool:
    """HEAD에 path가 폴더가 아닌 파일로 있는지."""
    return subprocess.run(["git", "cat-file", "-t", f"HEAD:{path}"], capture_output=True).stdout.strip() == b"blob"


def register(plan: Path, files: list[str]) -> None:
    config = settings()
    plan = plan.resolve(strict=True)
    if plan.is_relative_to(Path.cwd()) or not files:
        raise ValueError("저장소 밖의 계획과 변경할 파일을 지정하세요.")
    criteria = criteria_for(plan, config)
    kind = criteria["작업 종류"]
    if kind == "정리":
        kind = "리팩터링"
    names = set()
    for name in files:
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or path.is_dir() or path.parts[0] == ".git" or not path.resolve().is_relative_to(Path.cwd()):
            raise ValueError("저장소 안의 개별 파일 경로가 필요합니다. " + name)
        # 이력 읽기(history)를 지키는 검사라 설치한 저장소만 막는다. 레코드의 시작으로 읽히는 이름은 추적 중이어도 막는다.
        # 설치 뒤 처음 바꾸는 커밋이 그 이름을 이력 읽기 범위에 넣는다.
        if config and re.search(rf"\x1e[0-9a-f]{{{len(config['initial'])}}}$", name):
            raise ValueError("파일 이름이 제어 문자 0x1E와 해시 꼴의 글로 끝납니다. 새 파일이면 이름을 바꾸세요. 이미 추적 중인 "
                             f"파일은 바꾸거나 지운 커밋이 이 저장소의 이력 읽기를 막아 등록하지 않습니다. {name!r}")
        if config and CONTROL.search(name) and not tracked_file(path):
            raise ValueError(f"파일 이름에 제어 문자가 있습니다. 이름을 바꾸세요. {name!r}")
        names.add(str(path))
    state = task_state()
    (state / "tasks").mkdir(parents=True, exist_ok=True)
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = tasks()
        previous = next((task for task in existing if task["plan"] == str(plan)), {})
        if previous.get("kind", kind) != kind:
            raise ValueError("진행 중인 작업의 종류를 바꿀 수 없습니다. 다른 목적은 별도 계획으로 분리하세요.")
        for task in existing:
            if task["plan"] != str(plan) and not names.isdisjoint(task["paths"]) and names.intersection(active_files(task)):
                raise ValueError("먼저 등록한 작업과 범위가 겹칩니다. " + task["plan"])
        key = digest(str(plan))
        record = dict(plan=str(plan), base=head(), paths=sorted(names), criteria=digest(json.dumps(criteria)))
        if not config:
            record.update(kind=kind, branch=git("branch", "--show-current"))
        elif config.get("separate_changes"):
            committed = last_proofs(config["initial"]).get(str(plan), {})
            check_plan_kind(record["criteria"], committed)
            record.update(kind=kind)
            record.update(new_rules(plan, kind, criteria["실기기 확인"], previous or committed, config))
        if "kind" in record and whole_project(config):
            earlier = previous or (committed if config else {})
            if kind != "문서" and (not earlier or STRUCTURE in earlier):
                record[STRUCTURE] = structure(plan)
            record["design"] = design(plan, kind, STRUCTURE in record)
        save(state / "tasks" / (key + ".json"), record)
    print(f"작업 기준 등록 완료. {plan} ({len(names)}개 경로)")
    if "core" in record:
        print(f"새 계획 규칙 적용. 상황 점검 {len(record.get('situations', {}))}개, "
              f"마감 때 판정할 핵심 기능: {', '.join(record['core'])}")


def require_task(names: set[str]) -> dict:
    config = settings()
    for task in tasks():
        if names and names.issubset(task["paths"]) and names.issubset(active_files(task)):
            criteria = criteria_for(Path(task["plan"]), config)
            if task["criteria"] != digest(json.dumps(criteria)):
                raise ValueError("등록 후 작업 기준이 변경됐습니다. " + HELP)
            if not config and task.get("branch") != git("branch", "--show-current"):
                raise ValueError("현재 브랜치의 작업을 다시 등록하세요. " + HELP)
            if not config or config.get("separate_changes"):
                if "kind" not in task or whole_project(config) != ("design" in task):
                    raise ValueError("프로젝트에 맞는 확인 항목을 보완하고 다시 등록하세요. " + HELP)
                if "design" in task and design(Path(task["plan"]), task["kind"], STRUCTURE in task) != task["design"]:
                    raise ValueError("설계 점검을 보완하고 다시 등록하세요. " + HELP)
                if "situations" in task and answers(Path(task["plan"]), task["situations"]) != task["situations"]:
                    raise ValueError("등록 후 상황 점검이 바뀌었습니다. 다시 등록하세요. " + HELP)
            return task
    raise ValueError(HELP + " 대상 " + ", ".join(sorted(names)[:5]))


def changed_files(parent: str, tree: str) -> set[str]:
    return set(git("diff", "--no-renames", "--name-only", "-z", parent, tree, "--").split("\0")) - {""}


def check_commit() -> None:
    parent = git("rev-parse", "HEAD")
    tree = git("write-tree")
    paths = changed_files(parent, tree)
    task = require_task(paths)
    subprocess.run(["git", "diff", "--check", parent, tree], check=True)
    proof = task.copy()
    kind = task.get("kind", "")
    if kind:
        if (Path(".git/hooks") / "commit-msg").resolve() != HERE:
            raise ValueError("commit-msg 훅을 확인하고 분리 검사를 다시 설치하세요.")
        heading = inspection(task, parent, paths)
        proof["review"] = review_commit(task, heading)
        if CONTROL.search(proof["review"]["title"]):
            raise ValueError(f"커밋 제목에 탭 같은 제어 문자가 있습니다. review-log.md의 커밋 제목을 고치세요. "
                             f"{proof['review']['title']!r}")
    if kind == "리팩터링":
        print("리팩터링 전 검사", parent[:12], flush=True)
        check_snapshot(paths, kind, git("rev-parse", parent + "^{tree}"))
    if "PROJECT-CONFIG.md" in paths and settings().get("separate_changes"):
        committed_config("")
        signals("")
    check_snapshot(paths, kind, tree)
    if parent != git("rev-parse", "HEAD") or tree != git("write-tree") or task != require_task(paths):
        raise ValueError("검사 중 커밋 대상이 바뀌었습니다. 다시 검사하세요.")
    check_record(proof)
    save(STATE / "proofs" / f"{parent}-{tree}.json", proof)
    print("커밋 검사 통과", tree[:12])


def checked_change(commit: str, parents: list[str], tree: str, subject: str) -> dict:
    if len(parents) != 1:
        raise ValueError("검증하지 않은 이력이나 병합 커밋이 포함됐습니다.")
    proof = STATE / "proofs" / f"{parents[0]}-{tree}.json"
    if not proof.is_file():
        raise ValueError("검증 기록이 없는 커밋이 포함됐습니다. " + commit[:12])
    task = json.loads(proof.read_text())
    if "kind" in task:
        check_title(task, subject)
    return task


def verified_change(commit: str) -> tuple[str, dict]:
    parents, tree, subject = raw_git("show", "--no-show-signature", "-s", "--format=%P%x00%T%x00%s",
                                     commit).rstrip("\n").split("\0")
    task = checked_change(commit, parents.split(), tree, subject)
    return parents.split()[0], task


def latest_commit(plan: Path, *, recheck: bool = True) -> str:
    initial = project()["initial"]
    changes = {change[0]: change for change in history(initial)}
    current = git("rev-parse", "HEAD")
    later = {}
    touched = set()
    tip = None
    while current != initial:
        if current in changes:
            _, parents, tree, subject, files = changes[current]
            task = checked_change(current, parents, tree, subject)
            parent = parents[0]
        else:
            # initial의 조상에 닿은 이력은 지금처럼 한 커밋씩 검사해 같은 오류를 낸다.
            parent, task = verified_change(current)
            files = changed_files(parent, current)
        if task["plan"] == str(plan):
            tip = tip or current
            if not later or not recheck:
                return tip
            touched.update(files)
        elif not tip:
            later[current] = files
        current = parent
    if not tip:
        raise ValueError("이 작업에서 검사한 커밋이 없습니다.")
    overlap = next((commit for commit, files in later.items() if touched.intersection(files)), None)
    if overlap and not handover(plan):
        check_recheck(plan, overlap)
    return tip


def check_recheck(plan: Path, overlap: str) -> None:
    report = plan.with_name("review-log.md")
    guide = (f"{overlap}에서 시험과 실기기 확인을 다시 하고 겹친 변경을 리뷰한 뒤 {report}의 '## 재검증' 절에 "
             + ", ".join(f"'- {key}:'에 {meaning}" for key, meaning in RECHECK.items()) + "을 한 줄씩 적으세요.")
    if not report.is_file() or not re.search(r"^## 재검증[ \t]*$", report.read_text(), re.M):
        raise ValueError("이후 다른 작업이 같은 파일을 바꿨습니다. " + guide)
    try:
        fields = section(report, "재검증", tuple(RECHECK))
    except ValueError as error:
        raise ValueError(f"{error} {guide}") from error
    if fields["재검증 커밋"] != overlap:
        raise ValueError(f"재검증 커밋 {fields['재검증 커밋']}은 이 작업 뒤 같은 파일을 마지막으로 바꾼 커밋이 아닙니다. "
                         + guide)
    if fields["실기기 근거"] == "해당 없음" and device_check(plan) == "필요":
        raise ValueError("이 계획은 실기기 확인이 필요하므로 실기기 근거에 재검증 커밋 판의 폰 확인 근거를 적으세요.")


def device_check(plan: Path) -> str:
    return section(plan, "작업 기준", ("실기기 확인",))["실기기 확인"]


def handover(plan: Path) -> dict[str, str] | None:
    report = plan.with_name("review-log.md")
    if not report.is_file() or not re.search(r"^## 이어받음[ \t]*$", report.read_text(), re.M):
        return None
    return section(report, "이어받음", HANDOVER)


def decision_names(plan: Path) -> set[str]:
    """훅이 대조할 '## 중간 결정'의 이름. 꼴이 맞는 줄만 센다. 읽지 못하면 예외를 내고 부른 훅이 질문을 막지 않는다."""
    text = plan.read_text(errors="replace")
    names = set()
    for header in re.finditer(r"^## 중간 결정[ \t]*$", text, re.M):
        body = re.split(r"^#+ ", text[header.end():], maxsplit=1, flags=re.M)[0]
        names.update(match[1].strip() for match in DECISION_LINE.finditer(body))
    return names


def decisions(plan: Path) -> dict[str, str]:
    """'## 중간 결정'의 이름별 계획 항목. 줄이 꼴에 맞지 않으면 그 줄을 짚는다."""
    found = {}
    for name, value in entries(plan.read_text(), "중간 결정", str(plan)).items():
        item, dot, reason = (part.strip() for part in value.partition(". "))
        if not dot or not item or not reason or placeholder(reason):
            raise ValueError(f"{plan}의 '## 중간 결정'에서 '{name}' 줄을 {DECISION_FORM} 꼴로 고치세요.")
        found[name] = item
        if item == "다른 작업" and not other_work(plan, reason):
            raise ValueError(f"{plan}의 '## 중간 결정'에서 '{name}'은 다른 작업입니다. 까닭 자리에 그 작업의 plan.md "
                             "절대경로(이 계획이 아닌 것, ~/로 시작해도 된다)나 카드 주소를 적으세요.")
    return found


def other_work(plan: Path, reason: str) -> bool:
    if re.search(URL, reason):
        return True
    paths = (Path(word).expanduser() for word in re.findall(r"~?/\S*plan\.md", reason))
    return any(path.name == "plan.md" and path.is_file() and not path.samefile(plan) for path in paths)


def check_decisions(plan: Path, task: dict) -> dict[str, str]:
    found = decisions(plan)
    known = {*task.get("situations", {}), *SITUATIONS, *DECISION_ITEMS}
    # 설정은 앞 목록에 없는 항목이 있을 때만 읽는다(git 호출을 늘리지 않는다).
    if not set(found.values()) <= known:
        known.update(project_config(settings())["situations"])
    unknown = sorted(name for name, item in found.items() if item not in known)
    if unknown:
        raise ValueError(f"{plan}의 '## 중간 결정'에서 {', '.join(unknown)}의 계획 항목이 상황 이름이나 "
                         f"{', '.join(DECISION_ITEMS)}이 아닙니다. 새 상황이면 문서 계획으로 PROJECT-CONFIG.md의 "
                         "'## 계획 때 답할 상황'에 더해 커밋한다. 그래야 다음 계획부터 처음에 답합니다.")
    return found


def finish_taken_over(plan: Path, head: str, task: dict, taken: dict[str, str]) -> tuple[bool, None]:
    # 하위 계획이 이 계획의 마지막 커밋을 이어받아 마감했으면 이 계획의 작업 기준과 최종 판정 대신 하위 마감을 대조한다.
    child = Path(taken["이어받은 계획"])
    if task["plan"] != str(plan) or taken["이어받은 커밋"] != head:
        raise ValueError("이어받은 커밋에 이 계획의 마지막 커밋 전체 해시를 적으세요. " + head)
    if not child.is_absolute() or child.name != "plan.md" or child.parent.parent != plan.parent:
        raise ValueError("이어받은 계획에 이 계획 폴더 바로 아래 하위 폴더의 plan.md 절대경로를 적으세요.")
    check_record(task)
    # push처럼 하위 계획의 마지막 커밋으로 마감을 대조한다. 그 뒤 다른 작업이 같은 파일을 바꾼 것은 하위 계획의 finish가 알린다.
    tip = latest_commit(child, recheck=False)
    if subprocess.run(["git", "merge-base", "--is-ancestor", head, tip]).returncode:
        raise ValueError("이어받은 계획의 마지막 커밋이 이 계획의 마지막 커밋 뒤에 있어야 합니다.")
    by_tests, _ = finish(child, tip)
    if device_check(plan) == "필요" and device_check(child) != "필요":
        raise ValueError("이 계획은 실기기 확인이 필요하므로 이어받은 계획도 실기기 확인을 마쳐야 합니다.")
    # 이 계획의 글은 커밋 뒤에 바뀌었을 수 있으므로 커밋 기록의 시험만 이어받은 결과에서 찾는다.
    check_situation_tests(task.get("situations", {}), tip)
    if task.get("core") and not verified_change(tip)[1].get("core"):
        raise ValueError("이 계획은 핵심 기능 판정을 받는 계획이므로 이어받은 계획도 켠 프로젝트의 새 계획으로 등록해 "
                         "핵심 기능 판정까지 마쳐야 합니다.")
    # 이 계획의 글은 커밋 기록과 대조되지 않으므로 종류는 기록에서 읽고, 기록에 없을 때(작업 분리 없는 설치)만 글을 본다.
    if by_tests and (task.get("kind") or section(plan, "작업 기준", ("작업 종류",))["작업 종류"]) != "버그":
        raise ValueError("이어받은 계획이 시험 근거로 마감했습니다. 버그가 아닌 계획은 이어받은 계획이 실기기 확인을 마쳐야 합니다.")
    return by_tests, None


def finish(plan: Path, head: str) -> tuple[bool, dict[str, str] | None]:
    """head까지의 마감을 확인하고 시험 근거로 마감했는지와 중간 결정(이름별 계획 항목)을 돌려준다.
    시험 근거는 이어받음으로 닫으면 이어받은 계획의 값이다. 중간 결정은 기록에 핵심 기능 이름이 없거나 이어받음으로 닫으면 None이다."""
    _, task = verified_change(head)
    taken = handover(plan)
    if taken:
        return finish_taken_over(plan, head, task, taken)
    fields = brief(plan)
    if task["plan"] != str(plan) or task["criteria"] != digest(json.dumps(fields)):
        raise ValueError("이 커밋에서 검증한 작업과 기준을 확인하세요.")
    required = REVIEW
    if "kind" in task:
        if design(plan, task["kind"], STRUCTURE in task) != task["design"]:
            raise ValueError("커밋에서 확인한 시스템 설계와 데이터 수명을 대조하세요.")
        check_record(task)
        if "situations" in task:
            check_situations(plan, task, head)
        if task["kind"] != "문서":
            required += QUALITY
    report = section(plan.with_name("review-log.md"), "최종 판정", required)
    if "전체 검토" in report:
        quality(report, task["kind"])
    by_tests = report["실기기"] == "시험 근거"
    if by_tests and (fields["작업 종류"], fields["실기기 확인"]) != ("버그", "필요"):
        raise ValueError("'- 실기기: 시험 근거'는 작업 종류가 버그이고 실기기 확인이 필요인 계획만 씁니다. "
                         "이 계획은 실기기 확인 결과를 적으세요.")
    expected = "통과" if fields["실기기 확인"] == "필요" else "해당 없음"
    if report["대상 커밋"] != head or report["리뷰"] != "통과" or report["실기기"] not in (expected, "시험 근거"):
        raise ValueError("이번 커밋의 리뷰와 비교, 실기기 확인 결과를 대조하세요.")
    if by_tests:
        check_close_by_tests(plan, head)
    core = task.get("core") or (sorted(project_config(settings())["core"]) if by_tests else [])
    if core:
        check_core_verdict(plan, core, head)
    return by_tests, check_decisions(plan, task) if task.get("core") else None


def plan_files(plan: Path, commit: str) -> set[str]:
    """commit과 그 조상 가운데 이 계획의 커밋이 바꾼 파일."""
    changes = {change[0]: change for change in history(project()["initial"])}
    files = set()
    while commit in changes:
        _, parents, tree, _, names = changes[commit]
        proof = STATE / "proofs" / f"{'-'.join(parents)}-{tree}.json"
        if proof.is_file() and json.loads(proof.read_text())["plan"] == str(plan):
            files.update(names)
        commit = parents[0] if parents else ""
    return files


def check_close_by_tests(plan: Path, commit: str) -> None:
    report = plan.with_name("review-log.md")
    guide = (f"{report}의 '## 시험 근거 마감' 절에 "
             + ", ".join(f"'- {key}:'에 {meaning}" for key, meaning in CLOSE_BY_TESTS.items()) + "을 한 줄씩 적으세요.")
    try:
        fields = section(report, "시험 근거 마감", tuple(CLOSE_BY_TESTS))
    except ValueError as error:
        raise ValueError(f"{error} {guide}") from error
    if fields.pop("대상 커밋") != commit:
        raise ValueError(f"시험 근거 마감의 대상 커밋이 {commit}이 아닙니다. 이 커밋에서 다시 확인해 적으세요. " + guide)
    if len(set(fields.values())) != len(fields):
        raise ValueError("시험 근거 마감의 각 항목에 그 항목의 근거를 따로 적으세요. " + guide)
    try:
        path, name = test_reference(fields["수정 전 실패 시험"])
    except ValueError as error:
        raise ValueError(f"수정 전 실패 시험 {error} {guide}") from error
    if not has_test(commit, path, name):
        raise ValueError(f"수정 전 실패 시험 {path}::{name}이 {commit[:12]} 커밋에 없습니다. 커밋한 시험의 경로와 이름을 적으세요.")
    if path not in plan_files(plan, commit):
        raise ValueError(f"수정 전 실패 시험 {path}은 이 계획의 커밋이 바꾼 파일이 아닙니다. "
                         "이 작업에서 더하거나 고친 회귀 시험을 적으세요.")
    output = plan.parent / fields["실패 출력"]
    if not inside(fields["실패 출력"]) or not output.is_file() or not output.resolve().is_relative_to(plan.parent.resolve()):
        raise ValueError(f"실패 출력에는 계획 폴더 {plan.parent} 안에 둔 파일 이름을 적으세요. {fields['실패 출력']}")
    if output.samefile(report) or output.samefile(plan):
        raise ValueError(f"실패 출력에는 {report.name}이나 {plan.name}이 아닌 수정 전 출력 파일을 적으세요. "
                         "두 파일에는 시험 이름이 늘 적혀 있어 출력을 대신하지 못합니다.")
    if output.stat().st_size > FAILURE_OUTPUT_LIMIT:
        raise ValueError(f"실패 출력 {output}이 4MiB를 넘습니다. 첫 줄의 명령, 그 시험이 실패한 부분과 끝 줄의 exit 줄만 "
                         "담아 두세요.")
    # 첫 줄은 실행한 명령이고 끝 줄은 그 종료 코드다. 앞뒤의 빈 줄은 건너뛴다.
    lines = output.read_text(errors="replace").strip().splitlines()
    ended = re.fullmatch(r"exit (\d+)", lines[-1].strip()) if lines else None
    if not ended:
        raise ValueError(f"실패 출력 {output}의 끝 줄에 첫 줄 명령의 종료 코드를 'exit {{코드}}'로 두세요.")
    if int(ended[1]) == 0:
        raise ValueError(f"실패 출력 {output}의 끝 줄이 'exit 0'입니다. 수정 전 커밋에서 그 시험이 실패한 실행의 출력을 "
                         "두세요. 출력을 tee 같은 명령에 파이프로 넘겼으면 그 명령이 아니라 시험 명령의 종료 코드를 적으세요. "
                         "시험이 실패해도 0으로 끝나는 러너(adb shell am instrument 등)는 결과 줄을 확인해 실패를 0이 아닌 "
                         "종료 코드로 바꾸는 명령까지 한 줄로 돌리고 그 코드를 적으세요. "
                         "~/.claude/lib/gates.md의 시험 근거 마감 문단을 보세요.")
    if not mentions("\n".join(lines[1:]), name):
        raise ValueError(f"실패 출력 {output}의 첫 줄(실행한 명령) 아래에 시험 이름 {name}이 없습니다. 첫 줄에는 실행한 "
                         "명령을 한 줄로, 그 아래에는 수정 전 커밋에서 그 시험을 돌린 출력을 두세요.")


def check_core_verdict(plan: Path, core: list[str], commit: str) -> None:
    report = plan.with_name("review-log.md")
    form = ", ".join(f"'- {name}: 그대로. <근거>'나 '- {name}: 나아짐. <근거>'" for name in core)
    guide = (f"{report}의 '## 핵심 기능 판정' 절에 '- 대상 커밋: {commit}', {form}, 그리고 '- 남긴 대가: 없음'이나 "
             "못 미친 기준과 늘어난 비용의 수치와 개선 카드 주소를 한 줄씩 적으세요.")
    verdict = entries(report.read_text(), "핵심 기능 판정", str(report))
    target = verdict.pop("대상 커밋", "")
    for name in core:
        judged = re.fullmatch(r"(그대로|나아짐)\. (\S.*)", verdict.get(name, ""))
        if not judged:
            raise ValueError(f"핵심 기능 '{name}'의 판정이 없거나 그대로, 나아짐이 아닙니다. 핵심 기능이 나빠졌으면 "
                             "마감하지 않고 고치세요. " + guide)
        if placeholder(judged[2]):
            raise ValueError(f"핵심 기능 '{name}'의 판정 근거가 자리표시입니다. 전후를 견준 결과를 적으세요. " + guide)
    cost = verdict.get("남긴 대가", "")
    # 주소로 시작하고 빈칸이 없는 Markdown 링크의 목적지는 수치를 찾는 글에서 뺀다. 목적지 안 괄호는 한 단계까지
    # 짝을 맞추고 \로 이스케이프한 글자를 받는다.
    prose = re.sub(r"\]\(https?://(?:\\.|[^()\s\\]|\([^()\s]*\))*\)", "]", cost)
    if cost != "없음" and not (re.search(URL, cost) and re.search(r"\d", re.sub(URL, "", prose))):
        raise ValueError("남긴 대가에는 없음이나 수치와 개선 카드 주소를 함께 적으세요. 주소는 호스트까지 적습니다. " + guide)
    unknown = sorted(set(verdict).difference(core, VERDICT_LINES))
    if unknown:
        raise ValueError(f"핵심 기능 판정에 핵심 기능이 아닌 줄이 있습니다. {', '.join(unknown)}. " + guide)
    if len(set(verdict.values())) != len(verdict):
        raise ValueError("핵심 기능 판정의 각 줄에 그 기능의 근거를 따로 적으세요. " + guide)
    if target != commit:
        raise ValueError(f"핵심 기능 판정의 대상 커밋이 {commit}이 아닙니다. 이 커밋에서 다시 확인해 적으세요. " + guide)


def check_push(remote: str, url: str) -> None:
    config = project()
    ref = "refs/heads/" + config["branch"]
    if remote != "origin" or digest(url) != config["origin"]:
        raise ValueError("등록한 origin으로만 push할 수 있습니다.")
    for row in sys.stdin:
        local_ref, head, target, base = row.split()
        if local_ref != ref or target != ref or head != git("rev-parse", "HEAD") or not base.strip("0"):
            raise ValueError("현재 브랜치와 원격 대상 및 기준 커밋을 확인하세요.")
        current = head
        tips = {}
        needs_approval = False
        while current != base:
            if current == config["initial"]:
                subprocess.run(["git", "merge-base", "--is-ancestor", base, current], check=True)
                needs_approval = True
                break
            parent, task = verified_change(current)
            plan = Path(task["plan"])
            check_record(task)
            tips.setdefault(plan, current)
            if not handover(plan):
                fields = brief(plan)
                if digest(json.dumps(fields)) != task["criteria"]:
                    raise ValueError("커밋 후 작업 기준이 바뀌었습니다. " + current[:12])
                if fields["완료 범위"] != "push":
                    needs_approval = True
            current = parent
        if not tips:
            raise ValueError("이번 작업의 검증된 커밋이 없습니다.")
        if needs_approval or len(tips) > 1:
            report = next(iter(tips)).with_name("review-log.md")
            if not report.is_file() or "## 추가 전송 승인" not in report.read_text():
                raise ValueError(
                    f"완료 범위 밖의 이력입니다. {base}..{head}의 변경 목록을 확인하고 review-log.md에 '추가 전송 승인' 절을 적으세요"
                    "(~/.claude/lib/gates.md). ~/.claude/lib/side-project.md 커밋 절이 묻지 않고 push하게 한 저장소면 사용자에게 묻지 말고 "
                    "그 절을 승인 근거로 적고, 다른 저장소면 목록을 보여 주고 승인을 받으세요.")
            approval = section(report, "추가 전송 승인", ("전송 범위", "사용자 승인 근거", "검토 근거"))
            if approval["전송 범위"] != f"{base}..{head}":
                raise ValueError("승인된 커밋 범위와 다릅니다.")
        for plan, tip in tips.items():
            finish(plan, tip)


def remember_edits(session: str, task: dict, paths: set[str]) -> None:
    marker = STATE / session
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        edits = json.loads(marker.read_text()) if marker.exists() else {}
        record = edits.setdefault(task["plan"], {"base": git("rev-parse", "HEAD"), "files": []})
        record["files"] = sorted(paths.union(record["files"]))
        save(marker, edits)
        if task.get("core"):
            remember_working(session, task["plan"])


def remember_working(session: str, plan: str) -> None:
    """질문 확인이 볼 이 세션의 구현 중인 계획에 plan을 더한다. 편집을 막지 않도록 오류는 버린다."""
    path = STATE / "working" / session
    try:
        plans = json.loads(path.read_text()) if path.is_file() else []
    except (OSError, ValueError):
        plans = []
    if not isinstance(plans, list):
        plans = []
    if plan not in plans:
        try:
            path.parent.mkdir(exist_ok=True)
            save(path, plans + [plan])
        except OSError:
            pass


def working_plans(cwd: Path, session: str) -> list[tuple[Path, Path]]:
    """이 세션이 편집 훅을 거쳐 고친 켠 계획 가운데 등록 기록에 핵심 기능이 있고 최종 판정과 이어받음이 없는 것과
    그 저장소 루트."""
    found = []
    for root in dict.fromkeys((cwd, *cwd.parents, *(path.parent for path in cwd.glob("*/.git")))):
        marker = root / STATE / "working" / session
        if not marker.is_file() or marker.is_symlink():
            continue
        try:
            names = json.loads(marker.read_text())
        except UNREADABLE:
            continue
        found += [(root, Path(name)) for name in (names if isinstance(names, list) else []) if in_progress(root, name)]
    return found


def in_progress(root: Path, name) -> bool:
    """name 계획의 등록 기록에 핵심 기능이 있고 아직 마감하지 않았는지. 기록을 읽지 못하면 그 계획만 아닌 것으로 본다."""
    try:
        plan = Path(name)
        task = json.loads((root / STATE / "tasks" / (digest(name) + ".json")).read_text())
        return plan.is_file() and bool(task.get("core")) and not closed(plan)
    except (*UNREADABLE, TypeError, AttributeError):
        return False


def closed(plan: Path) -> bool:
    report = plan.with_name("review-log.md")
    return report.is_file() and bool(re.search(r"^## (최종 판정|이어받음)[ \t]*$", report.read_text(errors="replace"), re.M))


def question_check(plans: list[tuple[Path, Path]], headers: list[str]) -> str:
    """구현 중인 계획(working_plans)의 중간 결정에 없는 질문 이름을 짚는 사유. 계획이 없거나 모두 있으면 빈 글이다."""
    if not plans:
        return ""
    names = set().union(*(decision_names(plan) for _, plan in plans))
    missing = list(dict.fromkeys(name for name in headers if name not in names))
    if not missing:
        return ""
    colons = [name for name in missing if ":" in name]
    rename = (f" {', '.join(colons)}에는 쌍점이 들어 있어 중간 결정에 적을 수 없다. 쌍점을 뺀 이름으로 다시 묻는다."
              if colons else "")
    return (f"구현 중인 계획({', '.join(str(plan) for _, plan in plans)})의 결정을 묻기 전에 그 계획의 '## 중간 결정'에 "
            f"{DECISION_FORM} 줄을 적으세요. 빠진 이름: {', '.join(missing) or '(빈 이름)'}. 계획 항목은 상황 이름, "
            f"{', '.join(DECISION_ITEMS)} 가운데 하나입니다.{rename} 계획, 정책과 마감 규칙으로 정할 수 있는 결정이면 "
            f"묻지 않고 정해서 진행한다. {STRUCTURE}이 바뀌면 작업 분리 절대로 정하거나 묻는다. 결정이 아닌 승인과 확인 요청(밖으로 나가는 행동의 승인, 기기를 써도 되는지)이면 "
            "중간 결정에 적지 말고 질문 창과 '결정 질문' 표식 없이 글로 묻고, 승인을 받기 전에는 그 행동을 하지 않는다. "
            + question_guide(plans))


def question_guide(plans: list[tuple[Path, Path]]) -> str:
    """두 질문 사유가 함께 쓰는 등록 풀기와 문서 안내."""
    release = ", ".join(f"{root}에서 python3 -I -B ~/.claude/skills/app-develop/gate.py release {plan}"
                        for root, plan in plans)
    return (f"이미 끝나거나 취소된 자기 계획이면 등록을 푼다({release}). "
            "~/.claude/lib/gates.md의 '등록 뒤 질문' 절을 보세요.")


def text_question(cwd: Path, session: str, message, retry: bool) -> str:
    """종료 훅이 낼 글 질문 사유. retry(이어진 종료)에서는 '결정 질문' 줄만 대조하고 물음표로 되묻지 않는다.
    어떤 오류에서도 빈 글이다."""
    try:
        plans = working_plans(cwd, session) if isinstance(message, str) else []
        if not plans:
            return ""
        lines, fenced = [], False
        for line in message.splitlines():
            if re.match(r"[ \t]*(```|~~~)", line):
                fenced = not fenced
            elif not fenced:
                lines.append(line)
        asked = re.findall(r"^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)?(?:\*\*|__)?결정 질문\(([^()\n]+)\)(?:\*\*|__)?[ \t]*[:：]",
                           "\n".join(lines), re.M)
        if asked:
            return question_check(plans, [name.strip() for name in asked])
        if not retry and any(line.rstrip().rstrip("*_").endswith(("?", "？")) for line in lines):
            return (f"구현 중인 계획({', '.join(str(plan) for _, plan in plans)})의 결정을 묻는 것이면 먼저 정할 수 "
                    "있는지 보고, 그래도 물어야 하면 중간 결정에 적고 '결정 질문(이름):' 줄로 묻는다. 결정을 묻는 것이 "
                    "아니면(승인과 확인 요청 포함) 그대로 끝낸다. " + question_guide(plans))
        return ""
    except Exception:
        return ""


def ask_check(cwd: Path, session: str | None, data: dict) -> None:
    """질문 창 입력의 header가 구현 중인 계획의 중간 결정에 없으면 거부한다. 어떤 오류에서도 아무것도 내지 않는다."""
    try:
        questions = (data.get("tool_input") or {}).get("questions") if session else None
        if not isinstance(questions, list):
            return
        headers = [str(question.get("header") or "").strip() if isinstance(question, dict) else ""
                   for question in questions]
        reason = question_check(working_plans(cwd, session), headers)
    except Exception:
        return
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": data["hook_event_name"], "permissionDecision": "deny",
                          "permissionDecisionReason": reason}}, ensure_ascii=False))


class StopDeadline(BaseException):
    """종료 검사의 시간 초과. except Exception과 OSError 처리가 삼키지 않도록 Exception 밖에 둔다."""


def stop_deadline(signum, frame) -> None:
    raise StopDeadline


def check_stop(cwd: Path, session: str, retry: bool, message) -> None:
    """retry는 앞선 종료 훅이 되돌린 뒤의 종료다. 그때는 편집 표시를 읽지 않고 남겨 다음 턴의 첫 종료가 확인한다."""
    seen, question, late, pending = [], "", False, []
    previous = signal.signal(signal.SIGALRM, stop_deadline)
    try:
        signal.setitimer(signal.ITIMER_REAL, STOP_SECONDS)
        # 타이머를 끄는 순간 울려도 아래 except가 받도록 끄기를 안쪽 finally에 둔다.
        try:
            question = text_question(cwd, session, message, retry)
            if not retry:
                try:
                    pending = uncommitted(cwd, session, seen)
                except Exception as error:
                    if not question:
                        raise
                    question += f" 미커밋 확인은 오류로 끝나 확인하지 못했습니다. {type(error).__name__}: {error}"
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except StopDeadline:
        late = not retry
    finally:
        signal.signal(signal.SIGALRM, previous)
    reasons = [f"{PENDING} 확인할 계획: {', '.join(pending)}."] if pending else []
    reasons += [question] if question else []
    reasons += [overdue(seen)] if late else []
    print(json.dumps({"decision": "block", "reason": " ".join(reasons)}, ensure_ascii=False) if reasons else "{}")


def overdue(plans: list[str]) -> str:
    listed = ", ".join(plans) or "편집 표시를 읽기 전에 멈춰 알 수 없음(이번 턴에 편집한 계획 모두)"
    return (f"종료 검사가 {STOP_SECONDS}초 안에 끝나지 않아 이번 편집의 미커밋 변경과 최종 판정 누락을 확인하지 "
            f"못했습니다. 확인하지 못한 계획: {listed}. 계획마다 저장소 루트에서 "
            "python3 -I -B ~/.claude/skills/app-develop/gate.py finish {계획}과 git status로 직접 확인하세요. "
            "이 알림은 커밋, 외부 전송, 기기 사용이나 배포 승인이 아닙니다.")


def uncommitted(cwd: Path, session: str, seen: list[str]) -> list[str]:
    """이 세션이 편집한 파일에 미커밋 변경이나 최종 판정 누락이 있는 계획과 그 저장소. 표시 파일은 편집 전 훅과 같은 잠금 안에서 읽고
    지우며 읽은 계획을 seen에 더한다. 타이머가 중간을 끊어도 부른 쪽이 읽은 계획을 알아야 하므로 목록을 받아 고친다."""
    markers = [root / STATE / session for root in (cwd, *cwd.parents)]
    if not any(path.is_file() for path in markers):
        markers = list(cwd.glob(f"*/{STATE}/{session}"))
    pending = []
    for marker in markers:
        if not marker.is_file() or marker.is_symlink():
            continue
        root = marker.parents[2]
        if (root / ".git/hooks/pre-commit").resolve() != HERE:
            continue
        os.chdir(root)
        with (STATE / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not marker.is_file():
                continue
            edits = json.loads(marker.read_text())
            seen.extend(edits)
            marker.unlink()
        for plan, record in edits.items():
            if git("status", "--porcelain", "--", *record["files"]):
                pending.append(f"{plan}({root}, 미커밋 변경)")
            elif git("log", "-1", "--format=%H", record["base"] + "..HEAD", "--", *record["files"]):
                try:
                    finish(Path(plan), latest_commit(Path(plan)))
                except (OSError, ValueError, subprocess.CalledProcessError):
                    pending.append(f"{plan}({root}, 최종 판정 누락)")
    return pending


def edited_files(tool: str, args) -> list[str] | None:
    """편집 도구가 고친 파일. 고친 파일을 입력으로 알 수 없는 도구는 None."""
    if tool == "apply_patch":
        patch = args if isinstance(args, str) else (args.get("command") or args.get("input") or args.get("patch") or "")
        return re.findall(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", patch, re.M)
    if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        return [args.get("file_path") or args.get("notebook_path")]
    return None


def warn_changed_plans(cwd: Path, data: dict) -> None:
    # 계획은 Bash(plan_edit.py)로도 고치므로 편집 직후 status와 같은 대조로 경고만 하고 막지 않는다.
    files = edited_files(data["tool_name"], data["tool_input"])
    if files is None:
        since = time.time() - data.get("duration_ms", 0) / 1000 - RECENT
        edited = lambda plan: plan.is_file() and plan.stat().st_mtime >= since
    else:
        names = {(cwd / name).resolve() for name in files}
        edited = lambda plan: plan in names
    changed = []
    for root in (cwd, *cwd.parents, *(path.parent for path in cwd.glob("*/.git"))):
        if not (root / STATE / "project.json").is_file():
            continue
        os.chdir(root)
        try:
            plans = {task["plan"] for task in tasks() if edited(Path(task["plan"]))}
            config = settings() if plans else {}
            if config.get("separate_changes"):
                changed += [plan for plan in changed_after_commit(config) if plan in plans]
        except (OSError, ValueError, subprocess.CalledProcessError):
            continue
    if changed:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": data["hook_event_name"], "additionalContext":
                          "\n".join(f"{CHANGED} {plan}" for plan in changed)}}, ensure_ascii=False))


def needs_reminder(data: dict, root: Path, message: str) -> bool:
    if not data.get("session_id") or not data.get("transcript_path"):
        return True
    try:
        folder = Path(tempfile.gettempdir()) / "claude-gate-reminders"
        folder.mkdir(mode=0o700, exist_ok=True)
        key = digest(json.dumps([data["session_id"], str(root)]))
        rules = Path.home() / ".claude/lib/pr-rules.md"
        version = digest(f"{message}:{rules.stat().st_mtime_ns if rules.is_file() else 0}")
        with open(data["transcript_path"], "rb") as source, (folder / key).open("a+") as state:
            fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state.seek(0)
            saved = state.read().split()
            info = os.fstat(source.fileno())
            identity = [version, str(info.st_dev), str(info.st_ino)]
            changed = len(saved) != 4 or saved[:3] != identity or not saved[3].isdigit()
            offset = info.st_size if changed else int(saved[3])
            if offset > info.st_size:
                changed, offset = True, info.st_size
            if changed:
                while offset:
                    size = min(65536, offset)
                    offset -= size
                    source.seek(offset)
                    end = source.read(size).rfind(b"\n")
                    if end >= 0:
                        offset += end + 1
                        break
            else:
                source.seek(offset)
                for line in source:
                    if not line.endswith(b"\n"):
                        break
                    offset += len(line)
                    if b"compact_boundary" in line:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get("type") == "system" and row.get("subtype") == "compact_boundary":
                            changed = True
            current = [*identity, str(offset)]
            if saved != current:
                state.truncate(0)
                state.write(" ".join(current))
            return changed
    except OSError:
        return True


def assistant(data: dict) -> None:
    # 훅은 사용자와 다른 세션의 git 명령 사이에 끼어 돌고 시간 초과로 끊길 수 있어 index 잠금을 잡지 않는다.
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    cwd = Path(data["cwd"]).resolve()
    event = data["hook_event_name"]
    session = "session-" + digest(data["session_id"]) if data.get("session_id") else None
    if event == "Stop":
        if session:
            check_stop(cwd, session, data.get("stop_hook_active", False), data.get("last_assistant_message"))
        else:
            print("{}")
        return
    if event == "UserPromptSubmit":
        projects = [cwd, *cwd.parents]
        if not any((root / ".git").exists() for root in projects):
            prompt = data.get("prompt", "").casefold()
            projects.extend(p.parent for p in cwd.glob("*/.git")
                            if re.search(r"(?<![a-z0-9_-])" + re.escape(p.parent.name.casefold()) + r"(?![a-z0-9_-])", prompt))
        for root in projects:
            if not (root / ".git").exists():
                continue
            message = ("코드 작업은 기능, 버그 수정, 리팩터링을 편집 전부터 각각 분리한다. "
                       "~/.claude/lib/pr-rules.md의 작업 분리 절대로 gate.py start로 등록한 뒤 "
                       "inspect와 commit을 사용한다. 조회와 설계는 그대로 진행한다.")
            if (root / STATE / "project.json").is_file() or (root / "PROJECT-CONFIG.md").is_file():
                message += " 개인 프로젝트는 app-develop의 작업 기준과 전체 점검을 적용한다."
            if not needs_reminder(data, root, message):
                return
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": message}},
                             ensure_ascii=False))
            return
        return
    if event == "PostToolUse":
        warn_changed_plans(cwd, data)
        return
    if event != "PreToolUse":
        return
    if data.get("tool_name") == "AskUserQuestion":
        ask_check(cwd, session, data)
        return
    files = edited_files(data["tool_name"], data["tool_input"])
    if files is None:
        return
    groups = {}
    for name in files:
        path = (cwd / name).resolve()
        for root in path.parents:
            if (root / ".git").exists():
                groups.setdefault(root, set()).add(str(path.relative_to(root)))
                break
    for root, paths in groups.items():
        os.chdir(root)
        try:
            if not settings() and all(Path(path).suffix.lower() in (".md", ".rst", ".txt") for path in paths):
                continue
            task = require_task(paths)
            if session and (STATE / "project.json").is_file():
                remember_edits(session, task, paths)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny",
                              "permissionDecisionReason": str(error)}}, ensure_ascii=False))
            return


def main() -> None:
    os.umask(0o077)
    hook = Path(sys.argv[0]).name
    if hook == "pre-commit":
        check_commit()
        return
    if hook == "commit-msg":
        path = STATE / "proofs" / f"{git('rev-parse', 'HEAD')}-{git('write-tree')}.json"
        check_title(json.loads(path.read_text()), Path(sys.argv[1]).read_text().partition("\n")[0])
        return
    if hook == "pre-push":
        check_push(*sys.argv[1:])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("install").add_argument("--separate-changes", action="store_true")
    for name in ("assistant", "status", "situations", "merge-commit"):
        actions.add_parser(name)
    verify = actions.add_parser("check-message")
    verify.add_argument("plan", type=Path)
    verify.add_argument("message", type=Path)
    for name in ("finish", "release", "inspect", "commit"):
        actions.add_parser(name).add_argument("plan", type=Path)
    actions.add_parser("signals").add_argument("since")
    start = actions.add_parser("start")
    start.add_argument("plan", type=Path)
    start.add_argument("files", nargs="+")
    args = parser.parse_args()
    if args.action == "assistant":
        assistant(json.load(sys.stdin))
        return
    if not Path(".git").exists() or git("rev-parse", "--show-prefix"):
        raise ValueError("저장소 루트에서 실행하세요.")
    if args.action == "install":
        install(args.separate_changes)
    elif args.action in ("commit", "check-message"):
        commit(args.plan.resolve(strict=True), getattr(args, "message", None))
    elif args.action == "merge-commit":
        commit_default_branch_merge()
    elif args.action == "inspect":
        inspect(args.plan.resolve(strict=True))
    elif args.action == "start":
        register(args.plan, args.files)
    elif args.action == "finish":
        plan = args.plan.resolve(strict=True)
        head = latest_commit(plan)
        _, decided = finish(plan, head)
        print("완료 기록 확인", head[:12])
        if decided is not None:
            asked = [name for name, item in decided.items() if item != "다른 작업"]
            other = [name for name, item in decided.items() if item == "다른 작업"]
            for label, names in (("기록된 중간 결정", asked), ("다른 작업", other)):
                print(f"{label} {len(names)}건" + (": " + ", ".join(names) if names else ""))
    elif args.action == "situations":
        config = project_config(settings())
        print("## 상황 점검\n", *(f"- {name}: <{question}>"
                                for name, question in {**SITUATIONS, **config["situations"]}.items()), sep="\n", flush=True)
        # 표준 출력은 계획에 그대로 붙여 넣으므로 핵심 기능은 표준 오류로 알린다.
        print("마감 때 판정할 핵심 기능:", ", ".join(config["core"]) or "없음", file=sys.stderr)
    elif args.action == "signals":
        list_signals(args.since)
    elif args.action == "release":
        settings()
        state = task_state()
        with (state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            (state / "tasks" / (digest(str(args.plan.resolve())) + ".json")).unlink()
    else:
        config = settings()
        print("브랜치", git("branch", "--show-current"))
        if not config:
            print("AI 작업 분리 검사 적용. 등록 → 변경 후 git add → gate.py inspect → gate.py commit")
        elif config.get("separate_changes"):
            print("작업 분리 검사 적용. 등록 → 변경 후 git add → gate.py inspect → 커밋 → gate.py finish")
        for task in tasks():
            print(task["plan"], task["base"][:12], task.get("kind", "기존 등록"), *sorted(active_files(task)), sep="\n  ")
        if config.get("separate_changes"):
            for plan in changed_after_commit(config):
                print(CHANGED, plan)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"작업 검사 실패. {error}")
