from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

CAP = 13700
ENTRY = "@~/.claude/lib/style.md\n@~/.claude/instructions/work.md\n"


class CheckLoadedSizeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.write("claude/CLAUDE.md", ENTRY)
        self.write("claude/lib/style.md", "가" * 5000)
        (self.repo / "scripts").mkdir()
        shutil.copy(Path(__file__).with_name("check-loaded-size.py"), self.repo / "scripts/check-loaded-size.py")

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def check(self, private_chars=None):
        if private_chars is not None:
            self.write("private/claude/instructions/work.md", "나" * private_chars)
        return subprocess.run([sys.executable, "scripts/check-loaded-size.py"], cwd=self.repo, capture_output=True,
                              text=True)

    def test_passes_at_the_cap_counting_files_imported_from_private(self):
        result = self.check(CAP - len(ENTRY) - 5000)

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("private/claude/instructions/work.md", result.stdout)
        self.assertIn(f"합계 {CAP}자", result.stdout)

    def test_fails_one_character_over_the_cap_and_says_by_how_much(self):
        result = self.check(CAP - len(ENTRY) - 5000 + 1)

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{CAP + 1}자로 상한 {CAP}자를 1자 넘는다", result.stdout)
        self.assertIn("회사 내용은 private/claude/lib", result.stdout)

    def test_counts_an_import_missing_from_the_checkout_as_zero(self):
        result = self.check()

        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"합계 {len(ENTRY) + 5000}자", result.stdout)

    def test_counts_the_private_file_when_both_trees_hold_the_import(self):
        self.write("private/claude/lib/style.md", "다" * 10)

        result = self.check()

        self.assertIn("private/claude/lib/style.md", result.stdout)
        self.assertIn(f"합계 {len(ENTRY) + 10}자", result.stdout)


if __name__ == "__main__":
    unittest.main()
