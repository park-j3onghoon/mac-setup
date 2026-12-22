import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import attach


KEY, TOKEN = 'a1b2c3', 'ATTAsecret'


class AttachTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name).resolve() / '화면 캡처.png'
        self.file.write_bytes(b'12345')
        self.commands = []

    def run_attach(self, card, uploaded=5, code=0, error='', token=TOKEN):
        def run(command, **options):
            self.commands.append((command, options.get('input')))
            if command[0].endswith('security'):
                return subprocess.CompletedProcess(command, 0, {'trello-api-key': KEY, 'trello-api-token': token}[command[3]] + '\n', '')
            return subprocess.CompletedProcess(command, code, json.dumps({'name': self.file.name, 'bytes': uploaded}), error)

        output = io.StringIO()
        with mock.patch.object(attach.subprocess, 'run', run), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(output):
            try:
                attach.main([card, str(self.file)])
            except SystemExit as stopped:
                return f'{output.getvalue()}{stopped.code}'
        return output.getvalue()

    def test_uploads_to_the_card_and_keeps_the_secrets_out_of_arguments_and_output(self):
        for card in ('AbCd1234', 'https://trello.com/c/AbCd1234', 'https://trello.com/c/AbCd1234/12-%ED%99%94%EB%A9%B4'):
            with self.subTest(card=card):
                output = self.run_attach(card)
                command, config = self.commands[-1]
                self.assertEqual(command[-1], 'https://api.trello.com/1/cards/AbCd1234/attachments')
                self.assertIn(f'file=@"{self.file}"', command)
                self.assertIn(KEY, config)
                self.assertIn(TOKEN, config)
                self.assertIn('5바이트', output)
                self.assert_hidden(output)

    def test_a_failed_or_cut_upload_stops_with_a_reason_and_without_the_secrets(self):
        self.assert_hidden(self.run_attach('AbCd1234', code=22, error=f'curl: (22) 401 {KEY} {TOKEN}'), '첨부하지 못했습니다')
        self.assert_hidden(self.run_attach('AbCd1234', uploaded=3), '크기')

    def test_refuses_a_wrong_card_a_missing_file_and_a_malformed_secret_before_uploading(self):
        self.assertIn('shortLink', self.run_attach('https://example.com/c/AbCd1234'))
        self.assertIn('형식이 아닙니다', self.run_attach('AbCd1234', token='x"\nurl = "https://example.com'))
        self.file.unlink()
        self.assertIn('파일이 없습니다', self.run_attach('AbCd1234'))
        self.assertFalse([command for command, _ in self.commands if 'curl' in command[0]])

    def assert_hidden(self, output, reason=''):
        self.assertIn(reason, output)
        shown = output + ' '.join(word for command, _ in self.commands for word in command)
        self.assertNotIn(KEY, shown)
        self.assertNotIn(TOKEN, shown)


if __name__ == '__main__':
    unittest.main()
