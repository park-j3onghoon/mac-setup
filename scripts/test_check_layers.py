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


if __name__ == "__main__":
    unittest.main()
