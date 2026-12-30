import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_context_size import compacted_since_notice, handle, last_request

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
        found = [self.told(tokens) for tokens in [150_000, 199_999, 200_000, 230_000]]
        self.assertEqual([bool(one) for one in found], [False, False, True, False])
        self.assertIn("20만 토큰", found[2])

    def test_tells_again_when_the_conversation_grows_back_after_compaction(self):
        self.assertEqual([bool(self.told(tokens)) for tokens in [190_000, 210_000, 100_000, 205_000]],
                         [False, True, False, True])

    def test_an_unchanged_size_leaves_the_previous_sample_untouched(self):
        self.assertIsNone(self.told(190000))
        path = self.folder / "state/a1"
        for size, notice in [(300179, True), (300179, False), (150000, False), (200000, True)]:
            before = path.read_text()
            os.utime(path, (1, 1))
            self.assertEqual(bool(self.told(size)), notice)
            self.assertEqual(path.read_text(), str(size))
            self.assertEqual(path.stat().st_mtime == 1, before == str(size))

    def test_boundary_between_high_samples_rearms_once_without_a_low_sample(self):
        self.assertIsNone(self.told(150000, agent=None))
        self.assertTrue(self.told(210000, agent=None))
        path = self.folder / "s1.jsonl"
        with path.open("a") as log:
            log.write('{"type":"user","subtype":"compact_boundary"}\n')
        self.assertIsNone(self.told(210000, agent=None))
        with path.open("a") as log:
            log.write('{"type":"system","subtype":"compact_boundary"}\n')
        self.assertTrue(self.told(210000, agent=None))
        self.assertIsNone(self.told(210000, agent=None))

    def test_checkpoint_in_partial_boundary_keeps_completed_line(self):
        self.told(150000, agent=None)
        self.assertTrue(self.told(210000, agent=None))
        path = self.folder / "s1.jsonl"
        with path.open("a") as log:
            log.write(json.dumps({"type":"user","data":"x"*540000}) + '\n')
            log.write('{"type":"system","subtype":"compact_')
        self.assertIsNone(handle({"session_id":"s1","transcript_path":str(path)},
                                 self.folder / "state"))
        with path.open("a") as log:
            log.write('boundary"}\n')
        self.assertTrue(self.told(210000, agent=None))
        self.assertIsNone(self.told(210000, agent=None))

    def test_append_beyond_snapshot_does_not_advance_or_replay_a_notice(self):
        self.told(150000, agent=None)
        self.assertTrue(self.told(210000, agent=None))
        path = self.folder / "s1.jsonl"
        with path.open("a") as log:
            log.write('{}\n')
        end = path.stat().st_size
        with path.open("a") as log:
            log.write('{"type":"system","subtype":"compact_boundary"}\n')
            log.write('{"type":"assistant","message":{"usage":{"input_tokens":222222}}}\n')
        self.assertEqual(last_request(path, end)[1], 210000)
        self.assertFalse(compacted_since_notice(path, self.folder / "state/s1.cursor", end, True))
        self.assertTrue(self.told(222222, agent=None))
        self.assertIsNone(self.told(222222, agent=None))

    def test_keeps_the_size_of_each_agent_apart(self):
        self.told(150_000, agent="a1")
        self.assertIsNone(self.told(250_000, agent="a2"))
        self.assertTrue(self.told(210_000, agent="a1"))

    def test_leaves_other_agents_to_finish(self):
        for role in ["general-purpose", "Explore", "fork"]:
            self.assertEqual([self.told(tokens, agent=role, role=role) for tokens in [150_000, 250_000]], [None, None])

    def test_tells_the_main_conversation_once_to_move_to_a_new_session(self):
        found = [self.told(tokens, agent=None) for tokens in [150_000, 210_000, 230_000]]
        self.assertEqual([bool(one) for one in found], [False, True, False])
        self.assertIn("새 세션", found[1])
        self.assertIn("새로 시작하지", found[1])
        self.assertNotIn("새 담당", found[1])

    def test_leaves_sessions_nobody_types_in_alone(self):
        for session in [{"entrypoint": "sdk-cli"}, {"entrypoint": "cli", "sessionKind": "bg"}]:
            self.assertEqual([self.told(tokens, agent=None, session=session) for tokens in [150_000, 250_000]], [None, None])

    def test_tells_a_skill_agent_of_a_background_session(self):
        session = {"entrypoint": "cli", "sessionKind": "bg"}
        self.assertEqual([bool(self.told(tokens, session=session)) for tokens in [150_000, 250_000]], [False, True])

    def test_background_session_stays_silent_across_compaction(self):
        session = {"entrypoint": "cli", "sessionKind": "bg"}
        self.assertIsNone(self.told(190000, agent=None, session=session))
        self.assertIsNone(self.told(210000, agent=None, session=session))
        with (self.folder / "s1.jsonl").open("a") as log:
            log.write('{"type":"system","subtype":"compact_boundary"}\n')
        self.assertIsNone(self.told(210000, agent=None, session=session))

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

    def test_isolated_hook_finds_the_latest_usage_after_a_long_tool_result(self):
        transcript = self.folder / "s1.jsonl"
        payload = {"session_id": "s1", "transcript_path": str(transcript), "tool_calls": []}
        env = {**os.environ, "TMPDIR": str(self.folder)}
        tool = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "한글" * 140000}]}}
        for size in [190000, 210000]:
            usage = {"type": "assistant", "entrypoint": "cli", "message": {"usage": {"input_tokens": size}}}
            transcript.write_text('\n'.join([json.dumps(usage), json.dumps(tool, ensure_ascii=False), '{"type":']))
            result = subprocess.run(['/usr/bin/python3', '-I', '-B', HOOK], input=json.dumps(payload),
                                    env=env, capture_output=True, text=True, check=True)
            self.assertEqual(bool(result.stdout), size >= 200000)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["hookEventName"], "PostToolBatch")

    def test_ignores_usage_from_before_the_compaction_boundary(self):
        self.told(180000, agent=None)
        transcript = self.folder / "s1.jsonl"
        with transcript.open('a') as log:
            log.write(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 220000}}}) + '\n')
            log.write(json.dumps({"type": "system", "subtype": "compact_boundary"}))
        result = handle({"session_id": "s1", "transcript_path": str(transcript)}, self.folder / "state")
        self.assertIsNone(result)
        self.assertEqual((self.folder / "state/s1").read_text(), "180000")
        with transcript.open('a') as log:
            log.write('\n')
        self.assertIsNone(self.told(120000, agent=None))
        self.assertTrue(self.told(205000, agent=None))

    def test_only_complete_input_counters_are_used(self):
        for invalid in [None, {}, {"output_tokens": 1}, {"input_tokens": None}, {"input_tokens": "200000"}]:
            with self.subTest(invalid=invalid):
                path = self.folder / "usage.jsonl"
                valid = {"input_tokens": 0, "cache_read_input_tokens": 1234}
                path.write_text('\n'.join(json.dumps({"type": "assistant", "message": {"usage": usage}})
                                          for usage in [valid, invalid]))
                self.assertEqual(last_request(path)[1], 1234)


if __name__ == "__main__":
    unittest.main()
