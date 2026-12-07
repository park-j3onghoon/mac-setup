import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import prompt_hook
import refresh_hook
from storage import write_json

HERE = Path(prompt_hook.__file__).resolve().parent
SESSION = 'aaaaaaaa-1111-2222-3333-444444444444'
TEXT = '/restart'


class PromptHookTests(unittest.TestCase):
    """도우미가 대화에 넣는 글자에 사용자 글자가 섞인 프롬프트를 모델에 가기 전에 막는 UserPromptSubmit 훅(12-03 사용자 결정: 입력 경합 훅)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.marks = self.root / prompt_hook.MARKS

    def test_the_helper_s_own_prompt_passes_and_its_mark_goes(self):
        """도우미가 표시한 글자와 앞뒤 공백만 다른 프롬프트는 도우미의 입력이라 통과시키고 표시를 지운다. 도우미는 지워진 표시를 통과로 본다."""
        with prompt_hook.typing_into(self.root, 'session', SESSION, TEXT) as verdict:
            reason = prompt_hook.judge(self.marks, SESSION, f' {TEXT}\n')

            self.assertEqual((reason, verdict()), (None, 'passed'))

    def test_a_prompt_with_the_user_s_keys_joined_is_blocked_once(self):
        """표시한 글자를 담았지만 같지 않은 프롬프트는 사용자 글자가 섞인 것이라 이유를 붙여 막고, 도우미가 알도록 표시에 막았다고 남긴다. 막은 뒤에는 같은 프롬프트도 통과해 사용자가 막힌 글을 다시 보낼 수 있다."""
        with prompt_hook.typing_into(self.root, 'session', SESSION, TEXT) as verdict:
            reason = prompt_hook.judge(self.marks, SESSION, TEXT + '가')
            again = prompt_hook.judge(self.marks, SESSION, TEXT + '가')

            self.assertEqual((verdict(), again), ('blocked', None))
        self.assertIn('「/restart」', reason)

    def test_prompts_of_the_user_pass_and_leave_the_mark(self):
        """다른 세션의 프롬프트와, 표시한 글자를 담지 않은 같은 세션의 프롬프트는 사용자 것이라 통과시키고 표시는 그대로 둔다."""
        with prompt_hook.typing_into(self.root, 'session', SESSION, TEXT) as verdict:
            reasons = [prompt_hook.judge(self.marks, 'another-session', 'x' + TEXT),
                       prompt_hook.judge(self.marks, SESSION, '다음 작업 해 줘')]

            self.assertEqual((reasons, verdict()), ([None, None], None))

    def test_a_mark_left_past_its_time_lets_prompts_through_and_goes(self):
        """도우미가 지우지 못하고 끝나 MARK_SECONDS가 지난 표시는 프롬프트를 막지 않고 지워져, 셸 단계의 빠른 길이 돌아온다."""
        self.marks.mkdir()
        write_json(self.marks / 'session.json', {'session_id': SESSION, 'text': TEXT, 'until': time.time() - 1})

        reason = prompt_hook.judge(self.marks, SESSION, 'x' + TEXT)

        self.assertEqual((reason, list(self.marks.iterdir())), (None, []))

    def test_the_hook_ends_in_the_shell_without_reading_its_input_while_no_helper_types(self):
        """표시가 없으면(폴더가 없거나 비었으면) 셸 단계가 입력을 읽지 않고 Python도 띄우지 않은 채 0으로 끝난다. 표준 입력을 열어 둔 채 끝나고, 없는 Python 경로를 줘도 실패하지 않는다."""
        environment = dict(os.environ, ACCOUNT_SWITCHER_STATE_DIR=str(self.root))
        for case in ('no folder', 'empty folder'):
            with self.subTest(case):
                if case == 'empty folder':
                    self.marks.mkdir()
                hook = subprocess.Popen(['/bin/sh', str(HERE / 'prompt_hook.sh'), '/nonexistent/python'],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=environment)

                status = hook.wait(timeout=5)
                output, _ = hook.communicate()

                self.assertEqual((status, output), (0, b''))

    def test_the_hook_judges_in_python_in_the_state_folder_of_the_stop_hook(self):
        """표시가 있으면 셸 단계가 Python 판정으로 넘긴다. ACCOUNT_SWITCHER_STATE_DIR가 없으면 Stop 훅(refresh_hook.py)과 같은 상태 폴더의 표시를 본다."""
        here = self.root / 'repository/claude/account-switcher'
        here.mkdir(parents=True)
        for name in ('prompt_hook.sh', 'prompt_hook.py', 'storage.py'):
            shutil.copy(HERE / name, here / name)
        state = (here / os.path.relpath(refresh_hook.DEFAULT_STATE, HERE)).resolve()
        state.mkdir(parents=True)
        environment = {key: value for key, value in os.environ.items() if key != 'ACCOUNT_SWITCHER_STATE_DIR'}
        payload = json.dumps({'session_id': SESSION, 'prompt': 'x' + TEXT, 'hook_event_name': 'UserPromptSubmit'})

        with prompt_hook.typing_into(state, 'session', SESSION, TEXT):
            hook = subprocess.run(['/bin/sh', str(here / 'prompt_hook.sh'), sys.executable], input=payload,
                                  capture_output=True, text=True, env=environment, timeout=10)

        self.assertEqual((hook.returncode, json.loads(hook.stdout)['decision']), (0, 'block'))


if __name__ == '__main__':
    unittest.main()
