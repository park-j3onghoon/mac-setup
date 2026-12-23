from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

SKILL = "---\nname: build\ndescription: Test workflow.\n{extra}---\n\n`skill-low`로 수행한다.\n"


class CheckTextTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.write("claude/CLAUDE.md", "규칙을 따른다.\n")
        self.write("claude/settings.json", json.dumps({"permissions": {"allow": ["Read(*)"]}}))
        self.write("claude/agents/skill-low.md", "---\nname: skill-low\nmodel: sonnet\neffort: low\n---\n")
        self.write("claude/lib/guide.md", "## 1. 작업 분리\n\n한 목적만 바꾼다.\n")
        (self.repo / "scripts").mkdir()
        shutil.copy(Path(__file__).with_name("check-text.py"), self.repo / "scripts/check-text.py")

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def check(self, home=None):
        env = {**os.environ, "HOME": str(home)} if home else None
        return subprocess.run([sys.executable, "scripts/check-text.py"], cwd=self.repo, capture_output=True, text=True,
                              env=env)

    def assert_passes(self):
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def assert_fails(self, *parts):
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for part in parts:
            self.assertIn(part, result.stdout)

    def test_reports_the_place_and_the_fix_for_banned_wording(self):
        for line in ("결과를 적는다 — 짧게.", "완료: 끝났다.", "① 먼저 읽는다.", "**먼저** 읽는다.", "*먼저* 읽는다.",
                     "🚀 배포한다.", "반드시 읽는다.", "---", "## 배포 (상세)", '묻지 않는다(2026-01-02 사용자 "그냥 해").'):
            with self.subTest(line=line):
                self.write("claude/lib/rule.md", f"읽는다.\n\n{line}\n")
                self.assert_fails("claude/lib/rule.md:3", "고치는 법")

    def test_allows_output_formats_code_and_symbols_named_in_code(self):
        self.write("claude/lib/rule.md", "긴 대시(`—`)를 뺀다. 결과는 ✅나 ⚠️로 적는다.\n\n→ 완료: 결과가 있다.\n\n"
                                         "```\n---\n**굵은 출력**\n```\n\n`반드시`를 찾는다.\n")
        self.write("claude/lib/api-aip/names.md", "이름은 반드시 단수다.\n")
        self.assert_passes()

    def test_checks_output_templates_for_dashes(self):
        self.write("claude/lib/rule.md", "```\n제목 — 설명\n```\n")
        self.assert_fails("claude/lib/rule.md:2")

    def test_section_pointer_must_name_a_heading_of_that_file(self):
        self.write("claude/lib/rule.md", "`~/.claude/lib/guide.md`의 작업 분리 절을 따른다. 그 절차를 마친다.\n")
        self.assert_passes()

        self.write("claude/lib/rule.md", "`~/.claude/lib/guide.md`의 커밋 절을 따른다.\n")
        self.assert_fails("claude/lib/rule.md:1", "claude/lib/guide.md")

    def test_skill_section_pointer_is_checked_against_the_skill_in_this_repository(self):
        home = Path(self.repo.parent / (self.repo.name + "-home"))
        self.addCleanup(shutil.rmtree, home, True)
        (home / ".claude/skills/build").mkdir(parents=True)
        (home / ".claude/skills/build/SKILL.md").write_text("## 옛 이름\n")
        self.write("claude/skills/dev/build/SKILL.md", SKILL.format(extra="") + "\n## 새 이름\n")
        self.write("claude/lib/rule.md", "`~/.claude/skills/build/SKILL.md`의 옛 이름 절을 따른다.\n")

        result = self.check(home)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("claude/lib/rule.md:1", result.stdout)

    def test_frontmatter_accepts_only_the_listed_keys_and_forms(self):
        self.write("claude/skills/dev/build/SKILL.md", SKILL.format(extra='argument-hint: "[PR]"\nmodel: sonnet\neffort: low\n'))
        self.assert_passes()

        for extra in ("version: 1\n", "argument-hint: [PR]\n", "user-invocable: no\n", "allowed-tools:\n  - Read(*)\n",
                      "model: opus\neffort: low\n"):
            with self.subTest(extra=extra):
                self.write("claude/skills/dev/build/SKILL.md", SKILL.format(extra=extra))
                self.assert_fails("claude/skills/dev/build/SKILL.md", "고치는 법")

    def test_stack_file_must_be_linked_from_the_first_line_of_its_topic(self):
        self.write("claude/lib/coding/db-python.md", "- `updated_at`을 적는다.\n")
        self.write("claude/lib/coding/db.md", "For Python code, also Read `~/.claude/lib/coding/db-python.md`.\n")
        self.assert_passes()

        self.write("claude/lib/coding/db.md", "- Lock rows in order.\n")
        self.assert_fails("claude/lib/coding/db-python.md", "고치는 법")

    def test_pin_covers_only_its_own_text_and_fails_once_unused(self):
        self.write("claude/lib/rule.md", "묻지 않는다(2026-01-02 사용자 확인).\n")
        self.write("scripts/check-text-pinned.txt", "claude/lib/rule.md (2026-01-02 사용자\n")
        self.assert_passes()

        self.write("claude/lib/rule.md", "묻지 않는다.\n")
        self.assert_fails("check-text-pinned.txt:1")


if __name__ == "__main__":
    unittest.main()
