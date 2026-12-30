import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest

GATE = Path(__file__).with_name("gate.py").resolve()
STOP_SECONDS = float(re.search(r"^STOP_SECONDS = ([\d.]+)$", GATE.read_text(), re.M)[1])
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
CONFIG = "# 예시\n\n## 핵심 기능\n\n- 주문 표시: 주문 금액이 그대로 보인다.\n"
SIGNALS = "# 예시\n\n## 구조 신호\n\n- 상태: src/.*\\.py :: ^state (\\w+)\n- 입구: src/.* :: port \\w+\n"
NOTICE = "\n## 계획 때 답할 상황\n\n- 알림 순서: 알림이 여러 개 올 때 보이는 순서\n"
TWO_CORE = CONFIG + "- 결제 표시: 결제 금액이 그대로 보인다.\n"
REGRESSION = "def rejects_other_account(): pass\n"
FAIL_LOG = "python3 -m unittest order_test\nFAIL: rejects_other_account\nexit 1\n"
UNCHANGED = "- 구조 결정: 영향 없음. 계정 확인은 그대로 주문 조회가 맡는다.\n"
DECIDED = "정함. 주문을 열면 금액이 보인다(요청 원문). 확인 시험 order_test::shows_order"
CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")
# af7722c에서 켠 저장소의 문서 계획과 기능 계획을 등록할 때 잰 git branch --show-current 호출 수다.
BRANCH_READS = 1


def load_gate():
    """gate.py를 이 프로세스에 새로 불러온다. 모듈 값을 바꾸는 시험이 다른 시험에 닿지 않는다."""
    spec = importlib.util.spec_from_file_location("gate_in_process", GATE)
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate


class HookConfigurationTest(unittest.TestCase):
    def test_each_event_calls_the_gate_once_and_pre_tool_use_matches_edits_and_claude_questions(self):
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
                codex = config.name == "hooks.json"
                edits = "^apply_patch$" if codex else "^(Edit|Write|MultiEdit|NotebookEdit)$"
                after = "^(Bash|apply_patch)$" if codex else "^(Bash|Edit|Write|MultiEdit)$"
                stops = [hook["timeout"] for group in events["Stop"] for hook in group["hooks"]
                         if "app-develop/gate.py" in hook.get("command", "")]
                self.assertTrue(stops and all(limit >= STOP_SECONDS + 1 for limit in stops), stops)
                questions = [] if codex else [("PreToolUse", "^AskUserQuestion$")]
                self.assertCountEqual(attached, [("PreToolUse", edits), ("PostToolUse", after),
                                                 ("UserPromptSubmit", None), ("Stop", None), *questions])
                asks = [hook["command"] for group in events["PreToolUse"] if group.get("matcher") == "^AskUserQuestion$"
                        for hook in group["hooks"]]
                self.assertTrue(all(command.endswith(" || exit 1") for command in asks), asks)


class GateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OPTIONAL_LOCKS"):
            self.env.pop(key, None)
        self.make_repo("example", "remote")

    def make_repo(self, name, remote, *formats):
        """설치까지 마친 시험 저장소 name과 원격 remote를 root 아래 만든다. formats는 git init에 더할 인자다."""
        self.repo = self.root / name
        self.repo.mkdir()
        self.git("init", "-qb", "main", *formats)
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Tests")
        self.source = self.repo / "order"
        self.source.write_text("base")
        (self.repo / "tools").mkdir()
        (self.repo / "tools/check-change.py").write_text(CHECK)
        self.git("add", ".")
        self.git("commit", "-qm", "initial")
        self.base = self.git("rev-parse", "HEAD")
        self.git("init", "--bare", "-q", *formats, str(self.root / remote))
        self.git("remote", "add", "origin", str(self.root / remote))
        self.git("push", "-q", "origin", "main")
        self.plan = self.root / "plan.md"
        self.plan.write_text(BRIEF)
        self.cli("install")

    def command(self, *args, ok=True, data=None, timeout=None):
        result = subprocess.run(args, input=data, cwd=self.repo, env=self.env, capture_output=True, text=True,
                                timeout=timeout)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return (result.stdout + result.stderr).strip()

    def git(self, *args, **kwargs):
        return self.command("git", *args, **kwargs)

    def cli(self, *args, **kwargs):
        return self.command(sys.executable, "-I", "-B", GATE, *args, **kwargs)

    def separate(self, kind="기능"):
        self.cli("install", "--separate-changes")
        self.plan.write_text(BRIEF.replace("작업 종류: 기능", "작업 종류: " + kind).replace("로컬 커밋", "push") +
                             "\n## 설계 점검\n- 전체 탐색: 주문 조회와 결제 화면을 찾았다.\n"
                             "- 시스템 설계: 주문 화면이 조회 실패를 표시한다.\n"
                             "- 데이터 수명: 계정별 주문을 읽고 저장하지 않는다.\n" + UNCHANGED)
        self.review = self.root / "review-log.md"
        if kind == "버그":
            (self.root / "bug-verify.md").write_text("수정 전 조회 실패 때 주문이 사라진다.")

    def inspect(self, kind="기능"):
        result = self.cli("inspect", self.plan)
        heading = next(line for line in result.splitlines() if line.startswith("## 커밋 점검 "))
        field = {"기능": "합의한 변경", "버그": "재현과 수정", "리팩터링": "동작 보존"}[kind]
        title = f"[{kind}] 주문 목록의 계정을 확인한다"
        self.review.write_text(f"{heading}\n- 커밋 제목: {title}\n- {field}: 같은 입력에 같은 계정의 주문만 보인다.\n")
        return title

    def stage(self, kind="기능"):
        self.separate(kind)
        self.cli("start", self.plan, "order")
        self.source.write_text("updated")
        self.git("add", "order")
        return self.inspect(kind)

    def test_opt_in_requires_design_and_rejects_a_changed_decision(self):
        self.cli("install", "--separate-changes")
        self.cli("install")
        self.assertIn("설계 점검", self.cli("start", self.plan, "order", ok=False))
        self.separate()
        self.cli("start", self.plan, "order")
        self.plan.write_text(self.plan.read_text().replace("저장하지 않는다", "저장한다"))
        result = self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_each_commit_needs_the_exact_reviewed_files_content_and_title(self):
        self.separate()
        self.cli("start", self.plan, "order", "other")
        self.source.write_text("changed")
        self.git("add", "order")
        self.cli("inspect", self.plan, ok=False)
        self.git("commit", "-qm", "[기능] 일부만", ok=False)
        self.cli("start", self.plan, "order")
        self.git("commit", "-qm", "[기능] 미검토", ok=False)
        title = self.inspect()
        self.source.write_text("unreviewed")
        self.git("commit", "-qam", title, ok=False)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.git("add", "order")
        self.inspect()
        self.git("commit", "-qm", "[버그] 다른 목적", ok=False)
        self.git("commit", "-qm", title)

    def test_bug_cannot_be_relabelled_as_a_feature_or_refactoring(self):
        title = self.stage("버그")
        self.inspect("기능")
        self.git("commit", "-qm", title, ok=False)
        self.inspect("버그")
        note = self.review.read_text()
        self.review.write_text(note.replace("[버그]", "[버그] [리팩터링]"))
        self.git("commit", "-qm", "[버그] [리팩터링] 주문 목록의 계정을 확인한다", ok=False)
        self.review.write_text(note)
        self.git("commit", "-qm", title)
        self.cli("release", self.plan)
        self.separate("리팩터링")
        self.cli("start", self.plan, "order", ok=False)

    def test_refactor_runs_the_same_checks_on_the_parent_and_staged_copy(self):
        checker = self.repo / "tools/check-change.py"
        tracker = self.root / "checks"
        checker.write_text(CHECK + f"""
import os
with Path({str(tracker)!r}).open("a") as log:
    print(os.environ["APP_DEVELOP_KIND"], sys.argv[1], Path("order").read_text(), file=log)
""")
        self.git("-c", "core.hooksPath=unused", "commit", "-qam", "test setup")
        title = self.stage("리팩터링")
        self.source.write_text("broken")
        self.git("commit", "-qm", title)
        self.assertEqual(tracker.read_text().splitlines(), ["리팩터링 order base", "리팩터링 order updated"])
        self.assertEqual(self.source.read_text(), "broken")

    def test_each_check_is_told_the_repository_and_the_tree_its_copy_came_from(self):
        tracker = self.root / "checks"
        (self.repo / "tools/check-change.py").write_text(CHECK + f"""
import os
with Path({str(tracker)!r}).open("a") as log:
    print(os.environ["APP_DEVELOP_REPO"], os.environ["APP_DEVELOP_TREE"], file=log)
""")
        self.git("-c", "core.hooksPath=unused", "commit", "-qam", "test setup")
        before = self.git("rev-parse", "HEAD^{tree}")
        self.git("commit", "-qm", self.stage("리팩터링"))
        after = self.git("rev-parse", "HEAD^{tree}")
        self.assertEqual(tracker.read_text().splitlines(), [f"{self.repo} {before}", f"{self.repo} {after}"])

    def test_a_change_staged_during_a_check_reaches_neither_the_copy_nor_its_tree(self):
        tracker = self.root / "checks"
        (self.repo / "tools/check-change.py").write_text(CHECK + f"""
import os, subprocess
with Path({str(tracker)!r}).open("a") as log:
    print(os.environ["APP_DEVELOP_TREE"], Path("late").exists(), file=log)
Path(os.environ["APP_DEVELOP_REPO"], "late").write_text("another session")
subprocess.run(["git", "-C", os.environ["APP_DEVELOP_REPO"], "add", "late"], check=True)
""")
        self.git("-c", "core.hooksPath=unused", "commit", "-qam", "test setup")
        title, checked = self.stage("리팩터링"), self.git("write-tree")
        self.git("commit", "-qm", title, ok=False)
        self.assertEqual(tracker.read_text().splitlines()[1], f"{checked} False")

    def test_refactoring_cannot_silently_repair_a_failing_baseline(self):
        self.source.write_text("broken")
        self.git("-c", "core.hooksPath=unused", "commit", "-qam", "test setup")
        title = self.stage("리팩터링")
        self.git("commit", "-qm", title, ok=False)
        self.assertEqual(self.git("show", "HEAD:order"), "broken")

    def test_inspection_and_commit_only_include_selected_paths(self):
        self.separate()
        self.cli("start", self.plan, "order")
        self.source.write_text("approved")
        (self.repo / "other").write_text("unrelated")
        self.git("add", ".")
        title = self.inspect()
        self.git("commit", "-qm", title, ok=False)
        self.git("commit", "-qm", title, "--only", "--", "order")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "other")

    def test_finish_and_push_require_whole_project_system_and_data_review(self):
        title = self.stage()
        self.git("commit", "-qm", title)
        head = self.git("rev-parse", "HEAD")
        original = self.review.read_text()
        verdict = (f"\n## 최종 판정\n- 대상 커밋: {head}\n- 리뷰: 통과\n- 비교 근거: 계정별 주문 대조\n"
                   "- 실기기: 해당 없음\n")
        review = ("- 전체 검토: 주문과 결제 화면의 호출자를 대조했다.\n- 시스템 검증: 조회 실패를 표시했다.\n"
                  "- 데이터 검증: 계정 전환 뒤 이전 계정 주문이 없었다.\n- 리팩터링 판정: 유지 주문 판단이 한 곳이다.\n")
        for missing in review.splitlines(keepends=True):
            self.review.write_text(original + verdict + review.replace(missing, ""))
            self.cli("finish", self.plan, ok=False)
        self.git("push", "origin", "main", ok=False)
        self.review.write_text(verdict + review)
        self.cli("finish", self.plan, ok=False)
        self.review.write_text(original + verdict + review)
        self.cli("finish", self.plan)
        self.git("push", "origin", "main")

    def commit_task(self, plan, content, path="order"):
        self.cli("start", plan, path)
        (self.repo / path).write_text(content)
        self.git("add", path)
        heading = next(line for line in self.cli("inspect", plan).splitlines() if line.startswith("## 커밋 점검 "))
        title = f"[기능] 주문을 {content}로 바꾼다"
        with plan.with_name("review-log.md").open("a") as log:
            log.write(f"\n{heading}\n- 커밋 제목: {title}\n- 합의한 변경: 주문을 {content}로 바꿨다.\n")
        self.git("commit", "-qm", title)
        return self.git("rev-parse", "HEAD")

    def append(self, plan, text):
        with plan.with_name("review-log.md").open("a") as log:
            log.write(text)

    def close(self, plan, head, device="해당 없음"):
        self.append(plan, f"\n## 최종 판정\n- 대상 커밋: {head}\n- 리뷰: 통과\n- 비교 근거: 계정별 주문 대조\n"
                    f"- 실기기: {device}\n- 전체 검토: 주문과 결제 화면의 호출자를 대조했다.\n"
                    "- 시스템 검증: 조회 실패를 표시했다.\n- 데이터 검증: 계정 전환 뒤 이전 계정 주문이 없었다.\n"
                    "- 리팩터링 판정: 유지 주문 판단이 한 곳이다.\n")

    def approve(self, plan):
        self.append(plan, f"\n## 추가 전송 승인\n- 전송 범위: {self.base}..{self.git('rev-parse', 'HEAD')}\n"
                    "- 사용자 승인 근거: 개인 저장소 push 사전 승인\n- 검토 근거: 두 계획의 커밋을 대조했다.\n")

    def hand_over(self, plan, child, commit):
        self.append(plan, f"\n## 이어받음\n- 이어받은 계획: {child}\n- 이어받은 커밋: {commit}\n"
                    "- 이어받은 근거: 하위 계획이 수량 표시로 좁혀 실기기까지 마감했다.\n")

    def taken_over(self, parent_device="필요", child_device="필요", handed=True):
        """부모가 커밋한 뒤 작업 기준을 고치고, 하위 계획이 이어서 커밋하고 마감한 이력."""
        self.separate()
        parent = self.plan
        parent.write_text(parent.read_text().replace("실기기 확인: 해당 없음", "실기기 확인: " + parent_device))
        child = self.root / "child/plan.md"
        child.parent.mkdir()
        child.write_text(self.plan.read_text().replace("실기기 확인: " + parent_device, "실기기 확인: " + child_device))
        self.commit_task(parent, "first")
        last = self.commit_task(parent, "parent")
        parent.write_text(parent.read_text().replace("마지막 주문의 금액", "마지막 주문의 수량"))
        tip = self.commit_task(child, "child")
        self.close(child, tip, "통과" if child_device == "필요" else "해당 없음")
        self.approve(child)
        if handed:
            self.hand_over(parent, child, last)
        return parent, child, last

    def test_a_plan_taken_over_by_a_finished_child_is_closed(self):
        parent, _, last = self.taken_over()
        self.assertIn(last[:12], self.cli("finish", parent))
        self.git("push", "origin", "main")

    def test_handover_checks_the_childs_last_commit_like_push(self):
        parent, child, last = self.taken_over()
        later = self.root / "later/plan.md"
        later.parent.mkdir()
        later.write_text(child.read_text())
        self.commit_task(later, "later")
        self.assertIn(last[:12], self.cli("finish", parent))
        self.assertIn("같은 파일", self.cli("finish", child, ok=False))

    def test_without_a_handover_a_changed_plan_still_blocks_as_before(self):
        parent, _, _ = self.taken_over(handed=False)
        self.cli("finish", parent, ok=False)
        self.assertIn("커밋 후 작업 기준이 바뀌었습니다", self.git("push", "origin", "main", ok=False))

    def test_handover_keeps_the_record_of_every_parent_commit(self):
        parent, _, _ = self.taken_over()
        review = parent.with_name("review-log.md")
        review.write_text(review.read_text().replace("주문을 first로 바꿨다.", "주문을 first로 바꾸고 고쳤다."))
        self.assertIn("커밋 점검 당시의 근거", self.git("push", "origin", "main", ok=False))

    def test_handover_must_name_the_parents_last_commit(self):
        parent, _, last = self.taken_over()
        review = parent.with_name("review-log.md")
        review.write_text(review.read_text().replace(f"이어받은 커밋: {last}", f"이어받은 커밋: {last[:12]}"))
        self.assertIn("이어받은 커밋", self.cli("finish", parent, ok=False))

    def test_handover_child_must_continue_from_the_parents_last_commit(self):
        self.separate()
        parent = self.plan
        child = self.root / "child/plan.md"
        child.parent.mkdir()
        child.write_text(parent.read_text())
        self.commit_task(parent, "first")
        tip = self.commit_task(child, "child", path="other")
        self.close(child, tip)
        last = self.commit_task(parent, "second")
        self.hand_over(parent, child, last)
        self.assertIn("뒤에 있어야", self.cli("finish", parent, ok=False))

    def test_handover_needs_the_child_to_finish(self):
        parent, child, _ = self.taken_over()
        review = child.with_name("review-log.md")
        review.write_text(review.read_text().replace("- 리뷰: 통과", "- 리뷰: 재리뷰 중"))
        self.assertIn("리뷰", self.cli("finish", parent, ok=False))

    def test_handover_cannot_drop_a_required_device_check(self):
        parent, _, _ = self.taken_over(child_device="해당 없음")
        self.assertIn("실기기", self.cli("finish", parent, ok=False))

    def recheck(self, plan, commit, device="폰 final 판에서 주문 목록을 닫았다 열었다"):
        self.append(plan, f"\n## 재검증\n- 재검증 커밋: {commit}\n- 재실행 시험: 그 커밋 사본 check.sh 통과, check.log\n"
                    f"- 실기기 근거: {device}\n- 겹친 변경 리뷰: 뒤 작업 리뷰가 주문 금액 표시를 바꾸지 않음을 봤다.\n")

    def overlapped(self, device="해당 없음"):
        """앞 계획이 커밋하고 마감한 뒤 뒤 계획이 같은 파일을 두 번 바꾼 이력."""
        self.separate()
        self.plan.write_text(self.plan.read_text().replace("실기기 확인: 해당 없음", "실기기 확인: " + device))
        later = self.root / "later/plan.md"
        later.parent.mkdir()
        later.write_text(self.plan.read_text())
        head = self.commit_task(self.plan, "first")
        self.close(self.plan, head, "통과" if device == "필요" else "해당 없음")
        older = self.commit_task(later, "later")
        newest = self.commit_task(later, "latest")
        return head, older, newest

    def test_a_task_rechecked_at_the_last_overlapping_commit_is_closed(self):
        head, _, newest = self.overlapped()
        self.assertIn(newest, self.cli("finish", self.plan, ok=False))
        self.recheck(self.plan, newest)
        self.assertIn(head[:12], self.cli("finish", self.plan))

    def test_recheck_must_name_the_last_overlapping_commit(self):
        _, older, newest = self.overlapped()
        side = self.git("commit-tree", newest + "^{tree}", "-p", self.base, "-m", "side")
        for commit in (newest[:12], "0" * 40, side, older):
            with self.subTest(commit=commit):
                review = self.review.read_text().split("\n## 재검증")[0]
                self.review.write_text(review)
                self.recheck(self.plan, commit)
                error = self.cli("finish", self.plan, ok=False)
                self.assertIn("마지막으로 바꾼 커밋이 아닙니다", error)
                self.assertIn(newest, error)

    def test_recheck_needs_every_field(self):
        _, _, newest = self.overlapped()
        original = self.review.read_text()
        self.recheck(self.plan, newest)
        complete = self.review.read_text()
        for line in complete[len(original):].splitlines(keepends=True)[2:]:
            with self.subTest(line=line):
                self.review.write_text(complete.replace(line, ""))
                self.assertIn("'- 겹친 변경 리뷰:'에", self.cli("finish", self.plan, ok=False))

    def test_recheck_cannot_drop_a_required_device_check(self):
        head, _, newest = self.overlapped(device="필요")
        self.recheck(self.plan, newest, device="해당 없음")
        self.assertIn("폰 확인 근거", self.cli("finish", self.plan, ok=False))
        self.review.write_text(self.review.read_text().replace("실기기 근거: 해당 없음", "실기기 근거: 폰 final 판 확인"))
        self.assertIn(head[:12], self.cli("finish", self.plan))

    def test_status_warns_when_a_committed_plan_changes_its_criteria(self):
        self.separate()
        warning = "커밋한 계획의 작업 기준이 커밋 때와 다릅니다"
        self.cli("start", self.plan, "order")
        self.plan.write_text(self.plan.read_text().replace("마지막 주문의 금액", "마지막 주문의 품목"))
        self.assertNotIn(warning, self.cli("status"))
        self.commit_task(self.plan, "first")
        self.plan.write_text(self.plan.read_text() + "\n## 진행\n\n리뷰 중\n")
        self.assertNotIn(warning, self.cli("status"))
        self.plan.write_text(self.plan.read_text().replace("결정 대기: 없음", "결정 대기: 수량 표시"))
        self.assertIn(f"{warning}. 이 계획은 고치지 말고 바뀐 목적은 새 계획 폴더에서 다루세요. {self.plan}",
                      self.cli("status"))

    def test_status_does_not_warn_about_a_plan_closed_by_handover(self):
        parent, child, last = self.taken_over(handed=False)
        self.assertIn(f"새 계획 폴더에서 다루세요. {parent}", self.cli("status"))
        self.hand_over(parent, child, last)
        self.assertNotIn("작업 기준이 커밋 때와 다릅니다", self.cli("status"))

    def edited(self, tool, **inputs):
        """편집 뒤 훅이 에이전트에게 보이는 경고. 경고가 없으면 빈 문자열."""
        result = self.event("PostToolUse", tool_name=tool, tool_input=inputs, duration_ms=30)
        return result.get("hookSpecificOutput", {}).get("additionalContext", "")

    def change_criteria(self, plan):
        plan.write_text(plan.read_text().replace("결정 대기: 없음", "결정 대기: 수량 표시"))

    def test_edit_hook_warns_right_after_a_committed_plan_changes_its_criteria(self):
        self.separate()
        self.commit_task(self.plan, "first")
        self.change_criteria(self.plan)
        warning = "커밋한 계획의 작업 기준이 커밋 때와 다릅니다. 이 계획은 고치지 말고 바뀐 목적은 새 계획 폴더에서 다루세요. "
        self.assertIn(warning + str(self.plan), self.edited("Edit", file_path=str(self.plan)))
        self.assertIn(warning + str(self.plan), self.edited("Bash", command="python3 plan_edit.py replace-line \"$PLAN\""))
        patch = f"*** Begin Patch\n*** Update File: {self.plan}\n*** End Patch"
        self.assertIn(warning + str(self.plan), self.edited("apply_patch", command=patch))

    def test_edit_hook_ignores_criteria_changed_before_the_first_commit(self):
        self.separate()
        self.cli("start", self.plan, "order")
        self.change_criteria(self.plan)
        self.assertEqual(self.edited("Edit", file_path=str(self.plan)), "")
        self.assertEqual(self.edited("Bash", command="true"), "")

    def test_edit_hook_ignores_a_plan_closed_by_handover(self):
        parent, child, last = self.taken_over(handed=False)
        self.assertIn(str(parent), self.edited("Write", file_path=str(parent)))
        self.hand_over(parent, child, last)
        self.assertEqual(self.edited("Write", file_path=str(parent)), "")

    def test_edit_hook_ignores_edits_to_files_that_are_not_plans(self):
        self.separate()
        self.commit_task(self.plan, "first")
        self.change_criteria(self.plan)
        self.assertEqual(self.edited("Edit", file_path=str(self.source)), "")
        os.utime(self.plan, (1, 1))
        self.assertEqual(self.edited("Bash", command="git status"), "")

    def test_upgrade_keeps_old_commit_proofs_but_not_unchecked_registrations(self):
        self.cli("start", self.plan, "order", "other")
        self.source.write_text("existing")
        self.git("commit", "-qam", "already checked")
        head = self.git("rev-parse", "HEAD")
        (self.root / "review-log.md").write_text(
            f"## 최종 판정\n- 대상 커밋: {head}\n- 리뷰: 통과\n- 비교 근거: 주문 확인\n- 실기기: 해당 없음\n")
        self.cli("install", "--separate-changes")
        self.cli("finish", self.plan)
        (self.repo / "other").write_text("unverified")
        self.git("add", "other")
        self.git("commit", "-qm", "legacy", ok=False)

    def test_foreign_commit_message_hook_is_not_replaced(self):
        hook = self.repo / ".git/hooks/commit-msg"
        hook.write_text("existing")
        self.cli("install", "--separate-changes", ok=False)
        self.assertEqual(hook.read_text(), "existing")
        self.cli("start", self.plan, "order")

    def test_unchanged_work_cannot_be_relabelled_mid_edit(self):
        self.separate()
        self.cli("start", self.plan, "order")
        self.source.write_text("unfinished")
        self.separate("버그")
        self.assertIn("분리", self.cli("start", self.plan, "order", ok=False))

    def test_no_commit_without_the_project_wide_search(self):
        self.separate()
        text = self.plan.read_text()
        self.plan.write_text("".join(line for line in text.splitlines(keepends=True) if "전체 탐색" not in line))
        self.assertIn("전체 탐색", self.cli("start", self.plan, "order", ok=False))

    def test_reviewed_evidence_for_earlier_commits_is_retained_on_push(self):
        title = self.stage()
        self.git("commit", "-qm", title)
        old = self.review.read_text()
        self.cli("start", self.plan, "order")
        self.source.write_text("another step")
        self.git("add", "order")
        self.git("commit", "-qm", self.inspect())
        head = self.git("rev-parse", "HEAD")
        verdict = (f"\n## 최종 판정\n- 대상 커밋: {head}\n- 리뷰: 통과\n- 비교 근거: 주문 조회 확인\n"
                   "- 실기기: 해당 없음\n- 전체 검토: 주문과 결제 화면 확인\n- 시스템 검증: 미결제 예외 확인\n"
                   "- 데이터 검증: 다른 계정의 값이 안 보인다.\n- 리팩터링 판정: 유지 주문 판단이 한 곳이다.\n")
        final = self.review.read_text() + verdict
        self.review.write_text(final)
        self.git("push", "origin", "main", ok=False)
        self.review.write_text(old + "\n" + final)
        self.git("push", "origin", "main")

    def test_change_after_the_refactor_baseline_cannot_break_existing_tests(self):
        self.separate("리팩터링")
        self.cli("start", self.plan, "order")
        self.source.write_text("broken")
        self.git("add", "order")
        self.git("commit", "-qm", self.inspect("리팩터링"), ok=False)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_two_kinds_of_evidence_cannot_describe_one_commit(self):
        title = self.stage()
        self.review.write_text(self.review.read_text() + "- 재현과 수정: 다른 계정 오류도 수정했다.\n")
        self.assertIn("목적", self.git("commit", "-qm", title, ok=False))

    def test_feature_verdict_cannot_claim_refactoring_in_the_same_commit(self):
        title = self.stage()
        self.git("commit", "-qm", title)
        head = self.git("rev-parse", "HEAD")
        self.review.write_text(self.review.read_text() +
            f"\n## 최종 판정\n- 대상 커밋: {head}\n- 리뷰: 통과\n- 비교 근거: 주문 조회 확인\n"
            "- 실기기: 해당 없음\n- 전체 검토: 주문과 결제 화면 확인\n- 시스템 검증: 미결제 예외 확인\n"
            "- 데이터 검증: 다른 계정 주문이 안 보인다.\n- 리팩터링 판정: 완료 결제 코드도 함께 정리했다.\n")
        self.assertIn("리팩터링", self.cli("finish", self.plan, ok=False))

    def plain_repo(self):
        self.repo = self.root / "plain"
        self.repo.mkdir()
        self.git("init", "-qb", "topic")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Tests")
        self.source = self.repo / "order.py"
        self.plan.write_text("## 작업 기준\n- 작업 종류: 기능\n- 목적: 주문 상세를 표시한다.\n")
        self.review = self.root / "review-log.md"

    def test_common_gate_requires_a_purpose_before_editing_in_any_repo(self):
        self.plain_repo()
        result = self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.cli("start", self.plan, "order.py")
        self.assertEqual(self.event("PreToolUse", tool_name="apply_patch",
                                   tool_input={"command": "*** Add File: plain/order.py"}), {})
        self.assertTrue(self.event("PreToolUse", tool_name="apply_patch",
                                    tool_input={"command": "*** Update File: plain/other.py"}))
        self.assertFalse((self.repo / ".git/app-develop/project.json").exists())
        self.assertFalse((self.repo / ".git/hooks/pre-commit").exists())
        self.assertFalse((self.repo / "PROJECT-CONFIG.md").exists())

    def test_common_commit_validates_the_actual_diff_without_personal_project_checks(self):
        self.plain_repo()
        self.cli("start", self.plan, "order.py")
        self.source.write_text("first")
        self.git("add", "order.py")
        self.inspect()
        self.source.write_text("second")
        self.git("add", "order.py")
        self.cli("commit", self.plan, ok=False)
        title = self.inspect()
        self.cli("commit", self.plan)
        self.assertEqual(self.git("log", "-1", "--format=%s"), title)
        self.assertEqual(self.git("show", "HEAD:order.py"), "second")
        self.assertTrue(self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)}))
        self.git("commit", "--allow-empty", "-qm", "manual")
        self.assertEqual(self.git("log", "-1", "--format=%s"), "manual")

    def test_common_gate_works_in_linked_worktrees_and_preserves_unrelated_staging(self):
        self.plain_repo()
        self.git("commit", "--allow-empty", "-qm", "initial")
        worktree = self.root / "linked"
        self.git("worktree", "add", "-q", "-b", "other", str(worktree))
        self.repo = worktree
        self.cli("start", self.plan, "order.py")
        self.assertEqual(self.event("PreToolUse", tool_name="Write",
                                   tool_input={"file_path": str(worktree / "order.py")}), {})
        self.assertTrue(self.event("PreToolUse", tool_name="Write",
                                  tool_input={"file_path": str(self.source)}))
        (worktree / "order.py").write_text("order")
        (worktree / "unrelated").write_text("not mine")
        self.git("add", ".")
        self.inspect()
        self.cli("commit", self.plan)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "unrelated")
        self.assertEqual(self.git("show", "--pretty=", "--name-only", "HEAD"), "order.py")

    def test_common_gate_keeps_staged_hunks_and_repository_hooks(self):
        self.plain_repo()
        hook = self.repo / ".git/hooks/commit-msg"
        hook.write_text("#!/bin/sh\nexit 9\n")
        hook.chmod(0o755)
        self.cli("start", self.plan, "order.py")
        self.source.write_text("approved")
        self.git("add", "order.py")
        self.source.write_text("other session")
        self.inspect()
        self.cli("commit", self.plan, ok=False)
        self.assertEqual(hook.read_text(), "#!/bin/sh\nexit 9\n")
        hook.write_text("#!/bin/sh\nexit 0\n")
        self.cli("commit", self.plan)
        self.assertEqual(self.git("show", "HEAD:order.py"), "approved")
        self.assertEqual(self.source.read_text(), "other session")

    def test_common_gate_rechecks_the_index_if_a_local_hook_changes_it(self):
        self.plain_repo()
        self.cli("start", self.plan, "order.py")
        self.source.write_text("approved")
        self.git("add", "order.py")
        self.inspect()
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nprintf changed > order.py\ngit add -- order.py\n")
        hook.chmod(0o755)
        self.assertIn("inspect", self.cli("commit", self.plan, ok=False))
        self.git("rev-parse", "--verify", "HEAD", ok=False)

    def test_common_gate_leaves_other_staged_files_and_partial_changes_untouched(self):
        self.plain_repo()
        self.cli("start", self.plan, "order.py")
        self.source.write_text("approved")
        (self.repo / "other.py").write_text("other task")
        self.git("add", ".")
        self.source.write_text("another edit")
        self.inspect()
        self.cli("commit", self.plan, ok=False)
        self.assertEqual(self.git("show", ":order.py"), "approved")
        self.assertEqual(self.git("show", ":other.py"), "other task")
        self.assertEqual(self.source.read_text(), "another edit")

    def test_commit_command_retains_installed_project_hooks_and_finish(self):
        title = self.stage("버그")
        self.cli("commit", self.plan)
        self.assertEqual(self.git("log", "-1", "--format=%s"), title)
        self.assertIn("최종 판정", self.cli("finish", self.plan, ok=False))

    def test_unrelated_notes_do_not_need_a_code_task_in_an_ordinary_repo(self):
        self.plain_repo()
        result = self.event("PreToolUse", tool_name="Write", tool_input={"file_path": str(self.repo / "notes.md")})
        self.assertEqual(result, {})

    def test_common_registration_on_another_branch_at_the_same_commit_is_independent(self):
        self.plain_repo()
        self.git("commit", "--allow-empty", "-qm", "initial")
        self.cli("start", self.plan, "order.py")
        self.git("switch", "-qc", "next")
        second = self.root / "other.md"
        second.write_text(self.plan.read_text().replace("기능", "리팩터링"))
        self.cli("start", second, "order.py")
        self.assertEqual(self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)}), {})

    def test_common_gate_rejects_mixed_kinds_even_before_the_first_commit(self):
        self.plain_repo()
        original = self.plan.read_text()
        self.plan.write_text(original.replace("기능", "기능과 버그"))
        self.cli("start", self.plan, "order.py", ok=False)
        self.plan.write_text(original)
        self.cli("start", self.plan, "order.py")
        self.plan.write_text(original.replace("기능", "리팩터링"))
        self.cli("start", self.plan, "order.py", ok=False)
        self.assertTrue(self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)}))

    def diverged_repo(self):
        """원격 기본 브랜치 main과 작업 브랜치 topic이 order.py를 서로 다르게 바꾼 일반 저장소. 작업 브랜치에 선다."""
        self.plain_repo()
        self.source.write_text("base")
        self.git("add", "order.py")
        self.git("commit", "-qm", "base")
        self.git("init", "--bare", "-q", str(self.root / "plain-remote"))
        self.git("remote", "add", "origin", str(self.root / "plain-remote"))
        self.git("switch", "-qc", "main")
        self.source.write_text("main")
        self.git("commit", "-qam", "main")
        self.git("push", "-q", "origin", "main")
        self.git("remote", "set-head", "origin", "main")
        self.git("switch", "-q", "topic")
        self.source.write_text("topic")
        self.git("commit", "-qam", "topic")
        return self.git("rev-parse", "HEAD")

    def other_branch(self):
        """원격 기본 브랜치에 없는 커밋으로 order.py를 바꾼 브랜치 other를 만들고 작업 브랜치로 돌아온다."""
        self.git("switch", "-qc", "other", "HEAD~1")
        self.source.write_text("other")
        self.git("commit", "-qam", "other")
        self.git("switch", "-q", "topic")

    def resolve_merge(self, branch):
        self.git("merge", branch, ok=False)
        self.source.write_text("resolved")
        self.git("add", "order.py")

    def test_merge_commit_finishes_a_resolved_merge_of_the_remote_default_branch(self):
        topic = self.diverged_repo()
        self.resolve_merge("origin/main")

        self.cli("merge-commit")

        self.assertEqual(self.git("rev-list", "--parents", "-1", "HEAD").split()[1:],
                         [topic, self.git("rev-parse", "origin/main")])
        self.assertEqual(self.git("show", "HEAD:order.py"), "resolved")

    def test_merge_commit_rejects_a_merge_of_a_branch_outside_the_remote_default_branch(self):
        topic = self.diverged_repo()
        self.other_branch()
        self.resolve_merge("other")

        result = self.cli("merge-commit", ok=False)

        self.assertIn("origin/main", result)
        self.assertEqual(self.git("rev-parse", "HEAD"), topic)

    def test_merge_commit_rejects_unresolved_conflicts(self):
        topic = self.diverged_repo()
        self.git("merge", "origin/main", ok=False)

        result = self.cli("merge-commit", ok=False)

        self.assertIn("order.py", result)
        self.assertEqual(self.git("rev-parse", "HEAD"), topic)

    def test_merge_commit_needs_a_merge_in_progress(self):
        topic = self.diverged_repo()
        (self.repo / "other.py").write_text("other task")
        self.git("add", "other.py")

        self.assertIn("진행 중인 머지", self.cli("merge-commit", ok=False))
        self.assertEqual(self.git("rev-parse", "HEAD"), topic)

    def test_merge_commit_rejects_staged_files_the_merged_branch_did_not_change(self):
        topic = self.diverged_repo()
        self.resolve_merge("origin/main")
        (self.repo / "other.py").write_text("other task")
        self.git("add", "other.py")

        result = self.cli("merge-commit", ok=False)

        self.assertIn("other.py", result)
        self.assertEqual(self.git("rev-parse", "HEAD"), topic)

    def test_merge_commit_needs_the_recorded_remote_default_branch(self):
        topic = self.diverged_repo()
        self.git("remote", "set-head", "origin", "--delete")
        self.resolve_merge("origin/main")

        self.assertIn("set-head", self.cli("merge-commit", ok=False))
        self.assertEqual(self.git("rev-parse", "HEAD"), topic)

    def test_reviewed_commit_does_not_finish_a_merge(self):
        topic = self.diverged_repo()
        self.other_branch()
        self.cli("start", self.plan, "order.py")
        self.resolve_merge("other")
        self.inspect()

        self.assertIn("merge-commit", self.cli("commit", self.plan, ok=False))
        self.assertEqual(self.git("rev-parse", "HEAD"), topic)

    def test_uninstalled_personal_project_requires_project_wide_evidence(self):
        self.plain_repo()
        (self.repo / "PROJECT-CONFIG.md").write_text("# 개인 프로젝트\n")
        self.assertIn("설계 점검", self.cli("start", self.plan, "order.py", ok=False))
        self.plan.write_text(self.plan.read_text() + "\n## 설계 점검\n- 전체 탐색: 주문 목록과 상세 화면 확인\n"
                             "- 시스템 설계: 조회는 주문 화면에서 한다.\n- 데이터 수명: 계정별 주문만 읽는다.\n")
        self.assertIn("구조 결정", self.cli("start", self.plan, "order.py", ok=False))
        self.plan.write_text(self.plan.read_text() + UNCHANGED)
        self.cli("start", self.plan, "order.py")
        self.source.write_text("order")
        self.git("add", "order.py")
        self.inspect()
        self.assertIn("전체 검토", self.cli("commit", self.plan, ok=False))
        self.review.write_text(self.review.read_text() + "\n## 전체 검토\n- 전체 검토: 결제 경로에도 영향이 없다.\n"
                               "- 시스템 검증: 주문 상세만 표시했다.\n- 데이터 검증: 계정 전환 뒤 이전 주문이 없다.\n"
                               "- 리팩터링 판정: 유지 중복 확인이 없다.\n")
        self.cli("commit", self.plan)

    def test_common_prompt_respects_non_project_and_personal_boundaries(self):
        self.plain_repo()
        def prompt():
            data = json.dumps(dict(cwd=str(self.repo), hook_event_name="UserPromptSubmit", prompt="private_data"))
            return json.loads(self.cli("assistant", data=data))["hookSpecificOutput"]["additionalContext"]
        message = prompt()
        self.assertIn("리팩터링", message)
        self.assertNotIn("전체 점검", message)
        self.assertNotIn("private_data", message)
        (self.repo / "PROJECT-CONFIG.md").write_text("# example")
        self.assertIn("전체 점검", prompt())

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
        message = self.git("push", "origin", "main", ok=False)
        self.assertIn("완료 범위", message)
        self.assertIn("묻지 않고 push하게 한 저장소면 사용자에게 묻지 말고", message)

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

    def test_repeated_prompts_keep_edit_checks_and_rearm_after_compaction(self):
        transcript = self.root / "history.jsonl"
        transcript.write_text("{}\n")
        self.env["TMPDIR"] = str(self.root)

        def prompt(session="one"):
            return self.event("UserPromptSubmit", session, prompt="example", transcript_path=str(transcript))

        self.assertIn("hookSpecificOutput", prompt())
        self.assertEqual(prompt(), {})
        self.assertIn("hookSpecificOutput", prompt("two"))
        with transcript.open("a") as out:
            out.write('{"type":"user","content":"compact_boundary"}\n{"type":"system","subtype":"compact_')
        self.assertEqual(prompt(), {})
        self.assertIn("hookSpecificOutput", prompt("partial"))
        with transcript.open("a") as out:
            out.write('boundary"}\n')
        self.assertIn("hookSpecificOutput", prompt("partial"))
        self.assertEqual(prompt("partial"), {})
        self.assertIn("hookSpecificOutput", prompt())
        self.assertEqual(prompt(), {})
        self.assertIn("permissionDecision", self.event("PreToolUse", tool_name="Edit",
                                                      tool_input={"file_path": str(self.source)})["hookSpecificOutput"])
        transcript.write_text("{}\n")
        self.assertIn("hookSpecificOutput", prompt())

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

    def commit_config(self, text, ok=True):
        """작업 분리 검사를 거친 문서 계획으로 PROJECT-CONFIG.md를 커밋한다."""
        plan = self.root / "config/plan.md"
        plan.parent.mkdir(exist_ok=True)
        plan.write_text(BRIEF.replace("작업 종류: 기능", "작업 종류: 문서"))
        self.cli("start", plan, "PROJECT-CONFIG.md")
        (self.repo / "PROJECT-CONFIG.md").write_text(text)
        self.git("add", "PROJECT-CONFIG.md")
        heading = next(line for line in self.cli("inspect", plan).splitlines() if line.startswith("## 커밋 점검 "))
        self.append(plan, f"\n{heading}\n- 커밋 제목: [문서] 프로젝트 설정을 바꾼다\n- 문서 범위: 설정 파일만 바꿨다.\n")
        return self.git("commit", "-qm", "[문서] 프로젝트 설정을 바꾼다", ok=ok)

    def enable(self, config=CONFIG):
        self.separate()
        self.commit_config(config)

    def situations(self, **values):
        """gate.py situations 목록을 채운 상황 점검 절. 값이 None인 상황은 뺀다."""
        names = [line[2:].partition(":")[0] for line in self.cli("situations").splitlines() if line.startswith("- ")]
        answers = {name: f"영향 없음. {name}에 닿는 코드가 없다." for name in names}
        answers[names[0]] = DECIDED
        answers.update(values)
        return "\n## 상황 점검\n\n" + "".join(f"- {name}: {value}\n" for name, value in answers.items() if value is not None)

    def record(self, plan):
        name = hashlib.sha256(str(plan).encode()).hexdigest() + ".json"
        return json.loads((self.repo / ".git/app-develop/tasks" / name).read_text())

    def commit_files(self, plan, files, kind="기능"):
        """files(경로: 내용)를 kind 작업의 한 커밋으로 등록하고 커밋한다."""
        self.cli("start", plan, *files)
        for path, content in files.items():
            (self.repo / path).write_text(content)
        self.git("add", *files)
        heading = next(line for line in self.cli("inspect", plan).splitlines() if line.startswith("## 커밋 점검 "))
        field = {"기능": "합의한 변경", "버그": "재현과 수정", "문서": "문서 범위", "도구": "도구 변경", "성능": "측정 차이"}[kind]
        self.append(plan, f"\n{heading}\n- 커밋 제목: [{kind}] 주문 금액을 보인다\n- {field}: 주문 금액을 보였다.\n")
        self.git("commit", "-qm", f"[{kind}] 주문 금액을 보인다")
        return self.git("rev-parse", "HEAD")

    def test_enabled_feature_plan_registers_only_with_situations(self):
        self.enable()
        self.assertIn("gate.py situations", self.cli("start", self.plan, "order", ok=False))
        self.plan.write_text(self.plan.read_text() + self.situations())
        self.assertIn("새 계획 규칙 적용. 상황 점검 12개, 마감 때 판정할 핵심 기능: 주문 표시",
                      self.cli("start", self.plan, "order"))

    def test_situations_name_every_missing_or_unknown_line(self):
        self.enable(CONFIG + NOTICE)
        base = self.plan.read_text()
        for name, value in (("비용", None), ("알림 순서", None), ("알림 정렬", "영향 없음. 알림을 바꾸지 않는다.")):
            with self.subTest(name=name):
                self.plan.write_text(base + self.situations(**{name: value}))
                error = self.cli("start", self.plan, "order", ok=False)
                self.assertIn(name, error)
                self.assertIn("gate.py situations", error)
        self.plan.write_text(base + self.situations())
        self.cli("start", self.plan, "order")

    def test_situation_values_need_a_reason_or_a_decided_check(self):
        self.enable()
        base = self.plan.read_text()
        copied = "영향 없음. 보이는 글에 닿는 코드가 없다."
        form = "시험 이름은 파일에 그대로 있는 이름 하나를"
        for error, values in (("상황 '비용'의 값은", {"비용": "영향 없음."}),
                              ("상황 '비용'의 값은", {"비용": "정함. 비용이 늘지 않는다."}),
                              ("상황 '비용'의 값은", {"비용": "영향 없음. 비용이 그대로다. 확인 시험 order_test::costs"}),
                              ("하나 이상", {"주된 흐름": "영향 없음. 주문 화면을 바꾸지 않는다."}),
                              ("따로 적으세요", {"비용": copied}),
                              (form, {"주된 흐름": "정함. 금액이 보인다. 확인 시험 /tmp/order_test::shows_order"}),
                              (form, {"주된 흐름": "정함. 금액이 보인다. 확인 시험 app/../order_test::shows_order"}),
                              (form, {"주된 흐름": "정함. 금액이 보인다. 확인 시험 order_test"})):
            with self.subTest(values=values):
                self.plan.write_text(base + self.situations(**values))
                self.assertIn(error, self.cli("start", self.plan, "order", ok=False))
        self.plan.write_text(base + self.situations(**{"주된 흐름": DECIDED + " 확인 시험 order_test::hides_other"}))
        self.cli("start", self.plan, "order")

    def test_device_confirmation_needs_a_device_check_in_the_brief(self):
        self.enable()
        value = DECIDED + " 확인 실기기 홈 버튼을 누르고 3초 뒤 돌아온다"
        self.plan.write_text(self.plan.read_text() + self.situations(**{"주된 흐름": value}))
        self.assertIn("실기기 확인을 필요로", self.cli("start", self.plan, "order", ok=False))
        self.plan.write_text(self.plan.read_text().replace("실기기 확인: 해당 없음", "실기기 확인: 필요"))
        self.cli("start", self.plan, "order")

    def test_record_keys_follow_the_kind(self):
        self.enable()
        (self.root / "perf-compare.md").write_text("수정 전 주문 화면 120ms")
        for kind in ("기능", "버그", "성능", "리팩터링", "문서", "도구"):
            with self.subTest(kind=kind):
                self.separate(kind)
                if kind in ("기능", "버그"):
                    self.plan.write_text(self.plan.read_text() + self.situations())
                output = self.cli("start", self.plan, "order")
                record = self.record(self.plan)
                self.assertEqual(record.get("core"), None if kind in ("문서", "도구") else ["주문 표시"])
                self.assertEqual("새 계획 규칙" in output, kind not in ("문서", "도구"))
                self.assertEqual("situations" in record, kind in ("기능", "버그"))
                self.cli("release", self.plan)

    def test_changed_situation_blocks_edits_until_registered_again(self):
        self.enable()
        self.plan.write_text(self.plan.read_text() + self.situations())
        self.cli("start", self.plan, "order")
        self.plan.write_text(self.plan.read_text().replace("비용에 닿는 코드가 없다", "비용이 늘지 않는다"))
        edit = dict(tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.assertEqual(self.event("PreToolUse", **edit)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.cli("start", self.plan, "order")
        self.assertEqual(self.event("PreToolUse", **edit), {})

    def test_finish_needs_each_decided_test_in_the_last_commit(self):
        self.enable()
        self.plan.write_text(self.plan.read_text().replace("실기기 확인: 해당 없음", "실기기 확인: 필요"))
        base = self.plan.read_text()
        self.plan.write_text(base + self.situations(**{"주된 흐름": DECIDED + "."}))
        self.commit_files(self.plan, {"order": "first"})
        self.assertIn("order_test::shows_order", self.cli("finish", self.plan, ok=False))
        for content in ("def other(): pass\n", "def shows_order_total(): pass\n"):
            with self.subTest(content=content):
                self.commit_files(self.plan, {"order_test": content})
                self.assertIn("order_test::shows_order", self.cli("finish", self.plan, ok=False))
        tip = self.commit_files(self.plan, {"order_test": "def shows_order(): pass\n"})
        log = self.review.read_text()
        self.close(self.plan, tip, "통과")
        self.core_verdict(self.plan)
        verdict = self.review.read_text()[len(log):]
        self.cli("finish", self.plan)
        self.plan.write_text(self.plan.read_text().replace("비용에 닿는 코드가 없다", "비용이 늘지 않는다"))
        self.assertIn("시험을 계획에 맞춰", self.cli("finish", self.plan, ok=False))
        for test, content in (("tools::check-change", "second"), ("order_test::shows_order", "third")):
            with self.subTest(test=test):
                value = f"정함. 주문을 열면 금액이 보인다. 확인 시험 {test} 확인 실기기 홈 버튼을 누르고 돌아온다"
                self.plan.write_text(base + self.situations(**{"주된 흐름": value}))
                tip = self.commit_files(self.plan, {"order": content})
                log = self.review.read_text().replace(verdict, "")
                self.review.write_text(log)
                self.close(self.plan, tip, "통과")
                self.core_verdict(self.plan)
                verdict = self.review.read_text()[len(log):]
                output = self.cli("finish", self.plan, ok=test != "tools::check-change")
                if test == "tools::check-change":
                    self.assertIn("tools::check-change이", output)
                    self.assertIn("커밋에 없습니다", output)

    def test_plans_started_before_enabling_keep_the_old_rules(self):
        self.separate()
        plans = {}
        for name in ("waiting", "released", "fresh"):
            plans[name] = self.root / name / "plan.md"
            plans[name].parent.mkdir()
            plans[name].write_text(self.plan.read_text())
        self.commit_task(self.plan, "first")
        self.cli("start", plans["waiting"], "other")
        self.cli("start", plans["released"], "spare")
        self.cli("release", plans["released"])
        (self.repo / "PROJECT-CONFIG.md").write_text(CONFIG)
        self.assertNotIn("새 계획 규칙", self.cli("start", plans["fresh"], "fresh"))
        self.assertNotIn("core", self.record(plans["fresh"]))
        self.cli("release", plans["fresh"])
        self.commit_config(CONFIG)
        for plan, path in ((self.plan, "order"), (plans["waiting"], "other")):
            with self.subTest(plan=plan):
                self.assertNotIn("새 계획 규칙", self.cli("start", plan, path))
                self.assertFalse({"core", "situations"}.intersection(self.record(plan)))
        for name, path in (("released", "spare"), ("fresh", "fresh")):
            with self.subTest(plan=name):
                self.assertIn("gate.py situations", self.cli("start", plans[name], path, ok=False))
        self.close(self.plan, self.commit_task(self.plan, "second"))
        self.cli("finish", self.plan)

    def test_situation_names_stay_fixed_for_a_registered_plan(self):
        self.enable(CONFIG + NOTICE)
        self.plan.write_text(self.plan.read_text() + self.situations())
        self.commit_files(self.plan, {"order": "first", "order_test": "def shows_order(): pass\n"})
        self.cli("start", self.plan, "order")
        cancel = "- 결제 취소: 결제를 취소했을 때 남는 것\n"
        self.commit_config(CONFIG + NOTICE + cancel)
        self.commit_config(CONFIG + NOTICE.replace("알림 순서", "알림 정렬") + cancel)
        self.assertEqual(self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)}), {})
        self.close(self.plan, self.commit_files(self.plan, {"order": "second"}))
        self.core_verdict(self.plan)
        self.cli("finish", self.plan)
        later = self.root / "later/plan.md"
        later.parent.mkdir()
        later.write_text(self.plan.read_text())
        error = self.cli("start", later, "later", ok=False)
        self.assertIn("알림 정렬", error)
        self.assertIn("결제 취소", error)

    def test_situations_command_lists_common_then_project_questions(self):
        self.enable(CONFIG + "\n## 계획 때 답할 상황\n\n- 환경 차이: 큰 글자 설정에서 보이는 모습\n"
                    "- 알림 순서: 알림이 여러 개 올 때 보이는 순서\n")
        lines = self.cli("situations").splitlines()
        self.assertEqual(lines[:2], ["## 상황 점검", ""])
        names = [line[2:].partition(":")[0] for line in lines[2:-1]]
        self.assertEqual((len(names), names.index("환경 차이"), names[-1]), (13, 6, "알림 순서"))
        self.assertIn("- 환경 차이: <큰 글자 설정에서 보이는 모습>", lines)
        self.assertEqual(lines[-1], "마감 때 판정할 핵심 기능: 주문 표시")

    def test_situations_command_keeps_the_core_names_out_of_the_list_to_paste(self):
        self.enable(CONFIG)
        core = "마감 때 판정할 핵심 기능: 주문 표시\n"
        command = [sys.executable, "-I", "-B", str(GATE), "situations"]
        apart = subprocess.run(command, cwd=self.repo, env=self.env, capture_output=True, text=True, check=True)
        self.assertNotIn("핵심 기능", apart.stdout)
        self.assertEqual(apart.stderr, core)
        together = subprocess.run(command, cwd=self.repo, env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, check=True)
        self.assertEqual(together.stdout, apart.stdout + core)

    def test_disabled_repositories_register_without_situations(self):
        def registers_as_before(name, path):
            plan = self.root / name / "plan.md"
            plan.parent.mkdir()
            plan.write_text(self.plan.read_text())
            self.assertNotIn("새 계획 규칙", self.cli("start", plan, path))
            self.assertFalse({"core", "situations"}.intersection(self.record(plan)))
            lines = self.cli("situations").splitlines()
            self.assertEqual((len(lines), lines[-1]), (15, "마감 때 판정할 핵심 기능: 없음"))
        (self.repo / "PROJECT-CONFIG.md").write_text(CONFIG + NOTICE)
        self.git("add", "PROJECT-CONFIG.md")
        self.git("-c", "core.hooksPath=unused", "commit", "-qm", "test setup")
        registers_as_before("installed", "order")
        self.separate()
        self.commit_config("# 예시\n" + NOTICE)
        registers_as_before("no-section", "first")
        self.commit_config("# 예시\n\n## 핵심 기능\n\n기준은 아직 없다.\n" + NOTICE)
        registers_as_before("no-lines", "second")
        self.plain_repo()
        (self.repo / "PROJECT-CONFIG.md").write_text(CONFIG + NOTICE)
        self.git("add", "PROJECT-CONFIG.md")
        self.git("commit", "-qm", "setup")
        self.plan.write_text(self.plan.read_text() + "\n## 설계 점검\n- 전체 탐색: 주문 목록과 상세 화면 확인\n"
                             "- 시스템 설계: 조회는 주문 화면에서 한다.\n- 데이터 수명: 계정별 주문만 읽는다.\n" + UNCHANGED)
        registers_as_before("plain-plan", "order.py")

    def test_duplicate_core_feature_names_are_rejected_with_the_config_file(self):
        self.separate()
        duplicate = "PROJECT-CONFIG.md의 '## 핵심 기능'에 '주문 표시' 줄을 하나만"
        self.assertIn(duplicate, self.commit_config(CONFIG + "- 주문 표시: 다른 기준\n", ok=False))
        self.git("-c", "core.hooksPath=unused", "commit", "-qm", "test setup")
        self.assertIn(duplicate, self.cli("start", self.plan, "order", ok=False))

    def test_handover_finds_the_parents_recorded_tests_in_the_childs_last_commit(self):
        self.enable()
        parent = self.plan
        child = self.root / "child/plan.md"
        child.parent.mkdir()
        child.write_text(parent.read_text() + self.situations(
            **{"주된 흐름": "정함. 수량이 보인다(요청 원문). 확인 시험 child_test::shows_count"}))
        parent.write_text(parent.read_text() + self.situations())
        last = self.commit_files(parent, {"order": "parent", "order_test": "def shows_order(): pass\n"})
        parent.write_text(parent.read_text().replace("마지막 주문의 금액", "마지막 주문의 수량")
                          .replace("비용에 닿는 코드가 없다", "비용이 늘지 않는다"))
        self.hand_over(parent, child, last)
        child_log = child.with_name("review-log.md")
        for order_test in ("def shows_count(): pass\n", "def shows_order(): pass\n"):
            with self.subTest(order_test=order_test):
                child_test = order_test + "def shows_count(): pass\n"
                tip = self.commit_files(child, {"order_test": order_test, "child_test": child_test})
                log = child_log.read_text()
                self.close(child, tip)
                self.core_verdict(child)
                kept = "shows_order" in order_test
                self.assertEqual("order_test::shows_order" in self.cli("finish", parent, ok=kept), not kept)
                child_log.write_text(log)

    def git_calls(self, *args, only="", data=None):
        """gate.py 명령 하나가 부른 git 가운데 인자에 only가 든 횟수. data는 표준 입력이다. 명령은 성공해야 한다."""
        shim = self.root / "shim"
        shim.mkdir(exist_ok=True)
        calls = self.root / "calls"
        calls.write_text("")
        (shim / "git").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {shlex.quote(str(calls))}\n"
                                  f"exec {shlex.quote(shutil.which('git'))} \"$@\"\n")
        (shim / "git").chmod(0o755)
        env = {**self.env, "PATH": f"{shim}:{self.env['PATH']}"}
        result = subprocess.run([sys.executable, "-I", "-B", GATE, *args], input=data, cwd=self.repo, env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return sum(only in line for line in calls.read_text().splitlines())

    def reclose(self, plan, head, device="해당 없음"):
        """최종 판정을 head로 다시 적고 다른 절의 대상 커밋도 head로 옮긴다."""
        log = plan.with_name("review-log.md")
        text = re.sub(r"\n## 최종 판정\n(?:- .*\n)*", "", log.read_text())
        log.write_text(re.sub(r"^- 대상 커밋: \S+$", f"- 대상 커밋: {head}", text, flags=re.M))
        self.close(plan, head, device)

    def other_plan(self):
        other = self.root / "other/plan.md"
        other.parent.mkdir()
        other.write_text(self.plan.read_text())
        return other

    def test_finish_calls_git_the_same_number_of_times_however_many_commits_follow(self):
        self.separate()
        other = self.other_plan()
        self.close(self.plan, self.commit_task(self.plan, "first"))
        for step in range(3):
            self.commit_task(other, f"other {step}", path="other")
        after_three = self.git_calls("finish", self.plan)
        for step in range(3, 12):
            self.commit_task(other, f"other {step}", path="other")
        self.assertEqual(self.git_calls("finish", self.plan), after_three)

    def test_finish_checks_later_history_only_while_the_plan_is_not_at_head(self):
        self.separate()
        other = self.other_plan()
        self.close(self.plan, self.commit_task(self.plan, "first"))
        self.git("-c", "core.hooksPath=unused", "commit", "--allow-empty", "-qm", "external")
        external = self.git("rev-parse", "HEAD")
        self.assertIn("검증 기록이 없는 커밋이 포함됐습니다. " + external[:12], self.cli("finish", self.plan, ok=False))
        self.reclose(self.plan, self.commit_task(self.plan, "after external"))
        self.cli("finish", self.plan)
        merge = self.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-p", self.base, "-m", "merge")
        self.git("update-ref", "refs/heads/main", merge)
        self.assertIn("검증하지 않은 이력이나 병합 커밋이 포함됐습니다", self.cli("finish", self.plan, ok=False))
        self.reclose(self.plan, self.commit_task(self.plan, "after merge"))
        self.cli("finish", self.plan)
        self.commit_task(other, "retitled", path="other")
        self.git("-c", "core.hooksPath=unused", "commit", "--amend", "-qm", "[기능] 다른 제목")
        self.assertIn("확인한 커밋 제목과 다릅니다", self.cli("finish", self.plan, ok=False))
        self.reclose(self.plan, self.commit_task(self.plan, "after retitle"))
        self.cli("finish", self.plan)

    def test_renaming_a_file_with_spaces_still_needs_a_recheck(self):
        self.separate()
        other = self.other_plan()
        self.close(self.plan, self.commit_task(self.plan, "first", path="my order"))
        self.commit_task(other, "notes", path="my notes")
        self.cli("finish", self.plan)
        self.cli("start", other, "my order", "my order 2")
        self.git("mv", "my order", "my order 2")
        heading = next(line for line in self.cli("inspect", other).splitlines() if line.startswith("## 커밋 점검 "))
        self.append(other, f"\n{heading}\n- 커밋 제목: [기능] 주문 파일 이름을 바꾼다\n- 합의한 변경: 이름만 바꿨다.\n")
        self.git("commit", "-qm", "[기능] 주문 파일 이름을 바꾼다")
        self.assertIn("같은 파일", self.cli("finish", self.plan, ok=False))

    def device_bug(self, plan):
        """실기기 확인이 필요한 버그 계획을 plan에 쓴다."""
        plan.parent.mkdir(exist_ok=True)
        self.separate("버그")
        plan.write_text(self.plan.read_text().replace("실기기 확인: 해당 없음", "실기기 확인: 필요"))
        plan.with_name("bug-verify.md").write_text("수정 전 다른 계정의 주문이 잠깐 보였다는 제보가 있다.")
        plan.with_name("before.log").write_text(FAIL_LOG)

    def close_by_tests(self, plan, head, **values):
        """시험 근거로 최종 판정을 적는다. 값이 None인 항목은 뺀다."""
        fields = {"대상 커밋": head, "재현 시도": "이전 판 폰에서 계정 전환을 10회 했지만 증상이 나오지 않았다.",
                  "수정 전 실패 시험": "order_test::rejects_other_account",
                  "실패 출력": "before.log",
                  "실기기 회귀 확인": "수정 판 폰에서 주문 목록과 결제 화면이 그대로인 것을 봤다."}
        fields.update(values)
        self.close(plan, head, "시험 근거")
        self.append(plan, "\n## 시험 근거 마감\n" + "".join(f"- {k}: {v}\n" for k, v in fields.items() if v is not None))

    def core_verdict(self, plan, **values):
        """최종 판정의 대상 커밋에 묶은 핵심 기능 판정 절을 더한다. 값이 None인 줄은 뺀다."""
        target = re.findall(r"^- 대상 커밋: (\S+)$", plan.with_name("review-log.md").read_text(), re.M)[-1]
        lines = {"대상 커밋": target, "주문 표시": "그대로. 계정 전환 뒤 주문 금액 10건이 전후 같다.", "남긴 대가": "없음"}
        lines.update(values)
        self.append(plan, "\n## 핵심 기능 판정\n" + "".join(f"- {k}: {v}\n" for k, v in lines.items() if v is not None))

    def test_a_device_bug_can_close_on_test_evidence_in_a_disabled_project(self):
        self.device_bug(self.plan)
        self.commit_config("# 예시\n")
        tip = self.commit_files(self.plan, {"order": "fixed", "order_test": REGRESSION}, "버그")
        self.close_by_tests(self.plan, tip)
        self.assertIn(tip[:12], self.cli("finish", self.plan))

    def test_test_evidence_needs_every_item_to_hold(self):
        self.device_bug(self.plan)
        self.commit_files(self.plan, {"order_test": REGRESSION}, "버그")
        tip = self.commit_files(self.plan, {"order": "fixed"}, "버그")
        (self.root / "pass.log").write_text("python3 -m unittest order_test\nok: shows_order\nexit 1\n")
        log = self.review.read_text()
        same = "이전 판 폰에서 계정 전환을 10회 했지만 증상이 나오지 않았다."
        form = "'저장소 안 상대 경로::시험 이름'"
        for error, values in (("'대상 커밋' 항목", {"대상 커밋": None}), ("'재현 시도' 항목", {"재현 시도": None}),
                              ("'수정 전 실패 시험' 항목", {"수정 전 실패 시험": None}),
                              ("'실패 출력' 항목", {"실패 출력": None}), ("'실기기 회귀 확인' 항목", {"실기기 회귀 확인": None}),
                              ("근거를 따로", {"실기기 회귀 확인": same}), (form, {"수정 전 실패 시험": "order_test"}),
                              ("커밋에 없습니다", {"수정 전 실패 시험": "order_test::missing_case"}),
                              ("바꾼 파일이 아닙니다", {"수정 전 실패 시험": "tools/check-change.py::argv"}),
                              (form, {"수정 전 실패 시험": "../example/order_test::rejects_other_account"}),
                              (form, {"수정 전 실패 시험": "./order_test::rejects_other_account"}),
                              (form, {"수정 전 실패 시험": "order_test::`rejects_other_account`"}),
                              (form, {"수정 전 실패 시험": "order_test::Orders::rejects_other_account"}),
                              (form, {"수정 전 실패 시험": "order_test::..."}),
                              ("계획 폴더", {"실패 출력": "missing.log"}),
                              ("계획 폴더", {"실패 출력": str(self.root / "before.log")}),
                              ("계획 폴더", {"실패 출력": "../before.log"}), ("에 시험 이름", {"실패 출력": "pass.log"})):
            with self.subTest(values=values):
                self.review.write_text(log)
                self.close_by_tests(self.plan, tip, **values)
                self.assertIn(error, self.cli("finish", self.plan, ok=False))
        self.review.write_text(log)
        self.close_by_tests(self.plan, tip)
        self.assertIn(tip[:12], self.cli("finish", self.plan))

    def test_only_device_bug_plans_close_on_test_evidence(self):
        for kind, device in (("기능", "필요"), ("버그", "해당 없음")):
            with self.subTest(kind=kind, device=device):
                plan = self.root / f"{kind}-{device}/plan.md"
                self.device_bug(plan)
                plan.write_text(plan.read_text().replace("작업 종류: 버그", "작업 종류: " + kind)
                                .replace("실기기 확인: 필요", "실기기 확인: " + device))
                tip = self.commit_files(plan, {"order": plan.parent.name, "order_test": REGRESSION + plan.parent.name},
                                        kind)
                self.close_by_tests(plan, tip)
                self.assertIn("버그이고 실기기 확인이 필요인 계획만", self.cli("finish", plan, ok=False))

    def test_test_evidence_reads_the_kind_from_the_plan_without_separate_changes(self):
        self.plan.write_text(BRIEF.replace("작업 종류: 기능", "작업 종류: 버그").replace("실기기 확인: 해당 없음", "실기기 확인: 필요"))
        (self.root / "bug-verify.md").write_text("수정 전 다른 계정의 주문이 잠깐 보였다는 제보가 있다.")
        (self.root / "before.log").write_text(FAIL_LOG)
        self.cli("start", self.plan, "order", "order_test")
        self.source.write_text("fixed")
        (self.repo / "order_test").write_text(REGRESSION)
        self.git("add", "order", "order_test")
        self.git("commit", "-qm", "fixed")
        self.review = self.root / "review-log.md"
        self.close_by_tests(self.plan, self.git("rev-parse", "HEAD"))
        self.cli("finish", self.plan)

    def test_enabled_feature_plan_closes_only_when_every_core_feature_held(self):
        self.enable(TWO_CORE)
        self.plan.write_text(self.plan.read_text() + self.situations())
        tip = self.commit_files(self.plan, {"order": "first", "order_test": "def shows_order(): pass\n"})
        self.close(self.plan, tip)
        log = self.review.read_text()
        missing = self.cli("finish", self.plan, ok=False)
        self.assertIn("핵심 기능 '결제 표시'의 판정이 없거나", missing)
        copied = re.search(r"'- 결제 표시: (그대로\. [^']*)'", missing)[1]
        held = "그대로. 결제 금액 10건이 전후 같다."
        form, stub, cost = "의 판정이 없거나", "판정 근거가 자리표시입니다", "남긴 대가에는 없음이나"
        for error, values in (("핵심 기능이 나빠졌으면 마감하지 않고 고치세요", {"결제 표시": "나빠짐. 결제 금액이 늦게 보인다."}),
                              ("'결제 표시'" + form, {"결제 표시": "그대로."}), (stub, {"결제 표시": copied}),
                              (stub, {"결제 표시": "그대로. TODO"}), (stub, {"결제 표시": "나아짐. -"}),
                              (stub, {"결제 표시": "그대로. 미확인"}), (stub, {"결제 표시": "그대로. 미확인."}),
                              ("'주문 표시'" + form, {"결제 표시": held, "주문 표시": "나빠짐. 주문 금액이 늦게 보인다."}),
                              (cost, {"결제 표시": held, "남긴 대가": None}),
                              (cost, {"결제 표시": held, "남긴 대가": "https://example.com/card/123"}),
                              (cost, {"결제 표시": held, "남긴 대가": "CPU avg가 4.1%p 높다"}),
                              (cost, {"결제 표시": held, "남긴 대가": "https:// 1"}),
                              (cost, {"결제 표시": held, "남긴 대가": "0 https://"}),
                              (cost, {"결제 표시": held, "남긴 대가": "https://card 1"}),
                              (cost, {"결제 표시": held, "남긴 대가": "[카드](https://trello.com/c/123)"}),
                              (cost, {"결제 표시": held, "남긴 대가": "[카드](https://trello.com/c/abc/주문2차)"}),
                              (cost, {"결제 표시": held, "남긴 대가": "[카드](https://example.org/(주문)2차)"}),
                              (cost, {"결제 표시": held, "남긴 대가": "[카드](https://example.org/c/12-씨피유-한도-2차)"}),
                              (cost, {"결제 표시": held, "남긴 대가": "[카드](https://example.org/주문\\)2차)"}),
                              ("핵심 기능이 아닌 줄", {"결제 표시": held, "알림 표시": "그대로. 알림이 전후 같다."}),
                              ("근거를 따로", {"결제 표시": "그대로. 계정 전환 뒤 주문 금액 10건이 전후 같다."})):
            with self.subTest(values=values):
                self.review.write_text(log)
                self.core_verdict(self.plan, **values)
                self.assertIn(error, self.cli("finish", self.plan, ok=False))
        for judged, remaining in (("나아짐. 결제 금액이 0.2초 빨리 보인다.", "없음"),
                                  ("나아짐. 결제 금액이 0.2초 빨리 보인다.",
                                   "CPU avg가 통과선보다 4.1%p 높다 https://example.com/card/abc"),
                                  ("그대로. todo 목록 화면은 바꾸지 않는다", "[카드](https://trello.com/c/abc)보다 4%p 높다"),
                                  ("그대로. 결제 화면을 바꾸지 않아 영향 없음", "https://trello.com/c/abc에서4.1%p"),
                                  ("그대로. 결제 금액 10건이 전후 같다", "카드(https://trello.com/c/abc)4%p 높다"),
                                  ("그대로. 결제 금액 10건이 전후 같다", "[카드](https://trello.com/c/abc/주문2차)보다 4%p 높다"),
                                  ("그대로. 결제 금액 10건이 전후 같다", "[카드](https://example.org/(주문)2차)보다 4%p 높다"),
                                  ("그대로. 결제 금액 10건이 전후 같다", "응답 시간[ms](전보다 4 증가). [개선 카드](https://example.org/card)"),
                                  ("그대로. 결제 금액 10건이 전후 같다", "메모리 [RSS](12MiB 늘어남) https://example.org/c/abc"),
                                  ("그대로. 결제 금액 10건이 전후 같다", "메모리 [RSS](12MiB) https://example.org/c/abc"),
                                  ("그대로. 결제 금액 10건이 전후 같다", "지연 [비교](https://example.org/c/abc 대비 4ms 늘어남)")):
            with self.subTest(judged=judged, remaining=remaining):
                self.review.write_text(log)
                self.core_verdict(self.plan, **{"결제 표시": judged, "남긴 대가": remaining})
                self.cli("finish", self.plan)

    def test_documents_tools_and_old_plans_close_without_a_core_verdict(self):
        self.separate()
        self.commit_task(self.plan, "first")
        self.commit_config(CONFIG)
        plans = {}
        for kind in ("문서", "도구"):
            plans[kind] = self.root / kind / "plan.md"
            plans[kind].parent.mkdir()
            plans[kind].write_text(self.plan.read_text().replace("작업 종류: 기능", "작업 종류: " + kind))
            self.commit_files(plans[kind], {kind: kind}, kind)
            self.assertNotIn("core", self.record(plans[kind]))
        tips = {self.root / "config/plan.md": self.git("log", "-1", "--format=%H", "--", "PROJECT-CONFIG.md")}
        for kind, plan in plans.items():
            tips[plan] = self.git("log", "-1", "--format=%H", "--", kind)
        tips[self.plan] = self.commit_task(self.plan, "second")
        for plan, tip in tips.items():
            self.close(plan, tip)
            self.assertIn(tip[:12], self.cli("finish", plan))
        self.approve(self.plan)
        self.git("push", "origin", "main")

    def test_old_device_bug_closing_on_tests_needs_the_current_core_verdict(self):
        self.device_bug(self.plan)
        tip = self.commit_files(self.plan, {"order": "fixed", "order_test": REGRESSION}, "버그")
        self.commit_config(CONFIG)
        self.close_by_tests(self.plan, tip)
        self.assertIn("핵심 기능 '주문 표시'", self.cli("finish", self.plan, ok=False))
        self.core_verdict(self.plan)
        self.assertIn(tip[:12], self.cli("finish", self.plan))

    def test_handover_keeps_the_core_verdict_of_a_new_parent(self):
        self.separate()
        text = self.plan.read_text()
        old_child = self.root / "old-child/plan.md"
        old_child.parent.mkdir()
        old_child.write_text(text)
        self.cli("start", old_child, "child_file")
        self.commit_config(CONFIG)
        new_child = self.root / "new-child/plan.md"
        new_child.parent.mkdir()
        new_child.write_text(text + self.situations())
        parent = self.plan
        parent.write_text(text + self.situations())
        last = self.commit_files(parent, {"order": "parent", "order_test": "def shows_order(): pass\n"})
        parent.write_text(parent.read_text().replace("마지막 주문의 금액", "마지막 주문의 수량"))
        tip = self.commit_files(old_child, {"child_file": "old"})
        self.close(old_child, tip)
        self.hand_over(parent, old_child, last)
        self.assertIn("핵심 기능 판정까지", self.cli("finish", parent, ok=False))
        tip = self.commit_files(new_child, {"child_file": "new"})
        self.close(new_child, tip)
        self.core_verdict(new_child)
        self.review.write_text(self.review.read_text().replace(str(old_child), str(new_child)))
        self.assertIn(last[:12], self.cli("finish", parent))
        self.decide("- 메모 줄", plan=parent)
        self.assertIn(last[:12], self.cli("finish", parent))

    def test_handover_closed_on_test_evidence_reads_the_parents_committed_kind(self):
        for kind in ("버그", "기능"):
            with self.subTest(kind=kind):
                parent = self.root / kind / "plan.md"
                child = parent.parent / "child/plan.md"
                child.parent.mkdir(parents=True)
                self.device_bug(child)
                parent.write_text(self.plan.read_text().replace("작업 종류: 버그", "작업 종류: " + kind))
                parent.with_name("bug-verify.md").write_text("수정 전 다른 계정의 주문이 잠깐 보였다는 제보가 있다.")
                last = self.commit_files(parent, {kind: "parent"}, kind)
                parent.write_text(parent.read_text().replace("마지막 주문의 금액", "마지막 주문의 수량")
                                  .replace("작업 종류: 기능", "작업 종류: 버그"))
                self.hand_over(parent, child, last)
                tip = self.commit_files(child, {kind + "_test": REGRESSION}, "버그")
                self.close_by_tests(child, tip, **{"수정 전 실패 시험": kind + "_test::rejects_other_account"})
                output = self.cli("finish", parent, ok=kind == "버그")
                self.assertIn(last[:12] if kind == "버그" else "버그가 아닌 계획은", output)

    def test_handover_without_separate_changes_reads_the_parents_kind_from_its_text(self):
        child = self.root / "child/plan.md"
        child.parent.mkdir()
        child.write_text(BRIEF.replace("작업 종류: 기능", "작업 종류: 버그").replace("실기기 확인: 해당 없음", "실기기 확인: 필요"))
        child.with_name("bug-verify.md").write_text("수정 전 다른 계정의 주문이 잠깐 보였다는 제보가 있다.")
        child.with_name("before.log").write_text(FAIL_LOG)
        commits = {}
        for plan, path, content in ((self.plan, "order", "parent"), (child, "order_test", REGRESSION)):
            self.cli("start", plan, path)
            (self.repo / path).write_text(content)
            self.git("add", path)
            self.git("commit", "-qm", path)
            commits[plan] = self.git("rev-parse", "HEAD")
        self.close_by_tests(child, commits[child])
        self.hand_over(self.plan, child, commits[self.plan])
        self.assertIn("버그가 아닌 계획은", self.cli("finish", self.plan, ok=False))
        self.plan.write_text(self.plan.read_text().replace("작업 종류: 기능", "작업 종류: 버그"))
        self.assertIn(commits[self.plan][:12], self.cli("finish", self.plan))

    def test_a_two_step_handover_closes_and_pushes(self):
        self.separate()
        a = self.plan
        b = self.root / "child/plan.md"
        c = self.root / "child/grand/plan.md"
        c.parent.mkdir(parents=True)
        b.write_text(a.read_text())
        c.write_text(a.read_text())
        last_a = self.commit_task(a, "parent")
        a.write_text(a.read_text().replace("마지막 주문의 금액", "마지막 주문의 수량"))
        last_b = self.commit_task(b, "child")
        b.write_text(b.read_text().replace("마지막 주문의 금액", "마지막 주문의 개수"))
        tip_c = self.commit_task(c, "grand")
        self.close(c, tip_c)
        self.hand_over(b, c, last_b)
        self.hand_over(a, b, last_a)
        for plan, last in ((c, tip_c), (b, last_b), (a, last_a)):
            self.assertIn(last[:12], self.cli("finish", plan))
        self.approve(c)
        self.git("push", "origin", "main")

    def test_test_evidence_of_the_last_plan_reaches_every_parent_of_a_handover_chain(self):
        for kind in ("기능", "버그"):
            with self.subTest(kind=kind):
                a = self.root / kind / "plan.md"
                b = a.parent / "child/plan.md"
                c = b.parent / "grand/plan.md"
                c.parent.mkdir(parents=True)
                for plan in (a, b, c):
                    self.device_bug(plan)
                a.write_text(a.read_text().replace("작업 종류: 버그", "작업 종류: " + kind))
                last_a = self.commit_files(a, {kind + "_a": "parent"}, kind)
                last_b = self.commit_files(b, {kind + "_b": "child"}, "버그")
                tip_c = self.commit_files(c, {kind + "_c": REGRESSION}, "버그")
                self.close_by_tests(c, tip_c, **{"수정 전 실패 시험": kind + "_c::rejects_other_account"})
                self.close(b, last_b, "통과")
                self.hand_over(b, c, last_b)
                self.hand_over(a, b, last_a)
                self.assertIn(last_b[:12], self.cli("finish", b))
                output = self.cli("finish", a, ok=kind == "버그")
                self.assertIn(last_a[:12] if kind == "버그" else "버그가 아닌 계획은", output)

    def test_failure_output_must_be_a_separate_file_inside_the_plan_folder(self):
        plan = self.root / "bug/plan.md"
        self.device_bug(plan)
        tip = self.commit_files(plan, {"order": "fixed", "order_test": REGRESSION}, "버그")
        review = plan.with_name("review-log.md")
        (self.root / "before.log").write_text(FAIL_LOG)
        (self.root / "outside.log").write_text("FAIL: rejects_other_account\n")
        (plan.parent / "link.log").symlink_to(self.root / "outside.log")
        os.link(review, plan.parent / "hard.log")
        line = "FAIL: rejects_other_account\n"
        (plan.parent / "big.log").write_text(line + "x" * (4 * 1024 * 1024 + 1 - len(line)))
        head, tail = FAIL_LOG.rpartition("exit 1\n")[0], "\nexit 1\n"
        (plan.parent / "limit.log").write_text(head + "x" * (4 * 1024 * 1024 - len(head) - len(tail)) + tail)
        self.assertEqual((plan.parent / "limit.log").stat().st_size, 4 * 1024 * 1024)
        (plan.parent / "sub").mkdir()
        log = review.read_text()
        own, folder = "시험 이름이 늘 적혀 있어", "계획 폴더"
        for error, output in ((own, "review-log.md"), (own, "plan.md"), (own, "hard.log"), (folder, "link.log"),
                              (folder, "../before.log"), (folder, "sub/../before.log"), ("4MiB를 넘습니다", "big.log")):
            with self.subTest(output=output):
                review.write_text(log)
                self.close_by_tests(plan, tip, **{"실패 출력": output})
                self.assertIn(error, self.cli("finish", plan, ok=False))
        self.assertIn("첫 줄의 명령", self.cli("finish", plan, ok=False))
        plan.with_name("bug-verify.md").write_text("수정 전 출력: FAIL: rejects_other_account\n")
        review.write_text(log)
        self.close_by_tests(plan, tip, **{"실패 출력": "bug-verify.md"})
        self.assertIn("끝 줄에 첫 줄 명령의 종료 코드", self.cli("finish", plan, ok=False))
        plan.with_name("run.log").write_text(FAIL_LOG)
        for output in ("run.log", "limit.log"):
            with self.subTest(output=output):
                review.write_text(log)
                self.close_by_tests(plan, tip, **{"실패 출력": output})
                self.assertIn(tip[:12], self.cli("finish", plan))

    def test_situation_values_need_more_than_a_placeholder(self):
        self.enable()
        names = [line[2:].partition(":")[0] for line in self.cli("situations").splitlines() if line.startswith("- ")]
        text = self.plan.read_text()
        for value in ("영향 없음. <근거>", "영향 없음. 미확인", "정함. TODO 확인 시험 order_test::shows_order",
                      "영향 없음. 미확인.", "정함. TODO  확인 시험 order_test::shows_order", "정함. 주문 순서를 바꾼다 확인 시험 TODO"):
            with self.subTest(value=value):
                self.plan.write_text(text + self.situations(**{names[1]: value}))
                self.assertIn("자리표시 없이", self.cli("start", self.plan, "order", ok=False))
        device = text.replace("실기기 확인: 해당 없음", "실기기 확인: 필요")
        self.plan.write_text(device + self.situations(**{names[1]: "정함. 주문 순서 확인 실기기 TODO"}))
        self.assertIn("자리표시 없이", self.cli("start", self.plan, "order", ok=False))
        self.plan.write_text(text + self.situations(**{names[1]: "영향 없음. 화면을 바꾸지 않아 영향 없음"}))
        self.cli("start", self.plan, "order")

    def test_config_cannot_name_a_core_feature_like_a_verdict_line(self):
        self.separate()
        self.plan.write_text(self.plan.read_text() + self.situations())
        for name in ("남긴 대가", "대상 커밋"):
            with self.subTest(name=name):
                config = CONFIG + f"- {name}: 판정 줄과 같은 이름\n"
                self.assertIn("판정 절의 다른 줄 이름", self.commit_config(config, ok=False))
                self.skip_hooks(config)
                output = self.cli("start", self.plan, "order", ok=False)
                self.assertIn("판정 절의 다른 줄 이름", output)
                self.assertIn("문서 계획을 등록해", output)
                self.skip_hooks(CONFIG)

    def test_test_evidence_is_bound_to_the_commit_it_checked(self):
        self.device_bug(self.plan)
        first = self.commit_files(self.plan, {"order": "fixed", "order_test": REGRESSION}, "버그")
        self.close_by_tests(self.plan, first, **{"대상 커밋": self.base})
        self.assertIn("시험 근거 마감의 대상 커밋이", self.cli("finish", self.plan, ok=False))
        self.reclose(self.plan, first, "시험 근거")
        self.assertIn(first[:12], self.cli("finish", self.plan))
        second = self.commit_files(self.plan, {"order": "fixed again"}, "버그")
        self.review.write_text(self.review.read_text().replace(f"## 최종 판정\n- 대상 커밋: {first}",
                                                               f"## 최종 판정\n- 대상 커밋: {second}"))
        self.assertIn("시험 근거 마감의 대상 커밋이", self.cli("finish", self.plan, ok=False))
        self.reclose(self.plan, second, "시험 근거")
        self.assertIn(second[:12], self.cli("finish", self.plan))

    def test_core_verdict_is_bound_to_the_commit_it_checked(self):
        self.enable()
        self.plan.write_text(self.plan.read_text() + self.situations())
        first = self.commit_files(self.plan, {"order": "first", "order_test": "def shows_order(): pass\n"})
        self.close(self.plan, first)
        log = self.review.read_text()
        for target in (None, self.base):
            with self.subTest(target=target):
                self.review.write_text(log)
                self.core_verdict(self.plan, **{"대상 커밋": target})
                self.assertIn("핵심 기능 판정의 대상 커밋이", self.cli("finish", self.plan, ok=False))
        self.review.write_text(log)
        self.core_verdict(self.plan)
        self.assertIn(first[:12], self.cli("finish", self.plan))
        second = self.commit_files(self.plan, {"order": "second"})
        self.review.write_text(self.review.read_text().replace(f"## 최종 판정\n- 대상 커밋: {first}",
                                                               f"## 최종 판정\n- 대상 커밋: {second}"))
        self.assertIn("핵심 기능 판정의 대상 커밋이", self.cli("finish", self.plan, ok=False))
        self.reclose(self.plan, second)
        self.assertIn(second[:12], self.cli("finish", self.plan))

    def test_failing_test_must_come_from_this_plans_commits_after_install(self):
        other = self.root / "other/plan.md"
        self.device_bug(other)
        self.device_bug(self.plan)
        self.commit_files(other, {"other_test": REGRESSION}, "버그")
        tip = self.commit_files(self.plan, {"order": "fixed", "order_test": REGRESSION}, "버그")
        self.close_by_tests(self.plan, tip, **{"수정 전 실패 시험": "other_test::rejects_other_account"})
        self.assertIn("이 계획의 커밋이 바꾼 파일이 아닙니다", self.cli("finish", self.plan, ok=False))

    def test_test_evidence_needs_no_core_verdict_without_separate_changes(self):
        self.skip_hooks(CONFIG)
        self.plan.write_text(BRIEF.replace("작업 종류: 기능", "작업 종류: 버그").replace("실기기 확인: 해당 없음", "실기기 확인: 필요"))
        (self.root / "bug-verify.md").write_text("수정 전 다른 계정의 주문이 잠깐 보였다는 제보가 있다.")
        (self.root / "before.log").write_text(FAIL_LOG)
        self.cli("start", self.plan, "order", "order_test")
        self.source.write_text("fixed")
        (self.repo / "order_test").write_text(REGRESSION)
        self.git("add", "order", "order_test")
        self.git("commit", "-qm", "fixed")
        self.review = self.root / "review-log.md"
        self.close_by_tests(self.plan, self.git("rev-parse", "HEAD"))
        self.cli("finish", self.plan)

    def test_documents_and_tools_cannot_take_over_a_plan_with_a_core_verdict(self):
        self.separate()
        text = self.plan.read_text()
        children = {kind: self.kind_plan(kind, kind) for kind in ("문서", "도구")}
        self.commit_config(CONFIG)
        parent = self.plan
        parent.write_text(text + self.situations())
        last = self.commit_files(parent, {"order": "parent", "order_test": "def shows_order(): pass\n"})
        parent.write_text(parent.read_text().replace("마지막 주문의 금액", "마지막 주문의 수량"))
        log = self.review.read_text()
        for kind, child in children.items():
            with self.subTest(kind=kind):
                tip = self.commit_files(child, {kind: kind}, kind)
                self.close(child, tip)
                self.review.write_text(log)
                self.hand_over(parent, child, last)
                self.assertIn("이어받은 계획도 켠 프로젝트의 새 계획으로", self.cli("finish", parent, ok=False))

    def test_forged_file_names_stop_the_test_evidence_check_instead_of_looping(self):
        self.device_bug(self.plan)
        other = self.root / "other/plan.md"
        other.parent.mkdir()
        other.write_text(self.plan.read_text().replace("작업 종류: 버그", "작업 종류: 기능"))
        tip = self.commit_files(self.plan, {"order": "fixed", "order_test": REGRESSION}, "버그")
        self.close_by_tests(self.plan, tip)
        self.cli("start", other, "zz")
        forged = self.commit_as_before(other, "[기능] 주문 금액을 보인다", "!\x1e" + self.base, self.base + " x", "zz", "zzz")
        self.close(other, forged, "통과")
        self.approve(other)
        self.assertIn("이력을 읽지 못했습니다", self.cli("finish", self.plan, ok=False, timeout=30))
        self.assertIn("이력을 읽지 못했습니다", self.git("push", "origin", "main", ok=False, timeout=30))

    def test_a_crlf_config_reads_like_an_lf_config(self):
        self.separate()
        self.git("config", "core.whitespace", "cr-at-eol")
        crlf = (CONFIG + "- 주문 표시: 다른 기준\n").replace("\n", "\r\n")
        duplicate = "PROJECT-CONFIG.md의 '## 핵심 기능'에 '주문 표시' 줄을 하나만"
        staged = self.commit_config(crlf, ok=False)
        self.assertIn(duplicate, staged)
        self.assertNotIn("문서 계획을 등록해", staged)
        self.git("-c", "core.hooksPath=unused", "commit", "-qm", "test setup")
        committed = self.cli("start", self.plan, "order", ok=False)
        self.assertIn(duplicate, committed)
        self.assertIn("문서 계획을 등록해", committed)
        self.skip_hooks((CONFIG + NOTICE).replace("\n", "\r\n"))
        self.assertIn("gate.py situations", self.cli("start", self.plan, "order", ok=False))
        self.assertIn("- 알림 순서: <알림이 여러 개 올 때 보이는 순서>", self.cli("situations"))
        self.plan.write_text(self.plan.read_text() + self.situations())
        self.assertIn("새 계획 규칙 적용", self.cli("start", self.plan, "order"))
        self.assertEqual(self.record(self.plan)["core"], ["주문 표시"])
        self.assertIn("알림 순서", self.record(self.plan)["situations"])

    def test_config_list_lines_need_a_dash_and_a_space(self):
        self.separate()
        heading = "# 예시\n\n## 핵심 기능\n\n"
        for config, line in [(heading + line + "\n", line) for line in
                             ("* 주문 표시: 기준", "+ 주문 표시: 기준", "1. 주문 표시: 기준", "1) 주문 표시: 기준",
                              "-주문 표시: 기준", "-\t주문 표시: 기준", "* 주문 표시： 기준", " - 알림 표시: 기준",
                              " * 알림: 기준", "*\u3000알림: 기준", "*\u00a0알림: 기준", "-\u00a0알림: 기준",
                              "12. 주문 표시: 기준", "123) 주문 표시: 기준")] + [
                (CONFIG + "* 알림 순서: 기준\n", "* 알림 순서: 기준"),
                (CONFIG + "\n## 계획 때 답할 상황\n\n- 알림 순서: 질문\n1. 결제 순서: 질문\n", "1. 결제 순서: 질문"),
                (CONFIG + "\n## 계획 때 답할 상황\n\n - 알림 순서: 질문\n", " - 알림 순서: 질문")]:
            with self.subTest(line=line):
                error = self.commit_config(config, ok=False)
                self.assertIn(f"'{line}' 줄이 있습니다. 줄 머리를 '- '로 쓰세요", error)
                self.assertIn("이름과 값이 아닌 메모는 들여 쓰거나 '- ' 없이 적으세요", error)
                self.assertNotIn("문서 계획을 등록해", error)
                hints = {"반각 ':'": "：" in line, "표시 뒤에는 반각 빈칸 하나를": re.search("[\t\u3000\u00a0]", line),
                         "줄 머리 빈칸을 지우세요": line.startswith(" ")}
                for hint, shown in hints.items():
                    (self.assertIn if shown else self.assertNotIn)(hint, error)
        notes = ("---", "* * *", "12. 19 기준 측정값은 그대로다.", "-5도에서도 가린다.", "+ 0.5%p 늘었다.", "-> 다음 절 참고",
                 "*참고*: 기준은 정책에 있다", "**굵게 쓴 문단**: 설명", "  - 하위 목록: 값", "  * 하위 목록: 값",
                 "\t- 메모: 값", " -5도: 정상", " -> 다음: 참고", "-- 이름: 값")
        self.commit_config(CONFIG + "".join(line + "\n" for line in notes) + NOTICE + "*참고*: 질문은 정책에 있다\n")
        listing = self.cli("situations")
        self.assertIn("- 알림 순서:", listing)
        self.assertNotIn("참고", listing)
        self.plan.write_text(self.plan.read_text() + self.situations() + "* 참고: 결제 화면은 다음 작업\n")
        self.cli("start", self.plan, "order")
        self.assertEqual(self.record(self.plan)["core"], ["주문 표시"])

    def test_line_form_errors_say_how_to_write_notes_and_colons(self):
        self.enable()
        base = self.plan.read_text() + self.situations()
        for line, hint in (("- 메모 결제 화면은 다음 작업", "이름과 값이 아닌 메모는 들여 쓰거나 '- ' 없이 적으세요"),
                           ("- 주문 표시： 기준", "반각 ':'")):
            with self.subTest(line=line):
                self.plan.write_text(base + line + "\n")
                error = self.cli("start", self.plan, "order", ok=False)
                self.assertIn(f"'{line}' 줄을 '- 이름: 값' 꼴로 고치세요", error)
                self.assertIn(hint, error)

    def test_a_note_added_after_registration_is_written_without_a_list_mark(self):
        self.enable()
        self.plan.write_text(self.plan.read_text() + self.situations())
        tip = self.commit_files(self.plan, {"order": "first", "order_test": "def shows_order(): pass\n"})
        self.close(self.plan, tip)
        self.core_verdict(self.plan)
        self.cli("start", self.plan, "order")
        text = self.plan.read_text()
        edit = dict(tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.plan.write_text(text + "- 메모 결제 화면은 다음 작업\n")
        result = self.event("PreToolUse", **edit)["hookSpecificOutput"]
        self.assertEqual(result["permissionDecision"], "deny")
        self.assertIn("'- 메모 결제 화면은 다음 작업' 줄을", result["permissionDecisionReason"])
        self.assertIn("들여 쓰거나 '- ' 없이 적으세요", result["permissionDecisionReason"])
        self.plan.write_text(text + "  - 메모 결제 화면은 다음 작업\n")
        self.assertEqual(self.event("PreToolUse", **edit), {})
        self.assertIn(tip[:12], self.cli("finish", self.plan))

    def test_test_paths_cannot_be_the_repository_root_or_git_internals(self):
        plan = self.root / "bug/plan.md"
        self.device_bug(plan)
        (self.repo / ".github/workflows").mkdir(parents=True)
        tip = self.commit_files(plan, {"fixed": "fixed", ".github/workflows/order_test": REGRESSION}, "버그")
        log = plan.with_name("review-log.md").read_text()
        for value in (".::rejects_other_account", ".git/config::rejects_other_account"):
            with self.subTest(value=value):
                plan.with_name("review-log.md").write_text(log)
                self.close_by_tests(plan, tip, **{"수정 전 실패 시험": value})
                self.assertIn("'.git' 없이", self.cli("finish", plan, ok=False))
        plan.with_name("review-log.md").write_text(log)
        self.close_by_tests(plan, tip, **{"수정 전 실패 시험": ".github/workflows/order_test::rejects_other_account"})
        self.assertIn(tip[:12], self.cli("finish", plan))
        self.enable()
        base = self.plan.read_text()
        lead = "정함. 주문을 열면 금액이 보인다(요청 원문). 확인 시험 "
        for path in (".", ".git/config", "a/.git/x", ".git", ".GIT/config", ".Git/HEAD"):
            with self.subTest(path=path):
                self.plan.write_text(base + self.situations(**{"주된 흐름": lead + path + "::shows_order"}))
                self.assertIn("'.git' 없이", self.cli("start", self.plan, "order", ok=False))
        for path in (".github/workflows/OrderTest.kt", ".gitignore", "a/.gitkeep"):
            with self.subTest(path=path):
                self.plan.write_text(base + self.situations(**{"주된 흐름": lead + path + "::shows_order"}))
                self.cli("start", self.plan, "order")

    def test_the_registration_record_wins_over_the_commit_record(self):
        self.enable()
        self.plan.write_text(self.plan.read_text() + self.situations())
        self.commit_files(self.plan, {"order": "first", "order_test": "def shows_order(): pass\n"})
        self.commit_config("# 예시\n")
        self.assertNotIn("새 계획 규칙", self.cli("start", self.plan, "order"))
        self.assertNotIn("core", self.record(self.plan))
        self.commit_config(CONFIG)
        self.assertNotIn("새 계획 규칙", self.cli("start", self.plan, "order"))
        self.assertNotIn("core", self.record(self.plan))

    def implementing(self, session="current"):
        """켠 프로젝트의 새 기능 계획을 등록하고 session이 그 작업 파일을 편집 훅으로 허용받은 상태."""
        self.enable()
        self.plan.write_text(self.plan.read_text() + self.situations())
        self.cli("start", self.plan, "order")
        self.assertEqual(self.event("PreToolUse", session, tool_name="Edit", tool_input={"file_path": str(self.source)}), {})

    def ask(self, *headers, session="current", questions=None):
        """질문 창 이벤트. questions를 주면 그 값을 그대로 넣는다."""
        if questions is None:
            questions = [{"header": header, "question": header + "을 어떻게 할까요?", "options": []} for header in headers]
        return self.event("PreToolUse", session, tool_name="AskUserQuestion", tool_input={"questions": questions})

    def decide(self, *lines, plan=None):
        plan = plan or self.plan
        plan.write_text(plan.read_text() + "\n## 중간 결정\n\n" + "".join(line + "\n" for line in lines))

    def working_file(self, session="current"):
        return self.repo / ".git/app-develop/working" / ("session-" + hashlib.sha256(session.encode()).hexdigest())

    def test_questions_pass_without_a_plan_in_progress_or_with_broken_input(self):
        self.assertEqual(self.ask("홈 복귀"), {})
        self.implementing()
        payload = dict(cwd=str(self.root), hook_event_name="PreToolUse", tool_name="AskUserQuestion",
                       tool_input={"questions": [{"header": "홈 복귀"}]})
        self.assertEqual(self.cli("assistant", data=json.dumps(payload)), "")
        for tool_input in (None, {}, {"questions": None}, {"questions": "홈 복귀"}, {"questions": {"header": "홈 복귀"}}):
            with self.subTest(tool_input=tool_input):
                self.assertEqual(self.event("PreToolUse", tool_name="AskUserQuestion", tool_input=tool_input), {})
        edit = dict(tool_name="Edit", tool_input={"file_path": str(self.source)})
        for broken in ("{", '{"plan": 1}', "[1, null]", '["' + str(self.root / "missing/plan.md") + '"]'):
            with self.subTest(broken=broken):
                self.working_file().write_text(broken)
                self.assertEqual(self.ask("홈 복귀"), {})
                self.assertEqual(self.event("Stop", last_assistant_message="덮개를 바로 띄울까요?"), {})
                self.assertEqual(self.event("PreToolUse", **edit), {})
                self.assertIn("hookSpecificOutput", self.ask("홈 복귀"))
        listed = self.root / "listed.json"
        listed.write_text(json.dumps([str(self.plan)]))
        self.working_file().unlink()
        self.working_file().symlink_to(listed)
        self.assertEqual(self.ask("홈 복귀"), {})

    def test_a_session_implementing_an_enabled_plan_records_each_decision_before_asking(self):
        self.implementing()
        denied = self.ask("홈 복귀")["hookSpecificOutput"]
        self.assertEqual(denied["permissionDecision"], "deny")
        for part in (str(self.plan), "'- {이름}: {계획 항목}. {계획 때 이 결정을 놓친 까닭}'", "빠진 이름: 홈 복귀",
                     "계획, 정책과 마감 규칙으로 정할 수 있는 결정이면 묻지 않고 정해서 진행한다", "'등록 뒤 질문' 절"):
            self.assertIn(part, denied["permissionDecisionReason"])
        self.assertNotIn("늘 묻는다", denied["permissionDecisionReason"])
        self.assertEqual(self.ask("홈 복귀", session="other"), {})
        text = self.plan.read_text()
        self.decide("- 홈 복귀: 떠났다 돌아옴. 계획은 영향 없음으로 적었는데 덮개가 늦게 뜨는 것을 봤다.",
                    "- 결제 순서: 완료 범위.", "- 알림 묶음: 계획 때 몰랐다", "- 화면 크기: 환경 차이. TODO")
        self.assertEqual(self.ask("홈 복귀"), {})
        for header in ("결제 순서", "알림 묶음", "주된 흐름"):
            with self.subTest(header=header):
                self.assertIn(f"빠진 이름: {header}.", self.ask(header)["hookSpecificOutput"]["permissionDecisionReason"])
        reason = self.ask("홈 복귀", "결제 순서")["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("빠진 이름: 결제 순서.", reason)
        self.assertNotIn("홈 복귀", reason.split("빠진 이름:")[1])
        self.plan.write_text(text)

    def test_a_broken_record_or_marker_hides_only_its_own_plan_or_repo_from_the_question_check(self):
        self.implementing()
        other = self.kind_plan("기능", "other")
        self.cli("start", other, "other")
        self.assertEqual(self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.repo / "other")}), {})
        neighbor = self.root / "neighbor/.git/app-develop/working" / self.working_file().name
        neighbor.parent.mkdir(parents=True)
        neighbor.write_text("{")
        records = self.repo / ".git/app-develop/tasks"
        record = next(path for path in records.glob("*.json") if json.loads(path.read_text())["plan"] == str(self.plan))
        self.assertIn(str(self.plan), self.ask("홈 복귀")["hookSpecificOutput"]["permissionDecisionReason"])
        for broken in ("{", "[]", "null", "", "[" * 100000 + "]" * 100000, None):
            with self.subTest(broken=broken and broken[:9]):
                record.unlink() if broken is None else record.write_text(broken)
                asked = self.ask("홈 복귀")["hookSpecificOutput"]["permissionDecisionReason"]
                stopped = self.event("Stop", last_assistant_message="결정 질문(홈 복귀): 어떻게 할까요?")["reason"]
                for reason in (asked, stopped):
                    self.assertIn(str(other), reason)
                    self.assertNotIn(str(self.plan), reason)

    def test_old_documents_and_tools_plans_are_not_in_progress(self):
        self.separate()
        self.cli("start", self.plan, "order")
        self.commit_config(CONFIG)
        self.cli("start", self.plan, "order")
        edits = {self.plan: self.source}
        for kind in ("문서", "도구"):
            plan = self.kind_plan(kind, kind)
            self.cli("start", plan, kind)
            (self.repo / kind).write_text(kind)
            edits[plan] = self.repo / kind
        for plan, path in edits.items():
            with self.subTest(plan=plan):
                self.assertEqual(self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(path)}), {})
                self.assertEqual(self.ask("홈 복귀"), {})
        self.assertFalse(self.working_file().exists())

    def test_a_closed_released_or_removed_plan_is_no_longer_in_progress(self):
        self.implementing()
        for heading in ("최종 판정", "이어받음"):
            with self.subTest(heading=heading):
                self.review.write_text(f"## {heading}\n")
                self.assertEqual(self.ask("홈 복귀"), {})
                self.review.write_text("")
                self.assertIn("hookSpecificOutput", self.ask("홈 복귀"))
        self.cli("release", self.plan)
        self.assertEqual(self.ask("홈 복귀"), {})
        self.cli("start", self.plan, "order")
        self.assertIn("hookSpecificOutput", self.ask("홈 복귀"))
        self.plan.rename(self.root / "moved.md")
        self.assertEqual(self.ask("홈 복귀"), {})

    def test_finish_reads_each_decision_and_counts_them(self):
        self.enable(CONFIG + NOTICE)
        self.plan.write_text(self.plan.read_text() + self.situations())
        tip = self.commit_files(self.plan, {"order": "first", "order_test": "def shows_order(): pass\n"})
        self.close(self.plan, tip)
        self.core_verdict(self.plan)
        output = self.cli("finish", self.plan).splitlines()
        self.assertIn("기록된 중간 결정 0건", output)
        self.assertIn("다른 작업 0건", output)
        text = self.plan.read_text()
        other = self.kind_plan("문서", "other")
        recorded = "- 알림 묶음: 알림 순서. 계획 때 묶음 표시를 생각하지 못했다."
        unknown = "- 결제 순서: 결제 정렬. 계획 때 결제 화면을 보지 않았다."
        self.commit_config(CONFIG)
        self.review.with_name("myplan.md").write_text("# 다른 계획\n")
        self.env["HOME"] = str(self.root)
        for error, lines in ((None, [recorded]), ("문서 계획으로 PROJECT-CONFIG.md의 '## 계획 때 답할 상황'에 더해", [unknown]),
                             ("꼴로 고치세요", ["- 홈 복귀: 떠났다 돌아옴."]), ("꼴로 고치세요", ["- 홈 복귀: 떠났다 돌아옴. TODO"]),
                             ("꼴로 고치세요", ["- 홈 복귀: 떠났다 돌아옴. 미확인."]),
                             ("꼴로 고치세요", ["- 홈 복귀: 계획 때 몰랐다"]),
                             ("다른 작업입니다", ["- 새 카드: 다른 작업. 다음에 한다."]),
                             ("다른 작업입니다", [f"- 새 카드: 다른 작업. {self.plan}"]),
                             ("다른 작업입니다", [f"- 새 카드: 다른 작업. {self.root / 'missing/plan.md'}"]),
                             ("다른 작업입니다", [f"- 새 카드: 다른 작업. {self.review.with_name('myplan.md')}"]),
                             (None, [f"- 새 카드: 다른 작업. {other}에서 다룬다."]),
                             (None, ["- 새 카드: 다른 작업. https://trello.com/c/abc"]),
                             (None, ["- 새 카드: 다른 작업. ~/other/plan.md에서 다룬다."]),
                             ("다른 작업입니다", ["- 새 카드: 다른 작업. ~/missing/plan.md"]),
                             ("다른 작업입니다", ["- 새 카드: 다른 작업. ~/plan.md"]),
                             ("하나만", [recorded, recorded.replace("계획 때", "등록 때")])):
            with self.subTest(lines=lines):
                self.plan.write_text(text)
                self.decide(*lines)
                if error:
                    self.assertIn(error, self.cli("finish", self.plan, ok=False))
                else:
                    self.assertEqual(self.git_calls("finish", self.plan, only="HEAD:PROJECT-CONFIG.md"), 0)
        self.plan.write_text(text)
        self.decide(recorded)
        self.decide(recorded.replace("알림 묶음", "알림 소리"))
        self.assertIn("하나만", self.cli("finish", self.plan, ok=False))
        self.plan.write_text(text)
        self.decide(recorded, unknown, "- 새 카드: 다른 작업. https://trello.com/c/abc")
        self.commit_config(CONFIG + "\n## 계획 때 답할 상황\n\n- 결제 정렬: 결제가 여러 건일 때 보이는 순서\n")
        output = self.cli("finish", self.plan)
        self.assertIn("기록된 중간 결정 2건: 알림 묶음, 결제 순서", output)
        self.assertIn("다른 작업 1건: 새 카드", output)

    def test_old_and_document_plans_close_with_any_decision_section(self):
        self.separate()
        old = self.commit_task(self.plan, "first")
        self.commit_config(CONFIG)
        document = self.kind_plan("문서", "notes")
        tips = {self.plan: old, document: self.commit_files(document, {"notes": "notes"}, "문서")}
        for plan, tip in tips.items():
            with self.subTest(plan=plan):
                self.close(plan, tip)
                self.decide("- 메모 줄", "- 홈 복귀: 없는 항목. 까닭", plan=plan)
                output = self.cli("finish", plan)
                self.assertIn(tip[:12], output)
                self.assertNotIn("중간 결정", output)

    def test_stop_asks_again_for_a_text_question_of_a_plan_in_progress(self):
        self.implementing()
        stop = lambda message, **fields: self.event("Stop", last_assistant_message=message, **fields)
        missing = stop("홈 복귀를 정해야 합니다.\n- **결정 질문(홈 복귀):** 덮개를 바로 띄울까요?")
        self.assertEqual(missing["decision"], "block")
        self.assertIn("빠진 이름: 홈 복귀", missing["reason"])
        unmarked = stop("다 고쳤습니다.\n덮개를 바로 띄울까요?")
        self.assertEqual(unmarked.get("decision"), "block")
        self.assertIn("'결정 질문(이름):' 줄로 묻는다", unmarked["reason"])
        for message in ("덮개를 바로 띄울까요？", "**덮개를 바로 띄울까요?**", "_덮개를 바로 띄울까요？_", "덮개를 바로 띄울까요? "):
            with self.subTest(message=message):
                self.assertEqual(stop(message).get("decision"), "block")
        self.assertIn("빠진 이름: 새 이름", stop("결정 질문(새 이름)： 덮개를 바로 띄울까요?")["reason"])
        self.assertIn("빠진 이름: 홈 복귀", stop("**결정 질문(홈 복귀)**: 덮개를 바로 띄울까요?")["reason"])
        for message in ("다 고쳤습니다.", "```\nvalue = flag ? 1 : 0 ?\n```\n다 고쳤습니다.", None, 3,
                        "~~~\n결정 질문(새 이름): 예시로 띄울까요?\n~~~\n다 고쳤습니다.", "값은 `flag ? a : b`"):
            with self.subTest(message=message):
                self.assertEqual(stop(message), {})
        self.assertEqual(self.event("Stop"), {})
        self.assertEqual(stop("덮개를 바로 띄울까요?", stop_hook_active=True), {})
        self.assertEqual(self.event("Stop", "other", last_assistant_message="덮개를 바로 띄울까요?"), {})
        self.decide("- 홈 복귀: 떠났다 돌아옴. 계획은 영향 없음으로 적었는데 덮개가 늦게 뜨는 것을 봤다.")
        self.assertEqual(stop("1. 결정 질문(홈 복귀): 덮개를 바로 띄울까요?"), {})

    def test_codex_edits_and_stop_check_text_questions_the_same_way(self):
        self.implementing(session="codex")
        patch = f"*** Begin Patch\n*** Update File: {self.source}\n@@\n-base\n+next\n*** End Patch\n"
        self.assertEqual(self.event("PreToolUse", "codex-other", tool_name="apply_patch", tool_input={"command": patch}), {})
        for session in ("codex", "codex-other"):
            with self.subTest(session=session):
                result = self.event("Stop", session, last_assistant_message="결정 질문(홈 복귀): 덮개를 바로 띄울까요?")
                self.assertEqual(result.get("decision"), "block")

    def test_stop_joins_the_pending_reminder_and_the_question_and_survives_its_errors(self):
        self.implementing()
        self.source.write_text("unsaved")
        joined = self.event("Stop", last_assistant_message="덮개를 바로 띄울까요?")
        self.assertTrue(joined["reason"].startswith("이번 편집의 미커밋 변경 또는 최종 판정 누락이 있습니다."))
        self.assertIn("'결정 질문(이름):' 줄로 묻는다", joined["reason"])
        marker = self.repo / ".git/app-develop" / ("session-" + hashlib.sha256(b"current").hexdigest())
        marker.write_text("{")
        broken = self.event("Stop", last_assistant_message="덮개를 바로 띄울까요?")
        self.assertEqual(broken["decision"], "block")
        self.assertIn("미커밋 확인은 오류로 끝나 확인하지 못했습니다. JSONDecodeError", broken["reason"])
        marker.write_text("{")
        payload = dict(cwd=str(self.root), session_id="current", hook_event_name="Stop", last_assistant_message="끝")
        self.assertIn("작업 검사 실패.", self.cli("assistant", data=json.dumps(payload), ok=False))
        self.assertEqual(self.event("Stop", "other"), {})
        self.event("PreToolUse", "plain", tool_name="Edit", tool_input={"file_path": str(self.source)})
        reminder = self.event("Stop", "plain", last_assistant_message="다 고쳤습니다.")
        self.assertEqual(reminder["reason"], "이번 편집의 미커밋 변경 또는 최종 판정 누락이 있습니다. 요청 범위 안에서 변경 파일과 "
                         "검사, 리뷰를 대조하고 gate.py finish로 확인하세요. 사용자 결정이나 기기 확인이 남으면 "
                         "미확인으로 보고하세요. 이 알림은 커밋, 외부 전송, 기기 사용이나 배포 승인이 아닙니다. "
                         f"확인할 계획: {self.plan.resolve()}({self.repo.resolve()}, 미커밋 변경).")

    def test_the_pending_reminder_names_a_committed_plan_without_its_verdict(self):
        self.implementing()
        self.source.write_text("changed")
        self.git("add", "order")
        self.git("-c", "core.hooksPath=/dev/null", "commit", "-m", "[기능] 주문")
        reminder = self.event("Stop", last_assistant_message="다 고쳤습니다.")
        self.assertIn(f"확인할 계획: {self.plan.resolve()}({self.repo.resolve()}, 최종 판정 누락).", reminder["reason"])

    def slow_stop(self, slow, session="current", **fields):
        """git의 slow 명령이 끝나지 않는 종료 훅. 출력, 걸린 초, 종료 코드, 표준 오류를 돌려준다."""
        shim = self.root / "slow"
        shim.mkdir(exist_ok=True)
        (shim / "git").write_text(f'#!/bin/sh\n[ "$2" = {slow} ] && exec sleep 60\nexec {shlex.quote(shutil.which("git"))} "$@"\n')
        (shim / "git").chmod(0o755)
        payload = json.dumps(dict(cwd=str(self.root), session_id=session, hook_event_name="Stop", **fields))
        started = time.monotonic()
        result = subprocess.run([sys.executable, "-I", "-B", GATE, "assistant"], input=payload, cwd=self.repo,
                                env={**self.env, "PATH": f"{shim}:{self.env['PATH']}"}, capture_output=True, text=True,
                                timeout=STOP_SECONDS + 30)
        return json.loads(result.stdout or "null"), time.monotonic() - started, result.returncode, result.stderr

    def committed_edit(self):
        """편집 훅을 거친 뒤 커밋해 종료 훅이 finish까지 가는 상태."""
        self.cli("start", self.plan, "order")
        self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.source.write_text("changed")
        self.git("commit", "-qam", "done")

    def test_stop_reports_a_check_that_runs_out_of_time(self):
        self.committed_edit()
        output, seconds, code, error = self.slow_stop("show")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(output["decision"], "block")
        for part in (f"{STOP_SECONDS:g}초 안에 끝나지 않아", str(self.plan), "gate.py finish {계획}"):
            self.assertIn(part, output["reason"])
        self.assertNotIn("미커밋 확인은 오류로 끝나", output["reason"])
        self.assertLess(seconds, STOP_SECONDS + 1)
        self.assertEqual(self.event("Stop"), {})

    def stop_in_process(self, gate, retry=False, message=None, session="session-x"):
        """불러온 gate로 이 프로세스에서 종료 검사를 돌려 출력을 돌려준다. 끝난 뒤 타이머가 꺼졌는지 본다."""
        self.addCleanup(os.chdir, os.getcwd())
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            gate.check_stop(self.root, session, retry, message)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        return output.getvalue().strip()

    def test_a_retried_stop_never_blocks_for_time(self):
        gate = load_gate()
        gate.STOP_SECONDS = 0.2
        gate.text_question = lambda *args: time.sleep(1) or ""
        self.assertEqual(self.stop_in_process(gate, retry=True, message="끝"), "{}")

    def test_a_question_and_running_out_of_time_are_reported_together(self):
        self.implementing()
        # git status가 읽는 제외 목록을 FIFO로 바꿔 실제 git을 멈춘다. 시간 초과로 끊겨도 index 잠금이 남지 않아야 한다.
        exclude = self.repo / ".git/info/exclude"
        exclude.unlink()
        os.mkfifo(exclude)
        self.addCleanup(lambda: exclude.unlink() if exclude.is_fifo() else None)
        payload = json.dumps(dict(cwd=str(self.root), session_id="current", hook_event_name="Stop",
                                  last_assistant_message="덮개를 바로 띄울까요?"))
        started = time.monotonic()
        result = subprocess.run([sys.executable, "-I", "-B", GATE, "assistant"], input=payload, cwd=self.repo, env=self.env,
                                capture_output=True, text=True, timeout=STOP_SECONDS + 30)
        seconds = time.monotonic() - started
        exclude.unlink()
        exclude.write_text("")
        output, code, error = json.loads(result.stdout or "null"), result.returncode, result.stderr
        self.assertEqual((code, error), (0, ""))
        self.assertFalse((self.repo / ".git/index.lock").exists())
        self.source.write_text("staged")
        self.git("add", "order")
        for part in ("'결정 질문(이름):' 줄로 묻는다", f"{STOP_SECONDS:g}초 안에 끝나지 않아", str(self.plan),
                     "gate.py finish {계획}"):
            self.assertIn(part, output["reason"])
        self.assertNotIn("미커밋 확인은 오류로 끝나", output["reason"])
        self.assertLess(seconds, STOP_SECONDS + 1)

    def test_the_stop_timer_is_off_after_every_ending(self):
        gate = load_gate()
        gate.STOP_SECONDS = 0.2
        original = signal.getsignal(signal.SIGALRM)

        def run(check):
            gate.uncommitted = check
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                try:
                    gate.check_stop(self.root, "session-x", False, None)
                except ValueError:
                    pass
            self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
            self.assertIs(signal.getsignal(signal.SIGALRM), original)
            return output.getvalue()

        self.assertEqual(run(lambda *args: False).strip(), "{}")
        self.assertEqual(run(lambda *args: (_ for _ in ()).throw(ValueError("broken"))), "")
        late = json.loads(run(lambda *args: time.sleep(5)))
        self.assertIn("0.2초 안에 끝나지 않아", late["reason"])

    def test_a_retried_stop_still_checks_marked_questions_but_does_not_ask_again(self):
        self.implementing()
        marked = "결정 질문(새 이름): 덮개를 바로 띄울까요?"
        stop = lambda message, **fields: self.event("Stop", last_assistant_message=message, **fields)
        self.assertEqual(stop("덮개를 바로 띄울까요?")["decision"], "block")
        self.assertIn("빠진 이름: 새 이름", stop(marked, stop_hook_active=True)["reason"])
        self.assertEqual(stop("덮개를 바로 띄울까요?", stop_hook_active=True), {})
        self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.source.write_text("unsaved")
        self.assertTrue(stop("다 고쳤습니다.")["reason"].startswith("이번 편집의 미커밋 변경"))
        self.assertIn("빠진 이름: 새 이름", stop(marked, stop_hook_active=True)["reason"])
        self.decide("- 새 이름: 떠났다 돌아옴. 계획 때 덮개를 띄우는 시점을 보지 않았다.")
        self.assertEqual(stop(marked, stop_hook_active=True), {})

    def test_edits_after_a_retried_stop_are_checked_by_the_next_stop(self):
        self.implementing()
        edit = dict(tool_name="Edit", tool_input={"file_path": str(self.source)})
        stop = lambda message, **fields: self.event("Stop", last_assistant_message=message, **fields)
        self.assertEqual(stop("덮개를 바로 띄울까요?")["decision"], "block")
        self.event("PreToolUse", **edit)
        self.source.write_text("unsaved")
        self.assertEqual(stop("다 고쳤습니다.", stop_hook_active=True), {})
        self.assertTrue(stop("다 고쳤습니다.")["reason"].startswith("이번 편집의 미커밋 변경"))
        self.assertEqual(stop("다 고쳤습니다."), {})
        self.event("PreToolUse", **edit)
        payload = json.dumps(dict(cwd=str(self.root), session_id="current", hook_event_name="Stop",
                                  last_assistant_message="다 고쳤습니다.", stop_hook_active=True))
        self.assertEqual(self.git_calls("assistant", data=payload), 0)

    def test_edits_after_a_retried_stop_of_a_session_without_a_plan_in_progress_are_checked_next(self):
        self.cli("start", self.plan, "order")
        edit = dict(tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.event("PreToolUse", **edit)
        self.source.write_text("unsaved")
        self.assertEqual(self.event("Stop")["decision"], "block")
        self.event("PreToolUse", **edit)
        self.source.write_text("unsaved again")
        self.assertEqual(self.event("Stop", stop_hook_active=True), {})
        self.assertEqual(self.event("Stop")["decision"], "block")

    def test_a_stop_reads_the_edits_only_under_the_edit_lock(self):
        self.cli("start", self.plan, "order")
        self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.source)})
        marker = self.repo / ".git/app-develop" / ("session-" + hashlib.sha256(b"current").hexdigest())
        holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time\nlock = open(sys.argv[1], 'a')\n"
                                   "fcntl.flock(lock, fcntl.LOCK_EX)\nprint('held', flush=True)\ntime.sleep(0.5)",
                                   str(self.repo / ".git/app-develop/lock")], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.stdout.close)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        gate = load_gate()
        gate.STOP_SECONDS = 0.2
        output = json.loads(self.stop_in_process(gate, message="다 고쳤습니다.", session=marker.name))
        self.assertIn("0.2초 안에 끝나지 않아", output["reason"])
        self.assertTrue(marker.is_file())

    def test_a_timer_that_rings_while_it_is_turned_off_is_reported(self):
        gate = load_gate()
        gate.STOP_SECONDS = 0.2
        gate.uncommitted = lambda *args: False
        rung = []
        recorder = lambda signum, frame: rung.append(signum)
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, recorder))

        def setitimer(which, seconds):
            previous = signal.setitimer(which, seconds)
            if seconds == 0:
                os.kill(os.getpid(), signal.SIGALRM)
            return previous

        gate.signal = types.SimpleNamespace(**{**vars(signal), "setitimer": setitimer})
        output = json.loads(self.stop_in_process(gate))
        self.assertIn("0.2초 안에 끝나지 않아", output["reason"])
        self.assertEqual(rung, [])
        self.assertIs(signal.getsignal(signal.SIGALRM), recorder)

    def test_running_out_of_time_in_the_question_check_is_reported(self):
        gate = load_gate()
        gate.STOP_SECONDS = 0.2
        gate.text_question = lambda *args: time.sleep(1) or ""
        reason = json.loads(self.stop_in_process(gate, message="끝"))["reason"]
        for part in ("편집 표시를 읽기 전에 멈춰 알 수 없음", "0.2초 안에 끝나지 않아"):
            self.assertIn(part, reason)

    def test_question_reasons_say_how_to_ask_for_approval_and_how_to_release_a_stopped_plan(self):
        self.implementing()
        release = f"{self.repo}에서 python3 -I -B ~/.claude/skills/app-develop/gate.py release {self.plan}"
        shared = (f"구현 중인 계획({self.plan})", "이미 끝나거나 취소된", release, "~/.claude/lib/gates.md")
        for header in ("push 승인", "폰 사용", "계속 진행", "다른 카드"):
            with self.subTest(header=header):
                reason = self.ask(header)["hookSpecificOutput"]["permissionDecisionReason"]
                for part in (*shared, "승인과 확인 요청", "글로 묻고", "승인을 받기 전에는 그 행동을 하지"):
                    self.assertIn(part, reason)
                self.assertNotIn("쌍점을 뺀", reason)
        reason = self.event("Stop", last_assistant_message="덮개를 바로 띄울까요?")["reason"]
        for part in (*shared, "결정을 묻는 것이 아니면(승인과 확인 요청 포함) 그대로 끝낸다", "'결정 질문(이름):' 줄로 묻는다"):
            self.assertIn(part, reason)

    def test_a_name_with_a_colon_is_asked_again_under_another_name(self):
        self.implementing()
        ask = lambda: self.ask("결제:순서")["hookSpecificOutput"]["permissionDecisionReason"]
        stop = lambda: self.event("Stop", last_assistant_message="결정 질문(결제:순서): 결제를 먼저 보일까요?",
                                  stop_hook_active=True)["reason"]
        for reason in (ask(), stop()):
            self.assertIn("쌍점을 뺀 이름으로 다시 묻는다", reason)
        self.assertNotIn("쌍점을 뺀", self.ask("새 이름")["hookSpecificOutput"]["permissionDecisionReason"])
        self.decide("- 결제:순서: 다른 작업. https://trello.com/c/abc")
        for reason in (ask(), stop()):
            self.assertIn("쌍점을 뺀 이름으로 다시 묻는다", reason)

    def test_a_plan_registered_again_after_the_core_features_are_turned_off_is_not_in_progress(self):
        self.implementing()
        self.commit_config("# 예시\n")
        self.cli("release", self.plan)
        self.cli("start", self.plan, "order")
        self.assertNotIn("core", self.record(self.plan))
        self.assertIn(str(self.plan), self.working_file().read_text())
        self.assertEqual(self.ask("홈 복귀"), {})
        self.assertEqual(self.event("Stop", last_assistant_message="덮개를 바로 띄울까요?"), {})

    @unittest.skipIf(os.geteuid() == 0, "root는 파일 권한이 막지 않는다")
    def test_an_unreadable_plan_does_not_block_questions(self):
        self.implementing()
        self.decide("- 홈 복귀: 떠났다 돌아옴. 계획 때 덮개를 띄우는 시점을 보지 않았다.")
        self.plan.chmod(0)
        self.addCleanup(self.plan.chmod, 0o644)
        self.assertEqual(self.ask("홈 복귀"), {})
        self.assertEqual(self.event("Stop", last_assistant_message="결정 질문(홈 복귀): 덮개를 바로 띄울까요?"), {})

    def test_hooks_read_names_loosely_but_only_from_headings_and_marked_lines(self):
        self.implementing()
        self.decide("- 홈 복귀: 떠났다 돌아옴. 계획 때 덮개를 띄우는 시점을 보지 않았다.")
        self.decide("- 결제 순서: 완료 범위. 계획 때 결제 화면을 보지 않았다.")
        for header in ("결제 순서", " 홈 복귀 "):
            with self.subTest(header=header):
                self.assertEqual(self.ask(header), {})
        self.plan.write_bytes(self.plan.read_bytes() + b"\n\xff\n")
        self.assertEqual(self.ask("홈 복귀"), {})
        self.assertIn("빠진 이름: 화면 크기", self.ask("화면 크기")["hookSpecificOutput"]["permissionDecisionReason"])
        self.review.write_text("메모: ## 최종 판정 은 아직 적지 않았다.\n")
        self.assertIn("hookSpecificOutput", self.ask("화면 크기"))

    def test_a_plan_without_recorded_situations_may_name_a_common_situation(self):
        self.enable()
        plan = self.kind_plan("성능", "perf")
        plan.with_name("perf-compare.md").write_text("주문 목록을 여는 시간을 10회씩 쟀다.")
        tip = self.commit_files(plan, {"order": "faster"}, "성능")
        self.assertNotIn("situations", self.record(plan))
        self.close(plan, tip)
        self.core_verdict(plan)
        self.decide("- 흐름 확인: 주된 흐름. 계획 때 목록을 여는 흐름을 보지 않았다.", plan=plan)
        self.assertIn("기록된 중간 결정 1건: 흐름 확인", self.cli("finish", plan))

    def test_the_question_hook_command_denies_as_before_and_lets_a_missing_gate_through(self):
        config = json.loads((GATE.parents[4] / "claude/settings.json").read_text())
        command = next(hook["command"] for group in config["hooks"]["PreToolUse"]
                       if group.get("matcher") == "^AskUserQuestion$" for hook in group["hooks"])
        self.implementing()
        home = self.root / "home"
        (home / ".claude/skills").mkdir(parents=True)
        (home / ".claude/skills/app-develop").symlink_to(GATE.parent)
        (self.root / "empty").mkdir()
        payload = json.dumps(dict(cwd=str(self.root), session_id="current", hook_event_name="PreToolUse",
                                  tool_name="AskUserQuestion", tool_input={"questions": [{"header": "홈 복귀"}]}))
        run = lambda folder: subprocess.run(["/bin/sh", "-c", command], input=payload, cwd=self.repo,
                                            env={**self.env, "HOME": str(folder)}, capture_output=True, text=True)
        denied = run(home)
        self.assertEqual(denied.returncode, 0, denied.stderr)
        self.assertEqual(json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        missing = run(self.root / "empty")
        self.assertEqual((missing.returncode, missing.stdout), (1, ""))

    def test_failure_output_needs_the_test_below_the_command_and_a_failing_exit_code(self):
        plan = self.root / "bug/plan.md"
        self.device_bug(plan)
        tip = self.commit_files(plan, {"order": "fixed", "order_test": REGRESSION}, "버그")
        review = plan.with_name("review-log.md")
        log = review.read_text()
        command = "python3 -m unittest order_test.OrderTest.rejects_other_account\n"
        failed = "FAIL: rejects_other_account\n"
        below, ending, passed = "첫 줄(실행한 명령) 아래에 시험 이름", "끝 줄에 첫 줄 명령의 종료 코드", "끝 줄이 'exit 0'"
        for error, text in ((below, command + "SyntaxError: invalid syntax\nexit 1\n"),
                            (below, "\n" + command + "SyntaxError: invalid syntax\nexit 1\n"),
                            (ending, failed), (ending, command + failed), (passed, command + failed + "exit 0\n"),
                            (ending, command + failed + "exit code 1\n"), (ending, command + failed + "exit\n"),
                            (ending, command + failed + "exit 1 done\n"), (ending, command + failed + "exit 1\nok\n"),
                            (passed, command + failed + "exit 00\n"), (None, command + failed + "  exit 1\n"),
                            (None, command + failed + "exit 1\n"), (None, command + failed + "exit 1\n\n\n")):
            with self.subTest(text=text):
                plan.with_name("run.log").write_text(text)
                review.write_text(log)
                self.close_by_tests(plan, tip, **{"실패 출력": "run.log"})
                if error:
                    self.assertIn(error, self.cli("finish", plan, ok=False))
                else:
                    self.assertIn(tip[:12], self.cli("finish", plan))

    def test_a_runner_that_exits_0_on_failure_is_told_to_turn_its_result_line_into_the_exit_code(self):
        plan = self.root / "bug/plan.md"
        self.device_bug(plan)
        tip = self.commit_files(plan, {"order": "fixed", "order_test": REGRESSION}, "버그")
        review = plan.with_name("review-log.md")
        log = review.read_text()
        runner = "adb shell am instrument -w com.example.app.test/androidx.test.runner.AndroidJUnitRunner"
        failed = ("com.example.app.OrderTest:\nError in rejects_other_account(com.example.app.OrderTest):\n"
                  "FAILURES!!!\nTests run: 1,  Failures: 1\n")
        for first, ending, ok in ((runner, "exit 0", False),
                                  (runner + " > out.txt 2>&1; cat out.txt; grep -Eq '^OK \\([1-9][0-9]* tests?\\)' out.txt", "exit 1", True)):
            with self.subTest(ending=ending):
                plan.with_name("run.log").write_text(f"{first}\n{failed}{ending}\n")
                review.write_text(log)
                self.close_by_tests(plan, tip, **{"실패 출력": "run.log"})
                if ok:
                    self.assertIn(tip[:12], self.cli("finish", plan))
                else:
                    error = self.cli("finish", plan, ok=False)
                    for text in ("실패해도 0으로 끝나는 러너", "gates.md의 시험 근거 마감 문단"):
                        self.assertIn(text, error)

    def skip_hooks(self, text, path="PROJECT-CONFIG.md"):
        """훅을 건너뛴 커밋으로 path를 넣는다. 다른 클론에서 받은 파일도 같은 상태다."""
        (self.repo / path).write_bytes(text if isinstance(text, bytes) else text.encode())
        self.git("add", path)
        self.git("-c", "core.hooksPath=unused", "commit", "-qm", "test setup")

    def kind_plan(self, kind, folder):
        plan = self.root / folder / "plan.md"
        plan.parent.mkdir()
        plan.write_text(self.plan.read_text().replace("작업 종류: 기능", "작업 종류: " + kind))
        return plan

    def test_a_broken_config_stops_only_new_plans_that_read_it(self):
        self.separate()
        self.commit_task(self.plan, "first")
        self.skip_hooks(CONFIG + "- 주문 표시: 다른 기준\n")
        self.assertNotIn("새 계획 규칙", self.cli("start", self.plan, "order"))
        self.assertFalse({"core", "situations"}.intersection(self.record(self.plan)))
        for kind in ("문서", "도구"):
            with self.subTest(kind=kind):
                plan = self.kind_plan(kind, kind)
                self.assertNotIn("새 계획 규칙", self.cli("start", plan, kind))
                self.assertNotIn("core", self.record(plan))
        fresh = self.kind_plan("기능", "fresh")
        error = self.cli("start", fresh, "fresh", ok=False)
        for text in ("HEAD:PROJECT-CONFIG.md", "'주문 표시' 줄을 하나만", "문서 계획을 등록해"):
            self.assertIn(text, error)
        self.commit_config(CONFIG)
        self.assertIn("gate.py situations", self.cli("start", fresh, "fresh", ok=False))

    def test_a_broken_config_committed_without_separate_changes_can_be_fixed_after_switching(self):
        self.cli("start", self.plan, "PROJECT-CONFIG.md")
        (self.repo / "PROJECT-CONFIG.md").write_text(CONFIG + "- 주문 표시: 다른 기준\n")
        self.git("add", "PROJECT-CONFIG.md")
        self.git("commit", "-qm", "broken config")
        self.separate()
        self.cli("start", self.kind_plan("문서", "fix"), "notes")

    def test_a_config_without_core_features_ignores_its_situations(self):
        self.separate()
        self.commit_config("# 예시\n\n## 계획 때 답할 상황\n\n- 알림 순서:\n")
        self.assertNotIn("새 계획 규칙", self.cli("start", self.plan, "order"))
        self.assertFalse({"core", "situations"}.intersection(self.record(self.plan)))

    def test_bytes_that_are_not_utf8_outside_the_sections_keep_the_project_as_it_was(self):
        self.separate()
        self.skip_hooks(b"\xff\xfe\n# example\n")
        self.assertNotIn("새 계획 규칙", self.cli("start", self.plan, "order"))
        self.cli("release", self.plan)
        self.skip_hooks(b"\xff\xfe\n" + CONFIG.encode())
        self.assertIn("gate.py situations", self.cli("start", self.plan, "order", ok=False))

    def test_every_list_line_in_a_read_section_names_an_entry(self):
        self.separate()
        for line in ("- 가림 — 기준", "-   : 기준"):
            with self.subTest(line=line):
                self.assertIn(f"'{line}' 줄을", self.commit_config(CONFIG + line + "\n", ok=False))
                self.git("-c", "core.hooksPath=unused", "commit", "-qm", "test setup")
                self.assertIn(f"'{line}' 줄을", self.cli("start", self.plan, "order", ok=False))
        self.commit_config(CONFIG + "  - 하위 목록은 읽지 않는다\n설명 문단도 읽지 않는다.\n")
        base = self.plan.read_text()
        self.plan.write_text(base + self.situations() + "- 메모처럼 적은 줄\n")
        self.assertIn("'- 메모처럼 적은 줄' 줄을", self.cli("start", self.plan, "order", ok=False))
        self.plan.write_text(base + self.situations() + "  - 하위 목록\n문단\n")
        self.cli("start", self.plan, "order")

    def test_released_plans_keep_the_rules_of_their_last_commit(self):
        self.separate()
        self.commit_task(self.plan, "first")
        self.cli("release", self.plan)
        self.commit_config(CONFIG + NOTICE)
        self.assertNotIn("새 계획 규칙", self.cli("start", self.plan, "order"))
        self.assertNotIn("core", self.record(self.plan))
        new = self.kind_plan("기능", "new")
        new.write_text(new.read_text() + self.situations())
        self.commit_files(new, {"fresh": "first", "order_test": "def shows_order(): pass\n"})
        self.cli("release", new)
        self.commit_config(CONFIG + NOTICE.replace("알림 순서", "알림 정렬"))
        self.cli("start", new, "fresh")
        self.assertIn("알림 순서", self.record(new)["situations"])
        new.write_text(new.read_text().replace("- 알림 순서:", "- 알림 정렬:"))
        self.assertIn("알림 순서 줄을 채우세요", self.cli("start", new, "fresh", ok=False))

    def test_confirmation_tests_name_one_path_and_one_test(self):
        self.enable()
        base = self.plan.read_text()
        lead = "정함. 주문을 열면 금액이 보인다(요청 원문). 확인 시험 "
        for test in ("order_test.py::.", "`order_test.py::shows_order`", "`order_test.py`::shows_order",
                     "order_test.py::OrderTest::test_shows",
                     "tests/./order_test.py::shows", "tests//order_test.py::shows"):
            with self.subTest(test=test):
                self.plan.write_text(base + self.situations(**{"주된 흐름": lead + test}))
                error = self.cli("start", self.plan, "order", ok=False)
                self.assertIn(f"상황 '주된 흐름'의 확인 시험 '{test}'은", error)
                self.assertIn("시험 이름은 파일에 그대로 있는 이름 하나를 역따옴표 없이 적습니다", error)
        value = "정함. `OrderView`가 주문 금액을 보인다(요청 원문). 확인 시험 order_test.py::shows_order."
        self.plan.write_text(base + self.situations(**{"주된 흐름": value}))
        tip = self.commit_files(self.plan, {"order": "first", "order_test.py": "def shows_order(): pass\n"})
        self.close(self.plan, tip)
        self.core_verdict(self.plan)
        self.assertIn(tip[:12], self.cli("finish", self.plan))

    def test_finish_finds_each_recorded_test_by_its_whole_name_in_the_plans_last_commit(self):
        self.enable()
        self.plan.write_text(self.plan.read_text() + self.situations(
            **{"주된 흐름": DECIDED + " 확인 시험 order_test::hides_other"}))
        other = self.other_plan()
        both = "def shows_order(): pass\ndef hides_other(): pass\n"
        tip = self.commit_files(self.plan, {"order": "first"})
        self.commit_files(other, {"order_test": both})
        self.close(self.plan, tip)
        self.core_verdict(self.plan)
        self.assertIn(f"order_test::shows_order이 {tip[:12]} 커밋에 없습니다", self.cli("finish", self.plan, ok=False))
        for missing, content in (("shows_order", "def test_shows_order(): pass\ndef hides_other(): pass\n"),
                                 ("hides_other", "def shows_order(): pass\n"), ("", both)):
            with self.subTest(content=content):
                tip = self.commit_files(self.plan, {"order_test": content})
                self.reclose(self.plan, tip)
                output = self.cli("finish", self.plan, ok=not missing)
                self.assertIn(f"order_test::{missing}이 {tip[:12]} 커밋에 없습니다" if missing else tip[:12], output)

    def test_stop_reminds_until_the_recorded_tests_are_committed(self):
        self.enable()
        self.plan.write_text(self.plan.read_text() + self.situations())
        self.close(self.plan, self.base)
        self.core_verdict(self.plan)
        for path, content, blocked in (("order", "first", True), ("order_test", "def shows_order(): pass\n", False)):
            with self.subTest(path=path):
                self.cli("start", self.plan, path)
                self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.repo / path)})
                self.reclose(self.plan, self.commit_files(self.plan, {path: content}))
                result = self.event("Stop")
                if blocked:
                    self.assertEqual(result.get("decision"), "block", result)
                else:
                    self.assertEqual(result, {})

    def test_a_test_file_with_bytes_that_are_not_utf8_still_holds_the_name(self):
        self.enable()
        self.plan.write_text(self.plan.read_text() + self.situations())
        self.skip_hooks(b"# \xff\xfe\ndef shows_order(): pass\n", "order_test")
        tip = self.commit_files(self.plan, {"order": "first"})
        self.close(self.plan, tip)
        self.core_verdict(self.plan)
        self.assertIn(tip[:12], self.cli("finish", self.plan))

    def test_only_new_plans_that_need_it_and_the_situations_command_read_the_config(self):
        self.separate()
        self.commit_task(self.plan, "first")
        self.commit_config(CONFIG)
        read = "HEAD:PROJECT-CONFIG.md"
        fresh = self.kind_plan("기능", "fresh")
        fresh.write_text(fresh.read_text() + self.situations())
        for args, count in (((self.plan, "order"), 0), ((self.kind_plan("문서", "notes"), "notes"), 0),
                            ((self.kind_plan("도구", "tooling"), "tooling"), 0), ((fresh, "fresh"), 1)):
            with self.subTest(plan=args[0]):
                self.assertEqual(self.git_calls("start", *args, only=read), count)
        self.assertEqual(self.git_calls("situations", only=read), 1)

    def raw_commit(self, message, *names, content="x"):
        """훅 없이 message(바이트) 제목의 커밋을 만들고 names(바이트) 이름의 파일을 content로 둔다. 새 커밋 해시를 돌려준다."""
        blob = self.git("hash-object", "-w", "--stdin", data=content)
        for name in names:
            subprocess.run([b"git", b"update-index", b"--add", b"--cacheinfo", b"100644," + blob.encode() + b"," + name],
                           cwd=self.repo, env=self.env, check=True)
        tree = self.git("write-tree")
        body = (f"tree {tree}\nparent {self.git('rev-parse', 'HEAD')}\n"
                "author t <t@example.com> 0 +0000\ncommitter t <t@example.com> 0 +0000\n\n").encode() + message + b"\n"
        commit = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], input=body, cwd=self.repo,
                                env=self.env, capture_output=True, check=True).stdout.decode().strip()
        self.git("update-ref", "refs/heads/main", commit)
        return commit

    def commit_as_before(self, plan, title, *names, content="x"):
        """앞 판의 검사를 거쳐 커밋했을 plan의 커밋과 기록을 남긴다. 지금 판이 막는 제어 문자의 제목과 이름을 쓰므로
        훅 없이 커밋하고, 그때 pre-commit이 남겼을 기록은 같은 함수로 만든다. 새 커밋 해시를 돌려준다."""
        heading = "커밋 점검 " + hashlib.sha256("\0".join((title, *names)).encode()).hexdigest()
        self.append(plan, f"\n## {heading}\n- 커밋 제목: {title}\n- 합의한 변경: 주문을 바꿨다.\n")
        task = {**self.record(plan), "paths": sorted(names)}
        parent = self.git("rev-parse", "HEAD")
        commit = self.raw_commit(title.encode(), *(name.encode() for name in names), content=content)
        proof = self.repo / ".git/app-develop/proofs" / f"{parent}-{self.git('rev-parse', commit + '^{tree}')}.json"
        proof.write_text(json.dumps({**task, "review": load_gate().review_commit(task, heading)}, ensure_ascii=False))
        return commit

    def test_a_separator_in_a_later_title_still_reads_the_history(self):
        self.separate()
        other = self.other_plan()
        self.close(self.plan, self.commit_task(self.plan, "first"))
        self.cli("start", other, "other")
        self.commit_as_before(other, "[기능] 주문을 a\x1eb로 바꾼다", "other")
        self.assertIn("완료 기록 확인", self.cli("finish", self.plan))
        self.assertIn(str(other), self.cli("status"))
        self.change_criteria(self.plan)
        self.assertIn("커밋한 계획의 작업 기준이 커밋 때와 다릅니다", self.cli("status"))

    def test_a_separator_in_a_later_file_name_keeps_the_whole_file_set(self):
        self.separate()
        other = self.other_plan()
        self.close(self.plan, self.commit_task(self.plan, "first"))
        self.cli("start", other, "other")
        self.commit_as_before(other, "[기능] 구분 문자가 든 파일만 바꾼다", "a\x1eb", content="only")
        self.assertIn("완료 기록 확인", self.cli("finish", self.plan))
        self.commit_as_before(other, "[기능] 주문도 함께 바꾼다", "a\x1eb", "order", content="both")
        self.assertIn("이후 다른 작업이 같은 파일을 바꿨습니다", self.cli("finish", self.plan, ok=False))

    def test_bytes_that_are_not_utf8_in_earlier_names_and_titles_keep_registration(self):
        self.separate()
        other = self.other_plan()
        self.commit_task(other, "first", path="other")
        self.change_criteria(other)
        for message, names in ((b"raw \xff title", ()), (b"external with a raw name", (b"bad\xffname",))):
            with self.subTest(message=message):
                self.raw_commit(message, *names)
                self.cli("start", self.plan, "order")
                status = self.cli("status")
                self.assertIn(str(self.plan), status)
                self.assertIn("커밋한 계획의 작업 기준이 커밋 때와 다릅니다. 이 계획은 고치지 말고 바뀐 목적은 새 계획 폴더에서 "
                              "다루세요. " + str(other), status)
                self.cli("release", self.plan)

    def test_a_title_or_names_that_forge_a_record_stop_with_an_unreadable_history(self):
        self.separate()
        self.commit_task(self.plan, "first")
        tip = self.commit_task(self.plan, "second", path="+order")
        self.close(self.plan, tip)
        forged = b"0\x1e" + b"a" * 40
        lookalikes = (b"0" + b"1" * 39, b"1" + b"2" * 39)
        for message, names in ((forged, ()), (b"only name", (forged,)),
                               (b"names after", (forged, *lookalikes, b"2subject", b"order")),
                               (b"names last", (b"+order", forged, *lookalikes, b"2subject"))):
            with self.subTest(message=message):
                self.git("update-ref", "refs/heads/main", tip)
                self.git("read-tree", tip)
                commit = self.raw_commit(message, *names)
                error = self.cli("finish", self.plan, ok=False)
                self.assertIn("이력을 읽지 못했습니다", error)
                if message == forged:
                    self.assertIn(f"{commit[:12]} 커밋의 제목이나 파일 이름에", error)

    def test_sha256_repositories_split_records_by_their_own_hash_length(self):
        probe = subprocess.run(["git", "init", "-q", "--object-format=sha256", str(self.root / "probe")],
                               env=self.env, capture_output=True)
        if probe.returncode:
            self.skipTest("설치된 git이 SHA-256 저장소를 만들지 못한다.")
        self.make_repo("sha256", "sha256-remote", "--object-format=sha256")
        self.separate()
        other = self.other_plan()
        tip = self.commit_task(self.plan, "first")
        self.assertEqual(len(tip), 64)
        self.close(self.plan, tip)
        self.cli("start", other, "other")
        self.assertIn(tip[:12], self.cli("finish", self.plan))
        self.assertIn(str(other), self.cli("status"))
        self.change_criteria(self.plan)
        self.assertIn("커밋한 계획의 작업 기준이 커밋 때와 다릅니다", self.cli("status"))

    def test_history_outside_the_installed_range_is_checked_one_commit_at_a_time(self):
        raw = self.raw_commit(b"raw \xff title")
        self.git("-c", "core.hooksPath=unused", "commit", "--allow-empty", "-qm", "before install")
        (self.repo / ".git/app-develop/project.json").unlink()
        self.separate()
        self.close(self.plan, self.commit_task(self.plan, "first"))
        orphan = self.git("commit-tree", "HEAD^{tree}", "-m", "orphan")
        merged = "검증하지 않은 이력이나 병합 커밋이 포함됐습니다."
        for head, error in ((orphan, merged), (self.base, merged), (raw, "검증 기록이 없는 커밋이 포함됐습니다. " + raw[:12])):
            with self.subTest(head=head):
                self.git("update-ref", "refs/heads/main", head)
                self.assertIn(error, self.cli("finish", self.plan, ok=False))

    def test_placeholders_with_trailing_marks_or_slots_are_still_placeholders(self):
        placeholder = load_gate().placeholder
        for value in ("미확인.", "미확인!", "미확인?", "미확인…", "미정。", "미확인 .", "TODO.", "tbd", "TBD.", "없음.", "N/A.",
                      "<근거>.", "TODO：", "TODO: 나중에", " 미확인 ", "{동작과 출처}", "<근거> <출처>", "{근거}. {출처}", "{{근거}}",
                      "<근거> TODO <출처>", "<b>미확인</b>", "TODO <나중에>", "", "TODO", "TBD: 나중에 적는다", "todo： 뒤에",
                      "-", "...", "<근거>. 미확인 <출처>", "<b>TODO. 미정</b>", "미정, 추후", "<TODO: 근거>", "<TODO:근거>",
                      "<note: 미확인>", "보류", "해당 없음", "<" * 4 + "근거" + ">" * 4):
            with self.subTest(value=value):
                self.assertTrue(placeholder(value))
        for value in ("todo 목록 화면은 그대로다", "TODO 나중에", "TBD 표기는 없다", "합계가 2회 모두 같다.", "화면을 바꾸지 않아 영향 없음.",
                      "<b>합계가 2회 모두 같다</b>", "{a}보다 {b}가 낮다", "<Foo> 컴포넌트가 그대로다", "{3ms} → <5ms>",
                      "a < b 이고 c > d", "-5도에서도 가린다", "todo 목록 화면은 바꾸지 않는다", "TBD 상태 칸이 전후 같다",
                      "-1초 차이 안이다", "…중략 뒤 10건이 같다", "결제 화면을 바꾸지 않아 영향 없음.", "미확인 경로 없음.",
                      "없음 (측정 전)", "계정 전환 뒤 주문 금액 10건이 전후 같다.", "문제없음을 확인했다", "TODO : 나중에",
                      "<https://example.org/card>.", "<https://example.org/card>", "<mailto:a@example.org> 답장"):
            with self.subTest(value=value):
                self.assertFalse(placeholder(value))
        # 자리를 되풀이해 지우거나 낱말과 문장부호를 한 정규식으로 받으면 시간이 길이의 제곱으로 는다.
        for value in ("." * 64000 + "x", "<" * 64000 + "x" + ">" * 64000, " " * 64000 + "x"):
            with self.subTest(length=len(value)):
                started = time.perf_counter()
                placeholder(value)
                self.assertLess(time.perf_counter() - started, 0.5)
        for purpose in ("<b>굵은 글</b>", "-", "..."):
            with self.subTest(purpose=purpose):
                self.plan.write_text(BRIEF.replace("목적: 알림을 놓쳐도 주문 내역을 다시 확인한다.", "목적: " + purpose))
                self.assertIn("'목적'에 실제 내용이 필요합니다", self.cli("start", self.plan, "order", ok=False))

    def rewrite_situations(self, plan, **values):
        """plan의 커밋 기록과 계획 글의 상황 값을 values로 바꾼다. 앞 판이 받은 값이 커밋 기록에 남은 상태다."""
        for proof in (self.repo / ".git/app-develop/proofs").glob("*.json"):
            record = json.loads(proof.read_text())
            if record["plan"] == str(plan):
                record["situations"].update(values)
                proof.write_text(json.dumps(record, ensure_ascii=False))
        text = plan.read_text()
        for name, value in values.items():
            text = re.sub(rf"^- {re.escape(name)}: .*$", lambda _: f"- {name}: {value}", text, flags=re.M)
        plan.write_text(text)

    def test_committed_situation_values_are_not_rechecked_for_their_form(self):
        self.enable()
        names = [line[2:].partition(":")[0] for line in self.cli("situations").splitlines() if line.startswith("- ")]
        self.plan.write_text(self.plan.read_text() + self.situations())
        tip = self.commit_files(self.plan, {"order": "first", "order_test": "def shows_order(): pass\n"})
        self.close(self.plan, tip)
        self.core_verdict(self.plan)
        self.rewrite_situations(self.plan, **{names[1]: "영향 없음. 미확인."})
        self.assertIn(tip[:12], self.cli("finish", self.plan))
        lead = "정함. 주문을 열면 금액이 보인다(요청 원문). 확인 시험 "
        for test, kept in (("order_test::", False), ("order_test::missing", False),
                           ("order_test :: shows_order  확인 실기기 홈 버튼을 누르고 돌아온다", True)):
            with self.subTest(test=test):
                self.rewrite_situations(self.plan, **{names[0]: lead + test})
                output = self.cli("finish", self.plan, ok=kept)
                self.assertIn(tip[:12] if kept else "커밋에 없습니다", output)

    def test_a_handed_over_parent_is_not_rechecked_for_the_form_of_its_recorded_values(self):
        self.enable()
        names = [line[2:].partition(":")[0] for line in self.cli("situations").splitlines() if line.startswith("- ")]
        parent = self.plan
        child = self.root / "child/plan.md"
        child.parent.mkdir()
        parent.write_text(parent.read_text() + self.situations())
        child.write_text(parent.read_text())
        last = self.commit_files(parent, {"order": "parent", "order_test": "def shows_order(): pass\n"})
        self.rewrite_situations(parent, **{names[1]: "영향 없음. 미확인."})
        self.hand_over(parent, child, last)
        tip = self.commit_files(child, {"order": "child"})
        self.close(child, tip)
        self.core_verdict(child)
        self.assertIn(last[:12], self.cli("finish", parent))

    def test_a_two_step_handover_reads_only_the_device_check_of_the_middle_plan(self):
        self.separate()
        a = self.plan
        a.write_text(a.read_text().replace("실기기 확인: 해당 없음", "실기기 확인: 필요"))
        b = self.root / "child/plan.md"
        c = self.root / "child/grand/plan.md"
        c.parent.mkdir(parents=True)
        b.write_text(a.read_text())
        c.write_text(a.read_text())
        last_a = self.commit_task(a, "parent")
        last_b = self.commit_task(b, "child")
        tip_c = self.commit_task(c, "grand")
        self.close(c, tip_c, "통과")
        self.hand_over(b, c, last_b)
        self.hand_over(a, b, last_a)
        text = b.read_text()
        b.write_text(text.replace("결정 대기: 없음", "결정 대기: 문구 선택"))
        self.assertIn(last_a[:12], self.cli("finish", a))
        b.write_text(text.replace("실기기 확인: 필요", "실기기 확인: 해당 없음"))
        self.assertIn("이어받은 계획도 실기기 확인을 마쳐야 합니다", self.cli("finish", a, ok=False))

    def test_a_bug_chain_closed_on_test_evidence_pushes_and_stops_quietly(self):
        a = self.root / "bug/plan.md"
        b = a.parent / "child/plan.md"
        c = b.parent / "grand/plan.md"
        c.parent.mkdir(parents=True)
        for plan in (a, b, c):
            self.device_bug(plan)
        self.cli("start", a, "bug_a")
        self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.repo / "bug_a")})
        marker, = (self.repo / ".git/app-develop").glob("session-*")
        edits = marker.read_text()
        last_a = self.commit_files(a, {"bug_a": "parent"}, "버그")
        last_b = self.commit_files(b, {"bug_b": "child"}, "버그")
        tip_c = self.commit_files(c, {"bug_c": REGRESSION}, "버그")
        self.close_by_tests(c, tip_c, **{"수정 전 실패 시험": "bug_c::rejects_other_account"})
        self.close(b, last_b, "통과")
        self.hand_over(b, c, last_b)
        self.hand_over(a, b, last_a)
        self.approve(c)
        self.git("push", "origin", "main")
        self.assertEqual(self.event("Stop"), {})
        log = c.with_name("review-log.md")
        log.write_text(re.sub(r"^- 수정 전 실패 시험: .*\n", "", log.read_text(), flags=re.M))
        marker.write_text(edits)
        self.assertEqual(self.event("Stop").get("decision"), "block")

    def sign_commits(self):
        """ssh 키로 커밋에 서명하고 git log와 git show가 서명 검사 결과를 출력하게 둔다."""
        key = self.root / "signing"
        made = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(key)],
                              capture_output=True)
        if made.returncode:
            self.skipTest("ssh-keygen으로 서명 키를 만들지 못한다.")
        signers = self.root / "allowed-signers"
        signers.write_text("test@example.com " + key.with_name("signing.pub").read_text())
        for name, value in (("gpg.format", "ssh"), ("user.signingkey", str(key)), ("gpg.ssh.allowedSignersFile", str(signers)),
                            ("commit.gpgsign", "true"), ("log.showSignature", "true")):
            self.git("config", name, value)

    def test_signed_commits_read_the_same_history_when_git_shows_signatures(self):
        self.separate()
        self.sign_commits()
        other = self.other_plan()
        tip = self.commit_task(self.plan, "first")
        self.assertIn("signature", self.git("log", "-1", "--format=%H"))
        self.close(self.plan, tip)
        self.cli("start", other, "order")
        self.assertIn(tip[:12], self.cli("finish", self.plan))
        self.assertIn(str(other), self.cli("status"))
        self.git("push", "origin", "main")

    def test_text_before_the_first_record_names_the_git_setting(self):
        gate = load_gate()
        gate.raw_git = lambda *args: 'Good "git" signature for test@example.com\n\x1e' + "a" * 40 + "\0\0" + "b" * 40 + "\0제목\0\0"
        with self.assertRaises(ValueError) as caught:
            gate.history("c" * 40)
        self.assertIn("log.showSignature", str(caught.exception))
        self.assertIn('Good "git" signature', str(caught.exception))

    def test_control_characters_in_new_names_and_titles_are_refused_but_earlier_records_close(self):
        self.separate()
        self.assertIn("제어 문자", self.cli("start", self.plan, "a\x1eb", ok=False))
        named = "주문 목록 🧾.txt"
        self.cli("start", self.plan, "order", named)
        self.source.write_text("changed")
        (self.repo / named).write_text("목록")
        self.git("add", "order", named)
        heading = next(line for line in self.cli("inspect", self.plan).splitlines() if line.startswith("## 커밋 점검 "))
        for title in ("[기능] 주문을 a\x1eb로 바꾼다", "[기능] 주문\t금액을 보인다", "[기능] 주문\x7f금액을 보인다",
                      "[기능] 주문 목록 🧾을 보인다"):
            with self.subTest(title=title):
                self.review.write_text(f"{heading}\n- 커밋 제목: {title}\n- 합의한 변경: 주문 목록을 바꿨다.\n")
                refused = CONTROL_CHARACTER.search(title)
                output = self.git("commit", "-qm", title, ok=not refused)
                if refused:
                    self.assertIn("제어 문자", output)
        tab = "[기능] 주문\t금액을 보인다"
        earlier = self.commit_as_before(self.plan, tab, "order", content="earlier")
        self.close(self.plan, earlier)
        self.assertIn(earlier[:12], self.cli("finish", self.plan))
        self.git("push", "origin", "main")
        self.cli("start", self.plan, "order")
        self.source.write_text("later")
        self.git("add", "order")
        heading = next(line for line in self.cli("inspect", self.plan).splitlines() if line.startswith("## 커밋 점검 "))
        self.append(self.plan, f"\n{heading}\n- 커밋 제목: {tab}\n- 합의한 변경: 주문을 다시 바꿨다.\n")
        self.assertIn("제어 문자", self.git("commit", "-qm", tab, ok=False))

    def test_an_installed_repo_refuses_control_characters_in_new_names_and_tracked_names_that_break_the_history(self):
        self.plain_repo()
        tracked = "dir/\x08name.yaml"
        (self.repo / "dir").mkdir()
        (self.repo / tracked).write_text("a: 1\n")
        self.git("add", tracked)
        self.git("commit", "-qm", "추적 파일")
        self.cli("start", self.plan, tracked, "dir/\x08new.yaml")
        self.assertEqual(self.event("PreToolUse", tool_name="Edit", tool_input={"file_path": str(self.repo / tracked)}), {})
        self.make_repo("installed", "installed-remote")
        crafted = "x\x1e" + "a" * 40
        self.raw_commit(b"tracked", b"a\tb", b"g\x1eh", b"e\tf/inside", crafted.encode())
        # make_repo가 이미 설치했으므로 설정을 지우고 다시 설치해 위 커밋을 설치 전 이력으로 둔다.
        (self.repo / ".git/app-develop/project.json").unlink()
        self.separate()
        self.cli("start", self.plan, "a\tb", "g\x1eh")
        self.cli("release", self.plan)
        for name in ("c\td", "c\x1ed", "e\tf"):
            with self.subTest(name=name):
                self.assertIn("제어 문자가 있습니다", self.cli("start", self.plan, name, ok=False))
        self.assertIn("0x1E와 해시 꼴", self.cli("start", self.plan, crafted, ok=False))

    def test_config_sections_read_names_and_list_marks_like_markdown(self):
        entries = load_gate().entries

        def read(lines, heading="핵심 기능"):
            return entries(f"## {heading}\n\n" + "".join(line + "\n" for line in lines), heading, "설정", marks=True)

        self.assertEqual(read(["- 결제: 10:30 기준", "- 주된 흐름: 정함. 결제： 10:30 기준", "- \u00a0이름: 값", "-- 이름: 값",
                               "  - 하위 목록: 값", "\t- 메모: 값", " -5도: 정상", " -> 다음: 참고"]),
                         {"결제": "10:30 기준", "주된 흐름": "정함. 결제： 10:30 기준", "이름": "값"})
        for line in ("- 결제： 10:30 기준", "- 결제： 링크 https://example.org"):
            with self.subTest(line=line):
                with self.assertRaisesRegex(ValueError, f"'{line}' 줄을 '- 이름: 값' 꼴로 고치세요. 쌍점은 전각"):
                    read([line])

    def config_error(self, text):
        """text를 HEAD의 PROJECT-CONFIG.md로 읽은 오류 글. 읽히면 빈 글이다."""
        gate = load_gate()
        gate.revision_text = lambda spec: text
        try:
            gate.committed_config("HEAD")
        except ValueError as error:
            return str(error)
        return ""

    def test_blocks_comments_and_html_up_to_the_end_of_the_two_sections_are_refused(self):
        section = "## 핵심 기능\n\n- 결제: 기준\n"
        before = (("```\n코드\n```\n", 1), ("~~~\n코드\n~~~\n", 1), ("문단\n\n```\n```\n\n문단\n", 3),
                  ("- 항목\n\n  ```\n  코드\n```\n", 3), ("    ```\n", 1), ("<!-- 메모 -->\n", 1), ("- <!-- 메모\n", 1),
                  ("> <!--\n", 1), ("<div><!--\n", 1), ("<details>\n", 1), ("<pre>\n", 1), ("</div>\n", 1),
                  ("  <details>\n", 1), ('<?xml version="1.0"?>\n', 1), ("<!DOCTYPE html>\n", 1),
                  ("- ~~~sh\n  echo ok\n  ~~~\n", 3))
        inside = (("```\n", 4), ("> <!--\n", 4), ("- 주문: 기준 <!-- 메모 -->\n", 4), ("<pre>\n", 4))
        cases = [(text + "\n" + section, line, "핵심 기능") for text, line in before]
        cases += [(section + text + "- 주문: 기준\n", line, "핵심 기능") for text, line in inside]
        later = "\n## 예시\n\n```\n코드\n```\n\n## 계획 때 답할 상황\n\n- 알림 순서: 질문\n"
        cases.append((section + later, 7, "계획 때 답할 상황"))
        for text, line, heading in cases:
            with self.subTest(text=text):
                error = self.config_error(text)
                self.assertIn(f"'## {heading}': {line}줄에 코드 블록 표시", error)
                self.assertIn("앞에 두고", error)
        self.assertEqual(self.config_error("## 핵심 기능\n" + later), "")

    def test_config_reads_as_before_when_blocks_comments_and_html_come_after_the_two_sections(self):
        sections = "## 핵심 기능\n\n- 결제: A --> B\n- 비교: a < b\n\n## 계획 때 답할 상황\n\n- 알림 순서: 질문\n"
        read = {"core": {"결제": "A --> B", "비교": "a < b"}, "situations": {"알림 순서": "질문"}}
        policy = "\n## 정책\n\n문단.\n\n```\n<!--\n<details>\n```\n"
        for before in ("", "```git status``` 결과\n", "    <details> 들여 쓴 메모\n", "본문 a <b> c\n", "<5ms 응답을 목표로 한다\n",
                       "# 프로젝트\n\n## 소개\n\n앱이 하는 일.\n\n## 범위\n\n두 화면만 다룬다.\n"):
            with self.subTest(before=before):
                gate = load_gate()
                gate.revision_text = lambda spec, text=before + "\n" + sections + policy: text
                self.assertEqual(gate.committed_config("HEAD"), read)

    def test_a_boundary_line_before_or_in_a_section_stops_the_commit_and_new_plans(self):
        self.separate()
        self.plan.write_text(self.plan.read_text() + self.situations())
        for config in ("```markdown\n## 핵심 기능\n\n- 주문 표시: 기준\n```\n",
                       CONFIG + "\n## 다음\n\n```\n## 계획 때 답할 상황\n\n- 알림 순서: 질문\n```\n"):
            with self.subTest(config=config):
                self.assertIn("앞에 두고", self.commit_config(config, ok=False))
                self.skip_hooks(config)
                output = self.cli("start", self.plan, "order", ok=False)
                self.assertIn("앞에 두고", output)
                self.assertIn("문서 계획을 등록해", output)
                self.skip_hooks("# 예시\n")

    def test_a_verdict_section_may_hold_other_list_marks_and_code_blocks(self):
        self.enable()
        self.plan.write_text(self.plan.read_text() + self.situations())
        tip = self.commit_files(self.plan, {"order": "first", "order_test": "def shows_order(): pass\n"})
        self.close(self.plan, tip)
        self.core_verdict(self.plan)
        self.append(self.plan, "* 참고: 전후 녹화는 계획 폴더에 있다\n```\n주문 표시 10건 같음\n```\n")
        self.assertIn(tip[:12], self.cli("finish", self.plan))

    def test_a_config_that_starts_with_a_bom_is_read(self):
        self.separate()
        bom = "\ufeff## 핵심 기능\n\n"
        self.assertIn("'* 주문 표시: 기준' 줄이 있습니다", self.commit_config(bom + "* 주문 표시: 기준\n", ok=False))
        self.skip_hooks(bom + "- 주문 표시: 기준\n")
        self.assertIn("'## 상황 점검'", self.cli("start", self.plan, "order", ok=False))
        self.plan.write_text(self.plan.read_text() + self.situations())
        self.skip_hooks("\ufeffdef shows_order(): pass\n", "order_test")
        tip = self.commit_files(self.plan, {"order": "first"})
        self.close(self.plan, tip)
        self.core_verdict(self.plan)
        self.assertIn(tip[:12], self.cli("finish", self.plan))

    def test_a_broken_config_in_head_or_only_in_the_index_is_caught(self):
        self.separate()
        heading = "# 예시\n\n## 핵심 기능\n\n"
        self.skip_hooks(heading + "* 주문 표시: 기준\n")
        output = self.cli("start", self.plan, "order", ok=False)
        self.assertIn("'* 주문 표시: 기준' 줄이 있습니다", output)
        self.assertIn("문서 계획을 등록해", output)
        self.skip_hooks("# 예시\n")
        plan = self.root / "config/plan.md"
        plan.parent.mkdir()
        plan.write_text(BRIEF.replace("작업 종류: 기능", "작업 종류: 문서"))
        self.cli("start", plan, "PROJECT-CONFIG.md")
        config = self.repo / "PROJECT-CONFIG.md"
        config.write_text(heading + "* 주문 표시: 기준\n")
        self.git("add", "PROJECT-CONFIG.md")
        config.write_text(CONFIG)
        heading_line = next(line for line in self.cli("inspect", plan).splitlines() if line.startswith("## 커밋 점검 "))
        self.append(plan, f"\n{heading_line}\n- 커밋 제목: [문서] 프로젝트 설정을 바꾼다\n- 문서 범위: 설정 파일만 바꿨다.\n")
        self.assertIn("'* 주문 표시: 기준' 줄이 있습니다", self.git("commit", "-qm", "[문서] 프로젝트 설정을 바꾼다", ok=False))

    def test_registering_a_feature_plan_reads_the_branch_as_often_as_a_document_plan(self):
        self.enable()
        feature = self.kind_plan("기능", "feature")
        feature.write_text(feature.read_text() + self.situations())
        counts = [self.git_calls("start", plan, path, only="branch --show-current")
                  for plan, path in ((self.kind_plan("문서", "notes"), "notes"), (feature, "feature"))]
        self.assertEqual(counts, [BRANCH_READS, BRANCH_READS])

    def test_a_new_plan_answers_the_structure_line_with_a_reason_or_an_approval(self):
        self.separate()
        base = self.plan.read_text()
        for line in ("", "- 구조 결정: 영향 없음\n", "- 구조 결정: 영향 없음 계정 확인은 그대로다.\n", "- 구조 결정: 영향 없음. 미정\n", "- 구조 결정: 승인.\n",
                     "- 구조 결정: 주문 화면이 상태를 갖는다.\n"):
            with self.subTest(line=line):
                self.plan.write_text(base.replace(UNCHANGED, line))
                self.assertIn("구조 결정", self.cli("start", self.plan, "order", ok=False))
        self.plan.write_text(base.replace(UNCHANGED, "- 구조 결정: 승인. 마지막 주문은 조회가 갖는다(10:20 답).\n"))
        self.cli("start", self.plan, "order")

    def test_only_new_code_plans_need_the_structure_line(self):
        self.separate()
        without = self.plan.read_text().replace(UNCHANGED, "")
        for kind, needed in (("도구", True), ("문서", False)):
            with self.subTest(kind=kind):
                plan = self.kind_plan(kind, kind)
                plan.write_text(plan.read_text().replace(UNCHANGED, ""))
                self.assertEqual("구조 결정" in self.cli("start", plan, kind, ok=not needed), needed)
        self.commit_config(SIGNALS)
        old = self.kind_plan("기능", "old")
        self.cli("start", old, "order")
        record = self.repo / ".git/app-develop/tasks" / (hashlib.sha256(str(old).encode()).hexdigest() + ".json")
        saved = self.record(old)
        gate = load_gate()
        old.write_text(without)
        del saved["구조 결정"]
        saved["design"] = gate.design(old, "기능", False)
        record.write_text(json.dumps(saved))
        edit = dict(tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.assertEqual(self.event("PreToolUse", **edit), {})
        self.commit_task(old, "state first")
        (self.repo / "src").mkdir()
        self.cli("start", old, "src/a.py")
        (self.repo / "src/a.py").write_text("state first\n")
        self.git("add", "src/a.py")
        self.assertNotIn("구조 신호", self.cli("inspect", old))
        self.git("rm", "-qf", "src/a.py")
        self.cli("release", old)
        self.cli("start", old, "order")
        self.assertNotIn("구조 결정", self.record(old))

    def test_a_changed_structure_line_blocks_edits_until_registered_again(self):
        self.separate()
        self.cli("start", self.plan, "order")
        self.plan.write_text(self.plan.read_text().replace(UNCHANGED, "- 구조 결정: 승인. 조회가 주문을 갖는다(10:20 답).\n"))
        edit = dict(tool_name="Edit", tool_input={"file_path": str(self.source)})
        self.assertEqual(self.event("PreToolUse", **edit)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.cli("start", self.plan, "order")
        self.assertEqual(self.event("PreToolUse", **edit), {})

    def test_inspection_reports_new_structure_names_without_blocking_the_commit(self):
        self.separate()
        self.commit_config(SIGNALS)
        first = self.git("rev-parse", "HEAD")
        self.assertNotIn("구조 신호", self.signal_commit({"order": "state old\n", "notes": "state memo\n"}))
        moved = self.signal_commit({"order": "x\n", "src/a.py": "state old\nstate last\nport load\n",
                                    "src/b.py": "state memo\n-- state fake\ndiff --git a/src/c.py b/src/c.py\nstate tail\n",
                                    "src/c.pyc": "state skipped\n", "src/port name.py": "x\n"})
        self.assertIn("구조 신호: 상태 last, memo, old, tail; 입구 port load\n계획의 구조 결정: 영향 없음.", moved)
        self.assertNotIn("구조 신호", self.signal_commit({"src/a.py": "port load\n", "src/b.py": "state last\nstate old\n"}))
        self.signal_commit({"src/a.py": "port load\nport save\n"})
        listed = self.cli("signals", first).splitlines()
        self.assertEqual([listed[1], listed[4]], ["  구조 신호: 상태 last, memo, old, tail; 입구 port load",
                                                  "  구조 신호: 입구 port save"])
        self.assertIn("영향 없음. 계정 확인은", listed[2])

    def test_a_file_that_became_a_link_does_not_shift_the_signals_of_later_files(self):
        self.separate()
        self.commit_config(SIGNALS)
        self.signal_commit({"src/a.py": "state old\n", "src/b.py": "x\n"})
        self.cli("start", self.plan, "src/a.py", "src/b.py")
        (self.repo / "src/a.py").unlink()
        (self.repo / "src/a.py").symlink_to("b.py")
        (self.repo / "src/b.py").write_text("state last\n")
        self.git("add", "src/a.py", "src/b.py")
        self.assertIn("구조 신호: 상태 last\n", self.cli("inspect", self.plan))

    def test_unreadable_signals_warn_without_blocking_the_commit(self):
        self.separate()
        (self.repo / "PROJECT-CONFIG.md").write_text("# 예시\n\n## 구조 신호\n\n- 상태와 port를 본다\n")
        self.git("add", "PROJECT-CONFIG.md")
        self.git("-c", "core.hooksPath=unused", "commit", "-qm", "test setup")
        self.assertIn("구조 신호를 읽지 못했습니다", self.signal_commit({"order": "first\n"}))

    def signal_commit(self, files):
        """files를 커밋하고 그 커밋의 inspect 출력을 돌려준다."""
        self.cli("start", self.plan, *files)
        for path, content in files.items():
            (self.repo / path).parent.mkdir(exist_ok=True)
            (self.repo / path).write_text(content)
        self.git("add", *files)
        shown = self.cli("inspect", self.plan)
        heading = next(line for line in shown.splitlines() if line.startswith("## 커밋 점검 "))
        self.append(self.plan, f"\n{heading}\n- 커밋 제목: [기능] 주문을 바꾼다\n- 합의한 변경: 주문을 바꿨다.\n")
        self.git("commit", "-qm", "[기능] 주문을 바꾼다")
        return shown

    def test_a_structure_signal_in_bytes_that_are_not_utf8_is_listed(self):
        self.separate()
        self.commit_config(SIGNALS.replace("port \\w+", "port .+"))
        (self.repo / "src").mkdir()
        (self.repo / "src/a.py").write_bytes(b"port \xff\n")
        self.git("add", "src/a.py")
        self.git("-c", "core.hooksPath=unused", "commit", "-qm", "test setup")
        self.assertIn("구조 신호: 입구 port ?\n  계획의 구조 결정: 기록 없음", self.cli("signals", "HEAD~1"))

    def test_a_broken_structure_signal_is_rejected_with_its_name(self):
        self.separate()
        self.assertIn("구조 신호", self.cli("signals", "HEAD", ok=False))
        for value in ("src/.*", "src/.*::state", "src/( :: state"):
            with self.subTest(value=value):
                self.assertIn("'상태' 값을 '<경로 정규식> :: <줄 정규식>'", self.commit_config(
                    f"# 예시\n\n## 구조 신호\n\n- 상태: {value}\n", ok=False))

    def test_a_structure_question_can_name_the_structure_line(self):
        self.enable()
        self.plan.write_text(self.plan.read_text() + self.situations() +
                             "\n## 중간 결정\n\n- 주문 보관: 구조 결정. 계획은 조회가 상태를 갖지 않는다고 봤다.\n")
        tip = self.commit_files(self.plan, {"order": "first", "order_test": "def shows_order(): pass\n"})
        self.close(self.plan, tip)
        self.core_verdict(self.plan)
        self.assertIn("기록된 중간 결정 1건: 주문 보관", self.cli("finish", self.plan))
