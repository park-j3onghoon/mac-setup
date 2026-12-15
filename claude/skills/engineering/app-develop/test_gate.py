import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

GATE = Path(__file__).with_name("gate.py").resolve()
BRIEF = """## 작업 기준

- 작업 종류: 기능
- 실기기 확인: 해당 없음
- 목적: 알림을 놓쳐도 주문 내역을 다시 확인한다.
- 현재 상황: 상세 화면을 닫으면 주문이 사라진다.
- 기대 동작: 다시 열면 마지막 주문의 금액이 보인다.
- 예외와 유지 조건: 다른 계정의 주문은 보여주지 않는다.
- 검증 방법: 주문 목록을 닫았다 열고 계정을 전환해 확인한다.
- 완료 범위: 로컬 커밋
- 결정 대기: 없음
"""
CHECK = """from pathlib import Path
import sys
if not sys.argv[1:] or Path("order").read_text() == "broken":
    raise SystemExit(23)
"""


class HookConfigurationTest(unittest.TestCase):
    def test_each_event_calls_the_gate_once_and_only_edits_match_pre_tool_use(self):
        root = GATE.parents[4]
        configs = [root / "claude/settings.json", root / "codex/hooks.json"]
        private = root / "private/claude/settings.json"
        if private.is_file():
            configs.append(private)
        for config in configs:
            with self.subTest(path=config):
                events = json.loads(config.read_text())["hooks"]
                attached = [(event, group.get("matcher")) for event, groups in events.items() for group in groups
                            for hook in group["hooks"] if "app-develop/gate.py" in hook.get("command", "")]
                edits = "^apply_patch$" if config.name == "hooks.json" else "^(Edit|Write|MultiEdit|NotebookEdit)$"
                self.assertCountEqual(attached, [("PreToolUse", edits), ("UserPromptSubmit", None), ("Stop", None)])


class GateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "example"
        self.repo.mkdir()
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            self.env.pop(key, None)
        self.git("init", "-qb", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Tests")
        self.source = self.repo / "order"
        self.source.write_text("base")
        (self.repo / "tools").mkdir()
        (self.repo / "tools/check-change.py").write_text(CHECK)
        self.git("add", ".")
        self.git("commit", "-qm", "initial")
        self.base = self.git("rev-parse", "HEAD")
        self.git("init", "--bare", "-q", str(self.root / "remote"))
        self.git("remote", "add", "origin", str(self.root / "remote"))
        self.git("push", "-q", "origin", "main")
        self.plan = self.root / "plan.md"
        self.plan.write_text(BRIEF)
        self.cli("install")

    def command(self, *args, ok=True, data=None):
        result = subprocess.run(args, input=data, cwd=self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return (result.stdout + result.stderr).strip()

    def git(self, *args, **kwargs):
        return self.command("git", *args, **kwargs)

    def cli(self, *args, **kwargs):
        return self.command(sys.executable, "-I", "-B", GATE, *args, **kwargs)

    def test_no_commit_without_an_actionable_brief(self):
        self.source.write_text("change")
        self.assertIn("작업 기준", self.git("commit", "-qam", "skip", ok=False))
        for old, new in (("목적", "기타"), ("없음", "색상 결정 중"), ("로컬 커밋", "설계"),
                         ("다른 계정의 주문은 보여주지 않는다.", "TODO")):
            self.plan.write_text(BRIEF.replace(old, new))
            self.cli("start", self.plan, "order", ok=False)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_checks_the_index_not_unstaged_code_and_rejects_failed_tests(self):
        self.cli("start", self.plan, "order")
        self.source.write_text("broken")
        self.git("add", "order")
        self.source.write_text("fixed")
        self.git("commit", "-qm", "broken", ok=False)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.git("add", "order")
        self.source.write_text("broken")
        self.git("commit", "-qm", "fixed")
        self.assertEqual(self.git("show", "HEAD:order"), "fixed")
        self.assertEqual(self.source.read_text(), "broken")
        self.git("commit", "-qam", "stale task", ok=False)

    def test_changes_to_criteria_invalidate_registration_but_progress_notes_do_not(self):
        self.cli("start", self.plan, "order")
        self.source.write_text("changed")
        self.plan.write_text(BRIEF.replace("금액", "수량"))
        self.git("commit", "-qam", "unreviewed", ok=False)
        self.plan.write_text(BRIEF + "\n## 진행\n\n검증 중\n")
        self.git("commit", "-qam", "done")

    def test_unrelated_staged_files_are_left_out_of_path_limited_commit(self):
        self.cli("start", self.plan, "order")
        self.source.write_text("fixed")
        (self.repo / "other").write_text("other")
        self.git("add", ".")
        self.git("commit", "-qm", "mixed", ok=False)
        self.git("commit", "-qm", "only", "--only", "--", "order")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "other")

    def test_concurrent_tasks_cannot_share_a_path_or_mix_commits(self):
        self.cli("start", self.plan, "order")
        second = self.root / "second.md"
        second.write_text(BRIEF)
        self.cli("start", second, "order", ok=False)
        self.cli("start", second, "other")
        self.source.write_text("fixed")
        (self.repo / "other").write_text("other")
        self.git("add", ".")
        self.git("commit", "-qm", "mixed", ok=False)
        self.git("commit", "--only", "-qm", "one", "--", "order")
        self.git("commit", "-qm", "two")

    def test_bug_and_performance_changes_require_prior_observations(self):
        for kind, name in (("버그", "bug-verify.md"), ("성능", "perf-compare.md")):
            self.plan.write_text(BRIEF.replace("작업 종류: 기능", "작업 종류: " + kind))
            self.cli("start", self.plan, "order", ok=False)
            evidence = self.root / name
            evidence.write_text(" \n")
            self.cli("start", self.plan, "order", ok=False)
            evidence.write_text("수정 전 결과에서 다른 계정의 주문이 보였다.")
            self.cli("start", self.plan, "order")

    def test_required_device_check_cannot_be_marked_not_applicable(self):
        self.plan.write_text(BRIEF.replace("해당 없음", "필요"))
        self.cli("start", self.plan, "order")
        self.source.write_text("checked")
        self.git("commit", "-qam", "done")
        head = self.git("rev-parse", "HEAD")
        report = f"## 최종 판정\n- 대상 커밋: {head}\n- 리뷰: 통과\n- 비교 근거: 금액 유지\n- 실기기: 해당 없음\n"
        review = self.root / "review-log.md"
        review.write_text(report)
        self.assertIn("실기기", self.cli("finish", self.plan, ok=False))
        review.write_text(report.replace("해당 없음", "통과"))
        self.cli("finish", self.plan)

    def test_install_does_not_overwrite_local_hooks_path(self):
        self.git("config", "core.hooksPath", "elsewhere")
        self.cli("install", ok=False)

    def test_finish_follows_its_own_commit_until_another_task_changes_the_same_input(self):
        self.cli("start", self.plan, "order")
        self.source.write_text("first")
        self.git("commit", "-qam", "first")
        first = self.git("rev-parse", "HEAD")
        (self.root / "review-log.md").write_text(
            f"## 최종 판정\n- 대상 커밋: {first}\n- 리뷰: 통과\n- 비교 근거: 주문 확인\n- 실기기: 해당 없음\n")
        second = self.root / "second.md"
        second.write_text(BRIEF)
        self.cli("start", second, "other")
        (self.repo / "other").write_text("new")
        self.git("add", "other")
        self.git("commit", "-qm", "other")
        self.assertIn(first[:12], self.cli("finish", self.plan))
        self.cli("start", second, "order")
        self.source.write_text("changed")
        self.git("commit", "-qam", "overlapping")
        self.assertIn("같은 파일", self.cli("finish", self.plan, ok=False))

    def test_a_registered_task_can_release_its_unchanged_paths(self):
        self.cli("start", self.plan, "order")
        self.cli("release", self.plan)
        self.source.write_text("changed")
        self.git("commit", "-qam", "no plan", ok=False)

    def test_an_unchecked_committed_change_cannot_be_pushed(self):
        self.git("-c", "core.hooksPath=unused", "commit", "--allow-empty", "-qm", "external")
        self.assertIn("검증 기록", self.git("push", "origin", "main", ok=False))

    def test_existing_hook_is_preserved(self):
        path = self.repo / ".git/hooks/pre-commit"
        path.unlink()
        path.write_text("existing")
        self.cli("install", ok=False)
        self.assertEqual(path.read_text(), "existing")

    def test_history_before_install_requires_review_of_the_exact_range(self):
        self.git("push", "origin", "main")
        (self.repo / ".git/hooks/pre-commit").unlink()
        self.git("commit", "--allow-empty", "-qm", "history")
        (self.repo / ".git/app-develop/project.json").unlink()
        self.cli("install")
        self.plan.write_text(BRIEF.replace("로컬 커밋", "push"))
        self.cli("start", self.plan, "order")
        self.source.write_text("checked")
        self.git("commit", "-qam", "done")
        head = self.git("rev-parse", "HEAD")
        review = self.root / "review-log.md"
        report = f"## 최종 판정\n- 대상 커밋: {head}\n- 리뷰: 통과\n- 비교 근거: 계정 전환 확인\n- 실기기: 해당 없음\n"
        review.write_text(report)
        self.git("push", "origin", "main", ok=False)
        extra = "\n## 추가 전송 승인\n- 전송 범위: {}.." + head + "\n- 사용자 승인 근거: 이 범위와 변경 목록을 확인한 뒤 진행 요청\n- 검토 근거: 기존 이력 포함 전체 차이 확인\n"
        review.write_text(report + extra.format(head))
        self.git("push", "origin", "main", ok=False)
        review.write_text(report + extra.format(self.base))
        self.git("push", "origin", "main")

    def test_local_scope_cannot_push_even_after_checks_pass(self):
        self.cli("start", self.plan, "order")
        self.source.write_text("new")
        self.git("commit", "-qam", "done")
        self.assertIn("완료 범위", self.git("push", "origin", "main", ok=False))

    def test_push_requires_evidence_for_this_commit_and_the_configured_destination(self):
        self.plan.write_text(BRIEF.replace("로컬 커밋", "push"))
        self.cli("start", self.plan, "order")
        self.source.write_text("new")
        self.git("commit", "-qam", "done")
        self.git("push", "origin", "main", ok=False)
        head = self.git("rev-parse", "HEAD")
        review = self.root / "review-log.md"
        report = "## 최종 판정\n- 대상 커밋: {}\n- 리뷰: 통과\n- 비교 근거: 주문 금액과 다른 계정의 목록을 확인했다.\n- 실기기: 해당 없음\n"
        review.write_text(report.format(self.base))
        self.git("push", "origin", "main", ok=False)
        review.write_text(report.format(head))
        self.git("push", "origin", "main:other", ok=False)
        self.git("push", "origin", "main")

    def event(self, event, session="current", **fields):
        payload = json.dumps(dict(cwd=str(self.root), session_id=session, hook_event_name=event, **fields))
        return json.loads(self.cli("assistant", data=payload) or "{}")

    def test_stop_only_reminds_the_session_that_edited_and_never_loops(self):
        self.cli("start", self.plan, "order")
        self.assertEqual(self.event("Stop"), {})
        self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.source.write_text("unsaved")
        self.assertEqual(self.event("Stop", "other"), {})
        reminder = self.event("Stop")
        self.assertEqual(reminder["decision"], "block")
        self.assertIn("finish", reminder["reason"])
        self.assertEqual(self.event("Stop", stop_hook_active=True), {})
        self.assertEqual(self.event("Stop"), {})

    def test_successful_finish_does_not_trigger_a_stop_retry(self):
        self.cli("start", self.plan, "order")
        self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.source.write_text("changed")
        self.git("commit", "-qam", "done")
        head = self.git("rev-parse", "HEAD")
        (self.root / "review-log.md").write_text(
            f"## 최종 판정\n- 대상 커밋: {head}\n- 리뷰: 통과\n- 비교 근거: 주문 확인\n- 실기기: 해당 없음\n")
        self.assertEqual(self.event("Stop"), {})

    def test_prompt_for_a_named_project_from_its_parent_does_not_leak_the_prompt(self):
        reminder = self.event("UserPromptSubmit", prompt="example에서 private_prompt_value 처리해줘")
        self.assertIn("작업 기준", reminder["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("private_prompt_value", str(reminder))
        self.assertEqual(self.event("UserPromptSubmit", prompt="unrelated"), {})

    def test_prompt_and_edit_hooks_are_scoped_to_the_enabled_repository(self):
        def hook(event, name="", **inputs):
            data = json.dumps(dict(cwd=str(self.root), hook_event_name=event, tool_name=name, tool_input=inputs))
            return self.cli("assistant", data=data)
        self.assertEqual(hook("PreToolUse", "Write", file_path="unrelated"), "")
        for name, params in (("Edit", dict(file_path=str(self.source))),
                             ("Write", dict(file_path="example/order")),
                             ("apply_patch", dict(command="*** Begin Patch\n*** Update File: example/order\n*** End Patch")),
                             ("apply_patch", dict(command="*** Add File: unrelated\n*** Move to: example/order"))):
            result = json.loads(hook("PreToolUse", name, **params))
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.cli("start", self.plan, "order")
        self.assertEqual(hook("PreToolUse", "Edit", file_path=str(self.source)), "")
        self.assertEqual(hook("PreToolUse", "Bash", command="git status"), "")
        payload = json.dumps(dict(cwd=str(self.repo), hook_event_name="UserPromptSubmit", prompt="비공개 내용"))
        context = self.cli("assistant", data=payload)
        self.assertIn("작업 기준", context)
        self.assertNotIn("비공개 내용", context)
