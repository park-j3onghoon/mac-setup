import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_context_size import handle, last_request

HOOK = Path(__file__).with_name("agent_context_size.py")


class AgentContextSizeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def told(self, tokens, agent="a1", role="skill-xhigh", session=None):
        """대화가 tokens만큼 읽은 요청을 기록에 더한 뒤 훅이 알린 글을 준다. agent가 None이면 메인 대화다."""
        path = self.folder / "s1/subagents" / f"agent-{agent}.jsonl" if agent else self.folder / "s1.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        usage = {"input_tokens": 2, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": tokens - 1002}
        with path.open("a") as file:
            file.write(json.dumps({"type": "assistant", "message": {"usage": usage}, **(session or {"entrypoint": "cli"})}) + "\n")
            file.write(json.dumps({"type": "user", "message": {"content": "x" * 5000}}) + "\n")
        who = {"agent_id": agent, "agent_type": role} if agent else {}
        found = handle({"session_id": "s1", "transcript_path": str(self.folder / "s1.jsonl"), "tool_calls": [], **who},
                       self.folder / "state")
        return found and found["hookSpecificOutput"]["additionalContext"]

    def test_tells_once_when_the_conversation_passes_the_limit(self):
        found = [self.told(tokens) for tokens in [270_000, 319_999, 320_000, 350_000]]
        self.assertEqual([bool(one) for one in found], [False, False, True, False])
        self.assertIn("32만 토큰", found[2])

    def test_tells_again_when_the_conversation_grows_back_after_compaction(self):
        self.assertEqual([bool(self.told(tokens)) for tokens in [310_000, 330_000, 100_000, 325_000]],
                         [False, True, False, True])

    def test_keeps_the_size_of_each_agent_apart(self):
        self.told(270_000, agent="a1")
        self.assertIsNone(self.told(370_000, agent="a2"))
        self.assertTrue(self.told(330_000, agent="a1"))

    def test_leaves_other_agents_to_finish(self):
        for role in ["general-purpose", "Explore", "fork"]:
            self.assertEqual([self.told(tokens, agent=role, role=role) for tokens in [270_000, 370_000]], [None, None])

    def test_tells_the_main_conversation_once_to_move_to_a_new_session(self):
        found = [self.told(tokens, agent=None) for tokens in [270_000, 330_000, 350_000]]
        self.assertEqual([bool(one) for one in found], [False, True, False])
        self.assertIn("새 세션", found[1])
        self.assertIn("새로 시작하지", found[1])
        self.assertIn("restart-for-size", found[1])
        self.assertNotIn("새 담당", found[1])

    def test_selects_latest_valid_usage_from_the_main_session(self):
        path = self.folder / "s1.jsonl"
        record = {"type": "assistant", "sessionId": "s1", "message": {"usage": {"input_tokens": 300_000}}}
        rows = [record, {**record, "isSidechain": True}, {**record, "sessionId": "other"},
                {**record, "message": {"usage": {"input_tokens": "4"}}},
                {**record, "message": {"usage": {"output_tokens": 500}}},
                {**record, "message": {"model": "<synthetic>", "usage": {"input_tokens": 1}}}]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

        found = last_request(path, main_session="s1")

        self.assertEqual(found, (record, 300_000))

    def test_leaves_sessions_nobody_types_in_alone(self):
        for session in [{"entrypoint": "sdk-cli"}, {"entrypoint": "cli", "sessionKind": "bg"}]:
            self.assertEqual([self.told(tokens, agent=None, session=session) for tokens in [270_000, 370_000]], [None, None])

    def test_tells_a_skill_agent_of_a_background_session(self):
        session = {"entrypoint": "cli", "sessionKind": "bg"}
        self.assertEqual([bool(self.told(tokens, session=session)) for tokens in [270_000, 370_000]], [False, True])

    def test_a_missing_transcript_or_a_broken_record_does_not_fail(self):
        self.assertIsNone(handle({"session_id": "s1", "transcript_path": str(self.folder / "gone.jsonl"),
                                  "agent_id": "a9", "agent_type": "skill-low", "tool_calls": []}, self.folder))
        self.told(270_000)
        for record in (self.folder / "state").iterdir():
            record.write_text("{")
        self.assertIsNone(self.told(310_000))
        self.assertTrue(self.told(320_001))

    def test_settings_run_the_hook_once_after_each_batch(self):
        settings = json.loads((HOOK.parents[1] / "settings.json").read_text())
        found = [hook["command"] for group in settings["hooks"]["PostToolBatch"] for hook in group["hooks"]]
        self.assertEqual(len([command for command in found if HOOK.name in command]), 1)

    def test_hook_runs_as_a_command(self):
        payload = {"session_id": "s1", "transcript_path": "/none.jsonl", "tool_calls": []}
        result = subprocess.run([sys.executable, HOOK], input=json.dumps(payload), capture_output=True, text=True, check=True)
        self.assertEqual((result.stdout, result.stderr), ("", ""))


if __name__ == "__main__":
    unittest.main()
