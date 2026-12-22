from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class CheckLayersTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = Path(temp.name)
        self.checker = repo / "scripts/check-layers.sh"
        self.checker.parent.mkdir()
        shutil.copyfile(Path(__file__).with_name("check-layers.sh"), self.checker)
        self.skills = repo / "claude/skills/engineering"
        self.skill("build", "`~/.claude/skills/review/SKILL.md`를 Read하고 검토한다.")
        self.skill("review", "계획을 검토한다.")

    def skill(self, name, instruction):
        folder = self.skills / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Test workflow.\n---\n{instruction}\n"
        )

    def check(self):
        return subprocess.run(["bash", self.checker], capture_output=True, text=True)

    def test_one_way_delegation_and_a_suggested_handoff_are_allowed(self):
        self.skill("review", "구현이 필요하면 사용자에게 `/build`를 권한다.")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_call_back_to_an_active_skill_reports_the_cycle(self):
        self.skill("review", "`~/.claude/skills/build/SKILL.md`를 Read하고 구현한다.")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"build → review → build|review → build → review")

    def test_submodule_reference_to_parent_reports_the_source(self):
        child = self.skills / "review/result.md"
        child.write_text("`~/.claude/skills/review/SKILL.md`의 결과 절을 따른다.\n")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("review/result.md:1", result.stdout)

    def test_submodule_naming_a_skill_command_fails_even_with_a_korean_particle_attached(self):
        child = self.skills / "review/result.md"
        for line in ("검토를 마치면 `/build`를 실행한다.", "검토를 마치면 /build를 실행한다.", "다음은 /build."):
            with self.subTest(line=line):
                child.write_text(line + "\n")
                result = self.check()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("review/result.md:1", result.stdout)

        child.write_text("`docs/build/plan.md`와 `/build/output`, `/build.log`를 읽는다.\n")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def pin(self, reference):
        self.checker.with_name("check-layers-pinned.txt").write_text(reference + "\n")

    def test_pinned_reference_passes_only_in_its_own_file(self):
        library = self.checker.parents[1] / "claude/lib"
        library.mkdir()
        (self.skills / "review/result.md").write_text("결과를 적는다.\n")
        for target in ("~/.claude/skills/review/result.md", "~/.claude/skills/review/SKILL.md"):
            with self.subTest(target=target):
                (library / "old.md").write_text(f"`{target}`를 Read한다.\n")
                self.pin(f"claude/lib/old.md {target}")
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

                (library / "new.md").write_text(f"`{target}`를 Read한다.\n")
                result = self.check()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("claude/lib/new.md:1", result.stdout)
                self.assertNotIn("claude/lib/old.md", result.stdout)
                (library / "new.md").unlink()

    def test_pin_left_after_its_reference_is_gone_fails(self):
        self.pin("claude/lib/old.md ~/.claude/skills/review/result.md")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("check-layers-pinned.txt:1", result.stdout)


if __name__ == "__main__":
    unittest.main()
