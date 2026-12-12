from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import unittest

from trello_comment_time import KST, hook_output

HOOK = Path(__file__).resolve().parent / 'trello_comment_time.py'
CARD = 'ari:cloud:trello::card/workspace/w1/c1'
# 앞 8자리 6b1d7fb7 은 2026-12-13 02:09:11 KST 다.
COMMENT = 'ari:cloud:trello::action/6b1d7fb7bb9dd9b9d87b6d39'
NOW = datetime(2026, 12, 12, 17, 31, 40, tzinfo=timezone.utc)


def comment_input(**fields):
    return {'cardId': CARD, **fields}


class StampCommentTests(unittest.TestCase):
    def test_add_comment_gets_the_current_kst_minute_and_keeps_other_fields(self):
        tool_input = comment_input(action='add_comment',
                                   text='2026-12-13 02:08 KST 정책을 확인했고\n00:51에 사용자가 2026-12-13 00:51 KST 답했다')

        output = hook_output({'tool_input': tool_input}, NOW)['hookSpecificOutput']

        self.assertEqual(output['hookEventName'], 'PreToolUse')
        self.assertEqual(output['updatedInput'], comment_input(
            action='add_comment', text='2026-12-13 02:31 KST 정책을 확인했고\n00:51에 사용자가 2026-12-13 00:51 KST 답했다'))
        self.assertIn('2026-12-13 02:31 KST', output['additionalContext'])
        self.assertNotIn('permissionDecision', output)

    def test_update_comment_keeps_the_time_the_comment_was_written(self):
        tool_input = comment_input(action='update_comment', commentId=COMMENT, text='2026-12-13 02:31 KST 고쳤다')

        output = hook_output({'tool_input': tool_input}, NOW)['hookSpecificOutput']

        self.assertEqual(output['updatedInput'],
                         comment_input(action='update_comment', commentId=COMMENT, text='2026-12-13 02:09 KST 고쳤다'))
        self.assertIn('2026-12-13 02:09 KST', output['additionalContext'])

    def test_passes_through_inputs_without_a_leading_stamp_to_fix(self):
        for tool_input in [
            comment_input(action='add_comment', text='정책을 확인했다\n2026-12-13 02:08 KST 기록'),
            comment_input(action='add_comment', text=' 2026-12-13 02:08 KST 앞에 공백'),
            comment_input(action='update', desc='2026-12-13 02:08 KST 설명'),
            comment_input(action='update_comment', commentId='ari:cloud:trello::action/xyz',
                          text='2026-12-13 02:08 KST 고쳤다'),
        ]:
            with self.subTest(tool_input=tool_input):
                self.assertIsNone(hook_output({'tool_input': tool_input}, NOW))


class HookCommandTests(unittest.TestCase):
    def run_hook(self, tool_input):
        payload = {'hook_event_name': 'PreToolUse', 'tool_name': 'mcp__trello__trelloWriteCard',
                   'tool_input': tool_input}
        return subprocess.run(['/usr/bin/python3', HOOK], input=json.dumps(payload), capture_output=True,
                              text=True, check=True, env={**os.environ, 'TZ': 'UTC'}).stdout

    def test_command_stamps_add_comment_with_the_clock_in_kst(self):
        before = datetime.now(KST).strftime('%Y-%m-%d %H:%M KST')
        stdout = self.run_hook(comment_input(action='add_comment', text='2000-01-01 00:00 KST 기록'))
        after = datetime.now(KST).strftime('%Y-%m-%d %H:%M KST')

        text = json.loads(stdout)['hookSpecificOutput']['updatedInput']['text']
        self.assertIn(text, {before + ' 기록', after + ' 기록'})

    def test_command_prints_nothing_when_there_is_nothing_to_fix(self):
        self.assertEqual(self.run_hook(comment_input(action='add_comment', text='시각 없는 댓글')), '')


if __name__ == '__main__':
    unittest.main()
