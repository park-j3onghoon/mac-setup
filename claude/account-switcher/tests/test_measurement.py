import json
import os
from pathlib import Path
import stat
import tempfile
import time
import tracemalloc
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timezone

from helpers import NOW, make_app
from macos import KeychainError, Vault
from measurement import Measurement, TokenTail, observe, quota_deltas, summarize
from storage import State, read_json
from transcript_usage import project


def event(key, at, output=3, cached=10, content='private conversation text'):
    return {'type': 'assistant', 'timestamp': datetime.fromtimestamp(at, timezone.utc).isoformat(),
            'message': {'id': key, 'model': 'claude-opus-5-5', 'content': content,
                        'usage': {'input_tokens': 1, 'cache_creation_input_tokens': 2,
                                  'cache_read_input_tokens': cached, 'output_tokens': output}}}


def snapshot(at, percent, reset=NOW + 5000, **extra):
    return {'observed_at': at, 'captured_at': at, 'active': 'personal@example.com',
            'switched': False, 'errors': {}, 'usage': {'personal@example.com': {
                'checked_at': at, 'windows': [{'name': 'five_hour', 'percent': percent,
                                             'resets_at': reset, 'blocked': False}]}}, **extra}


class TokenTailTests(unittest.TestCase):
    def test_oversized_partial_line_is_skipped_with_bounded_memory(self):
        """큰 미완성 줄은 제한된 메모리로 건너뛰고 뒤에 완성된 정상 요청은 센다."""
        path = self.append('large.jsonl', [], self.now)
        self.tail.sample(self.now)
        path.write_bytes(b'x' * (8 << 20))
        os.utime(path, (self.now + 30, self.now + 30))
        tracemalloc.start()
        try:
            result = self.tail.sample(self.now + 30)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 4 << 20)
        self.assertGreater(result['read_errors'], 0)
        with path.open('a') as stream:
            stream.write('remaining oversized content\n')
        self.append('large.jsonl', [event('valid', self.now + 60)], self.now + 60)

        result = self.tail.sample(self.now + 60)

        self.assertEqual(result['by_model']['claude-opus-5-5']['requests'], 1)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = time.time()
        self.tail = TokenTail(self.root, self.now)

    def append(self, name, rows, at):
        p = self.root / name
        with p.open('a') as stream:
            for row in rows:
                stream.write(json.dumps(row) + '\n')
        os.utime(p, (at, at))
        return p

    def test_stream_fragments_and_fork_copies_are_counted_once(self):
        self.append('a.jsonl', [event('a', self.now)], self.now)
        self.assertTrue(self.tail.sample(self.now)['baseline'])
        a = event('a', self.now + 30, output=5)
        b = event('b', self.now + 50, output=7, cached=20)
        self.append('a.jsonl', [a, a, b], self.now + 60)
        counts = self.tail.sample(self.now + 60)['by_model']['claude-opus-5-5']
        self.assertEqual(counts, {'input_tokens': 1, 'cache_creation_input_tokens': 2,
                                 'cache_read_input_tokens': 20, 'output_tokens': 9, 'requests': 1})
        self.append('fork.jsonl', [a, b], self.now + 120)
        counts = self.tail.sample(self.now + 120)['by_model']['claude-opus-5-5']
        self.assertEqual(sum(counts.values()), 0)

    def test_budgeted_scan_resumes_at_record_boundary_and_counts_each_request_once(self):
        self.tail.sample(self.now)
        self.append('activity.jsonl', [event(str(i), self.now + 5) for i in range(3)], self.now + 5)
        with patch('measurement.SAMPLE_BYTES', 1):
            samples = [self.tail.sample(self.now + 6 + i) for i in range(4)]
        self.assertEqual([s['scan_deferred'] for s in samples], [True, True, False, False])
        self.assertEqual(sum(s['by_model'].get('claude-opus-5-5', {}).get('requests', 0)
                             for s in samples), 3)

    def test_budgeted_scan_finishes_one_pass_over_multiple_files(self):
        self.tail.sample(self.now)
        for i in range(4):
            self.append(str(i) + '.jsonl', [event(str(i), self.now + 1)], self.now + 1)
        with patch('measurement.SAMPLE_BYTES', 1):
            scans = [self.tail.sample(self.now + 1 + i) for i in range(4)]
        self.assertEqual([scan['scan_deferred'] for scan in scans], [True, True, True, False])
        self.assertEqual(sum(scan['by_model']['claude-opus-5-5']['requests'] for scan in scans), 4)

    def test_file_changed_after_its_batch_is_found_on_the_following_scan(self):
        self.tail.sample(self.now)
        paths = [self.append(str(i) + '.jsonl', [event(str(i), self.now + 1)], self.now + 1) for i in range(3)]
        with patch.object(self.tail, 'discover', return_value=(paths, 0)), patch('measurement.SAMPLE_BYTES', 1):
            self.tail.sample(self.now + 5)
            self.append('0.jsonl', [event('later', self.now + 10)], self.now + 10)
            self.tail.sample(self.now + 20)
            self.tail.sample(self.now + 40)
            following = self.tail.sample(self.now + 60)
        self.assertEqual(following['by_model']['claude-opus-5-5']['requests'], 1)

    def test_partial_json_line_is_retried_without_losing_tokens(self):
        p = self.append('a.jsonl', [], self.now)
        self.tail.sample(self.now)
        raw = json.dumps(event('a', self.now + 50))
        p.write_text(raw[:len(raw)//2])
        os.utime(p, (self.now + 60, self.now + 60))
        self.assertEqual(self.tail.sample(self.now + 60)['by_model'], {})
        with p.open('a') as stream:
            stream.write(raw[len(raw)//2:] + '\n')
        os.utime(p, (self.now + 120, self.now + 120))
        self.assertEqual(self.tail.sample(self.now + 120)['by_model']['claude-opus-5-5']['requests'], 1)

    def test_truncated_file_does_not_recount_a_previous_response(self):
        p = self.append('a.jsonl', [event('a', self.now, content='x' * 500)], self.now)
        self.tail.sample(self.now)
        p.write_text(json.dumps(event('a', self.now)) + '\n' +
                     json.dumps(event('b', self.now + 50)) + '\n')
        os.utime(p, (self.now + 60, self.now + 60))
        counts = self.tail.sample(self.now + 60)['by_model']['claude-opus-5-5']
        self.assertEqual(counts['requests'], 1)
        self.assertEqual(counts['cache_read_input_tokens'], 10)

    def test_startup_does_not_treat_historical_tokens_as_current_usage(self):
        self.append('a.jsonl', [event('a', self.now - 20, output=10000)], self.now)
        self.assertEqual(self.tail.sample(self.now)['by_model'], {})
        self.append('a.jsonl', [event('a', self.now + 10, output=10002)], self.now + 60)
        self.assertEqual(self.tail.sample(self.now + 60)['by_model']['claude-opus-5-5']['output_tokens'], 2)

    def test_directory_cache_keeps_appends_and_discovers_new_files_immediately(self):
        """목록은 재사용하되 기존 대화 append와 새 하위 폴더의 첫 요청은 빠짐없이 센다."""
        self.append('a.jsonl', [event('a', self.now)], self.now)
        self.tail.sample(self.now)
        self.append('a.jsonl', [event('b', self.now + 30)], self.now + 30)
        with patch('measurement.os.scandir', wraps=os.scandir) as scan:
            counts = self.tail.sample(self.now + 30)['by_model']['claude-opus-5-5']
        self.assertEqual(counts['requests'], 1)
        self.assertEqual(scan.call_count, 0)
        (self.root / 'new-project').mkdir()
        self.append('new-project/new.jsonl', [event('c', self.now + 60)], self.now + 60)

        counts = self.tail.sample(self.now + 60)['by_model']['claude-opus-5-5']

        self.assertEqual(counts['requests'], 1)

    def test_large_record_without_usage_is_skipped_without_tokenizing(self):
        """1MB 넘는 줄이라도 usage와 assistant가 없는 기록(도구 결과 등)은 토크나이저로 훑지 않고 건너뛴다."""
        self.tail.sample(self.now)
        result = {'type': 'user', 'timestamp': event('x', self.now)['timestamp'],
                  'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'x' * (2 << 20)}]}}
        self.append('tool.jsonl', [result, event('after', self.now + 10)], self.now + 10)

        with patch('measurement.project', wraps=project) as projected:
            counts = self.tail.sample(self.now + 10)

        projected.assert_not_called()
        self.assertEqual(counts['by_model']['claude-opus-5-5']['requests'], 1)
        self.assertEqual(counts['read_errors'], 0)

    def test_deleted_and_inactive_file_offsets_expire_without_losing_resumed_usage(self):
        """삭제·2시간 비활성 파일 offset은 지우고 다시 쓰인 오래된 대화의 새 요청은 센다."""
        removed = self.append('removed.jsonl', [event('a', self.now)], self.now)
        self.append('old.jsonl', [event('b', self.now)], self.now)
        self.tail.sample(self.now)
        removed.unlink()

        self.tail.sample(self.now + 7201)

        self.assertFalse(self.tail.files)
        self.append('old.jsonl', [event('c', self.now + 7202)], self.now + 7202)
        counts = self.tail.sample(self.now + 7202)['by_model']['claude-opus-5-5']
        self.assertEqual(counts['requests'], 1)


class ColdTranscriptTests(unittest.TestCase):
    """측정 중 지금 쓰이지 않는 과거 대화 기록은 드물게 확인하고, 세션 레지스트리에 다시 올라온 대화만 바로 본다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.projects, self.sessions = root / 'projects', root / 'sessions'
        (self.projects / 'project').mkdir(parents=True)
        self.sessions.mkdir()
        self.now = time.time()
        self.old = self.projects / 'project' / 'old-session.jsonl'
        self.old.write_text(json.dumps(event('a', self.now - 9000)) + '\n')
        os.utime(self.old, (self.now - 9000, self.now - 9000))
        self.tail = TokenTail(self.projects, self.now)
        self.tail.sample(self.now)

    def stats_of_old(self, at):
        old, stat = self.old, Path.stat
        with patch.object(Path, 'stat', autospec=True,
                          side_effect=lambda path, **kwargs: stat(path, **kwargs)) as stats:
            result = self.tail.sample(at)
        return sum(call.args[0] == old for call in stats.call_args_list), result

    def test_transcript_of_no_live_session_is_checked_every_half_hour(self):
        """레지스트리에 없는 대화의 오래된 기록은 2분이 아니라 30분마다 stat한다."""
        checks = [self.stats_of_old(self.now + offset)[0] for offset in (130, 600, 1810)]

        self.assertEqual(checks, [0, 0, 1])

    def test_folders_of_quiet_sessions_wait_for_the_full_rescan(self):
        """레지스트리에 없는 대화의 subagents 폴더는 표본마다 stat하지 않고 30분마다의 전체 재탐색에서만 본다."""
        agents = self.projects / 'project' / 'old-session' / 'subagents'
        agents.mkdir(parents=True)
        self.tail.sample(self.now + 1)
        stat = Path.stat
        with patch.object(Path, 'stat', autospec=True,
                          side_effect=lambda path, **kwargs: stat(path, **kwargs)) as stats:
            self.tail.sample(self.now + 60)

        self.assertNotIn(agents, [call.args[0] for call in stats.call_args_list])

    def test_resumed_session_is_checked_at_once_and_counted(self):
        """과거 대화가 다시 열려 레지스트리에 오르면 다음 표본에서 바로 그 기록의 새 요청을 센다."""
        (self.sessions / '4242.json').write_text(json.dumps({'pid': 4242, 'sessionId': 'old-session'}))
        with self.old.open('a') as stream:
            stream.write(json.dumps(event('b', self.now + 50)) + '\n')
        os.utime(self.old, (self.now + 50, self.now + 50))

        checks, result = self.stats_of_old(self.now + 60)

        self.assertEqual(checks, 1)
        self.assertEqual(result['by_model']['claude-opus-5-5']['requests'], 1)


class QuotaDeltaTests(unittest.TestCase):
    def test_delta_and_duration_are_actual_observations(self):
        d = quota_deltas(snapshot(NOW, 70), snapshot(NOW + 63, 76, reset=NOW + 5000.4))[0]
        self.assertTrue(d['valid'])
        self.assertEqual((d['delta_pp'], d['seconds']), (6, 63))

    def test_reset_and_decreasing_counter_are_rejected(self):
        for following in (snapshot(NOW + 60, 1, reset=NOW + 23000),
                          snapshot(NOW + 60, 69), snapshot(NOW + 6000, 71)):
            self.assertFalse(quota_deltas(snapshot(NOW, 70), following)[0]['valid'])

    def test_saturated_counter_is_marked_as_incomplete_evidence(self):
        self.assertTrue(quota_deltas(snapshot(NOW, 98), snapshot(NOW + 60, 100))[0]['saturated'])


def active_plan(state, start):
    state.save('monitoring', {'schema': 1, 'status': 'active', 'starts_at': start,
                              'ends_at': start + 14 * 86400, 'next_review_at': start + 86400})


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = State(Path(self.tmp.name) / 'state')
        self.projects = Path(self.tmp.name) / 'projects'
        self.projects.mkdir()
        active_plan(self.state, NOW - 60)
        self.meter = Measurement(self.state, self.projects)
        self.meter.tokens = TokenTail(self.projects, NOW)

    def test_next_process_resumes_from_the_last_complete_row_without_a_second_file(self):
        """측정 행은 날짜 파일에만 한 번 쓰고(fsync 한 번), 다음 프로세스는 그 파일의 마지막 완성 줄에서 이어 간다."""
        self.meter.record(snapshot(NOW, 70), NOW)
        with patch('measurement.os.fsync', wraps=os.fsync) as synced:
            row = self.meter.record(snapshot(NOW + 60, 73), NOW + 60)
        path = next((self.state.root / 'measurements').glob('*.jsonl'))
        with path.open('a') as stream:
            stream.write('{"captured_at": 1')

        resumed = Measurement(self.state, self.projects)

        self.assertEqual(synced.call_count, 1)
        self.assertFalse((self.state.root / 'measurement_latest.json').exists())
        self.assertEqual(resumed.previous, row)
        self.assertEqual(summarize(self.state)['latest'], row)

    def test_nothing_is_measured_without_a_monitoring_plan(self):
        """관측 계획이 없으면(monitor-start 전, monitoring.json 삭제) 대화 기록을 훑지 않고 측정 행도 쓰지 않는다."""
        (self.state.root / 'monitoring.json').unlink()
        self.meter.tokens = Mock()

        row = self.meter.record(snapshot(NOW, 70), NOW)

        self.assertIsNone(row)
        self.meter.tokens.sample.assert_not_called()
        self.assertFalse((self.state.root / 'measurements').exists())

    def test_history_pairs_tokens_and_usage_without_saving_content(self):
        self.meter.record(snapshot(NOW, 70), NOW)
        p = self.projects / 'a.jsonl'
        p.write_text(json.dumps(event('a', NOW + 50)) + '\n')
        os.utime(p, (NOW + 60, NOW + 60))
        row = self.meter.record(snapshot(NOW + 60, 73), NOW + 60)
        self.assertEqual(row['token_account_estimate'], 'personal@example.com')
        self.assertEqual(row['quota_deltas'][0]['delta_pp'], 3)
        summary = summarize(self.state)
        self.assertEqual(summary['windows'][0]['max_delta_pp'], 3)
        files = list((self.state.root / 'measurements').glob('*.jsonl'))
        self.assertEqual(len(files), 1)
        raw = files[0].read_text()
        self.assertNotIn('private conversation text', raw)
        self.assertNotIn('"id":"a"', raw)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)

    def test_account_swap_excludes_token_attribution(self):
        self.meter.record(snapshot(NOW, 70), NOW)
        row = self.meter.record(snapshot(NOW + 60, 73, switched=True), NOW + 60)
        self.assertIsNone(row['token_account_estimate'])
        self.assertEqual(row['quota_deltas'][0]['delta_pp'], 3)

    def test_failed_account_read_is_not_reused_as_fresh_data(self):
        self.meter.record(snapshot(NOW, 70), NOW)
        row = self.meter.record(snapshot(NOW + 60, 70, errors={'personal@example.com': 'http_429'}), NOW + 60)
        self.assertEqual(row['usage'], {})
        self.assertEqual(row['quota_deltas'], [])

    def test_skipped_observations_prevent_attribution_to_same_endpoint_account(self):
        self.meter.record(snapshot(NOW, 10), NOW)
        row = self.meter.record(snapshot(NOW + 60, 15, measurement_gap=True), NOW + 60)
        self.assertIsNone(row['token_account_estimate'])
        self.assertTrue(row['measurement_gap'])

    def test_long_gap_is_not_reported_as_one_minute_peak(self):
        self.meter.record(snapshot(NOW, 70), NOW)
        row = self.meter.record(snapshot(NOW + 600, 90), NOW + 600)
        self.assertIsNone(row['token_account_estimate'])
        self.assertEqual(summarize(self.state)['windows'], [])


class MeasurementRetentionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = State(Path(tmp.name) / 'state')
        self.directory = self.state.root / 'measurements'
        self.directory.mkdir()
        self.meter = Measurement(self.state, Path(tmp.name) / 'projects')

    def write_day(self, at):
        day = datetime.fromtimestamp(at, timezone.utc).strftime('%Y-%m-%d')
        (self.directory / f'{day}.jsonl').write_text('{}\n')
        return day

    def kept(self):
        return sorted(path.stem for path in self.directory.glob('*.jsonl'))

    def test_clock_jumping_a_month_ahead_keeps_the_recent_records(self):
        """시계가 30일 넘게 앞으로 가도 마지막 기록 날짜 기준 30일 안의 측정 기록은 한 주기에 지우지 않는다."""
        days = [self.write_day(NOW - offset * 86400) for offset in (40, 20, 0)]

        self.meter.prune(NOW + 45 * 86400)

        self.assertEqual(self.kept(), days[1:])

    def test_records_older_than_thirty_days_still_expire(self):
        """시계가 정상이면 30일 지난 측정 기록은 지금처럼 지운다."""
        days = [self.write_day(NOW - offset * 86400) for offset in (40, 20, 0)]

        self.meter.prune(NOW)

        self.assertEqual(self.kept(), days[1:])


class ObserverTests(unittest.TestCase):
    def test_unchanged_credentials_skip_backup_but_refresh_token_changes_are_saved(self):
        """접근 토큰이 같아도 갱신 토큰 변경은 저장하고 동일한 인증정보의 반복 저장은 생략한다."""
        for mode in ('switcher', 'measurement'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                app = make_app(tmp)
                app.api.percent['token-personal'] = 20
                app.vault.read_active_for_measurement = app.vault.read_active
                app.vault.write = Mock(wraps=app.vault.write)
                with patch('measurement.time.time', return_value=NOW):
                    for _ in range(10):
                        observe(app) if mode == 'measurement' else app.tick(apply=True, now=NOW)
                    app.vault.write.assert_not_called()
                    app.vault.active['claudeAiOauth']['refreshToken'] = 'rotated-only-refresh'
                    observe(app) if mode == 'measurement' else app.tick(apply=True, now=NOW)
                self.assertEqual(app.vault.write.call_count, 1)
                self.assertEqual(app.vault.read('personal@example.com')['oauth']['refreshToken'],
                                 'rotated-only-refresh')

    def test_measurement_refreshes_only_inactive_account_and_does_not_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = make_app(tmp)
            app.vault.read_active_for_measurement = app.vault.read_active
            b = app.vault.read('work@example.com')
            b['oauth']['expiresAt'] = (NOW - 1) * 1000
            app.vault.write('work@example.com', b)
            with patch('measurement.time.time', return_value=NOW):
                result = observe(app)
            self.assertEqual(app.api.refreshes, 1)
            self.assertEqual(app.vault.active_writes, 0)
            self.assertEqual(result['source'], 'measurement_only')
            self.assertEqual(set(result['usage']), set(app.accounts))

    def test_halted_measurement_reads_only_the_live_login_without_a_prompt(self):
        """멈춘 동안 측정은 승인창 없는 읽기로 지금 로그인만 재고, 승인창이 뜰 수 있는 보관본(security 항목) 읽기는 하지 않는다."""
        with tempfile.TemporaryDirectory() as tmp:
            app = make_app(tmp)
            app.vault.read_active_for_measurement = app.vault.read_active
            app.state.save('halt', {'reason': 'Keychain read failed'})

            with patch.object(app.vault, 'read', wraps=app.vault.read) as read, \
                    patch('measurement.time.time', return_value=NOW):
                result = observe(app)

            read.assert_not_called()
            self.assertEqual(set(result['usage']), {'personal@example.com'})
            self.assertEqual(result['errors'], {'work@example.com': 'writer_halted'})

    def test_unchanged_claude_config_is_parsed_once_and_a_login_change_is_still_seen(self):
        """측정 조회는 ~/.claude.json이 그대로면 한 번만 파싱하고, 조회 중 로그인이 바뀌면 지금처럼 알아챈다."""
        with tempfile.TemporaryDirectory() as tmp:
            app = make_app(tmp)
            app.vault.read_active_for_measurement = app.vault.read_active
            config = app.live.config
            with patch('measurement.read_json', wraps=read_json) as parsed, patch('measurement.time.time', return_value=NOW):
                observe(app)
                once = [call.args[0] for call in parsed.call_args_list].count(config)
                app.api.before_usage = lambda: app.live.write_account(app.vault.read('work@example.com')['account'])
                changed = observe(app)['identity_changed']

            self.assertEqual(once, 1)
            self.assertTrue(changed)

    def test_native_reader_refuses_to_open_a_prompt_without_existing_grant(self):
        keychain = Mock()
        keychain.read.side_effect = KeychainError('no UI allowed')
        with self.assertRaises(KeychainError):
            Vault(keychain, 'test').read_active_for_measurement()
        keychain.read.assert_called_once()

    def test_native_reader_uses_framework_without_a_secret_subprocess(self):
        keychain = Mock()
        keychain.read.return_value = {'secret': 'sensitive'}
        self.assertEqual(Vault(keychain, 'test').read_active_for_measurement(), {'secret': 'sensitive'})
        keychain.read.assert_called_once_with('Claude Code-credentials', Vault(keychain, 'test').username)

    def test_denied_native_read_uses_saved_account_without_refreshing_active_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = make_app(tmp)
            app.vault.read_active_for_measurement = Mock(side_effect=KeychainError('no UI allowed'))
            with patch('measurement.time.time', return_value=NOW):
                result = observe(app)
                observe(app)
            self.assertEqual(set(result['usage']), set(app.accounts))
            self.assertEqual(app.api.refreshes, 0)
            self.assertEqual(app.vault.active_writes, 0)


if __name__ == '__main__':
    unittest.main()
