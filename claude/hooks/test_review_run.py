import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("review_run.py")


class ReviewRunTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.repo = self.home / "repo"
        self.copy = self.home / "another tree"
        self.diff = self.home / "changes.diff"
        self.diff.write_text("diff --git a/a b/a\n+one\n")
        self.git("init", "-q", str(self.repo))
        for name in ("first", "second"):
            self.git("-C", self.repo, "-c", "user.name=Example", "-c", "user.email=test@example.org",
                     "commit", "--allow-empty", "-qm", name)
        self.git("-C", self.repo, "worktree", "add", "--detach", "-q", self.copy)
        self.base, self.head = self.git("-C", self.repo, "rev-parse", "HEAD~1", "HEAD").splitlines()
        self.scope = dict(repo=str(self.repo), base=self.base, head=self.head, diff=[str(self.diff)],
                          purpose="implementation", criteria="standard", approval="v1")

    def git(self, *args):
        return subprocess.check_output(["git", *args], text=True, timeout=10,
                                       env=dict(os.environ, HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1"))

    def invoke(self, *args, payload=None, success=True):
        response = subprocess.run([sys.executable, "-I", "-B", SCRIPT, *args],
                                  env=dict(os.environ, HOME=str(self.home)), text=True,
                                  input=json.dumps(payload), capture_output=True, timeout=12)
        if success:
            self.assertEqual(response.returncode, 0, response.stderr)
        else:
            self.assertNotEqual(response.returncode, 0)
        return response.stdout.strip()

    def request(self, run, scope=None, *, args=None, skill="code-review", event="PreToolUse", **other):
        if args is None:
            args = "max review-scope: " + json.dumps(scope or self.scope) + "\nRead the indicated files."
        payload = dict(hook_event_name=event, tool_name="Skill", session_id="session-" + run,
                       agent_id="owner-" + run, tool_use_id=run,
                       tool_input=dict(skill=skill, args=args), **other)
        output = self.invoke(payload=payload)
        return json.loads(output)["hookSpecificOutput"] if output else {}

    def test_concurrent_worktrees_share_one_review_and_resolve_a_copied_patch(self):
        path = self.home / "other copy.diff"
        path.write_bytes(self.diff.read_bytes())
        copy = dict(self.scope, diff=[str(path)], repo=str(self.copy), head=self.head[:10])
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(self.request, "first"), pool.submit(self.request, "other", copy)]
        results = [job.result() for job in jobs]
        self.assertCountEqual([r.get("permissionDecision") for r in results], [None, "deny"])
        denied = next(r for r in results if r.get("permissionDecision"))
        owner = "first" if results[0] != denied else "other"
        self.assertIn("session-" + owner, denied["permissionDecisionReason"])
        self.assertIn("owner-" + owner, denied["permissionDecisionReason"])

    def test_original_freeform_calls_do_not_restart_an_unfinished_review(self):
        first = (f"max {self.diff} 기준 커밋 {self.base[:8]} 대상 커밋 {self.head[:8]} "
                 f"작업 디렉토리 {self.repo} 리뷰 범위는 이 diff 파일")
        copied = self.home / "saved.diff"
        copied.write_bytes(self.diff.read_bytes())
        second = (f"max {copied} 기준 커밋 {self.base}, 대상 커밋 {self.head} (diff 파일) "
                  f"작업 디렉토리(읽기만): {self.repo} (HEAD {self.head})")
        self.assertNotIn("permissionDecision", self.request("a", args=first))
        self.request("a", args=first, event="PostToolUse", tool_response="Running in the background as @code-review")
        blocked = self.request("b", args=second)
        self.assertEqual(blocked["permissionDecision"], "deny")
        self.assertIn("@code-review", blocked["permissionDecisionReason"])
        self.assertIn("session-a", self.invoke("status", "a"))

    def test_recorded_result_is_reusable_only_while_unchanged(self):
        self.request("a")
        result = self.home / "report.md"
        self.invoke("complete", "a", result, success=False)
        result.write_text("Reviewed the complete diff.")
        self.invoke("complete", "a", result)
        self.invoke("failed", "a", "late failure", success=False)
        denied = self.request("b")
        self.assertEqual(denied["permissionDecision"], "deny")
        self.assertIn(str(result), denied["permissionDecisionReason"])
        result.write_text("Other document.")
        self.assertNotIn("permissionDecision", self.request("c"))
        self.invoke("complete", "a", result, success=False)
        self.assertIn("session-c", self.request("d")["permissionDecisionReason"])

    def test_unknown_state_waits_until_confirmed_failure_and_stale_callback_cannot_unlock_successor(self):
        self.request("a")
        self.request("a", event="PostToolUseFailure", error="interrupted")
        self.assertEqual(self.request("b")["permissionDecision"], "deny")
        self.invoke("failed", "a", "TaskStop confirmed")
        self.assertNotIn("permissionDecision", self.request("c"))
        self.invoke("failed", "a", "late", success=False)
        self.assertIn("session-c", self.request("d")["permissionDecisionReason"])

    def test_distinct_purposes_and_changed_inputs_still_launch(self):
        self.request("a")
        for field, value in [("base", self.head), ("head", self.base), ("purpose", "independent"),
                             ("criteria", "correctness"), ("approval", "v2")]:
            with self.subTest(field=field):
                response = self.request(field, dict(self.scope, **{field: value}))
                self.assertNotIn("permissionDecision", response)
        self.diff.write_text("+changed\n")
        self.assertNotIn("permissionDecision", self.request("new"))

    def test_unmanaged_commands_pass_and_broken_managed_inputs_do_not_launch(self):
        self.assertEqual(self.request("a", skill="other"), {})
        self.assertEqual(self.request("b", args="max feature-branch"), {})
        self.assertEqual(self.request("c", args="max review-scope: {")["permissionDecision"], "deny")
        self.diff.unlink()
        self.assertEqual(self.request("d")["permissionDecision"], "deny")

    def test_registered_once_for_each_skill_event(self):
        hooks = json.loads((SCRIPT.parent.parent / "settings.json").read_text())["hooks"]
        for event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            commands = [hook["command"] for group in hooks.get(event, []) if group["matcher"] == "^Skill$"
                        for hook in group["hooks"] if "review_run.py" in hook["command"]]
            self.assertEqual(len(commands), 1, event)
