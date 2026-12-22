from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

PASSING = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_it(self):\n        print('RAN {name}')\n"
FAILING = PASSING + "        self.fail('BROKEN {name}')\n"


class CheckTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "--quiet", "--initial-branch=main")
        (self.repo / "scripts").mkdir()
        shutil.copy(Path(__file__).with_name("check.py"), self.repo / "scripts/check.py")
        for rule in ("verify", "check-pair", "check-layers"):
            self.write(f"scripts/{rule}.sh", "exit 0\n")
        self.write("tool/test_tool.py", PASSING.format(name="tool"))
        self.write("mac/git/test_push.py", FAILING.format(name="push"))
        self.base = self.commit()

    def git(self, *args):
        config = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.hooksPath=/dev/null"]
        return subprocess.run(["git", *config, *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "--quiet", "--message", "change")
        return self.git("rev-parse", "HEAD")

    def check(self):
        return subprocess.run([sys.executable, "scripts/check.py", self.base], cwd=self.repo, capture_output=True, text=True)

    def test_passes_without_running_a_slow_suite_whose_folder_did_not_change(self):
        self.write("tool/tool.py", "\n")
        self.commit()
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("push", result.stdout)

    def test_reports_the_output_of_a_failing_suite(self):
        self.write("tool/test_tool.py", FAILING.format(name="tool"))
        self.commit()
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("BROKEN tool", result.stdout)

    def test_reports_a_failing_rule_check(self):
        self.write("scripts/check-layers.sh", "echo WRONG LAYER; exit 1\n")
        self.commit()
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("WRONG LAYER", result.stdout)

    def test_runs_a_slow_suite_when_its_folder_changed(self):
        self.write("mac/git/hook.py", "\n")
        self.commit()
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("BROKEN push", result.stdout)


if __name__ == "__main__":
    unittest.main()
