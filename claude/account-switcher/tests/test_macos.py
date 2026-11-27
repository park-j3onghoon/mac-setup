import subprocess
import unittest

from macos import process_arguments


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
