import json
from pathlib import Path
import unittest

from wait_for_completion import handle


def decision(command, background=False):
    result = handle({'tool_input': {'command': command, 'run_in_background': background}})
    if result:
        return result['hookSpecificOutput']['permissionDecision']
    return None


class WaitForCompletionTests(unittest.TestCase):
    def test_brief_denial_explains_waiting_with_and_without_notifications(self):
        result = handle({'tool_input': {'command': 'sleep 120; echo done'}})
        reason = result['hookSpecificOutput']['permissionDecisionReason']

        self.assertLess(len(reason), 134)
        for detail in ['sleep', '상태 확인', '재시도', '담당자나 백그라운드 명령의 완료 알림',
                       '기다', '결과를 한 번', '알림이 없으면', '종료 조건과 기한', '백그라운드 명령 하나']:
            self.assertIn(detail, reason)

    def test_bash_runs_the_check_once(self):
        settings = Path(__file__).resolve().parents[1] / 'settings.json'
        groups = json.loads(settings.read_text())['hooks']['PreToolUse']
        hooks = [hook for group in groups if group['matcher'] == 'Bash'
                 for hook in group['hooks'] if 'wait_for_completion.py' in hook['command']]
        self.assertEqual(len(hooks), 1)

    def test_denies_delayed_checks_of_claude_task_output(self):
        for command in [
            'sleep 150; cat /private/tmp/claude-502/s/123/scratchpad/compare.log | tail -40',
            'sleep 60 && wc -l < /tmp/claude-501/project/tasks/review.output',
            'sleep 60; tail -5 /private/tmp/claude-501/project/session/tasks/review.output',
            'sleep 90; L=/tmp/claude-501/s/123/scratchpad/logs; ls "$L"',
            'sleep 170; cd /tmp/claude-501/s/123/scratchpad && ls',
            'sleep 60; cat /private/tmp/claude-501/-Users-alice-repo/0a1b2c/scratchpad/build.log',
            'sleep 60; wc -l < /tmp/claude-501/-Users-alice-repo/0a1b2c/scratchpad/build.log',
            'sleep 25; gh pr view 12 --json mergeStateStatus',
            'sleep 1m; cd /repo && gh pr checks 12',
            'sleep 175; echo waited',
            "sleep 120; date '+%H:%M:%S'",
        ]:
            with self.subTest(command=command):
                self.assertEqual(decision(command), 'deny')

    def test_leaves_real_work_and_completion_handlers_unchanged(self):
        for command in [
            'cat /tmp/claude-501/project/tasks/review.output',
            'sleep 2; curl localhost/health',
            'sleep 1; python3 /tmp/claude-501/s/123/scratchpad/test.py',
            'sleep 2; cd /tmp/claude-501/s/123/scratchpad && python3 test.py',
            'sleep 1; until grep -q exit /tmp/claude-501/p/tasks/a.output; do sleep 1; done',
            'echo "sleep 120; cat /tmp/claude-501/project/tasks/review.output"',
            'sleep 60; tail /tmp/application.log',
            'sleep 5; gh pr view 12 --json state',
            'sleep 30; gh pr merge 12 --squash',
            'sleep 120; echo done; run_tests',
        ]:
            with self.subTest(command=command):
                self.assertIsNone(decision(command))
        self.assertIsNone(decision('sleep 60; cat /tmp/claude-501/p/tasks/a.output', True))
