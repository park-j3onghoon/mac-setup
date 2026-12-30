import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("session_status.py")
CLAUDE = "00000000-0000-4000-8000-000000000001"
CODEX = "00000000-0000-7000-8000-000000000002"
MISSING = "00000000-0000-4000-8000-000000000003"
AT = "2026-12-29T04:00:00.000Z"


class SessionStatusTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.claude = self.home / ".claude/projects/test" / (CLAUDE + ".jsonl")
        self.codex = self.home / ".codex-auto/sessions/2026/12/29" / ("rollout-test-" + CODEX + ".jsonl")
        for file in (self.claude, self.codex):
            file.parent.mkdir(parents=True)

    def append(self, file, *entries):
        with file.open("a") as stream:
            for row in entries:
                print(json.dumps(row), file=stream)

    def run_cli(self, *args):
        response = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *map(str, args)],
                                  capture_output=True, text=True, env=dict(os.environ, HOME=str(self.home)))
        self.assertEqual(response.returncode, 0, response.stderr)
        return [json.loads(line) for line in response.stdout.splitlines()]

    def event(self, event):
        return dict(type="event_msg", timestamp=AT, payload=dict(type=event))

    def message(self, role, content, **fields):
        return dict(type=role, timestamp=AT, sessionId=CLAUDE, message=dict(role=role, content=content, **fields))

    def test_codex_new_request_after_completed_turn_then_aborted(self):
        self.append(self.codex, self.event("task_complete"), {"type": "world_state"})
        self.assertEqual(self.run_cli(CODEX)[0]["status"], "completed")
        self.append(self.codex, dict(type="response_item", timestamp=AT,
                                     payload=dict(type="message", role="user", content=[dict(type="input_text",text="private")])))
        result = self.run_cli(CODEX)
        self.assertEqual(result[0]["status"], "in_progress")
        self.assertNotIn("private", str(result))
        self.append(self.codex, self.event("turn_aborted"))
        self.assertEqual(self.run_cli(CODEX)[0]["status"], "unknown")

    def test_claude_task_boundaries_ignore_meta_and_tool_results_after_completion(self):
        self.append(self.claude, self.message("assistant", [], stop_reason="end_turn"),
                    self.message("user", [dict(type="tool_result", tool_use_id="late")]),
                    dict(self.message("user", "metadata"), isMeta=True), dict(type="last-prompt"))
        self.assertEqual(self.run_cli(CLAUDE)[0]["status"], "completed")
        self.append(self.claude, self.message("user", [dict(type="text", text="new")]))
        self.assertEqual(self.run_cli(CLAUDE)[0]["status"], "in_progress")

    def test_actual_roster_columns_ignore_historical_tables_and_prose(self):
        roster = self.home / "manager.md"
        roster.write_text(f"| 세션 | ID | 종류 | 폴더 |\n|---|---|---|---|\n| mgr | {CLAUDE} | bg | ~/git |\n"
                          f"\n예전 기록 {MISSING}\n| 세션 | ID | 재부팅 | 파일 |\n| old | {MISSING} | y | file |\n"
                          f"\n| 탭 | ID | 상태 |\n|---|---|---|\n| file | {CODEX} | old |\n")
        rows = self.run_cli("--roster", roster)
        self.assertEqual({row["id"] for row in rows}, {CLAUDE, CODEX})
        self.assertTrue(all(row["status"] == "unknown" for row in rows))

    def test_previous_output_only_returns_changed_and_newly_available_people(self):
        roster = self.home / "ops.json"
        roster.write_text(json.dumps(dict(people={CLAUDE:dict(id=CLAUDE), CODEX:dict(id=CODEX)})))
        self.append(self.codex, self.event("task_complete"))
        old = self.run_cli("--roster", roster)
        previous = self.home / "previous.jsonl"
        previous.write_text("".join(json.dumps(row) + "\n" for row in old))
        self.assertEqual(self.run_cli("--roster", roster, "--previous", previous), [])
        self.append(self.claude, self.message("user", "new"))
        runs = []
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            for _ in range(2):
                runs.append(pool.submit(self.run_cli, "--roster", roster, "--previous", previous))
        for run in runs:
            self.assertEqual([(row["id"],row["status"]) for row in run.result()], [(CLAUDE,"in_progress")])

    def test_chain_keeps_unchanged_versions_after_empty_and_partial_updates(self):
        self.append(self.codex, self.event("task_complete"))
        options = []
        for i, expected in enumerate([{CLAUDE, CODEX}, set(), {CLAUDE}, set(), set()]):
            if i == 2:
                self.append(self.claude, self.message("user", "private"))
            snapshot = self.home / f"snapshot-{i}"
            rows = self.run_cli(CODEX, CLAUDE, *options, "--snapshot", snapshot)
            self.assertEqual({row["id"] for row in rows}, expected)
            self.assertEqual(len(snapshot.read_text().splitlines()), 2)
            self.assertNotIn("private", snapshot.read_text())
            options = ["--previous", snapshot]

    def test_schedule_reports_only_confirmed_timed_results_and_preserves_cancellations(self):
        def use(name, call):
            return self.message("assistant", [dict(type="tool_use", name=name, id=call, input={})])

        def result(call, job, error=False):
            row = self.message("user", [dict(type="tool_result", content="private", tool_use_id=call, is_error=error)])
            return dict(row, toolUseResult=dict(id=job))

        self.append(self.claude, dict(type="assistant"), use("CronCreate","a"), result("a","d001d001"),
                    use("CronDelete","b"), result("b","d001d001"), use("CronCreate","c"),
                    result("c","bad0bad0",True), use("CronCreate","d"), use("CronCreate","e"),
                    dict(result("e","12345678"), timestamp=None), use("CronCreate","f"), result("f","abcdabcd"))
        data = self.run_cli("--schedules", CLAUDE)[0]
        self.assertEqual([(row["id"],row["event"]) for row in data["schedules"]],
                         [("d001d001","CronDelete"),("abcdabcd","CronCreate")])
        self.assertNotIn("private", str(data))

    def test_query_during_append_reports_unknown_then_recovers(self):
        spec = importlib.util.spec_from_file_location("session_status", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        original = module.reverse_entries
        self.append(self.codex, self.event("task_complete"))

        def append_during_read(path):
            for entry in original(path):
                self.append(path, self.event("task_started"))
                yield entry

        with patch.object(module, "reverse_entries", append_during_read):
            row = module.inspect_session(CODEX, {("codex", self.codex)}, {}, False)

        self.assertEqual((row["status"],row["reason"]), ("unknown","changed_during_read"))
        self.assertEqual(self.run_cli(CODEX)[0]["status"], "in_progress")


if __name__ == "__main__":
    unittest.main()
