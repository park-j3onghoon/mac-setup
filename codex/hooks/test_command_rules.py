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

    def test_denies_a_load_that_never_ends_by_itself(self):
        self.assert_denied([
            "yes > /dev/null &",
            "(for n in 1 2 3; do yes > /dev/null & done; sleep 0.2; python3 probe.py | tail -40)",
            "nohup yes >/dev/null 2>&1 &",
            "command yes > /dev/null &",
            "yes > /dev/null",
        ], "alarm 60")
        self.assert_allowed([
            "yes | head -100",
            "yes y | sdkmanager --licenses",
            "shuf -n 26 --random-source=<(yes 1) order.py",
            "timeout 60 yes > /dev/null &",
            "perl -e 'alarm 60; exec @ARGV' yes > /dev/null &",
            "echo yes",
            "grep yes order.py",
            "(yes)|head -3",
            "time grep -rn yes src/",
            "find . -name '*.py' | xargs grep -l yes",
            "command -v yes",
            "nohup echo yes > out.txt &",
        ])

    def test_denies_jobs_p_which_prints_no_process_ids_in_zsh(self):
        self.assert_denied([
            "(for n in 1 2; do sleep 5 & done; python3 probe.py; kill $(jobs -p) 2>/dev/null)",
            'sleep 5 & kill "$(jobs -p)"',
            "zsh -c 'sleep 5 & kill $(jobs -p)'",
            "sleep 5 & kill $(jobs -lp)",
        ], "pids+=($!)")
        self.assert_allowed(["bash -c 'sleep 5 & kill $(jobs -p)'", "bash <<'EOF'\nkill $(jobs -p)\nEOF", "jobs -l", "grep 'jobs -p' order.py",
                             "nohup bash -c 'sleep 5 & wait $(jobs -p)' &", "xargs -I{} echo jobs -p {}"])

    def test_denies_running_every_gradle_task_again(self):
        self.assert_denied([
            "./gradlew :domain:test --rerun-tasks --tests '*OrderTest'",
            "./trial/scripts/check.sh --offline --rerun-tasks",
            "bash trial/scripts/check.sh --offline --rerun-tasks > check.log 2>&1",
            "cd copy/trial && caffeinate -i ./scripts/check.sh --offline --rerun-tasks",
            "ANDROID_HOME=/sdk python3 -I -B turn.py heavy ./gradlew test --rerun-tasks",
            "bash -c './gradlew test --rerun-tasks'",
        ], "--rerun을")
        self.assert_allowed([
            "./gradlew :domain:test --rerun --tests '*OrderTest'",
            "./trial/scripts/check.sh --offline",
            "python3 -I -B tools/check-change.py --full",
            "grep -rn -- --rerun-tasks trial/scripts/check.sh",
            "echo ./gradlew --rerun-tasks",
            "cat > plan.md <<'EOF'\n./gradlew test --rerun-tasks\nEOF",
        ])

    def test_hook_prints_a_deny_decision_only_for_a_denied_command(self):
        for command, expected in (("git rebase main", "deny"), ("git status", None)):
            payload = {"tool_input": {"command": command}, "cwd": self.cwd}
            result = subprocess.run([sys.executable, HOOK], input=json.dumps(payload), capture_output=True, text=True, check=True)
            decision = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] if result.stdout else None
            self.assertEqual(decision, expected)


if __name__ == "__main__":
    unittest.main()
