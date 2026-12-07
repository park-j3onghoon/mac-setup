import json
from pathlib import Path
import subprocess
import tempfile
import unittest

FILTER = Path(__file__).with_name('codex-permission-filter.py')


class PermissionFilterTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.transcript = self.root / 'rollout.jsonl'
        self.received = self.root / 'received.json'
        self.hook = self.root / 'cmux-hook.sh'
        self.hook.write_text(f'#!/bin/sh\ncat > "{self.received}"\necho cmux-output\nexit 3\n')
        self.hook.chmod(0o755)

    def tearDown(self):
        self.temporary.cleanup()

    def write(self, *reviewers, tail=''):
        turns = [{'type': 'turn_context', 'payload': {'approvals_reviewer': reviewer}} for reviewer in reviewers]
        self.transcript.write_text(''.join(json.dumps(turn) + '\n' for turn in turns) + tail)

    def request(self, transcript):
        """Codex 0.174.0 PermissionRequest 훅 입력의 필수 필드로 cmux 훅 앞의 필터를 실행한다."""
        payload = json.dumps({
            'session_id': 'session', 'transcript_path': transcript, 'cwd': '/work', 'hook_event_name': 'PermissionRequest',
            'model': 'model', 'permission_mode': 'default', 'tool_name': 'Bash', 'tool_input': {'command': 'ls'},
            'turn_id': 'turn'}).encode()
        result = subprocess.run(['/usr/bin/python3', str(FILTER), str(self.hook)], input=payload,
                                capture_output=True, timeout=10)
        return payload, result

    def test_auto_review_turn_is_not_sent_to_cmux(self):
        self.write('user', 'auto_review')

        _, result = self.request(str(self.transcript))

        self.assertEqual((result.returncode, result.stdout.strip(), result.stderr), (0, b'{}', b''))
        self.assertFalse(self.received.exists())

    def test_user_reviewed_turn_reaches_cmux_unchanged(self):
        """cmux 훅은 같은 입력 바이트를 받고, 필터는 cmux 훅의 표준 출력과 종료 코드를 그대로 돌려준다."""
        self.write('auto_review', 'user')

        payload, result = self.request(str(self.transcript))

        self.assertEqual((result.returncode, result.stdout.strip()), (3, b'cmux-output'))
        self.assertEqual(self.received.read_bytes(), payload)

    def test_unknown_reviewer_reaches_cmux(self):
        """경로가 null이거나, 기록 파일이 없거나, 첫 turn_context 전이면 검토자를 모르므로 cmux 훅에 넘긴다."""
        self.write()
        for transcript in (None, str(self.root / 'missing.jsonl'), str(self.transcript)):
            with self.subTest(transcript=transcript):
                self.received.unlink(missing_ok=True)

                payload, result = self.request(transcript)

                self.assertEqual((result.returncode, self.received.read_bytes()), (3, payload))

    def test_other_lines_and_a_partial_last_line_keep_the_previous_reviewer(self):
        """turn_context 글자가 든 다른 종류의 줄과 Codex가 아직 쓰는 중인 마지막 줄은 검토자를 바꾸지 않는다."""
        other = json.dumps({'type': 'response_item', 'payload': {'output': 'turn_context', 'approvals_reviewer': 'user'}})
        self.write('auto_review', tail=other + '\n{"type":"turn_context","payload":{"approvals_reviewer":"us')

        _, result = self.request(str(self.transcript))

        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.received.exists())
