import subprocess
import sys
import unittest

from macos import process_arguments, process_environment


class ProcessArgumentsTests(unittest.TestCase):
    def test_arguments_with_spaces_come_back_word_for_word(self):
        """ps는 인자를 공백으로 이어 붙이므로, 공백이 든 훅 설정 JSON과 한글 인자도 다른 프로세스의 argv 그대로 읽는다."""
        argv = ['/bin/bash', '-c', 'read line', 'bash', '--settings',
                '{"hooks": {"Stop": [{"command": "\\"${HOOK_BIN:-hook}\\" stop"}]}}', '한글 인자']
        child = subprocess.Popen(argv, stdin=subprocess.PIPE)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)

        arguments = process_arguments(child.pid)

        self.assertEqual(arguments, argv)


class ProcessEnvironmentTests(unittest.TestCase):
    def test_arguments_and_values_with_an_equals_sign_stay_out_of_the_variables(self):
        """ps -E는 인자와 환경을 공백으로 이어 붙여, 첫 프롬프트의 「ANTHROPIC_BASE_URL=…」나 NODE_OPTIONS 값의 공백 뒤 단어를 환경 변수로 읽었다. 다른 프로세스의 환경을 변수 단위로 읽는다."""
        argv = [sys.executable, '-c', 'import sys; sys.stdin.read()', 'ANTHROPIC_BASE_URL=http://localhost:4000 로 테스트해줘']
        environment = {'CMUX_SURFACE_ID': 'pane-1', 'NODE_OPTIONS': '--max-old-space-size=4096 --trace-warnings'}
        child = subprocess.Popen(argv, stdin=subprocess.PIPE, env=environment)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)

        variables = process_environment(child.pid)

        self.assertEqual({key: variables.get(key) for key in (*environment, 'ANTHROPIC_BASE_URL', '--max-old-space-size')},
                         dict(environment, ANTHROPIC_BASE_URL=None, **{'--max-old-space-size': None}))
