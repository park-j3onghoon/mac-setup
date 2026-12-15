from __future__ import annotations

import fcntl
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().with_name("verify.py")


class VerificationTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = self.root / "example"
        self.repo.mkdir()
        self.report = self.root / "verification.json"
        self.git("init", "-q", "-b", "main")
        self.source = self.repo / "src" / "input"
        self.source.parent.mkdir()
        self.source.write_text("first")
        (self.repo / ".gitignore").write_text("local.settings\n")
        self.commit()
        self.probe = "from pathlib import Path; Path('../ran').touch()"

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=Tests", "-c", "user.email=test@example.com", *args],
                       cwd=self.repo, check=True, capture_output=True)

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "change")

    def verify(self, action, expected, environment="local", paths=("src",), command=None):
        args = [sys.executable, "-I", "-B", str(TOOL), action, str(self.report), environment, *paths,
                "--", sys.executable, "-c", command or self.probe]
        result = subprocess.run(args, cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout

    def test_reuses_only_the_same_check_and_inputs_even_after_an_unrelated_commit(self):
        self.verify("run", 0)
        (self.root / "ran").unlink()
        (self.repo / "notes").write_text("other session")
        self.commit()
        self.verify("reuse", 0)
        self.assertFalse((self.root / "ran").exists())
        self.verify("reuse", 1, environment="another test device")
        self.verify("reuse", 1, command="print('another check')")
        self.verify("reuse", 1, paths=("notes",))
        self.source.write_text("changed")
        self.verify("reuse", 1)
        self.commit()
        self.verify("reuse", 1)

    def test_rejects_new_and_staged_inputs(self):
        self.verify("run", 0)
        (self.repo / "src" / "new").write_text("new")
        self.verify("reuse", 1)
        self.git("add", "src")
        self.verify("reuse", 1)

    def test_local_input_can_be_absent_but_not_changed(self):
        paths = ("src", "local.settings")
        self.verify("run", 0, paths=paths)
        local = self.repo / "local.settings"
        local.write_text("local only")
        self.verify("reuse", 1, paths=paths)
        self.verify("run", 0, paths=paths)
        self.assertNotIn("local only", self.report.read_text())
        local.write_text("new local value")
        self.verify("reuse", 1, paths=paths)

    def test_change_during_check_and_failed_rerun_invalidate_earlier_success(self):
        self.verify("run", 0)
        self.verify("run", 1, command="from pathlib import Path; Path('src/input').write_text('during')")
        self.source.write_text("first")
        self.verify("reuse", 1)
        self.verify("run", 0)
        self.verify("run", 1, command="raise SystemExit(7)")
        self.assertEqual(json.loads(self.report.read_text())["exit_code"], 7)
        self.verify("reuse", 1)

    def test_no_matching_files_or_incomplete_record_never_count_as_success(self):
        self.verify("reuse", 1)
        self.report.write_text("{")
        self.verify("reuse", 1)
        self.report.unlink()
        self.verify("run", 1, paths=("typo",))
        self.assertFalse((self.root / "ran").exists())

    def test_ignored_settings_alone_do_not_cover_project_sources(self):
        self.verify("run", 1, paths=("local.settings",))
        self.assertFalse((self.root / "ran").exists())

    def test_locked_report_cannot_be_reused_or_replaced_by_another_session(self):
        self.verify("run", 0)
        with self.report.open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.verify("reuse", 1)
            self.verify("run", 1)
        self.verify("reuse", 0)

    def test_branch_change_does_not_reuse_a_result_for_the_same_tree(self):
        self.verify("run", 0)
        self.git("checkout", "-qb", "someone-else")
        self.verify("reuse", 1)

    def test_report_does_not_overwrite_an_unrelated_file(self):
        self.report.write_text('{"other": true}')
        self.verify("run", 1)
        self.assertEqual(self.report.read_text(), '{"other": true}')
        self.assertFalse((self.root / "ran").exists())

    def test_committed_change_while_the_check_runs_is_detected(self):
        change = "from pathlib import Path; import subprocess; Path('src/input').write_text('changed'); " \
                 "subprocess.run(['git','-c','user.name=t','-c','user.email=t@example.com'," \
                 "'commit','-qam','concurrent'], check=True)"
        self.verify("run", 1, command=change)
        self.assertEqual(json.loads(self.report.read_text())["status"], "failed")
