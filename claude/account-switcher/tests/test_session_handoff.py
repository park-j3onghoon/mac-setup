import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import refresh
from test_refresh import (SESSION, SWITCHED_AT, FakeRunner, SessionFixture,
                          limit_error, screen, user_text)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fixture = SessionFixture(tmp.name)
        self.runner = FakeRunner(self.fixture)
        self.restart = self.fixture.restart(self.runner)

    def test_large_api_failure_is_classified_without_reading_the_entire_record(self):
        class LimitedReader(io.BytesIO):
            def read(self, size):
                if not 0 <= size <= 32768:
                    raise AssertionError('unbounded transcript read')
                return super().read(size)
        raw = json.dumps(limit_error('x' * 250000 + ' usage limit reached')).encode()
        row = refresh.compact_record(LimitedReader(raw), 0, len(raw))
        self.assertLess(len(row), 8192)
        self.assertTrue(refresh.is_limit_error(json.loads(row)))
        segmented = limit_error('x')
        segmented['message']['content'] = [{'text': 'x' * 500} for _ in range(200)] + [{'text': 'hit your limit'}]
        raw = json.dumps(segmented).encode()
        row = refresh.compact_record(LimitedReader(raw), 0, len(raw))
        self.assertLess(len(row), 8192)
        self.assertTrue(refresh.is_limit_error(json.loads(row)))

    def test_a_large_record_full_of_escapes_is_skimmed_without_the_tokenizer(self):
        """코드나 JSON이 든 큰 레코드는 API 오류 레코드가 아니면 토크나이저를 거치지 않고, 이스케이프가 32KB 읽기 경계에 걸려도 구조와 앞부분을 그대로 남긴다."""
        head = '<task-notification>'
        body = head + 'x' * (32768 - 60) + '"\\' + 'y' * 70000 + 'code "a\\\\b"\n' * 9000
        raw = json.dumps({'type': 'user', 'promptSource': 'system', 'message': {'content': body}}).encode()

        with patch('refresh.project', side_effect=AssertionError('tokenized a record with no API error')):
            row = refresh.compact_record(io.BytesIO(raw), 0, len(raw))

        content = json.loads(row)['message']['content']
        self.assertEqual((content, len(row) < 8192), (body[:4096].split('\\', 1)[0], True))

    def test_duplicate_registrations_require_the_source_process(self):
        path = self.fixture.home / 'sessions' / '101.json'
        twin = json.loads(path.read_text())
        twin['pid'] = 202
        (path.parent / '202.json').write_text(json.dumps(twin))
        with self.assertRaises(refresh.SessionUnavailable):
            self.restart.session()
        self.restart.ancestors = (202, 1)
        self.assertEqual(self.restart.session()['pid'], 202)

    def test_initially_torn_registration_is_retryable(self):
        (self.fixture.home / 'sessions' / '101.json').write_bytes(b'{')
        with self.assertRaises(refresh.SessionUnavailable):
            self.restart.session()

    def test_shell_free_task_and_old_incomplete_agent_remain_busy(self):
        session = {'pid':101,'sessionId':SESSION}
        process = Mock(return_value=Mock(stdout='', returncode=0))
        self.assertTrue(refresh.background_work(session,{101:[(201,'python3')]},
                                               self.restart.projects, SWITCHED_AT, process))
        self.fixture.subagent({})
        self.assertTrue(refresh.background_work(session,{},self.restart.projects, SWITCHED_AT, process))

    def agent_busy(self, started_at=0):
        return refresh.background_work({'pid': 101, 'sessionId': SESSION, 'startedAt': started_at}, {},
                                       self.restart.projects, SWITCHED_AT, Mock())

    def test_agent_marked_finished_is_not_busy(self):
        self.fixture.subagent({'finished': True})
        self.assertFalse(self.agent_busy())

    def test_agent_resumed_after_an_earlier_completion_is_busy(self):
        notice = '<task-notification><task-id>abc</task-id><status>completed</status></task-notification>'
        self.fixture.transcript({'type': 'queue-operation', 'operation': 'enqueue', 'content': notice})
        self.fixture.subagent({'agentType': 'general-purpose'})
        self.assertTrue(self.agent_busy())

    def test_agents_are_looked_up_beside_the_transcript_and_a_finished_mark_is_read_once(self):
        """하위 에이전트는 세션 대화 기록 옆 폴더에서 찾고(다른 프로젝트 폴더를 훑지 않음), 끝난 표시는 meta 파일이 바뀔 때까지 다시 읽지 않는다."""
        self.fixture.transcript(user_text('리뷰해 줘'))
        self.fixture.subagent({'finished': True})
        decoy = self.fixture.home / 'projects' / '-Users-elsewhere' / SESSION / 'subagents'
        decoy.mkdir(parents=True)
        (decoy / 'agent-old.jsonl').write_text('{}\n')
        session = {'pid': 101, 'sessionId': SESSION, 'startedAt': 0, 'cwd': '/Users/test'}

        with patch.object(Path, 'read_text', autospec=True, side_effect=Path.read_text) as reads:
            busy = [refresh.background_work(session, {}, self.restart.projects, SWITCHED_AT, Mock()) for _ in range(2)]

        self.assertEqual(busy, [False, False])
        self.assertEqual(len([call for call in reads.call_args_list if call.args[0].name.endswith('.meta.json')]), 1)

    def test_agent_left_by_an_earlier_process_is_not_busy(self):
        self.fixture.subagent({}, written=SWITCHED_AT - 60)
        self.assertFalse(self.agent_busy(started_at=SWITCHED_AT * 1000))

    def test_real_user_text_with_command_tag_ends_limit_stop(self):
        self.fixture.transcript(limit_error(), user_text('<task-notification> My question'))
        self.assertFalse(self.restart.limited())

    def test_overlay_below_form_is_not_the_current_prompt(self):
        self.assertFalse(refresh.input_ready(screen() + '\nConfirm operation? [yes/no]'))

    def test_restart_seen_by_a_later_helper_is_continued_once(self):
        self.fixture.transcript(limit_error())
        refresh.record_switch(self.fixture.state, SWITCHED_AT)
        self.runner.restarts = False
        self.assertEqual(self.restart.run(), 'restart_refused:not_relaunchable')

        self.fixture.register('idle', self.fixture.clock())
        outcomes = [self.fixture.restart(self.runner).run()]
        self.fixture.note(user_text(refresh.CONTINUE_PROMPT))  # as Claude Code records the typed prompt
        outcomes.append(self.fixture.restart(self.runner).run())

        self.assertEqual(outcomes, ['continued_after_restart', 'no_switch'])
        self.assertEqual(self.runner.typed, ['/restart', refresh.CONTINUE_PROMPT])
