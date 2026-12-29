import errno
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import tracemalloc
import unittest
import plistlib
from contextlib import contextmanager, nullcontext
from unittest.mock import MagicMock, Mock, patch

import measurement
import background_sessions
import api
import compatibility
import managed_session
import macos
import plugin_recovery
import prompt_hook
import refresh
import refresh_hook
import storage
import switcher
from switchcore import subscriptions
from helpers import FakeConnection, FakeResponse, make_app
from test_measurement import active_plan, event, snapshot


class ResourceStabilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = storage.State(self.root)

    def test_truncated_transcript_stops_reading_at_eof(self):
        class Truncated(io.BytesIO):
            def read(self, size):
                if not size or self.tell() == 3 and getattr(self, 'ended', False):
                    raise AssertionError('reread at EOF')
                result = super().read(size)
                self.ended = not result
                return result

        result = refresh.compact_record(Truncated(b'{ }'), 0, 65536)

        self.assertEqual(result, b'{ }')

    def test_session_cache_releases_completed_sessions(self):
        for session in range(256):
            path = self.root / f'handoff-{session:032x}.json'
            path.write_bytes(b'{"phase":"done"}')
            self.assertEqual(self.state.load_record(path.stem)['phase'], 'done')
            path.unlink()

        self.assertLess(len(self.state.last_read), 256)

    def test_directory_locks_release_prior_lock_on_setup_error(self):
        first = self.root / 'first'
        try:
            with storage.directory_locks([first, self.root / 'missing' / 'next']):
                self.fail('unexpected acquisition')
        except FileNotFoundError:
            self.assertFalse(first.exists())

    def test_owner_descriptors_released_when_thread_finishes(self):
        lock = self.root / 'test.lock'
        errors = []
        def acquire():
            try:
                with storage.directory_lock(lock):
                    pass
            except Exception as error:
                errors.append(error)

        before = len(os.listdir('/dev/fd'))
        for _ in range(8):
            thread = threading.Thread(target=acquire)
            thread.start()
            thread.join(5)
            self.assertFalse(thread.is_alive())

        self.assertEqual(errors, [])
        self.assertLessEqual(len(os.listdir('/dev/fd')), before)

    def test_failed_plan_replacement_leaves_no_scratch_file(self):
        with patch.object(subscriptions, 'SETTINGS_FILE', self.root / 'settings'), \
                patch.object(os, 'replace', side_effect=OSError(errno.ENOSPC, 'full')), \
                self.assertRaises(OSError):
            subscriptions.record_plan('claude.personal', 'max')

        self.assertEqual(list((self.root / 'ai-plans').iterdir()), [])

    def test_state_watcher_releases_descriptors_on_setup_failure(self):
        for watcher in (switcher.StateChanges, refresh_hook.folder_changes):
            with self.subTest(watcher=watcher.__name__):
                before = len(os.listdir('/dev/fd'))
                with patch('select.kqueue', side_effect=OSError(errno.EMFILE, 'exhausted')), \
                        self.assertRaises(OSError):
                    with watcher(self.root):
                        pass
                self.assertEqual(len(os.listdir('/dev/fd')), before)

    def test_failed_listener_setup_removes_bound_socket(self):
        listener_socket = MagicMock()
        listener_socket.bind.side_effect = lambda path: Path(path).touch()
        listener_socket.listen.side_effect = OSError('listen failed')
        with patch.object(socket, 'socket', return_value=listener_socket), \
                refresh_hook.reap_listener(self.root) as listener:
            self.assertIsNone(listener)

        listener_socket.listen.assert_called_once()
        self.assertFalse((self.root / refresh_hook.REAP_SOCKET).exists())

    def test_reaping_classifies_each_helper_in_one_pass(self):
        comparisons = []
        class Child:
            def __init__(self, pid):
                self.pid = pid
            def poll(self):
                return 0 if self.pid % 2 else None
            def __eq__(self, other):
                comparisons.append(1)
                return self is other

        children = [Child(pid) for pid in range(100)]
        running = refresh_hook.reap_helpers(children)

        self.assertEqual([child.pid for child in running], list(range(0, 100, 2)))
        self.assertLessEqual(len(comparisons), len(children))

    def test_cleanup_clients_yield_to_session_checks(self):
        client = MagicMock()
        listener = Mock()
        listener.accept.side_effect = [(client, None)] * 32 + [BlockingIOError()]

        refresh_hook.reap_helpers([], listener)

        self.assertGreater(client.sendall.call_count, 0)
        self.assertLess(client.sendall.call_count, 32)

    def test_measurement_history_releases_obsolete_revisions(self):
        import weakref
        class Tally(dict):
            pass

        path = self.root / '2026-01-01.jsonl'
        path.touch()
        with patch.object(measurement, 'tally_rows', side_effect=lambda *args: Tally()):
            refs = []
            for _ in range(80):
                with path.open('ab') as stream:
                    stream.write(b'\n')
                refs.append(weakref.ref(measurement.day_tally(path, None, None)))

        self.assertLess(sum(ref() is not None for ref in refs), len(refs))

    def test_torn_first_append_after_midnight_recovers_prior_day(self):
        days = self.root / 'measurements'
        days.mkdir()
        (days / '2026-01-01.jsonl').write_bytes(b'{"captured_at":10}\n')
        (days / '2026-01-02.jsonl').write_bytes(b'{"captured_at":')

        self.assertEqual(measurement.latest_sample(self.state), {'captured_at': 10})

    def test_torn_append_larger_than_read_block_recovers_prior_sample(self):
        days = self.root / 'measurements'
        days.mkdir()
        (days / '2026-01-02.jsonl').write_bytes(b'{"captured_at":10}\n' + b'x' * (1 << 17))

        self.assertEqual(measurement.latest_sample(self.state), {'captured_at': 10})

    def test_receipt_scan_does_not_allocate_unrelated_tool_output(self):
        path = self.root / 'history.jsonl'
        path.write_bytes(b'{"type":"assistant","sessionId":"history","message":{"content":"reload-plugins '
                         + b'x' * (8 << 20) + b'"}}\n')
        tracemalloc.start()
        try:
            result = plugin_recovery.command_result(path, 0)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

        self.assertIsNone(result)
        self.assertLess(peak, 1 << 20)

    def test_large_receipt_confirms_only_when_whole_command_output_succeeded(self):
        path = self.root / 'history.jsonl'
        invocation = {'type': 'user', 'sessionId': path.stem, 'uuid': 'invoked',
                      'message': {'content': '<command-name>/reload-plugins</command-name>'}}
        output = {'type': 'system', 'subtype': 'local_command', 'sessionId': path.stem, 'parentUuid': 'invoked',
                  'commandRun': {'command': 'reload-plugins', 'args': ''}}
        for suffix, expected in (('ok', 'reloaded'), ('during load', 'unconfirmed')):
            output['content'] = '<local-command-stdout>Reloaded:' + 'x' * (2 << 20) + suffix
            path.write_text(json.dumps(invocation) + '\n' +
                            json.dumps(output).replace('during load', r'during\u0020load') + '\n')
            tracemalloc.start()
            try:
                result = plugin_recovery.command_result(path, 0)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(result, expected)
            self.assertLess(peak, 1 << 20)

    def test_disappearing_background_transcript_does_not_stop_other_checks(self):
        scanner = background_sessions.BackgroundSessions(self.state, self.root, '/unused')
        with patch.object(scanner, 'listed', return_value=[{'sessionId': 'old'}, {'sessionId': 'current'}]), \
                patch.object(scanner, 'last_entry', return_value=None), \
                patch.object(scanner, 'next_step', side_effect=[FileNotFoundError('rotated'), 'resume']):
            due = scanner.due()

        self.assertEqual(due, ['current'])

    def test_stale_background_pid_does_not_delay_next_check(self):
        sleeps = []
        runner = Mock(return_value=Mock(stdout='', stderr=''))
        scanner = background_sessions.BackgroundSessions(self.state, self.root, '/unused',
                                                         runner=runner, sleep=sleeps.append)
        with patch('background_sessions.process_start', return_value=None):
            outcome = scanner.end_process({'id': 'ended', 'pid': 1, 'cwd': str(self.root)})

        self.assertFalse(outcome)
        self.assertEqual(sleeps, [])
        scanner.runner.assert_not_called()

    def test_partial_initial_scan_releases_memory_when_plan_expires(self):
        now = time.time()
        projects = self.root / 'projects'
        projects.mkdir()
        for index in range(3):
            (projects / f'{index}.jsonl').write_text(json.dumps(event(str(index), now)) + '\n')
        active_plan(self.state, now)
        meter = measurement.Measurement(self.state, projects)
        with patch.object(measurement, 'SAMPLE_BYTES', 1):
            self.assertIsNone(meter.record(snapshot(now, 1), now))
        self.assertTrue(meter.tokens.seen)
        self.state.save('monitoring', dict(self.state.load('monitoring'), status='complete'))

        self.assertFalse(meter.enabled(now + 1))
        self.assertEqual(meter.tokens.seen, {})
        self.assertIsNone(meter.pending)

    def test_recover_append_does_not_extend_rotated_measurement_file(self):
        now = time.time()
        active_plan(self.state, now)
        meter = measurement.Measurement(self.state, self.root / 'projects')
        meter.record(snapshot(now, 1), now)
        with patch.object(os, 'fsync', side_effect=OSError(errno.ENOSPC, 'full')), self.assertRaises(OSError):
            meter.record(snapshot(now + 1, 2), now + 1)
        path, = (self.root / 'measurements').glob('*.jsonl')
        path.write_bytes(b'')

        meter.recover_append()

        self.assertEqual(path.stat().st_size, 0)

    def test_malformed_prior_usage_does_not_block_next_measurement(self):
        now = time.time()
        active_plan(self.state, now - 20)
        days = self.root / 'measurements'
        days.mkdir()
        day = days / '2026-01-01.jsonl'
        day.write_text(json.dumps({'captured_at': now - 1, 'plan_start': now - 20,
                                   'usage': {'personal@example.com': 'broken'}}) + '\n')
        meter = measurement.Measurement(self.state, self.root / 'projects')

        result = meter.record(snapshot(now, 1), now)

        self.assertEqual(result['captured_at'], now)
        self.assertIsNone(result['token_account_estimate'])

    def test_keychain_dictionary_releases_partial_native_values(self):
        keychain = self.fake_framework()
        with self.assertRaises(UnicodeEncodeError):
            keychain.delete('fixture', '\udcff')

        keychain.cf.CFRelease.assert_called_once_with(23)

    def test_keychain_write_releases_query_if_attribute_allocation_fails(self):
        keychain = self.fake_framework()
        keychain.cf.CFDataCreate.side_effect = MemoryError()
        with self.assertRaises(MemoryError):
            keychain.write('fixture', 'fixture', {})

        self.assertCountEqual([call.args[0] for call in keychain.cf.CFRelease.call_args_list], [17, 23, 23])

    def fake_framework(self):
        keychain = macos.Keychain.__new__(macos.Keychain)
        keychain.cf = Mock()
        keychain.sec = Mock()
        keychain.allow_interaction = False
        keychain.constant = lambda key: 1
        keychain.key_callbacks = macos.DictionaryKeyCallbacks()
        keychain.value_callbacks = macos.DictionaryValueCallbacks()
        keychain.cf.CFStringCreateWithCString.return_value = 23
        keychain.cf.CFDictionaryCreate.return_value = 17
        return keychain

    def test_failed_native_allocation_does_not_pass_null_to_dictionary(self):
        keychain = self.fake_framework()
        keychain.cf.CFStringCreateWithCString.return_value = None
        with self.assertRaises(macos.KeychainError):
            keychain.delete('fixture', 'fixture')

        keychain.cf.CFDictionaryCreate.assert_not_called()

    def test_parked_waits_release_process_snapshot_between_rounds(self):
        import weakref
        class ProcessTable(dict):
            pass

        references = []
        def process_table(runner):
            table = ProcessTable()
            references.append(weakref.ref(table))
            return table

        restart = Mock()
        restart.parked_due.side_effect = lambda record: bool(restart.children())
        key = refresh_hook.PARKED + 'restart-test'
        self.state.save(key, {'at': time.time(), 'deadline': time.monotonic() + 60})
        waits = {key: {'at': self.state.load(key)['at'], 'restart': restart, 'next': 0, 'signals': {}}}
        failed = set()
        with patch.object(refresh_hook, 'process_children', process_table):
            refresh_hook.wake_parked(self.state, waits, failed)

        self.assertEqual(failed, set())
        self.assertEqual(len(references), 1)
        self.assertIsNone(references[0]())

    def test_quiet_unfinished_transcript_is_not_read_again_before_it_changes(self):
        now = time.time()
        projects = self.root / 'projects'
        projects.mkdir()
        tail = measurement.TokenTail(projects, now)
        tail.sample(now)
        path = projects / 'large.jsonl'
        raw = json.dumps(event('unfinished', now, content='x' * (2 << 20))).encode()
        path.write_bytes(raw[:-4])
        tail.sample(now)
        real_open = Path.open
        with patch.object(Path, 'open', autospec=True, side_effect=real_open) as reads:
            tail.sample(now + 1)
        reopened = [call for call in reads.call_args_list if call.args[0] == path]
        with path.open('ab') as stream:
            stream.write(raw[-4:] + b'\n')
        result = tail.sample(now + 2)

        self.assertEqual(result['by_model']['claude-opus-5-5']['requests'], 1)
        self.assertEqual(reopened, [])

    def test_measurement_skips_non_file_entries_with_transcript_suffix(self):
        projects = self.root / 'projects'
        projects.mkdir()
        path = projects / 'job.jsonl'
        os.mkfifo(path)
        tail = measurement.TokenTail(projects)
        real_open = Path.open
        def open_regular(candidate, *args, **kwargs):
            if candidate == path:
                self.fail('opened task pipe as transcript')
            return real_open(candidate, *args, **kwargs)

        with patch.object(Path, 'open', open_regular):
            row = tail.sample(time.time())

        self.assertEqual(row['by_model'], {})

    def test_malformed_session_id_does_not_block_discovery(self):
        registry = self.root / 'sessions'
        registry.mkdir()
        (registry / '10.json').write_text('{"sessionId":[],"pid":10}')
        (registry / '20.json').write_text('{"sessionId":"live","pid":20}')
        projects = self.root / 'projects'
        tail = measurement.TokenTail(projects)
        with self.subTest(reader='measurement'):
            tail.sample(time.time())
            self.assertEqual(tail.live, {'live'})
        with self.subTest(reader='restart'):
            found = refresh.stuck_sessions(self.root, self.state, Mock(), switched_at=time.time())
            self.assertEqual(found, [])
        with self.subTest(reader='handoff cleanup'):
            path = self.root / ('handoff-' + 'a' * 32 + '.json')
            path.write_text('{"pid":10}')
            os.utime(path, (1, 1))
            self.state.prune_handoffs(registry)
            self.assertTrue(path.exists())

    def test_parked_wait_does_not_spawn_twice_while_helper_is_starting(self):
        key = refresh_hook.PARKED + 'restart-test'
        record = {'at': time.time(), 'deadline': 0, 'session_id': 'fixture', 'pane': 'p', 'mode': '--helper',
                  'terminal': 'cmux', 'context': {}}
        self.state.save(key, record)
        restart = Mock()
        restart.parked_due.return_value = True
        waits = {key: {'at': record['at'], 'restart': restart, 'next': 0, 'signals': []}}
        helper = Mock()
        helper.poll.return_value = None
        with patch.object(refresh_hook, 'launch', return_value=helper) as launch:
            for _ in range(3):
                refresh_hook.wake_parked(self.state, waits, set())

        self.assertEqual(launch.call_count, 1)

    def test_error_log_write_failure_does_not_end_watcher(self):
        waits = []
        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                self.state.save(refresh_hook.WATCH, {'pid': -1})
        with patch.object(refresh_hook, 'take_watch'), \
                patch.object(refresh_hook, 'reap_listener', return_value=nullcontext(None)), \
                patch.object(refresh_hook, 'folder_changes', return_value=nullcontext(wait)), \
                patch.object(refresh_hook, 'dispatch_switch', side_effect=OSError('full')), \
                patch.object(refresh_hook, 'sweep', return_value=[]), \
                patch.object(refresh_hook, 'sweep_background', return_value=[]), \
                patch.object(refresh_hook, 'close_exit_questions'), \
                patch.object(refresh_hook, 'record_outcome', side_effect=OSError('full')), \
                patch.object(time, 'sleep'):
            refresh_hook.watch_switches(self.state)

        self.assertEqual(len(waits), 2)

    def test_old_unusable_lock_entry_does_not_stop_hourly_cleanup(self):
        bad = self.root / 'restart-bad.lock'
        bad.mkdir()
        good = self.root / 'restart-finished.lock'
        good.touch()

        self.state.prune_restart_locks()

        self.assertTrue(bad.is_dir())
        self.assertFalse(good.exists())

    def test_one_unreadable_log_does_not_prevent_rotating_the_other(self):
        active = self.root / 'service.log'
        errors = self.root / 'service-error.log'
        active.write_bytes(b'fixture')
        errors.write_bytes(b'012345')
        real_open = os.open
        def available(path, *args, **kwargs):
            if path == active:
                raise PermissionError('unavailable')
            return real_open(path, *args, **kwargs)

        with patch.object(switcher, 'LOG_BYTES', 3), patch.object(os, 'open', available), self.assertRaises(OSError):
            switcher.rotate_logs(self.state)

        self.assertEqual(errors.read_bytes(), b'')
        self.assertEqual(errors.with_suffix('.log.1').read_bytes(), b'345')

    def test_service_compatibility_reports_partial_cli_status_without_crashing(self):
        binary = self.root / 'cli'
        binary.write_bytes(b'\0'.join(compatibility.MARKERS))
        runner = Mock(side_effect=[Mock(stdout='1.2.3'), Mock(stdout='null')])
        with self.assertRaises(compatibility.CompatibilityStepFailed):
            compatibility.check(str(binary), self.root, [], runner=runner)

    def test_refresh_connection_closes_as_soon_as_single_use_request_finishes(self):
        transport = api.Anthropic()
        connection = FakeConnection(FakeResponse(body=b'{"access_token":"fixture","expires_in":10}'))
        with patch.object(transport, 'connect', return_value=connection):
            transport.refresh({'refreshToken': 'fixture'}, 1)

        self.assertTrue(connection.closed)

    def test_http_close_response_releases_its_body_after_read_error(self):
        response = Mock(status=200, will_close=True)
        response.read.side_effect = OSError('interrupted')
        transport = api.Anthropic()
        with patch.object(transport, 'connect', return_value=FakeConnection(response)), self.assertRaises(api.ApiError):
            transport.request('https://api.anthropic.com/api/oauth/usage')

        response.close.assert_called_once_with()

    def test_wait_for_child_survives_temporary_kernel_watch_exhaustion(self):
        child = Mock()
        child.poll.return_value = None
        child.wait.return_value = 4
        with patch('select.kqueue', side_effect=OSError(errno.EMFILE, 'exhausted')):
            result = managed_session.wait_exit(child, 2)

        self.assertEqual(result, 4)
        child.wait.assert_called_once_with(timeout=2)

    def test_managed_session_does_not_open_missing_registration_every_poll(self):
        child = Mock(pid=4242)
        with patch.object(managed_session, 'wait_exit', side_effect=[None] * 5 + [0]), \
                patch.object(managed_session.subprocess, 'Popen', return_value=child), \
                patch.object(managed_session, 'read_json', wraps=storage.read_json) as reads:
            result = managed_session.run_session('fixture', [], [], self.state, Mock(), self.root)

        self.assertEqual(result, 0)
        self.assertLessEqual(reads.call_count, 1)

    def test_large_limit_error_preserves_reset_for_recovery(self):
        data = {'type': 'assistant', 'isApiErrorMessage': True, 'apiError': refresh.LIMIT_REACHED,
                'timestamp': '2026-12-29T00:00:00Z', 'quotaLimits': {'rateLimitType': 'weekly', 'resetsAt': 15},
                'message': {'content': [{'text': 'detail' * 10000}]}}
        path = self.root / 'history.jsonl'
        path.write_text(json.dumps(data) + '\n')

        result = refresh.limit_rejection(refresh.last_entry(path))

        self.assertEqual(result, refresh.limit_rejection(data))

    def test_plugin_history_can_be_read_without_mapping_entire_transcript(self):
        path = self.root / 'history.jsonl'
        entry = {'type': 'user', 'turnPromptId': 'abc'}
        path.write_bytes(b'x' * (2 << 20) + b'\n' + json.dumps(entry).encode() + b'\n')
        with patch('mmap.mmap', side_effect=OSError(errno.ENOMEM, 'no mapping')):
            result = list(plugin_recovery.records(path))

        self.assertEqual(result, [entry])

    def test_replacing_transcript_with_equal_size_and_mtime_invalidates_stop_count(self):
        path = self.root / 'history.jsonl'
        text = json.dumps({'type': 'user', 'message': {'content': refresh.RESUME_PROMPT}})
        path.write_text(text + '\n')
        stamp = path.stat().st_mtime_ns
        old_stamp = managed_session.file_stamp(path)
        first = {}
        refresh.stop_counts({}, first, 'fixture', path, 'resume')
        replacement = self.root / 'replacement'
        replacement.write_text(text.replace(refresh.RESUME_PROMPT[:1].encode('unicode_escape').decode(),
                                            'x' * 6, 1) + '\n')
        self.assertEqual(replacement.stat().st_size, path.stat().st_size)
        os.utime(replacement, ns=(stamp, stamp))
        replacement.replace(path)

        counts = refresh.stop_counts(first, {}, 'fixture', path, 'resume')

        self.assertEqual(counts, [0, 0])
        self.assertNotEqual(managed_session.file_stamp(path), old_stamp)

    def test_unavailable_shell_inspection_does_not_cancel_other_relaunches(self):
        for session in ('first', 'second'):
            self.state.save('relaunch-' + session, {'session_id': session, 'pane': 'p', 'shell': 100,
                                                     'pid': 80, 'at': 99})
        with patch.object(refresh, 'process_state', side_effect=[OSError('process ended'), ('S+', 'sh')]):
            due = refresh.relaunches_due(self.state, {}, 100, Mock())

        self.assertEqual(len(due), 1)

    def test_broken_input_mark_does_not_disable_other_sessions_hooks(self):
        bad = self.root / 'damaged.json'
        good = self.root / 'current.json'
        bad.write_text('{')
        good.write_text(json.dumps({'until': time.time() + 20, 'session_id': 'live', 'text': 'recover'}))
        with patch.object(Path, 'glob', return_value=[bad, good]):
            reason = prompt_hook.judge(self.root, 'live', 'recover extra')

        self.assertTrue(reason)
        self.assertTrue(storage.read_json(good)['blocked'])

    def test_blocking_session_writer_reopens_lock_replaced_by_pruner(self):
        name = 'plugin-reload-fixture'
        path = self.root / (name + '.lock')
        real_flock = storage.fcntl.flock
        replaced = False
        def acquire(fd, flags):
            nonlocal replaced
            if not replaced:
                replaced = True
                path.unlink()
                path.touch()
            return real_flock(fd, flags)

        with patch.object(storage.fcntl, 'flock', acquire), self.state.lock(name, blocking=True) as fd:
            self.assertTrue(os.path.samestat(os.fstat(fd), path.stat()))

    def test_unused_background_helper_lock_removed_without_a_receipt(self):
        self.state.save('config', {'claude_executable': '/unused'})
        with patch.object(refresh_hook, 'state_dir', return_value=self.root), \
                patch.object(background_sessions.BackgroundSessions, 'carry_on', return_value=None):
            refresh_hook.background_helper('ended')
        self.state.prune_restart_locks()

        self.assertEqual(list(self.root.glob('background-*.lock')), [])

    def test_pruning_preserves_background_receipt_refreshed_before_lock(self):
        now = time.time()
        name = background_sessions.record_name('ended')
        path = self.root / (name + '.json')
        self.state.save(name, {'tries': 1})
        old = now - (refresh.RECORD_DAYS + 1) * 86400
        os.utime(path, (old, old))
        lock = self.state.lock
        @contextmanager
        def after_refresh(key):
            self.state.save(name, {'tries': 2})
            with lock(key):
                yield

        with patch.object(self.state, 'lock', after_refresh):
            refresh.prune_session_records(self.state, {}, now)

        self.assertEqual(self.state.load_record(name), {'tries': 2})

    def test_unreadable_nested_halt_keeps_service_halted(self):
        (self.root / 'halt.json').write_bytes(b'{"reason":"fixture"}')
        with patch.object(storage.json, 'loads', side_effect=RecursionError('decoder depth exceeded')):
            halt = self.state.halt()

        self.assertIn('stays halted', halt['reason'])

    def test_schedule_crossing_deadline_does_not_ask_for_negative_sleep(self):
        restart = refresh.SelfRestart(self.state, self.root, 'sid', 'pane', Mock())
        clock = iter([0, 0, 0, .99, 1.01, 1.1])
        restart.monotonic = lambda: next(clock, 2)
        restart.signals = lambda: ()
        sleeps = []
        restart.sleep = sleeps.append

        result = restart.wait(lambda: None, 1, step=1)

        self.assertIsNone(result)
        self.assertTrue(all(seconds >= 0 for seconds in sleeps))

    def test_expired_watcher_claim_does_not_overwrite_new_owner(self):
        watch = Mock()
        other = {'pid': -1, 'started': 123, 'code': 'other'}
        def newer_won(lock):
            self.state.save(refresh_hook.WATCH, other)
            raise storage.LockBusy('held')
        watch.enter_context.side_effect = newer_won
        with patch.object(time, 'monotonic', side_effect=[1, 999]), self.assertRaises(storage.LockBusy):
            refresh_hook.take_watch(self.state, watch)

        self.assertEqual(self.state.load_record(refresh_hook.WATCH), other)

    def test_plist_restore_failure_removes_its_staging_file(self):
        (self.root / 'service').mkdir()
        app = make_app(self.root / 'service')
        directory = self.root / 'Library/LaunchAgents'
        with patch.object(Path, 'home', return_value=self.root), \
                patch.object(switcher, 'hook_state_dir', return_value=app.state.root.resolve()), \
                patch.object(switcher.subprocess, 'run', return_value=Mock(returncode=0)) as command, \
                patch.object(switcher, 'writer_status', return_value='waiting_for_writer'), patch('builtins.print'):
            switcher.install_service(app)
            plist, = directory.glob('*.plist')
            previous = plistlib.loads(plist.read_bytes())
            previous['ProgramArguments'][0] = '/old/interpreter'
            plist.write_bytes(plistlib.dumps(previous))
            original = os.replace
            def replace(source, destination):
                if Path(destination) == plist and Path(source).read_bytes() == plistlib.dumps(previous):
                    raise OSError('restore failed')
                return original(source, destination)
            command.return_value.returncode = 1
            with patch.object(os, 'replace', replace), self.assertRaises(OSError):
                switcher.install_service(app)

        self.assertEqual(list(directory.glob('tmp*')), [])
