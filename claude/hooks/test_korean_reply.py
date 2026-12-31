import json
from pathlib import Path
import unittest

from korean_reply import handle


def line(kind, content):
    return json.dumps({'type': kind, 'message': {'content': content}}, ensure_ascii=False)


def say(text):
    return line('assistant', [{'type': 'text', 'text': text}])


def decide(lines, active=False):
    result = handle({'transcript_path': 'x', 'stop_hook_active': active}, read=lambda _: lines)
    return result and result['decision']


ENGLISH = ('Tests failed: 35 failed and 133 errored. The failures look like a stale reused '
           'test DB after the merge, so I am rerunning the same tests with a fresh database.')
KOREAN = ('테스트 결과 2697개 통과, 35개 실패입니다. 재사용한 테스트 DB가 원인으로 보여 '
          '`--create-db` 옵션으로 같은 범위를 다시 돌리고 있습니다. alice/repo#123 TASK-1 prod staging')


class KoreanReplyTests(unittest.TestCase):
    def test_stop_runs_the_check(self):
        settings = Path(__file__).resolve().parents[1] / 'settings.json'
        groups = json.loads(settings.read_text())['hooks']['Stop']
        hooks = [hook for group in groups for hook in group['hooks'] if 'korean_reply.py' in hook['command']]
        self.assertEqual(len(hooks), 1)

    def test_blocks_english_reply_after_prompt(self):
        self.assertEqual(decide([line('user', '한글로 대답해'), say(ENGLISH)]), 'block')

    def test_blocks_english_reply_after_background_notification(self):
        notice = line('user', [{'type': 'text', 'text': '<task-notification>done</task-notification>'}])
        self.assertEqual(decide([notice, say('결과를 읽습니다.'), say(ENGLISH)]), 'block')

    def test_allows_korean_reply_with_identifiers(self):
        self.assertIsNone(decide([line('user', '머지하자'), say(KOREAN)]))

    def test_ignores_code_blocks_and_links(self):
        code = '```\n' + ENGLISH * 3 + '\n```\n[link](https://example.com/a b c)'
        self.assertIsNone(decide([line('user', '로그 보여줘'), say('로그입니다.\n' + code)]))

    def test_ignores_earlier_turns(self):
        lines = [line('user', 'hi'), say(ENGLISH), line('user', '한글로'), say(KOREAN)]
        self.assertIsNone(decide(lines))

    def test_counts_text_between_tool_results(self):
        result = line('user', [{'type': 'tool_result', 'content': 'ok'}])
        self.assertEqual(decide([line('user', '확인해'), say('확인합니다.'), result, say(ENGLISH)]), 'block')

    def test_short_english_is_allowed(self):
        self.assertIsNone(decide([line('user', '상태'), say('Done: prod 100%.')]))

    def test_blocks_an_offer_that_hides_a_question(self):
        for offer in ('지금처럼 넘어가는 쪽을 원하시면 말씀해 주세요.',
                      '제가 대신 보내길 원하시면 DM인지 어느 채널인지 알려주세요.',
                      '멈춘 동안에도 측정은 계속하길 원하시면 말씀해 주세요. 부딪히지 않습니다.'):
            with self.subTest(offer):
                self.assertEqual(decide([line('user', '상태'), say('끝났습니다.\n\n' + offer)]), 'block')

    def test_allows_questions_decisions_and_standing_offers(self):
        for reply in ('멈췄다 떼면 지금처럼 넘어가게 할까요, 제자리로 돌아오게 할까요?',
                      '사용자가 원하면 켤 수 있는 설정으로 두었습니다. 결과는 표에 있습니다.',
                      '폰이 필요하시면 말씀해 주세요. 바로 멈추고 되돌리겠습니다.',
                      '`원하시면 말씀해 주세요` 같은 문장을 막습니다.'):
            with self.subTest(reply):
                self.assertIsNone(decide([line('user', '상태'), say(reply)]))

    def test_blocks_corner_brackets(self):
        for reply in ('화면의 「시뮬레이션」을 누릅니다.', '『가이드』를 고쳤습니다.', '【공지】 배포했습니다.'):
            with self.subTest(reply):
                self.assertEqual(decide([line('user', '상태'), say(reply)]), 'block')

    def test_allows_double_quotes_and_brackets_in_code(self):
        for reply in ('화면의 "시뮬레이션"을 누릅니다.', '정규식 `[「」]`을 더했습니다.'):
            with self.subTest(reply):
                self.assertIsNone(decide([line('user', '상태'), say(reply)]))

    def test_does_not_block_twice(self):
        self.assertIsNone(decide([line('user', '한글로'), say(ENGLISH)], active=True))


if __name__ == '__main__':
    unittest.main()
