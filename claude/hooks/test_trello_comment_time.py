import json
import os
from pathlib import Path
import subprocess
import unittest

from trello_comment_time import handle

HOOK = Path(__file__).resolve().parent / 'trello_comment_time.py'
CARD = 'ari:cloud:trello::card/workspace/w1/c1'
# 앞 8자리 6b1d7e4f 는 2026-12-13 02:03:11 KST 다.
COMMENT_ID = '6b1d7e4f9719e94ba2fc8cf7'
COMMENT_ARI = f'ari:cloud:trello::action/{COMMENT_ID}'


def pre_tool_use(**tool_input):
    return {'hook_event_name': 'PreToolUse', 'tool_input': {'cardId': CARD, **tool_input}}


def post_tool_use(tool_response, **tool_input):
    return {'hook_event_name': 'PostToolUse', 'tool_input': {'cardId': CARD, **tool_input},
            'tool_response': tool_response}


class UpdateCommentTests(unittest.TestCase):
    def test_puts_the_time_the_comment_was_written_at_the_start_of_the_first_line(self):
        payload = pre_tool_use(action='update_comment', commentId=COMMENT_ARI,
                               text='2026-12-13 00:00 KST 고쳤다\n2026-12-13 00:00 KST 기록')

        output = handle(payload)['hookSpecificOutput']

        self.assertEqual(output['hookEventName'], 'PreToolUse')
        expected_text = '2026-12-13 02:03 KST 고쳤다\n2026-12-13 00:00 KST 기록'
        self.assertEqual(output['updatedInput'], {**payload['tool_input'], 'text': expected_text})
        self.assertIn('2026-12-13 02:03 KST', output['additionalContext'])
        self.assertNotIn('permissionDecision', output)

    def test_leaves_the_call_alone_when_there_is_no_stamp_to_change(self):
        for payload in [
            pre_tool_use(action='update_comment', commentId=COMMENT_ARI, text='2026-12-13 02:03 KST 이미 맞다'),
            pre_tool_use(action='update_comment', commentId=COMMENT_ARI, text=' 2026-12-13 00:00 KST 앞에 공백'),
            pre_tool_use(action='update_comment', commentId=COMMENT_ARI, text='고쳤다\n2026-12-13 00:00 KST 기록'),
            pre_tool_use(action='update_comment', commentId='ari:cloud:trello::action/xyz',
                         text='2026-12-13 00:00 KST 고쳤다'),
            pre_tool_use(action='add_comment', text='2026-12-13 00:00 KST 새 댓글'),
            pre_tool_use(action='update', desc='2026-12-13 00:00 KST 설명'),
        ]:
            with self.subTest(tool_input=payload['tool_input']):
                self.assertIsNone(handle(payload))


class AddCommentTests(unittest.TestCase):
    def test_tells_how_to_fix_a_stamp_that_differs_from_the_time_trello_recorded(self):
        for tool_response in [
            {'commentId': COMMENT_ID},
            json.dumps({'success': True, 'commentId': COMMENT_ID}),
            [{'type': 'text', 'text': json.dumps({'id': 'c1', 'name': '카드', 'commentId': COMMENT_ID})}],
            {'isError': False, 'content': [{'type': 'text', 'text': json.dumps({'commentId': COMMENT_ARI})}]},
        ]:
            with self.subTest(tool_response=tool_response):
                payload = post_tool_use(tool_response, action='add_comment', text='2026-12-13 02:02 KST 확인했다')

                output = handle(payload)

                self.assertEqual(output['decision'], 'block')
                for expected in [f'"{CARD}"', f'"{COMMENT_ARI}"', '"update_comment"', '2026-12-13 02:03 KST']:
                    self.assertIn(expected, output['reason'])

    def test_says_nothing_when_the_stamp_matches_or_the_call_is_not_add_comment(self):
        for payload in [
            post_tool_use({'commentId': COMMENT_ID}, action='add_comment', text='2026-12-13 02:03 KST 맞다'),
            post_tool_use({'commentId': COMMENT_ID}, action='add_comment', text='시각 없는 댓글'),
            post_tool_use({'commentId': COMMENT_ID}, action='update_comment', commentId=COMMENT_ARI,
                          text='2026-12-13 02:02 KST 고쳤다'),
        ]:
            with self.subTest(tool_input=payload['tool_input']):
                self.assertIsNone(handle(payload))

    def test_fails_instead_of_staying_silent_when_the_response_has_no_comment_id(self):
        payload = post_tool_use([{'type': 'text', 'text': 'Comment added'}], action='add_comment',
                                text='2026-12-13 02:02 KST 기록')

        with self.assertRaisesRegex(ValueError, 'commentId'):
            handle(payload)


class HookCommandTests(unittest.TestCase):
    def run_hook(self, payload):
        return subprocess.run(['/usr/bin/python3', HOOK], input=json.dumps(payload), capture_output=True,
                              text=True, check=True, env={**os.environ, 'TZ': 'UTC'}).stdout

    def test_command_reports_the_written_time_in_kst_whatever_the_local_zone(self):
        stdout = self.run_hook(post_tool_use({'commentId': COMMENT_ID}, action='add_comment',
                                             text='2026-12-13 02:02 KST 기록'))

        self.assertIn('2026-12-13 02:03 KST', json.loads(stdout)['reason'])

    def test_command_denies_an_incomplete_comment_before_reading_its_time(self):
        for arguments, expected in [({}, 'action'), ({'action': 'update_comment'}, 'commentId'),
                                    ({'action': 'update_comment', 'commentId': COMMENT_ARI}, 'text')]:
            with self.subTest(arguments=arguments):
                output = json.loads(self.run_hook(pre_tool_use(**arguments)))['hookSpecificOutput']
                self.assertEqual(output['permissionDecision'], 'deny')
                self.assertIn(expected, output['permissionDecisionReason'])

    def test_command_updates_an_existing_comments_time(self):
        payload = pre_tool_use(action='update_comment', commentId=COMMENT_ARI, text='2026-12-13 00:00 KST 수정')

        output = json.loads(self.run_hook(payload))['hookSpecificOutput']

        self.assertEqual(output['updatedInput'], {**payload['tool_input'], 'text': '2026-12-13 02:03 KST 수정'})
        self.assertNotIn('permissionDecision', output)

    def test_command_prints_nothing_when_there_is_nothing_to_fix(self):
        payload = pre_tool_use(action='update_comment', commentId=COMMENT_ARI, text='2026-12-13 02:03 KST 맞다')

        self.assertEqual(self.run_hook(payload), '')


if __name__ == '__main__':
    unittest.main()
