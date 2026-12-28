import re
import sys
from pathlib import Path


def main(paths):
    cwd = Path.cwd()
    native = set(ancestors(cwd))
    root = next((p for p in ancestors(cwd) if (p / ".git").exists()), cwd)
    native.difference_update(root.parents)
    loaded = native_instructions(native)
    directories = {}
    for target in paths or [cwd]:
        for directory in reversed(list(ancestors(Path(target).resolve()))):
            directories[directory] = None
    for directory in directories:
        for name in ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude/AGENTS.md"):
            path = directory / name
            if path.is_file() and path.resolve() not in loaded:
                print(path)
                loaded.add(path.resolve())
        for rule in sorted((directory / ".claude/rules").rglob("*.md")):
            print("rule:", rule)
        for command in sorted((directory / ".claude/commands").rglob("*.md")):
            print("command:", command)
        print_claude_skills(directory, native)


def ancestors(path):
    for directory in (path, *path.parents):
        if directory == Path.home():
            break
        if directory.is_dir():
            yield directory


def native_instructions(directories):
    loaded = set()
    for directory in directories:
        for name in ("AGENTS.override.md", "AGENTS.md", "CLAUDE.md"):
            path = directory / name
            if path.is_file() and path.stat().st_size:
                loaded.add(path.resolve())
                break
    return loaded


def print_claude_skills(directory, native):
    for manifest in sorted((directory / ".claude/skills").glob("*/SKILL.md")):
        if not manifest.is_file():
            continue
        if directory in native and any(
            (directory / folder / manifest.parent.name / "SKILL.md").resolve() == manifest.resolve()
            for folder in (".agents/skills", ".codex/skills")
        ):
            continue
        header = manifest.read_text().split("---", 2)
        explicit = len(header) == 3 and re.search(r"^disable-model-invocation:\s*true\s*$", header[1], re.M)
        print("explicit-only:" if explicit else "skill:", manifest)


if __name__ == "__main__":
    main(sys.argv[1:])
