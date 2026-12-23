#!/usr/bin/env python3
from pathlib import Path
import re
import sys

REPO = Path(__file__).resolve().parents[1]
ENTRY = "claude/CLAUDE.md"
IMPORT_LINE = re.compile(r"^@~/\.claude/(\S+)$", re.M)
CAP = 13700


def loaded_files():
    entry = REPO / ENTRY
    files = [entry]
    for name in IMPORT_LINE.findall(entry.read_text()):
        private, public = REPO / "private/claude" / name, REPO / "claude" / name
        files.append(public if public.exists() and not private.exists() else private)
    return files


def main():
    total = 0
    for path in loaded_files():
        size = len(path.read_text()) if path.is_file() else 0
        total += size
        print(f"  {size}자  {path.relative_to(REPO)}")
    print(f"  합계 {total}자, 상한 {CAP}자")
    if total <= CAP:
        return 0
    print(f"항상 읽히는 파일이 {total}자로 상한 {CAP}자를 {total - CAP}자 넘는다. 새 규칙은 그 일을 맡는 스킬이나 "
          f"claude/lib 파일(회사 내용은 private/claude/lib)에 두고 claude/CLAUDE.md가 가져오는 파일에는 모든 답에 쓰이는 규칙만 둔다. "
          f"상한은 사용자가 정한 값이므로 올리려면 사용자에게 묻는다.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
