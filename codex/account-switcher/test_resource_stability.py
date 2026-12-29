"""Regression tests for local resource lifetimes using synthetic inputs only."""
from concurrent.futures import Future
import errno
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import base
import config_check
import plugin_hooks
import runtime
import service
import state
import supervisor
from test_profiles import use_test_subscriptions as setUpModule


class ResourceStabilityTest(unittest.TestCase):
    def test_full_usage_pipe_cannot_hold_the_lookup_past_its_deadline(self):
        import time
        import threading
        import usage
        send_r, send_w = os.pipe()
        recv_r, recv_w = os.pipe()
        with os.fdopen(send_r, 'rb', buffering=0) as drain, os.fdopen(send_w, 'wb', buffering=0) as sender, \
                os.fdopen(recv_r, 'rb') as reader, os.fdopen(recv_w, 'wb') as output:
            os.set_blocking(send_w, False)
            try:
                while True:
                    os.write(send_w, b'x' * 8192)
            except BlockingIOError:
                pass
            os.set_blocking(send_w, True)
            output.close()
            timer = threading.Timer(.4, lambda: drain.read(65536))
            timer.start()
            try:
                start = time.monotonic()
                with patch.object(usage, 'ANSWER_GRACE', 0):
                    with self.assertRaises((base.UsageUnavailable, TimeoutError)):
                        usage.receive_usage(Mock(stdin=sender, stdout=reader), .03, lambda: False)
                self.assertLess(time.monotonic() - start, .3)
            finally:
                timer.join(1)


    def test_old_resolved_followup_tombstones_are_reclaimed_when_loading(self):
        self.rt.continuation_path = self.home / 'continuation-receipts.json'
        directory = self.home / 'continuation-followups'
        directory.mkdir()
        path = directory / (self.rt.followup_key('resolved') + '.json')
        path.write_text(json.dumps({'thread_id': 'resolved', 'value': None}))
        self.rt.load_continuations()
        self.assertFalse(path.exists())


    def test_source_revision_hash_has_bounded_memory_for_large_modules(self):
        import hashlib
        import tracemalloc
        path = self.home / 'module.py'
        size = 4 << 20
        data = b'x' * size
        path.write_bytes(data)
        expected = hashlib.sha256(f'{path.name}\0{size}\0'.encode() + data).hexdigest()
        with patch.object(service, '__file__', str(self.home / 'service.py')):
            tracemalloc.start()
            try:
                revision = service.source_revision([path.name])
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertEqual(revision, expected)
        self.assertLess(peak, size // 2)

    def test_config_probe_discards_unused_command_stdout(self):
        binary = self.home / 'codex'
        binary.write_text('#!/bin/sh\n/usr/bin/head -c 524288 /dev/zero\n')
        binary.chmod(0o700)
        config = self.home / 'config.toml'
        config.touch()
        run, retained = subprocess.run, []
        def capture(*args, **kwargs):
            result = run(*args, **kwargs)
            retained.append(len(result.stdout or ''))
            return result
        with patch.object(config_check, 'CONFIG', config), patch.object(config_check.subprocess, 'run', capture):
            self.assertIsNone(config_check.rejection(binary))
        self.assertEqual(retained, [0])

    def test_atomic_config_restore_with_preserved_mtime_is_checked(self):
        stamp, config = self.home / 'stamp', self.home / 'config.toml'
        config.write_text('good')
        generation = config.stat()
        with patch.object(config_check, 'CONFIG', config), patch.object(config_check, 'STAMP', stamp), \
                patch.object(config_check, 'server_binary', return_value=('1', self.home / 'binary')), \
                patch.object(config_check, 'rejection', side_effect=[None, 'invalid']) as rejection:
            config_check.check()
            new = self.home / 'restored'
            new.write_text('fail')
            os.utime(new, ns=(generation.st_atime_ns, generation.st_mtime_ns))
            new.replace(config)
            self.assertIn('invalid', config_check.check() or '')
        self.assertEqual(rejection.call_count, 2)

    def test_login_server_backoff_starts_after_slow_connect_finishes(self):
        import profiles
        profile = profiles.Profile('test', self.home, bindings_dir=self.home)
        clock = [10]
        def slow_failure(*args, **kwargs):
            clock[0] += profiles.RESTART_DELAY + 1
            raise OSError('no connection')
        with patch.object(profiles, 'Rpc', side_effect=slow_failure) as connect, \
                patch.object(profiles.time, 'monotonic', side_effect=lambda: clock[0]):
            with self.assertRaises(OSError):
                profile._connect()
            with self.assertRaises(base.UsageUnavailable):
                profile._connect()
        connect.assert_called_once()

    def test_failed_disconnect_detaches_obsolete_profile_client(self):
        import profiles
        profile = profiles.Profile('test', self.home, bindings_dir=self.home)
        client = profile.client = Mock(closed=True)
        client.close.side_effect = OSError('could not close')
        with self.assertRaises(OSError):
            profile.release()
        self.assertIsNone(profile.client)

    def test_daily_registration_can_create_a_new_users_launchagents_directory(self):
        import daily_update
        with patch.object(daily_update.Path, 'home', return_value=self.home), \
                patch.object(daily_update.subprocess, 'run') as run:
            daily_update.install_service()
        self.assertEqual(run.call_count, 2)
        self.assertTrue((self.home / 'Library/LaunchAgents' / (daily_update.LABEL + '.plist')).is_file())

    def test_nested_orphan_followup_temporaries_are_reclaimed(self):
        directory = self.home / 'continuation-followups'
        directory.mkdir()
        orphan = directory / '.test.json-99999999-0123456789abcdef'
        orphan.touch()
        with patch.object(supervisor.os, 'kill', side_effect=ProcessLookupError()):
            supervisor.remove_orphan_temporaries(self.home)
        self.assertFalse(orphan.exists())

    def test_report_cleanup_never_traverses_a_linked_checkpoint_directory(self):
        other = self.home / 'outside'
        other.mkdir()
        (self.home / 'continuation-followups').symlink_to(other)
        keep = other / '.test.json-99999999-0123456789abcdef'
        keep.touch()
        with patch.object(supervisor.os, 'kill', side_effect=ProcessLookupError()):
            supervisor.remove_orphan_temporaries(self.home)
        self.assertTrue(keep.exists())

    def test_pending_reload_watcher_exits_when_cancelled_while_old_process_lives(self):
        import threading
        pending = self.home / 'agent.reload-pending'
        pending.touch()
        child = subprocess.Popen(['/bin/sleep', '5'])
        second = threading.Event()
        calls = []
        def status(_):
            calls.append(1)
            if len(calls) == 2:
                second.set()
            return Mock(returncode=0, stdout=f'pid = {child.pid}')
        with patch.object(service, 'service_plist', return_value=pending.with_suffix('.plist')), \
                patch.object(service, 'job_status', side_effect=status):
            watcher = threading.Thread(target=service.finish_pending_reload)
            watcher.start()
            try:
                self.assertTrue(second.wait(1))
                pending.unlink()
                watcher.join(1)
                self.assertFalse(watcher.is_alive())
            finally:
                child.terminate()
                child.wait()
                watcher.join(2)


    def test_backup_survives_a_failed_link_of_the_new_config(self):
        shared = self.home / 'shared'
        shared.mkdir()
        config = self.home / 'company.toml'
        config.touch()
        (shared / 'config.toml').write_text('current')
        backup = shared / 'previous-config.toml'
        backup.write_text('previous')
        with patch.object(runtime.os, 'link', side_effect=OSError(errno.ENOSPC, 'full')):
            with self.assertRaises(OSError):
                runtime.prepare_home(shared, self.home, config=config)
        self.assertEqual(backup.read_text(), 'previous')

    def test_old_config_backup_files_do_not_block_runtime_start(self):
        config = self.home / 'company.toml'
        config.touch()
        (self.home / 'config.toml').write_text('user saved configuration')
        user_file = self.home / 'previous-config-user.toml'
        user_file.write_text('keep')
        runtime.prepare_home(self.home, self.home, config=config)
        self.assertEqual(user_file.read_text(), 'keep')
        self.assertEqual((self.home / 'config.toml').readlink(), config)

    def test_package_publication_failure_restores_last_cached_binary(self):
        installed = self.home / 'Caskroom/codex/v1/bin/codex'
        installed.parent.mkdir(parents=True)
        installed.write_text('one')
        installed.chmod(0o700)
        cached = runtime.preserve_server_package(installed, self.home)
        installed.write_text('two')
        rename = Path.rename
        def fail_publication(source, target):
            if source.name == 'package':
                raise OSError(errno.ENOSPC, 'full')
            return rename(source, target)
        with patch.object(Path, 'rename', fail_publication):
            with self.assertRaises(OSError):
                runtime.preserve_server_package(installed, self.home)
        self.assertEqual(cached.read_text(), 'one')

    def test_owned_child_is_terminated_even_if_rpc_close_fails(self):
        child = Mock()
        child.poll.return_value = None
        self.rt.process = child
        self.rt.client.close.side_effect = OSError(errno.EIO, 'close')
        try:
            with self.assertRaises(OSError):
                self.rt.stop()
        finally:
            self.rt.client = None
        child.terminate.assert_called_once()
        child.wait.assert_called_once()

    def test_close_releases_maintenance_pool_on_client_error(self):
        pool = self.rt.idle_pool = Mock()
        self.rt.client.close.side_effect = OSError(errno.EIO, 'close')
        try:
            with self.assertRaises(OSError):
                self.rt.close()
        finally:
            self.rt.client = None
        pool.shutdown.assert_called_once()

    def test_pid_lookup_error_cannot_leak_start_report_or_child(self):
        child = Mock(pid=444)
        child.poll.return_value = None
        report, sender = os.pipe()
        with patch.object(runtime.os, 'pipe', return_value=(report, sender)), \
                patch.object(runtime, 'prepare_home'), patch.object(runtime, 'raise_file_limit'), \
                patch.object(runtime, 'preserve_server_package', return_value=self.home / 'codex'), \
                patch.object(runtime.subprocess, 'Popen', return_value=child), \
                patch.object(runtime, 'process_start', side_effect=OSError(errno.EMFILE, 'test')):
            self.rt.client = None
            with self.assertRaises(OSError):
                self.rt.start()
        try:
            with self.assertRaises(OSError):
                os.fstat(report)
        finally:
            try:
                os.close(report)
            except OSError:
                pass
        child.terminate.assert_called_once()

    def test_start_report_wait_obeys_the_startup_deadline(self):
        import threading
        child = Mock(pid=444)
        child.poll.return_value = 1
        report, sender = os.pipe()
        inherited = os.dup(sender)
        timer = threading.Timer(.1, lambda: os.close(inherited))
        timer.start()
        try:
            with patch.object(runtime.os, 'pipe', return_value=(report, sender)), \
                    patch.object(runtime, 'prepare_home'), patch.object(runtime, 'raise_file_limit'), \
                    patch.object(runtime, 'preserve_server_package', return_value=self.home / 'codex'), \
                    patch.object(runtime.subprocess, 'Popen', return_value=child), \
                    patch.object(runtime, 'process_start', return_value='start'), \
                    patch.object(runtime, 'wait_ready', return_value=[], create=True) as wait:
                self.rt.client = None
                with self.assertRaises(base.UsageUnavailable):
                    self.rt.start()
            self.assertEqual(wait.call_count, 1)
        finally:
            timer.join()

    def test_usage_line_cannot_grow_past_the_transport_limit(self):
        import usage
        process = Mock()
        process.stdin = tempfile.TemporaryFile()
        self.addCleanup(process.stdin.close)
        reader, writer = os.pipe()
        with os.fdopen(reader, 'rb') as process.stdout, os.fdopen(writer, 'wb') as output:
            output.write(b'x' * 1001)
            output.close()
            with patch.object(usage, 'STDIO_LINE_LIMIT', 1000, create=True):
                with self.assertRaisesRegex(base.UsageUnavailable, 'size limit'):
                    usage.receive_usage(process, 2, lambda: False)

    def test_usage_reader_ignores_response_before_its_request(self):
        import usage
        process = Mock()
        process.stdin = tempfile.TemporaryFile()
        self.addCleanup(process.stdin.close)
        reader, writer = os.pipe()
        with os.fdopen(reader, 'rb') as process.stdout, os.fdopen(writer, 'wb') as output:
            output.write(b'{"id":3,"result":{}}\n{"id":1,"result":{}}\n{"id":2,"result":{"accountId":"expected"}}\n')
            output.close()
            self.assertEqual(usage.receive_usage(process, 2, lambda: False), ({'accountId':'expected'}, None))

    def test_usage_reader_closes_stdout_even_if_stdin_close_fails(self):
        import usage
        (self.home / 'auth.json').touch()
        child = Mock()
        child.stdin.close.side_effect = BrokenPipeError()
        with patch.object(usage, 'credentials', return_value={'chatgptAccountId': 'test', 'accessToken':'test'}), \
                patch.object(usage.subprocess, 'Popen', return_value=child), \
                patch.object(usage, 'receive_usage', side_effect=OSError('read failed')):
            with self.assertRaises(OSError):
                usage.read_snapshot(self.home / 'test', self.home)
        child.stdout.close.assert_called_once()

    def test_orphan_save_with_out_of_range_pid_does_not_crash_startup(self):
        path = self.home / '.account-switcher.json-99999999999999999-12345678'
        path.touch()
        supervisor.remove_orphan_temporaries(self.home)
        self.assertTrue(path.exists())

    def test_watch_generation_unlock_removes_retired_lock(self):
        import quota_dialogs
        socket_path = self.home / 'ended.sock'
        lock = self.home / 'quota-dialog-watch-1-2.lock'
        lock.touch()
        with patch.object(quota_dialogs, 'RUNTIME', self.home):
            quota_dialogs.watch(socket_path, '1-2')
        self.assertFalse(lock.exists())

    def test_reload_retry_does_not_recreate_cancelled_request(self):
        pending = self.home / 'agent.reload-pending'
        pending.touch()
        class CancelBeforeDiagnostic(type(Path())):
            def exists(path):
                existed = super().exists()
                if existed and job.called:
                    pending.unlink(missing_ok=True)
                return existed
            def open(path, *args, **kwargs):
                if job.called:
                    pending.unlink(missing_ok=True)
                return super().open(*args, **kwargs)
        job = Mock(side_effect=base.UsageUnavailable('retry'))
        with patch.object(service, 'service_plist', return_value=CancelBeforeDiagnostic(self.home / 'agent.plist')), \
                patch.object(service, 'job_status', job), patch.object(service, 'RELOAD_ATTEMPTS', 1):
            service.finish_pending_reload()
        self.assertFalse(pending.exists())


    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.rt = runtime.Runtime({}, self.home)
        self.rt.client = Mock(closed=False)
        self.addCleanup(self.rt.close)

    def test_idle_worker_timeout_retires_completed_future(self):
        future = Future()
        future.set_exception(TimeoutError('RPC timed out'))
        self.rt.idle_job = {'future': future}
        with self.assertRaises(TimeoutError):
            self.rt.idle_ready('test', {})
        self.assertIsNone(self.rt.idle_job)

    def test_continuation_worker_timeout_retires_completed_future(self):
        future = Future()
        future.set_exception(TimeoutError('RPC timed out'))
        self.rt.continuation_future = future
        with self.assertRaises(TimeoutError):
            self.rt.continue_limited()
        self.assertIsNone(self.rt.continuation_future)

    def test_repeated_loaded_cursor_stops_before_reading_another_page(self):
        self.rt.client.request.side_effect = [
            {'data': [], 'nextCursor': 'A'}, {'data': [], 'nextCursor': 'B'},
            {'data': [], 'nextCursor': 'A'}, AssertionError('fourth request')]
        with self.assertRaises(base.UsageUnavailable):
            list(runtime.loaded_thread_ids(self.rt.client))

    def test_paged_workers_abandon_cycles_and_can_restart_at_first_page(self):
        for step in (self.rt.release_subscriptions, lambda: self.rt.continue_batch(self.rt.client)):
            with self.subTest(step=step):
                self.rt.client.request.side_effect = [
                    {'data': [], 'nextCursor': 'A'}, {'data': [], 'nextCursor': 'B'},
                    {'data': [], 'nextCursor': 'A'}, AssertionError('fourth request')]
                with self.assertRaises(base.UsageUnavailable):
                    for _ in range(4):
                        step()
                self.assertIsNone(self.rt.release_cursor)
                self.assertIsNone(self.rt.continuation_cursor)

    def test_upgrade_version_churn_keeps_only_one_submitted_worker(self):
        self.rt.upgrade_staging = 'older', Future()
        self.rt.upgrade_staging[1].set_running_or_notify_cancel()
        with patch.object(runtime.UPGRADE_STAGING, 'submit', return_value=Future()) as submit:
            for version in ('one', 'two', 'three'):
                self.assertFalse(self.rt.drain_for_upgrade(version))
        submit.assert_not_called()

    def test_close_cancels_queued_upgrade_before_it_opens_a_probe(self):
        queued = Future()
        self.rt.upgrade_staging = 'candidate', queued
        self.rt.close()
        self.assertTrue(queued.cancelled())

    def test_lost_rpc_connection_drops_its_release_retries(self):
        self.rt.client.closed = True
        self.rt.release_retries['old'] = 8
        self.rt.release_ids.append('old')
        self.rt.held_subscriptions.add('old')
        self.rt.new_subscriptions.add('old')
        self.assertTrue(self.rt.release_subscriptions())
        self.assertEqual((self.rt.release_retries, self.rt.held_subscriptions, self.rt.new_subscriptions),
                         ({}, set(), set()))

    def test_detached_interrupt_cache_expires_when_thread_is_gone(self):
        self.rt.detached_interrupts = {'gone': 'turn'}
        with patch.object(self.rt, 'verify_own_server'), patch.object(runtime, 'loaded_threads', return_value=[]), \
                patch.object(runtime, 'read_held_threads', return_value=set()):
            self.rt.interrupt_detached_turns()
        self.assertEqual(self.rt.detached_interrupts, {})

    def test_followup_without_legacy_record_reclaims_checkpoint(self):
        self.rt.continuation_path = self.home / 'continuation-receipts.json'
        self.rt.followups['tid'] = ['turn', 'account', 1]
        self.rt.store_followups('tid')
        del self.rt.followups['tid']
        self.rt.store_followups('tid')
        self.assertEqual(list((self.home / 'continuation-followups').glob('*.json')), [])

    def test_followup_legacy_entry_stays_superseded_after_restart(self):
        self.rt.continuation_path = self.home / 'continuation-receipts.json'
        (self.home / 'continuation-followups.json').write_text(json.dumps({'tid': ['turn', 'account', 1]}))
        self.rt.load_continuations()
        del self.rt.followups['tid']
        self.rt.store_followups('tid')
        self.rt.load_continuations()
        self.assertNotIn('tid', self.rt.followups)

    def test_transient_checkpoint_read_failure_preserves_original(self):
        path = self.home / 'state.json'
        path.write_text('{"active":"test"}')
        with patch.object(Path, 'read_text', side_effect=OSError(errno.EIO, 'read error')):
            with self.assertRaises(base.UsageUnavailable):
                state.recover_state(path)
        self.assertTrue(path.exists())

    def test_unchanged_broken_json_is_decoded_only_once(self):
        path = self.home / 'request.json'
        path.write_text('{')
        with patch.object(state.json, 'loads', wraps=json.loads) as loads:
            self.assertEqual([state.changed_file(path) for _ in range(4)], [{}] * 4)
            self.assertEqual(loads.call_count, 1)
        path.write_text('{"retry":1}')
        self.assertEqual(state.changed_file(path), {'retry': 1})

    def test_absent_file_drops_cached_contents(self):
        path = self.home / 'request.json'
        path.write_text('{"retained":"data"}')
        state.changed_file(path)
        path.unlink()
        self.assertEqual(state.changed_file(path), {})
        self.assertNotIn(path, state._cache)

    def test_finished_terminals_do_not_abort_discovery(self):
        found = subprocess.CompletedProcess([], 0, '456\n', '')
        gone = subprocess.CompletedProcess([], 1, '', '')
        with patch('subprocess.run', side_effect=[found, gone]):
            self.assertEqual(base.remote_terminals(), [])

    def test_timestamp_corruption_does_not_wedge_new_usage_requests(self):
        path = self.home / 'usage-request.json'
        for previous in ('broken', float('inf'), 10 ** 500):
            with self.subTest(previous=type(previous).__name__):
                path.write_text(json.dumps({'requested_at': previous}))
                self.assertGreater(base.request_usage(self.home), 0)

    def test_bad_acknowledgement_does_not_break_the_usage_waiter(self):
        import account_launch
        state = {'usage_request_at':'broken', 'status':'stopped'}
        with patch.object(account_launch, 'request_usage', return_value=1), patch.object(account_launch, 'file_identity'):
            self.assertEqual(account_launch.wait_for_fresh_usage(state), (state, False))

    def test_config_check_recovers_after_broken_stamp(self):
        stamp, config = self.home / 'stamp', self.home / 'config.toml'
        stamp.write_text('{')
        config.write_text('')
        with patch.object(config_check, 'CONFIG', config), patch.object(config_check, 'STAMP', stamp), \
                patch.object(config_check, 'server_binary', return_value=('1', self.home / 'binary')), \
                patch.object(config_check, 'rejection', return_value=None) as rejection:
            self.assertIsNone(config_check.check())
            self.assertIsNone(config_check.check())
        rejection.assert_called_once()

    def test_invalid_optional_config_state_does_not_break_tool_hook(self):
        path = self.home / 'state'
        for value in ('{', '[]'):
            path.write_text(value)
            with patch.object(config_check, 'STATE_FILE', path):
                self.assertIsNone(config_check.server_binary())

    def test_removed_plugin_market_does_not_break_the_proxy(self):
        hooks = plugin_hooks.PluginHooks(self.home)
        root = self.home / 'plugins/cache/market/plugin/1'
        run = dict(eventName='preToolUse', source='plugin', handlerType='command', executionMode='sync',
                   sourcePath=str(root / 'hooks.json'), displayOrder=1, status='failed',
                   entries=[dict(kind='error', text=f"can't open file '{root}/script.py': [Errno 2] No such file or directory")])
        self.assertIsNone(hooks.completion(run))

    def test_malformed_plist_can_be_replaced_on_first_registration(self):
        destination = self.home / 'service.plist'
        for original in (plistlib.dumps([]), b'<?xml version="1.0"?><plist><dict>', plistlib.dumps({'ProgramArguments': [42, 43]})):
            with self.subTest(original=original):
                destination.write_bytes(original)
                with patch.object(service, 'job_status', return_value=Mock(returncode=113)), \
                        patch.object(service, 'launchctl', return_value=Mock(returncode=0)):
                    service.install_registration(destination, False)
                self.assertEqual(plistlib.loads(destination.read_bytes())['Label'], service.LABEL)

    def test_failed_first_bootstrap_does_not_leave_a_launchagent(self):
        destination = self.home / 'service.plist'
        with patch.object(service, 'job_status', return_value=Mock(returncode=113)), \
                patch.object(service, 'launchctl', return_value=Mock(returncode=5, stdout='', stderr='failure')):
            with self.assertRaises(base.UsageUnavailable):
                service.install_registration(destination, False)
        self.assertFalse(destination.exists())
