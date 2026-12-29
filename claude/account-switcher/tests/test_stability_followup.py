import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import ctypes
import select
import signal
import sys

import api
import macos
import switcher
import background_sessions
import launch_options
import managed_session
import plugin_recovery
import prompt_hook
import refresh
import refresh_hook
from switchcore import cmux
import measurement
import monitoring
import storage
from test_measurement import event


class StabilityFollowupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = storage.State(self.root / 'state')
        self.projects = self.root / 'projects'
        self.projects.mkdir()
        self.now = time.time()

    def dayfile(self, data, day='2020-01-02'):
        folder = self.state.root / 'measurements'
        folder.mkdir(exist_ok=True)
        path = folder / (day + '.jsonl')
        path.write_bytes(data)
        return path

    def test_quiet_tail_after_complete_event_keeps_file_identity(self):
        path = self.projects / 'a.jsonl'
        path.write_bytes(json.dumps(event('key', self.now)).encode() + b'\n{"incomplete":')
        tail = measurement.TokenTail(self.projects, self.now)
        tail.sample(self.now)
        with patch.object(Path, 'open', autospec=True, side_effect=Path.open) as opened:
            tail.sample(self.now + 1)
        self.assertEqual(opened.call_count, 0)

    def test_live_registry_eventually_observes_in_place_updates(self):
        folder = self.root / 'sessions'
        folder.mkdir()
        registration = folder / '1.json'
        registration.write_text('{"sessionId":"a"}')
        tail = measurement.TokenTail(self.projects, self.now)
        tail.watch_sessions(self.now)
        registration.write_text('{"sessionId":"b"}')
        tail.watch_sessions(self.now + measurement.LIVE_COLD_SECONDS + 1)
        self.assertEqual(tail.live, {'b'})

    def test_false_token_counter_does_not_count_as_a_request(self):
        tail = measurement.TokenTail(self.projects, self.now)
        tail.sample(self.now)
        rows = [event('bad', self.now, output=False), event('good', self.now)]
        (self.projects / 'a.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
        result = tail.sample(self.now + 1)
        self.assertEqual(result['by_model']['claude-opus-5-5']['requests'], 1)
        self.assertEqual(result['read_errors'], 1)

    def test_retry_after_fsync_with_following_append(self):
        path = self.dayfile(b'previous\nours\nfollowing\n')
        info = path.stat()
        meter = measurement.Measurement(self.state, self.projects)
        meter.appended = (path, (info.st_dev, info.st_ino), 9, b'ours\n', {'captured_at': 10})
        meter.pending = ('in memory',)
        meter.recover_append()
        self.assertIsNone(meter.pending)
        self.assertIsNone(meter.appended)
        self.assertEqual(path.read_bytes(), b'previous\nours\nfollowing\n')

    def test_tally_and_restart_agree_on_uncommitted_final_row(self):
        self.dayfile(b'{"captured_at":1}\n{"captured_at":2}')
        summary = measurement.summarize(self.state)
        self.assertEqual((summary['samples'], summary['latest']['captured_at']), (1, 1))

    def test_pruned_file_during_summary_does_not_cancel_review(self):
        first = self.dayfile(b'{"captured_at":1}\n')
        self.dayfile(b'{"captured_at":2}\n', '2020-01-03')
        real_tally = measurement.day_tally
        def prune(path, since, until):
            if path == first:
                path.unlink()
            return real_tally(path, since, until)
        with patch.object(measurement, 'day_tally', side_effect=prune):
            self.assertEqual(measurement.summarize(self.state)['samples'], 1)

    def test_prune_ignores_nonfile_dates(self):
        newer = self.dayfile(b'{}\n', '2020-05-01')
        (newer.parent / '2019-01-01.jsonl').mkdir()
        older = self.dayfile(b'{}\n', '2019-01-02')
        measurement.Measurement(self.state, self.projects).prune(self.now)
        self.assertFalse(older.exists())

    def test_historical_review_skips_latest_snapshot_read(self):
        with patch.object(measurement, 'latest_sample', wraps=measurement.latest_sample) as latest:
            monitoring.start(self.state, days=1, now=self.now)
        self.assertEqual(latest.call_count, 0)

    def test_cold_checkpoint_tracks_replaced_old_file(self):
        path = self.projects / 'history.jsonl'
        path.write_text(json.dumps(event('old', self.now)) + '\n')
        tail = measurement.TokenTail(self.projects, self.now)
        tail.sample(self.now)
        replacement = self.projects / 'replacement'
        replacement.write_text(json.dumps(event('late-old', self.now)) + '\n')
        os.utime(replacement, (self.now - 9000, self.now - 9000))
        replacement.replace(path)
        tail.sample(self.now + 1)
        self.assertEqual(tail.cold[path][1][:2], ((path.stat().st_dev, path.stat().st_ino), path.stat().st_size))

    def test_summary_cannot_mutate_cached_peak_interval(self):
        row = {'captured_at': 1, 'tokens': {'by_model': {}}, 'token_account_estimate': 'a',
               'quota_deltas': [{'valid': True, 'account': 'a', 'window': 'w', 'saturated': False,
                                 'seconds': 31, 'start_percent': 0, 'end_percent': 1, 'delta_pp': 1}]}
        self.dayfile(json.dumps(row).encode() + b'\n')
        result = measurement.summarize(self.state)
        result['windows'][0]['max_interval']['seconds'] = 0
        self.assertEqual(measurement.summarize(self.state)['windows'][0]['max_interval']['seconds'], 31)

    def test_manual_checkpoint_with_nonfinite_start_starts_clean_baseline(self):
        meter = measurement.Measurement(self.state, self.projects)
        self.state.save('monitoring', {'status': 'active', 'starts_at': self.now - 1, 'ends_at': self.now + 60})
        meter.previous = {'captured_at': self.now}
        self.state.save('manual_measurement', {'captured_at': self.now, 'started_at': 'Infinity', 'files': []})
        meter.resume_manual_interval(self.now + 1)
        self.assertIsNone(meter.tokens.last_scan)

    def test_variadic_tools_are_deduplicated_inside_one_occurrence(self):
        options = launch_options.resume_options(['--allowedTools', 'Read', 'Read', 'Edit'] * 20)
        self.assertEqual(options, ['--allowedTools', 'Read', 'Edit'])

    def test_nonobject_stop_payload_returns_to_the_cli(self):
        with patch('sys.stdin', io.StringIO('null')), patch.object(refresh_hook, 'launch') as launch:
            self.assertEqual(refresh_hook.hook(), 0)
        launch.assert_not_called()

    def test_invalid_output_bytes_do_not_trigger_a_second_typing_attempt(self):
        invalid = UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte')
        terminal = cmux.CmuxTerminal(runner=Mock(side_effect=invalid), path='cmux')
        with self.assertRaises(OSError) as raised:
            terminal.type_keys('pane', 'sample')
        self.assertNotIsInstance(raised.exception, cmux.TerminalUnavailable)

    def test_paste_with_unreadable_confirmation_is_an_uncertain_send(self):
        for stdout in ('truncated', 'null'):
            terminal = cmux.CmuxTerminal(runner=Mock(return_value=Mock(returncode=0, stdout=stdout)), path='cmux')
            with self.subTest(stdout=stdout):
                with self.assertRaises(OSError) as raised:
                    terminal.submit('pane', 'sample')
                self.assertNotIsInstance(raised.exception, cmux.TerminalUnavailable)

    def test_missing_cli_after_selection_is_retryable_before_typing(self):
        terminal = cmux.CmuxTerminal(runner=Mock(side_effect=FileNotFoundError()), path='removed')
        with self.assertRaises(cmux.TerminalUnavailable):
            terminal.press_key('pane', 'enter')

    def test_exec_options_ignore_settings_after_native_argument_separator(self):
        command = launch_options.relaunch_command(['claude', '--name', 'work', '--', 'task', '--settings', '{}'], 's')
        self.assertEqual(command, 'claude --resume s --name work')

    def test_status_query_failure_cannot_report_a_foreground_process(self):
        runner = Mock(return_value=Mock(returncode=1, stdout='S+ /bin/zsh'))
        self.assertEqual(refresh.process_state(801, runner), ('', ''))

    def test_null_process_stamp_cannot_identify_a_session(self):
        registry = self.root / 'sessions'
        registry.mkdir()
        storage.write_json(registry / '81.json', {'pid': 81, 'sessionId': 's', 'kind': 'interactive'})
        with patch.object(refresh, 'process_start', return_value=None):
            self.assertIsNone(refresh.live_session(self.root, 's'))

    def test_unfinished_marker_bad_shape_leaves_work_pending(self):
        path = self.root / 'agent.jsonl'
        path.with_suffix('.meta.json').write_text('[]')
        self.assertFalse(refresh.finished_agent(path))

    def test_failed_meta_read_is_retried_after_contents_become_readable(self):
        path = self.root / 'agent.jsonl'
        meta = path.with_suffix('.meta.json')
        meta.write_text('{"finished":true}')
        with patch.object(Path, 'read_text', side_effect=FileNotFoundError()):
            self.assertFalse(refresh.finished_agent(path))
        self.assertTrue(refresh.finished_agent(path))

    def test_relaunch_with_one_broken_ticket_preserves_other_candidates(self):
        self.state.save('relaunch-missing-shell', {'session_id': 'a', 'pid': 1, 'at': self.now, 'pane': 'p'})
        self.state.save('relaunch-ready', {'session_id': 'b', 'pid': 2, 'at': self.now, 'pane': 'q', 'shell': 80})
        runner = Mock(return_value=Mock(returncode=0, stdout='S+ /bin/zsh'))
        self.assertEqual(refresh.relaunches_due(self.state, {}, self.now, runner), [('b', 'q', 80, '--helper')])

    def test_duplicate_background_listings_do_not_schedule_duplicate_helpers(self):
        session = {'kind': 'background', 'id': 'a', 'sessionId': 'a-full', 'name': 'normal', 'cwd': '/tmp'}
        runner = Mock(return_value=Mock(stdout=json.dumps([session, session])))
        sessions = background_sessions.BackgroundSessions(self.state, self.root, 'fixture', runner)
        self.assertEqual(sessions.listed(), [session])

    def test_an_unnamed_background_listing_does_not_abort_the_list(self):
        session = {'kind': 'background', 'id': 'a', 'sessionId': 'a-full', 'name': None, 'cwd': '/tmp'}
        runner = Mock(return_value=Mock(stdout=json.dumps([session])))
        sessions = background_sessions.BackgroundSessions(self.state, self.root, 'fixture', runner)
        self.assertEqual(sessions.listed(), [session])

    def test_superseded_receipt_does_not_rescan_conversation(self):
        self.state.save('resume_prompts', {'since': 12, 'pending': ['new']})
        with patch.object(managed_session, 'receipt_in_history') as read:
            managed_session.finish_receipt(self.state, 'old', 11, self.projects, clean_exit=True)
        read.assert_not_called()

    def test_receipt_reader_skips_unrelated_malformed_command_rows(self):
        path = self.root / 's.jsonl'
        rows = [{'sessionId': 's', 'type': 'system', 'subtype': 'note', 'message': 'reload-plugins'},
                {'sessionId': 's', 'type': 'user', 'uuid': 'call', 'message': {'content': plugin_recovery.INVOCATION}},
                {'sessionId': 's', 'type': 'system', 'subtype': 'local_command', 'parentUuid': 'call',
                 'content': plugin_recovery.RELOADED, 'commandRun': {'command': 'reload-plugins'}}]
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        self.assertEqual(plugin_recovery.command_result(path, 0), 'reloaded')

    def test_state_fd_is_released_if_stream_construction_fails(self):
        descriptors = []
        def fail(fd, *args, **kwargs):
            descriptors.append(fd)
            raise OSError('stream allocation failed')
        with patch.object(os, 'fdopen', side_effect=fail), self.assertRaises(OSError):
            storage.write_text(self.root / 'state.txt', 'new')
        try:
            with self.assertRaises(OSError):
                os.fstat(descriptors[0])
        finally:
            try:
                os.close(descriptors[0])
            except OSError:
                pass

    def test_unchanged_account_after_config_edit_is_decoded_once(self):
        path = self.root / 'config.json'
        account = {'emailAddress': 'test@example.invalid'}
        storage.write_json(path, {'oauthAccount': account})
        login = measurement.ConfigLogin(path)
        storage.write_json(path, {'oauthAccount': account, 'local': 'new'})
        with patch.object(measurement, 'read_json', wraps=measurement.read_json) as reads:
            self.assertFalse(any(login.changed() for _ in range(8)))
        self.assertEqual(reads.call_count, 1)
        storage.write_json(path, {'oauthAccount': {}})
        self.assertTrue(login.changed())

    def test_large_state_snapshot_is_not_kept_in_resident_cache(self):
        size = 1 << 20
        for i in range(6):
            self.state.save(str(i), {'history': 'x' * size})
            self.assertEqual(len(self.state.load(str(i))['history']), size)
        retained = sum(len(raw) for _, raw in self.state.last_read.values())
        self.assertLess(retained, size)

    def test_procargs_does_not_decode_trailing_kernel_padding(self):
        payload = ((2).to_bytes(4, sys.byteorder) + b'/bin/tool\0\0tool\0arg\0ENV=x\0\0'
                   + b'\0' * 65536)
        def sysctl(mib, count, target, size, value, length):
            ctypes.cast(size, ctypes.POINTER(ctypes.c_size_t)).contents.value = len(payload)
            if target is not None:
                ctypes.memmove(target, payload, len(payload))
            return 0
        with patch.object(macos, 'libsystem', return_value=Mock(sysctl=sysctl)), \
                patch.object(os, 'fsdecode', wraps=os.fsdecode) as decoded:
            self.assertEqual(macos.process_strings(1), (['tool', 'arg'], ['ENV=x']))
        self.assertLessEqual(decoded.call_count, 3)

    def test_static_quota_kinds_skip_serializing_unused_scope(self):
        with patch.object(api.json, 'dumps', wraps=json.dumps) as serialized:
            usage = api.parse_usage({'limits': [{'kind': 'session', 'scope': {'unused': 'metadata'},
                                                'percent': 8}]}, self.now)
        self.assertEqual(usage.windows[0].name, 'five_hour')
        self.assertEqual(serialized.call_count, 0)

    def test_extra_quota_window_lookup_grows_linearly(self):
        class Name(str):
            comparisons = 0
            __hash__ = str.__hash__
            def __eq__(self, other):
                Name.comparisons += 1
                return super().__eq__(other)
        data = {Name('seven_day_custom_' + str(i)): {'utilization': 10} for i in range(200)}
        usage = api.parse_usage(data, self.now)
        self.assertEqual(len(usage.windows), 201)
        self.assertLess(Name.comparisons, 3000)

    def test_token_attribution_sums_models_once_per_sample(self):
        class Fields(tuple):
            passes = 0
            def __iter__(self):
                Fields.passes += 1
                return super().__iter__()
        row = {'captured_at': 10, 'tokens': {'by_model': {'claude-opus-5-5': {'input_tokens': 4}}},
               'token_account_estimate': 'a', 'quota_deltas': [
                   {'valid': True, 'account': 'a', 'window': str(i), 'saturated': False, 'seconds': 60,
                    'start_percent': 0, 'end_percent': 2, 'delta_pp': 2} for i in range(50)]}
        path = self.dayfile(json.dumps(row).encode() + b'\n')
        with patch.object(measurement, 'TOKEN_FIELDS', Fields(measurement.TOKEN_FIELDS)):
            self.assertEqual(measurement.tally_rows(path, None, None)['paired'], 50)
        self.assertLess(Fields.passes, 6)

    def test_resumed_turn_skips_retry_prompt_history(self):
        path = self.projects / 'a.jsonl'
        path.write_text('{"type":"user","message":{"content":"new task"}}\n')
        restart = refresh.SelfRestart(self.state, self.root, 'a', 'pane', None)
        restart.transcript = path
        with patch.object(refresh, 'prompt_counts', wraps=refresh.prompt_counts) as counts:
            self.assertEqual(restart.resume_due(), 'resume_superseded')
        self.assertEqual(counts.call_count, 0)

    def test_manual_backoff_skips_measurement_file_initialization(self):
        self.state.save('measurement_error', {'retry_at': time.time() + 60})
        with patch.object(measurement, 'latest_sample', wraps=measurement.latest_sample) as latest, \
                patch('sys.stdout', io.StringIO()):
            args = Mock(command='measure-once')
            self.assertEqual(switcher.run_app_command(args, self.state, Mock(config={'config_home': str(self.root)})), 0)
        self.assertEqual(latest.call_count, 0)

    def test_service_watcher_allocation_error_falls_back_to_polling(self):
        app = Mock(state=self.state, config={'config_home': str(self.root), 'threshold': 90,
                                           'poll_seconds': 60, 'supported_version': 'fixture'})
        def wait(app, stop, changes, *args):
            self.assertTrue(changes.wait(0, stop))
            stop.set()
        with patch.object(select, 'kqueue', side_effect=OSError(24, 'too many files')), \
                patch.object(switcher, 'wait_for_poll', side_effect=wait) as poll, patch('sys.stdout', io.StringIO()):
            switcher.run(app, False)
        poll.assert_called_once()

    def test_service_setup_failure_restores_process_signal_handlers(self):
        previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in previous.items()])
        with patch.object(measurement, 'Measurement', side_effect=OSError('unavailable')), self.assertRaises(OSError):
            switcher.run(Mock(config={'config_home': str(self.root)}), False)
        self.assertEqual({s: signal.getsignal(s) for s in previous}, previous)

    def test_gone_service_plist_during_diagnosis_returns_empty_arguments(self):
        home = self.root / 'home'
        folder = home / 'Library/LaunchAgents'
        folder.mkdir(parents=True)
        plist = folder / (switcher.LABEL + '.plist')
        plist.touch()
        with patch.object(Path, 'home', return_value=home), patch.object(Path, 'open', side_effect=FileNotFoundError()):
            self.assertEqual(switcher.installed_service_arguments(), [])

    def test_diagnostic_ignores_noncommand_hooks(self):
        storage.write_json(self.root / 'settings.json', {'hooks': {'Stop': [{'hooks': [
            {'type': 'prompt', 'command': None}, {'type': 'command', 'command': 'python3 refresh_hook.py'}]}]}})
        self.assertEqual(switcher.service_interpreters(Mock(config={'config_home': str(self.root)}), []), ['python3'])

    def test_plist_with_missing_state_dir_argument_returns_a_diagnostic(self):
        args = ['python3', 'switcher.py', '--state-dir']
        app = Mock(subscribed_accounts=[], config={'config_home': str(self.root)}, compatibility={})
        with patch.object(switcher, 'installed_service_arguments', return_value=args), \
                patch.object(switcher, 'interpreter_status', return_value='ok'), patch('sys.stdout', io.StringIO()):
            self.assertEqual(switcher.doctor(app), 1)

    def test_parent_plist_wrong_value_rejected_without_launchctl(self):
        import plistlib
        path = self.root / 'fixture.plist'
        path.write_bytes(plistlib.dumps([]))
        with patch.object(switcher.subprocess, 'run') as runner, self.assertRaises(storage.SwitcherError):
            switcher._remove_service(self.state, path)
        runner.assert_not_called()

    def test_finished_subagent_cannot_leave_work_blocked_after_rotation(self):
        agent = self.root / 'task.jsonl'
        meta = agent.with_suffix('.meta.json')
        meta.write_text('{"finished":false}')
        self.assertFalse(refresh.finished_agent(agent))
        stamp = meta.stat().st_mtime_ns
        other = self.root / 'other'
        other.write_text('{"finished":true }')
        os.utime(other, ns=(stamp, stamp))
        other.replace(meta)
        self.assertTrue(refresh.finished_agent(agent))

    def test_child_pane_setup_error_restores_foreground_signal_handlers(self):
        signals = (signal.SIGHUP, signal.SIGTERM, signal.SIGINT, signal.SIGQUIT)
        prior = {s: signal.getsignal(s) for s in signals}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in prior.items()])
        terminal = Mock()
        terminal.pane_in.side_effect = OSError('terminal unavailable')
        with patch.dict(os.environ, {'TMUX': '', 'STY': ''}), self.assertRaises(OSError):
            managed_session.run_session('fixture', [], [], self.state, terminal, self.root)
        self.assertEqual({s: signal.getsignal(s) for s in signals}, prior)

    def test_invalid_calendar_day_cannot_override_latest_sample(self):
        self.dayfile(b'{"captured_at":1}\n')
        self.dayfile(b'{"captured_at":2}\n', '9999-99-99')
        self.assertEqual(measurement.latest_sample(self.state)['captured_at'], 1)

    def test_service_health_repairs_a_missing_status_before_next_hour(self):
        log = switcher.PollLog()
        app = Mock(state=self.state, config={'threshold': 90}, compatibility={})
        report = {'errors': {}, 'reason': 'running'}
        switcher.save_running_health(app, 'switcher_health', report, log)
        (self.state.root / 'switcher_health.json').unlink()
        switcher.save_running_health(app, 'switcher_health', report, log)
        self.assertEqual(self.state.load('switcher_health')['state'], 'running')

    def test_finished_reporting_with_missing_start_still_clears_problem(self):
        self.state.save('runtime', {'blocked_reason': 'previous'})
        app = Mock(writer_daemon=True, state=self.state)
        log = switcher.PollLog()
        with patch.object(switcher, 'log_line') as logged:
            switcher.clear_problem(app, log)
        self.assertFalse(log.problem)
        logged.assert_called_once_with(resolved='previous')

    def test_stop_count_cache_shape_error_recomputes_instead_of_losing_session(self):
        path = self.root / 'turn.jsonl'
        path.write_text('{"type":"user","message":{"content":"work"}}\n')
        for bad in (1, [path.stat().st_ino, path.stat().st_size, path.stat().st_mtime_ns, '1', None]):
            with self.subTest(bad=bad):
                counts = refresh.stop_counts({'s/resume': bad}, {}, 's', path, 'resume')
                self.assertEqual(counts, [0, 0])

    def test_compaction_summary_does_not_reset_unanswered_retry_count(self):
        path = self.root / 'turn.jsonl'
        rows = [{'type': 'user', 'message': {'content': refresh.RESUME_PROMPT}},
                {'type': 'assistant', 'isCompactSummary': True, 'message': {'stop_reason': 'end_turn'}}]
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        self.assertEqual(refresh.prompt_counts(path, refresh.RESUME_PROMPT), (1, 1))

    def test_background_session_without_transcript_skips_registry_reads(self):
        sessions = background_sessions.BackgroundSessions(self.state, self.root, 'fixture')
        with patch.object(sessions, 'registration', return_value=None) as reads:
            self.assertIsNone(sessions.next_step({'sessionId': 's'}, None))
        reads.assert_not_called()

    def test_expired_background_interruption_does_not_walk_prompt_history(self):
        from datetime import datetime, timezone
        sessions = background_sessions.BackgroundSessions(self.state, self.root, 'fixture', clock=lambda: self.now)
        stamp = datetime.fromtimestamp(self.now - (refresh.RECORD_DAYS + 1) * 86400, timezone.utc)
        with patch.object(background_sessions, 'session_transcript', return_value=self.root / 'x'), \
                patch.object(background_sessions, 'prompt_counts', return_value=(0, 0)) as counts:
            self.assertFalse(sessions.resume_left({'sessionId': 's'}, {'timestamp': stamp.isoformat()}))
        counts.assert_not_called()

    def test_pruning_dormant_session_records_lists_state_directory_once(self):
        for i in range(50):
            self.state.save('other-' + str(i), {})
        with patch.object(Path, 'glob', autospec=True, side_effect=Path.glob) as scans:
            refresh.prune_session_records(self.state, {}, self.now)
        self.assertEqual(scans.call_count, 1)

    def test_failed_reap_bind_releases_socket_while_watcher_is_still_running(self):
        from unittest.mock import MagicMock
        listener = MagicMock()
        listener.__enter__.return_value = listener
        listener.bind.side_effect = OSError('address unavailable')
        with patch('socket.socket', return_value=listener), refresh_hook.reap_listener(self.root) as result:
            self.assertIsNone(result)
            self.assertTrue(listener.close.called or listener.__exit__.called)

    def test_sidechain_user_message_cannot_claim_the_main_session_receipt(self):
        folder = self.projects / 'work'
        folder.mkdir()
        sid = 's'
        message = managed_session.recovery_message(sid, 5)
        rows = [{'type': 'user', 'message': {'content': 'real task'}},
                {'type': 'user', 'isSidechain': True, 'message': {'content': message}}]
        (folder / 's.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
        self.assertFalse(managed_session.receipt_in_history(self.projects, sid, 5))

    def test_monitor_review_serializes_the_full_report_once(self):
        with patch.object(json, 'dumps', wraps=json.dumps) as encode:
            plan = monitoring.start(self.state, days=1, now=self.now)
        reports = [c for c in encode.call_args_list if isinstance(c.args[0], dict) and 'summary' in c.args[0]]
        self.assertEqual(len(reports), 1)
        daily = Path(plan['last_report']).with_suffix('.json')
        self.assertEqual(daily.read_bytes(), daily.with_name('latest.json').read_bytes())
