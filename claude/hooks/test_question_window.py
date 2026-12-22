import json
from pathlib import Path
import tempfile
import unittest

from question_window import HOW_TO_ASK, handle


def typed(text):
    return {'type': 'user', 'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': text}}


def typed_with_image(text):
    return {'type': 'user', 'origin': {'kind': 'human'},
            'message': {'role': 'user', 'content': [{'type': 'image'}, {'type': 'text', 'text': text}]}}


def typed_while_working(text):
    return {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': text, 'origin': {'kind': 'human'}}}


def answered(header, answer):
    return {'type': 'user', 'toolUseResult': {'questions': [{'header': header, 'question': '질문?'}],
                                              'answers': {'질문?': answer}}}


def agent_report(text):
    return {'type': 'user', 'origin': {'kind': 'agent', 'by': 'human'}, 'message': {'role': 'user', 'content': text}}


class QuestionWindowTests(unittest.TestCase):
    def decision(self, count, *rows):
        with tempfile.NamedTemporaryFile('w', suffix='.jsonl', encoding='utf-8') as transcript:
            transcript.writelines(json.dumps(row, ensure_ascii=False) + '\n' for row in rows)
            transcript.flush()
            result = handle({'tool_input': {'questions': [{'question': str(number)} for number in range(count)]},
                             'transcript_path': transcript.name})
        return result and result['hookSpecificOutput']['permissionDecision']

    def test_settings_run_the_check_once(self):
        settings = Path(__file__).resolve().parents[1] / 'settings.json'
        groups = json.loads(settings.read_text())['hooks']['PreToolUse']
        hooks = [hook for group in groups if group['matcher'] == '^AskUserQuestion$'
                 for hook in group['hooks'] if 'question_window.py' in hook['command']]
        self.assertEqual(len(hooks), 1)

    def test_one_question_always_opens(self):
        self.assertIsNone(self.decision(1, typed('이거 고쳐줘')))

    def test_several_questions_need_the_user_to_choose_all_at_once(self):
        self.assertEqual(self.decision(2, typed('이거 고쳐줘')), 'deny')
        self.assertEqual(self.decision(4, answered(HOW_TO_ASK, '하나씩 (Recommended)')), 'deny')
        self.assertEqual(self.decision(4, answered('배포', '한 번에 배포')), 'deny')
        self.assertEqual(self.decision(4, agent_report('한번에 물어보세요')), 'deny')
        for row in (answered(HOW_TO_ASK, '한 번에'), typed('지금 한번에 다 물어봐'), typed_with_image('한꺼번에 물어봐'),
                    typed_while_working('지금 한번에 다 물어봐 작업은 나중에 하고')):
            with self.subTest(row=row):
                self.assertIsNone(self.decision(4, typed('이거 고쳐줘'), row))

    def test_the_choice_ends_when_the_user_speaks_again(self):
        self.assertEqual(self.decision(3, answered(HOW_TO_ASK, '한 번에'), typed('다음 일 해줘')), 'deny')
        self.assertIsNone(self.decision(3, answered(HOW_TO_ASK, '한 번에'), answered('배포', '보류')))


if __name__ == '__main__':
    unittest.main()
