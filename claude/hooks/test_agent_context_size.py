import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_context_size import handle

HOOK = Path(__file__).with_name("agent_context_size.py")


class AgentContextSizeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def told(self, tokens, agent="a1", role="skill-xhigh"):
        """담당이 tokens만큼 읽은 요청을 기록에 더한 뒤 훅이 알린 글을 준다."""
        path = self.folder / "s1/subagents" / f"agent-{agent}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        usage = {"input_tokens": 2, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": tokens - 1002}
        with path.open("a") as file:
            file.write(json.dumps({"type": "assistant", "message": {"usage": usage}}) + "\n")
            file.write(json.dumps({"type": "user", "message": {"content": "x" * 5000}}) + "\n")
        found = handle({"session_id": "s1", "transcript_path": str(self.folder / "s1.jsonl"), "agent_id": agent,
                        "agent_type": role, "tool_calls": []}, self.folder / "state")
        return found and found["hookSpecificOutput"]["additionalContext"]

    def test_tells_once_when_the_conversation_passes_the_limit(self):
        found = [self.told(tokens) for tokens in [150_000, 199_999, 200_000, 230_000]]
        self.assertEqual([bool(one) for one in found], [False, False, True, False])
        self.assertIn("20만 토큰", found[2])

    def test_tells_again_when_the_conversation_grows_back_after_compaction(self):
        self.assertEqual([bool(self.told(tokens)) for tokens in [190_000, 210_000, 100_000, 205_000]],
                         [False, True, False, True])

    def test_keeps_the_size_of_each_agent_apart(self):
        self.told(150_000, agent="a1")
        self.assertIsNone(self.told(250_000, agent="a2"))
        self.assertTrue(self.told(210_000, agent="a1"))

    def test_leaves_other_agents_to_finish(self):
        for role in ["general-purpose", "Explore", "fork"]:
            self.assertEqual([self.told(tokens, agent=role, role=role) for tokens in [150_000, 250_000]], [None, None])

    def test_leaves_the_main_conversation_alone(self):
        for main in [{}, {"agent_type": "skill-high"}]:
            self.assertIsNone(handle({"session_id": "s1", "transcript_path": "/none.jsonl", "tool_calls": [], **main}, self.folder))

    def test_a_missing_transcript_or_a_broken_record_does_not_fail(self):
        self.assertIsNone(handle({"session_id": "s1", "transcript_path": str(self.folder / "gone.jsonl"),
                                  "agent_id": "a9", "agent_type": "skill-low", "tool_calls": []}, self.folder))
        self.told(150_000)
        for record in (self.folder / "state").iterdir():
            record.write_text("{")
        self.assertIsNone(self.told(190_000))
        self.assertTrue(self.told(200_001))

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
