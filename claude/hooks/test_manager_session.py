from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from manager_session import handle, worked

HOOK = Path(__file__).with_name("manager_session.py")
TODAY = date(2026, 3, 10)
START = datetime(2026, 3, 9, 1, tzinfo=timezone.utc)


class ManagerSessionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.record()

    def record(self, *advice, told=""):
        path = self.folder / "plans/big-card/notes/manager.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join([
            "# ABC-1 큰 카드", f"- 작업 트리: {self.folder}/trees", "- 매니저 세션: old-manager, manager",
            "- 하위 카드: ABC-2, ABC-3, ABC-4", "- 하위 세션: ABC-2 child", f"- 알린 겹침: {told}", *advice]))

    def talk(self, session, *minutes):
        path = self.folder / f"projects/work/{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(
            {"type": "user", "timestamp": (START + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z")})
            for minute in minutes) + "\n{")

    def worktree(self, name, repository, branch):
        metadata = self.folder / f"{repository}/.git/worktrees/{name}"
        metadata.mkdir(parents=True)
        (metadata / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
        tree = self.folder / "trees" / name
        tree.mkdir(parents=True)
        (tree / ".git").write_text(f"gitdir: {metadata}\n")

    def told(self, session="manager", event="UserPromptSubmit", **payload):
        result = handle({"session_id": session, "hook_event_name": event, **payload},
                        self.folder / "plans", self.folder / "projects", TODAY)
        return result["hookSpecificOutput"]["additionalContext"] if result else ""

    def test_first_advice_comes_after_four_hours_of_work_across_manager_sessions(self):
        self.talk("old-manager", *range(0, 121, 10))
        self.talk("manager", *range(600, 711, 10))
        self.assertEqual(self.told(), "")
        self.talk("manager", *range(600, 721, 10))
        self.assertIn("4시간", self.told())

    def test_time_away_from_the_work_is_not_counted(self):
        self.talk("manager", *range(0, 1000, 15))
        self.assertEqual(self.told(), "")

    def test_worked_reuses_unchanged_sessions_and_reads_new_events_after_a_partial_line(self):
        self.talk("old-manager", 0, 10, 20, 45)
        self.talk("manager", 15, 30, 60)
        projects = self.folder / "projects"
        sessions = ["old-manager", "manager"]
        state = {}
        self.assertEqual(worked(projects, sessions, state), timedelta(minutes=30))
        with patch("manager_session.json.loads", side_effect=AssertionError("unchanged transcript was parsed")):
            self.assertEqual(worked(projects, sessions, state), timedelta(minutes=30))
        path = projects / "work/manager.jsonl"
        with path.open("a") as log:
            log.write('"type": "assistant", "timestamp": "' + (START + timedelta(minutes=40)).isoformat() + '"}\n')
        self.assertEqual(worked(projects, sessions, state), timedelta(minutes=45))
        self.talk("manager", 100, 111)
        self.assertEqual(worked(projects, sessions, state), timedelta(minutes=31))

    def test_advice_comes_again_on_the_next_day_of_work(self):
        self.record("## 2026-03-08 09:00 추천", "## 2026-03-09 09:00 추천")
        self.assertIn("2026-03-09", self.told())
        self.record("## 2026-03-09 09:00 추천", "## 2026-03-10 09:00 추천")
        self.assertEqual(self.told(), "")

    def test_only_the_manager_session_is_asked_for_advice_and_only_when_the_user_speaks(self):
        self.record("## 2026-03-09 09:00 추천")
        self.assertEqual(self.told("child"), "")
        self.assertEqual(self.told("stranger"), "")
        self.assertEqual(self.told(agent_id="helper"), "")
        self.assertEqual(self.told(event="PostToolUse", tool_name="Bash", tool_input={"command": "git worktree list"}), "")

    def test_two_cards_in_one_repository_are_told_to_the_manager_and_the_child_that_opened_the_tree(self):
        self.worktree("shop-abc-2", "shop", "alice/abc-2-price")
        self.worktree("shop-second", "shop", "alice/abc-3-stock")
        self.worktree("mail-abc-3", "mail", "alice/abc-3-mail")
        self.worktree("shop-abc-9", "shop", "alice/abc-9-other")
        opened = {"event": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "git worktree add shop-second"}}
        for text in (self.told(), self.told("child", **opened)):
            self.assertIn("shop=ABC-2+ABC-3.", text)
            self.assertNotIn("mail", text)
        self.assertEqual(self.told("child", **{**opened, "tool_input": {"command": "ls"}}), "")

    def test_a_recorded_overlap_is_told_again_only_when_another_card_joins(self):
        self.worktree("shop-abc-2", "shop", "alice/abc-2-price")
        self.worktree("shop-abc-3", "shop", "alice/abc-3-stock")
        self.record(told="shop=ABC-2+ABC-3+ABC-5")
        self.assertEqual(self.told(), "")
        self.worktree("shop-abc-4", "shop", "alice/abc-4-refund")
        self.assertIn("shop=ABC-2+ABC-3+ABC-4", self.told())

    def test_a_removed_worktree_does_not_hide_the_others(self):
        self.worktree("shop-abc-2", "shop", "alice/abc-2-price")
        self.worktree("shop-abc-3", "shop", "alice/abc-3-stock")
        gone = self.folder / "trees/gone"
        gone.mkdir()
        (gone / ".git").write_text(f"gitdir: {self.folder}/nowhere\n")
        self.assertIn("shop=ABC-2+ABC-3", self.told())

    def test_only_card_manager_advice_headings_count(self):
        self.record("## 2026-03-09 09:00 작업 종료")
        self.assertEqual(self.told(), "")
        self.record("## 2026-03-09 09:00 추천")
        path = self.folder / "plans/big-card/notes/manager.md"
        path.write_text(path.read_text().replace("# ABC-1 큰 카드", "# 전체 매니저"))
        self.assertEqual(self.told(prompt="작업 종료"), "")

    def test_child_registration_matches_the_full_current_id_in_the_roster(self):
        self.worktree("first", "shop", "alice/abc-2-price")
        self.worktree("second", "shop", "alice/abc-3-stock")
        path = self.folder / "plans/big-card/notes/manager.md"
        path.write_text(path.read_text().replace("ABC-2 child", "ABC-2 new-child") + "\n- 인계 이력: ABC-2 child")
        for other in ("child", "new", "ABC-2", "manage"):
            self.assertEqual(self.told(session=other), "")
        self.assertIn("ABC-2+ABC-3", self.told(session="new-child"))

    def test_reading_a_tree_is_silent_but_adding_a_nested_tree_notifies(self):
        self.worktree("shop-abc-2", "shop", "alice/abc-2-price")
        self.worktree("second", "shop", "alice/abc-3-stock")
        command = {"event": "PostToolUse", "tool_name": "Bash"}
        self.assertEqual(self.told(**command, tool_input={"command": "git -C .worktrees/sample status"}), "")
        self.assertEqual(self.told(**command, tool_input={"command": "git worktree list"}), "")
        group = self.folder / "trees/group"
        group.mkdir()
        (self.folder / "trees/second").rename(group / "second")
        self.assertIn("shop=ABC-2+ABC-3", self.told(**command, tool_input={"command": "git worktree add x"}))
        self.assertIn("shop=ABC-2+ABC-3", self.told("child", event="PostToolUse", tool_name="EnterWorktree"))

    def test_pending_collision_is_sent_once_per_recipient_and_again_after_changes(self):
        self.worktree("first", "shop", "abc-2")
        self.worktree("second", "shop", "abc-3")
        for session in ("child", "manager"):
            self.assertIn("ABC-2+ABC-3", self.told(session))
            self.assertEqual(self.told(session), "")
        self.worktree("third", "shop", "abc-4")
        self.assertIn("ABC-2+ABC-3+ABC-4", self.told("manager"))
        (self.folder / "trees/third/.git").unlink()
        self.assertIn("ABC-2+ABC-3", self.told("manager"))
        path = self.folder / "plans/big-card/notes/manager.md"
        path.write_text(path.read_text().replace("ABC-2 child", "ABC-3 child"))
        self.assertIn("ABC-2+ABC-3", self.told("child"))

    def test_post_tool_command_filters_bash_before_starting_the_checker(self):
        wrapper = HOOK.with_name("manager_post_tool.sh")
        for tool, command, starts in (("Bash", "pwd", False), ("EnterWorktree", "", True),
                                      ("Bash", "git worktree add x", True)):
            payload = {"session_id": "manager", "hook_event_name": "PostToolUse", "tool_name": tool,
                       "tool_input": {"command": command}, "tool_response": "worktree"}
            actual = subprocess.run(["/bin/sh", "-x", wrapper], input=json.dumps(payload), text=True,
                                    capture_output=True, env={**os.environ, "HOME": str(self.folder)}, check=True)
            self.assertEqual("exec /usr/bin/python3" in actual.stderr, starts)

    def test_hook_runs_on_this_computer_and_stays_silent_for_an_unregistered_session(self):
        result = subprocess.run([sys.executable, HOOK], capture_output=True, text=True, check=True, input=json.dumps(
            {"session_id": "test-manager-session", "hook_event_name": "UserPromptSubmit"}))
        self.assertEqual((result.stdout, result.stderr), ("", ""))


if __name__ == "__main__":
    unittest.main()
