import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from command_rules import denied_reason


HOOK = Path(__file__).resolve().parent / "command_rules.py"


class CommandRulesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cwd = folder.name
        (Path(self.cwd) / "order.py").write_text("")

    def assert_denied(self, commands, fix):
        for command in commands:
            with self.subTest(command=command):
                self.assertIn(fix, denied_reason(command, self.cwd) or "")

    def assert_allowed(self, commands):
        for command in commands:
            with self.subTest(command=command):
                self.assertIsNone(denied_reason(command, self.cwd))

    def test_denies_commands_that_rewrite_commits(self):
        self.assert_denied([
            "git rebase main",
            "git rebase -i HEAD~3",
            "git -C /repo -c core.editor=true rebase --continue",
            "git reset --soft HEAD~1",
            "git reset HEAD^",
            "git reset origin/main",
            "git reset --mixed 1a2b3c4",
            "git merge --squash topic",
            "cd /repo && git rebase main",
            "bash -c 'git rebase main'",
            "echo $(git reset --soft HEAD~1)",
        ], "새 커밋으로")

    def test_allows_unstaging_and_leaving_a_rebase(self):
        self.assert_allowed([
            "git reset",
            "git reset HEAD",
            "git reset -- order.py",
            "git reset HEAD~1 -- order.py",
            "git reset HEAD order.py",
            "git reset order.py",
            "git rebase --abort",
            "git merge origin/main",
            "gh pr merge 3 --squash",
            'grep -rn "git rebase" .',
            "cat > notes.md <<'EOF'\ngit rebase main\nEOF",
        ])

    def test_denies_restarting_the_adb_server_but_allows_other_adb_commands(self):
        self.assert_denied(["adb kill-server", "~/sdk/platform-tools/adb start-server", "adb -s F7 kill-server; adb devices"],
                           "adb_wait.py")
        self.assert_allowed(["adb devices", "adb shell am start-activity app", "echo adb kill-server"])

    def test_denies_a_gitploy_dry_run_that_would_really_deploy(self):
        self.assert_denied([
            "gitploy deploy alice/repo --env staging --ref main --dry-run",
            "GITPLOY_DEFAULT_OWNER=alice gitploy deployment create alice/repo --dry-run=true --env staging",
            "cd /repo && gitploy --dry-run deploy",
        ], "gitploy config")
        self.assert_allowed([
            "gitploy deployment create alice/repo --env staging --ref main --type branch",
            "gitploy config alice/repo",
            "helm upgrade app . --dry-run && gitploy deployment list alice/repo",
            "echo gitploy deploy --dry-run",
        ])

    def test_hook_prints_a_deny_decision_only_for_a_denied_command(self):
        for command, expected in (("git rebase main", "deny"), ("git status", None)):
            payload = {"tool_input": {"command": command}, "cwd": self.cwd}
            result = subprocess.run([sys.executable, HOOK], input=json.dumps(payload), capture_output=True, text=True, check=True)
            decision = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] if result.stdout else None
            self.assertEqual(decision, expected)


if __name__ == "__main__":
    unittest.main()
