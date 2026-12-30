import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import long_background
from long_background import handle

HOOK = Path(__file__).with_name("long_background.py")
SHELL = "/bin/zsh -c source /Users/alice/.claude/shell-snapshots/snapshot-zsh-a.sh || true && eval '{}' && pwd -P >| /tmp/claude-1-cwd"


def table(*rows):
    return "\n".join(f"{pid} {parent} {elapsed} {cpu} {command}" for pid, parent, elapsed, cpu, command in rows)


class LongBackgroundTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def reason(self, *rows, now=1_000_000, **payload):
        claude = ((10, 1, "2-01:00:00", "9:00.00", "claude"), (90, 10, "00:00", "0:00.01", "python3 long_background.py"))
        found = handle({"session_id": "s1", **payload}, table(*claude, *rows), hook=90, folder=self.folder, now=now)
        return found and found["reason"]

    def test_reentry_avoids_listing_and_only_old_children_need_full_commands(self):
        summary = table((10, 1, "02:00:00", "0:00.00", "claude"),
                        (90, 10, "00:00", "0:00.01", "python3"),
                        (91, 10, "00:59", "0:00.01", "zsh"),
                        (92, 42, "03:00:00", "0:00.01", "zsh"),
                        (93, 10, "02:00:00", "0:00.01", "zsh"),
                        (94, 93, "01:00:00", "2:00.01", "python3"))
        details = table((93, 10, "02:00:00", "0:00.01", SHELL.format("watch.sh")))
        with patch.object(long_background.subprocess, "run") as run:
            run.side_effect = [subprocess.CompletedProcess([], 0, output) for output in (summary, details)]
            self.assertIsNone(long_background.check({"stop_hook_active": True}, 90, self.folder))
            self.assertFalse(run.called)
            result = long_background.check({"session_id":"a"}, 90, self.folder)
            self.assertIn("watch.sh", result["reason"])
            self.assertIn("CPU 2분", result["reason"])
            first, second = [args[0][0] for args in run.call_args_list]
            self.assertNotIn("command=", first[-1])
            self.assertEqual(second[second.index("-p") + 1], "93")

    def test_tells_the_time_and_cpu_of_a_command_left_for_a_day_with_what_it_started(self):
        reason = self.reason((20, 10, "23:11:03", "0:00.05", SHELL.format("./build.sh --watch")),
                             (21, 20, "23:10:18", "0:06.00", "bash ./build.sh --watch"),
                             (22, 21, "23:10:18", "66:10.00", "worker"))
        self.assertIn("23시간 11분", reason)
        self.assertIn("CPU 66분", reason)
        self.assertIn("./build.sh --watch", reason)
        self.assertNotIn("shell-snapshots", reason)

    def test_leaves_out_short_commands_servers_of_the_session_and_other_sessions(self):
        self.assertIsNone(self.reason((20, 10, "59:59", "1:00.00", SHELL.format("./gradlew test")),
                                      (30, 10, "1-02:00:00", "5:00.00", "node mcp-server.js"),
                                      (40, 1, "1-02:00:00", "5:00.00", "claude"),
                                      (41, 40, "10:00:00", "5:00.00", SHELL.format("sleep 99999")),
                                      (42, 1, "10:00:00", "5:00.00", SHELL.format("left by a closed session"))))

    def test_tells_each_command_once_and_a_reused_pid_again(self):
        self.assertIn("watch.sh", self.reason((20, 10, "02:00:00", "0:01.00", SHELL.format("watch.sh"))))
        later = self.reason((20, 10, "02:10:01", "0:01.00", SHELL.format("watch.sh")),
                            (25, 10, "01:00:00", "0:01.00", SHELL.format("new.sh")), now=1_000_600)
        self.assertNotIn("watch.sh", later)
        self.assertIn("new.sh", later)
        self.assertIn("other.sh", self.reason((20, 10, "01:00:00", "0:01.00", SHELL.format("other.sh")), now=1_009_000))

    def test_a_line_or_a_record_it_cannot_read_does_not_hide_the_command(self):
        old = (20, 10, "02:00:00", "0:01.00", SHELL.format("watch.sh"))
        self.assertIn("watch.sh", self.reason((30, 1, "-", "-", "(gone)"), old))
        for record in self.folder.iterdir():
            record.write_text("{")
        self.assertIn("watch.sh", self.reason(old))

    def test_does_not_stop_a_turn_that_a_stop_hook_already_continued(self):
        self.assertIsNone(self.reason((20, 10, "02:00:00", "0:01.00", SHELL.format("watch.sh")), stop_hook_active=True))

    def test_hook_runs_on_this_computer_and_lets_a_turn_without_long_commands_end(self):
        result = subprocess.run([sys.executable, HOOK], input=json.dumps({"session_id": "test-long-background"}),
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
